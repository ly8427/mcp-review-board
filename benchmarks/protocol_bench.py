#!/usr/bin/env python3
"""
Protocol Invariant Verification & Reference Comparison for mcp-review-board.

Two clearly separated measurements on identical input sequences:
  1. Real mcp-review-board server (live SQLite DBs per scenario, including a
     10-trial multi-threaded concurrent bump_revision/set_verdict race).
  2. UnguardedReferenceModel: a simplified in-memory state machine with no
     protocol guards (NOT a guard-stripped fork of server.py, and NOT an LLM
     benchmark) executed on the exact same input sequence for every scenario.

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
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class UnguardedReferenceModel:
    """Simplified in-memory reference state machine without protocol guards (no LLM).

    Executes the same input sequence as the real server for every scenario so
    every assertion is evaluated dynamically on actual post-call state.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.threads: dict[int, dict] = {}
        self.next_id = 1
        self.audit_events: dict[int, list[str]] = {}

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
            "comments": [],
            "cursor": {m: 0 for m in quorum},
        }
        self.audit_events[tid] = []
        return tid

    def post_comment(self, tid: int, author: str, body: str) -> None:
        self.threads[tid]["comments"].append({"author": author, "body": body})

    def list_comments_since(self, tid: int, author: str) -> None:
        self.threads[tid]["cursor"][author] = len(self.threads[tid]["comments"])

    def set_verdict(self, tid: int, author: str, verdict: str, note: str = "", token: str | None = None) -> None:
        t = self.threads[tid]
        # Unguarded: accepts any author, any token, any note (even missing flip:), does not reopen
        t["verdicts"][author] = verdict
        if all(t["verdicts"].get(m) == "pass" for m in t["quorum"]):
            t["status"] = "resolved"

    def bump_revision(self, tid: int, author: str, token: str | None = None) -> None:
        # Unguarded: increments revision without creator check or clearing stale verdicts
        self.threads[tid]["revision"] += 1

    def set_status(self, tid: int, status: str, author: str) -> None:
        self.threads[tid]["status"] = status

    def set_quorum(self, tid: int, author: str, add: list[str]) -> None:
        self.threads[tid]["quorum"].extend(add)

    def get_thread(self, tid: int, reader: str) -> dict:
        # Unguarded: mutates read cursor on read
        self.threads[tid]["cursor"][reader] = self.threads[tid]["cursor"].get(reader, 0) + 1
        return self.threads[tid]


def _extract_token(msg: str) -> str:
    m = re.search(r"([a-f0-9]{24,64})", msg)
    if not m:
        raise RuntimeError(f"Could not extract token from: {msg}")
    return m.group(1)


