import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from code_qa_pipeline.answer_verification import ANSWER_VERIFY_SYSTEM_PROMPT, validate_answer_review, validate_answer_review_input
from code_qa_pipeline.contracts import ContractError
from code_qa_pipeline.user_guide_pipeline import UserGuideKLayoutPipeline
from test_user_guide_pipeline import pipeline_config, SequenceLLM, native_generation, candidate, source_record
from code_qa_pipeline.user_guide_pipeline import normalize_blueprint_record


def review(verdict='pass'):
    unknown = 'What is the return type?' if verdict == 'uncertain' else None
    return {'verdict': verdict, 'summary': 'Answer review',
            'checks': [{'requirement': 'Produce the requested layer', 'claim': 'The call produces the requested layer',
                        'file_path': None, 'candidate_quote': 'input(1, 0)',
                        'verdict': verdict, 'reason': 'API behavior reviewed',
                        'basis': ['question', 'answer', 'internal_knowledge'],
                        'evidence_assessments': [], 'unresolved_question': unknown}],
            'unresolved_questions': [unknown] if unknown else [], 'validation_scope': 'static_only'}



class AnswerVerificationTests(unittest.TestCase):
    def test_answer_only_pipeline(self):
        for verdict in ['pass', 'reject', 'uncertain']:
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as raw:
                events=[]
                config=pipeline_config(Path(raw))
                config.verification_scope='answer_only'
                config.max_repair_attempts=0
                config.software_validation['enabled']=False
                judge=SequenceLLM('judge',events,review(verdict))
                generation=native_generation()
                generation['reasoning_content']='COT_SENTINEL deliberately wrong reasoning must not be reviewed'
                runner=Mock()
                pipeline=UserGuideKLayoutPipeline(config,
                    generation_llm=SequenceLLM('generation',events,generation),judge_llm=judge,validation_runner=runner)
                sample=normalize_blueprint_record(source_record(),input_path=Path('input'),line_number=1)
                result=pipeline.run_sample(sample)
                self.assertEqual(result['status'],'accepted' if verdict=='pass' else 'rejected')
                call=judge.calls[0]
                self.assertEqual(set(call['payload']),{'question','answer','evidence'})
                self.assertNotIn('COT_SENTINEL',str(call['payload']))
                self.assertEqual(call['system_prompt'],ANSWER_VERIFY_SYSTEM_PROMPT)
                self.assertNotIn('cot_verdict',call['schema']['properties'])
                self.assertEqual(result['attempts'][0]['message1']['cot_verdict'],'not_reviewed')
                self.assertEqual(events,['generation','judge'])
                self.assertEqual(call['payload']['evidence'],sample.evidence)
                self.assertFalse(result['attempts'][0]['message1']['evidence_fallback_used'])
                runner.verify.assert_not_called()
                if verdict=='pass':
                    self.assertFalse(result['final_sample']['verification']['cot_verified'])
                    self.assertIn('COT_SENTINEL',result['final_sample']['cot'])

    def test_removed_mode_is_rejected(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as raw:
            with self.assertRaisesRegex(ValueError, "two-stage"):
                replace(pipeline_config(Path(raw)), answer_verify_mode="knowledge_first")

    def test_combined_once_including_uncertainty(self):
        for verdict in ('pass', 'reject', 'uncertain'):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as raw:
                config=pipeline_config(Path(raw))
                config.verification_scope='answer_only'
                config.answer_verify_mode='combined_once'
                config.max_repair_attempts=0
                config.software_validation['enabled']=False
                events=[]
                judge=SequenceLLM('judge',events,review(verdict))
                pipeline=UserGuideKLayoutPipeline(config, generation_llm=SequenceLLM('generation',events,native_generation()), judge_llm=judge)
                sample=normalize_blueprint_record(source_record(),input_path=Path('input'),line_number=1)
                result=pipeline.run_sample(sample)
                self.assertEqual(len(judge.calls),1)
                self.assertIn('evidence',judge.calls[0]['payload'])
                self.assertNotIn('cot',judge.calls[0]['payload'])
                self.assertEqual(judge.calls[0]['system_prompt'],ANSWER_VERIFY_SYSTEM_PROMPT)
                self.assertEqual(result['attempts'][0]['message1']['answer_verdict'],verdict)
                self.assertTrue(result['attempts'][0]['message1']['evidence_provided'])

    def test_reject_invalid_quotes_citations_and_verdicts(self):
        for mutation in ['quote', 'evidence', 'verdict', 'cot', 'execution', 'file', 'basis', 'unknown']:
            with self.subTest(mutation=mutation):
                value=review('reject')
                c=value['checks'][0]
                if mutation=='quote': c['candidate_quote']='invented code'
                elif mutation=='evidence':
                    c['basis'].append('evidence')
                    c['evidence_assessments']=[{'evidence_id':'invented','relation':'contradicts','reason':'Conflict'}]
                elif mutation=='verdict': value['verdict']='pass'
                elif mutation=='execution': c['basis'].append('execution')
                elif mutation=='file': c['file_path']='other.drc'
                elif mutation=='basis': c['basis'].append('evidence')
                elif mutation=='unknown': value['unresolved_questions']=['Unmatched']
                else: value['cot_verdict']='reject'
                with self.assertRaises(ContractError):
                    validate_answer_review(value,'input(1, 0)',{'citations':[]})

    def test_reject_dominates_independent_uncertainty(self):
        value=review('reject')
        uncertain=review('uncertain')
        value['checks']+=uncertain['checks']
        value['unresolved_questions']=uncertain['unresolved_questions']
        result=validate_answer_review(value,'input(1, 0)',{'citations':[]})
        self.assertEqual(result['answer_verdict'],'reject')
        self.assertFalse(result['passed'])
        self.assertEqual([i['type'] for i in result['issues']],['other','uncertainty'])

    def test_evidence_relations_are_preserved(self):
        value=review('uncertain')
        c=value['checks'][0]
        c['basis'].append('evidence')
        c['evidence_assessments']=[{'evidence_id':'e1','relation':'not_applicable','reason':'Wrong receiver'}]
        result=validate_answer_review(value,'input(1, 0)',{'citations':[{'evidence_id':'e1', 'quote':'Documented receiver semantics'}]})
        self.assertEqual(result['checks'],value['checks'])
        self.assertEqual(result['issues'][0]['evidence_ids'],[])

class AnswerReviewInputContractTests(unittest.TestCase):
    def payload(self):
        return {'question': 'Produce the requested layer', 'answer': 'input(1, 0)',
                'evidence': {'citations': []}}

    def test_string_and_empty_answer(self):
        for answer in ('', 'raw code', '```ruby\ninput(1, 0)\n```'):
            payload = self.payload()
            payload['answer'] = answer
            validate_answer_review_input(payload)

    def test_objects_and_missing_fields_rejected(self):
        for answer in (None, {}, {'files': [], 'text': 'code'}, [], 1):
            payload = self.payload()
            payload['answer'] = answer
            with self.assertRaises(ContractError): validate_answer_review_input(payload)
        payload = self.payload()
        del payload['answer']
        with self.assertRaises(ContractError): validate_answer_review_input(payload)

    def test_quote_must_match_answer_and_path_must_be_null(self):
        payload = self.payload()
        value = review()
        self.assertTrue(validate_answer_review(value, payload['answer'], payload['evidence'])['passed'])
        for field, invalid in [('candidate_quote', 'invented'), ('file_path', 'solution.drc')]:
            value = review()
            value['checks'][0][field] = invalid
            with self.assertRaises(ContractError):
                validate_answer_review(value, payload['answer'], payload['evidence'])

    def test_invalid_input_never_reaches_judge(self):
        with tempfile.TemporaryDirectory() as raw:
            config = pipeline_config(Path(raw))
            config.verification_scope = 'answer_only'
            config.max_repair_attempts = 0
            config.software_validation['enabled'] = False
            judge = Mock()
            pipeline = UserGuideKLayoutPipeline(config, generation_llm=Mock(), judge_llm=judge)
            sample = normalize_blueprint_record(source_record(), input_path=Path('input'), line_number=1)
            invalid = candidate()
            del invalid['answer']['files'][0]['content']
            with self.assertRaises(ContractError):
                pipeline._judge_answer(sample, invalid, review_stage='initial', raw_path=None)
            judge.complete_json.assert_not_called()

    def test_conflicting_requirements_can_be_reported_without_candidate_quote(self):
        payload = self.payload()
        payload['question'] = 'Modify the original object; preserve its original contents unchanged.'
        value = review('uncertain')
        value['checks'][0].update(file_path=None, candidate_quote='', basis=['question'],
                                 reason='The two requirements conflict; clarification is needed.')
        result = validate_answer_review(value, payload['answer'], payload['evidence'])
        self.assertEqual(result['answer_verdict'], 'uncertain')
