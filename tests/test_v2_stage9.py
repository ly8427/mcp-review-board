"""Stage 9 (v2.7, thread #36 D1) tests: the get_thread verdict read face.

D1 (board decision, 4/4 pass): verdict events readable inside get_thread —
quorum seats with current votes, revision-addressed trails, the gate trail,
and C3 preserved (the face is a pure read). Acceptance anchors:

  - dsh #382 ①  events are revision-addressed; the face distinguishes
                "bump-cleared" from "never voted".
  - dsh #382 ②  C3 measured on the real face: get_thread never advances
                last_delivered_id / last_read.
  - pi  #384 ③  the counted set is on the face: auto_resolve's tally note
                (which members passed the gate) is rendered in the gate trail;
                seats carry roster + CURRENT liveness labels (historical
                per-event liveness is documented non-reconstructible).

Cases:
  1. fresh quorum thread → every seat `never voted`, liveness [active].
  2. pass + object(note) shown on seats; object→pass convergence flip renders
     the per-revision trail; auto_resolve lands in gate with its tally.
  3. bump_revision → seats flip to `bump-cleared (voted r1, not r2)`;
     bump + auto_reopen land in the gate trail; re-vote works on r2.
  4. stale heartbeat (direct fixture write, same-OS temp DB) → [suspended].
  5. C3: probe before/after two get_thread calls — cursor fields identical.
  6. free thread (no quorum) → no verdicts block at all.
  7. human_override status change lands in the gate trail.
  8. two-gate asymmetry pinned (#37 #392/#393/#394): manual resolved gate
     checks the FULL roster (rejects while a suspended member's pass is
     missing) while the auto gate resolves on the ACTIVE roster — the
     documented "两路两门" behavior, end to end.

Throwaway server on 8779. Run: .venv/bin/python test_v2_stage9.py
"""
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

import test_fixture as fx  # v2.9.2 fixture: wake_infra ctx + F6 beat priming

# dsh #1327 §三-1: 哨兵单源(a/c 两处暂缓都引用它)
SENTINEL = '2026-01-01 00:00:00'

PORT = 8779
URL = f"http://localhost:{PORT}/mcp"
DB = None
_req_id = 0


def call(method, params=None, sid=None):
    global _req_id
    _req_id += 1
    payload = {"jsonrpc": "2.0", "id": _req_id, "method": method}
    if params is not None:
        payload["params"] = params
    headers = {"Content-Type": "application/json",
               "Accept": "application/json, text/event-stream"}
    if sid:
        headers["Mcp-Session-Id"] = sid
    req = urllib.request.Request(URL, data=json.dumps(payload).encode(),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        sid = resp.headers.get("Mcp-Session-Id", sid)
        body = resp.read().decode()
        if body.startswith("event:") or body.startswith("data:"):
            for line in body.splitlines():
                if line.startswith("data:"):
                    body = line[5:].strip()
                    break
        return json.loads(body), sid


def wait_port(port, timeout=60.0):
    dl = time.time() + timeout
    while time.time() < dl:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.5)
    raise TimeoutError("no listener")


def probe(author):
    with urllib.request.urlopen(
        f"http://localhost:{PORT}/attention?author={author}", timeout=10
    ) as r:
        return json.loads(r.read().decode())


