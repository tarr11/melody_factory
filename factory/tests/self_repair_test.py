import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from factory.config import FactoryConfig
from factory.state import FactoryStore
from factory.spec import validate_acceptance_spec
from factory import retrospective as retro
from factory import self_repair as sr


class SelfRepairAndSplitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = FactoryConfig(
            state_db_path=self.root / "factory.db",
            worktrees_root=self.root / "wts",
            score_gaps_dir=self.root / "gaps",
            runs_dir=self.root / "runs",
            repo_root=self.root,
        )
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)

        # Create a real temporary git repo simulating the Factory repo
        self.fake_factory = self.root / "fake_factory"
        (self.fake_factory / "factory" / "tests").mkdir(parents=True)
        (self.fake_factory / "factory" / "helper.py").write_text("def parse(x):\n    return x\n")
        (self.fake_factory / "factory" / "tests" / "helper_test.py").write_text("assert True\n")
        subprocess.run(["git", "init", str(self.fake_factory)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.fake_factory), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.fake_factory), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "init"],
            check=True,
            capture_output=True,
        )

    def test_safety_guard_blocks_protected_files_skips_and_missing_tests(self):
        self.assertIsNotNone(sr.check_self_repair_diff_safety(["factory/self_repair.py"], "+x"))
        self.assertIsNotNone(sr.check_self_repair_diff_safety(["factory/helper.py"], "+def f(): pass"))
        self.assertIsNotNone(
            sr.check_self_repair_diff_safety(
                ["factory/helper.py", "factory/tests/helper_test.py"],
                "+@unittest.skip('flaky')",
            )
        )
        self.assertIsNone(
            sr.check_self_repair_diff_safety(
                ["factory/helper.py", "factory/tests/helper_test.py"],
                "+def parse(x): return x.strip()",
            )
        )

    def test_self_repair_end_to_end_merges_only_after_tests_and_cross_vendor_review(self):
        self.store.upsert_item("item-1", "Build feature", requires_spec=False)
        retro_rec = {
            "retro_id": "retro-run-1",
            "item": "item-1",
            "pattern_key": "prose_json_crash",
            "disposition_note": "Strip whitespace in helper.parse and add a regression test.",
            "whys_json": json.dumps(["Why 1", "Why 2", "Why 3"]),
            "actions_json": json.dumps([{"category": "prevention", "owner": "factory", "description": "Fix helper.parse"}]),
        }

        def fake_worker(cfg, store, wt, prompt_path, quotas=None):
            (wt / "factory" / "helper.py").write_text("def parse(x):\n    return x.strip()\n")
            (wt / "factory" / "tests" / "helper_test.py").write_text("from factory.helper import parse\nassert parse(' a ') == 'a'\n")
            subprocess.run(["git", "-C", str(wt), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(wt), "-c", "user.name=Test", "-c", "user.email=t@example.com", "commit", "-m", "Fix parse"],
                check=True,
                capture_output=True,
            )
            return "codex", "astra"

        def fake_reviewer(cfg, store, wt, review_prompt_path, **kw):
            self.assertEqual(kw["worker_pool"], "codex")
            return "approve", "Clean fix with regression test", "claude", "opus"

        result = sr.execute_factory_self_repair(
            self.cfg,
            self.store,
            retro_rec,
            factory_repo=self.fake_factory,
            worker_fn=fake_worker,
            reviewer_fn=fake_reviewer,
            test_fn=lambda wt: (0, "OK"),
            merge_enabled=True,
        )
        self.assertEqual(result["status"], "landed")
        self.assertEqual(result["review_verdict"], "approve")
        self.assertIn("x.strip()", (self.fake_factory / "factory" / "helper.py").read_text())

    def test_autonomous_split_item_enqueues_slices_and_rejects_language_escalation(self):
        self.store.upsert_item("big-item", "Big multi-layer feature", requires_spec=True)
        parent_spec = validate_acceptance_spec(
            "item: big-item\nallowed_languages: rust\nOutcome: Big feature\nNon-goals: none\nSketch: do A and B\nAcceptance: A and B work",
            approved_by="Doug",
        )
        self.store.attach_spec(parent_spec)

        # Language escalation (score not in parent rust) must be refused
        bad_slices = [
            {"item": "big-item-S1", "title": "Part 1", "task_class": "single_module_rust", "depends_on": [],
             "spec_text": "item: big-item-S1\nallowed_languages: rust, score\nOutcome: Part 1\nNon-goals: P2\nSketch: P1\nAcceptance: P1 passes"},
            {"item": "big-item-S2", "title": "Part 2", "task_class": "single_module_rust", "depends_on": ["big-item-S1"],
             "spec_text": "item: big-item-S2\nallowed_languages: rust\nOutcome: Part 2\nNon-goals: P1\nSketch: P2\nAcceptance: P2 passes"},
        ]
        with self.assertRaises(ValueError):
            retro.execute_split_item(self.store, "big-item", bad_slices, retro_id="retro-1")

        # Valid subset slices succeed, wire parent dependencies, and inherit requires_landed_dependencies
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET requires_landed_dependencies=1 WHERE item='big-item'")
        good_slices = [
            {"item": "big-item-S1", "title": "Part 1", "task_class": "single_module_rust", "depends_on": [],
             "spec_text": "item: big-item-S1\nallowed_languages: rust\nOutcome: Part 1\nNon-goals: P2\nSketch: P1\nAcceptance: P1 passes"},
            {"item": "big-item-S2", "title": "Part 2", "task_class": "single_module_rust", "depends_on": ["big-item-S1"],
             "spec_text": "item: big-item-S2\nallowed_languages: rust\nOutcome: Part 2\nNon-goals: P1\nSketch: P2\nAcceptance: P2 passes"},
        ]
        created = retro.execute_split_item(self.store, "big-item", good_slices, retro_id="retro-1")
        self.assertEqual(created, ["big-item-S1", "big-item-S2"])
        parent = self.store.get_item("big-item")
        self.assertEqual(parent.status, "queued")
        self.assertIn("big-item-S1", parent.depends_on)
        self.assertIn("big-item-S2", parent.depends_on)
        s1 = self.store.get_item("big-item-S1")
        self.assertEqual(s1.spec_approved_by, "retro-split:retro-1")
        self.assertTrue(s1.requires_landed_dependencies)
