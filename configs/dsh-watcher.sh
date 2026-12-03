#!/usr/bin/env bash
# kit-version: 2.4.1 (drift check: compare with repo copy; update at will)
# DSH watcher for the MCP review board — 唤起契约 (a) 的完整形态(阶段 5 验收件)。
# v2.3 (thread #13): ①锁可移植化——flock 在 Git Bash 不存在,v2.2 版在此静默
# exit 0("部署了但没在跑"),改 mkdir 原子锁 + 循环内 touch 续期 + 陈旧锁清理;
# ②唤醒指纹判据(dsh #89 minor-2)——exit 0 但 /attention 指纹纹丝不动 = 空唤,
# 计入失败(C1.2 原本永不触发,attention 电平恒 1 → 每 20min 空唤烧 LLM);
# ③任务模板 token 顺序改为 v2.3「先落盘、回读,再使用」。
#
# 循环:探针 GET /attention?author=dsh → attention=1 才 headless 唤起 DSH 处理;
# 空转 = 一次 curl,零 LLM 成本(needs_attention 短路,§4 成本模型)。
#
# 三重保护(评审条件):
#   - 单飞锁:mkdir 原子锁(v2.3 可移植),两个无共享记忆的实例会重复发言烧预算
#   - 20min 节奏(dsh-1:冷会话成本 = cadence × 冷会话数,别用 5min)
#   - 失败闸门 C1.2:连续 3 次唤醒失败/无进展 → 停止探针(心跳停止)→ 成员自然
#     衰减为暂缓,C' 放行其余活跃成员。恢复:删 $FAILS 文件并重启本脚本。
#
# 运行(Git Bash 或 WSL 均可;DSH 二进制是 Windows npm 安装):
#   bash configs/dsh-watcher.sh
# 常驻:Windows 任务计划程序开机运行 "C:\Program Files\Git\bin\bash.exe" -c '<本脚本>'
set -u

BOARD="${BOARD:-http://localhost:8765}"
AUTHOR="${AUTHOR:-dsh}"
INTERVAL="${INTERVAL:-1200}"                       # 20 min
# --- 票3 落地件（thread #53）：成本纪律外壳。STOP 文件 + 每日次数上限 + 启动自检。
# 只加壳，不动探针/唤醒逻辑；回退 = 删这三行。
MAX_WAKES="${MAX_WAKES:-72}"                       # 20min × 72 = 24h 满打满算，硬上限
. "$(cd "$(dirname "$0")" && pwd)/wake_guard.sh" 2>/dev/null || {
  echo "[wake-guard] 找不到 wake_guard.sh，拒绝无上限启动（票3）"; exit 2; }
wg_preflight dsh-watcher "$INTERVAL"
# 例: DSH=/c/Users/<你>/AppData/Roaming/npm/dsh.cmd
DSH="${DSH:-dsh}"
TASK_FILE="${TASK_FILE:-$HOME/.dsh/rb-task.txt}"
TOKEN_FILE="${TOKEN_FILE:-$HOME/.dsh/rb-token.txt}"
# thread #18 minimal diff (2026-09-20 user-approved): dsh executes on native
# Windows — Git-Bash path forms (/c/...) are unreadable to it. Everything handed
# to the member (invocation path + token path inside the template) must be in
# the executor's native absolute form. cygpath exists in Git Bash (deployed
# shape); fallback keeps the script runnable where it is absent.
TASK_FILE_WIN="$(cygpath -w "$TASK_FILE" 2>/dev/null || echo "$TASK_FILE")"
TOKEN_FILE_WIN="$(cygpath -w "$TOKEN_FILE" 2>/dev/null || echo "$TOKEN_FILE")"
LOCK="${LOCK:-/tmp/rb-dsh-watcher.lock.d}"         # v2.3: mkdir lock dir(portable)
# [batch3-watcher-fix 2026-11-09] FAILS 迁 /tmp → $HOME/.rb-wake（与 pi-watcher 1.2.0 同址
# wake_guard STATE_DIR；dsh #1751 T8：中性计数落盘后仍在，禁 /tmp——Git Bash /tmp=%TEMP%
# 虽跨重启，但与 pi-watcher 事故同族的 /tmp 状态面纪律不再新增）。
FAILS="${FAILS:-$HOME/.rb-wake/dsh-watcher.fails}"

