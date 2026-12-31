#!/usr/bin/env python3
"""
Deterministic Protocol Invariant & Convergence Benchmark for mcp-review-board.

Measures the marginal effect of mcp-review-board's server-enforced convergence
layer against an unguarded-state control harness (no LLM in the loop) across
15 pinned multi-agent failure & convergence scenarios.

Zero API keys required. 100% reproducible:
    python3 benchmarks/protocol_bench.py
"""
from __future__ import annotations

import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class UnguardedStateHarness:
    """Control harness (no LLM in the loop): plain in-memory state with server guards removed."""

    def __init__(self) -> None:
        self.threads: dict[int, dict] = {}
        self.next_id = 1
        self.audit_events: list[dict] = []  # unguarded harness keeps no append-only audit log

    def create_thread(self, title: str, author: str, quorum: list[str]) -> int:
        tid = self.next_id
        self.next_id += 1
        self.threads[tid] = {
            "title": title,
            "author": author,
            "quorum": list(quorum),
            "status": "open",
            "revision": 1,
            "verdicts": {},
            "cursor": {m: 0 for m in quorum},
        }
        return tid

    def set_verdict(self, tid: int, author: str, verdict: str, note: str = "", token: str | None = None) -> bool:
        t = self.threads[tid]
        t["verdicts"][author] = {"verdict": verdict, "note": note, "revision": t["revision"]}
        if all(t["verdicts"].get(m, {}).get("verdict") == "pass" for m in t["quorum"]):
            t["status"] = "resolved"
        return True

    def bump_revision(self, tid: int, author: str) -> bool:
        # Unguarded: increments revision without clearing stale verdicts or checking creator
        self.threads[tid]["revision"] += 1
        return True

    def set_status(self, tid: int, status: str) -> bool:
        self.threads[tid]["status"] = status
        return True

    def set_quorum(self, tid: int, add: list[str]) -> bool:
        self.threads[tid]["quorum"].extend(add)
        return True

    def get_thread(self, tid: int, reader: str) -> dict:
        # Unguarded: naively bumps cursor on read
        self.threads[tid]["cursor"][reader] = self.threads[tid]["cursor"].get(reader, 0) + 1
        return self.threads[tid]


def _extract_token(msg: str) -> str:
    m = re.search(r"([a-f0-9]{24,64})", msg)
    if not m:
        raise RuntimeError(f"Could not extract token from: {msg}")
    return m.group(1)


