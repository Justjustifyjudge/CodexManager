#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v7 · 主循环内核（沿用 guardian 全部保护规则 + I0-I18）。

关键保护（绝不破坏）：
  - Codex 有模型在工作 / hold / 网络错误暂停 / A3 红线：不调用 DS1214 写上下文、不派发
  - 网络错误 → 暂停到下一个 3h 节点
  - 人在场方向绝对权威；离线仅关键节点可临时自治且必须冻结父快照 + 待裁决
  - 单实例 flock，non-disruptive，不 kill 其他用户进程
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent


def extract_session_id(text):
    """从 Codex exec 输出中提取 session id（供人对具体会话直接介入）。"""
    m = re.search(r"session\s+id:\s*([0-9a-fA-F-]{8,})", str(text or ""))
    return m.group(1).strip().lower() if m else None
sys.path.insert(0, str(BASE))

from store import Store, clip, now_iso, parse_iso, redact, try_lock, short_lock
from context_manager import ContextManager, SYSTEM_PROMPT
from direction_tree import DirectionTree
from plans import PlanRegistry
from human_channel import HumanChannel
from policy import Policy
from progress_ledger import ProgressLedger
from tools import ReadOnlyTools
from inbox import MessageQueue
from conversation import ConversationLog
from codex_activity import probe_codex_activity
from dashboard_render import render_dashboard as render_dashboard_html
from commands import handle_message

STOP_REQUESTED = False

NETWORK_ERROR_PATTERNS = [
    r"error sending request for url", r"error sending request",
    r"connection failed", r"failed to connect",
    r"connection reset by peer|\bECONNRESET\b|\bECONNREFUSED\b|\bETIMEDOUT\b|\bENOTFOUND\b|\bEAI_AGAIN\b|\bEPIPE\b",
    r"socket hang up", r"proxy CONNECT aborted", r"network error",
    r"(?:connection|connect|request|read|proxy)\s+timed out",
    r"responses_websocket:\s*failed to connect",
    r"failed to refresh available models:\s*Connection failed",
    r"token_exchange_failed", r"oauth token connection failed",
    r"\b(?:502|503|504)\s+(?:bad gateway|service unavailable|gateway timeout)",
]

CYCLE_PROMPT = """当前时间：{now}
当前项目：{project}；当前枝：{branch}；回滚点：{rollback_point}；人在线：{human_online}
方向陈述：{direction_statement}

自上次检查以来 Codex 会话的新增摘要（共 {n} 个片段）：
{summary}

请以严格 JSON 输出决策，不要 Markdown 代码块、不要额外解释：
{{"decision":"advance|hold|ask_human","reason":"中文简短理由","next_instruction":"给 Codex 的一条范围受限的可执行指令；hold/ask_human 时为空字符串","confidence":0.8,"estimated_minutes":30,"reversible":true,"key_node":false,"key_reasons":[],"alternatives":[],"selected_branch":null,"exploration":false,"loop_guard":false,"redline":false}}

字段说明：
- 仅当摘要中存在明确可执行的下一步且不涉及方向变更时用 advance；一次只给一条指令，须自带路径/目标/验收标准。
- 任务完成、等待外部资源/人确认、或下一步不明确时用 hold。
- 若出现**关键节点**（核心假设证伪、评测口径重构、叙事重定位、阶段转换、跨项目重大取舍）且存在两个**完全不同的叙事/开发方向**，用 ask_human 并填写 key_node=true、key_reasons、alternatives（每项含 branch_id、direction_statement、direction_layer=narrative、mutually_exclusive=true、acceptance_criteria 数组、score）与 selected_branch。
- 普通调参/sweep/加 baseline/顺序调整一律 key_node=false、alternatives=[]，不得开枝。
- 若指令涉及删除数据、rm -rf、git reset --hard、kill、改密钥、对外发布，设 redline=true。"""


def find_network_error(text, cfg=None):
    if not text:
        return None
    ne = (cfg or {}).get("network_error", {}) or {}
    for pat in ne.get("patterns") or NETWORK_ERROR_PATTERNS:
        m = re.search(pat, text, re.I)
        if m:
            return m.group(0)
    return None


def network_error_in_line(d, cfg=None):
    if not isinstance(d, dict):
        return None
    t = d.get("type")
    p = d.get("payload") or {}
    if t == "event_msg":
        pt = p.get("type", "")
        if pt in ("error", "stream_error", "api_error", "turn_aborted"):
            if pt == "turn_aborted" and str(p.get("reason") or "") in ("interrupted", "user_requested", "completed"):
                return None
            return find_network_error(json.dumps(p, ensure_ascii=False), cfg)
        return None
    if t == "response_item":
        pt = p.get("type", "")
        if pt == "message" and p.get("role") == "assistant":
            content = p.get("content") or []
            parts = [c.get("text", "") for c in content if isinstance(c, dict)] if isinstance(content, list) else [content]
            return find_network_error("\n".join(str(x) for x in parts), cfg)
        if pt == "reasoning":
            content = p.get("content") or []
            parts = [c.get("text", "") for c in content if isinstance(c, dict)] if isinstance(content, list) else [str(content)]
            return find_network_error("\n".join(str(x) for x in parts), cfg)
    return None


def codex_running(exclude_pids=None):
    exclude_pids = set(exclude_pids or [])
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,stat=,args="], text=True, timeout=10)
    except Exception:
        return False, []
    hits = []
    me = os.getpid()
    daemon_patterns = ("app-server --listen", "app-server daemon pid-update-loop",
                       "codex app-server daemon", "codex-code-mode-host",
                       "guardian.py", "manager_agent/kernel.py", "kernel.py")
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid_s, stat, args = parts
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if pid == me or pid in exclude_pids or "Z" in stat:
            continue
        if any(p in args for p in daemon_patterns):
            continue
        if re.search(r"(^|\s|/)codex(\s|$)", args) and "app-server" not in args:
            hits.append({"pid": pid, "stat": stat, "args": args[:300]})
    return bool(hits), hits