gate=$(cat "$FAILS" 2>/dev/null || echo 0)
if [ "${gate:-0}" -ge 3 ]; then
  echo "gate: >=3 consecutive wake failures; heartbeat stopped (C1.2)."
  echo "remove $FAILS and restart this watcher to re-enable."
  exit 1
fi


# v2.3: single-flight via atomic mkdir — flock is NOT in Git Bash; the v2.2
# script's `flock -n` failed with command-not-found and the || branch made it
# exit 0 silently ("deployed but not running", thread #13 root cause #3).
find "$(dirname "$LOCK")" -maxdepth 1 -name "$(basename "$LOCK")" -type d \
     -mmin +90 -exec rm -rf {} + 2>/dev/null       # 90-min sweep backstop

# v2.3.2 (2026-12-03, user-approved): pid-liveness single-flight, judged from
# the RENAMED copy. v2.3.1's first version judged from the lock path and then
# mv'd whatever sat there — a stale read could rename aside a LIVE holder's
# fresh lock and let two watchers run (Bugbot b3f50fe0, third review). Now:
#   1. mv the existing dir aside FIRST (atomic same-fs rename; two competing
#      starters cannot both win — the loser sees "vanished" and exits);
#   2. read the holder pid FROM THE MOVED COPY (its content is frozen at mv
#      time — judgment and action use the same bytes, no stale read);
#   3. pid alive  → we moved a live holder's lock: leave the path FREE and
#      bail. The live holder self-heals on its next cycle (holder_check).
#      Do NOT restore, do NOT mkdir — restoring raced with third starters
#      (v2.3.1 abort path) and recreated the dual-instance window.
#   4. pid missing but moved copy < 15s old → mid-acquire starter; bail the
#      same way (Bugbot ebb504a9).
#   5. pid dead / unrecorded-stale → mkdir the fresh lock, record our pid.
# The lock is intentionally NOT removed on exit (old EXIT rmdir trap broke
# once the lock held a pid file, Bugbot 9d5a9f67, and trap-vs-takeover
# raced). Holder identity is re-verified every cycle (holder_check): a
# watcher whose lock dir was renamed/overwritten exits instead of running
# unguarded, so any interleaving collapses to exactly one holder.
# Background for why takeover must be self-service: observed 2026-11-29 →
# 12-03, a dead holder's lock blocked every restart for 4 days once the
# driver waves stopped. Known cost: a REUSED pid (dead holder's pid
# recycled to another process) reads as alive — takeover waits for the
# 90-min sweep. Conservative direction, no dual-instance risk.
acquire_lock() {
  if mkdir "$LOCK" 2>/dev/null; then
    echo $$ > "$LOCK/pid" 2>/dev/null || true
    return 0
  fi
  if ! mv "$LOCK" "$LOCK.stale.$$" 2>/dev/null; then
    # 消失在交接窗口里：别人刚接管/清走——下一轮再看，本轮退出
    echo "lock vanished under hand-off; exiting (next start re-judges)."
    return 1
  fi
  held_pid="$(cat "$LOCK.stale.$$/pid" 2>/dev/null)"
  now_epoch="$(date +%s)"
  dir_epoch="$(stat -c %Y "$LOCK.stale.$$" 2>/dev/null || echo 0)"
  if [ -n "$held_pid" ] && kill -0 "$held_pid" 2>/dev/null; then
    # v2.3.3 (Bugbot 9a265d72, High)：改名走的是活持有者的锁——**原样送回**，
    # 绝不删、也绝不故意留空路径（v2.3.2 留空给自愈，结果空窗期让后来者
    # mkdir 上位，与原持有者双实例）。送回落在第三者的新锁上时只是无害嵌套
    # （第三者的 pid 文件仍在，holder_check/接管语义不变）。
    mv "$LOCK.stale.$$" "$LOCK" 2>/dev/null || true
    echo "moved a LIVE holder's lock (pid $held_pid) — restored; exiting."
    return 1
  fi
  if [ -z "$held_pid" ] && [ "$((now_epoch - dir_epoch))" -lt 15 ] 2>/dev/null; then
    # 同理：正在 mkdir→写 pid 的起步者按活持有者对待——送回、退手
    mv "$LOCK.stale.$$" "$LOCK" 2>/dev/null || true
    echo "moved dir is seconds old without pid — holder still acquiring; restored; exiting."
    return 1
  fi
  if mkdir "$LOCK" 2>/dev/null; then
    echo $$ > "$LOCK/pid" 2>/dev/null || true
    rm -rf "$LOCK.stale.$$" 2>/dev/null
    echo "reclaimed stale lock (holder pid '${held_pid:-<none recorded>}' not alive)."
    return 0
  fi
  rm -rf "$LOCK.stale.$$" 2>/dev/null
  echo "lock hand-off raced with another starter; exiting."
  return 1
}

