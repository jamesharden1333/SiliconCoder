import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from code_qa_pipeline.answer_verification import (
    ANSWER_VERIFY_PROMPTS, ANSWER_VERIFY_SCHEMA, get_answer_verify_prompt,
    prepare_answer_review_sample, verify_answer_sample,
)
from code_qa_pipeline.contracts import ContractError
from code_qa_pipeline.user_guide_pipeline import UserGuideKLayoutPipeline, normalize_blueprint_record
from test_user_guide_pipeline import pipeline_config, source_record, candidate
from test_answer_verification import review


def canonical(software):
    return {'software': software, 'question': 'Meet this contract',
            'answer': 'candidate body',
            'evidence': {'citations': []}}


def result():
    value = review()
    value['checks'][0].update(file_path=None, candidate_quote='candidate body')
    return value


class MultiSoftwareVerificationTests(unittest.TestCase):
    def test_canonical_samples_route_one_call_and_protocol_by_software(self):
        for software in ('KLayout', ' Yosys ', 'Verilator'):
            with self.subTest(software=software):
                sample = canonical(software)
                sample['cot'] = 'DO_NOT_REVIEW_COT'
                sample['qa_judges'] = {'summary': 'DO_NOT_REVIEW_OLD_JUDGE'}
                original = copy.deepcopy(sample)
                judge = Mock()
                judge.complete_json.return_value = result()
                reviewed = verify_answer_sample(sample, judge)
                key = software.strip().lower()
                judge.complete_json.assert_called_once()
                kwargs = judge.complete_json.call_args.kwargs
                self.assertEqual(kwargs['system_prompt'], ANSWER_VERIFY_PROMPTS[key])
                self.assertEqual(kwargs['schema_name'], key + '_answer_only_verify_v2')
                self.assertEqual(kwargs['schema'], ANSWER_VERIFY_SCHEMA)
                self.assertEqual(set(kwargs['payload']), {'question', 'answer', 'evidence'})
                self.assertNotIn('DO_NOT_REVIEW', str(kwargs['payload']))
                self.assertEqual(reviewed['review_protocol'], kwargs['schema_name'])
                self.assertEqual(sample, original)

    def test_unknown_or_missing_software_never_calls_llm(self):
        for software in ('other', '', None, 123):
            with self.subTest(software=software):
                judge = Mock()
                with self.assertRaises(ContractError):
                    verify_answer_sample(canonical(software), judge)
                judge.complete_json.assert_not_called()

    def test_oss_multi_file_order_text_and_evidence_are_preserved(self):
        sample = {'software': 'verilator', 'version': '5.x',
                  'qa': {'question': 'Original question', 'answer_files': ['faulty.sv', 'answer.sv'],
                         'answer': 'Explanation\n```sv filename=answer.sv\nGOOD\n```\n\n'
                                   '```sh\ncheck answer.sv\n```\n'
                                   '```filename=faulty.sv\nBAD\n```\n'},
                  'source_chunks': [{'chunk_id': 'e1', 'content': 'Document text', 'software': 'yosys'}],
                  'qa_judges': {'verdict': 'pass'}}
        software, payload = prepare_answer_review_sample(sample)
        self.assertEqual(software, 'verilator')
        self.assertEqual(payload['answer'], sample['qa']['answer'])
        self.assertIn('version=5.x', payload['question'])
        self.assertTrue(payload['question'].endswith('Original question'))
        # Wrong-software evidence is visible to the reviewer, not treated as an input failure.
        self.assertEqual(payload['evidence']['citations'][0]['software'], 'yosys')
        judge = Mock()
        value = result()
        value['checks'][0].update(file_path=None, candidate_quote='check answer.sv')
        judge.complete_json.return_value = value
        self.assertTrue(verify_answer_sample(sample, judge)['passed'])

    def test_generated_sample_passes_answer_unchanged_with_empty_evidence(self):
        raw = 'Explanation\n```ruby\ninput(1, 0)\n```\n'
        sample = {'software': 'klayout', 'question': 'q', 'answer': raw, 'cot': 'PRIVATE'}
        judge = Mock()
        judge.complete_json.return_value = review()
        verify_answer_sample(sample, judge)
        payload = judge.complete_json.call_args.kwargs['payload']
        self.assertEqual(payload, {'question': 'q', 'answer': raw, 'evidence': {'citations': []}})
        self.assertEqual(sample['answer'], raw)

    def test_invalid_response_is_still_checked_after_routing(self):
        judge = Mock()
        judge.complete_json.return_value = result()
        judge.complete_json.return_value['checks'][0]['candidate_quote'] = 'fabricated'
        with self.assertRaises(ContractError): verify_answer_sample(canonical('yosys'), judge)

    def test_legacy_pipeline_judge_uses_sample_software(self):
        with tempfile.TemporaryDirectory() as raw:
            config = pipeline_config(Path(raw))
            config.verification_scope = 'answer_only'
            config.max_repair_attempts = 0
            config.software_validation['enabled'] = False
            judge = Mock()
            judge.complete_json.side_effect = [review(), review(), review()]
            pipeline = UserGuideKLayoutPipeline(config, generation_llm=Mock(), judge_llm=judge)
            sample = normalize_blueprint_record(source_record(), input_path=Path('input'), line_number=1)
            for software in ANSWER_VERIFY_PROMPTS:
                sample.source_record['software'] = software
                reviewed = pipeline._judge_answer(sample, candidate(), review_stage='initial', raw_path=None)
                self.assertEqual(judge.complete_json.call_args.kwargs['system_prompt'], get_answer_verify_prompt(software))
                self.assertEqual(reviewed['review_protocol'], software + '_answer_only_verify_v2')

    def test_python_prompts_match_documentation(self):
        root = Path(__file__).resolve().parents[1]
        for software in ('yosys', 'verilator'):
            self.assertEqual(get_answer_verify_prompt(software),
                             (root / 'docs' / (software + '-answer-verify-prompt.txt')).read_text())
        klayout = (root / 'docs/answer-verify-prompt.md').read_text().split('```text\n', 1)[1].split('\n```', 1)[0]
        self.assertEqual(get_answer_verify_prompt('klayout'), klayout)
