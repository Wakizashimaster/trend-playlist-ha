"""HA OS add-on: token-protected read-only preview and Monday schedule."""
import json
import hashlib
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/opt/trend")
# The add-on copies application modules here, while this worker runs from /worker.py.
# Make those modules importable by the read-only /playlist handler.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import review_policy as policy
DATA = Path("/config")
REPORT = DATA / "ha_preview_status.json"
os.environ["TREND_PLAYLIST_DATA"] = str(DATA)
TOKEN = json.loads(Path("/data/options.json").read_text()).get("api_token", "")
if len(TOKEN) < 24:
    sys.exit("Configure a random API token of at least 24 characters in add-on options")
# Explicit add-on opt-in. Default installation retains strict baseline checks.
if json.loads(Path("/data/options.json").read_text()).get("respect_manual_tidal_removals") is True:
    os.environ["TREND_PLAYLIST_MANUAL_REMOVALS"] = "YES"
    os.environ["TREND_PLAYLIST_REFILL"] = "YES"
else:
    os.environ.pop("TREND_PLAYLIST_MANUAL_REMOVALS", None)
    os.environ.pop("TREND_PLAYLIST_REFILL", None)
lock = threading.Lock()
request_lock = threading.Lock()
state = {"running": False, "last_run": None, "ok": None, "message": "Not run yet"}
if REPORT.exists():
    try:
        state.update(json.loads(REPORT.read_text()))
    except (OSError, ValueError):
        pass
state["running"] = False
# Stable, persisted completion identifiers let HA automations deduplicate notifications.

def run_preview():
    if not lock.acquire(blocking=False):
        return False
    request_lock.acquire()
    state["running"] = True
    state["ok"] = False
    state["preview_run_id"] = uuid.uuid4().hex
    try:
        (DATA / "phone_preview_plan.json").unlink(missing_ok=True)
        (DATA / "phone_candidate_pool.csv").unlink(missing_ok=True)
        (DATA / "phone_baseline_tracks.json").unlink(missing_ok=True)
        result = subprocess.run([sys.executable, str(ROOT / "auto_refresh.py"), "--preview"],
            cwd=ROOT, env={**os.environ, "TREND_PLAYLIST_PREVIEW_RUN": state["preview_run_id"]},
            capture_output=True, text=True, timeout=7200)
        state.update(last_run=datetime.now(ZoneInfo("Europe/London")).isoformat(),
            ok=result.returncode == 0, message=(result.stdout + "\n" + result.stderr)[-5000:])
        state["preview_result_at"] = state["last_run"]
        state["preview_result"] = "success" if result.returncode == 0 else "failed"
        if result.returncode == 0:
            preview = policy.load_preview(DATA, "ac2a24f5-a386-40cb-a637-ad9f89f32622", state["preview_run_id"])
            safety = policy.assess_plan(preview["original_ids"], preview["proposed_ids"])
            if not safety["normal_limits_passed"]:
                state["preview_result"] = "review_required"
        REPORT.write_text(json.dumps({k:v for k,v in state.items() if k != "running"}, indent=2))
    except Exception as exc:
        state.update(ok=False, message=str(exc), last_run=datetime.now(ZoneInfo("Europe/London")).isoformat())
        state["preview_result_at"] = state["last_run"]
        state["preview_result"] = "failed"
        REPORT.write_text(json.dumps({k:v for k,v in state.items() if k != "running"}, indent=2))
    finally:
        state["running"] = False
        request_lock.release()
        lock.release()
    return True