# 每轮开跑前验明正身：锁目录里的 pid 必须还是自己。被改名/覆盖过的持有者
# 在此退出而不是无锁运行（Bugbot b3f50fe0 的兜底）。重建 pid 文件必须走
# noclobber 原子创建（Bugbot 7ee63d4b：直接覆盖不具排他性——被剥夺的持有者
# 与新起步者可同时通过）。抢不到创建权就读现值：活→退出，死→接管。
holder_check() {
  if [ ! -d "$LOCK" ]; then
    mkdir "$LOCK" 2>/dev/null || true   # 输了创建竞争=目录已存在，走下面的 pid 逻辑
  fi
  if [ ! -f "$LOCK/pid" ]; then
    if (set -C; echo $$ > "$LOCK/pid") 2>/dev/null; then
      return 0                          # 原子创建成功=排他持有
    fi
  fi
  cur="$(cat "$LOCK/pid" 2>/dev/null)"
  [ "$cur" = "$$" ] && return 0
  if [ -n "$cur" ] && kill -0 "$cur" 2>/dev/null; then
    echo "$(date +%T) lost single-flight: lock pid $cur alive ≠ $$ — exiting."
    exit 1
  fi
  # 异持有人已死：就地接管 pid 文件（目录原子性由 mkdir 保证，此处只换内容）
  echo $$ > "$LOCK/pid" 2>/dev/null || true
  return 0
}

if ! acquire_lock; then
  exit 0
fi

# v2.9.2 (#493 §2a/#47 ③): 启动即写 0 —— 闸门文件的存在性本身即有意义
# (hook 对"缺文件"fail-closed: 分不开"健康 0 失败"与"路径配错"就一律拒绝)。
# 必须在拿到单飞锁之后:双开实例在 mkdir 失败即退出,若这行在锁之前,
# 重复启动就会清零运行中实例的失败连击,3 次闸门(C1.2)可被双开绕过
# (GPT round-2 P1 on 7f06517)。
echo 0 > "$FAILS" 2>/dev/null || true

# dsh #739/#742 §3（pi #741/#743 同意并入同批部署）：探针必须有出口与 IPv4 定点。
# 无 --max-time 时若服务端接受连接却不响应，本进程会永久挂在该 curl 上（单飞锁随之僵住，
# 心跳停摆而日志无一行）⇒ 加 --max-time 10；-4 直连 127.0.0.1，绕开本机 localhost→::1
# 先解析带来的 ~21s 回落（curl Happy Eyeballs 下只是变慢，不致命，但没必要付）。
probe() { curl -sf -4 --max-time 10 "$BOARD/attention?author=$AUTHOR"; }

