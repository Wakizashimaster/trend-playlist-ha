"""Shared review and publish checks. Catch-up never changes normal thresholds."""
import hashlib
import json

MIN_TRACKS = 20
MIN_RETENTION = 0.60
MAX_CHANGED_FRACTION = 0.50
CATCH_UP_CONFIRMATION = "APPROVE THIS CATCH-UP PLAN"


def assess_plan(original, proposed):
    """Reject invalid sequences; report reviewable change-limit failures."""
    for label, ids in (("baseline", original), ("proposal", proposed)):
        if (not isinstance(ids, list) or len(ids) < MIN_TRACKS
                or any(not isinstance(tid, str) or not tid for tid in ids)
                or len(ids) != len(set(ids))):
            raise ValueError(f"Invalid {label}: require distinct, nonempty track IDs")
    if len(proposed) > 50:
        raise ValueError("Proposal exceeds 50 tracks")
    old, new = set(original), set(proposed)
    retained = len(old & new)
    retention = retained / len(old)
    changed = len(old ^ new) / max(len(old), len(new))
    retention_ok = retention >= MIN_RETENTION
    changes_ok = changed <= MAX_CHANGED_FRACTION
    return {"added": [tid for tid in proposed if tid not in old],
            "removed": [tid for tid in original if tid not in new],
            "retained": retained, "retention": retention,
            "changed_fraction": changed, "retention_passed": retention_ok,
            "normal_limits_passed": retention_ok and changes_ok,
            "catch_up_required": retention_ok and not changes_ok,
            "reason": ("Retain more existing tracks: at least 60% must remain"
                       if not retention_ok else
                       "Change count exceeds the normal limit; exact catch-up approval required"
                       if not changes_ok else "Normal change limits passed")}


def plan_hash(original, proposed):
    return hashlib.sha256(json.dumps(
        {"original_ids": original, "proposed_ids": proposed},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def approval_matches(approval, proposal_id, original, proposed):
    safety = assess_plan(original, proposed)
    if not isinstance(approval, dict):
        return False
    mode = approval.get("mode")
    if (approval.get("proposal_id") != proposal_id
            or approval.get("plan_hash") != plan_hash(original, proposed)
            or approval.get("original_ids") != original
            or approval.get("track_ids") != proposed
            or not approval.get("recorded_at")):
        return False
    if mode == "catch_up":
        return (safety["catch_up_required"]
                and approval.get("confirmation") == CATCH_UP_CONFIRMATION)
    return mode in ("custom", "everything") and safety["normal_limits_passed"]


def require_publish_approval(approval, proposal_id, original, proposed):
    if not approval_matches(approval, proposal_id, original, proposed):
        raise ValueError("Valid approval for this exact baseline and track sequence required")


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def proposal_id(preview):
    return hashlib.sha256(json.dumps(
        {key: preview[key] for key in ("run_id", "original_ids", "proposed_ids")},
        sort_keys=True).encode()).hexdigest()[:20]


def load_preview(data, playlist_id, run_id=None):
    preview = json.loads((data / "phone_preview_plan.json").read_text(encoding="utf-8"))
    if (not isinstance(preview, dict)
            or preview.get("status") != "reviewable"
            or preview.get("playlist_id") != playlist_id
            or not preview.get("run_id")
            or (run_id is not None and preview["run_id"] != run_id)
            or not isinstance(preview.get("market_rows"), int)
            or preview["market_rows"] < 25):
        raise ValueError("No verified preview for the current run; run a fresh preview")
    assess_plan(preview["original_ids"], preview["proposed_ids"])
    for filename, key in (("match_report.csv", "match_report_hash"),
                          ("phone_candidate_pool.csv", "candidate_pool_hash")):
        if preview.get(key) != file_hash(data / filename):
            raise ValueError("Preview files changed; run a fresh preview")
    return preview


def require_preflight(preflight, approval, proposal, original, proposed):
    require_publish_approval(approval, proposal, original, proposed)
    if (not isinstance(preflight, dict)
            or preflight.get("status") != "preflight_only"
            or preflight.get("proposal_id") != proposal
            or preflight.get("plan_hash") != plan_hash(original, proposed)
            or preflight.get("approval_recorded_at") != approval["recorded_at"]
            or preflight.get("approval_mode") != approval["mode"]
            or preflight.get("original_ids") != original
            or preflight.get("proposed_ids") != proposed):
        raise ValueError("Run the publish safety check again for this exact approval")