def run_publish(plan):
    if not lock.acquire(blocking=False):
        return False
    request_lock.acquire()
    state["running"] = True
    state["publish_status"] = "running"
    state["publish_started_at"] = datetime.now(ZoneInfo("Europe/London")).isoformat()
    try:
        path = DATA / "phone_publish_locked.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        os.replace(tmp, path)
        result = subprocess.run([sys.executable, str(ROOT / "phone_publish.py"), str(path)],
            cwd=ROOT, env=os.environ.copy(), capture_output=True, text=True, timeout=600)
        state["publish_status"] = "verified" if result.returncode == 0 else "failed"
        state["publish_message"] = (result.stdout + "\\n" + result.stderr)[-4000:]
        state["publish_result_at"] = datetime.now(ZoneInfo("Europe/London")).isoformat()
        state["published_at"] = state["publish_result_at"] if result.returncode == 0 else None
        if result.returncode == 0:
            state["ok"] = False  # Published proposal is no longer a valid preview.
        REPORT.write_text(json.dumps({k:v for k,v in state.items() if k != "running"}, indent=2))
    except Exception as exc:
        state["publish_status"] = "failed"
        state["publish_message"] = str(exc)
        state["publish_result_at"] = datetime.now(ZoneInfo("Europe/London")).isoformat()
        REPORT.write_text(json.dumps({k:v for k,v in state.items() if k != "running"}, indent=2))
    finally:
        state["running"] = False
        request_lock.release()
        lock.release()
    return True

def build_review():
    """Review a verified preview, including proposals above the normal limit."""
    import csv
    def rows(filename):
        path = DATA / filename
        if not path.exists():
            return []
        with path.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))
    if (DATA / "manual_reconciliation_pending.json").exists():
        return {"ready": False, "reason": "Manual reconciliation needs recovery"}
    if state.get("running") or state.get("ok") is not True:
        return {"ready": False, "reason": "No completed successful preview"}
    if not state.get("preview_run_id"):
        return {"ready": False, "reason": "Run a fresh preview after updating Trendee"}
    preview = policy.load_preview(DATA, "ac2a24f5-a386-40cb-a637-ad9f89f32622", state["preview_run_id"])
    baseline = json.loads((DATA / "auto_refresh_state.json").read_text())
    original = [str(x) for x in baseline["track_ids"]]
    matches = rows("match_report.csv")
    if not matches or any(row.get("status") != "matched" for row in matches):
        return {"ready": False, "reason": "Matching report incomplete"}
    proposed = [row["tidal_id"] for row in matches]
    if original != preview["original_ids"] or proposed != preview["proposed_ids"]:
        return {"ready": False, "reason": "Baseline or proposal changed; run a fresh preview"}
    if len(proposed) != len(set(proposed)):
        return {"ready": False, "reason": "Duplicate TIDAL IDs"}
    old, new = set(original), set(proposed)
    try:
        metadata = json.loads((DATA / "phone_baseline_tracks.json").read_text(encoding="utf-8"))
        if [str(x) for x in metadata["track_ids"]] != original:
            raise ValueError("baseline metadata mismatch")
        named_original = {str(r["tidal_id"]): {"tidal_id": str(r["tidal_id"]),
                          "artist": r["artist"], "title": r["title"]} for r in metadata["tracks"]}
    except (OSError, ValueError, KeyError, TypeError):
        named_original = {}
    removal = lambda tid: named_original.get(tid, {"tidal_id": tid})

    pool = rows("phone_candidate_pool.csv")
    pool_ids = [r["tidal_id"] for r in pool if r.get("tidal_id")]
    if not pool or pool_ids[:len(proposed)] != proposed:
        return {"ready": False, "reason": "Reserve pool missing or mismatched; rerun preview"}

    named = lambda row: {"artist": row["artist"], "title": row["title"], "tidal_id": row["tidal_id"]}
    proposal_id = policy.proposal_id(preview)
    try:
        saved = json.loads((DATA / "phone_review.json").read_text())
    except (OSError, ValueError):
        saved = {}
    decisions = saved.get("decisions", {}) if saved.get("proposal_id") == proposal_id else {}
    excluded = {tid for tid, action in decisions.items() if action in ("exclude", "block")}
    retained = {tid for tid, action in decisions.items() if action == "retain" and tid in old and tid not in new}
    revised = [removal(tid) for tid in original if tid in retained]
    seen = set(retained)
    for row in pool:
        tid = row["tidal_id"]
        if tid not in excluded and tid not in seen:
            revised.append(row)
            seen.add(tid)
        if len(revised) == 50:
            break
    revised_ids = {r["tidal_id"] for r in revised}
    zeitgeist = [named(r) for r in pool if decisions.get(r["tidal_id"]) == "zeitgeist"]
    # Zeitgeist intent is independent of the main playlist's revised inclusion.

    revised_track_ids = [r["tidal_id"] for r in revised]
    plan_hash = policy.plan_hash(original, revised_track_ids)
    safety = policy.assess_plan(original, revised_track_ids)
    approval = saved.get("approval", {}) if saved.get("proposal_id") == proposal_id else {}
    approved = policy.approval_matches(approval, proposal_id, original, revised_track_ids)
    try:
        preflight = json.loads((DATA / "phone_publish_preflight.json").read_text())
    except (OSError, ValueError):
        preflight = {}
    try:
        policy.require_preflight(preflight, approval, proposal_id, original, revised_track_ids)
        preflight_valid = approved
    except ValueError:
        preflight_valid = False
    return {"ready": True, "proposal_id": proposal_id, "decisions": decisions,
            "safety": safety, "original_track_ids": original,
            "publish_preflight_passed": preflight_valid,
            "publish_preflight_checked_at": preflight.get("checked_at") if preflight_valid else None,
            "plan_hash": plan_hash, "approval_recorded": approved,
            "publish_ready": approved and not state.get("running", False),
            "revised_track_ids": revised_track_ids,
            "zeitgeist_pending": zeitgeist,
            "approval_mode": approval.get("mode") if approved else None,
            "revised_count": len(revised),
            "revised_additions": [named(r) for r in revised if r["tidal_id"] not in old],
            "revised_removals": [removal(x) for x in original if x not in revised_ids],
            "replacement_count": sum(r["tidal_id"] not in proposed and r["tidal_id"] not in old for r in revised),
            "retained_count": sum(tid in revised_ids for tid in retained),
            "last_run": state["last_run"],
            "playlist_name": "Down with the Kids", "target": 50,
            "proposed_count": len(proposed),
            "additions": [named(r) for r in matches if r["tidal_id"] not in old],
            "removals": [removal(x) for x in original if x not in new],
            "unchanged": len(old & new),
            "review_candidates": [{"artist": r["artist"], "title": r["title"],
                                   "release_status": r.get("release_status", "")}
                                  for r in rows("review.csv")],
            "publish_enabled": False}

