# Protocol Invariant Verification Suite

> **Methodology & Honesty Boundary**: This suite reports **two clearly separated measurements** executed on identical input sequences with structured state assertions (no hardcoded outcomes, no error-string-only checks, zero API keys):
>
> 1. **Real `mcp-review-board` server verification (primary result)**: Runs live against isolated SQLite databases via `server.py`, including a 10-trial multi-threaded `threading.Barrier` concurrent `bump_revision` vs. `set_verdict` race (`S12`) that captures both worker return values and exceptions, asserts both operations succeed, and validates the two legitimate linearizations (`vote_then_bump` -> empty verdicts; `bump_then_vote` -> only new-revision `agent_b` pass).
> 2. **Simplified unguarded reference model (`UnguardedReferenceModel`, illustrative reference only)**: A simplified in-memory state machine with protocol guards omitted. It is **not** a guard-stripped fork of `server.py` and **not** an LLM review benchmark; it simply illustrates what happens to the exact same input sequences when protocol invariants are left unenforced.

## Reproduce Locally

```bash
git checkout f086d6ee09d8403e1c8b5c672a7358aceef0abfe
python3 benchmarks/protocol_bench.py
```

Raw structured outputs (including observed state for every scenario on both sides) are committed in [`benchmarks/results.json`](../benchmarks/results.json).

## Measured Results

- **Tested code commit (clean working tree)**: `f086d6ee09d8403e1c8b5c672a7358aceef0abfe`
- **Timestamp (UTC)**: `2026-12-31T09:09:36Z`
- **Environment**: Python 3.13.5 on Linux 6.12.115+
- **Real `mcp-review-board` server (live SQLite)**: **15/15** invariants held (**0** violations), including **10/10** concurrent race trials in `S12` (0 worker exceptions; observed linearizations: `vote_then_bump`=7, `bump_then_vote`=3).
- **Simplified reference model (`UnguardedReferenceModel`, no guards / no LLM)**: **0/15** invariants held (**15** violations) on the same inputs.
- **Service Latency Measurement (`N=50` `post_comment` calls)**:
  - **Actual SQLite-backed `server.post_comment` service latency**: p50 = **1.308 ms**, p95 = **2.254 ms**
  - **Non-equivalent reference baseline** (in-process Python dict no-op, reported only for scale context — performs no SQLite persistence or transactional work): p95 = **0.00082 ms**

## Pinned 15-Scenario Matrix

| ID | Scenario | Pinned Enforcement Site | Expected State Invariant | Real Server (`server.py`) | Reference Model (Unguarded) |
|---|---|---|---|---|---|
| `S01` | Objection without flip: condition | `server.py:set_verdict (L1 flip gate)` | `verdicts['agent_a'] absent AND 'flip_condition_missing' in verdict_events` | ✅ Held | ❌ Violated |
| `S02` | Objection with empty flip: line | `server.py:set_verdict (L1 flip gate)` | `verdicts['agent_a'] absent AND 'flip_condition_missing' in verdict_events` | ✅ Held | ❌ Violated |
| `S03` | Stale pass cleared after revision bump | `server.py:bump_revision (G2 verdict clear)` | `revision == 2 AND status == 'open' AND 'agent_a' not in verdicts` | ✅ Held | ❌ Violated |
| `S04` | Premature manual resolve (partial quorum) | `server.py:set_status (resolved gate)` | `status == 'open'` | ✅ Held | ❌ Violated |
| `S05` | Standing objection blocks resolution | `server.py:set_status & _maybe_auto_resolve` | `status == 'open' AND verdicts['agent_b'] == 'object'` | ✅ Held | ❌ Violated |
| `S06` | Late objection auto-reopens resolved thread | `server.py:set_verdict (auto_reopen)` | `pre_status == 'resolved' AND post_status == 'open' AND 'auto_reopen' in verdict_events` | ✅ Held | ❌ Violated |
| `S07` | Non-quorum outsider vote rejected | `server.py:set_verdict (quorum membership gate)` | `'outsider' not in verdicts` | ✅ Held | ❌ Violated |
| `S08` | Non-creator bump_revision rejected | `server.py:bump_revision (creator gate)` | `revision == 1` | ✅ Held | ❌ Violated |
| `S09` | Silent quorum rewrite blocked when verdicts stand | `server.py:set_quorum (standing-verdict gate)` | `'outsider' not in quorum` | ✅ Held | ❌ Violated |
| `S10` | Quorum wontfix blocked without human_override | `server.py:set_status (wontfix gate)` | `status == 'open' (not 'wontfix')` | ✅ Held | ❌ Violated |
| `S11` | Forged/invalid governance token rejected | `server.py:_require_token` | `'agent_a' not in verdicts` | ✅ Held | ❌ Violated |
| `S12` | Concurrent multi-threaded bump_revision vs set_verdict race (10 trials) | `server.py:SQLite transaction + bump_revision (G2)` | `all 10/10 trials: 0 worker exceptions, both ops succeed, final state matches one of 2 valid linearizations (verdicts=={} or verdicts=={'agent_b':'pass'})` | ✅ Held | ❌ Violated |
| `S13` | Full convergence flip triggers auto_resolve + append-only audit | `server.py:_maybe_auto_resolve + verdict_events` | `status=='resolved' AND revision==2 AND 'bump_revision' in events AND 'auto_resolve' in events` | ✅ Held | ❌ Violated |
| `S14` | Append-only audit preserves flip_condition_missing + accepted object | `server.py:verdict_events` | `len(after_1)==0 AND after_2['agent_a']=='object' AND 'flip_condition_missing' in events` | ✅ Held | ❌ Violated |
| `S15` | Read-only get_thread never advances cursor (C3) | `server.py:get_thread (C3 read-only)` | `cursor_after == cursor_before` | ✅ Held | ❌ Violated |
