#!/usr/bin/env python3
"""Integrity gate for live-input writes (findings F1 + F2, 2026-12-20).

Paper-only system; v1.4.1 model/calibration/thresholds are frozen. This
module changes NO probability math. It only decides whether a write may
touch a LIVE input file (calibration pin/params, btc_15m_last_year.csv,
session_stats.json, probability_quality_params.json + reports) or must
go to a clearly-labeled ``*.staging`` file the live bot never reads.

Authorization convention (same for every gated write; DISABLED by default)
--------------------------------------------------------------------------
A live write requires BOTH deliberate artifacts, in the live directory:

1. Enable switch (either):
     env  PROPHET_INTEGRITY_WRITE_ENABLE=1
     or   flag file  .integrity_write_enabled   (next to the live file)
2. Approval marker file  integrity_approval.json  (next to the live file;
   override path with env PROPHET_INTEGRITY_APPROVAL_MARKER) containing:
     {
       "approver": "<identity, e.g. the owner>",
       "scope": "<one scope below>",
       "candidate_hash": "<sha256 hex binding the approval>",
       "approved_at": "<ISO-8601 timestamp>"
     }
   A boolean flag (e.g. calibration.py --owner-approved) is NEVER enough.

Scopes and their candidate_hash binding:
  calibration_apply          sha256(canonical JSON of the candidate params
                             dict; calibration.candidate_hash() / the
                             BLOCKED message prints it for the approver)
  btc_15m_history_refresh    sha256("scope:btc_15m_history_refresh")
  session_stats_rebuild      sha256("scope:session_stats_rebuild")
  probability_quality_refresh sha256("scope:probability_quality_refresh")
(Refresh outputs are not known before fetching/computing, so their marker
binds to the exact scope instead of to output bytes; a marker for one
scope cannot authorize another.)

Without both artifacts the write is rejected (calibration apply) or
redirected to ``<live file>.staging`` (data refreshes, so research still
works). Authorized live writes are atomic (tmp + os.replace) and append
an audit entry (who/when/scope/file sha256 before+after) to
integrity_audit_log.jsonl next to the live file.

Create a marker deliberately, e.g.:
  python3 integrity_gate.py --make-marker --approver the owner \
      --scope session_stats_rebuild
  python3 integrity_gate.py --make-marker --approver the owner \
      --scope calibration_apply --candidate-hash <hash from BLOCKED msg>
The helper never creates the enable switch; set the env var or touch
.integrity_write_enabled separately, and remove both after the write.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone

ENABLE_ENV = "PROPHET_INTEGRITY_WRITE_ENABLE"
MARKER_ENV = "PROPHET_INTEGRITY_APPROVAL_MARKER"
ENABLE_FLAG_NAME = ".integrity_write_enabled"
MARKER_NAME = "integrity_approval.json"
AUDIT_LOG_NAME = "integrity_audit_log.jsonl"

SCOPE_CALIBRATION_APPLY = "calibration_apply"
SCOPE_BTC_HISTORY = "btc_15m_history_refresh"
SCOPE_SESSION_STATS = "session_stats_rebuild"
SCOPE_PROBABILITY_QUALITY = "probability_quality_refresh"
SCOPES = (SCOPE_CALIBRATION_APPLY, SCOPE_BTC_HISTORY,
          SCOPE_SESSION_STATS, SCOPE_PROBABILITY_QUALITY)


def scope_candidate_hash(scope: str) -> str:
    """Candidate hash binding a refresh marker to its exact scope."""
    return hashlib.sha256(f"scope:{scope}".encode()).hexdigest()


def params_candidate_hash(params: dict) -> str:
    """Candidate hash binding a calibration marker to the exact params."""
    canon = json.dumps(params, sort_keys=True, separators=(",", ":"),
                       default=str)
    return hashlib.sha256(canon.encode()).hexdigest()


def sha256_file(path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def staging_path(path) -> str:
    return str(path) + ".staging"


def _marker_path(base_dir) -> str:
    override = os.environ.get(MARKER_ENV)
    if override:
        return override
    return os.path.join(str(base_dir), MARKER_NAME)


def check_authorization(base_dir, scope: str,
                        candidate_hash: str | None = None):
    """Return (authorized: bool, reason: str, marker: dict | None).

    Both the enable switch AND a well-formed, scope- and hash-matching
    approval marker are required. Fails closed on any doubt.
    """
    if candidate_hash is None:
        candidate_hash = scope_candidate_hash(scope)
    enabled = (os.environ.get(ENABLE_ENV) == "1"
               or os.path.exists(os.path.join(str(base_dir),
                                              ENABLE_FLAG_NAME)))
    if not enabled:
        return (False,
                f"live writes disabled by default: set {ENABLE_ENV}=1 or "
                f"create {ENABLE_FLAG_NAME} in {base_dir} (plus approval "
                f"marker) to authorize scope={scope}", None)
    mpath = _marker_path(base_dir)
    try:
        with open(mpath) as f:
            marker = json.load(f)
    except Exception as e:
        return (False,
                f"approval marker missing/unreadable at {mpath} "
                f"({type(e).__name__}); a boolean flag alone never "
                f"authorizes scope={scope}", None)
    if not isinstance(marker, dict):
        return False, f"approval marker at {mpath} is not a JSON object", None
    approver = marker.get("approver")
    if not isinstance(approver, str) or not approver.strip():
        return False, "approval marker lacks a non-empty 'approver' identity", None
    approved_at = marker.get("approved_at")
    try:
        datetime.fromisoformat(str(approved_at).replace("Z", "+00:00"))
    except Exception:
        return False, "approval marker lacks a parseable ISO 'approved_at'", None
    scopes = marker.get("scopes") or [marker.get("scope")]
    if scope not in scopes:
        return (False,
                f"approval marker scope {scopes!r} does not authorize "
                f"scope={scope}", None)
    if marker.get("candidate_hash") != candidate_hash:
        return (False,
                f"approval marker candidate_hash does not match this "
                f"candidate (expected {candidate_hash}); approval is bound "
                f"to the exact candidate/scope", None)
    return True, f"authorized by {approver} for scope={scope}", marker


def atomic_write(path, data) -> None:
    """Write bytes/str atomically: tmp file in same dir + os.replace."""
    path = str(path)
    if isinstance(data, str):
        data = data.encode()
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_json(path, obj, indent=2) -> str:
    text = json.dumps(obj, indent=indent) + "\n"
    atomic_write(path, text)
    return text


def append_audit(base_dir, scope: str, marker: dict | None,
                 files_before_after: dict, detail: dict | None = None) -> str:
    """Append one audit entry to integrity_audit_log.jsonl in base_dir.

    files_before_after: {path: (sha256_before_or_None, sha256_after)}.
    """
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": scope,
        "approver": (marker or {}).get("approver"),
        "marker_approved_at": (marker or {}).get("approved_at"),
        "candidate_hash": (marker or {}).get("candidate_hash"),
        "files": {
            os.path.basename(str(p)): {"path": str(p),
                                       "sha256_before": before,
                                       "sha256_after": after}
            for p, (before, after) in files_before_after.items()
        },
        "detail": detail or {},
    }
    log_path = os.path.join(str(base_dir), AUDIT_LOG_NAME)
    with open(log_path, "a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    return log_path


def write_gated(base_dir, scope: str, targets: dict,
                candidate_hash: str | None = None,
                detail: dict | None = None):
    """Write {live_path: bytes|str} live if authorized, else to staging.

    Returns (authorized, reason, written_paths). Authorized writes are
    atomic and audit-logged with before/after hashes; unauthorized
    writes go to ``<live>.staging`` only and are clearly reported by
    the caller. Live files are never touched when unauthorized.
    """
    authorized, reason, marker = check_authorization(
        base_dir, scope, candidate_hash)
    written = []
    if authorized:
        before = {p: sha256_file(p) for p in targets}
        for path, data in targets.items():
            atomic_write(path, data)
            written.append(str(path))
        append_audit(base_dir, scope, marker,
                     {p: (before[p], sha256_file(p)) for p in targets},
                     detail=detail)
    else:
        for path, data in targets.items():
            sp = staging_path(path)
            atomic_write(sp, data)
            written.append(sp)
    return authorized, reason, written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--make-marker", action="store_true",
                    help="write integrity_approval.json (deliberate act; "
                         "does NOT create the enable switch)")
    ap.add_argument("--approver", help="approver identity, e.g. the owner")
    ap.add_argument("--scope", choices=SCOPES)
    ap.add_argument("--candidate-hash",
                    help="required for calibration_apply; defaults to the "
                         "scope hash for refresh scopes")
    ap.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)),
                    help="live directory (default: this file's directory)")
    ap.add_argument("--status", action="store_true",
                    help="report whether a scope is currently authorized")
    args = ap.parse_args(argv)
    if args.make_marker:
        if not args.approver or not args.scope:
            ap.error("--make-marker requires --approver and --scope")
        ch = args.candidate_hash
        if ch is None:
            if args.scope == SCOPE_CALIBRATION_APPLY:
                ap.error("calibration_apply requires --candidate-hash "
                         "(printed by calibration.py's BLOCKED message)")
            ch = scope_candidate_hash(args.scope)
        marker = {"approver": args.approver, "scope": args.scope,
                  "candidate_hash": ch,
                  "approved_at": datetime.now(timezone.utc).isoformat()}
        path = os.path.join(args.dir, MARKER_NAME)
        atomic_write_json(path, marker)
        print(f"wrote {path}: {json.dumps(marker)}")
        print(f"still required: {ENABLE_ENV}=1 or touch "
              f"{os.path.join(args.dir, ENABLE_FLAG_NAME)}; "
              "remove both after the authorized write")
        return 0
    if args.status:
        if not args.scope:
            ap.error("--status requires --scope")
        ok, reason, _ = check_authorization(args.dir, args.scope,
                                            args.candidate_hash)
        print(("AUTHORIZED: " if ok else "NOT AUTHORIZED: ") + reason)
        return 0 if ok else 2
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