class ManagerKernel:
    def __init__(self, base=None, cfg=None, store=None):
        self.base = Path(base or os.environ.get("MANAGER_AGENT_HOME", "./manager_agent")).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg or self.load_config()
        self.store = store or Store(self.base)
        self.ctx = ContextManager(self.store, self.cfg)
        self.tree = DirectionTree(self.store, self.cfg)
        self.plans = PlanRegistry(self.store, self.cfg)
        self.human = HumanChannel(self.store, self.cfg)
        self.policy = Policy(self.store, self.cfg)
        self.tools = ReadOnlyTools(self.store, self.cfg, self.tree, self.plans, self.ctx)
        self.progress = ProgressLedger(self.store, self.cfg, self.tree, self.plans, self.human, self.ctx)
        self.inbox = MessageQueue(self.store)
        self.convo = ConversationLog(self.store)
        self.project = self.cfg.get("project", "DemoProject")
        self.state_path = self.store.path("state.json")
        self.ledger_path = self.store.path("instructions.jsonl")
        self.dispatch_dir = self.store.path("dispatched")
        self.pid_path = self.store.path("manager.pid")
        self.lock_path = self.store.path("manager.lock")

    def load_config(self):
        defaults = {
            "project": "DemoProject",
            "ds1214": {
                "url": "<YOUR_LLM_API_URL>",
                "api_key": "", "model": "<your-model-id>",
                "reasoning_effort": "medium", "max_tokens": 4096,
                "temperature": 0.2, "timeout_seconds": 90, "max_retries": 3,
            },
            "interval_hours": 3, "proxy": "auto",
            "direction_tree": {"repo_root": "./workspace", "doc_root": "./workspace/paper",
                               "max_active_branches": 2, "max_key_nodes_per_project": 12,
                               "freeze_parent_before_branch": True,
                               "verify_rollback_before_switch": True,
                               "offline_branch_requires_pending_review": True,
                               "require_mutually_exclusive_narrative": True,
                               "rollback_executes_git_reset": False},
            "execution_profile": {"cwd": "./workspace", "python_env": "<your-python-env>",
                                  "gpu_visible": "0,1,2,3", "sandbox": "danger-full-access",
                                  "timeout_seconds": 3600, "session_strategy": "resume_or_new",
                                  "watch_interval_minutes": 30, "frequent_switch_disabled": True,
                                  "resource_redline": {"reserve_ratio": 0.20, "min_free_disk_gb": 50},
                                  "non_disruptive": True},
            "codex": {"bin": "codex", "sessions_dir": "./.codex/sessions",
                      "cwd": "./workspace", "exec_mode": "resume_or_new", "session_id": None,
                      "max_resume_session_bytes": 8388608, "sandbox": "danger-full-access",
                      "timeout_seconds": 3600, "max_prompt_context_chars": 3000},
            "context": {"api_budget_chars": 32000, "api_budget_min_chars": 12000,
                        "disk_max_chars": 1048576, "compact_every_advances": 10},
            "network_error": {"enabled": True, "pause_until_next_node": True},
            "autonomy": {"a0_max_minutes": 60, "a0_min_confidence": 0.70,
                         "offline_provisional_autonomy": True,
                         "human_reply_timeout_minutes": 180},
            "tools": {"project_roots": ["./workspace"], "max_calls_per_cycle": 4,
                      "max_total_chars": 24000, "timeout_seconds": 5, "doc_aliases": {}},
            "human_channel": {"enabled": True, "ui_host": "127.0.0.1", "ui_port": 8792},
            "input_box": {"enabled": True, "host": "127.0.0.1", "port": 8792, "poll_seconds": 1.5},
        }
        cfg_file = self.base / "config.json"
        if cfg_file.exists():
            user = json.loads(cfg_file.read_text(encoding="utf-8"))
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(defaults.get(k), dict):
                    defaults[k].update(v)
                else:
                    defaults[k] = v
        return defaults

    def state(self, default=None):
        return self.store.load_json(self.state_path, default or {"file_offsets": {}, "total_cycles": 0, "total_advances": 0})

    def save_state(self, st):
        self.store.write_json(self.state_path, st)

    # ---------- DS1214 调用（仅标准库） ----------
    def resolve_proxy(self):
        p = self.cfg.get("proxy", "auto")
        if p != "auto":
            return p or ""
        env_file = Path("./.codex/.env")
        if not env_file.exists():
            return ""
        for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*(?:HTTPS_PROXY|https_proxy|ALL_PROXY|all_proxy)\s*=\s*(.+?)\s*$", line)
            if m:
                return m.group(1).strip()
        return ""

    def call_ds1214(self, messages):
        ds = self.cfg["ds1214"]
        if not ds.get("api_key"):
            raise RuntimeError("DS1214 api_key 未配置")
        payload = {
            "model": ds.get("model", "<your-model-id>"),
            "messages": messages,
            "temperature": ds.get("temperature", 0.2),
            "max_tokens": ds.get("max_tokens", 4096),
        }
        if ds.get("reasoning_effort"):
            payload["reasoning_effort"] = ds["reasoning_effort"]
        proxy = self.resolve_proxy()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}) if proxy else urllib.request.ProxyHandler({})
        )
        last_err = None
        for attempt in range(1, int(ds.get("max_retries", 3)) + 1):
            try:
                req = urllib.request.Request(
                    ds["url"], data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": "Bearer " + ds["api_key"], "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=int(ds.get("timeout_seconds", 90))) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                content = data["choices"][0]["message"].get("content", "")
                if not content:
                    raise RuntimeError("DS1214 返回空内容")
                return content
            except Exception as e:
                last_err = e
                if attempt < int(ds.get("max_retries", 3)):
                    time.sleep(1.5 * attempt)
        raise RuntimeError(f"DS1214 调用失败: {last_err}")

    def parse_decision(self, text):
        s = text.strip()
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
        if fenced:
            s = fenced.group(1)
        else:
            a, b = s.find("{"), s.rfind("}")
            if a < 0 or b <= a:
                raise ValueError("DS1214 未返回 JSON 决策: " + clip(text, 300))
            s = s[a:b + 1]
        d = json.loads(s)
        decision = str(d.get("decision", "")).strip().lower()
        if decision not in ("advance", "hold", "ask_human"):
            raise ValueError("非法 decision: " + str(d.get("decision")))
        instruction = str(d.get("next_instruction") or "").strip()
        if decision == "advance" and len(instruction) < 5:
            decision = "hold"
        return {
            "decision": decision, "reason": str(d.get("reason") or "").strip(),
            "next_instruction": instruction,
            "confidence": float(d.get("confidence", 0.8) or 0.8),
            "estimated_minutes": float(d.get("estimated_minutes", 30) or 30),
            "reversible": bool(d.get("reversible", True)),
            "key_node": bool(d.get("key_node", False)),
            "key_reasons": d.get("key_reasons") or [],
            "alternatives": d.get("alternatives") or [],
            "selected_branch": d.get("selected_branch"),
            "exploration": bool(d.get("exploration", False)),
            "loop_guard": bool(d.get("loop_guard", False)),
            "redline": bool(d.get("redline", False)),
        }

    # ---------- 护栏观测 ----------
    def guard_watch(self):
        ep = self.cfg.get("execution_profile", {})
        if ep.get("frequent_switch_disabled", True):
            return {"redline_ok": True, "non_disruptive": True, "checked_at": now_iso(), "switched": False}
        red = ep.get("resource_redline", {}) or {}
        ok = True
        reasons = []
        try:
            out = subprocess.check_output(["df", "-h", ep.get("cwd", "./workspace")], text=True, timeout=5)
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 5 and parts[4].rstrip("%").isdigit():
                    free_gb = int(parts[3]) / 1048576 if parts[3].isdigit() else 999
                    if free_gb < float(red.get("min_free_disk_gb", 50)):
                        ok = False
                        reasons.append("disk_below_redline")
        except Exception:
            pass
        return {"redline_ok": ok, "reasons": reasons, "non_disruptive": True,
                "checked_at": now_iso(), "switched": False}

    # ---------- Codex 摘要增量采集 ----------
    def collect_summary(self, state):
        sessions_dir = Path(self.cfg["codex"]["sessions_dir"])
        if not sessions_dir.exists():
            return []
        files = sorted(sessions_dir.glob("**/*.jsonl"), key=lambda p: p.stat().st_mtime)
        offsets = state.setdefault("file_offsets", {})
        digests = []
        ne_enabled = bool((self.cfg.get("network_error") or {}).get("enabled", True))
        for path in files:
            key = str(path)
            size = path.stat().st_size
            off = int(offsets.get(key, 0))
            if off > size:
                off = 0
            if off == size:
                continue
            with path.open("rb") as f:
                f.seek(off)
                raw = f.read()
            cut = raw.rfind(b"\n")
            if cut < 0:
                continue
            valid = raw[:cut + 1]
            new_off = off + len(valid)
            text = valid.decode("utf-8", errors="replace")
            session_id = path.stem.split("-")[-1]
            cwd = originator = last_user = last_assistant = last_complete = last_ts = ""
            tokens = line_count = 0
            network_errors = []
            for line in text.splitlines():
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                line_count += 1
                t = d.get("type")
                p = d.get("payload") or {}
                if ne_enabled:
                    hit = network_error_in_line(d, self.cfg)
                    if hit:
                        desc = f"{t}/{p.get('type', '')}: {hit}"
                        if desc not in network_errors and len(network_errors) < 5:
                            network_errors.append(desc)
                ts = d.get("timestamp", "")
                if ts:
                    last_ts = ts
                if t == "session_meta":
                    session_id = p.get("session_id") or session_id
                    cwd = p.get("cwd", "")
                    originator = p.get("originator", "")
                elif t == "response_item" and p.get("type") == "message":
                    content = p.get("content") or []
                    parts = [c.get("text", "") for c in content if isinstance(c, dict)] if isinstance(content, list) else [content]
                    body = "\n".join(x for x in parts if x).strip()
                    if p.get("role") == "user" and body and "<environment_context>" not in body and "<skills_instructions>" not in body:
                        last_user = body
                    elif p.get("role") == "assistant" and body:
                        last_assistant = body
                elif t == "event_msg":
                    if p.get("type") == "task_complete" and p.get("last_agent_message"):
                        last_complete = p["last_agent_message"]
                    elif p.get("type") == "token_count":
                        tu = (p.get("info") or {}).get("total_token_usage") or {}
                        tokens = max(tokens, int(tu.get("total_tokens", 0) or 0))
            offsets[key] = new_off
            if line_count == 0 or not (last_user or last_assistant or last_complete or network_errors):
                continue
            digests.append({
                "session_id": session_id, "cwd": cwd, "originator": originator,
                "last_user": last_user, "last_assistant": last_assistant,
                "last_complete": last_complete, "tokens": tokens, "lines": line_count,
                "last_ts": last_ts, "network_errors": network_errors, "file": key,
            })
        return digests

    def build_summary_text(self, digests, limit=16000):
        blocks = []
        for i, d in enumerate(digests, 1):
            blocks.append("\n".join([
                f"--- 片段 {i} ---", f"session_id: {d['session_id']}",
                f"cwd: {d['cwd']}  originator: {d['originator']}  tokens: {d['tokens']}  时间: {d['last_ts']}",
                ("用户最近指令:\n" + clip(d["last_user"], 1500)) if d["last_user"] else "",
                ("Codex 最近结论/摘要:\n" + clip(d["last_complete"] or d["last_assistant"], 3000)) if (d["last_complete"] or d["last_assistant"]) else "",
            ]))
        return clip("\n\n".join(blocks), limit)

    # ---------- 派发 Codex ----------
    def build_codex_env(self):
        env = os.environ.copy()
        env_file = Path("./.codex/.env")
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
                if m:
                    env[m.group(1)] = m.group(2)
        ep = self.cfg.get("execution_profile", {})
        if ep.get("gpu_visible"):
            env["CUDA_VISIBLE_DEVICES"] = str(ep["gpu_visible"])
        env["PATH"] = "" + env.get("PATH", "")
        return env

    def choose_session(self, digests):
        cc = self.cfg["codex"]
        if cc.get("session_id"):
            return cc["session_id"]
        cwd = self.cfg.get("execution_profile", {}).get("cwd") or cc.get("cwd", "")
        max_bytes = int(cc.get("max_resume_session_bytes", 8388608))
        preferred = [d for d in digests if not cwd or d.get("cwd") == cwd]
        for d in reversed(preferred or digests):
            p = Path(d.get("file", ""))
            if p.exists() and p.stat().st_size <= max_bytes:
                return d["session_id"]
        return None

    def dispatch_to_codex(self, instruction, digests, force_new=False):
        cc = self.cfg["codex"]
        ep = self.cfg.get("execution_profile", {})
        cwd = ep.get("cwd") or cc.get("cwd") or "./workspace"
        mode = cc.get("exec_mode", "resume_or_new")
        bin_path = cc.get("bin", "codex")
        env = self.build_codex_env()
        note = clip(self.build_summary_text(digests, cc.get("max_prompt_context_chars", 3000)),
                    cc.get("max_prompt_context_chars", 3000))
        prompt = instruction + ("\n\n【监督器提供的近期摘要】\n" + note if note else "")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + str(os.getpid())
        self.dispatch_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = self.dispatch_dir / f"{stamp}.prompt.md"
        out_file = self.dispatch_dir / f"{stamp}.result.txt"
        last_msg_file = self.dispatch_dir / f"{stamp}.last_message.txt"
        prompt_file.write_text(prompt, encoding="utf-8")

        base = [bin_path, "exec", "--skip-git-repo-check", "--output-last-message", str(last_msg_file)]
        sandbox = ep.get("sandbox") or cc.get("sandbox", "danger-full-access")
        if sandbox == "danger-full-access":
            base.append("--dangerously-bypass-approvals-and-sandbox")
        elif sandbox == "workspace-write":
            base.append("--approve-for-me")
        else:
            base += ["-s", "read-only"]

        def run_cmd(cmd, label):
            self.store.audit("codex_dispatch", mode=label, cmd=" ".join(cmd[:8]),
                             cwd=cwd, prompt_file=str(prompt_file), ds_context_written=False)
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                                  cwd=cwd, env=env, timeout=int(ep.get("timeout_seconds") or cc.get("timeout_seconds", 3600)))
            tail = (proc.stdout or "")[-3000:] + "\n" + (proc.stderr or "")[-1000:]
            if last_msg_file.exists():
                tail += "\n[codex last message]\n" + last_msg_file.read_text(encoding="utf-8", errors="replace")[-3000:]
            out_file.write_text(tail, encoding="utf-8")
            return proc.returncode, tail

        if force_new:
            mode = "new"
        session_id = None if force_new else (self.choose_session(digests) if mode in ("resume", "resume_or_new") else None)
        if mode == "resume" and not session_id:
            return {"mode": "new", "codex_exit": -1, "error": "resume 模式但找不到可用 session_id"}
        try:
            if session_id:
                rc, tail = run_cmd(base + ["resume", session_id, "-"], "resume")
                found = extract_session_id(tail)
                result = {"mode": "resume", "session_id": found or session_id,
                          "codex_exit": rc, "output_file": str(out_file)}
            else:
                rc, tail = run_cmd(base + ["-C", cwd, "-"], "new")
                result = {"mode": "new", "session_id": extract_session_id(tail),
                          "codex_exit": rc, "output_file": str(out_file)}
            result["tail"] = clip(tail, 800)
            result["network_error"] = find_network_error(tail, self.cfg) if (self.cfg.get("network_error") or {}).get("enabled", True) else None
            return result
        except subprocess.TimeoutExpired:
            return {"mode": "resume" if session_id else "new", "codex_exit": -2, "error": "timeout"}
        except Exception as e:
            return {"mode": "resume" if session_id else "new", "codex_exit": -1, "error": redact(str(e))[:300]}

    def intervene_codex_session(self, session_id, text):
        """人对指定 Codex 会话的直接介入：A3 红线仍硬拦；不写 DS 上下文、不触碰其他进程。"""
        sid = str(session_id or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f-]{8,}", sid):
            return {"ok": False, "error": "invalid_session_id", "codex_exit": -1}
        instruction = clip(str(text or "").strip(), 20000)
        if not instruction:
            return {"ok": False, "error": "empty_text", "codex_exit": -1}
        redlines = (self.cfg.get("autonomy") or {}).get("a3_redlines") or []
        hit = next((str(r) for r in redlines if r and str(r).lower() in instruction.lower()), None)
        if hit:
            return {"ok": False, "error": "a3_redline:" + hit, "a3_block": True, "codex_exit": -1}
        act = probe_codex_activity(self.cfg, self.state())
        if any(str(o.get("session", "")).startswith(sid[:8]) for o in (act.get("open_turns") or [])):
            return {"ok": False, "error": "session_busy", "codex_exit": -1}
        cc = self.cfg["codex"]
        ep = self.cfg.get("execution_profile", {})
        cwd = ep.get("cwd") or cc.get("cwd") or "./workspace"
        bin_path = cc.get("bin", "codex")
        env = self.build_codex_env()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + str(os.getpid())
        self.dispatch_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = self.dispatch_dir / f"intervene_{sid[:8]}_{stamp}.prompt.md"
        out_file = self.dispatch_dir / f"intervene_{sid[:8]}_{stamp}.result.txt"
        last_msg_file = self.dispatch_dir / f"intervene_{sid[:8]}_{stamp}.last_message.txt"
        prompt_file.write_text(instruction, encoding="utf-8")
        base = [bin_path, "exec", "--skip-git-repo-check", "--output-last-message", str(last_msg_file)]
        sandbox = ep.get("sandbox") or cc.get("sandbox", "danger-full-access")
        if sandbox == "danger-full-access":
            base.append("--dangerously-bypass-approvals-and-sandbox")
        elif sandbox == "workspace-write":
            base.append("--approve-for-me")
        else:
            base += ["-s", "read-only"]
        cmd = base + ["resume", sid, "-"]
        self.store.audit("codex_human_intervene", mode="intervene_resume", session_id=sid,
                         cwd=cwd, prompt_file=str(prompt_file), ds_context_written=False)
        try:
            proc = subprocess.run(cmd, input=instruction, capture_output=True, text=True,
                                  cwd=cwd, env=env,
                                  timeout=int(ep.get("timeout_seconds") or cc.get("timeout_seconds", 3600)))
            last_msg = last_msg_file.read_text(encoding="utf-8", errors="replace").strip() if last_msg_file.exists() else ""
            tail = ((proc.stdout or "")[-6000:] + "\n" + (proc.stderr or "")[-2000:] +
                    ("\n[codex last message]\n" + last_msg if last_msg else ""))
            out_file.write_text(tail, encoding="utf-8")
            return {"ok": proc.returncode == 0, "mode": "intervene_resume", "session_id": sid,
                    "codex_exit": proc.returncode, "output_file": str(out_file),
                    "last_message": clip(last_msg, 20000), "tail": clip(tail, 20000),
                    "network_error": find_network_error(tail, self.cfg)
                    if (self.cfg.get("network_error") or {}).get("enabled", True) else None}
        except subprocess.TimeoutExpired:
            return {"ok": False, "mode": "intervene_resume", "session_id": sid, "codex_exit": -2, "error": "timeout"}
        except Exception as e:
            return {"ok": False, "mode": "intervene_resume", "session_id": sid,
                    "codex_exit": -1, "error": redact(str(e))[:300]}

    def enter_network_pause(self, state, evidence):
        now_dt = datetime.now().astimezone()
        interval = max(0.1, float(self.cfg.get("interval_hours", 3)))
        ne = self.cfg.get("network_error") or {}
        if not ne.get("pause_until_next_node", True):
            self.store.audit("codex_network_error_no_pause", error=clip(evidence, 400), ds_context_written=False)
            return
        due = parse_iso(state.get("next_cycle_at"))
        resume_at = due if (due and due > now_dt) else (now_dt + timedelta(hours=interval))
        state["paused_until"] = resume_at.isoformat(timespec="seconds")
        state["last_skip_reason"] = "codex_network_error"
        state["last_network_error"] = clip(evidence, 500)
        self.save_state(state)
        self.store.audit("pause_codex_network_error", ds_context_written=False,
                         paused_until=state["paused_until"], error=clip(evidence, 400))

    # ---------- 主循环单轮 ----------
    def drain_inbox(self, allow_cycle=False, force_seq=None):
        return self.inbox.drain(lambda rec: handle_message(self, rec, allow_cycle=allow_cycle),
                                force_seq=force_seq)

    def _note(self, text, role="manager", kind="manager_note", detail=None):
        """向人机会话时间线写一条 Manager 状态/判断摘要（不写 DS1214 上下文）。"""
        try:
            self.convo.append(role, kind, text, detail)
        except Exception as e:
            self.store.audit("conversation_append_error", error=str(e)[:200], ds_context_written=False)

    def render_dashboard(self):
        dash = self.progress.derive_dashboard(self.state())
        out = render_dashboard_html(self.store, inbox=self.inbox)
        return {"dashboard": dash, "html": out}

    def cycle(self, dry_run=False):
        """包装：保证任何分支退出都由 Manager 重绘静态看板。"""
        try:
            return self._cycle_inner(dry_run=dry_run)
        finally:
            try:
                self.render_dashboard()
            except Exception as e:
                self.store.audit("dashboard_render_error", error=str(e)[:300], ds_context_written=False)

    def _cycle_inner(self, dry_run=False):
        self.drain_inbox(allow_cycle=False)
        state = self.state()
        now_dt = datetime.now().astimezone()

        # 0. 网络错误暂停窗口
        paused_until = parse_iso(state.get("paused_until"))
        if paused_until and now_dt < paused_until:
            state["last_skip_reason"] = "paused_codex_network_error"
            self.save_state(state)
            self.store.audit("skip_paused_codex_network_error", ds_context_written=False,
                             paused_until=state["paused_until"])
            self._note("网络错误暂停中，恢复时间 " + str(state["paused_until"]) + "；期间不写 DS 上下文",
                       role="system")
            return {"skipped": "paused"}

        if paused_until:
            state["paused_until"] = None
            self.save_state(state)

        # 首次运行：建立基线，不分析历史
        if not state.get("initialized"):
            sessions_dir = Path(self.cfg["codex"]["sessions_dir"])
            for p in sessions_dir.glob("**/*.jsonl"):
                state["file_offsets"][str(p)] = p.stat().st_size
            state["initialized"] = True
            state["last_cycle_at"] = now_iso()
            self.save_state(state)
            self.store.audit("initialized", files=len(state["file_offsets"]), ds_context_written=False)
            self._note("已建立 Codex 会话基线（" + str(len(state["file_offsets"])) + " 个文件），本轮不分析历史",
                       role="system")
            return {"skipped": "initialized"}

        state["total_cycles"] = int(state.get("total_cycles", 0)) + 1
        state["last_cycle_at"] = now_iso()

        # 1. Codex 有模型在工作才跳过；常驻空闲进程不阻塞会话
        act = probe_codex_activity(self.cfg, state)
        state["codex_activity"] = {k: act[k] for k in ("busy", "reasons", "resident_process_count")}
        if act["busy"]:
            state["last_skip_reason"] = "codex_model_working"
            self.save_state(state)
            self.store.audit("skip_codex_model_working", ds_context_written=False,
                             reasons=act["reasons"], open_turns=act["open_turns"][:3],
                             recent_writes=act["recent_writes"][:3],
                             resident_process_count=act["resident_process_count"])
            self._note("Codex 有模型在工作（信号：" + "、".join(act["reasons"]) +
                       "），本轮跳过，不写 DS 上下文；常驻空闲进程 " +
                       str(act["resident_process_count"]) + " 个", role="system",
                       detail={k: act[k] for k in ("reasons", "open_turns", "recent_writes") if act[k]})
            return {"skipped": "codex_model_working"}
        if state.get("human_pause"):
            self.store.audit("skip_human_pause", ds_context_written=False)
            self._note("人工暂停中，本轮跳过", role="system")
            return {"skipped": "human_pause"}
        if self.human.pending_questions():
            self.store.audit("skip_await_human", ds_context_written=False,
                             questions=len(self.human.pending_questions()))
            self._note("等待人类裁决关键节点方向（" + str(len(self.human.pending_questions())) +
                       " 项待答），本轮跳过", role="manager")
            return {"skipped": "await_human"}

        guard = self.guard_watch()
        if not guard.get("redline_ok", True):
            state["last_skip_reason"] = "guard_redline"
            self.save_state(state)
            self.human.report("护栏红线不满足，本轮降级 hold 并报备", guard=guard)
            self.store.audit("guard_hold", ds_context_written=False, guard=guard)
            self._note("护栏红线不满足，降级 hold 并报备：" + str(guard.get("reasons") or ""), role="system")
            return {"skipped": "guard_redline"}

        digests = self.collect_summary(state)
        self.save_state(state)
        if not digests:
            state["last_skip_reason"] = "no_new_summary"
            self.save_state(state)
            self.store.audit("skip_no_new_summary", ds_context_written=False)
            self._note("无新增 Codex 摘要，本轮跳过", role="system")
            return {"skipped": "no_new_summary"}

        for d in digests:
            if d.get("network_errors"):
                ev = f"{d['session_id']}: {d['network_errors'][0]}"
                self.enter_network_pause(state, ev)
                self._note("检测到 Codex 网络错误，暂停至下一 3h 节点；期间不写 DS 上下文：" + clip(ev, 200),
                           role="system")
                return {"skipped": "network_error_pause"}

        summary_text = self.build_summary_text(digests, self.cfg["context"].get("max_cycle_summary_chars", 16000))
        scope = self.tree.branch_scope(self.project)
        eff = self.human.effective_direction(scope, self.ctx.load_checkpoint())
        bundle = {
            "checkpoint": self.ctx.load_checkpoint(),
            "tree_state": self.tree.get_tree_state(self.project),
            "recent_turns": self.ctx.load_recent().get("turns", []),
            "cycle_digest": summary_text,
        }
        view = self.ctx.compile_view(bundle)
        obs = {}
        for tname, targs in (("get_direction_tree", {}), ("get_pending_reviews", {}), ("get_context_report", {})):
            obs[tname] = self.tools.call(tname, **targs)
        view2 = self.ctx.compile_view({**bundle, "tool_observations": obs})
        prompt = CYCLE_PROMPT.format(
            now=now_iso(), project=self.project,
            branch=scope.get("current_branch"), rollback_point=scope.get("rollback_point"),
            human_online=eff.get("human_online"),
            direction_statement=scope.get("direction_statement"),
            n=len(digests), summary=summary_text,
        )
        messages = [{"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": view2["messages"][1]["content"] + "\n\n" + prompt}]
        try:
            reply = self.call_ds1214(messages)
            decision = self.parse_decision(reply)
        except Exception as e:
            state["last_error"] = str(e)[:500]
            self.save_state(state)
            self.store.audit("ds1214_error", ds_context_written=False, error=str(e)[:500])
            self._note("DS1214 决策调用失败，本轮未推进：" + clip(str(e), 200), role="system")
            return {"error": "ds1214_error"}

        auth = self.policy.evaluate(decision, eff, tree=self.tree, project=self.project, guard=guard)
        self.store.audit("policy_decision", level=auth["level"], action=auth["action"],
                         decision=decision["decision"], human_online=eff["human_online"],
                         reason=clip(auth.get("reason", ""), 300), ds_context_written=False)

        if auth["level"] == "A3":
            state["last_skip_reason"] = "a3_redline"
            self.save_state(state)
            self.human.report("A3 红线硬拦：" + auth["reason"])
            self._note("A3 红线硬拦（离线同样不放行）：" + auth["reason"], role="system")
            return {"action": "a3_block"}

        if auth["action"] == "hold":
            state["last_skip_reason"] = "hold"
            self.save_state(state)
            self.store.audit("hold", ds_context_written=False, reason=decision["reason"],
                             summary=clip(summary_text, 600))
            self.progress.derive_dashboard(state, guard)
            self._note("Manager 判定暂不推进（hold）：" + decision["reason"], role="manager")
            return {"action": "hold"}

        brief_text = str(decision.get("user_brief") or decision.get("reason") or "")
        handoff_mode = str(state.get("handoff_mode") or
                           (self.cfg.get("autonomy") or {}).get("handoff_mode") or "--human-handoff")
        if auth["action"] in ("ask_human", "offline_branch") and decision.get("alternatives"):
            hmode = "--manager-handoff" if (auth["action"] == "offline_branch" and handoff_mode != "--human-handoff") else handoff_mode
            tx = self.tree.open_handoff_branch(
                self.project, decision["reason"], decision["alternatives"],
                handoff=hmode, selected_branch=auth.get("selected_branch"),
                context=(brief_text + "\n\n决策理由：" + decision["reason"]).strip(),
            )
            if tx.get("ok"):
                state["last_skip_reason"] = "await_human" if tx.get("blocked") else None
                self.save_state(state)
                self.progress.record("handoff_branch", **{k2: v for k2, v in tx.items()
                                                          if k2 not in ("branches", "alternatives")})
                self.progress.derive_dashboard(state, guard)
                self._note(brief_text or (("冻结父快照并阻塞等待裁决：" + str(tx.get("review_id")))
                                          if tx.get("blocked")
                                          else ("冻结父快照并自动推进：" + str(tx.get("node_id")) +
                                                " / " + str(tx.get("selected_branch")))),
                           role="manager", kind="manager_brief",
                           detail={**{k2: v for k2, v in tx.items() if k2 != "branches"},
                                   "handoff": hmode})
                return {"action": "handoff_branch", "handoff": hmode, "blocked": bool(tx.get("blocked")),
                        "transaction": tx}

        if auth["action"] == "ask_human":
            q = self.human.ask("关键节点方向分歧，请裁决 A/B 方向或回滚",
                               alternatives=decision["alternatives"], context=decision["reason"])
            state["last_skip_reason"] = "await_human"
            self.save_state(state)
            self.progress.derive_dashboard(state, guard)
            alts = "；".join(str(x.get("branch_id")) for x in (decision["alternatives"] or []))
            self._note("关键节点方向分歧，等待人类裁决" + ("（候选：" + alts + "）" if alts else "") +
                       "：" + decision["reason"], role="manager",
                       detail={"qid": q["qid"], "alternatives": decision["alternatives"]})
            return {"action": "ask_human", "qid": q["qid"]}

        if auth["action"] == "offline_branch":
            if dry_run:
                self.store.audit("dry_run_branch_transaction_skipped", ds_context_written=False)
                self._note("dry-run：人离线，跳过开枝事务（关键节点：" + decision["reason"] + "）",
                           role="manager")
                return {"action": "dry_run_offline_branch"}
            tx = self.tree.open_branch_transaction(
                self.project, decision["reason"], decision["alternatives"],
                auth.get("selected_branch"), decision_owner="manager_autonomous_offline",
                key_reasons=decision["key_reasons"] or decision["reason"],
            )
            self.progress.record("offline_branch", **{k: v for k, v in tx.items() if k != "branches"})
            self.progress.derive_dashboard(state, guard)
            self._note("人离线：已冻结父快照并开枝（待裁决，可回滚）" +
                       str(tx.get("branch_id") or "") + "：" + decision["reason"],
                       role="manager", detail={k: v for k, v in tx.items() if k != "branches"})
            return {"action": "offline_branch", "transaction": tx}

        if decision["decision"] != "advance":
            state["last_skip_reason"] = "hold"
            self.save_state(state)
            self.store.audit("hold", ds_context_written=False, reason=decision["reason"])
            self._note("Manager 判定暂不推进（hold）：" + decision["reason"], role="manager")
            return {"action": "hold"}

        # A0/A1 派发前二次确认：仅 Codex 有模型工作时取消派发
        act = probe_codex_activity(self.cfg, state)
        if act["busy"]:
            state["last_skip_reason"] = "codex_model_working_before_dispatch"
            self.save_state(state)
            self.store.audit("skip_codex_model_working_before_dispatch", ds_context_written=False,
                             reasons=act["reasons"])
            self._note("派发前检测到 Codex 已有模型工作（" + "、".join(act["reasons"]) +
                       "），取消本轮派发", role="system")
            return {"skipped": "codex_model_working_before_dispatch"}

        instruction = decision["next_instruction"]
        self.store.append_jsonl(self.ledger_path, {
            "ts": now_iso(), "event": "instruction", "autonomy": auth["level"],
            "branch_id": scope.get("current_branch"), "decision_reason": decision["reason"],
            "instruction": instruction,
        })
        if dry_run:
            self.store.audit("dry_run_dispatch_skipped", autonomy=auth["level"],
                             instruction=clip(instruction, 300), ds_context_written=False)
            self.progress.derive_dashboard(state, guard)
            self._note("dry-run：Manager 拟派发 Codex（" + auth["level"] + "）：" + clip(instruction, 300),
                       role="manager")
            return {"action": "dry_run_advance", "autonomy": auth["level"]}

        result = self.dispatch_to_codex(instruction, digests)
        self.store.append_jsonl(self.ledger_path, {"ts": now_iso(), "event": "dispatch_result", **result})
        if result.get("network_error"):
            state["total_advances"] = int(state.get("total_advances", 0)) + 1
            state["last_action_at"] = now_iso()
            self.enter_network_pause(state, f"dispatch/{result.get('mode')}: {result['network_error']}")
            self._note("派发 Codex 遇网络错误，暂停至下一 3h 节点；期间不写 DS 上下文", role="system")
            return {"action": "dispatch_network_error_pause"}

        # 仅确实推进且无网络错误后写上下文（L0/L2）
        self.ctx.append_raw({
            "ts": now_iso(), "decision": "advance", "autonomy": auth["level"],
            "branch_id": scope.get("current_branch"), "reason": decision["reason"],
            "instruction": clip(instruction, 6000), "codex_exit": result.get("codex_exit"),
        }, digest={"ts": now_iso(), "summary": clip(summary_text, 16000)})
        self.ctx.append_turn({
            "ts": now_iso(), "summary": clip(summary_text, 12000), "decision": "advance",
            "reason": decision["reason"], "instruction": clip(instruction, 6000),
            "codex_exit": result.get("codex_exit"), "codex_mode": result.get("mode"),
            "branch_id": scope.get("current_branch"), "autonomy": auth["level"],
        })
        cp = self.ctx.load_checkpoint()
        cp["current_branch"] = scope.get("current_branch")
        cp["rollback_point"] = scope.get("rollback_point")
        if scope.get("current_branch") and scope["current_branch"] not in cp.get("active_plans", []):
            cp.setdefault("active_plans", []).append(scope["current_branch"])
        self.ctx.save_checkpoint(cp)

        state["total_advances"] = int(state.get("total_advances", 0)) + 1
        state["last_action_at"] = now_iso()
        state["last_skip_reason"] = None
        self.save_state(state)
        self.progress.record("advanced", autonomy=auth["level"],
                             branch_id=scope.get("current_branch"), codex_exit=result.get("codex_exit"))
        if int(state["total_advances"]) % int(self.cfg["context"].get("compact_every_advances", 10)) == 0:
            self.ctx.compact("auto", force=False, tree_state=self.tree.get_tree_state(self.project))
        self.progress.derive_dashboard(state, guard)
        self.store.audit("advanced", ds_context_written=True, autonomy=auth["level"],
                         reason=decision["reason"], codex_exit=result.get("codex_exit"),
                         turns=len(self.ctx.load_recent().get("turns", [])),
                         instruction=clip(instruction, 300))
        self._note("已推进（" + auth["level"] + "，Codex exit=" + str(result.get("codex_exit")) +
                   "）：" + clip(instruction, 300) + "｜理由：" + decision["reason"],
                   role="manager", detail={"autonomy": auth["level"], "branch": scope.get("current_branch")})
        return {"action": "advanced", "autonomy": auth["level"], "codex_exit": result.get("codex_exit")}

    def run_daemon(self, dry_run=False):
        interval = max(0.1, float(self.cfg.get("interval_hours", 3))) * 3600
        self.store.audit("daemon_start", interval_hours=self.cfg.get("interval_hours", 3),
                         proxy=self.resolve_proxy(), dry_run=dry_run, ds_context_written=False)
        while not STOP_REQUESTED:
            try:
                with short_lock(self.lock_path, timeout=60):
                    next_due = (datetime.now().astimezone() + timedelta(seconds=interval)).isoformat(timespec="seconds")
                    st = self.state()
                    st["next_cycle_at"] = next_due
                    self.save_state(st)
                    self.cycle(dry_run=dry_run)
            except Exception:
                self.store.audit("cycle_exception", error=traceback.format_exc()[-1500:], ds_context_written=False)
            deadline = time.monotonic() + interval
            while time.monotonic() < deadline and not STOP_REQUESTED:
                time.sleep(min(5, deadline - time.monotonic()))
        self.store.audit("daemon_stop", ds_context_written=False)

    def status(self):
        st = self.state()
        paused = parse_iso(st.get("paused_until"))
        now_dt = datetime.now().astimezone()
        running, procs = codex_running()
        act = probe_codex_activity(self.cfg, st)
        pid = None
        if self.pid_path.exists():
            try:
                pid = int(self.pid_path.read_text().strip())
                os.kill(pid, 0)
            except Exception:
                pid = None
        return {
            "daemon_pid": pid, "codex_running": running, "codex_processes": procs,
            "codex_model_working": act["busy"], "codex_activity": act,
            "initialized": st.get("initialized"), "last_cycle_at": st.get("last_cycle_at"),
            "last_action_at": st.get("last_action_at"), "last_skip_reason": st.get("last_skip_reason"),
            "total_cycles": st.get("total_cycles", 0), "total_advances": st.get("total_advances", 0),
            "tree": self.tree.get_tree_state(self.project),
            "pending_human_reviews": len(self.tree.pending_reviews(self.project)),
            "pending_questions": len(self.human.pending_questions()),
            "context_api_budget": self.ctx.api_budget,
            "context_recent_turns": len(self.ctx.load_recent().get("turns", [])),
            "paused_until": st.get("paused_until"), "paused_now": bool(paused and now_dt < paused),
            "last_network_error": st.get("last_network_error"),
            "proxy": self.resolve_proxy(), "interval_hours": self.cfg.get("interval_hours", 3),
        }

    def stop_daemon(self):
        if not self.pid_path.exists():
            print("no pid file")
            return
        try:
            pid = int(self.pid_path.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            print("sent SIGTERM to", pid)
            for _ in range(30):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    print("process exited:", pid)
                    return
                time.sleep(0.3)
            print("warning: process still alive after 9s:", pid)
        except Exception as e:
            print("stop failed:", e)
