"""Reference-free, Question-grounded Answer review contract for thirteen benches."""
import hashlib
import json
from pathlib import Path
try:
    from jsonschema import Draft202012Validator as Validator
except ImportError:
    from jsonschema import Draft7Validator as Validator

ROOT = Path(__file__).resolve().parent
ASPECTS = ('behavior','interface_context','domain_validity','edge_cases','output_contract')
VERDICTS = ('pass','reject','uncertain')
POLICY = 'bench_imitation_reference_free_answer_static_v1'


def obj(properties):
    return {'type':'object','additionalProperties':False,'properties':properties,'required':list(properties)}


TEXT = {'type':'string','minLength':1}
SCHEMA = obj({
    'verdict':{'type':'string','enum':list(VERDICTS)},
    'summary':TEXT,
    'checks':{'type':'array','minItems':1,'items':obj({
        'aspects':{'type':'array','minItems':1,'uniqueItems':True,
                   'items':{'type':'string','enum':list(ASPECTS)}},
        'requirement':TEXT,
        'question_quote':{'type':'string','maxLength':400},
        'candidate_quote':{'type':'string','maxLength':320},
        'evidence_kind':{'type':'string','enum':['answer_excerpt','answer_omission','whole_answer','question_or_context']},
        'verdict':{'type':'string','enum':list(VERDICTS)+['not_applicable']},
        'reason':TEXT,
        'basis':{'type':'array','minItems':1,'uniqueItems':True,
                 'items':{'type':'string','enum':['question','answer','internal_knowledge']}},
        'unresolved_question':{'type':['string','null'],'minLength':1}
    })},
    'unresolved_questions':{'type':'array','uniqueItems':True,'items':TEXT},
    'validation_scope':{'type':'string','enum':['static_only']}
})


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def profiles():
    return json.loads((ROOT/'bench_profiles.json').read_text(encoding='utf-8'))


def payload_for(row):
    if row['task_type'] not in profiles():
        raise ValueError('Unknown bench')
    for name in ('question','answer_content','cot'):
        if not isinstance(row.get(name),str) or not row[name].strip():
            raise ValueError('Missing native '+name)
    if row.get('answer')!=row['answer_content']:
        raise ValueError('Answer alias mismatch')
    if fingerprint({'answer_content':row['answer_content'],'cot':row['cot']})!=row['native_pair_sha256']:
        raise ValueError('Native Answer/CoT hash mismatch')
    # Explicit allowlist: no CoT, original task ID, source issues, reference answer or editorial metadata.
    return {'bench':row['task_type'],'question':row['question'],'answer':row['answer_content']}


def validate_payload(payload):
    if set(payload)!= {'bench','question','answer'}:
        raise ValueError('Unexpected judge input field')
    if payload['bench'] not in profiles():raise ValueError('Unknown bench')
    if not all(isinstance(payload[k],str) and payload[k].strip() for k in ('question','answer')):
        raise ValueError('Empty Question or Answer')


def validate(result,payload):
    validate_payload(payload)
    Validator(SCHEMA).validate(result)
    if not result['summary'].strip():raise ValueError('Blank summary')
    covered=set(); unknown=[]; verdicts=set()
    for check in result['checks']:
        if not check['requirement'].strip() or not check['reason'].strip():
            raise ValueError('Blank finding')
        covered.update(check['aspects']);v=check['verdict'];verdicts.add(v)
        q=check['question_quote'];a=check['candidate_quote'];kind=check['evidence_kind']
        if q and (not q.strip() or q not in payload['question']):
            raise ValueError('Question quote is not an exact meaningful Question substring')
        if a and (not a.strip() or a not in payload['answer']):
            raise ValueError('Candidate quote is not an exact meaningful Answer substring')
        if v in ('reject','uncertain') and not q:
            raise ValueError('Reject/uncertain check lacks Question anchor')
        if 'question' not in check['basis']:
            raise ValueError('Question basis missing')
        if kind!='question_or_context' and 'answer' not in check['basis']:
            raise ValueError('Answer basis missing')
        if kind=='answer_excerpt' and not a:
            raise ValueError('Answer excerpt requires an exact quote')
        if kind=='answer_omission' and v not in ('reject','uncertain'):
            raise ValueError('Omission must establish a defect or decisive uncertainty')
        if kind=='whole_answer' and 'output_contract' not in check['aspects']:
            raise ValueError('Whole-answer evidence requires output-contract scope')
        if kind=='question_or_context' and (a or v not in ('uncertain','not_applicable')):
            raise ValueError('Invalid context-only finding')
        if v=='not_applicable' and kind!='question_or_context':
            raise ValueError('Inapplicable aspect must explain task/context')
        unresolved=check['unresolved_question']
        if (v=='uncertain')!=(unresolved is not None):
            raise ValueError('Uncertainty field disagrees with verdict')
        if unresolved is not None:
            if not unresolved.strip():raise ValueError('Blank uncertainty')
            if unresolved not in unknown:unknown.append(unresolved)
    if covered!=set(ASPECTS):raise ValueError('Review does not cover all five aspects')
    if not (verdicts & set(VERDICTS)):raise ValueError('All checks are inapplicable')
    expected='reject' if 'reject' in verdicts else 'uncertain' if 'uncertain' in verdicts else 'pass'
    if result['verdict']!=expected:raise ValueError('Overall verdict disagreement')
    if result['unresolved_questions']!=unknown:raise ValueError('Unresolved list disagreement')
    return result


def body_for(payload,config):
    validate_payload(payload)
    provider=config['provider']
    prompt=(ROOT/'prompt.txt').read_text(encoding='utf-8')+'\n'+profiles()[payload['bench']]
    return {'model':provider['model'],'store':False,'stream':True,
        'reasoning':{'effort':provider['reasoning_effort']},
        'max_output_tokens':provider['max_output_tokens'],
        'input':[{'role':'system','content':[{'type':'input_text','text':prompt}]},
                 {'role':'user','content':[{'type':'input_text','text':json.dumps(payload,ensure_ascii=False)}]}],
        'text':{'format':{'type':'json_schema','name':'bench_answer_review_v1','strict':True,'schema':SCHEMA}}}