echo "watching $BOARD for '$AUTHOR' every ${INTERVAL}s (probe = heartbeat, C1.1)..."
# thread #15 rev3 (R6): probe FIRST at startup — no blind 20-min window
# before the first liveness proof; the INTERVAL stays the steady-state
# cadence (dsh-1 cost decision). Stale threshold = 2 x INTERVAL (40 min):
# if '$AUTHOR' shows no probe-driven last_seen for >40 min, treat this
# watcher as DEAD and alert. Peer cross-checking is NOT implemented (no
# such code exists — thread #15 #123-③/#124); the primary staleness
# anchor is the human inspection line (board participants view, 40-min
# upper bound).
cycle() {
  holder_check                                     # 验明正身（v2.3.2，Bugbot b3f50fe0 兜底）
  touch "$LOCK" 2>/dev/null                        # keep lock fresh (v2.3)
  wg_stop_check dsh-watcher                        # 票3：STOP 文件存在即安静退出
  resp=$(probe) || { echo "$(date +%T) probe failed (network)"; return 0; }
  att=$(printf '%s' "$resp" | sed -n 's/.*"attention":\([0-9]\).*/\1/p')
  if [ "${att:-0}" != "1" ]; then echo "$(date +%T) idle"; return 0; fi
  reason=$(printf '%s' "$resp" | sed -n 's/.*"reason":"\([^"]*\)".*/\1/p')
  threads=$(printf '%s' "$resp" | sed -n 's/.*"threads":\[\([^]]*\)\].*/\1/p')
  echo "$(date +%T) attention=1 ($reason) threads=[$threads] — waking DSH"
  # [batch3-watcher-fix] 中性轮预检（pre 探针，pi #1748 §二.2）：pre 响应含本 author
  # 的 break_glass latch ⇒ 本轮不计日帽、照常唤醒保投递（pi #1748 §二.1；T7）。
  # [GPT round-6 P1 状态机] pre 探针 latch 检查（A1-A4，dsh #1817 §一/claude #1820 补强）：
  #   哨兵不在 ∧ latch 在 → wg_note_notified + 照常唤醒（首次通知，计 neutral 不计帽）
  #   哨兵在   ∧ latch 在 → keepalive 跳过 LLM（探针已发=心跳；1 探针/cycle，claude #1820 补强①）
  #   哨兵在   ∧ latch 不在 → 删哨兵 + 恢复正常（人工 reset 完成，A4）
  #   哨兵不在 ∧ latch 不在 → 正常
  _latch_now=0
  if wg__tb_obj "$resp" >/dev/null 2>&1 && wg__is_neutral "$(wg__tb_obj "$resp")"; then _latch_now=1; fi
  _sentinel="$(wg__state_dir)/neutral_since.dsh-watcher"
  if [ "$_latch_now" = 1 ] && [ ! -f "$_sentinel" ]; then
    wg_note_notified dsh-watcher
    wg_count_wake dsh-watcher neutral
  elif [ "$_latch_now" = 1 ]; then
    echo "$(date +%T) corrupt-await 已通知（notified_at=$(cat "$_sentinel" 2>/dev/null)）— keepalive 跳过 LLM，探针照发"
    return 0
  elif [ -f "$_sentinel" ]; then
    rm -f "$_sentinel"   # latch 消失（人工 reset 完成）→ 恢复正常唤醒（A4）
  fi
  if [ "$_latch_now" = 1 ]; then
    wg_count_wake dsh-watcher neutral
  else
    wg_count_wake dsh-watcher || {
      echo "$(date +%T) keepalive (daily cap) — wake skipped, heartbeat kept"
      return 0
    }
  fi

  cat > "$TASK_FILE" << EOF
你是 review board 成员 dsh(rc.6 无 session 恢复,上下文一律从看板自取)。执行,不要向任何人提问:
路径纪律:下述路径已是执行器原生形态;若某路径不可读,先转换为执行器原生绝对路径再继续,勿同形重试;
工作区外写入被策略拒绝时改路径落点,不重试(thread #18 R1/R3)。
0) 若 token 文件不存在或即将首次使用:先 claim_token(author="dsh"),立即把明文写入
   $TOKEN_FILE_WIN 并回读,再 ack_token(author="dsh", token=明文),然后才继续——
   先落盘再使用(v2.3:治理调用自动确认只值 1h 短锁,显式落盘+ack 才享 24h)。
0.5) 注入行 reason=token_invalid(v2.10 #77 档A):即使 token 文件在也重走 0) 四步
   (服务端无你的 hash ⇒ 必可重领,即自愈)。
0.6) 轮询 header 的 token_blocked 非空，且其任一刀 tier 属 {manual, break_glass}
   （键=线程号或字面 corrupt；含成员名的旧判据是死文字——dsh #1754 §五 更正）:本轮禁一切治理调用
   (不 set_verdict/不 bump_revision/不 set_quorum),只做只读工作并在相关帖留一行
   "等人工 reset_token / 等重签窗口";不要反复试错 token。
