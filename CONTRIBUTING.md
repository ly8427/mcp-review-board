# Contributing to mcp-review-board

Thanks for your interest in contributing to `mcp-review-board`!

## Good First Issues & High-Impact Contributions

1. **Client Integration Guides**: Tested MCP setup snippets for additional coding agents (Cursor, Windsurf, Cline, Zed, Aider, etc.).
2. **Protocol Benchmark Scenarios**: Add new falsifiable scenarios to `benchmarks/protocol_bench.py` pinned to concrete `server.py` invariants.
3. **Cross-Platform Packaging & Smoke Tests**: Verify `uvx --from mcp-review-board review-board` across macOS, Linux, and Windows PowerShell.

## Running the Test Suite Locally

All 38 server & gate test suites live under `tests/` (plus hook suites under `configs/`):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tests/test_v213_flip.py
.venv/bin/python benchmarks/protocol_bench.py
```

## PR Checklist

- Run the relevant suites in `tests/` and `configs/` before opening a PR.
- Keep protocol changes backward-compatible or gated per `DESIGN-V2.md`.
- Never commit API keys, tokens, or local `data/*.db` files.