def main():
    global DB
    tmp = tempfile.mkdtemp(prefix="rb-s9-")
    DB = os.path.join(tmp, "s9.db")
    env = dict(os.environ, REVIEWBOARD_PORT=str(PORT), REVIEWBOARD_DB=DB)
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server.py")],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    c_suspended = False   # dsh #1325 §一: flag 只在 §239-243 成功之后置位
    try:
        wait_port(PORT)
        fx.prime_beats(DB, ['a', 'b', 'c', 'h'])  # v2.9.2: F6 预热(合成心跳环)
        res, sid = call("initialize", {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "s9", "version": "0"}})
        call("notifications/initialized", None, sid)

        def tool(name, args):
            res, _ = call("tools/call", {"name": name, "arguments": args}, sid)
            return res["result"]["content"][0]["text"]

        def poll(member):
            return tool("list_comments_since", {"since": "now", "author": member})

        for m in ("h", "a", "b"):
            poll(m)
        tok = {}
        for m in ("h", "a", "b"):
            tok[m] = tool("claim_token", {"author": m}).split("\n")[1].strip()

        out = tool("create_thread", {"title": "verdict face", "author": "h",
                                     "quorum": ["a", "b"],
                                     "context": fx.wi('h', 'a', 'b'),
  })
        tid = int(out.split("#")[1].split(":")[0])

        # --- 1. fresh seats face ------------------------------------------
        face = tool("get_thread", {"thread_id": tid})
        assert "verdicts (rev 1):" in face, face[:400]
        assert face.count("never voted") == 2, face[:600]
        assert "a: — never voted [active]" in face, face[:600]
        assert "b: — never voted [active]" in face, face[:600]
        assert "gate:" not in face, face[:600]

        # --- 2. votes, note, flip, auto_resolve tally ----------------------
        tool("set_verdict", {"thread_id": tid, "verdict": "pass",
                             "author": "a", "token": tok["a"]})
        tool("set_verdict", {"thread_id": tid, "verdict": "object",
                             "author": "b", "note": "flip: when the gap lands",
                             "token": tok["b"]})  # 方案 a L1: note 本身即合法 flip 行
        face = tool("get_thread", {"thread_id": tid})
        assert "a: pass" in face and "[active]" in face, face[:600]
        assert "b: object" in face and "note: flip: when the gap lands" in face, face
        assert "trail: r1:∅→object" in face, face
        assert "auto_resolve" not in face, face  # standing object → no gate fire

        # --- 5. C3: the face is a pure read (dsh #382 ②) -------------------
        tool("post_comment", {"thread_id": tid, "author": "h", "body": "c1"})
        poll("a")
        before = probe("a")
        tool("get_thread", {"thread_id": tid})
        tool("get_thread", {"thread_id": tid})
        after = probe("a")
        assert (before["last_delivered_id"] == after["last_delivered_id"]
                and before["last_read"] == after["last_read"]), (before, after)

        # v2.9.2 L1.5(a) 讨论地板 + #48 §3 创建者投递门: a/b 本修订内先评论,
        # h 收齐投递,收敛翻转才能真正关门
        tool("post_comment", {"thread_id": tid, "author": "a", "body": "a note"})
        tool("post_comment", {"thread_id": tid, "author": "b", "body": "b note"})
        poll("h")
        # convergence flip → auto_resolve with tally
        tool("set_verdict", {"thread_id": tid, "verdict": "pass",
                             "author": "b", "token": tok["b"]})
        face = tool("get_thread", {"thread_id": tid})
        assert "[resolved]" in face, face[:200]
        assert "trail: r1:∅→object r1:object→pass" in face, face
        gate = face.split("gate:")[1]
        assert "auto_resolve" in gate and "active quorum unanimous: a pass · b pass" in gate, gate
        assert "b: pass" in face, face

        # --- 3. bump clears; seats say bump-cleared, not never-voted -------
        tool("bump_revision", {"thread_id": tid, "author": "h", "token": tok["h"]})
        face = tool("get_thread", {"thread_id": tid})
        assert "verdicts (rev 2):" in face, face[:400]
        assert face.count("bump-cleared (voted r1, not r2)") == 2, face[:800]
        assert "never voted" not in face, face[:800]
        assert "[open]" in face, face[:200]          # auto_reopen after bump
        gate = face.split("gate:")[1]
        assert "bump_revision r2 by h" in gate, gate
        assert "auto_reopen" in gate, gate

        # re-vote on r2 keeps first-verdict semantics on the face
        tool("set_verdict", {"thread_id": tid, "verdict": "pass",
                             "author": "a", "token": tok["a"]})
        face = tool("get_thread", {"thread_id": tid})
        assert "a: pass" in face and "b: — bump-cleared (voted r1, not r2)" in face, face

        # --- 4. liveness face: stale heartbeat renders suspended -----------
        con = sqlite3.connect(DB)
        con.execute("UPDATE participants SET last_seen=?"
                    " WHERE author='a'", (SENTINEL,))
        con.commit()
        con.close()
        face = tool("get_thread", {"thread_id": tid})
        assert "a: pass" in face and "[suspended]" in face, face

        # --- 6. free threads carry no verdict face -------------------------
        out = tool("create_thread", {"title": "free", "author": "h"})
        fid = int(out.split("#")[1].split(":")[0])
        face = tool("get_thread", {"thread_id": fid})
        assert "verdicts (" not in face, face[:400]

        # --- 7. human_override lands in the gate trail ---------------------
        tool("set_status", {"thread_id": tid, "status": "wontfix",
                            "author": "h", "human_override": True})
        face = tool("get_thread", {"thread_id": tid})
        gate = face.split("gate:")[1]
        assert "human_override" in gate and "by h" in gate, gate
        assert "[wontfix]" in face, face[:200]

        # --- 8. two-gate asymmetry pinned (#37 #392/#393/#394) -------------
        # The manual resolved gate checks the FULL roster (strict); the auto
        # gate counts ACTIVE members only. Protocol v2.7 documents the
        # asymmetry as "两路两门"; this pins it behaviorally end to end so
        # neither side can drift silently.
        out = tool("create_thread", {"title": "asym", "author": "h",
                                     "quorum": ["a", "b", "c"],
                                     "context": fx.wi('h', 'a', 'b', 'c'),
  })
        gid = int(out.split("#")[1].split(":")[0])
        for m in ("a", "b", "c"):
            poll(m)
        tok["c"] = tool("claim_token", {"author": "c"}).split("\n")[1].strip()
        tool("set_verdict", {"thread_id": gid, "verdict": "pass",
                             "author": "a", "token": tok["a"]})
        tool("set_verdict", {"thread_id": gid, "verdict": "pass",
                             "author": "b", "token": tok["b"]})
        tool("set_verdict", {"thread_id": gid, "verdict": "object",
                             "author": "c", "note": "hold", "token": tok["c"]})
        face = tool("get_thread", {"thread_id": gid})
        assert "[open]" in face, face[:200]
        # v2.9.2: 讨论地板(a/b 本修订先评论) + 创建者收齐投递
        for m in ("a", "b"):
            tool("post_comment", {"thread_id": gid, "author": m, "body": f"{m} asym note"})
        poll("h")
        con = sqlite3.connect(DB)   # c goes suspended; its object stands frozen
        cur = con.execute("UPDATE participants SET last_seen=?"
                          " WHERE author='c'", (SENTINEL,))
        assert cur.rowcount == 1, \
            f"fixture: suspension UPDATE matched {cur.rowcount} rows (row missing?)"
        con.commit()
        con.close()
        readback = sqlite3.connect(DB).execute(
            "SELECT last_seen FROM participants WHERE author='c'").fetchone()
        assert readback is not None and readback[0] == SENTINEL, \
            f"fixture: c 暂缓未落库 got={readback!r}"
        c_suspended = True
        # manual gate: FULL roster — c's missing pass rejects (stricter)
        # 必须在台账入库之前：台账 post_comment 会当场触发 auto 门关帖
        r = tool("set_status", {"thread_id": gid, "status": "resolved",
                                "author": "h"})
        assert "quorum-gated" in r and "verdicts from: ['c']." in r, r
        # v2.9 wake_ledger: 越过暂缓的 c 关门需创建者台账(timeout 过门)
        tool("post_comment", {"thread_id": gid, "author": "h",
                              "body": "wake_ledger:\n- name: c | result: timeout"})
        # auto gate: ACTIVE roster only — 台账入库即触发(auto), a 的轮询只是幂等复跑
        poll("a")
        face = tool("get_thread", {"thread_id": gid})
        assert "[resolved]" in face, face[:200]
        gate = face.split("gate:")[1]
        assert "active quorum unanimous: a pass · b pass" in gate, gate
    finally:
        # dsh #1327 §三-3: 外层也包 —— send_signal/wait 抛也要跑到断言与 rmtree
        # DEBT #14 (pi #1375 §四): exited 旗标——wait 正常返回才允许终局 DB 读;
        # 未退净时该读抛 OperationalError 会把 TimeoutExpired 真因顶掉(__context__ 链)。
        exited = False
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
            exited = True
        finally:
            # DEBT #15 (dsh #1377 §四): 超时路径补 kill——否则孤儿进程占 8779,
            # 下一轮 wait_port 立即成功、全部流量打到上一轮孤儿(另一个 DB)上。
            if not exited:
                try:
                    proc.kill()
                except ProcessLookupError:
                    # GPT 外审(PR#63): SIGTERM 与 kill 之间进程可能已自然退出——
                    # kill 的竞态异常不得覆盖原始测试失败原因(TimeoutExpired 等)。
                    pass
                except OSError as _kill_err:
                    # GPT 外审三轮(PR#63): kill 的其他 OSError(权限等)同样不得
                    # 覆盖原始异常——记录后继续 wait/poll 路径。
                    sys.stderr.write(
                        f"[stage9] WARNING: proc.kill() failed({_kill_err}); "
                        f"original test exception preserved\n")
                try:
                    proc.wait(timeout=10)
                except Exception as _cleanup_err:
                    # GPT 外审二轮(PR#63): kill 失败或 kill 后仍不退出 ⇒ 记录清理
                    # 失败(别让孤儿悄悄留在 8779 上),原始异常链保持不动。
                    sys.stderr.write(
                        f"[stage9] WARNING: orphan cleanup incomplete after kill "
                        f"({_cleanup_err}); rc={proc.poll()!r}\n")
                # GPT 外审二轮(PR#63): 清理后核实确实退出——没退就再报一条,
                # 让孤儿在输出里有痕(而不是被 except pass 无声吞掉)。
                if proc.poll() is None:
                    sys.stderr.write(
                        "[stage9] WARNING: child process still alive after "
                        "kill+wait — orphan on port 8779 likely\n")
            try:
                if c_suspended and exited:
                    row = sqlite3.connect(DB).execute(
                        "SELECT last_seen FROM participants WHERE author='c'"
                    ).fetchone()
                    # dsh #1327 §二: 现场已判"暂缓是否落库" ⇒ 终局只判复活
                    assert row is not None and row[0] == SENTINEL, \
                        f"c 复活了 => 本用例前提已破 got={row!r}"
            finally:
                # GPT 外审三轮(PR#63): 子进程若仍存活,删其工作目录会让事后排查
                # 更难——留痕后再清(ignore_errors 保原路径语义)。
                if proc.poll() is None:
                    # GPT 外审四轮(PR#63): 子进程仍存活 ⇒ 保留临时目录(删了工作
                    # 目录会让孤儿排查失去现场;Windows 上还可能文件占用)——
                    # 目录清理改由确认退出后执行。
                    sys.stderr.write(
                        "[stage9] WARNING: child still alive; preserving temp "
                        f"dir: {tmp}\n")
                else:
                    shutil.rmtree(tmp, ignore_errors=True)
    print("✅ STAGE9 TESTS PASSED: verdict read face — seats/never-voted, "
          "notes+trails, auto_resolve tally in gate, bump-cleared vs "
          "never-voted, C3 pure-read, suspended liveness, free-thread "
          "exclusion, human_override gate event.")


if __name__ == "__main__":
    main()