def scheduler():
    last_day = None
    while True:
        now = datetime.now(ZoneInfo("Europe/London"))
        if now.weekday() == 0 and now.hour == 8 and now.minute < 5 and last_day != now.date():
            last_day = now.date()
            threading.Thread(target=run_preview, daemon=True).start()
        time.sleep(30)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def respond(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def authorized(self):
        import hmac
        return hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + TOKEN)
    def do_GET(self):
        if not self.authorized():
            return self.respond(401, {"error": "unauthorized"})
        if self.path == "/status":
            return self.respond(200, dict(state))
        if self.path == "/playlist":
            try:
                from playlist_snapshot import read_playlist
                import trend_playlist as tp
                return self.respond(200, read_playlist(tp.SESSION_FILE))
            except Exception:
                # Fail closed; never return TIDAL credentials or raw exception details.
                return self.respond(503, {"error": "Playlist temporarily unavailable"})
        if self.path == "/review":
            try:
                return self.respond(200, build_review())
            except (OSError, ValueError, KeyError) as exc:
                return self.respond(503, {"ready": False, "reason": str(exc)})
        return self.respond(404, {"error": "not found"})
    def do_POST(self):
        # Serialize review/approval changes and their invalidation. The publisher
        # revalidates the same files under this lock before invoking TIDAL.
        if not request_lock.acquire(blocking=False):
            return self.respond(409, {"error": "another request is running"})
        try:
            return self.handle_post()
        finally:
            request_lock.release()

    def handle_post(self):
        if not self.authorized():
            return self.respond(401, {"error": "unauthorized"})
        if self.path == "/decision":
            if lock.locked():
                return self.respond(409, {"error": "preview running"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    return self.respond(400, {"error": "invalid request size"})
                payload = json.loads(self.rfile.read(size))
                review = build_review()
                if not review.get("ready") or payload.get("proposal_id") != review["proposal_id"]:
                    return self.respond(409, {"error": "stale proposal"})
                tid = str(payload.get("tidal_id", ""))
                action = payload.get("action")
                additions = {r["tidal_id"] for r in review["additions"]}
                removals = {r["tidal_id"] for r in review["removals"]}
                if not ((tid in additions and action in ("keep", "exclude", "zeitgeist", "block")) or
                        (tid in removals and action in ("retain", "remove"))):
                    return self.respond(400, {"error": "invalid selection"})
                if action == "block":
                    # A permanent song block is an explicit user action, not a
                    # temporary weekly exclusion. Persist it in the existing CSV.
                    if str(ROOT) not in sys.path:
                        sys.path.insert(0, str(ROOT))
                    import trend_playlist as tp
                    match = next((r for r in review["additions"] if r["tidal_id"] == tid), None)
                    if not match or not match.get("artist") or not match.get("title"):
                        return self.respond(409, {"error": "Cannot block a song without verified metadata"})
                    tp.add_blocks([tp.block_record(match["artist"], match["title"],
                                   reason="Blocked from Home Assistant phone review")])
                decisions = dict(review["decisions"])
                if action in ("keep", "remove"):
                    decisions.pop(tid, None)
                else:
                    decisions[tid] = action
                path = DATA / "phone_review.json"
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"proposal_id": review["proposal_id"], "decisions": decisions}, indent=2))
                os.replace(tmp, path)
                return self.respond(200, {"saved": True, "publish_enabled": False})
            except (ValueError, KeyError, OSError, TypeError) as exc:
                return self.respond(400, {"error": str(exc)})
        if self.path == "/approve":
            if lock.locked():
                return self.respond(409, {"error": "preview running"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    return self.respond(400, {"error": "invalid request"})
                payload = json.loads(self.rfile.read(size))
                review = build_review()
                if (not review.get("ready") or payload.get("proposal_id") != review["proposal_id"]
                        or payload.get("plan_hash") != review["plan_hash"]):
                    return self.respond(409, {"error": "proposal changed; review again"})
                mode = payload.get("mode")
                if mode not in ("custom", "everything", "catch_up"):
                    return self.respond(400, {"error": "invalid mode"})
                safety = review["safety"]
                if mode == "catch_up":
                    if (not safety["catch_up_required"] or
                            payload.get("confirmation") != policy.CATCH_UP_CONFIRMATION):
                        return self.respond(409, {"error": "Explicit catch-up confirmation required; retention must pass"})
                elif not safety["normal_limits_passed"]:
                    return self.respond(409, {"error": safety["reason"]})
                if mode == "everything" and review["decisions"]:
                    return self.respond(409, {"error": "Clear individual choices before Approve Everything"})
                path = DATA / "phone_review.json"
                record = {"proposal_id": review["proposal_id"], "decisions": review["decisions"],
                          "approval": {"proposal_id": review["proposal_id"],
                                       "original_ids": review["original_track_ids"],
                                       "plan_hash": review["plan_hash"], "mode": mode,
                                       "confirmation": payload.get("confirmation") if mode == "catch_up" else None,
                                       "track_ids": review["revised_track_ids"],
                                       "recorded_at": datetime.now(ZoneInfo("Europe/London")).isoformat(),
                                       "publish_enabled": False}}
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(record, indent=2))
                os.replace(tmp, path)
                return self.respond(200, {"approval_recorded": True, "publish_enabled": False})
            except (ValueError, KeyError, OSError, TypeError) as exc:
                return self.respond(400, {"error": str(exc)})
        if self.path == "/publish_commit":
            if lock.locked():
                return self.respond(409, {"error": "another operation is running"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    return self.respond(400, {"error": "invalid request"})
                payload = json.loads(self.rfile.read(size))
                review = build_review()
                if not review.get("ready") or not review.get("approval_recorded"):
                    return self.respond(409, {"error": "Valid approval required"})
                if (payload.get("proposal_id") != review["proposal_id"] or
                        payload.get("plan_hash") != review["plan_hash"]):
                    return self.respond(409, {"error": "Stale approval"})
                saved = json.loads((DATA / "phone_review.json").read_text())
                approval = saved["approval"]
                if approval.get("track_ids") != review["revised_track_ids"]:
                    return self.respond(409, {"error": "Approved track sequence changed"})
                preflight = json.loads((DATA / "phone_publish_preflight.json").read_text())
                policy.require_preflight(preflight, approval, review["proposal_id"],
                                         review["original_track_ids"], review["revised_track_ids"])
                if (preflight.get("approval_recorded_at") != approval.get("recorded_at") or
                        preflight.get("proposal_id") != review["proposal_id"] or
                        preflight.get("plan_hash") != review["plan_hash"] or
                        preflight.get("status") != "preflight_only" or
                        preflight.get("proposed_ids") != review["revised_track_ids"]):
                    return self.respond(409, {"error": "Run publish safety check again"})
                if (DATA / "manual_reconciliation_pending.json").exists():
                    return self.respond(409, {"error": "Unresolved manual reconciliation"})
                baseline = json.loads((DATA / "auto_refresh_state.json").read_text())
                original = [str(x) for x in baseline["track_ids"]]
                if original != preflight.get("original_ids"):
                    return self.respond(409, {"error": "Baseline changed since preflight"})
                journal_path = DATA / "phone_publish_journal.json"
                if journal_path.exists():
                    journal = json.loads(journal_path.read_text())
                    if journal.get("status") != "verified":
                        return self.respond(409, {"error": "Unresolved publishing attempt; manual recovery required"})
                    if journal.get("proposal_id") == review["proposal_id"]:
                        return self.respond(409, {"error": "This proposal was already published"})
                plan = {"proposal_id": review["proposal_id"], "playlist_id": "ac2a24f5-a386-40cb-a637-ad9f89f32622",
                        "plan_hash": review["plan_hash"],
                        "original_ids": original, "proposed_ids": review["revised_track_ids"]}
                threading.Thread(target=run_publish, args=(plan,), daemon=True).start()
                return self.respond(202, {"started": True, "message": "Publishing started; monitor preview sensor"})
            except Exception as exc:
                return self.respond(409, {"error": str(exc)})
        if self.path == "/publish":
            # Explicitly dry-run only until the in-place mutation path is tested.
            if lock.locked():
                return self.respond(409, {"error": "preview running"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2048:
                    return self.respond(400, {"error": "invalid request"})
                payload = json.loads(self.rfile.read(size))
                review = build_review()
                if not review.get("ready") or not review.get("approval_recorded"):
                    return self.respond(409, {"error": "A valid approval is required"})
                if (payload.get("proposal_id") != review["proposal_id"] or
                        payload.get("plan_hash") != review["plan_hash"]):
                    return self.respond(409, {"error": "Approved proposal changed"})
                if str(ROOT) not in sys.path:
                    sys.path.insert(0, str(ROOT))
                import auto_refresh
                baseline = json.loads((DATA / "auto_refresh_state.json").read_text())
                original = [str(x) for x in baseline["track_ids"]]
                if baseline.get("playlist_id") not in (None, auto_refresh.PLAYLIST_ID):
                    return self.respond(409, {"error": "Protected playlist identity mismatch"})
                auto_refresh.verify_live_baseline(original)
                proposed = review["revised_track_ids"]
                if not proposed or len(set(proposed)) != len(proposed):
                    return self.respond(409, {"error": "Invalid reviewed track sequence"})
                approval = json.loads((DATA / "phone_review.json").read_text())["approval"]
                policy.require_publish_approval(approval, review["proposal_id"], original, proposed)
                record = {"proposal_id": review["proposal_id"], "plan_hash": review["plan_hash"],
                          "approval_recorded_at": approval["recorded_at"],
                          "approval_mode": approval["mode"],
                          "original_ids": original, "proposed_ids": proposed,
                          "checked_at": datetime.now(ZoneInfo("Europe/London")).isoformat(),
                          "status": "preflight_only", "mutated": False}
                path = DATA / "phone_publish_preflight.json"
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(record, indent=2))
                os.replace(tmp, path)
                return self.respond(200, {"preflight_passed": True, "published": False,
                                          "message": "Live baseline verified; publishing remains disabled"})
            except Exception as exc:
                return self.respond(409, {"error": str(exc), "published": False})
        if self.path != "/preview":
            return self.respond(404, {"error": "not found"})
        if lock.locked():
            return self.respond(409, {"error": "preview already running"})
        threading.Thread(target=run_preview, daemon=True).start()
        return self.respond(202, {"started": True})

threading.Thread(target=scheduler, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", 8099), Handler).serve_forever()

