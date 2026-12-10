"""Single, evidence-aware static Answer review and pipeline result adapter."""
from __future__ import annotations

import copy
import re
from typing import Any
from jsonschema import Draft202012Validator
from .contracts import ContractError

from .answer_verify_prompts import (
    ANSWER_VERIFY_PROMPTS, KLAYOUT_ANSWER_VERIFY_SYSTEM_PROMPT,
    YOSYS_ANSWER_VERIFY_SYSTEM_PROMPT, VERILATOR_ANSWER_VERIFY_SYSTEM_PROMPT,
    get_answer_verify_prompt, get_answer_verify_protocol, normalize_verify_software,
)

# Backwards-compatible KLayout names for existing callers.
ANSWER_VERIFY_COMBINED_SYSTEM_PROMPT = KLAYOUT_ANSWER_VERIFY_SYSTEM_PROMPT
ANSWER_VERIFY_SYSTEM_PROMPT = KLAYOUT_ANSWER_VERIFY_SYSTEM_PROMPT


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}

_TEXT = {"type": "string", "minLength": 1}
_VERDICT = {"enum": ["pass", "reject", "uncertain"]}
ANSWER_VERIFY_SCHEMA = _object({
    "verdict": _VERDICT, "summary": _TEXT,
    "checks": {"type": "array", "minItems": 1, "items": _object({
        "requirement": _TEXT, "claim": _TEXT,
        "file_path": {"type": "null"},
        "candidate_quote": {"type": "string", "maxLength": 320},
        "verdict": _VERDICT, "reason": _TEXT,
        "basis": {"type": "array", "minItems": 1, "uniqueItems": True,
                  "items": {"enum": ["question", "answer", "internal_knowledge", "evidence"]}},
        "evidence_assessments": {"type": "array", "items": _object({
            "evidence_id": _TEXT,
            "relation": {"enum": ["supports", "contradicts", "insufficient", "not_applicable"]},
            "reason": _TEXT})},
        "unresolved_question": {"type": ["string", "null"], "minLength": 1}})},
    "unresolved_questions": {"type": "array", "uniqueItems": True, "items": _TEXT},
    "validation_scope": {"type": "string", "enum": ["static_only"]}})



def _validate_review_sources(answer: Any, evidence: Any) -> None:
    """Reject incomplete/ambiguous transport data before judging the candidate."""
    if not isinstance(answer, str):
        raise ContractError('Answer verification input requires answer string')
    if not isinstance(evidence, dict) or not isinstance(evidence.get('citations'), list):
        raise ContractError('Answer verification input requires evidence.citations array')
    ids: set[str] = set()
    for citation in evidence['citations']:
        if (not isinstance(citation, dict)
                or not isinstance(citation.get('evidence_id'), str)
                or not citation['evidence_id'].strip()
                or not isinstance(citation.get('quote'), str) or not citation['quote'].strip()):
            raise ContractError('Answer verification input citation requires evidence_id and quote')
        if citation['evidence_id'] in ids:
            raise ContractError('Answer verification input contains duplicate evidence IDs')
        ids.add(citation['evidence_id'])


def validate_answer_review_input(payload: Any) -> None:
    """Validate the canonical input; legacy conversion belongs to the caller."""
    if not isinstance(payload, dict) or set(payload) != {'question', 'answer', 'evidence'}:
        raise ContractError('Answer verification input requires question, answer and evidence only')
    if not isinstance(payload['question'], str) or not payload['question'].strip():
        raise ContractError('Answer verification input question must be a non-empty string')
    _validate_review_sources(payload['answer'], payload['evidence'])

