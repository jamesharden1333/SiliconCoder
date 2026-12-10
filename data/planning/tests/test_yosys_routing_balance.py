import sys
import unittest
from collections import Counter
from copy import deepcopy
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from run_task_plans import balance_routing_assignments, failed_task_types
from run_codex_batch_plans import validate_routing
from validate_batch_plans import SLANG_PLAN_FIELD_ORDER, order_plan_fields


KINDS = ("debug", "code_completion", "module_implementation", "feature_implementation")
TAXONOMY = [{"cluster_id": "Y01", "cluster_name": "Parser"}]


def route(path, options, selected="code_completion", digest=None):
    return {
        "file_path": path,
        "source_sha256": digest or path,
        "is_suitable": True,
        "selected_for_task": selected,
        "suitable_task_types": list(options),
        "task_selection_score": 90,
    }


class RoutingBalanceTests(unittest.TestCase):
    def test_plan_fields_follow_slang_order_and_keep_extensions(self):
        self.assertEqual(set(SLANG_PLAN_FIELD_ORDER), set(KINDS))
        for kind in KINDS:
            with self.subTest(kind=kind):
                plan = {
                    "extension_first": {"nested": [1, 2]},
                    "title": "title",
                    "extension_middle": ["keep", "order"],
                    "task_type": kind,
                    "task_id": "task",
                    "seed_file": "source.cc",
                    "verification": [],
                    "extension_last": None,
                }
                original = deepcopy(plan)
                original_keys = list(plan)

                ordered = order_plan_fields(plan)

                common = [key for key in SLANG_PLAN_FIELD_ORDER[kind] if key in plan]
                extensions = [key for key in original_keys if key not in common]
                self.assertEqual(list(ordered), common + extensions)
                self.assertEqual(ordered, original)
                self.assertIsNot(ordered, plan)
                self.assertEqual(plan, original)
                self.assertEqual(list(plan), original_keys)
                self.assertIs(ordered["extension_first"], plan["extension_first"])

    def test_balances_only_within_codex_approved_types(self):
        rows = [route(f"repo/file_{index}.cc", KINDS) for index in range(12)]
        assigned = balance_routing_assignments(rows, Counter(), {kind: 3 for kind in KINDS})
        self.assertEqual(assigned, Counter({kind: 3 for kind in KINDS}))
        for row in rows:
            self.assertIn(row["selected_for_task"], row["suitable_task_types"])
            self.assertEqual(row["routing_model_selected_for_task"], "code_completion")

    def test_preserves_constrained_types_and_excludes_duplicate_content(self):
        rows = [
            route("repo/debug.cc", ["debug"], selected="debug", digest="same"),
            route("repo/copy.cc", KINDS, digest="same"),
            route("repo/feature.cc", ["feature_implementation"], selected="feature_implementation"),
        ]
        assigned = balance_routing_assignments(rows, Counter(), {kind: 2 for kind in KINDS})
        self.assertEqual(assigned["debug"], 1)
        self.assertEqual(assigned["feature_implementation"], 1)
        self.assertEqual(rows[1]["quota_assignment_excluded"], "duplicate_source_sha256")

    def test_rejected_source_does_not_consume_assignment_or_hash(self):
        rows = [route("repo/a_rejected.cc", ["debug"], "debug", "same"),
                route("repo/b_usable.cc", ["debug"], "debug", "same")]
        assigned = balance_routing_assignments(
            rows, Counter(), {kind: 2 for kind in KINDS},
            rejected_paths={"repo/a_rejected.cc"})
        self.assertEqual(assigned, Counter(debug=1))
        self.assertEqual(rows[0]["quota_assignment_excluded"], "rejected_source")
        self.assertNotIn("quota_assignment_excluded", rows[1])

    def test_full_categories_receive_no_new_assignments(self):
        rows = [route("repo/multi.cc", KINDS, "debug"),
                route("repo/debug_only.cc", ["debug"], "debug")]
        counts = Counter({kind: 2 for kind in KINDS})
        counts["feature_implementation"] = 1
        assigned = balance_routing_assignments(rows, counts, {kind: 2 for kind in KINDS})
        self.assertEqual(assigned, Counter(feature_implementation=1))
        self.assertEqual(rows[0]["selected_for_task"], "feature_implementation")
        self.assertEqual(rows[1]["quota_assignment_excluded"], "no_remaining_approved_quota")
        self.assertEqual(rows[1]["suitable_task_types"], ["debug"])

    def test_all_full_or_over_target_and_recovery_after_new_quota(self):
        rows = [route("repo/file.cc", KINDS)]
        assigned = balance_routing_assignments(rows, Counter({kind: 4 for kind in KINDS}),
                                              {kind: 3 for kind in KINDS})
        self.assertFalse(assigned)
        self.assertEqual(rows[0]["quota_assignment_excluded"], "no_remaining_approved_quota")
        assigned = balance_routing_assignments(rows, Counter(), {kind: 3 for kind in KINDS})
        self.assertEqual(sum(assigned.values()), 1)
        self.assertNotIn("quota_assignment_excluded", rows[0])

    def test_failed_type_recovers_only_to_other_approved_type(self):
        rows = [route("repo/a.cc", ["debug", "module_implementation"], "debug")]
        assigned = balance_routing_assignments(rows, Counter(), {kind: 3 for kind in KINDS},
                                              blocked_task_types={"repo/a.cc": {"debug"}})
        self.assertEqual(assigned, Counter(module_implementation=1))
        self.assertEqual(rows[0]["routing_model_selected_for_task"], "debug")
        self.assertEqual(rows[0]["suitable_task_types"], ["debug", "module_implementation"])

    def test_all_failed_types_excluded_without_consuming_hash(self):
        rows = [route("repo/a.cc", ["debug"], "debug", "same"),
                route("repo/b.cc", ["code_completion"], digest="same")]
        assigned = balance_routing_assignments(rows, Counter(), {kind: 3 for kind in KINDS},
                                              blocked_task_types={"repo/a.cc": {"debug"}})
        self.assertEqual(assigned, Counter(code_completion=1))
        self.assertEqual(rows[0]["quota_assignment_excluded"], "no_unfailed_approved_type")
        self.assertNotIn("quota_assignment_excluded", rows[1])

    def test_failed_type_alternate_full_and_rejected_path_remain_excluded(self):
        rows = [route("repo/a.cc", ["debug", "module_implementation"], "debug"),
                route("repo/b.cc", KINDS)]
        assigned = balance_routing_assignments(rows, Counter(module_implementation=3),
                                              {kind: 3 for kind in KINDS},
                                              rejected_paths={"repo/b.cc"},
                                              blocked_task_types={"repo/a.cc": {"debug"}})
        self.assertFalse(assigned)
        self.assertEqual(rows[0]["quota_assignment_excluded"], "no_remaining_approved_quota")
        self.assertEqual(rows[1]["quota_assignment_excluded"], "rejected_source")

    def test_collects_multiple_archived_failures_per_source(self):
        blocked = failed_task_types([
            {"seed_file": "a", "task_type": "debug"},
            {"seed_file": "a", "task_type": "module_implementation"},
            {"seed_file": "a", "task_type": "debug"},
            {"seed_file": "b", "task_type": "unknown"},
            {"task_type": "debug"},
        ])
        self.assertEqual(dict(blocked), {"a": {"debug", "module_implementation"}})

    def test_targeted_routing_rejects_wrong_kind(self):
        decision = {
            "is_suitable": True,
            "cluster_id": "Y01",
            "cluster_name": "Parser",
            "selected_for_task": "code_completion",
            "suitable_task_types": ["debug", "code_completion"],
            "task_selection_score": 90,
            "reason": "可用",
            "selection_reason": "存在完整行为",
            "filter_reasons": [],
            "routing_evidence": ["line 1", "line 2"],
            "quality": "high",
        }
        with self.assertRaisesRegex(ValueError, "wrong task kind"):
            validate_routing(decision, TAXONOMY, "debug")


if __name__ == "__main__":
    unittest.main()
