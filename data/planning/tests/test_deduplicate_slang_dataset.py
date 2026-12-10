import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from deduplicate_slang_dataset import build_report, duplicate_groups, normalize_klayout_plan


def plan(task_id, task_type, code=None, materials=None):
    value = {
        "task_id": task_id,
        "task_type": task_type,
        "seed_file": task_id + ".sv",
        "ground_truth": {},
    }
    if code is not None:
        value["ground_truth"]["correct_code_excerpt"] = code
    if materials is not None:
        value["retrieval_materials"] = [{"source_sha256": item * 64} for item in materials]
    return value


class DeduplicationTest(unittest.TestCase):
    def test_normalized_gt_and_unordered_feature_materials(self):
        existing = [plan("legacy", "module_implementation", "return 1;\n")]
        accepted = [
            plan("new_gt", "module_implementation", "return  1;"),
            plan("feature_b", "feature_implementation", materials=["a", "b", "c"]),
            plan("feature_a", "feature_implementation", materials=["c", "a", "b"]),
        ]
        groups = duplicate_groups(existing, accepted)
        report, rejected = build_report(existing, accepted, groups)

        self.assertEqual({"new_gt", "feature_b"}, rejected)
        self.assertEqual("legacy", next(group for group in groups if group["rule"] == "normalized_ground_truth")["retained_task_id"])
        self.assertEqual(2, report["duplicate_groups"])
        self.assertEqual(2, report["after"]["total"])

    def test_klayout_schema_is_task_type_specific(self):
        debug = normalize_klayout_plan(Path("/tmp"), plan("debug", "debug", "return 1;"))
        feature = normalize_klayout_plan(Path("/tmp"), plan("feature", "feature_implementation", materials=["a", "b", "c"]))
        self.assertEqual(set(debug), {
            "cluster_id", "cluster_name", "constraints", "debug_subtype", "difficulty",
            "expected_behavior", "focus_symbols", "ground_truth", "implementation_strategy",
            "is_suitable", "mutation_or_blank_strategy", "planner", "planning_prompt_type",
            "seed_file", "seed_id", "source_context", "target_scope", "task_description",
            "task_id", "task_type", "title", "unsuitable_reason", "verification",
        })
        self.assertEqual(set(feature), {
            "cluster_id", "cluster_name", "coherence_rationale", "constraints", "debug_subtype",
            "difficulty", "expected_behavior", "focus_symbols", "ground_truth", "implementation_strategy",
            "is_suitable", "learning_summary", "planner", "planning_prompt_type", "retrieval_materials",
            "seed_file", "seed_id", "similar_files", "similarity_basis", "source_context", "target_scope",
            "task_description", "task_id", "task_type", "title", "unsuitable_reason", "verification",
        })


if __name__ == "__main__":
    unittest.main()