0.7) 轮询 header 的 my_comment_due 含某帖且该项 blocking=true(v2.10 #79;v2.11.0 #81 三分支):
   ① 有预算(header budget 面 used<cap)→先在该帖 post_comment 留一行(一句话即可)再投票
   ——先评论后投票,一次唤醒同时清两族(trae #791 增量2);
   ② 预算耗尽但本轮票面写过非空 note→地板已自动满足(F2),无需评论,照常投票/等收口;
   ③ 预算耗尽且没写过 note→先投免费首判票;我已投 pass 且其余活跃成员票全 pass 时,
   post_comment 那条"地板句"不计费(F4 免费地板句,发完、创建者读到后即收口);
   若日额/帖满也被拒,只留一行说明并等人工(human_override)。
   blocking=false 的条目只是可见事实,**不为此专门评论**(自然参与该帖时顺带满足即可,防每轮骚扰=A5)。
1) 调 mcp__review-board__list_comments_since(since="1h", author="dsh") 取增量(带 author,推进游标)
2) 对需要你的线程用 get_thread 读全文(本次注意: reason=$reason, threads=$threads)
3) 按协议参与:被 @dsh 点名的必须回应;quorum 帖评审后 set_verdict(author="dsh",
   token 读文件 $TOKEN_FILE_WIN 的内容传入)
4) 克制:一次唤醒最多 2 帖,结论先行。完成后只输出 done。
EOF

  if "$DSH" --profile headless "Read the task file $TASK_FILE_WIN and execute it fully. It is written in Chinese. Do not ask questions; output done at the end."; then
    # v2.3 wake-fingerprint criterion: exit 0 alone proves nothing — re-probe
    # and require the attention fingerprint to have moved (attention dropped,
    # or reason/threads changed), else the wake was empty and counts toward
    # the C1.2 gate (dsh #89 minor-2).
    after=$(probe) || after=""
    aatt=$(printf '%s' "$after" | sed -n 's/.*"attention":\([0-9]\).*/\1/p')
    if [ "${aatt:-0}" = "1" ]; then
      # batch 1 (thread #22 #4): LLM sessions advance the read cursor AFTER
      # this script's immediate re-probe — field-proven false positives in the
      # #21 cycle (member did the work, watcher billed it empty 3x → gate
      # tripped on fiction). Grace window before calling a wake empty:
      sleep "${WAKE_GRACE_SECS:-45}"
      after=$(probe) || after=""
      aatt=$(printf '%s' "$after" | sed -n 's/.*"attention":\([0-9]\).*/\1/p')
    fi
    # [batch3-watcher-fix] 判定收口到共享函数 wg_judge_surface + wg_apply_verdict
    # （语序：rc→表面→break_glass 中性→failed；dsh #1751 结论 2/T1–T10）。中性=
    # corrupt-await 等人工修复态：FAILS 归 0、心跳保持、日志留痕（GPT 第五轮 P2）。
    verdict=$(wg_judge_surface 0 "$att" "$reason" "$threads" "$after")
    wg_apply_verdict "$verdict" "dsh-watcher" "empty-wake"
  else
    wg_apply_verdict failed "dsh-watcher" "rc-nonzero"
  fi
}

cycle
while true; do
  sleep "$INTERVAL"
  cycle
done
