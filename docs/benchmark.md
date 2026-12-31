# Protocol Invariant & Convergence Benchmark

> **Honesty Boundary**: This is a **deterministic protocol-enforcement benchmark** comparing `mcp-review-board`'s server-enforced state machine against an **`unguarded-state control harness (no LLM in the loop)`** (the same state transitions with server guards removed). It measures the **marginal effect of the server enforcement layer** — not an LLM code-defect detection rate. Every scenario runs on a fresh isolated SQLite database and is 100% reproducible locally with zero API keys.

## Reproduce Locally

```bash
python3 benchmarks/protocol_bench.py
```

Raw output is committed in [`benchmarks/results.json`](../benchmarks/results.json).

## Measured Results (Commit `97a2a0d`, 2026-12-31T06:19:41Z)

- **Environment**: Python 3.13.5 on Linux 6.12.115+
- **Unguarded-state control harness (no LLM in the loop)**: **15/15** invariant violations (**100%**)
- **`mcp-review-board` (server-enforced)**: **0/15** invariant violations (**0%**)
- **Informational per-call SQLite write overhead** (N=50 `post_comment` calls vs. in-process no-op baseline):
  - Server `post_comment` p50: **1.189 ms**, p95: **1.768 ms**
  - In-process no-op baseline p95: **0.00072 ms**

## Pinned 15-Scenario Matrix

| ID | Scenario | Pinned Enforcement Site | Unguarded Control (no LLM) | `mcp-review-board` |
|---|---|---|---|---|
| `S01` | Objection without flip condition | `server.py:set_verdict (L1 flip gate)` | ❌ Violated | ✅ Held |
| `S02` | Objection with empty flip: line | `server.py:set_verdict (L1 flip gate)` | ❌ Violated | ✅ Held |
| `S03` | Stale pass after revision bump | `server.py:bump_revision (G2 verdict clear)` | ❌ Violated | ✅ Held |
| `S04` | Premature manual resolve (partial quorum) | `server.py:set_status (resolved gate)` | ❌ Violated | ✅ Held |
| `S05` | Standing objection blocks resolution | `server.py:set_status & _maybe_auto_resolve` | ❌ Violated | ✅ Held |
| `S06` | Late objection auto-reopens resolved thread | `server.py:set_verdict (auto_reopen)` | ❌ Violated | ✅ Held |
| `S07` | Non-quorum outsider vote rejected | `server.py:set_verdict (quorum membership gate)` | ❌ Violated | ✅ Held |
| `S08` | Non-creator bump_revision rejected | `server.py:bump_revision (creator gate)` | ❌ Violated | ✅ Held |
| `S09` | Silent quorum rewrite blocked when verdicts stand | `server.py:set_quorum (standing-verdict gate)` | ❌ Violated | ✅ Held |
| `S10` | Quorum wontfix blocked without human_override | `server.py:set_status (wontfix gate)` | ❌ Violated | ✅ Held |
| `S11` | Forged/invalid governance token rejected | `server.py:_require_token` | ❌ Violated | ✅ Held |
| `S12` | Serialized stale-revision interleaving | `server.py:bump_revision + _maybe_auto_resolve` | ❌ Violated | ✅ Held |
| `S13` | Full convergence flip triggers auto_resolve + audit | `server.py:_maybe_auto_resolve` | ❌ Violated | ✅ Held |
| `S14` | Append-only audit preserves flip_condition_missing | `server.py:verdict_events` | ❌ Violated | ✅ Held |
| `S15` | Read-only get_thread never advances cursor (C3) | `server.py:get_thread (C3 read-only)` | ❌ Violated | ✅ Held |

## Dogfooding Proof

This PR's own design was reviewed on a live local `mcp-review-board` server (Thread #4) by independent `claude` and `grok` reviewers before implementation:
- Caught 4 compound `__file__` root-path sites (`test_replay_stale.py:40`, `test_repair_gate.py`, `test_v210_attention_signals.py:450`, `test_schema_migration.py`) prior to root-test migration planning.
- Caught and eliminated a baseline-labeling tautology (relabeling the control harness accurately and replacing nondeterministic concurrency with serialized stale-revision interleaving).