def validate_answer_review(parsed: dict[str, Any], answer: str, evidence: dict[str, Any],
                           *, software: str = "klayout") -> dict[str, Any]:
    protocol = get_answer_verify_protocol(software)
    _validate_review_sources(answer, evidence)
    errors = list(Draft202012Validator(ANSWER_VERIFY_SCHEMA).iter_errors(parsed))
    if errors:
        raise ContractError(f"Answer verification response violation: {errors[0].message}")
    value = copy.deepcopy(parsed)
    ids = {c['evidence_id'] for c in evidence.get('citations', [])}
    unresolved = []
    for check in value['checks']:
        path, quote = check['file_path'], check['candidate_quote']
        if path is not None:
            raise ContractError('Answer string review requires null file_path')
        if quote and quote not in answer:
            raise ContractError('Answer verification quote is not present in answer')
        assessments = check['evidence_assessments']
        cited = [a['evidence_id'] for a in assessments]
        if len(cited) != len(set(cited)) or set(cited) - ids:
            raise ContractError('Answer verification cites unknown or duplicate evidence IDs')
        if bool(assessments) != ('evidence' in check['basis']):
            raise ContractError('Evidence assessments and basis disagree')
        question = check['unresolved_question']
        if (check['verdict'] == 'uncertain') != (question is not None):
            raise ContractError('Unresolved question must correspond to an uncertain check')
        if question is not None:
            if not question.strip():
                raise ContractError('Unresolved question must not be blank')
            if question not in unresolved:
                unresolved.append(question)
    if value['unresolved_questions'] != unresolved:
        raise ContractError('Unresolved questions must match uncertain checks in order')
    verdicts = {c['verdict'] for c in value['checks']}
    expected = 'reject' if 'reject' in verdicts else 'uncertain' if 'uncertain' in verdicts else 'pass'
    if value['verdict'] != expected:
        raise ContractError('Answer verification verdicts are inconsistent')
    # Preserve the exact v2 audit checks; derive legacy routing fields locally, never by the LLM.
    value.update(passed=expected == 'pass', answer_verdict=expected,
                 cot_verdict='not_reviewed', verification_scope='answer_only',
                 review_protocol=protocol)
    value['issues'] = [{
        'type': 'uncertainty' if c['verdict'] == 'uncertain' else 'other',
        'message': c['reason'], 'candidate_quote': c['candidate_quote'],
        'file_path': c['file_path'],
        'evidence_ids': [a['evidence_id'] for a in c['evidence_assessments']
                         if a['relation'] in {'supports', 'contradicts'}],
    } for c in value['checks'] if c['verdict'] != 'pass']
    return value


def answer_review_text(answer: Any) -> str:
    if isinstance(answer, str):
        return answer
    if not isinstance(answer, dict) or not isinstance(answer.get('files'), list):
        raise ContractError('Internal answer requires files or a string')
    parts = []
    paths = set()
    for file in answer['files']:
        if (not isinstance(file, dict) or not isinstance(file.get('path'), str)
                or not file['path'].strip() or not isinstance(file.get('content'), str)
                or file['path'] in paths):
            raise ContractError('Invalid or duplicate internal answer file')
        paths.add(file['path'])
        parts.append('File: ' + file['path'] + '\n' + file['content'])
    if 'text' in answer:
        if not isinstance(answer['text'], str):
            raise ContractError('Internal answer text must be a string')
        parts.append(answer['text'])
    return '\n\n'.join(parts)


def prepare_answer_review_sample(sample: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Accept canonical samples or OSS qa/source_chunks records without old verdicts."""
    if not isinstance(sample, dict):
        raise ContractError('Answer verification sample must be an object')
    software = normalize_verify_software(sample.get('software'))
    if 'answer_files' in sample:
        raise ContractError('Normalize answer_files into answer.files before review')
    if 'qa' in sample:
        if any(key in sample for key in ('question', 'answer', 'evidence')):
            raise ContractError('Ambiguous sample: do not combine qa and canonical review fields')
        qa = sample['qa']
        if not isinstance(qa, dict) or not isinstance(qa.get('answer'), str):
            raise ContractError('OSS sample requires qa.answer text')
        answer = qa['answer']
        chunks = sample.get('source_chunks')
        if not isinstance(chunks, list):
            raise ContractError('OSS sample requires source_chunks array')
        citations = []
        for chunk in chunks:
            if not isinstance(chunk, dict):
                raise ContractError('OSS source chunk must be an object')
            citation = {'evidence_id': chunk.get('chunk_id'), 'quote': chunk.get('content')}
            for key in ('software', 'page', 'section_path'):
                if key in chunk:
                    citation[key] = copy.deepcopy(chunk[key])
            citations.append(citation)
        payload = {'question': qa.get('question'), 'answer': answer,
                   'evidence': {'citations': citations}}
    else:
        payload = {key: copy.deepcopy(sample.get(key)) for key in ('question', 'answer')}
        payload['evidence'] = copy.deepcopy(sample.get('evidence', {'citations': []}))
    validate_answer_review_input(payload)
    if 'version' in sample:
        version = sample['version']
        if not isinstance(version, str) or not version.strip():
            raise ContractError('Sample version must be a non-empty string when supplied')
        # Preserve metadata without inventing a precise version or silently overriding the question.
        payload['question'] = (
            f'样本元数据：software={software}；version={version}。'
            '若与下述题目版本矛盾，请按任务前提冲突规则处理，不得静默覆盖。\n\n'
            + payload['question'])
    return software, payload


def verify_answer_sample(sample: dict[str, Any], judge_llm: Any) -> dict[str, Any]:
    """Run exactly one static review, routing by sample.software before the LLM call."""
    software, payload = prepare_answer_review_sample(sample)
    parsed = judge_llm.complete_json(
        system_prompt=get_answer_verify_prompt(software), payload=payload,
        schema_name=get_answer_verify_protocol(software), schema=ANSWER_VERIFY_SCHEMA,
    )
    return validate_answer_review(parsed, payload['answer'], payload['evidence'], software=software)
