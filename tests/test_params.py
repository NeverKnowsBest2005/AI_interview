"""面试参数：权重归一化、行为规则、CRUD 与接口。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent  # noqa: E402
import main  # noqa: E402
import params  # noqa: E402
from memory import MemoryStore  # noqa: E402


class ParamsLogicTest(unittest.TestCase):
    def test_normalize_weights(self):
        rows = [
            {"id": 1, "kind": "dimension", "weight": 25, "enabled": True},
            {"id": 2, "kind": "dimension", "weight": 25, "enabled": True},
            {"id": 3, "kind": "dimension", "weight": 50, "enabled": True},
        ]
        result = params.normalize_weights(rows)
        self.assertEqual(sum(row["normalized"] for row in result), 100)
        self.assertEqual([row["normalized"] for row in result], [25, 25, 50])

    def test_normalize_ignores_disabled_and_behavior(self):
        rows = [
            {"id": 1, "kind": "dimension", "weight": 10, "enabled": True},
            {"id": 2, "kind": "dimension", "weight": 30, "enabled": False},
            {"id": 3, "kind": "behavior", "weight": 0, "enabled": True},
        ]
        result = params.normalize_weights(rows)
        self.assertEqual(result[0]["normalized"], 100)
        self.assertNotIn("normalized", result[1])

    def test_normalize_all_zero_splits_evenly(self):
        rows = [
            {"id": 1, "kind": "dimension", "weight": 0, "enabled": True},
            {"id": 2, "kind": "dimension", "weight": 0, "enabled": True},
            {"id": 3, "kind": "dimension", "weight": 0, "enabled": True},
        ]
        result = params.normalize_weights(rows)
        self.assertEqual(sum(row["normalized"] for row in result), 100)

    def test_validate_dimension(self):
        clean = params.validate({"label": "算法思维", "weight": 30, "description": "抽象能力"})
        self.assertEqual(clean["kind"], "dimension")
        self.assertEqual(clean["weight"], 30)
        self.assertTrue(clean["key"])

    def test_validate_rejects_bad_kind_and_label(self):
        with self.assertRaises(params.ParamError):
            params.validate({"label": "x", "kind": "other"})
        with self.assertRaises(params.ParamError):
            params.validate({"label": "   "})

    def test_validate_duplicate_key(self):
        with self.assertRaises(params.ParamError):
            params.validate({"label": "x", "key": "fundamentals"}, existing=[{"key": "fundamentals"}])

    def test_validate_behavior_config(self):
        clean = params.validate(
            {
                "label": "耐压",
                "kind": "behavior",
                "config": {"metric": "stress", "rules": [{"below": 40, "delta_minutes": 3}]},
            }
        )
        self.assertEqual(clean["weight"], 0)
        self.assertEqual(clean["config"]["metric"], "stress")
        with self.assertRaises(params.ParamError):
            params.validate({"label": "x", "kind": "behavior", "config": {"metric": "a", "rules": []}})
        with self.assertRaises(params.ParamError):
            params.validate({"label": "x", "kind": "behavior", "config": {"metric": "a", "rules": [{"note": "空"}]}})

    def test_apply_rules_patience_extends_time(self):
        rows = params.defaults()
        result = params.apply_rules(rows, {"patience": 20}, 30)
        self.assertEqual(result["budget_minutes"], 35)
        self.assertEqual(result["applied"][0]["label"], "耐心")

    def test_apply_rules_high_patience_shrinks(self):
        result = params.apply_rules(params.defaults(), {"patience": 95}, 30)
        self.assertEqual(result["budget_minutes"], 27)

    def test_apply_rules_first_matching_rule_wins(self):
        result = params.apply_rules(params.defaults(), {"patience": 30}, 30)
        self.assertEqual([row["delta_minutes"] for row in result["applied"]], [5])

    def test_apply_rules_clamps_budget(self):
        rows = [
            {
                "key": "slow",
                "kind": "behavior",
                "label": "超时",
                "enabled": True,
                "config": {"metric": "pace", "rules": [{"below": 90, "delta_minutes": -80}]},
            }
        ]
        result = params.apply_rules(rows, {"pace": 10}, 30)
        self.assertEqual(result["budget_minutes"], params.MIN_MINUTES)
        self.assertEqual(result["delta_minutes"], params.MIN_MINUTES - 30)

    def test_apply_rules_ignores_unknown_and_disabled(self):
        rows = [
            {"key": "a", "kind": "behavior", "label": "a", "enabled": False,
             "config": {"metric": "patience", "rules": [{"below": 100, "delta_minutes": 9}]}},
        ]
        self.assertEqual(params.apply_rules(rows, {"patience": 1}, 30)["budget_minutes"], 30)
        self.assertEqual(params.apply_rules(params.defaults(), {"other": 1}, 30)["budget_minutes"], 30)

    def test_build_brief(self):
        brief = params.build_brief(params.defaults(), 30)
        self.assertIn("专业基础知识", brief)
        self.assertIn("耐心", brief)
        self.assertIn("基准时长 30 分钟", brief)
        self.assertEqual(params.build_brief([], 30), "")

    def test_signals_of(self):
        self.assertEqual(params.signals_of(params.defaults()), ["patience", "clarity", "pace"])


class ParamsStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(os.path.join(self.tmp.name, "p.db"))
        self.addCleanup(self.store.close)

    def test_seeded_defaults(self):
        rows = self.store.list_params()
        self.assertEqual(len(rows), 8)
        self.assertEqual(len(self.store.list_params(kind="dimension")), 5)
        self.assertFalse(rows[0]["config"])

    def test_add_update_delete_custom(self):
        created = self.store.add_param(
            params.validate({"label": "算法思维", "weight": 20})
        )
        self.assertFalse(created["builtin"])
        self.assertEqual(self.store.update_param(created["id"], {"weight": 35})["weight"], 35)
        self.assertTrue(self.store.delete_param(created["id"]))
        self.assertIsNone(self.store.get_param(created["id"]))

    def test_builtin_cannot_be_deleted(self):
        builtin = self.store.list_params()[0]
        with self.assertRaises(ValueError):
            self.store.delete_param(builtin["id"])

    def test_set_weights_and_reset(self):
        dimensions = self.store.list_params(kind="dimension")
        weights = {row["id"]: 20 for row in dimensions}
        rows = self.store.set_weights(weights)
        self.assertEqual(params.weight_total(rows), 100)
        restored = self.store.reset_params()
        self.assertEqual(len(restored), 8)
        self.assertEqual(params.weight_total(restored), 100)

    def test_seed_is_idempotent(self):
        before = len(self.store.list_params())
        self.store._seed_params()
        self.assertEqual(len(self.store.list_params()), before)

    def test_budget_roundtrip(self):
        self.assertIsNone(self.store.get_budget("s1"))
        self.store.set_budget("s1", 30, 35, [{"key": "patience", "note": "x"}])
        budget = self.store.get_budget("s1")
        self.assertEqual(budget["budget_minutes"], 35)
        self.assertEqual(budget["applied"][0]["key"], "patience")
        self.store.set_budget("s1", 30, 32, [])
        self.assertEqual(self.store.get_budget("s1")["budget_minutes"], 32)
        self.store.reset("s1")
        self.assertIsNone(self.store.get_budget("s1"))

    def test_stats_has_params(self):
        self.assertEqual(self.store.stats()["params"], 8)


class AgentSignalTest(unittest.TestCase):
    """_apply_signals 不调模型，这里直接喂信号验证时长预算落库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(os.path.join(self.tmp.name, "a.db"))
        self.addCleanup(self.store.close)
        self.original = agent.store
        agent.store = self.store
        self.addCleanup(lambda: setattr(agent, "store", self.original))

    def test_signals_extend_and_shrink(self):
        behavior = self.store.list_params(kind="behavior", enabled_only=True)
        result = agent._apply_signals("s1", behavior, {"patience": 20, "clarity": 30})
        self.assertEqual(result["budget_minutes"], 35)
        stored = self.store.get_budget("s1")
        self.assertEqual(stored["budget_minutes"], 35)
        self.assertEqual(stored["applied"][0]["label"], "耐心")

        agent._apply_signals("s1", behavior, {"patience": 95})
        self.assertEqual(self.store.get_budget("s1")["budget_minutes"], 27)

    def test_ignores_non_numeric_and_missing(self):
        behavior = self.store.list_params(kind="behavior", enabled_only=True)
        self.assertIsNone(agent._apply_signals("s1", behavior, {"patience": "高"}))
        self.assertIsNone(agent._apply_signals("s1", behavior, None))

    def test_progress_text_mentions_remaining(self):
        self.store.append_turn("s1", "开始", "好的")
        text = agent._progress_text("s1")
        self.assertIn("剩余约", text)
        self.assertIn("30 分钟", text)


class ParamsApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = MemoryStore(os.path.join(self.tmp.name, "api.db"))
        self.addCleanup(self.store.close)
        self.original = main.store
        main.store = self.store
        self.addCleanup(lambda: setattr(main, "store", self.original))

    def test_list_and_create(self):
        view = main.list_params()
        self.assertEqual(len(view["params"]), 8)
        self.assertEqual(view["weight_total"], 100)
        created = main.create_param(main.ParamIn(label="系统设计", weight=30, description="拆分能力"))
        self.assertEqual(created["label"], "系统设计")
        self.assertEqual(len(main.list_params()["params"]), 9)

    def test_patch_and_delete(self):
        created = main.create_param(main.ParamIn(label="临时", weight=10))
        updated = main.update_param(created["id"], main.ParamPatch(weight=40, description="改过"))
        self.assertEqual(updated["weight"], 40)
        main.delete_param(created["id"])
        with self.assertRaises(main.HTTPException):
            main.delete_param(created["id"])

    def test_builtin_delete_rejected(self):
        builtin = main.list_params()["params"][0]
        with self.assertRaises(main.HTTPException) as ctx:
            main.delete_param(builtin["id"])
        self.assertEqual(ctx.exception.status_code, 400)

    def test_weights(self):
        dimensions = [row for row in main.list_params()["params"] if row["kind"] == "dimension"]
        main.save_weights(main.WeightsIn(weights={row["id"]: 20 for row in dimensions}))
        view = main.list_params()
        self.assertEqual(view["weight_total"], 100)

    def test_preview_budget(self):
        result = main.preview_budget(main.PreviewIn(base_minutes=30, signals={"patience": 20}))
        self.assertEqual(result["budget_minutes"], 35)
        self.assertIn("面试参数", result["brief"])


if __name__ == "__main__":
    unittest.main()