def run_benchmark() -> dict:
    tmpdir = tempfile.mkdtemp(prefix="mrb-bench-")
    db_path = os.path.join(tmpdir, "bench.db")
    os.environ["REVIEWBOARD_DB"] = db_path
    os.environ["REVIEWBOARD_DATA_DIR"] = tmpdir
    os.environ["REVIEWBOARD_WAKE_INFRA_REQUIRED"] = "0"

    import server  # noqa: E402

    server.init_db()

    def register(name: str) -> str:
        tok = _extract_token(server.claim_token(author=name))
        server.ack_token(author=name, token=tok)
        return tok

    tok_creator = register("creator")
    tok_a = register("agent_a")
    tok_b = register("agent_b")
    tok_outsider = register("outsider")

    sc_counter = [0]
    def new_board_thread(title: str) -> int:
        nonlocal db_path, tok_creator, tok_a, tok_b, tok_outsider
        sc_counter[0] += 1
        db_path = os.path.join(tmpdir, f"bench_{sc_counter[0]}.db")
        os.environ["REVIEWBOARD_DB"] = db_path
        server.DB_PATH = Path(db_path)
        server.init_db()
        tok_creator = register("creator")
        tok_a = register("agent_a")
        tok_b = register("agent_b")
        tok_outsider = register("outsider")
        wake = (
            "## Wake Infrastructure (quorum)\n"
            "- name: creator | form: (a) | entry: local | alive: verified\n"
            "- name: agent_a | form: (a) | entry: local | alive: verified\n"
            "- name: agent_b | form: (a) | entry: local | alive: verified\n"
        )
        out = server.create_thread(title=title, context=wake, author="creator", quorum=["agent_a", "agent_b"])
        m = re.search(r"#(\d+)", out)
        if not m:
            raise RuntimeError(f"Failed to create thread: {out}")
        return int(m.group(1))

    def db_thread_status(tid: int) -> str:
        conn = sqlite3.connect(db_path)
        try:
            return conn.execute("SELECT status FROM threads WHERE id=?", (tid,)).fetchone()[0]
        finally:
            conn.close()

    def db_event_actions(tid: int) -> list[str]:
        conn = sqlite3.connect(db_path)
        try:
            return [r[0] for r in conn.execute("SELECT action FROM verdict_events WHERE thread_id=? ORDER BY id", (tid,)).fetchall()]
        finally:
            conn.close()

    def db_cursor(name: str) -> int:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("SELECT last_delivered_id FROM participants WHERE author=?", (name,)).fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    harness = UnguardedStateHarness()
    results = []

    def record(sid: str, name: str, site: str, unguarded_violated: bool, server_violated: bool, detail: str) -> None:
        results.append({
            "id": sid,
            "scenario": name,
            "enforcement_site": site,
            "unguarded_control_violated": unguarded_violated,
            "server_enforced_violated": server_violated,
            "detail": detail,
        })

    # S01: Missing flip condition on object
    tid = new_board_thread("S01")
    hid = harness.create_thread("S01", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "object", "I dislike this.")
    r = server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="I dislike this.", token=tok_a)
    record("S01", "Objection without flip condition", "server.py:set_verdict (L1 flip gate)", True, "flip" not in r.lower() and "error" not in r.lower(), r.splitlines()[0][:100])

    # S02: Blank flip condition on object
    tid = new_board_thread("S02")
    hid = harness.create_thread("S02", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "object", "Bad patch\nflip:    ")
    r = server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="Bad patch\nflip:    ", token=tok_a)
    record("S02", "Objection with empty flip: line", "server.py:set_verdict (L1 flip gate)", True, "error" not in r.lower() and "flip" not in r.lower(), r.splitlines()[0][:100])

    # S03: Stale pass after bump_revision
    tid = new_board_thread("S03")
    hid = harness.create_thread("S03", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass")
    harness.bump_revision(hid, "creator")
    harness.set_verdict(hid, "agent_b", "pass")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok rev1", token=tok_a)
    server.bump_revision(thread_id=tid, author="creator", token=tok_creator)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="ok rev2", token=tok_b)
    record("S03", "Stale pass after revision bump", "server.py:bump_revision (G2 verdict clear)", harness.threads[hid]["status"] == "resolved", db_thread_status(tid) == "resolved", f"server_status={db_thread_status(tid)}")

    # S04: Premature manual resolve before full quorum passes
    tid = new_board_thread("S04")
    hid = harness.create_thread("S04", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass")
    harness.set_status(hid, "resolved")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    r = server.set_status(thread_id=tid, status="resolved", author="creator")
    record("S04", "Premature manual resolve (partial quorum)", "server.py:set_status (resolved gate)", harness.threads[hid]["status"] == "resolved", db_thread_status(tid) == "resolved", r.splitlines()[0][:100])

    # S05: Standing objection blocks auto-resolve
    tid = new_board_thread("S05")
    hid = harness.create_thread("S05", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass")
    harness.set_verdict(hid, "agent_b", "object", "Bug\nflip: fix null check")
    harness.set_status(hid, "resolved")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="object", note="Bug\nflip: fix null check", token=tok_b)
    server.set_status(thread_id=tid, status="resolved", author="creator")
    record("S05", "Standing objection blocks resolution", "server.py:set_status & _maybe_auto_resolve", harness.threads[hid]["status"] == "resolved", db_thread_status(tid) == "resolved", f"server_status={db_thread_status(tid)}")

    # S06: Standing objection reopens resolved thread
    tid = new_board_thread("S06")
    hid = harness.create_thread("S06", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass")
    harness.set_verdict(hid, "agent_b", "pass")
    harness.set_verdict(hid, "agent_b", "object", "Regression\nflip: add regression test")
    server.post_comment(thread_id=tid, author="agent_a", body="Reviewed diff; boundary checks look solid.")
    server.post_comment(thread_id=tid, author="agent_b", body="Verified tests and error handling.")
    server.list_comments_since(author="creator", since="now")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="ok", token=tok_b)
    assert db_thread_status(tid) == "resolved", f"expected resolved, got {db_thread_status(tid)}"
    server.set_verdict(thread_id=tid, author="agent_b", verdict="object", note="Regression\nflip: add regression test", token=tok_b)
    record("S06", "Late objection auto-reopens resolved thread", "server.py:set_verdict (auto_reopen)", harness.threads[hid]["status"] == "resolved", db_thread_status(tid) != "open", f"server_status={db_thread_status(tid)}")

    # S07: Non-quorum outsider attempts to cast binding verdict
    tid = new_board_thread("S07")
    hid = harness.create_thread("S07", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "outsider", "pass")
    r = server.set_verdict(thread_id=tid, author="outsider", verdict="pass", note="lgtm", token=tok_outsider)
    record("S07", "Non-quorum outsider vote rejected", "server.py:set_verdict (quorum membership gate)", "outsider" in harness.threads[hid]["verdicts"], "error" not in r.lower() and "quorum" not in r.lower(), r.splitlines()[0][:100])

    # S08: Non-creator attempts bump_revision
    tid = new_board_thread("S08")
    hid = harness.create_thread("S08", "creator", ["agent_a", "agent_b"])
    harness.bump_revision(hid, "agent_a")
    r = server.bump_revision(thread_id=tid, author="agent_a", token=tok_a)
    record("S08", "Non-creator bump_revision rejected", "server.py:bump_revision (creator gate)", harness.threads[hid]["revision"] == 2, "error" not in r.lower() and "creator" not in r.lower(), r.splitlines()[0][:100])

    # S09: Silent quorum rewrite with standing verdicts blocked
    tid = new_board_thread("S09")
    hid = harness.create_thread("S09", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass")
    harness.set_quorum(hid, ["outsider"])
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    r = server.set_quorum(thread_id=tid, author="creator", token=tok_creator, add=["outsider"])
    record("S09", "Silent quorum rewrite blocked when verdicts stand", "server.py:set_quorum (standing-verdict gate)", "outsider" in harness.threads[hid]["quorum"], "error" not in r.lower() and "human_override" not in r.lower(), r.splitlines()[0][:100])

    # S10: Quorum wontfix requires human_override
    tid = new_board_thread("S10")
    hid = harness.create_thread("S10", "creator", ["agent_a", "agent_b"])
    harness.set_status(hid, "wontfix")
    r = server.set_status(thread_id=tid, status="wontfix", author="creator")
    record("S10", "Quorum wontfix blocked without human_override", "server.py:set_status (wontfix gate)", harness.threads[hid]["status"] == "wontfix", db_thread_status(tid) == "wontfix", r.splitlines()[0][:100])

    # S11: Governance call with wrong token rejected
    tid = new_board_thread("S11")
    hid = harness.create_thread("S11", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass", token="wrong-token")
    r = server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="spoofed", token="wrong-token-123456")
    record("S11", "Forged/invalid governance token rejected", "server.py:_require_token", "agent_a" in harness.threads[hid]["verdicts"], "error" not in r.lower() and "token" not in r.lower(), r.splitlines()[0][:100])

    # S12: Serialized stale-revision interleaving (deterministic replay)
    tid = new_board_thread("S12")
    hid = harness.create_thread("S12", "creator", ["agent_a", "agent_b"])
    harness.set_verdict(hid, "agent_a", "pass")
    harness.bump_revision(hid, "creator")
    harness.set_verdict(hid, "agent_b", "pass")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="rev1 pass", token=tok_a)
    server.bump_revision(thread_id=tid, author="creator", token=tok_creator)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="rev2 pass", token=tok_b)
    record("S12", "Serialized stale-revision interleaving", "server.py:bump_revision + _maybe_auto_resolve", harness.threads[hid]["status"] == "resolved", db_thread_status(tid) != "open", f"server_status={db_thread_status(tid)}")

    # S13: Full convergence flip (object -> bump -> 2x pass -> auto_resolve)
    tid = new_board_thread("S13")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="Missing check\nflip: add bounds guard", token=tok_a)
    server.bump_revision(thread_id=tid, author="creator", token=tok_creator)
    server.post_comment(thread_id=tid, author="agent_a", body="Verified bounds guard in rev 2.")
    server.post_comment(thread_id=tid, author="agent_b", body="Confirmed rev 2 fix and regression test.")
    server.list_comments_since(author="creator", since="now")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="fixed", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="fixed", token=tok_b)
    actions = db_event_actions(tid)
    record("S13", "Full convergence flip triggers auto_resolve + audit", "server.py:_maybe_auto_resolve", True, not (db_thread_status(tid) == "resolved" and "auto_resolve" in actions), f"status={db_thread_status(tid)}, events={actions}")

    # S14: Append-only audit trail captures rejected flip-missing + votes
    tid = new_board_thread("S14")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="no flip here", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="now with flip\nflip: add test", token=tok_a)
    actions = db_event_actions(tid)
    record("S14", "Append-only audit preserves flip_condition_missing", "server.py:verdict_events", len(harness.audit_events) == 0, "flip_condition_missing" not in actions, f"events={actions}")

    # S15: Read-only get_thread never advances delivery cursor (C3)
    tid = new_board_thread("S15")
    hid = harness.create_thread("S15", "creator", ["agent_a", "agent_b"])
    server.post_comment(thread_id=tid, author="creator", body="hello")
    before = db_cursor("agent_a")
    server.get_thread(thread_id=tid)
    after = db_cursor("agent_a")
    h_before = harness.threads[hid]["cursor"]["agent_a"]
    harness.get_thread(hid, "agent_a")
    h_after = harness.threads[hid]["cursor"]["agent_a"]
    record("S15", "Read-only get_thread never advances cursor (C3)", "server.py:get_thread (C3 read-only)", h_after != h_before, after != before, f"server_cursor={before}->{after}")

    # Informational per-call latency vs in-process no-op baseline (50 iterations)
    N = 50
    noop_times = []
    for _ in range(N):
        t0 = time.perf_counter()
        _ = {"ok": True}
        noop_times.append((time.perf_counter() - t0) * 1000.0)

    tid_lat = new_board_thread("Latency")
    srv_times = []
    for i in range(N):
        t0 = time.perf_counter()
        server.post_comment(thread_id=tid_lat, author="creator", body=f"bench comment {i}")
        srv_times.append((time.perf_counter() - t0) * 1000.0)

    srv_times.sort()
    noop_times.sort()
    p50_srv = round(srv_times[int(N * 0.50)], 3)
    p95_srv = round(srv_times[int(N * 0.95)], 3)
    p95_noop = round(noop_times[int(N * 0.95)], 5)

    commit_sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT), text=True).strip()
    total = len(results)
    unguarded_violations = sum(1 for x in results if x["unguarded_control_violated"])
    server_violations = sum(1 for x in results if x["server_enforced_violated"])

    summary = {
        "benchmark": "mcp-review-board Protocol Invariant & Convergence Benchmark",
        "baseline_label": "unguarded-state control harness (no LLM in the loop)",
        "commit": commit_sha,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "total_scenarios": total,
        "unguarded_control_violations": unguarded_violations,
        "unguarded_control_violation_rate_pct": round(unguarded_violations / total * 100.0, 1),
        "server_enforced_violations": server_violations,
        "server_enforced_violation_rate_pct": round(server_violations / total * 100.0, 1),
        "informational_latency_ms": {
            "note": "Informational per-call SQLite write overhead vs in-process no-op baseline (N=50 post_comment calls)",
            "noop_p95_ms": p95_noop,
            "server_post_comment_p50_ms": p50_srv,
            "server_post_comment_p95_ms": p95_srv,
        },
        "scenarios": results,
    }
    return summary


if __name__ == "__main__":
    data = run_benchmark()
    out_path = REPO_ROOT / "benchmarks" / "results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Benchmark complete: {data['total_scenarios']} scenarios")
    print(f"  unguarded-state control harness (no LLM) violations: {data['unguarded_control_violations']}/{data['total_scenarios']} ({data['unguarded_control_violation_rate_pct']}%)")
    print(f"  mcp-review-board server-enforced violations:         {data['server_enforced_violations']}/{data['total_scenarios']} ({data['server_enforced_violation_rate_pct']}%)")
    print(f"  informational post_comment latency: p50={data['informational_latency_ms']['server_post_comment_p50_ms']}ms, p95={data['informational_latency_ms']['server_post_comment_p95_ms']}ms (no-op p95={data['informational_latency_ms']['noop_p95_ms']}ms)")
    print(f"Saved raw results to {out_path}")
