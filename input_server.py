#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v7 · 轻量在线对话 + 静态多视图看板入口（低资源）。

设计约束（I15/I16/I17）：
  - 不加载 ManagerKernel、不调用 DS1214/Codex、不渲染或维护项目看板
  - 单线程 HTTPServer，空闲 ~10MB、0% CPU
  - POST 仅原子入队，随后拉起一次性短命进程 cli.py --drain-inbox 处理并退出
  - GET /api/conversation 按字节 offset 只读增量会话（O(增量)，无 SSE 长连接）
  - GET /dashboard 及 /dashboard/*.html 只读直出 Manager 已渲染的静态站点
  - token 保护，仅绑定 127.0.0.1
"""
import html
import json
import os
import re
import secrets
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from inbox import MessageQueue
from conversation import ConversationLog
from action_trace import ActionTrace
from i18n import dict_of, lang_of, t as tr
from store import Store, clip, redact
from codex_bridge import CodexBridge

TOKEN_PATH = BASE / "ui_token.txt"
PID_PATH = BASE / "input_server.pid"

ROLE_LABEL = {"human": "你", "manager": "Manager", "system": "系统"}
ROLE_GLYPH = {"human": "你", "manager": "M", "system": "!"}

SKIP_LABELS = {
    "codex_model_working": "Codex 模型工作中",
    "codex_model_working_before_dispatch": "派发前发现模型工作",
    "codex_running": "Codex 进程在（旧口径）",
    "paused_codex_network_error": "网络错误暂停中",
    "human_pause": "人工暂停中",
    "await_human": "等待人类裁决",
    "no_new_summary": "无新摘要",
    "guard_redline": "护栏红线降级",
    "initialized": "已建立基线",
    "hold": "暂不推进",
    "a3_redline": "A3 红线硬拦",
}


def _design_css():
    try:
        return (BASE / "assets" / "style.css").read_text(encoding="utf-8")
    except Exception:
        return "body{font-family:system-ui,sans-serif;margin:0;background:#f5f6f8;color:#1d2330}"


def _md_math_js():
    try:
        return (BASE / "assets" / "md_math.js").read_text(encoding="utf-8")
    except Exception:
        return "window.renderRich=function(s){return esc(s).replace(/\\n/g,'<br>');};"


def get_token():
    if TOKEN_PATH.exists():
        return TOKEN_PATH.read_text(encoding="utf-8").strip()
    tok = secrets.token_hex(16)
    TOKEN_PATH.write_text(tok + "\n", encoding="utf-8")
    try:
        TOKEN_PATH.chmod(0o600)
    except Exception:
        pass
    return tok


_ACTIVITY_CACHE = {"ts": 0.0, "data": None}


def live_codex_activity(cfg, ttl=3.0):
    """3 秒内复用一次真活跃探测，避免每秒轮询带来重复 /proc 与会话扫描。"""
    now = time.monotonic()
    cached = _ACTIVITY_CACHE.get("data")
    if cached is not None and now - float(_ACTIVITY_CACHE.get("ts") or 0) < ttl:
        return cached
    try:
        from codex_activity import probe_codex_activity
        data = probe_codex_activity(cfg)
    except Exception:
        data = {"busy": False, "reasons": [], "resident_process_count": 0}
    _ACTIVITY_CACHE["ts"] = now
    _ACTIVITY_CACHE["data"] = data
    return data


def lightweight_status(queue, lang="zh"):
    """只读若干小 JSON + 实时 Codex 真活跃探测；失败降级，不影响输入框。"""
    store = queue.store
    try:
        st = store.load_json(store.path("state.json"), {}) or {}
        cfg = store.load_json(store.path("config.json"), {}) or {}
        project_name = cfg.get("project") or "DemoProject"
        tree = store.load_json(store.path("direction_tree/tree.json"), {}) or {}
        projects = tree.get("projects") or {}
        p = projects.get(project_name) or (next(iter(projects.values()), {}) if projects else {})
        presence = store.load_json(store.path("human_presence.json"), {"mode": "online"}) or {}
        questions = store.load_json(store.path("pending_questions.json"), {"items": []}) or {}
        pending_q = len([x for x in (questions.get("items") or []) if x.get("state") == "pending"])
        reviews = store.read_jsonl(store.path("direction_tree/pending_review.jsonl"))
        pending_r = len([x for x in reviews if x.get("state") == "pending"])
        ca = live_codex_activity(cfg)
        return {
            "project": p.get("project") or project_name,
            "node": p.get("current_node") or "n_000_root",
            "branch": p.get("current_branch"),
            "rollback_point": p.get("rollback_point"),
            "key_node_count": int(p.get("key_node_count", max(0, len(p.get("nodes") or []) - 1))),
            "presence": presence.get("mode", "online"),
            "pending_reviews": pending_r,
            "pending_questions": pending_q,
            "pending_messages": queue.stats()["pending"],
            "last_skip_reason": st.get("last_skip_reason"),
            "last_skip_label": tr(lang, "skip").get(str(st.get("last_skip_reason") or ""), st.get("last_skip_reason") or "-"),
            "last_cycle_at": st.get("last_cycle_at"),
            "paused_until": st.get("paused_until"),
            "total_cycles": st.get("total_cycles", 0),
            "total_advances": st.get("total_advances", 0),
            "codex_model_working": bool(ca.get("busy")),
            "codex_activity_reasons": ca.get("reasons") or [],
            "codex_resident": ca.get("resident_process_count", 0),
        }
    except Exception:
        return {"project": "DemoProject", "presence": "online", "pending_messages": 0,
                "last_skip_label": "-", "codex_model_working": False}


def queue_snapshot(queue):
    """排队与置顶状态快照（只读小 JSON，零内核加载）。"""
    st = queue.store.load_json(queue.store.path("state.json"), {}) or {}
    ca = st.get("codex_activity") or {}
    return {
        "queued_busy": queue.queued_busy(),
        "stats": queue.stats(),
        "codex_model_working": bool(ca.get("busy")),
    }


FIELD_LABEL = {
    "last_skip_reason": "跳过原因", "codex_running": "Codex 进程", "codex_model_working": "模型工作中",
    "paused_now": "已暂停", "total_cycles": "周期数", "total_advances": "推进数",
    "pending_human_reviews": "待裁决", "pending_questions": "待协商", "last_cycle_at": "最近周期",
    "node": "节点", "branch": "枝", "rollback_point": "回滚点", "key_node_count": "关键节点",
    "active_branch_count": "活跃枝", "presence": "在线状态", "pending_reviews": "待裁决",
    "pending_messages": "队列", "action": "动作", "autonomy": "自治级别", "level": "授权级别",
}


def _kind_badge(item, lang="zh"):
    """把 kind / 内容映射成清晰的语义标签（双语）。"""
    b = tr(lang, "badge")
    role = item.get("role") or "system"
    text = str(item.get("text") or "")
    if role == "human":
        return (b["direction_cmd"] if text.startswith("/override") else
                (b["command"] if text.startswith("/") else b["message"])), "accent"
    if role == "manager":
        origin = str(item.get("origin") or "")
        if origin == "manager_queue_notice":
            return b["queued"], "warn"
        if origin == "manager_online_reply":
            return b["reply"], "manager"
        if origin == "manager_intervene":
            return b["intervene"], "accent"
        if "决策" in text or "开枝" in text or "冻结" in text or "branch" in text.lower() or "freeze" in text.lower():
            return b["decision"], "manager"
        if "裁决" in text or "等待" in text or "分歧" in text or "arbitrat" in text.lower():
            return b["ask"], "warn"
        if "hold" in text.lower() or "暂不推进" in text:
            return b["hold"], ""
        return b["reply"], "manager"
    if "网络错误" in text or "暂停" in text or "network" in text.lower() or "paused" in text.lower():
        return b["net_pause"], "warn"
    if "模型在工作" in text or "跳过" in text or "skip" in text.lower() or "working" in text.lower():
        return b["skip"], "warn"
    return b["system"], ""


def _origin_chips(item, lang="zh"):
    """来源徽章：谁说的 / 来自哪条队列 / 是否历史回填，编号不进正文。"""
    o = tr(lang, "origin")
    origin = str(item.get("origin") or "")
    label = o.get(origin) or ("Manager" if item.get("role") == "manager" else tr(lang, "role_system"))
    reply_origins = ("manager_reply", "manager_online_reply", "manager_queue_notice", "manager_intervene")
    ref = item.get("reply_to") if origin in reply_origins else item.get("inbox_seq")
    if ref not in (None, ""):
        word = tr(lang, "badge")["reply"] if origin in reply_origins else tr(lang, "field")["pending_messages"]
        label += " · %s #%s" % (word, ref)
    tone = " accent" if item.get("role") == "human" else (" manager" if item.get("role") == "manager" else "")
    chips = ['<span class="origin-chip%s">%s</span>' % (tone, html.escape(label))]
    if item.get("backfilled"):
        chips.append('<span class="origin-chip muted">%s</span>' % html.escape(o["backfilled"]))
    return "".join(chips)


def _phase_sep(item, prev, lang="zh"):
    """历史回填段与实时会话段之间画分隔条，明确两套编号来源。"""
    if prev is None:
        return ""
    cur = bool(item.get("backfilled"))
    if cur == bool(prev.get("backfilled")):
        return ""
    label = tr(lang, "history_phase") if cur else tr(lang, "live_phase")
    return '<div class="chat-sep">' + html.escape(label) + "</div>"


def _fmt_value(k, v, lang="zh"):
    if isinstance(v, bool):
        return tr(lang, "online") if v else tr(lang, "offline")
    if k == "last_skip_reason":
        return tr(lang, "skip").get(str(v), str(v))
    if k == "presence":
        return tr(lang, "online") if str(v) == "online" else tr(lang, "offline")
    return str(v)[:80]


def _structured_reply(text, lang="zh"):
    """Manager 回执若为 JSON，转为双语键值条；返回 (摘要 HTML, 折叠原始 JSON)。"""
    s = str(text or "").strip()
    if not (s.startswith("{") or s.startswith("[")):
        return "", ""
    try:
        obj = json.loads(s)
    except Exception:
        return "", ""
    if not isinstance(obj, dict):
        return "", ""
    labels = tr(lang, "field")
    parts = []
    for k, v in obj.items():
        if k not in labels:
            continue
        val = _fmt_value(k, v, lang)
        tone = ""
        if k == "last_skip_reason" and v not in (None, "", "hold"):
            tone = " warn"
        elif k in ("node", "branch", "rollback_point", "presence"):
            tone = " ok"
        parts.append(f'<span class="badge{tone}">{html.escape(labels[k])} '
                     f'<b>{html.escape(val)}</b></span>')
    summary = '<div class="chat-kv">' + "".join(parts) + "</div>" if parts else ""
    raw = ('<details class="chat-detail"><summary>' + html.escape(tr(lang, "raw_json")) +
           '</summary><pre class="code-block">' +
           html.escape(json.dumps(obj, ensure_ascii=False, indent=2)) + "</pre></details>")
    return summary, raw


def render_event_html(item, lang="zh"):
    """左栏：Manager 判断与系统事件（左对齐卡片，双语）。"""
    role = item.get("role") or "system"
    if role == "human":
        return ""
    label = {"human": tr(lang, "role_you"), "manager": tr(lang, "role_manager")}.get(role, tr(lang, "role_system"))
    glyph = ROLE_GLYPH.get(role, "!")
    ts = str(item.get("ts") or "")[5:19].replace("T", " ")
    seq = item.get("seq", "")
    text = str(item.get("text") or "")
    tag, tone = _kind_badge(item, lang)
    summary, raw_reply = _structured_reply(text, lang)
    visible_text = "" if summary else text
    body_html = summary + (f'<div class="chat-card md" data-rich="1" '
                           f'data-text="{html.escape(visible_text, quote=True)}">{html.escape(visible_text)}</div>'
                           if visible_text else "")
    detail = item.get("detail")
    if isinstance(detail, dict) and detail:
        try:
            raw = html.escape(json.dumps(detail, ensure_ascii=False, indent=2))
            raw_reply += ('<details class="chat-detail"><summary>' + html.escape(tr(lang, "details")) +
                          '</summary><pre class="code-block">' + raw + "</pre></details>")
        except Exception:
            pass
    return (f'<div class="chat-msg {html.escape(role)}" data-seq="{html.escape(str(seq))}" '
            f'data-origin="{html.escape(str(item.get("origin") or ""))}" '
            f'data-day="{html.escape(str(item.get("ts") or "")[:10])}">'
            f'<div class="chat-avatar">{html.escape(glyph)}</div>'
            f'<div class="chat-content"><div class="chat-meta">'
            f'<span class="chat-role">{html.escape(label)}</span>'
            f'<span class="badge {html.escape(tone, 20)}">{html.escape(tag)}</span>'
            f'{_origin_chips(item, lang)}'
            f'<span>{html.escape(ts)}</span><span class="mono">#{html.escape(str(seq))}</span></div>'
            f'{body_html}{raw_reply}</div></div>')


def render_human_html(item, lang="zh"):
    """主对话流中用户的输入气泡（双语）。"""
    if item.get("role") != "human":
        return ""
    text = str(item.get("text") or "")
    ts = str(item.get("ts") or "")[5:19].replace("T", " ")
    seq = item.get("seq", "")
    tag, _tone = _kind_badge(item, lang)
    directive = " directive" if text.startswith("/override") else ""
    return (f'<div class="human-bubble-row" data-seq="{html.escape(str(seq))}" '
            f'data-origin="{html.escape(str(item.get("origin") or ""))}" '
            f'data-day="{html.escape(str(item.get("ts") or "")[:10])}">'
            f'<div class="human-meta"><span class="badge accent">{html.escape(tag)}</span>'
            f'{_origin_chips(item, lang)}'
            f'<span>{html.escape(ts)}</span><span class="mono">#{html.escape(str(seq))}</span></div>'
            f'<div class="human-bubble{directive} md" data-rich="1" '
            f'data-text="{html.escape(text, quote=True)}">{html.escape(text)}</div></div>')


def _day_blocks(items, renderer, empty_text, lang="zh"):
    parts = []
    last_day = None
    prev = None
    for x in items:
        day = str(x.get("ts") or "")[:10]
        if day and day != last_day:
            parts.append(f'<div class="chat-day">{html.escape(day)}</div>')
            last_day = day
        sep = _phase_sep(x, prev, lang)
        if sep:
            parts.append(sep)
        rendered = renderer(x, lang) if renderer in (render_event_html, render_human_html) else renderer(x)
        if rendered:
            parts.append(rendered)
        prev = x
    return "\n".join(parts) or f'<div class="empty">{empty_text}</div>'


def _intervene_box_html(sid, lang="zh"):
    """为已记录的 Codex 会话渲染人对会话直接介入入口。"""
    sid = str(sid or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f-]{8,}", sid):
        return ""
    return (f'<div class="intervene-box" data-session="{html.escape(sid)}">'
            f'<div class="intervene-head"><span>{html.escape(tr(lang, "intervene_title"))}</span>'
            f'<span class="session-id">{html.escape(tr(lang, "session_label"))} {html.escape(sid[:8])}</span></div>'
            f'<form class="intervene-form" data-intervene-form="1">'
            f'<input type="text" name="text" placeholder="{html.escape(tr(lang, "intervene_placeholder"))}" required>'
            f'<button type="submit" class="btn sm primary">{html.escape(tr(lang, "intervene_btn"))}</button>'
            f'</form></div>')


def _steps_html(rows, lang="zh"):
    """把一个 turn 的执行步骤渲染为可折叠步骤卡（双语，含会话介入入口）。"""
    if not rows:
        return ""
    rows = sorted(rows, key=lambda r: int(r.get("seq", 0) or 0))
    parts = [f'<details class="trace-box"><summary>' + html.escape(tr(lang, "steps_title", n=len(rows))) +
             '</summary><div class="trace-list">']
    boxes = []
    for r in rows:
        cls = "ok" if r.get("ok", True) else "fail"
        tstr = str(r.get("ts") or "")[11:19]
        result = r.get("result") if isinstance(r.get("result"), dict) else {}
        detail = r.get("detail") if isinstance(r.get("detail"), dict) else {}
        sid = result.get("session_id") or detail.get("session_id")
        if r.get("action") == "codex_dispatch" and sid:
            boxes.append(_intervene_box_html(sid, lang))
        parts.append(
            f'<div class="trace-row"><span class="trace-dot {cls}"></span>'
            f'<span class="mono">{html.escape(str(r.get("action") or ""))}</span>'
            f'<span>{html.escape(str(r.get("summary") or ""))}</span>'
            f'<span class="trace-ts mono">{html.escape(tstr)}</span></div>'
        )
        if result or detail:
            raw = json.dumps(result or detail, ensure_ascii=False, indent=2)
            parts.append('<div class="trace-extra"><details class="chat-detail"><summary>' +
                         html.escape(tr(lang, "details")) + '</summary><pre class="code-block">' +
                         html.escape(raw) + "</pre></details></div>")
    parts.append("</div></details>")
    return "".join(parts) + "".join(boxes)


def _queue_actions_html(seq, lang="zh"):
    seq = html.escape(str(seq))
    return (f'<div class="queue-actions" data-seq="{seq}">'
            f'<span class="mono muted">{html.escape(tr(lang, "queue_label", n=seq))}</span>'
            f'<button type="button" class="btn sm" data-pin="{seq}">{html.escape(tr(lang, "pin"))}</button>'
            f'<button type="button" class="btn sm primary" data-force="{seq}">{html.escape(tr(lang, "force_submit"))}</button>'
            f'</div>')


def _dialog_blocks(items, traces, queue_state=None, lang="zh"):
    """主对话流：按时间交错呈现你的输入与 Manager 回复，并挂接执行步骤卡。"""
    by_turn = {}
    for t in (traces or []):
        tid = str(t.get("turn_id") or "")
        if tid:
            by_turn.setdefault(tid, []).append(t)
    parts = []
    last_day, prev = None, None
    for x in items:
        day = str(x.get("ts") or "")[:10]
        if day and day != last_day:
            parts.append(f'<div class="chat-day">{html.escape(day)}</div>')
            last_day = day
        sep = _phase_sep(x, prev, lang)
        if sep:
            parts.append(sep)
        rendered = render_human_html(x, lang) if x.get("role") == "human" else render_event_html(x, lang)
        if rendered:
            tid = str(x.get("turn_id") or "")
            steps = _steps_html(by_turn.get(tid), lang) if tid else ""
            actions = _queue_actions_html(x.get("inbox_seq"), lang) if x.get("origin") == "manager_queue_notice" else ""
            parts.append(rendered + (f'<div class="trace-slot">{steps}{actions}</div>' if (steps or actions) else ""))
        prev = x
    return "\n".join(parts) or f'<div class="empty">{html.escape(tr(lang, "empty_dialog"))}</div>'


def _codex_blocks(messages, code="zh"):
    """把 Codex CLI 会话消息渲染为与 Manager 对话一致的卡片。"""
    out = []
    for m in messages or []:
        role = m.get("role") or "assistant"
        text = str(m.get("text") or "")
        if not text:
            continue
        if role == "user":
            cls, glyph, label = "human", "你", "你 → Codex"
        elif role == "system":
            cls, glyph, label = "system", "!", "Codex 系统"
        else:
            cls, glyph, label = "manager", "C", "Codex CLI"
        out.append(
            '<div class="chat-msg %s" data-origin="codex_direct">'
            '<div class="chat-avatar">%s</div>'
            '<div class="chat-content"><div class="chat-meta">'
            '<span class="badge accent">%s</span>'
            '<span class="mono muted">%s</span></div>'
            '<div class="chat-card">%s</div></div></div>'
            % (cls, html.escape(glyph), html.escape(label),
               html.escape(str(m.get("ts") or "")[:19]), html.escape(clip(text, 6000)))
        )
    return "\n".join(out) or '<div class="empty">Codex 会话暂无可读消息</div>'


def render_input_page(token, poll_ms=1500, initial_items=None, initial_offset=0,
                      status=None, initial_trace=None, trace_offset=0, queue_state=None,
                      lang="zh", mode="manager", bridge=None):
    initial_items = initial_items or []
    status = status or {}
    code = lang_of(lang)
    bundle = dict_of(code)
    bundle_json = json.dumps(bundle, ensure_ascii=False).replace("<", "\\u003c")
    status_json = json.dumps(status, ensure_ascii=False).replace("<", "\\u003c")
    queue_json = json.dumps(queue_state or {}, ensure_ascii=False).replace("<", "\\u003c")
    trace_json = json.dumps(initial_trace or [], ensure_ascii=False).replace("<", "\\u003c")
    last_backfilled = bool(initial_items[-1].get("backfilled")) if initial_items else None
    is_codex = mode == "codex"
    codex_state = bridge.status() if (is_codex and bridge) else {}
    codex_thread = str(codex_state.get("active_thread") or "")
    if is_codex and bridge:
        msgs = bridge.recent_messages(thread=codex_thread, count=40)
        thread_html = _codex_blocks(msgs.get("messages", []), code)
        tf = bridge._thread_file(codex_thread)
        codex_offset = Path(tf).stat().st_size if tf and Path(tf).exists() else 0
        codex_banner = (
            '<div class="callout"><div><strong>Codex 直连会话</strong> · 线程 '
            '<span class="mono">%s</span> · cwd <span class="mono">%s</span> · '
            '消息经 <span class="mono">codex queue</span> 进入现有 Codex CLI 上下文窗口（不经 DS1214）</div></div>'
            % (html.escape(codex_thread[:18]), html.escape(str(codex_state.get("cwd") or "")))
        )
    else:
        thread_html = _dialog_blocks(initial_items, initial_trace or [], queue_state, code)
        codex_offset = 0
        codex_banner = ""
    template = """<!doctype html><html lang="__LANG_CODE__"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__T_BRAND__</title><style>__CSS__
body.chat-page .topbar-inner{max-width:1440px}
body.chat-page .nav a.active{background:var(--accent-soft);color:var(--accent);font-weight:600}
.lang-switch{display:inline-flex;gap:3px;margin-right:10px;padding:2px;border:0.5px solid var(--border);border-radius:var(--radius-sm,8px)}
.lang-switch a{font-size:11px;padding:1px 7px;border-radius:5px;color:var(--muted)}
.lang-switch a.active{background:var(--accent-soft);color:var(--accent);font-weight:600}
.thread-wrap{scroll-behavior:smooth}
.origin-chip{display:inline-flex;align-items:center;font-size:10.5px;padding:1px 6px;border-radius:5px;background:var(--surface-3);color:var(--text-2);border:0.5px solid var(--border)}
.origin-chip.accent{background:var(--accent-soft);color:var(--accent)}
.origin-chip.manager{background:var(--manager-soft);color:var(--manager)}
.origin-chip.muted{background:transparent;color:var(--muted)}
.chat-sep{display:flex;align-items:center;gap:8px;margin:10px 0 6px;font-size:10.5px;color:var(--muted)}
.chat-sep::after{content:"";flex:1;height:1px;background:var(--border)}
.hide-sys .chat-msg[data-origin="system_audit"], .hide-sys .chat-msg.system{display:none}
.hide-sys .dialog-item:has(> .chat-msg.system){display:none}
.pane-toggle{display:flex;align-items:center;gap:5px;font-size:11px;color:var(--muted);cursor:pointer;white-space:nowrap}
.pane-toggle input{margin:0}
.trace-slot{margin:0 0 10px 38px}
.trace-box{border:0.5px solid var(--border);border-radius:var(--radius-sm,8px);background:var(--surface-3);padding:5px 9px;font-size:11px;color:var(--text-2)}
.trace-box summary{cursor:pointer;color:var(--text-2);font-weight:500}
.trace-list{margin-top:6px;display:flex;flex-direction:column;gap:4px}
.trace-row{display:flex;align-items:baseline;gap:7px;line-height:1.45;color:var(--text-2)}
.trace-dot{width:6px;height:6px;border-radius:50%;background:var(--ok);flex:0 0 auto}
.trace-dot.fail{background:var(--warn)}
.trace-ts{margin-left:auto;color:var(--muted)}
.queue-actions{display:flex;align-items:center;gap:7px;margin-top:6px;padding:6px 9px;border:0.5px dashed var(--warn);border-radius:var(--border-radius-md);background:var(--warn-soft)}
.queue-actions .btn{padding:3px 9px;font-size:11px}
.queue-empty{font-size:11px;color:var(--muted);line-height:1.6}
.queue-item{padding:7px 9px;margin-bottom:6px;border:0.5px solid var(--border);border-radius:var(--border-radius-md);background:var(--background);font-size:11.5px;line-height:1.5}
</style></head><body class="chat-page">
<header class="topbar"><div class="topbar-inner">
  <div class="brand"><span class="brand-mark">&gt;</span><span>__T_BRAND__</span>
  <span class="brand-sub">__T_BRAND_SUB__</span></div>
  <nav class="nav"><a href="/?mode=manager&lang=__LANG_CODE__" class="__MANAGER_NAV_ACTIVE__">__T_NAV_CHAT__</a><a href="/?mode=codex&lang=__LANG_CODE__" class="__CODEX_NAV_ACTIVE__">Codex 会话</a><a href="/dashboard?lang=__LANG_CODE__">__T_NAV_BOARD__</a>
    <a href="/dashboard/tree.html?lang=__LANG_CODE__">__T_NAV_TREE__</a><a href="/dashboard/activity.html?lang=__LANG_CODE__">__T_NAV_ACTIVITY__</a></nav>
  <div class="topmeta"><span class="lang-switch"><a href="/?mode=__MODE__&lang=zh" class="__LANG_ZH_ACTIVE__">中文</a><a href="/?mode=__MODE__&lang=en" class="__LANG_EN_ACTIVE__">EN</a></span><span class="dot" style="color:var(--ok)"></span>__T_LOW_RESOURCE__</div>
</div></header>
<div class="chat-status" id="status"></div>
<div class="chat-banner" id="banner">__CODEX_BANNER__</div>
<div class="chat-main">
  <section class="chat-left">
    <div class="pane-head"><div><h2>__T_PANE_CHAT_TITLE__</h2><span class="pane-sub">__T_PANE_CHAT_SUB__</span></div>
      <div style="display:flex;align-items:center;gap:8px">
        <label class="pane-toggle"><input type="checkbox" id="hideSys" checked> __T_HIDE_SYS__</label>
        <span class="badge" id="eventCount">0</span></div></div>
    <div class="thread-wrap" id="thread">__THREAD__</div>
    <button class="btn sm" id="bottom">__T_BOTTOM__</button>
  </section>
  <aside class="chat-right">
    <div class="pane-head"><div><h2>__T_PANE_SIDE_TITLE__</h2><span class="pane-sub">__T_PANE_SIDE_SUB__</span></div>
      <span class="badge accent" id="queueCount">0</span></div>
    <div class="side-panel">
      <div class="side-title">__T_QUEUE_TITLE__</div>
      <div id="queuePanel" class="queue-empty">__T_QUEUE_EMPTY__</div>
      <div class="side-title" style="margin-top:12px">__T_STATUS_TITLE__</div>
      <div class="side-grid" id="sideStatus"></div>
      <div class="side-title" style="margin-top:12px">__T_QUICK_TITLE__</div>
      <div class="quick-cmds">
        <button type="button" class="chip" data-cmd="/init">/init</button>
        <button type="button" class="chip" data-cmd="/tree">/tree</button>
        <button type="button" class="chip" data-cmd="/status">/status</button>
        <button type="button" class="chip" data-cmd="/dashboard">/dashboard</button>
        <button type="button" class="chip" data-cmd="/help">/help</button>
      </div>
    </div>
  </aside>
</div>
<div class="composer"><div class="chat-composer-inner">
  <form class="composer-box" id="f"><span class="composer-prompt">&gt;</span>
    <input type="text" id="text" placeholder="__T_INPUT_PLACEHOLDER__" autocomplete="off" required>
    <button class="btn primary" type="submit">__T_SEND__</button></form>
  <div class="chat-composer-row">
    <input class="input" style="max-width:420px" type="text" id="overrides" placeholder="__T_OVERRIDES_PLACEHOLDER__">
    <span class="chat-composer-hint">__T_COMPOSER_HINT__</span>
  </div>
</div></div>
<script>__MD_MATH__</script>
<script>
const T = __I18N__;
const LANG = '__LANG_CODE__';
const TOKEN = __TOKEN__;
const POLL_MS = __POLL_MS__;
const MODE = '__MODE__';
const CODEX_THREAD = __CODEX_THREAD__;
let codexOffset = __CODEX_OFFSET__;
let offset = __OFFSET__, traceOffset = __TRACE_OFFSET__;
let status = __STATUS__, queueState = __QUEUE__;
const thread = document.getElementById('thread');
const queuePanel = document.getElementById('queuePanel');
const statusEl = document.getElementById('status');
const sideEl = document.getElementById('sideStatus');
const banner = document.getElementById('banner');
const bottomBtn = document.getElementById('bottom');
const seenDialog = new Set([...thread.querySelectorAll('[data-seq]')].map(e => e.dataset.seq));
const traceByTurn = {};
for(const t of __TRACE_ITEMS__){const k=String(t.turn_id||'');if(k)(traceByTurn[k]=traceByTurn[k]||[]).push(t);}
let lastDayDialog = [...thread.querySelectorAll('.chat-day')].pop()?.textContent || null;
let eventCount = seenDialog.size;
let phaseDialog = __LAST_BACKFILLED__;
let hideSys = true;
let pinBottom = true;
let failBackoff = POLL_MS;
const ORIGIN = T.origin, LABEL = T.field, SKIP = T.skip, B = T.badge;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function badge(txt,tone){return '<span class="badge '+(tone||'')+'">'+esc(txt)+'</span>';}
function fmtVal(k,v){
  if(typeof v==='boolean')return v?T.online:T.offline;
  if(k==='last_skip_reason')return SKIP[String(v)]||String(v);
  if(k==='presence')return String(v)==='online'?T.online:T.offline;
  return String(v).slice(0,80);
}
function kindOf(x){
  const role=x.role||'system', text=String(x.text||''), low=text.toLowerCase();
  if(role==='human')return text.startsWith('/override')?[B.direction_cmd,'accent']:(text.startsWith('/')?[B.command,'accent']:[B.message,'accent']);
  if(role==='manager'){
    const o=String(x.origin||'');
    if(o==='manager_queue_notice')return [B.queued,'warn'];
    if(o==='manager_online_reply')return [B.reply,'manager'];
    if(o==='manager_intervene')return [B.intervene,'accent'];
    if(text.includes('决策')||text.includes('开枝')||text.includes('冻结')||low.includes('branch')||low.includes('freeze'))return [B.decision,'manager'];
    if(text.includes('裁决')||text.includes('等待')||text.includes('分歧')||low.includes('arbitrat'))return [B.ask,'warn'];
    if(low.includes('hold')||text.includes('暂不推进'))return [B.hold,''];
    return [B.reply,'manager'];
  }
  if(text.includes('网络错误')||text.includes('暂停')||low.includes('network')||low.includes('paused'))return [B.net_pause,'warn'];
  if(text.includes('模型在工作')||text.includes('跳过')||low.includes('skip')||low.includes('working'))return [B.skip,'warn'];
  return [B.system,''];
}
function structured(txt){
  const s=String(txt||'').trim();
  if(!(s.startsWith('{')||s.startsWith('[')))return '';
  let o;try{o=JSON.parse(s);}catch(e){return '';}
  if(!o||typeof o!=='object'||Array.isArray(o))return '';
  const parts=Object.keys(o).filter(k=>LABEL[k]).map(k=>{
    let tone='';
    if(k==='last_skip_reason'&&o[k]&&o[k]!=='hold')tone=' warn';
    else if(['node','branch','rollback_point','presence'].includes(k))tone=' ok';
    return '<span class="badge'+tone+'">'+esc(LABEL[k])+' <b>'+esc(fmtVal(k,o[k]))+'</b></span>';
  });
  if(!parts.length)return '';
  return '<div class="chat-kv">'+parts.join('')+'</div><details class="chat-detail"><summary>'+esc(T.raw_json)+'</summary><pre class="code-block">'+esc(JSON.stringify(o,null,2))+'</pre></details>';
}
function sideCell(k,v,tone){return '<div class="side-cell"><div class="k">'+esc(k)+'</div><div class="v '+(tone||'')+'">'+esc(v)+'</div></div>';}
function renderStatus(s){
  const pending=(s.pending_reviews||0)+(s.pending_questions||0);
  const F=LABEL;
  const codex=s.codex_model_working?T.codex_busy:T.codex_idle.replace('{n}',String(s.codex_resident||0));
  const pres=s.presence==='offline'?T.offline:T.online;
  statusEl.innerHTML=[
    badge(F.node+' '+esc(s.node||'-')),
    badge(F.branch+' '+(s.branch||T.main_branch)),
    badge(T.role_you+' '+esc(pres), s.presence==='offline'?'warn':'ok'),
    badge(F.pending_reviews+' '+pending, pending>0?'warn':'ok'),
    badge(F.pending_messages+' '+(s.pending_messages||0)),
    badge(F.total_cycles+' '+(s.total_cycles||0)+' / '+F.total_advances+' '+(s.total_advances||0)),
    badge(F.last_skip_reason+' '+esc(s.last_skip_label||'-'), (s.paused_until||pending>0)?'warn':''),
    badge(codex, s.codex_model_working?'warn':'ok')
  ].join('');
  sideEl.innerHTML=[
    sideCell(F.node, s.node||'-', 'ok'),
    sideCell(F.branch, s.branch||T.main_branch),
    sideCell(F.rollback_point, s.rollback_point||'-'),
    sideCell(F.presence, pres, s.presence==='offline'?'warn':'ok'),
    sideCell('Codex', codex, s.codex_model_working?'warn':'ok'),
    sideCell(F.last_skip_reason, s.last_skip_label||'-', pending>0?'warn':'')
  ].join('');
  banner.innerHTML=pending>0
    ? '<div class="callout warn"><div><strong>'+esc(T.pending_banner.replace('{n}',String(pending)))+'</strong></div></div>'
    : '';
}
function dayDiv(container,day,state){
  if(!day)return;
  const key='lastDay'+state;
  if(day!==window[key]){const dv=document.createElement('div');dv.className='chat-day';dv.textContent=day;container.appendChild(dv);window[key]=day;}
}
function originKey(x){
  const o=String(x.origin||x.kind||'');
  return o.startsWith('audit_')?'system_audit':o;
}
function originChips(x){
  const o=originKey(x);
  let label=ORIGIN[o]||(x.role==='manager'?'Manager':T.role_system);
  const ref=(o==='manager_reply'||o==='manager_online_reply'||o==='manager_queue_notice')?x.reply_to:x.inbox_seq;
  if(ref!=null&&ref!=='')label+=' · '+((o==='manager_reply'||o==='manager_online_reply'||o==='manager_queue_notice')?B.reply:LABEL.pending_messages)+' #'+ref;
  const tone=x.role==='human'?' accent':(x.role==='manager'?' manager':'');
  let s='<span class="origin-chip'+tone+'">'+esc(label)+'</span>';
  if(x.backfilled)s+='<span class="origin-chip muted">'+esc(ORIGIN.backfilled)+'</span>';
  return s;
}
function phaseSep(container,x,state){
  const cur=!!x.backfilled,prev=window['phase'+state];
  if(prev!==null&&prev!==cur){
    const dv=document.createElement('div');dv.className='chat-sep';
    dv.textContent=cur?T.history_phase:T.live_phase;
    container.appendChild(dv);
  }
  window['phase'+state]=cur;
}
function visibleEventCount(){
  return thread.querySelectorAll('.chat-msg'+(hideSys?':not(.system):not([data-origin="system_audit"])':'')).length;
}
function interveneBox(sid){
  const s=String(sid||'').trim().toLowerCase();
  if(!/^[0-9a-f-]{8,}$/.test(s))return '';
  return '<div class="intervene-box" data-session="'+esc(s)+'">'+
    '<div class="intervene-head"><span>'+esc(T.intervene_title)+'</span>'+
    '<span class="session-id">'+esc(T.session_label)+' '+esc(s.slice(0,8))+'</span></div>'+
    '<form class="intervene-form" data-intervene-form="1">'+
    '<input type="text" name="text" placeholder="'+esc(T.intervene_placeholder)+'" required>'+
    '<button type="submit" class="btn sm primary">'+esc(T.intervene_btn)+'</button></form></div>';
}
function renderSteps(rows){
  if(!rows||!rows.length)return '';
  const items=rows.slice().sort((a,b)=>Number(a.seq||0)-Number(b.seq||0));
  let boxes='',list='';
  for(const r of items){
    const res=(r.result&&typeof r.result==='object')?r.result:{};
    const det=(r.detail&&typeof r.detail==='object')?r.detail:{};
    const sid=res.session_id||det.session_id;
    if(r.action==='codex_dispatch'&&sid)boxes+=interveneBox(sid);
    list+='<div class="trace-row"><span class="trace-dot '+(r.ok===false?'fail':'ok')+'"></span>'+
      '<span class="mono">'+esc(r.action||'')+'</span><span>'+esc(r.summary||'')+'</span>'+
      '<span class="trace-ts mono">'+esc(String(r.ts||'').slice(11,19))+'</span></div>';
    const raw=res&&Object.keys(res).length?res:(det&&Object.keys(det).length?det:null);
    if(raw)list+='<div class="trace-extra"><details class="chat-detail"><summary>'+esc(T.details)+
      '</summary><pre class="code-block">'+esc(JSON.stringify(raw,null,2))+'</pre></details></div>';
  }
  return '<details class="trace-box"><summary>'+esc(T.steps_title.replace('{n}',String(items.length)))+
    '</summary><div class="trace-list">'+list+'</div></details>'+boxes;
}
function renderAllRich(root){
  (root||document).querySelectorAll('[data-rich="1"]').forEach(el=>{
    if(el.dataset.richDone==='1')return;
    el.dataset.richDone='1';
    try{el.innerHTML=window.renderRich(el.dataset.text==null?el.textContent:el.dataset.text);}catch(e){}
  });
}
function queueActions(seq){
  const s=esc(seq);
  return '<div class="queue-actions" data-seq="'+s+'"><span class="mono muted">'+esc(T.queue_label.replace('{n}',s))+'</span>'+
    '<button type="button" class="btn sm" data-pin="'+s+'">'+esc(T.pin)+'</button>'+
    '<button type="button" class="btn sm primary" data-force="'+s+'">'+esc(T.force_submit)+'</button></div>';
}
function renderQueue(q){
  const items=(q&&q.queued_busy)||[];
  document.getElementById('queueCount').textContent=items.length;
  queuePanel.innerHTML=items.length
    ? items.map(m=>'<div class="queue-item"><div><span class="mono">#'+esc(m.seq)+'</span> '+esc(String(m.text||'').slice(0,120))+'</div>'+queueActions(m.seq)+'</div>').join('')
    : '<div class="queue-empty">'+esc(T.queue_empty)+'</div>';
}
function applyTrace(rows){
  for(const t of (rows||[])){const k=String(t.turn_id||'');if(k)(traceByTurn[k]=traceByTurn[k]||[]).push(t);}
  for(const [tid,items] of Object.entries(traceByTurn)){
    const msgs=[...thread.querySelectorAll('.chat-msg[data-turn="'+CSS.escape(tid)+'"]')];
    const target=msgs.pop();if(!target)continue;
    const slot=target.parentElement.querySelector('.trace-slot');
    if(slot){const act=slot.querySelector('.queue-actions'),iv=slot.querySelector('.intervene-box');
      slot.innerHTML=renderSteps(items)+(act?act.outerHTML:'')+(iv?iv.outerHTML:'');renderAllRich(slot);}
  }
}
function appendMsg(x){
  const seq=String(x.seq==null?'':x.seq);
  if(seenDialog.has(seq))return;
  seenDialog.add(seq);
  const role=x.role||'system',origin=originKey(x),tid=String(x.turn_id||'');
  const day=String(x.ts||'').slice(0,10);
  dayDiv(thread,day,'Dialog');
  phaseSep(thread,x,'Dialog');
  let html='';
  if(role==='human'){
    const text=String(x.text||''),[tag]=kindOf(x);
    html='<div class="human-bubble-row" data-seq="'+seq+'" data-turn="'+esc(tid)+'" data-origin="'+esc(origin)+'">'+
      '<div class="human-meta"><span class="badge accent">'+esc(tag)+'</span>'+originChips(x)+
      '<span>'+esc(String(x.ts||'').slice(5,19).replace('T',' '))+'</span><span class="mono">#'+seq+'</span></div>'+
      '<div class="human-bubble'+(text.startsWith('/override')?' directive':'')+' md" data-rich="1" data-text="'+esc(text)+'">'+esc(text)+'</div></div>';
  }else{
    const label=role==='manager'?T.role_manager:T.role_system,glyph=role==='manager'?'M':'!';
    const [tag,tone]=kindOf(x),sHtml=structured(x.text);
    const tHtml=sHtml?'':'<div class="chat-card md" data-rich="1" data-text="'+esc(x.text||'')+'">'+esc(x.text||'')+'</div>';
    let extra='';
    if(x.detail&&typeof x.detail==='object'){
      try{extra+='<details class="chat-detail"><summary>'+esc(T.details)+'</summary><pre class="code-block">'+esc(JSON.stringify(x.detail,null,2))+'</pre></details>';}catch(e){}
    }
    html='<div class="chat-msg '+role+'" data-seq="'+seq+'" data-turn="'+esc(tid)+'" data-origin="'+esc(origin)+'">'+
      '<div class="chat-avatar">'+glyph+'</div><div class="chat-content"><div class="chat-meta">'+
      '<span class="chat-role">'+label+'</span>'+badge(tag,tone)+originChips(x)+'<span>'+esc(String(x.ts||'').slice(5,19).replace('T',' '))+'</span>'+
      '<span class="mono">#'+seq+'</span></div>'+sHtml+tHtml+extra+'</div></div>';
  }
  const wrap=document.createElement('div');wrap.className='dialog-item';
  wrap.innerHTML=html+'<div class="trace-slot">'+(tid?renderSteps(traceByTurn[tid]||[]):'')+
    (origin==='manager_queue_notice'?queueActions(x.inbox_seq):'')+'</div>';
  thread.appendChild(wrap);
  renderAllRich(wrap);
  if(!(hideSys&&origin==='system_audit')){eventCount++;document.getElementById('eventCount').textContent=eventCount;}
  const atBottom=pinBottom||(thread.scrollHeight-thread.scrollTop-thread.clientHeight<100);
  if(atBottom)thread.scrollTop=thread.scrollHeight;else bottomBtn.style.display='block';
}
function appendCodexMsg(m){
  const role=m.role||'assistant';
  const cls=role==='user'?'human':(role==='system'?'system':'manager');
  const glyph=role==='user'?'你':(role==='system'?'!':'C');
  const label=role==='user'?'你 → Codex':(role==='system'?'Codex 系统':'Codex CLI');
  const div=document.createElement('div');
  div.className='chat-msg '+cls;div.dataset.origin='codex_direct';
  div.innerHTML='<div class="chat-avatar">'+esc(glyph)+'</div><div class="chat-content"><div class="chat-meta">'
    +'<span class="badge accent">'+esc(label)+'</span><span class="mono muted">'+esc(String(m.ts||'').slice(0,19))+'</span></div>'
    +'<div class="chat-card md" data-rich="1" data-text="'+esc(m.text||'')+'">'+esc(m.text||'')+'</div></div>';
  renderAllRich(div);
  const atBottom=(thread.scrollHeight-thread.scrollTop-thread.clientHeight)<60;
  thread.appendChild(div);
  if(atBottom)thread.scrollTop=thread.scrollHeight;
}
async function poll(){
  if(document.hidden)return;
  if(MODE==='codex'){
    try{
      const r=await fetch('/api/codex/stream?thread='+encodeURIComponent(CODEX_THREAD)+'&offset='+codexOffset,{headers:{'X-Token':TOKEN}});
      if(!r.ok)throw new Error('HTTP '+r.status);
      const j=await r.json();
      if(j.ok)for(const m of (j.items||[]))appendCodexMsg(m);
      if(typeof j.offset==='number')codexOffset=j.offset;
      failBackoff=POLL_MS;
    }catch(e){failBackoff=Math.min(8000,POLL_MS*2);}
    return;
  }
  try{
    const r=await fetch('/api/conversation?offset='+offset+'&trace_offset='+traceOffset,{headers:{'X-Token':TOKEN}});
    if(!r.ok)throw new Error('HTTP '+r.status);
    const j=await r.json();
    for(const x of (j.items||[]))appendMsg(x);
    applyTrace(j.trace||[]);
    if(typeof j.offset==='number')offset=j.offset;
    if(typeof j.trace_offset==='number')traceOffset=j.trace_offset;
    if(j.queue)queueState=j.queue;
    if(j.status)status=j.status;
    renderStatus(status);
    renderQueue(queueState);
    if(pinBottom)thread.scrollTop=thread.scrollHeight;
    failBackoff=POLL_MS;
  }catch(e){failBackoff=Math.min(8000,POLL_MS*2);}
}
document.getElementById('hideSys').addEventListener('change',e=>{
  hideSys=e.target.checked;
  thread.classList.toggle('hide-sys',hideSys);
  eventCount=visibleEventCount();document.getElementById('eventCount').textContent=eventCount;
});
thread.classList.add('hide-sys');
eventCount=visibleEventCount();
document.getElementById('eventCount').textContent=eventCount;
renderAllRich(thread);
renderStatus(status);renderQueue(queueState);
requestAnimationFrame(()=>requestAnimationFrame(()=>{thread.scrollTop=thread.scrollHeight;}));
document.addEventListener('click',async e=>{
  const pin=e.target.closest('[data-pin]'),force=e.target.closest('[data-force]');
  if(!pin&&!force)return;
  const seq=pin?pin.dataset.pin:force.dataset.force;
  const url=pin?'/api/pin':'/api/force';
  const body=new URLSearchParams({token:TOKEN,seq:seq});
  try{
    const r=await fetch(url,{method:'POST',body:body});const j=await r.json();
    if(!j.ok){banner.innerHTML='<div class="callout warn"><div>'+esc(T.op_failed)+esc(j.error||'unknown')+'</div></div>';return;}
    document.querySelectorAll('.queue-actions[data-seq="'+seq+'"]').forEach(el=>{
      el.innerHTML='<span class="mono">'+esc(pin?T.pinned_done:T.forced_done)+'</span>';
    });
    poll();
  }catch(err){banner.innerHTML='<div class="callout warn"><div>'+esc(T.op_error)+esc(String(err))+'</div></div>';}
});
document.addEventListener('submit',async e=>{
  const form=e.target.closest('[data-intervene-form]');
  if(!form)return;
  e.preventDefault();
  const box=form.closest('.intervene-box'),sid=box?box.dataset.session:'';
  const inp=form.querySelector('input[name="text"]');
  const text=inp?inp.value.trim():'';
  if(!sid||!text)return;
  const body=new URLSearchParams({token:TOKEN,session_id:sid,text:text,lang:LANG});
  try{
    const r=await fetch('/api/intervene',{method:'POST',body:body});const j=await r.json();
    if(!j.ok){banner.innerHTML='<div class="callout warn"><div>'+esc(T.op_failed)+esc(j.error||'unknown')+'</div></div>';return;}
    banner.innerHTML='<div class="callout"><div>'+esc(T.intervene_ok)+' · '+esc(sid.slice(0,8))+'</div></div>';
    if(inp)inp.value='';
    poll();
  }catch(err){banner.innerHTML='<div class="callout warn"><div>'+esc(T.op_error)+esc(String(err))+'</div></div>';}
});
setInterval(poll,POLL_MS);poll();
document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll();});
thread.addEventListener('scroll',()=>{pinBottom=(thread.scrollHeight-thread.scrollTop-thread.clientHeight<40);if(pinBottom)bottomBtn.style.display='none';});
bottomBtn.addEventListener('click',()=>{pinBottom=true;thread.scrollTop=thread.scrollHeight;bottomBtn.style.display='none';});
async function sendText(text,overrides){
  if(MODE==='codex'){
    const body=new URLSearchParams({token:TOKEN,text:text,thread:CODEX_THREAD});
    try{const r=await fetch('/api/codex/send',{method:'POST',body:body});const j=await r.json();
      if(!j.ok)banner.innerHTML='<div class="callout warn"><div>'+esc('Codex 排队失败：')+esc(j.error||'unknown')+'</div></div>';
      else banner.innerHTML='<div class="callout"><div>已排入 Codex 会话队列（thread '+esc((j.thread||'').slice(0,18))+'），等待 CLI 消费</div></div>';
    }catch(err){banner.innerHTML='<div class="callout warn"><div>'+esc('Codex 排队异常：')+esc(String(err))+'</div></div>';}
    return;
  }
  const body=new URLSearchParams({token:TOKEN,text:text,overrides:overrides||'',lang:LANG});
  try{const r=await fetch('/api/input',{method:'POST',body:body});const j=await r.json();
    if(!j.ok)banner.innerHTML='<div class="callout warn"><div>'+esc(T.enqueue_failed)+esc(j.error||'unknown')+'</div></div>';
  }catch(err){banner.innerHTML='<div class="callout warn"><div>'+esc(T.enqueue_error)+esc(String(err))+'</div></div>';}
  poll();
}
document.querySelectorAll('.quick-cmds .chip').forEach(b=>b.addEventListener('click',()=>sendText(b.dataset.cmd,'')));
document.getElementById('f').addEventListener('submit',async e=>{
  e.preventDefault();
  const t=document.getElementById('text'),ov=document.getElementById('overrides');
  const text=t.value.trim();if(!text)return;
  await sendText(text,ov.value);
  t.value='';ov.value='';t.focus();
});
</script></body></html>"""
    out = (template
           .replace("__CSS__", _design_css())
           .replace("__MD_MATH__", _md_math_js())
           .replace("__I18N__", bundle_json)
           .replace("__THREAD__", thread_html)
           .replace("__TOKEN__", json.dumps(token))
           .replace("__POLL_MS__", str(int(poll_ms)))
           .replace("__OFFSET__", str(int(initial_offset or 0)))
           .replace("__TRACE_OFFSET__", str(int(trace_offset or 0)))
           .replace("__TRACE_ITEMS__", trace_json)
           .replace("__QUEUE__", queue_json)
           .replace("__LANG_CODE__", code)
           .replace("__LANG_ZH_ACTIVE__", "active" if code == "zh" else "")
           .replace("__LANG_EN_ACTIVE__", "active" if code == "en" else "")
           .replace("__LAST_BACKFILLED__", "null" if last_backfilled is None else ("true" if last_backfilled else "false"))
           .replace("__STATUS__", status_json)
           .replace("__MODE__", "codex" if is_codex else "manager")
           .replace("__CODEX_THREAD__", json.dumps(codex_thread))
           .replace("__CODEX_OFFSET__", str(int(codex_offset or 0)))
           .replace("__CODEX_BANNER__", codex_banner)
           .replace("__MANAGER_NAV_ACTIVE__", "" if is_codex else "active")
           .replace("__CODEX_NAV_ACTIVE__", "active" if is_codex else ""))
    for key, value in bundle.items():
        if isinstance(value, str):
            out = out.replace("__T_" + key.upper() + "__", html.escape(value))
    return out


def make_handler(queue, token, wake_cmd=None, poll_ms=1500, bridge=None):
    convo = ConversationLog(queue.store)
    trace = ActionTrace(queue.store)
    bridge = bridge or CodexBridge({}, base=queue.store.root)
    cached_css = _design_css()

    class Handler(BaseHTTPRequestHandler):
        def _auth(self, form):
            return (self.headers.get("X-Token") or form.get("token", [""])[0]) == token

        def _send(self, code, body, ctype="text/plain; charset=utf-8"):
            data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _form(self):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
            return parse_qs(raw)

        def _wake(self, force_seq=None, kind="inbox"):
            if not wake_cmd:
                return {"woke": False}
            try:
                if wake_cmd == "default":
                    cmd = [sys.executable, str(BASE / "cli.py"),
                           "--drain-interventions" if kind == "interventions" else "--drain-inbox"]
                    if force_seq is not None and kind == "inbox":
                        cmd += ["--force-seq", str(int(force_seq))]
                else:
                    cmd = list(wake_cmd)
                log = open(BASE / "drain.out", "a", encoding="utf-8")
                subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 start_new_session=True, cwd=str(BASE))
                log.close()
                return {"woke": True}
            except Exception as e:
                return {"woke": False, "error": redact(str(e))[:200]}

        def _static_dashboard(self, path):
            """只读直出 Manager 渲染的静态站点文件（I15：本服务不绘制看板）。"""
            allowed = {"dashboard.html", "dashboard/index.html", "dashboard/tree.html",
                       "dashboard/plans.html", "dashboard/activity.html",
                       "dashboard/assets/style.css", "dashboard/assets/app.js"}
            if path in ("/dashboard", "/dashboard/"):
                rel = "dashboard.html"
            elif path.startswith("/dashboard/"):
                rel = "dashboard/" + path[len("/dashboard/"):]
            elif path == "/dashboard.html":
                rel = "dashboard.html"
            else:
                return None
            if rel not in allowed:
                return None
            root = queue.store.root.resolve()
            p = (root / rel).resolve()
            if root not in p.parents and p != root:
                return None
            if not p.exists():
                return None
            ctype = "text/css; charset=utf-8" if rel.endswith(".css") else (
                "application/javascript; charset=utf-8" if rel.endswith(".js") else "text/html; charset=utf-8")
            return self._send(200, p.read_text(encoding="utf-8"), ctype)

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            lang = q.get("lang", ["zh"])[0]
            mode = "codex" if q.get("mode", ["manager"])[0] == "codex" else "manager"
            if u.path in ("/", "/index.html"):
                snap = convo.read_since_offset(limit=600)
                tsnap = trace.read_since_offset(limit=1500)
                return self._send(200, render_input_page(
                    token, poll_ms,
                    initial_items=snap["items"], initial_offset=snap["offset"],
                    initial_trace=tsnap["items"], trace_offset=tsnap["offset"],
                    queue_state=queue_snapshot(queue),
                    status=lightweight_status(queue, lang), lang=lang,
                    mode=mode, bridge=bridge),
                    "text/html; charset=utf-8")
            if u.path.startswith("/dashboard"):
                res = self._static_dashboard(u.path)
                if res is not None:
                    return res
                return self._send(404, "看板尚未生成", "text/plain; charset=utf-8")
            if u.path == "/api/status":
                if (self.headers.get("X-Token") or q.get("token", [""])[0]) != token:
                    return self._send(401, {"ok": False, "error": "unauthorized"}, "application/json")
                return self._send(200, {"ok": True, "status": lightweight_status(queue, lang),
                                        "queue": queue.stats()}, "application/json")
            if u.path == "/api/conversation":
                if (self.headers.get("X-Token") or q.get("token", [""])[0]) != token:
                    return self._send(401, {"ok": False, "error": "unauthorized"}, "application/json")
                off = int(q.get("offset", ["0"])[0] or 0)
                limit = min(500, max(1, int(q.get("limit", ["300"])[0] or 300)))
                snap = convo.read_since_offset(off, limit=limit)
                t_off = int(q.get("trace_offset", ["0"])[0] or 0)
                tsnap = trace.read_since_offset(t_off, limit=200)
                return self._send(200, {"ok": True, "items": snap["items"], "offset": snap["offset"],
                                        "has_more": snap["has_more"],
                                        "trace": tsnap["items"], "trace_offset": tsnap["offset"],
                                        "queue": queue_snapshot(queue),
                                        "status": lightweight_status(queue, lang)}, "application/json")
            if u.path == "/api/replies":
                if (self.headers.get("X-Token") or q.get("token", [""])[0]) != token:
                    return self._send(401, {"ok": False, "error": "unauthorized"}, "application/json")
                since = int(q.get("since", ["0"])[0] or 0)
                reps = queue.replies_since(since)
                return self._send(200, {"ok": True, "replies": reps,
                                        "stats": queue.stats()}, "application/json")
            if u.path == "/api/codex/status":
                if (self.headers.get("X-Token") or q.get("token", [""])[0]) != token:
                    return self._send(401, {"ok": False, "error": "unauthorized"}, "application/json")
                return self._send(200, bridge.status(), "application/json")
            if u.path == "/api/codex/stream":
                if (self.headers.get("X-Token") or q.get("token", [""])[0]) != token:
                    return self._send(401, {"ok": False, "error": "unauthorized"}, "application/json")
                tid = q.get("thread", [""])[0] or None
                off = int(q.get("offset", ["0"])[0] or 0)
                return self._send(200, bridge.read_stream(thread=tid, offset=off), "application/json")
            return self._send(404, {"ok": False, "error": "not_found"}, "application/json")

        def do_POST(self):
            form = self._form()
            if not self._auth(form):
                return self._send(401, {"ok": False, "error": "unauthorized"}, "application/json")
            path = urlparse(self.path).path
            if path == "/api/codex/send":
                text = (form.get("text") or [""])[0]
                tid = (form.get("thread") or [""])[0] or None
                resume = str((form.get("resume") or ["0"])[0]).lower() in ("1", "true", "yes")
                res = bridge.send(text, thread=tid, resume=resume)
                return self._send(200 if res.get("ok") else 400, res, "application/json")
            if path == "/api/input":
                text = (form.get("text") or [""])[0]
                ov = [x.strip() for x in (form.get("overrides") or [""])[0].split(",") if x.strip()]
                res = queue.enqueue(text, kind="input", overrides=ov,
                                    lang=(form.get("lang") or ["zh"])[0])
                if not res.get("ok"):
                    return self._send(400, res, "application/json")
                wake = self._wake()
                return self._send(202, {"ok": True, "seq": res["record"]["seq"], "wake": wake}, "application/json")
            path = urlparse(self.path).path
            if path == "/api/pin":
                seq = int((form.get("seq") or ["0"])[0] or 0)
                res = queue.pin(seq)
                if not res.get("ok"):
                    return self._send(400, res, "application/json")
                wake = self._wake() if not queue_snapshot(queue)["codex_model_working"] else {"woke": False, "reason": "codex_busy"}
                return self._send(200, {"ok": True, "seq": seq, "wake": wake}, "application/json")
            if path == "/api/force":
                seq = int((form.get("seq") or ["0"])[0] or 0)
                res = queue.force_dispatch(seq)
                if not res.get("ok"):
                    return self._send(400, res, "application/json")
                wake = self._wake(force_seq=seq)
                return self._send(200, {"ok": True, "seq": seq, "force": True,
                                        "ds_context_release": True, "wake": wake}, "application/json")
            if path == "/api/intervene":
                sid = str((form.get("session_id") or [""])[0] or "").strip().lower()
                text = str((form.get("text") or [""])[0] or "")
                lang = (form.get("lang") or ["zh"])[0]
                if not re.fullmatch(r"[0-9a-f-]{8,}", sid):
                    return self._send(400, {"ok": False, "error": "invalid_session_id"}, "application/json")
                res = queue.enqueue_intervention(sid, text, lang=lang)
                if not res.get("ok"):
                    return self._send(400, res, "application/json")
                wake = self._wake(kind="interventions")
                return self._send(202, {"ok": True, "seq": res["record"]["seq"],
                                        "session_id": sid, "wake": wake}, "application/json")
            return self._send(404, {"ok": False, "error": "not_found"}, "application/json")

        def log_message(self, fmt, *args):
            pass

    return Handler


def start_input_server(base=None, host="127.0.0.1", port=8792, wake_cmd="default",
                       poll_ms=1500, cfg=None):
    base = Path(base or BASE).resolve()
    store = Store(base, verbose=False)
    queue = MessageQueue(store)
    token = get_token()
    cfg = cfg if cfg is not None else (
        json.loads((base / "config.json").read_text(encoding="utf-8")) if (base / "config.json").exists() else {})
    bridge = CodexBridge(cfg, base=base)
    srv = HTTPServer((host, port), make_handler(queue, token, wake_cmd=wake_cmd,
                                               poll_ms=poll_ms, bridge=bridge))
    PID_PATH.write_text(str(os.getpid()) + "\n", encoding="utf-8")
    print(f"ManagerAgent 在线输入框: http://{host}:{port}/  token={token}  (会话时间线+按输入唤醒)", flush=True)
    return srv


def main():
    cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8")) if (BASE / "config.json").exists() else {}
    ib = cfg.get("input_box", {}) or {}
    hc = cfg.get("human_channel", {}) or {}
    host = ib.get("host", hc.get("ui_host", "127.0.0.1"))
    port = int(ib.get("port", hc.get("ui_port", 8792)))
    poll_ms = int(float(ib.get("poll_seconds", 1.5)) * 1000)
    srv = start_input_server(host=host, port=port, poll_ms=poll_ms, cfg=cfg)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        if PID_PATH.exists():
            PID_PATH.unlink()


if __name__ == "__main__":
    main()
