#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex 真实工作状态探测（v7）。

关键区分：Codex 进程常驻 ≠ 模型在工作。
只有当 Codex 确实存在模型调用/执行活动时，Manager 才跳过本轮会话。
"""
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

from store import clip, now_iso

DAEMON_PATTERNS = (
    "app-server --listen", "app-server daemon pid-update-loop",
    "codex app-server daemon", "codex-code-mode-host",
    "guardian.py", "manager_agent/kernel.py", "manager_agent/cli.py",
    "codex_activity.py",
)


def _ps_rows():
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,stat=,args="], text=True, timeout=10)
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        rows.append({"pid": pid, "ppid": ppid, "stat": parts[2], "args": parts[3]})
    return rows


def _is_codex_cli(args):
    """只认可执行文件名就是 codex 的进程，避免把含 codex 字样的 shell 命令误计入。"""
    s = str(args or "").strip()
    if not s:
        return False
    first = s.split(None, 1)[0]
    if Path(first).name != "codex":
        return False
    return "app-server" not in s


def _tail_lines(path, max_bytes=65536):
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - max_bytes))
            raw = f.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        return lines[1:] if size > max_bytes and lines else lines  # 丢弃可能被截断的首行
    except Exception:
        return []


def _open_turns_in_file(path):
    """基于 task_started / task_complete 事件判断是否存在未闭合的 turn。"""
    opens = {}
    for line in _tail_lines(path):
        try:
            d = json.loads(line)
        except Exception:
            continue
        p = d.get("payload") or {}
        t = p.get("type")
        tid = p.get("turn_id") or p.get("root_turn_id")
        if not tid:
            continue
        if t == "task_started":
            opens[tid] = d.get("timestamp") or ""
        elif t == "task_complete":
            opens.pop(tid, None)
    return opens


def probe_codex_activity(cfg=None, state=None):
    """返回 Codex 是否有模型在工作，以及可核验的信号明细。"""
    cfg = cfg or {}
    cc = cfg.get("codex") or {}
    ac = cfg.get("codex_activity") or {}
    window = float(ac.get("active_window_sec", 180))
    max_scan = float(ac.get("max_scan_age_sec", 21600))
    tail_files = int(ac.get("max_scan_files", 40))
    me = os.getpid()
    now = time.time()

    reasons = []
    open_turns = []
    recent_writes = []
    active_exec = []
    tool_children = []
    idle_processes = []

    # 1) 会话 JSONL：未闭合 turn + 近期写入
    sessions = Path(cc.get("sessions_dir") or "/root/.codex/sessions")
    if sessions.exists():
        cands = []
        try:
            for p in sessions.glob("**/*.jsonl"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_size > 0 and (now - st.st_mtime) <= max_scan:
                    cands.append((st.st_mtime, st.st_size, p))
        except Exception:
            cands = []
        cands.sort(reverse=True)
        for mtime, _size, p in cands[:tail_files]:
            age = now - mtime
            if age <= window:
                recent_writes.append({"file": p.name, "age_sec": round(age, 1)})
            for tid, started in _open_turns_in_file(p).items():
                if age <= window:
                    open_turns.append({"session": p.name[:80], "turn_id": str(tid)[:80],
                                       "started_at": started, "age_sec": round(age, 1)})
    if open_turns:
        reasons.append("open_model_turn")
    if recent_writes:
        reasons.append("recent_session_write")

    # 2) 进程：codex exec（实际派发执行）/ 常驻 CLI / 工具子进程
    rows = _ps_rows()
    cli_pids = set()
    for r in rows:
        args = r["args"]
        pid = r["pid"]
        if pid == me or "Z" in r["stat"] or any(p in args for p in DAEMON_PATTERNS):
            continue
        if not _is_codex_cli(args):
            continue
        cli_pids.add(pid)
        if " exec " in (" " + args + " ") or args.rstrip().endswith(" exec"):
            active_exec.append({"pid": pid, "args": clip(args, 240)})
        else:
            idle_processes.append({"pid": pid, "args": clip(args, 240)})
    if active_exec:
        reasons.append("active_codex_exec")

    for r in rows:
        if r["ppid"] in cli_pids and r["pid"] != me and "Z" not in r["stat"]:
            tool_children.append({"pid": r["pid"], "ppid": r["ppid"], "args": clip(r["args"], 200)})
    if tool_children:
        reasons.append("tool_execution_child")

    busy = bool(open_turns or recent_writes or active_exec or tool_children)
    return {
        "busy": busy,
        "reasons": reasons,
        "open_turns": open_turns[:5],
        "recent_writes": recent_writes[:5],
        "active_exec": active_exec[:5],
        "tool_children": tool_children[:5],
        "idle_processes": idle_processes[:5],
        "resident_process_count": len(idle_processes),
        "active_window_sec": window,
        "checked_at": now_iso(),
    }
