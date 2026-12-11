"""Offline behavior tests; no worker server, credentials or TIDAL connection."""
import ast
import csv
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from datetime import timezone
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "trend_playlist_preview/app"
sys.path.insert(0, str(APP))
import review_policy as policy
import auto_refresh as ar

BASE = [str(i) for i in range(1, 51)]
PLAYLIST = ar.PLAYLIST_ID


class CatchUpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.proposed = BASE[:32] + [str(i) for i in range(51, 69)]
        self.write_preview(self.proposed)
        # Select definitions only: never evaluate worker startup or open a socket.
        tree = ast.parse((ROOT / "trend_playlist_preview/worker.py").read_text(encoding="utf-8"))
        tree.body = [n for n in tree.body if isinstance(
            n, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.ClassDef))]
        self.worker = {"__name__": "worker_under_test"}
        exec(compile(tree, "worker_under_test", "exec"), self.worker)
        self.worker.update(DATA=self.data, ROOT=APP, REPORT=self.data / "ha_preview_status.json",
                           TOKEN="test-token-" * 4, lock=threading.Lock(),
                           request_lock=threading.Lock(), ZoneInfo=lambda _: timezone.utc,
                           state={"ok": True, "running": False, "preview_run_id": "run-1",
                                  "last_run": "2026-12-11T08:44:35+00:00"})

    def write_preview(self, proposed, run_id="run-1"):
        self.proposed = proposed
        (self.data / "auto_refresh_state.json").write_text(json.dumps(
            {"playlist_id": PLAYLIST, "playlist_name": "Down with the Kids", "track_ids": BASE}))
        (self.data / "phone_baseline_tracks.json").write_text(json.dumps(
            {"track_ids": BASE, "tracks": [self.track(tid) for tid in BASE]}))
        for filename in ("match_report.csv", "phone_candidate_pool.csv"):
            with (self.data / filename).open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, ["tidal_id", "artist", "title", "status"])
                writer.writeheader()
                writer.writerows([{**self.track(tid), "status": "matched"} for tid in proposed])
        preview = {"status": "reviewable", "playlist_id": PLAYLIST, "run_id": run_id,
                   "original_ids": BASE, "proposed_ids": proposed, "market_rows": 50,
                   "match_report_hash": policy.file_hash(self.data / "match_report.csv"),
                   "candidate_pool_hash": policy.file_hash(self.data / "phone_candidate_pool.csv")}
        (self.data / "phone_preview_plan.json").write_text(json.dumps(preview))

    @staticmethod
    def track(tid):
        return {"tidal_id": tid, "artist": "Artist " + tid, "title": "Track " + tid}

    def review(self):
        return self.worker["build_review"]()

    def post(self, path, payload):
        handler = object.__new__(self.worker["Handler"])
        raw = json.dumps(payload).encode()
        handler.path = path
        handler.headers = {"Content-Length": str(len(raw)),
                           "Authorization": "Bearer " + self.worker["TOKEN"]}
        handler.rfile = io.BytesIO(raw)
        handler.respond = lambda code, data: (code, data)
        return handler.do_POST()

    def approve(self, mode="catch_up", confirmation=policy.CATCH_UP_CONFIRMATION):
        review = self.review()
        return self.post("/approve", {"proposal_id": review["proposal_id"],
            "plan_hash": review["plan_hash"], "mode": mode, "confirmation": confirmation})

    def preflight(self):
        review = self.review()
        with patch.object(ar, "verify_live_baseline") as verify:
            result = self.post("/publish", {"proposal_id": review["proposal_id"],
                                           "plan_hash": review["plan_hash"]})
            verify.assert_called_once_with(BASE)
        return result

    def publisher(self):
        fake_tidal = types.ModuleType("tidalapi")
        fake_tidal.Session = MagicMock()
        playlist = MagicMock()
        playlist.id, playlist.name = PLAYLIST, "Down with the Kids"
        session = fake_tidal.Session.return_value
        session.login_session_file.return_value = True
        session.user.playlists.return_value = [playlist]
        spec = importlib.util.spec_from_file_location("publisher_under_test", APP / "phone_publish.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"tidalapi": fake_tidal}):
            spec.loader.exec_module(module)
        module.DATA, module.JOURNAL = self.data, self.data / "phone_publish_journal.json"
        return module, fake_tidal

    def locked_plan(self):
        review = self.review()
        path = self.data / "locked.json"
        path.write_text(json.dumps({"playlist_id": PLAYLIST, "proposal_id": review["proposal_id"],
            "plan_hash": review["plan_hash"], "original_ids": BASE,
            "proposed_ids": review["revised_track_ids"]}))
        return path

    def test_large_preview_is_reviewable_and_not_approved(self):
        review = self.review()
        self.assertTrue(review["ready"])
        self.assertTrue(review["safety"]["catch_up_required"])
        self.assertEqual(len(review["revised_additions"]), 18)
        self.assertEqual(len(review["revised_removals"]), 18)
        self.assertFalse(review["approval_recorded"])
        self.assertFalse(review["publish_preflight_passed"])

    def test_normal_and_unattended_limits_remain_unchanged(self):
        with self.assertRaisesRegex(RuntimeError, "changes too many"):
            ar.verify_plan(BASE, self.proposed, 50)
        self.assertTrue(ar.verify_plan(BASE, self.proposed, 50, review_only=True)["catch_up_required"])
        self.assertEqual(self.approve("custom")[0], 409)
        self.assertEqual(self.approve("everything")[0], 409)

    def test_catch_up_requires_exact_confirmation(self):
        self.assertEqual(self.approve(confirmation="yes")[0], 409)
        self.assertFalse((self.data / "phone_review.json").exists())
        self.assertEqual(self.approve()[0], 200)
        self.assertTrue(self.review()["approval_recorded"])
        self.assertFalse(self.review()["publish_preflight_passed"])

    def test_catch_up_cannot_override_retention(self):
        self.write_preview(BASE[:29] + [str(i) for i in range(51, 72)])
        self.assertTrue(self.review()["ready"])
        self.assertFalse(self.review()["safety"]["retention_passed"])
        self.assertFalse(self.review()["safety"]["catch_up_required"])
        self.assertEqual(self.approve()[0], 409)

    def test_normal_small_plan_uses_normal_approval(self):
        self.write_preview(BASE[:38] + [str(i) for i in range(51, 63)])
        self.assertFalse(self.review()["safety"]["catch_up_required"])
        self.assertEqual(self.approve()[0], 409)
        self.assertEqual(self.approve("custom")[0], 200)
        self.assertTrue(self.review()["approval_recorded"])

    def test_decision_change_invalidates_approval_and_preflight(self):
        self.approve()
        self.assertEqual(self.preflight()[0], 200)
        self.assertTrue(self.review()["publish_preflight_passed"])
        review = self.review()
        self.assertEqual(self.post("/decision", {"proposal_id": review["proposal_id"],
            "tidal_id": "33", "action": "retain"})[0], 200)
        self.assertFalse(self.review()["approval_recorded"])
        self.assertFalse(self.review()["publish_preflight_passed"])

    def test_reapproval_requires_new_preflight(self):
        self.approve()
        self.preflight()
        self.approve()
        self.assertFalse(self.review()["publish_preflight_passed"])

    def test_stale_run_or_modified_files_never_become_reviewable(self):
        self.worker["state"]["preview_run_id"] = "different-run"
        with self.assertRaises(ValueError):
            self.review()
        self.worker["state"]["preview_run_id"] = "run-1"
        with (self.data / "match_report.csv").open("a") as stream:
            stream.write("corrupt")
        with self.assertRaisesRegex(ValueError, "files changed"):
            self.review()

    def test_legacy_failed_preview_requires_a_fresh_run(self):
        self.worker["state"].pop("preview_run_id")
        self.assertFalse(self.review()["ready"])

    def test_duplicate_and_empty_sequences_fail_even_for_review(self):
        for proposed in ([], BASE[:-1] + [BASE[0]], [""] + BASE[1:], BASE + ["51"]):
            with self.subTest(proposed=proposed), self.assertRaises(ValueError):
                ar.verify_plan(BASE, proposed, 50, review_only=True)

    def test_source_health_minimum_is_not_overridden(self):
        with self.assertRaisesRegex(RuntimeError, "independently chart-sourced"):
            ar.verify_plan(BASE, self.proposed, 24, review_only=True)

    def test_busy_request_cannot_change_approval(self):
        self.worker["request_lock"].acquire()
        try:
            self.assertEqual(self.approve()[0], 409)
            self.assertFalse((self.data / "phone_review.json").exists())
        finally:
            self.worker["request_lock"].release()

    def test_invalid_token_cannot_approve(self):
        handler = object.__new__(self.worker["Handler"])
        handler.headers = {"Authorization": "Bearer wrong"}
        handler.respond = lambda code, data: (code, data)
        self.assertEqual(handler.do_POST()[0], 401)

    def test_failed_preview_removes_old_artifact_and_releases_locks(self):
        failed = types.SimpleNamespace(returncode=1, stdout="", stderr="source failed")
        with patch.object(self.worker["subprocess"], "run", return_value=failed):
            self.worker["run_preview"]()
        self.assertFalse((self.data / "phone_preview_plan.json").exists())
        self.assertFalse(self.review()["ready"])
        self.assertFalse(self.worker["lock"].locked())
        self.assertFalse(self.worker["request_lock"].locked())

    def test_zero_exit_without_verified_artifact_is_not_success(self):
        result = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(self.worker["subprocess"], "run", return_value=result):
            self.worker["run_preview"]()
        self.assertFalse(self.worker["state"]["ok"])
        self.assertEqual(self.worker["state"]["preview_result"], "failed")

    def test_verified_large_preview_is_reported_as_review_required(self):
        def offline_preview(*args, **kwargs):
            self.write_preview(self.proposed, kwargs["env"]["TREND_PLAYLIST_PREVIEW_RUN"])
            return types.SimpleNamespace(returncode=0, stdout="Review required", stderr="")
        with patch.object(self.worker["subprocess"], "run", side_effect=offline_preview):
            self.worker["run_preview"]()
        self.assertTrue(self.worker["state"]["ok"])
        self.assertEqual(self.worker["state"]["preview_result"], "review_required")
        self.assertTrue(self.review()["ready"])

    def test_preview_pipeline_records_large_plan_only_after_live_verification(self):
        self.run_preview_pipeline()
        artifact = policy.load_preview(self.data, PLAYLIST, "pipeline-run")
        self.assertEqual(artifact["proposed_ids"], self.proposed)
        self.assertFalse(policy.assess_plan(BASE, artifact["proposed_ids"])["normal_limits_passed"])
        with self.assertRaisesRegex(RuntimeError, "live drift"):
            self.run_preview_pipeline(final_drift=True)
        self.assertFalse((self.data / "phone_preview_plan.json").exists())

    def run_preview_pipeline(self, final_drift=False):
        import contextlib
        review_path = self.data / "review.csv"
        with review_path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, ["artist", "title", "signals"])
            writer.writeheader()
            writer.writerows({"artist": "Artist", "title": str(i),
                              "signals": "chart#1 apple#1"} for i in range(25))
        approved_path = self.data / "approved.csv"
        with approved_path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, ["tidal_id", "artist", "title"])
            writer.writeheader()
            writer.writerows(self.track(tid) for tid in self.proposed)
        reconciliation = types.SimpleNamespace(removed_ids=[], added_ids=[],
                                               restored_ids=[], reordered=False)
        fake_tidal = types.ModuleType("tidalapi")
        fake_tidal.Session = MagicMock(side_effect=RuntimeError("offline metadata test"))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, {"tidalapi": fake_tidal}))
            stack.enter_context(patch.dict(ar.os.environ, {
                "TREND_PLAYLIST_MANUAL_REMOVALS": "YES", "TREND_PLAYLIST_REFILL": "YES",
                "TREND_PLAYLIST_PREVIEW_RUN": "pipeline-run"}))
            for obj, name, value in ((ar.tp, "DATA", self.data),
                    (ar.tp, "REVIEW", review_path), (ar.tp, "APPROVED", approved_path),
                    (ar.tp, "MATCH_REPORT", self.data / "match_report.csv"),
                    (ar, "STATE", self.data / "auto_refresh_state.json")):
                stack.enter_context(patch.object(obj, name, value))
            stack.enter_context(patch.object(ar, "inspect_manual_edits", return_value=(reconciliation, {})))
            stack.enter_context(patch.object(ar, "verify_source_health"))
            verify = stack.enter_context(patch.object(ar, "verify_live_baseline",
                side_effect=[None, RuntimeError("live drift")] if final_drift else None))
            stack.enter_context(patch.object(ar, "run"))
            stack.enter_context(patch.object(ar.tp, "manual_excluded_track_ids", return_value=set()))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            ar.main(preview=True)
            self.assertEqual(verify.call_count, 2)

    def test_publish_rejects_missing_preflight_before_tidal(self):
        self.approve()
        module, fake = self.publisher()
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"):
            with self.assertRaises(FileNotFoundError):
                module.publish(self.locked_plan())
        fake.Session.assert_not_called()

    def test_publish_rejects_stale_approval_before_tidal(self):
        self.approve()
        self.preflight()
        plan = self.locked_plan()
        record = json.loads((self.data / "phone_review.json").read_text())
        record["approval"]["track_ids"] = list(reversed(self.proposed))
        (self.data / "phone_review.json").write_text(json.dumps(record))
        module, fake = self.publisher()
        with self.assertRaisesRegex(ValueError, "exact baseline"):
            module.publish(plan)
        fake.Session.assert_not_called()

    def test_publish_rejects_baseline_changes_before_tidal(self):
        self.approve()
        self.preflight()
        plan = self.locked_plan()
        (self.data / "auto_refresh_state.json").write_text(json.dumps({"track_ids": list(reversed(BASE))}))
        module, fake = self.publisher()
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"):
            with self.assertRaisesRegex(RuntimeError, "Baseline changed"):
                module.publish(plan)
        fake.Session.assert_not_called()

    def test_publish_rejects_pending_recovery_before_tidal(self):
        self.approve()
        self.preflight()
        plan = self.locked_plan()
        (self.data / "phone_publish_journal.json").write_text('{"status":"needs_manual_recovery"}')
        module, fake = self.publisher()
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"):
            with self.assertRaisesRegex(RuntimeError, "prior publishing"):
                module.publish(plan)
        fake.Session.assert_not_called()

    def test_live_drift_prevents_mutation(self):
        self.approve()
        self.preflight()
        module, _ = self.publisher()
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"), \
                patch.object(module.tp, "read_playlist_ids", return_value=BASE[:-1]), \
                patch.object(module.tp, "update_playlist_in_place") as mutate:
            with self.assertRaisesRegex(RuntimeError, "Live playlist changed"):
                module.publish(self.locked_plan())
            mutate.assert_not_called()

    def test_wrong_playlist_identity_cannot_publish(self):
        self.approve()
        self.preflight()
        module, fake = self.publisher()
        fake.Session.return_value.user.playlists.return_value[0].name = "Renamed playlist"
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"), \
                patch.object(module.tp, "update_playlist_in_place") as mutate:
            with self.assertRaisesRegex(RuntimeError, "missing or renamed"):
                module.publish(self.locked_plan())
            mutate.assert_not_called()

    def test_verified_journal_prevents_replaying_same_catch_up(self):
        self.approve()
        self.preflight()
        plan = self.locked_plan()
        module, fake = self.publisher()
        module.JOURNAL.write_text(json.dumps({"status": "verified",
                                            "proposal_id": self.review()["proposal_id"]}))
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"):
            with self.assertRaisesRegex(RuntimeError, "already been published"):
                module.publish(plan)
        fake.Session.assert_not_called()

    def test_exact_catch_up_is_published_once_with_mocked_tidal(self):
        self.approve()
        self.assertEqual(self.preflight()[0], 200)
        plan = self.locked_plan()
        module, _ = self.publisher()
        with patch.object(ar, "STATE", self.data / "auto_refresh_state.json"), \
                patch.object(module.tp, "read_playlist_ids", side_effect=[BASE, self.proposed]), \
                patch.object(module.tp, "update_playlist_in_place", return_value=self.data / "snapshot") as mutate:
            module.publish(plan)
            mutate.assert_called_once()
            self.assertEqual(json.loads(module.JOURNAL.read_text())["status"], "verified")
            with self.assertRaises(RuntimeError):
                module.publish(plan)
            mutate.assert_called_once()


if __name__ == "__main__":
    unittest.main()