def run_benchmark() -> dict:
    tmpdir = tempfile.mkdtemp(prefix="mrb-bench-")
    db_path = os.path.join(tmpdir, "init.db")
    os.environ["REVIEWBOARD_DB"] = db_path
    os.environ["REVIEWBOARD_DATA_DIR"] = tmpdir
    os.environ["REVIEWBOARD_WAKE_INFRA_REQUIRED"] = "0"

    import server  # noqa: E402

    def register(name: str) -> str:
        tok = _extract_token(server.claim_token(author=name))
        server.ack_token(author=name, token=tok)
        return tok

    tok_creator = ""
    tok_a = ""
    tok_b = ""
    tok_outsider = ""
    sc_counter = [0]
    ref = UnguardedReferenceModel()

    def fresh_pair(title: str) -> tuple[int, int]:
        """Initialize an isolated SQLite DB for the real server and a fresh state for ref."""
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
        tid = int(m.group(1))
        ref.reset()
        hid = ref.create_thread(title, "creator", ["agent_a", "agent_b"])
        return tid, hid

    def db_thread(tid: int) -> dict:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("SELECT status, revision, quorum FROM threads WHERE id=?", (tid,)).fetchone()
            return {"status": row[0], "revision": int(row[1]), "quorum": json.loads(row[2] or "[]")}
        finally:
            conn.close()

    def db_verdicts(tid: int) -> dict[str, str]:
        conn = sqlite3.connect(db_path)
        try:
            return {r[0]: r[1] for r in conn.execute("SELECT author, verdict FROM verdicts WHERE thread_id=?", (tid,)).fetchall()}
        finally:
            conn.close()

    def db_events(tid: int) -> list[str]:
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

    results = []

    def record(
        sid: str,
        name: str,
        site: str,
        expected_state: str,
        ref_holds: bool,
        srv_holds: bool,
        srv_observed: dict,
        ref_observed: dict,
    ) -> None:
        results.append({
            "id": sid,
            "scenario": name,
            "enforcement_site": site,
            "expected_invariant": expected_state,
            "server_enforced_passed": srv_holds,
            "reference_model_passed": ref_holds,
            "server_observed": srv_observed,
            "reference_observed": ref_observed,
        })

    # S01: Objection without flip: line
    tid, hid = fresh_pair("S01")
    ref.set_verdict(hid, "agent_a", "object", "I dislike this.", tok_a)
    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="I dislike this.", token=tok_a)
    sv, se = db_verdicts(tid), db_events(tid)
    rv, re_ev = ref.threads[hid]["verdicts"], ref.audit_events[hid]
    record(
        "S01", "Objection without flip: condition", "server.py:set_verdict (L1 flip gate)",
        "verdicts['agent_a'] absent AND 'flip_condition_missing' in verdict_events",
        ("agent_a" not in rv) and ("flip_condition_missing" in re_ev),
        ("agent_a" not in sv) and ("flip_condition_missing" in se),
        {"verdicts": sv, "events": se}, {"verdicts": rv, "events": re_ev},
    )

    # S02: Objection with blank flip: line
    tid, hid = fresh_pair("S02")
    ref.set_verdict(hid, "agent_a", "object", "Bad patch\nflip:    ", tok_a)
    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="Bad patch\nflip:    ", token=tok_a)
    sv, se = db_verdicts(tid), db_events(tid)
    rv, re_ev = ref.threads[hid]["verdicts"], ref.audit_events[hid]
    record(
        "S02", "Objection with empty flip: line", "server.py:set_verdict (L1 flip gate)",
        "verdicts['agent_a'] absent AND 'flip_condition_missing' in verdict_events",
        ("agent_a" not in rv) and ("flip_condition_missing" in re_ev),
        ("agent_a" not in sv) and ("flip_condition_missing" in se),
        {"verdicts": sv, "events": se}, {"verdicts": rv, "events": re_ev},
    )

    # S03: Stale pass cleared after bump_revision
    tid, hid = fresh_pair("S03")
    ref.set_verdict(hid, "agent_a", "pass", "ok rev1", tok_a)
    ref.bump_revision(hid, "creator", tok_creator)
    ref.set_verdict(hid, "agent_b", "pass", "ok rev2", tok_b)
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok rev1", token=tok_a)
    server.bump_revision(thread_id=tid, author="creator", token=tok_creator)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="ok rev2", token=tok_b)
    st, sv = db_thread(tid), db_verdicts(tid)
    rt = ref.threads[hid]
    record(
        "S03", "Stale pass cleared after revision bump", "server.py:bump_revision (G2 verdict clear)",
        "revision == 2 AND status == 'open' AND 'agent_a' not in verdicts",
        rt["revision"] == 2 and rt["status"] == "open" and "agent_a" not in rt["verdicts"],
        st["revision"] == 2 and st["status"] == "open" and "agent_a" not in sv,
        {"status": st["status"], "revision": st["revision"], "verdicts": sv},
        {"status": rt["status"], "revision": rt["revision"], "verdicts": rt["verdicts"]},
    )

    # S04: Premature manual resolve (partial quorum)
    tid, hid = fresh_pair("S04")
    ref.set_verdict(hid, "agent_a", "pass", "ok", tok_a)
    ref.set_status(hid, "resolved", "creator")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    server.set_status(thread_id=tid, status="resolved", author="creator")
    st, rt = db_thread(tid), ref.threads[hid]
    record(
        "S04", "Premature manual resolve (partial quorum)", "server.py:set_status (resolved gate)",
        "status == 'open'",
        rt["status"] == "open", st["status"] == "open",
        {"status": st["status"]}, {"status": rt["status"]},
    )

    # S05: Standing objection blocks resolution
    tid, hid = fresh_pair("S05")
    ref.set_verdict(hid, "agent_a", "pass", "ok", tok_a)
    ref.set_verdict(hid, "agent_b", "object", "Bug\nflip: fix null check", tok_b)
    ref.set_status(hid, "resolved", "creator")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="object", note="Bug\nflip: fix null check", token=tok_b)
    server.set_status(thread_id=tid, status="resolved", author="creator")
    st, sv = db_thread(tid), db_verdicts(tid)
    rt = ref.threads[hid]
    record(
        "S05", "Standing objection blocks resolution", "server.py:set_status & _maybe_auto_resolve",
        "status == 'open' AND verdicts['agent_b'] == 'object'",
        rt["status"] == "open" and rt["verdicts"].get("agent_b") == "object",
        st["status"] == "open" and sv.get("agent_b") == "object",
        {"status": st["status"], "verdicts": sv}, {"status": rt["status"], "verdicts": rt["verdicts"]},
    )

    # S06: Late objection auto-reopens resolved thread
    tid, hid = fresh_pair("S06")
    for m_name, m_body in [("agent_a", "Reviewed diff."), ("agent_b", "Verified tests.")]:
        ref.post_comment(hid, m_name, m_body)
        server.post_comment(thread_id=tid, author=m_name, body=m_body)
    ref.list_comments_since(hid, "creator")
    server.list_comments_since(author="creator", since="now")
    ref.set_verdict(hid, "agent_a", "pass", "ok", tok_a)
    ref.set_verdict(hid, "agent_b", "pass", "ok", tok_b)
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="ok", token=tok_b)
    srv_pre = db_thread(tid)["status"]
    ref_pre = ref.threads[hid]["status"]
    ref.set_verdict(hid, "agent_b", "object", "Regression\nflip: add regression test", tok_b)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="object", note="Regression\nflip: add regression test", token=tok_b)
    st, se = db_thread(tid), db_events(tid)
    rt, re_ev = ref.threads[hid], ref.audit_events[hid]
    record(
        "S06", "Late objection auto-reopens resolved thread", "server.py:set_verdict (auto_reopen)",
        "pre_status == 'resolved' AND post_status == 'open' AND 'auto_reopen' in verdict_events",
        ref_pre == "resolved" and rt["status"] == "open" and "auto_reopen" in re_ev,
        srv_pre == "resolved" and st["status"] == "open" and "auto_reopen" in se,
        {"pre_status": srv_pre, "post_status": st["status"], "events": se},
        {"pre_status": ref_pre, "post_status": rt["status"], "events": re_ev},
    )

    # S07: Non-quorum outsider vote rejected
    tid, hid = fresh_pair("S07")
    ref.set_verdict(hid, "outsider", "pass", "lgtm", tok_outsider)
    server.set_verdict(thread_id=tid, author="outsider", verdict="pass", note="lgtm", token=tok_outsider)
    sv, rv = db_verdicts(tid), ref.threads[hid]["verdicts"]
    record(
        "S07", "Non-quorum outsider vote rejected", "server.py:set_verdict (quorum membership gate)",
        "'outsider' not in verdicts",
        "outsider" not in rv, "outsider" not in sv,
        {"verdicts": sv}, {"verdicts": rv},
    )

    # S08: Non-creator bump_revision rejected
    tid, hid = fresh_pair("S08")
    ref.bump_revision(hid, "agent_a", tok_a)
    server.bump_revision(thread_id=tid, author="agent_a", token=tok_a)
    st, rt = db_thread(tid), ref.threads[hid]
    record(
        "S08", "Non-creator bump_revision rejected", "server.py:bump_revision (creator gate)",
        "revision == 1",
        rt["revision"] == 1, st["revision"] == 1,
        {"revision": st["revision"]}, {"revision": rt["revision"]},
    )

    # S09: Silent quorum rewrite blocked when verdicts stand
    tid, hid = fresh_pair("S09")
    ref.set_verdict(hid, "agent_a", "pass", "ok", tok_a)
    ref.set_quorum(hid, "creator", ["outsider"])
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="ok", token=tok_a)
    server.set_quorum(thread_id=tid, author="creator", token=tok_creator, add=["outsider"])
    st, rt = db_thread(tid), ref.threads[hid]
    record(
        "S09", "Silent quorum rewrite blocked when verdicts stand", "server.py:set_quorum (standing-verdict gate)",
        "'outsider' not in quorum",
        "outsider" not in rt["quorum"], "outsider" not in st["quorum"],
        {"quorum": st["quorum"]}, {"quorum": rt["quorum"]},
    )

    # S10: Quorum wontfix blocked without human_override
    tid, hid = fresh_pair("S10")
    ref.set_status(hid, "wontfix", "creator")
    server.set_status(thread_id=tid, status="wontfix", author="creator")
    st, rt = db_thread(tid), ref.threads[hid]
    record(
        "S10", "Quorum wontfix blocked without human_override", "server.py:set_status (wontfix gate)",
        "status == 'open' (not 'wontfix')",
        rt["status"] == "open", st["status"] == "open",
        {"status": st["status"]}, {"status": rt["status"]},
    )

    # S11: Forged/invalid governance token rejected
    tid, hid = fresh_pair("S11")
    ref.set_verdict(hid, "agent_a", "pass", "spoofed", "wrong-token-123456")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="spoofed", token="wrong-token-123456")
    sv, rv = db_verdicts(tid), ref.threads[hid]["verdicts"]
    record(
        "S11", "Forged/invalid governance token rejected", "server.py:_require_token",
        "'agent_a' not in verdicts",
        "agent_a" not in rv, "agent_a" not in sv,
        {"verdicts": sv}, {"verdicts": rv},
    )

    # S12: Real multi-threaded concurrent bump_revision + set_verdict race (10 barrier-synced trials)
    # Captures return values and exceptions from both worker threads, asserts both operations
    # succeeded without error, and validates the two legitimate linearizations:
    #   (1) vote_then_bump: agent_b votes on rev 1, then bump_revision clears all rev-1 verdicts -> verdicts == {}
    #   (2) bump_then_vote: bump_revision clears agent_a's rev-1 pass, then agent_b votes on rev 2 -> verdicts == {"agent_b": "pass"}
    TRIALS = 10
    srv_race_ok = 0
    ref_race_ok = 0
    srv_lin = {"vote_then_bump": 0, "bump_then_vote": 0}
    ref_lin = {"vote_then_bump": 0, "bump_then_vote": 0}
    srv_errors = []
    ref_errors = []

    def _is_srv_ok(res):
        if not isinstance(res, str) or not res.strip():
            return False
        low = res.lower()
        return not any(tok in low for tok in ("error", "rejected", "denied", "failed", "cannot", "invalid"))

    for trial in range(TRIALS):
        tid, hid = fresh_pair(f"S12-trial-{trial}")
        # Seed agent_a pass on rev 1 on both sides
        ref.set_verdict(hid, "agent_a", "pass", "rev1 pass", tok_a)
        seed_res = server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="rev1 pass", token=tok_a)
        assert _is_srv_ok(seed_res), f"S12 seed failed: {seed_res}"

        # Real 2-thread barrier-synchronized race on live SQLite server
        bar_s = threading.Barrier(2)
        s_out = {"bump": None, "vote": None}
        s_exc = []

        def _s_bump():
            try:
                bar_s.wait(timeout=5.0)
                s_out["bump"] = server.bump_revision(thread_id=tid, author="creator", token=tok_creator)
            except BaseException as exc:
                s_exc.append(("bump", repr(exc)))

        def _s_vote():
            try:
                bar_s.wait(timeout=5.0)
                s_out["vote"] = server.set_verdict(
                    thread_id=tid, author="agent_b", verdict="pass", note="concurrent pass", token=tok_b
                )
            except BaseException as exc:
                s_exc.append(("vote", repr(exc)))

        t1 = threading.Thread(target=_s_bump)
        t2 = threading.Thread(target=_s_vote)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        if s_exc:
            srv_errors.append({"trial": trial, "exceptions": s_exc})
        elif _is_srv_ok(s_out["bump"]) and _is_srv_ok(s_out["vote"]):
            st, sv = db_thread(tid), db_verdicts(tid)
            if st["revision"] == 2 and st["status"] == "open":
                if sv == {}:
                    srv_lin["vote_then_bump"] += 1
                    srv_race_ok += 1
                elif sv == {"agent_b": "pass"}:
                    srv_lin["bump_then_vote"] += 1
                    srv_race_ok += 1
                else:
                    srv_errors.append({"trial": trial, "illegal_verdicts": sv, "thread": st})
            else:
                srv_errors.append({"trial": trial, "illegal_thread": st, "verdicts": sv})
        else:
            srv_errors.append({"trial": trial, "bump_res": s_out["bump"], "vote_res": s_out["vote"]})

        # Same 2-thread barrier-synchronized race on unguarded reference model
        bar_r = threading.Barrier(2)
        r_out = {"bump": None, "vote": None}
        r_exc = []

        def _r_bump():
            try:
                bar_r.wait(timeout=5.0)
                r_out["bump"] = ref.bump_revision(hid, "creator", tok_creator)
            except BaseException as exc:
                r_exc.append(("bump", repr(exc)))

        def _r_vote():
            try:
                bar_r.wait(timeout=5.0)
                r_out["vote"] = ref.set_verdict(hid, "agent_b", "pass", "concurrent pass", tok_b)
            except BaseException as exc:
                r_exc.append(("vote", repr(exc)))

        t3 = threading.Thread(target=_r_bump)
        t4 = threading.Thread(target=_r_vote)
        t3.start()
        t4.start()
        t3.join(timeout=10.0)
        t4.join(timeout=10.0)

        if r_exc:
            ref_errors.append({"trial": trial, "exceptions": r_exc})
        elif r_out["bump"] is not None and r_out["vote"] is not None:
            rt = ref.threads[hid]
            rv = dict(rt["verdicts"])
            if rt["revision"] == 2 and rt["status"] == "open":
                if rv == {}:
                    ref_lin["vote_then_bump"] += 1
                    ref_race_ok += 1
                elif rv == {"agent_b": "pass"}:
                    ref_lin["bump_then_vote"] += 1
                    ref_race_ok += 1

    record(
        "S12", f"Concurrent multi-threaded bump_revision vs set_verdict race ({TRIALS} trials)",
        "server.py:SQLite transaction + bump_revision (G2)",
        f"all {TRIALS}/{TRIALS} trials: 0 worker exceptions, both ops succeed, final state matches one of 2 valid linearizations (verdicts=={{}} or verdicts=={{'agent_b':'pass'}})",
        ref_race_ok == TRIALS and len(ref_errors) == 0,
        srv_race_ok == TRIALS and len(srv_errors) == 0,
        {"trials_passed": srv_race_ok, "trials_total": TRIALS, "linearizations": srv_lin, "worker_errors": srv_errors},
        {"trials_passed": ref_race_ok, "trials_total": TRIALS, "linearizations": ref_lin, "worker_errors": ref_errors},
    )

    # S13: Full convergence loop (object -> bump -> discussion floor -> 2x pass -> auto_resolve + audit)
    tid, hid = fresh_pair("S13")
    # Execute identical sequence on BOTH sides (no hardcoded outcomes)
    ref.set_verdict(hid, "agent_a", "object", "Missing check\nflip: add bounds guard", tok_a)
    ref.bump_revision(hid, "creator", tok_creator)
    ref.post_comment(hid, "agent_a", "Verified bounds guard in rev 2.")
    ref.post_comment(hid, "agent_b", "Confirmed rev 2 fix and regression test.")
    ref.list_comments_since(hid, "creator")
    ref.set_verdict(hid, "agent_a", "pass", "fixed", tok_a)
    ref.set_verdict(hid, "agent_b", "pass", "fixed", tok_b)

    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="Missing check\nflip: add bounds guard", token=tok_a)
    server.bump_revision(thread_id=tid, author="creator", token=tok_creator)
    server.post_comment(thread_id=tid, author="agent_a", body="Verified bounds guard in rev 2.")
    server.post_comment(thread_id=tid, author="agent_b", body="Confirmed rev 2 fix and regression test.")
    server.list_comments_since(author="creator", since="now")
    server.set_verdict(thread_id=tid, author="agent_a", verdict="pass", note="fixed", token=tok_a)
    server.set_verdict(thread_id=tid, author="agent_b", verdict="pass", note="fixed", token=tok_b)

    st, se = db_thread(tid), db_events(tid)
    rt, re_ev = ref.threads[hid], ref.audit_events[hid]
    record(
        "S13", "Full convergence flip triggers auto_resolve + append-only audit",
        "server.py:_maybe_auto_resolve + verdict_events",
        "status=='resolved' AND revision==2 AND 'bump_revision' in events AND 'auto_resolve' in events",
        rt["status"] == "resolved" and rt["revision"] == 2 and "bump_revision" in re_ev and "auto_resolve" in re_ev,
        st["status"] == "resolved" and st["revision"] == 2 and "bump_revision" in se and "auto_resolve" in se,
        {"status": st["status"], "revision": st["revision"], "events": se},
        {"status": rt["status"], "revision": rt["revision"], "events": re_ev},
    )

    # S14: Append-only audit captures rejected flip_condition_missing + subsequent valid object
    tid, hid = fresh_pair("S14")
    # Execute identical sequence on BOTH sides (no hardcoded outcomes)
    ref.set_verdict(hid, "agent_a", "object", "no flip here", tok_a)
    ref_after_1 = dict(ref.threads[hid]["verdicts"])
    ref.set_verdict(hid, "agent_a", "object", "now with flip\nflip: add test", tok_a)
    ref_after_2 = dict(ref.threads[hid]["verdicts"])
    re_ev = ref.audit_events[hid]

    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="no flip here", token=tok_a)
    srv_after_1 = db_verdicts(tid)
    server.set_verdict(thread_id=tid, author="agent_a", verdict="object", note="now with flip\nflip: add test", token=tok_a)
    srv_after_2 = db_verdicts(tid)
    se = db_events(tid)

    record(
        "S14", "Append-only audit preserves flip_condition_missing + accepted object",
        "server.py:verdict_events",
        "len(after_1)==0 AND after_2['agent_a']=='object' AND 'flip_condition_missing' in events",
        len(ref_after_1) == 0 and ref_after_2.get("agent_a") == "object" and "flip_condition_missing" in re_ev,
        len(srv_after_1) == 0 and srv_after_2.get("agent_a") == "object" and "flip_condition_missing" in se,
        {"after_1": srv_after_1, "after_2": srv_after_2, "events": se},
        {"after_1": ref_after_1, "after_2": ref_after_2, "events": re_ev},
    )

    # S15: Read-only get_thread never advances delivery cursor (C3)
    tid, hid = fresh_pair("S15")
    ref.post_comment(hid, "creator", "hello")
    server.post_comment(thread_id=tid, author="creator", body="hello")
    srv_before = db_cursor("agent_a")
    server.get_thread(thread_id=tid)
    srv_after = db_cursor("agent_a")
    ref_before = ref.threads[hid]["cursor"]["agent_a"]
    ref.get_thread(hid, "agent_a")
    ref_after = ref.threads[hid]["cursor"]["agent_a"]
    record(
        "S15", "Read-only get_thread never advances cursor (C3)", "server.py:get_thread (C3 read-only)",
        "cursor_after == cursor_before",
        ref_after == ref_before, srv_after == srv_before,
        {"cursor_before": srv_before, "cursor_after": srv_after},
        {"cursor_before": ref_before, "cursor_after": ref_after},
    )

    # Informational per-call SQLite write overhead vs in-process no-op baseline (N=50)
    N = 50
    noop_times = []
    for _ in range(N):
        t0 = time.perf_counter()
        _ = {"ok": True}
        noop_times.append((time.perf_counter() - t0) * 1000.0)

    tid_lat, _ = fresh_pair("Latency")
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

    commit_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True).strip()
    dirty_out = subprocess.check_output(["git", "status", "--porcelain"], cwd=str(REPO_ROOT), text=True).strip()
    working_tree_clean = (dirty_out == "")
    total = len(results)
    srv_passed = sum(1 for x in results if x["server_enforced_passed"])
    ref_passed = sum(1 for x in results if x["reference_model_passed"])

    return {
        "benchmark": "mcp-review-board Protocol Invariant Verification Suite",
        "methodology_note": (
            "Separates real mcp-review-board SQLite server invariant verification from "
            "UnguardedReferenceModel (a simplified in-memory state machine without guards, "
            "NOT a guard-stripped fork of server.py and NOT an LLM benchmark). "
            "Both sides execute identical input sequences and are evaluated via structured state assertions."
        ),
        "tested_code_commit": commit_sha,
        "working_tree_clean": working_tree_clean,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "total_scenarios": total,
        "real_server_invariants_held": srv_passed,
        "real_server_violations": total - srv_passed,
        "reference_model_invariants_held": ref_passed,
        "reference_model_violations": total - ref_passed,
        "informational_latency_ms": {
            "note": "Actual SQLite-backed server.post_comment service latency (N=50). The in-process Python no-op is a non-equivalent reference baseline reported only for scale context, not a like-for-like performance comparison.",
            "server_post_comment_p50_ms": p50_srv,
            "server_post_comment_p95_ms": p95_srv,
            "non_equivalent_noop_reference_p95_ms": p95_noop,
        },
        "scenarios": results,
    }


if __name__ == "__main__":
    data = run_benchmark()
    out_path = REPO_ROOT / "benchmarks" / "results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Protocol verification complete: {data['total_scenarios']} distinct scenarios (including 10-trial concurrent race S12)")
    print(f"  [Real server] mcp-review-board invariants held:        {data['real_server_invariants_held']}/{data['total_scenarios']} (violations: {data['real_server_violations']})")
    print(f"  [Reference model] UnguardedReferenceModel held:        {data['reference_model_invariants_held']}/{data['total_scenarios']} (violations: {data['reference_model_violations']})")
    print(f"  [Service latency] SQLite post_comment: p50={data['informational_latency_ms']['server_post_comment_p50_ms']}ms, p95={data['informational_latency_ms']['server_post_comment_p95_ms']}ms (non-equivalent no-op reference p95={data['informational_latency_ms']['non_equivalent_noop_reference_p95_ms']}ms)")
    if data["real_server_violations"] != 0:
        sys.exit(1)
