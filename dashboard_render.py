#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v7 · 静态多视图看板渲染器（由 Manager 调用，无常驻看板服务）。

输出 dashboard/ 静态站点（总览 / 方向树 / 方案验收 / 运行治理）+ 兼容入口 dashboard.html。
所有页面内联统一设计系统 assets/style.css，完全自包含，离线可用。
"""
import html
import json
import urllib.parse
from pathlib import Path

from store import clip, now_iso

BASE = Path(__file__).resolve().parent


def esc(x, limit=400):
    return html.escape(clip(str(x if x is not None else ""), limit))


def _css():
    try:
        return (BASE / "assets" / "style.css").read_text(encoding="utf-8")
    except Exception:
        return "body{font-family:system-ui,sans-serif;margin:0;padding:20px;background:#f5f6f8;color:#1d2330}"


def _js():
    try:
        return (BASE / "assets" / "app.js").read_text(encoding="utf-8")
    except Exception:
        return ""


def _badge(text, kind=""):
    text = str(text or "-")
    k = text.lower()
    if not kind:
        if k in ("active", "confirmed", "ok", "running", "primary", "completed", "true"):
            kind = "ok"
        elif k in ("frozen", "pending", "pending_human_review", "waiting", "hold"):
            kind = "warn"
        elif k in ("archived", "danger", "red line", "false", "blocked"):
            kind = "danger"
        elif k in ("autonomous", "manager_autonomous_offline"):
            kind = "manager"
        else:
            kind = ""
    return f'<span class="badge {esc(kind, 20)}">{esc(text, 50)}</span>'


def _kpi(label, value, foot="", tone=""):
    return (f'<div class="kpi {esc(tone, 20)}"><div class="kpi-label">{esc(label, 60)}</div>'
            f'<div class="kpi-value">{esc(value, 60)}</div>'
            f'<div class="kpi-foot">{esc(foot, 120)}</div></div>')


TREE_CSS = """
.tree-hierarchy{display:flex;flex-direction:column}
.tree-branch{position:relative;margin-left:10px;padding-left:26px;border-left:1px solid var(--border-strong)}
.tree-branch.depth-0{margin-left:0;padding-left:0;border-left:0}
.tree-branch::before{content:"";position:absolute;left:0;top:22px;width:18px;height:1px;background:var(--border-strong)}
.tree-branch.depth-0::before{display:none}
.tree-branch::after{content:"";position:absolute;left:-1px;top:22px;bottom:0;width:1px;background:var(--border-strong)}
.tree-branch:last-child::after{bottom:auto;height:22px}
.tree-item{border:0.5px solid var(--border);border-radius:var(--radius-sm);background:var(--surface);margin:8px 0}
.tree-item.current{border:1.5px solid var(--accent);box-shadow:0 0 0 2px var(--accent-soft)}
.tree-item-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:10px 12px;cursor:pointer;list-style:none}
.tree-item-head::-webkit-details-marker{display:none}
.tree-glyph{color:var(--accent);font-size:12px}
.tree-node-id{font-family:var(--mono);font-size:12px;color:var(--text)}
.tree-item-desc{font-size:11.5px;color:var(--muted);margin-left:auto;max-width:46%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tree-item-body{border-top:0.5px solid var(--border);padding:10px 12px;font-size:12px;line-height:1.6}
.tree-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px 14px}
.tree-field .k{color:var(--muted);font-size:11px}
.tree-field .v{color:var(--text-2);font-size:12px}
.tree-work-block{margin-top:9px;border-top:0.5px dashed var(--border);padding-top:8px}
.tree-work-title{font-size:11.5px;font-weight:600;color:var(--text-2);margin-bottom:5px}
.tree-work-row{display:flex;align-items:baseline;gap:8px;font-size:11.5px;color:var(--text-2);padding:2px 0}
.tree-work-row .badge{flex:0 0 auto}
.tree-children{margin-top:2px}
.tree-facts li{font-size:11.5px;color:var(--text-2);line-height:1.6;margin-bottom:4px}
"""


def _page(title, active, body, generated_at):
    nav = [
        ("index.html", "总览"),
        ("tree.html", "方向树"),
        ("plans.html", "方案与验收"),
        ("activity.html", "运行与治理"),
    ]
    nav_html = "".join(
        f'<a href="/dashboard/{f}" class="{"active" if f == active else ""}">{name}</a>'
        for f, name in nav
    )
    return f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} · 静态项目看板</title><style>{_css()}\n{TREE_CSS}</style></head><body>
<header class="topbar"><div class="topbar-inner">
  <div class="brand"><span class="brand-mark">M</span><span>ManagerAgent</span><span class="brand-sub">方向环境树治理</span></div>
  <nav class="nav">{nav_html}<a href="/">在线对话</a></nav>
  <div class="topmeta"><span class="dot" style="color:var(--ok)"></span>静态产物</div>
</div></header>
<main class="shell">{body}
<div class="foot">由 Manager 绘制的静态产物 · dashboard.json 生成于 {esc(generated_at, 40)} · 渲染于 {esc(now_iso(), 40)}</div>
</main><script>{_js()}</script></body></html>"""


def _tree_blocks(nodes, current_node):
    out = []
    for n in nodes:
        nid = str(n.get("node_id") or "")
        cur = " current" if nid == current_node else ""
        state = n.get("human_review_state") or "-"
        branches = n.get("branches") or []
        b_html = []
        for b in branches:
            bid = str(b.get("branch_id") or "")
            bstate = str(b.get("state") or "")
            b_html.append(
                f'<div class="branch-row {esc(bstate, 20)}" data-search="{esc(bid + " " + str(b.get("direction_statement")) + " " + bstate, 400)}">'
                f'<span class="branch-id">{esc(bid, 80)}</span>{_badge(bstate)}'
                f'<span class="branch-desc">{esc(b.get("direction_statement"), 240)}</span></div>'
            )
        out.append(
            f'<div class="tree-node{cur}" data-search="{esc(nid + " " + str(n.get("reason")) + " " + str(n.get("direction_statement")), 500)}">'
            f'<div class="tree-node-head"><span class="tree-node-id">{esc(nid, 60)}</span>'
            f'{_badge(n.get("kind"), "accent")}{_badge(state, "warn" if state != "confirmed" else "ok")}'
            f'{"<span class=badge>当前</span>" if cur else ""}</div>'
            f'<div class="tree-node-meta">owner={esc(n.get("decision_owner"), 50)} · 回滚点={esc(n.get("rollback_point"), 60)} · {esc(n.get("created_at"), 30)}</div>'
            + (f'<div class="tree-node-desc">{esc(n.get("reason"), 260)}</div>' if n.get("reason") else "")
            + (f'<div class="branch-list">{"".join(b_html)}</div>' if b_html else "")
            + "</div>"
        )
    return "".join(out) or '<div class="empty">暂无方向节点</div>'


def _work_blocks(work, limit=8):
    """把一个节点的关联工作渲染成分块明细（步骤 / 对话 / 方案 / 派发）。"""
    if not work:
        return '<div class="empty">该节点尚无关联工作记录</div>'
    parts = []
    steps = work.get("steps") or []
    if steps:
        rows = "".join(
            f'<div class="tree-work-row"><span class="mono">{esc(str(s.get("ts") or "")[11:19], 12)}</span>'
            f'{_badge(s.get("action") or "step", "ok" if s.get("ok", True) else "danger")}'
            f'<span>{esc(s.get("summary"), 220)}</span></div>'
            for s in reversed(steps[-limit:])
        )
        parts.append(f'<div class="tree-work-block"><div class="tree-work-title">执行步骤 · {len(steps)} 步</div>{rows}</div>')
    dialog = work.get("dialog") or []
    if dialog:
        rows = "".join(
            f'<div class="tree-work-row"><span class="badge accent">{esc("你" if d.get("role") == "human" else "Manager", 10)}</span>'
            f'<span>{esc(d.get("text"), 240)}</span></div>'
            for d in reversed(dialog[-5:])
        )
        parts.append(f'<div class="tree-work-block"><div class="tree-work-title">人机会话 · {len(dialog)} 条</div>{rows}</div>')
    dispatches = work.get("dispatches") or []
    if dispatches:
        rows = "".join(
            f'<div class="tree-work-row"><span class="mono">{esc(str(d.get("ts") or "")[11:19], 12)}</span>'
            f'{_badge("exit=" + str(d.get("codex_exit", "-")), "ok" if d.get("codex_exit") == 0 else "")}'
            f'<span>{esc(d.get("instruction") or d.get("event"), 240)}</span></div>'
            for d in reversed(dispatches[-5:])
        )
        parts.append(f'<div class="tree-work-block"><div class="tree-work-title">Codex 派发 · {len(dispatches)} 条</div>{rows}</div>')
    plans = work.get("plans") or []
    if plans:
        rows = "".join(
            f'<div class="tree-work-row"><span class="mono">{esc(pl.get("plan_id"), 60)}</span>'
            f'{_badge(pl.get("state"))}<span>branch={esc(pl.get("branch_id"), 60)}</span></div>'
            for pl in plans[-5:]
        )
        parts.append(f'<div class="tree-work-block"><div class="tree-work-title">关联方案 · {len(plans)} 项</div>{rows}</div>')
    return "".join(parts) or '<div class="empty">该节点尚无关联工作记录</div>'


def _node_card(n, depth, current_node):
    nid = str(n.get("node_id") or "")
    cur = nid == current_node
    work = n.get("work") or {}
    work_count = sum(len(work.get(k) or []) for k in ("steps", "dialog", "dispatches", "plans"))
    state = str(n.get("human_review_state") or "-")
    branches = n.get("branches") or []
    b_html = "".join(
        f'<div class="branch-row"><span class="branch-id">{esc(b.get("branch_id"), 80)}</span>'
        f'{_badge(b.get("state"))}<span class="branch-desc">{esc(b.get("direction_statement"), 240)}</span></div>'
        for b in branches
    )
    open_attr = " open" if (depth == 0 or cur) else ""
    search_text = " ".join(str(x or "") for x in (
        nid, n.get("reason"), n.get("direction_statement"), n.get("decision_owner"),
        " ".join(str(s.get("action") or "") + str(s.get("summary") or "") for s in (work.get("steps") or [])[:10]),
    ))
    return (
        f'<details class="tree-item{" current" if cur else ""}" data-node="{esc(nid, 80)}" '
        f'data-search="{esc(search_text, 900)}"{open_attr}>'
        f'<summary class="tree-item-head">'
        f'<span class="tree-glyph">{"◆" if depth == 0 else "●"}</span>'
        f'<span class="tree-node-id">{esc(nid, 80)}</span>'
        f'{_badge(n.get("kind"), "accent")}{_badge(state, "warn" if state != "confirmed" else "ok")}'
        f'{"<span class=badge>当前</span>" if cur else ""}'
        f'{_badge("工作 " + str(work_count), "manager" if work_count else "")}'
        f'<span class="tree-item-desc">{esc(n.get("reason"), 120)}</span>'
        f'</summary>'
        f'<div class="tree-item-body">'
        f'<div class="tree-fields">'
        f'<div class="tree-field"><div class="k">方向陈述</div><div class="v">{esc(n.get("direction_statement"), 400)}</div></div>'
        f'<div class="tree-field"><div class="k">关键节点理由</div><div class="v">{esc(n.get("reason"), 400)}</div></div>'
        f'<div class="tree-field"><div class="k">父节点 / 回滚点</div><div class="v mono">{esc(n.get("parent_node_id") or "-", 80)} / {esc(n.get("rollback_point") or "-", 80)}</div></div>'
        f'<div class="tree-field"><div class="k">来源 / 状态 / 时间</div><div class="v">{esc(n.get("decision_owner"), 50)} · {esc(state, 40)} · {esc(n.get("created_at"), 30)}</div></div>'
        + (f'<div class="tree-field"><div class="k">分支快照</div><div class="v mono">'
           + esc(n.get("handoff") or "snapshot", 30) + " · "
           + esc(str((n.get("parent_snapshot") or {}).get("node_id") or n.get("rollback_point") or "-"), 60)
           + " · " + esc(str(n.get("repo_tree_hash") or "-")[:26], 30) + '</div></div>'
           if (n.get("handoff") or n.get("parent_snapshot") or n.get("repo_tree_hash")) else "")
        + '</div>'
        + (f'<div class="branch-list">{b_html}</div>' if b_html else "")
        + _work_blocks(work)
        + '</div></details>'
    )


def _tree_hierarchy(nodes, current_node):
    """按 parent_node_id 递归渲染真实层级树 + 每个节点的工作明细。"""
    if not nodes:
        return '<div class="empty">暂无方向节点</div>'
    by_id = {str(n.get("node_id")): n for n in nodes}
    root_id = next((str(n.get("node_id")) for n in nodes if n.get("kind") == "root"),
                   str(nodes[0].get("node_id")))
    children = {}
    for n in nodes:
        nid = str(n.get("node_id"))
        parent = str(n.get("parent_node_id") or "")
        if parent not in by_id or parent == nid:
            parent = root_id if nid != root_id else ""
        children.setdefault(parent, []).append(nid)

    def render(nid, depth, seen):
        if nid in seen:
            return ""
        seen.add(nid)
        cls = f"tree-branch depth-{min(depth, 8)}"
        inner = _node_card(by_id[nid], depth, current_node)
        kids = "".join(render(c, depth + 1, seen) for c in children.get(nid, []))
        return f'<div class="{cls}">{inner}{(f"<div class=tree-children>{kids}</div>" if kids else "")}</div>'

    return f'<div class="tree-hierarchy">{render(root_id, 0, set())}</div>'


def _plan_blocks(plans):
    out = []
    for pl in plans:
        done, total = int(pl.get("criteria_done", 0)), int(pl.get("criteria_total", 0))
        pct = int(100 * done / total) if total else 0
        out.append(
            f'<div class="row" data-search="{esc(str(pl.get("plan_id")) + " " + str(pl.get("state")) + " " + str(pl.get("branch_id")), 400)}">'
            f'<div class="row-main"><div class="row-title">{esc(pl.get("plan_id"), 80)} '
            f'{_badge(pl.get("state"))}{" " + _badge("primary", "accent") if pl.get("primary") else ""}</div>'
            f'<div class="progress {"ok" if pct >= 100 else ""}"><i style="width:{pct}%"></i></div>'
            f'<div class="row-sub">验收 {done}/{total} · branch={esc(pl.get("branch_id"), 60)} · autonomy={esc(pl.get("autonomy"), 10)}'
            + (f' · {esc(pl.get("last_progress"), 180)}' if pl.get("last_progress") else "")
            + "</div></div></div>"
        )
    return "".join(out) or '<div class="empty">暂无方案台账</div>'


def _branch_snapshot_html(p):
    """方向树顶部：把分支处父快照与实际方向交接方式直接摆出来。"""
    snap = p.get("current_snapshot") or {}
    ps = snap.get("parent_snapshot") or {}
    handoff = snap.get("handoff") or ""
    mode_text = ("--human-handoff · 阻塞等待人裁决" if handoff == "--human-handoff" else
                 "--manager-handoff · 保存父快照后自动选定方向" if handoff == "--manager-handoff" else
                 "基线 / 直接推进")
    body = (
        f'<div class="row"><div class="row-main">'
        f'<div class="row-title">当前方向 {esc(p.get("current_node"), 80)} '
        f'{_badge("accent") if handoff == "--manager-handoff" else _badge("warn") if handoff == "--human-handoff" else ""}</div>'
        f'<div class="row-sub">交接模式：{esc(mode_text, 80)} · 决策来源 {esc(snap.get("decision_owner") or p.get("direction_origin"), 40)}'
        f' · 分支选定 {esc(p.get("current_branch") or "主干", 60)}</div>'
        f'</div></div>'
        f'<div class="row"><div class="row-main">'
        f'<div class="row-title">分支处冻结的父快照</div>'
        f'<div class="row-sub mono">父节点 {esc(ps.get("node_id") or snap.get("parent_node_id") or "-", 60)}'
        f' · tree_hash {esc(str(ps.get("tree_hash") or snap.get("repo_tree_hash") or "-")[:28], 32)}'
        f' · 冻结时间 {esc(ps.get("created_at") or snap.get("created_at") or "-", 30)}</div>'
        f'</div></div>'
    )
    pending = p.get("pending_handoff_branches") or []
    if pending:
        r = pending[-1]
        rps = r.get("parent_snapshot") or {}
        alts = r.get("alternatives") or []
        opts = " · ".join(
            '<a href="/?mode=manager&cmd=' +
            urllib.parse.quote('/confirm ' + str(r.get("review_id")) + ' ' + str(b.get("branch_id"))) +
            '" class="btn sm">' + esc(b.get("branch_id"), 60) + '</a>'
            for b in alts
        )
        body += (
            f'<div class="callout warn" style="margin-top:8px"><div>'
            f'<strong>阻塞中的 --human-handoff 分支 {esc(r.get("review_id"), 60)}</strong> · '
            f'父快照 {esc(rps.get("node_id") or r.get("rollback_point"), 60)} '
            f'<span class="mono">{esc(str(rps.get("tree_hash") or "-")[:24], 30)}</span>'
            f'<div class="small" style="margin-top:4px">{esc(r.get("key_node_reason"), 240)}</div>'
            f'<div class="small" style="margin-top:6px">快速裁决：{opts or "-"} '
            f'<a href="/?mode=manager" class="btn sm primary">去对话页处理</a></div>'
            f'</div></div>'
        )
    return ('<div class="card"><div class="card-head"><h2>分支快照与方向交接</h2>'
            '<span class="small muted">父环境快照冻结保留 · 可回滚不删除</span></div>'
            '<div class="card-body">' + body + '</div></div>')


def _review_blocks(pending_items):
    out = []
    for r in pending_items:
        if r.get("type") == "handoff_review":
            ps = r.get("parent_snapshot") or {}
            alts = r.get("alternatives") or []
            opts = " · ".join(
                f'<a href="/?mode=manager&cmd=' + urllib.parse.quote('/confirm ' + str(r.get("review_id")) + ' ' + str(b.get("branch_id"))) +
                '" class="btn sm">' + esc(b.get("branch_id"), 60) + '</a>'
                for b in alts
            )
            out.append(
                f'<div class="callout warn" data-search="{esc(str(r.get("review_id")) + " " + str(r.get("reason")), 400)}">'
                f'<div><strong>--human-handoff 阻塞等待裁决 {esc(r.get("review_id"), 60)}</strong> · '
                f'父快照已冻结 {esc(ps.get("node_id") or r.get("rollback_point"), 60)} '
                f'<span class="mono">{esc(str(ps.get("tree_hash") or "-")[:24], 30)}</span> · '
                f'当前节点停在父节点，未自动推进'
                f'<div class="small" style="margin-top:4px">{esc(r.get("reason"), 300)}</div>'
                f'<div class="small" style="margin-top:6px">候选方向：{opts or "-"} '
                f'<a href="/?mode=manager" class="btn sm primary">去对话页裁决</a></div>'
                f'</div></div>'
            )
        elif r.get("type") == "offline_branch_review":
            rid = esc(r.get("review_id"), 60)
            out.append(
                f'<div class="callout warn" data-search="{esc(rid + " " + str(r.get("reason")), 400)}">'
                f'<div><strong>待裁决 {rid}</strong> · 离线自主枝 {esc(r.get("branch_id"), 80)} · '
                f'可回滚至 {esc(r.get("rollback_point"), 60)}'
                f'<div class="small" style="margin-top:4px">{esc(r.get("reason"), 260)}</div>'
                f'<div class="small" style="margin-top:4px">裁决：在线输入框 /confirm {rid} 或 /rollback {esc(r.get("rollback_point"), 60)}</div>'
                f'</div></div>'
            )
        else:
            out.append(
                f'<div class="callout info"><div><strong>待协商 {esc(r.get("qid"), 60)}</strong> · '
                f'{esc(r.get("question"), 260)}</div></div>'
            )
    return "".join(out) or '<div class="empty">当前无待裁决 / 待协商项</div>'


def _reply_blocks(replies):
    out = []
    for r in reversed(replies):
        out.append(
            f'<div class="row" data-search="{esc(str(r.get("seq")) + " " + str(r.get("text")), 400)}">'
            f'<div class="row-main"><div class="row-title"><span class="mono small muted">#{esc(r.get("seq"), 10)}</span> '
            f'{esc(r.get("text"), 400)}</div>'
            f'<div class="row-sub">{esc(r.get("ts"), 30)}</div></div>'
            f'{_badge("ok" if r.get("ok") else "ERR", "ok" if r.get("ok") else "danger")}</div>'
        )
    return "".join(out) or '<div class="empty">暂无在线输入回执</div>'


def _dialog_blocks(dialog):
    out = []
    for d in reversed(dialog):
        out.append(
            f'<div class="row" data-search="{esc(str(d.get("from")) + " " + str(d.get("text") or d.get("question")), 400)}">'
            f'<div class="row-main"><div class="row-title">{esc(d.get("from"), 20)} {_badge(d.get("kind"), "accent")}</div>'
            f'<div class="row-sub">{esc(d.get("text") or d.get("question"), 400)}</div></div>'
            f'<span class="small muted nowrap">{esc(d.get("ts"), 30)}</span></div>'
        )
    return "".join(out) or '<div class="empty">暂无方向指令记录</div>'


def _codex_panel(st):
    ca = (st.get("state_summary") or {}).get("codex_activity") or {}
    busy = bool(ca.get("busy"))
    reasons = ca.get("reasons") or []
    resident = ca.get("resident_process_count", 0)
    return (
        f'<div class="card"><div class="card-head"><h3>Codex 工作状态</h3>'
        f'{_badge("有模型工作" if busy else "空闲常驻", "warn" if busy else "ok")}</div>'
        f'<div class="card-body"><div class="row-sub">判定口径：仅当存在未闭合模型 turn / 近期会话写入 / '
        f'codex exec / 工具子进程时才跳过会话；常驻空闲 CLI 不阻塞。</div>'
        f'<div class="row" style="margin-top:12px"><div class="row-main">'
        f'<div class="row-title">常驻空闲进程 {resident} 个</div>'
        f'<div class="row-sub">活跃信号：{esc("、".join(reasons) if reasons else "无")} · '
        f'窗口 {esc(ca.get("active_window_sec", 180), 10)}s</div></div></div></div></div>'
    )


def render_dashboard(store, dashboard_path=None, inbox=None, html_path=None):
    dash_path = Path(dashboard_path or store.path("dashboard.json"))
    out_path = Path(html_path or store.path("dashboard.html"))
    site_dir = out_path.parent / "dashboard"
    dash = store.load_json(dash_path, {})
    projects = dash.get("projects", [])
    p = projects[0] if projects else {}
    nodes = p.get("tree", [])
    plans = p.get("plans", [])
    pending_items = dash.get("pending_human_items", [])
    replies = (inbox.replies()[-25:] if inbox else store.read_jsonl(store.path("inbox", "replies.jsonl"), limit=25))
    dialog = store.read_jsonl(store.path("human_dialog.jsonl"), limit=25)
    st = dash.get("state_summary") or {}
    guard = p.get("guard") or {}
    inbox_stats = inbox.stats() if inbox else {}
    ctx = dash.get("context_budget") or {}
    gen = dash.get("generated_at") or ""

    done_total = sum(int(x.get("criteria_done", 0)) for x in plans)
    crit_total = sum(int(x.get("criteria_total", 0)) for x in plans)
    codex_activity = st.get("codex_activity") or {}
    busy = bool(codex_activity.get("busy"))

    kpis = "".join([
        _kpi("关键节点", p.get("key_node_count", 0), f"活跃枝 {p.get('active_branch_count', 0)} / 上限 2", "accent"),
        _kpi("待裁决", len(pending_items), "在线输入可确认 / 回滚", "warn" if pending_items else "ok"),
        _kpi("验收条目", f"{done_total}/{crit_total}", f"方案 {len(plans)} 项", "ok" if crit_total and done_total >= crit_total else ""),
        _kpi("Codex", "工作中" if busy else "空闲", f"常驻 {codex_activity.get('resident_process_count', 0)} · 模型未工作不阻塞", "warn" if busy else "ok"),
        _kpi("周期 / 推进", f"{st.get('total_cycles', 0)} / {st.get('total_advances', 0)}", f"最近 {st.get('last_skip_reason') or '-'}", ""),
    ])

    review_html = _review_blocks(pending_items)
    cur_node = next((n for n in nodes if str(n.get("node_id")) == str(p.get("current_node"))), None)
    cur_node_card = (_node_card(cur_node, 1, p.get("current_node")) if cur_node
                     else '<div class="empty">暂无当前节点</div>')
    facts = p.get("baseline_facts") or []
    facts_html = ('<ul class="tree-facts">' + "".join("<li>" + esc(f, 400) + "</li>" for f in facts[:12]) + "</ul>"
                  if facts else '<div class="empty">暂无基线事实，可在在线对话执行 /init</div>')
    overview = f"""
<div class="page-head"><div><h1>{esc(p.get('project'), 40)} · 项目总览</h1>
<p>方向权威归人 · 托管判断力归 DS · Manager 维护稀疏方向环境树与可回滚快照</p></div>
<div class="actions"><a class="btn" href="/">打开在线对话</a></div></div>
<div class="kpis">{kpis}</div>
{review_html}
<div class="grid grid-main section-gap">
  <div class="card"><div class="card-head"><h2>当前方向</h2>{_badge(p.get('direction_origin'), "manager")}
    <a class="btn sm" href="/dashboard/tree.html">展开完整方向树</a></div>
    <div class="card-body">{cur_node_card}
      <div class="small muted" style="margin-top:8px">当前方向陈述：{esc(p.get('current_direction_statement'), 300) or '-'}</div>
    </div></div>
  <div class="grid" style="gap:16px;align-content:start">
    {_codex_panel(st)}
    <div class="card"><div class="card-head"><h3>护栏与上下文</h3>{_badge('OK' if guard.get('redline_ok', True) else 'RED LINE', 'ok' if guard.get('redline_ok', True) else 'danger')}</div>
      <div class="card-body">
        <div class="row"><div class="row-main"><div class="row-title">当前节点</div><div class="row-sub mono">{esc(p.get('current_node'), 60)}</div></div></div>
        <div class="row"><div class="row-main"><div class="row-title">回滚点</div><div class="row-sub mono">{esc(p.get('rollback_point'), 60)}</div></div></div>
        <div class="row"><div class="row-main"><div class="row-title">API 编译视图</div><div class="row-sub">{esc(ctx.get('api_chars', 0), 20)} / {esc(ctx.get('api_limit', 32000), 20)} chars</div></div></div>
        <div class="row"><div class="row-main"><div class="row-title">输入队列</div><div class="row-sub">pending {inbox_stats.get('pending', 0)} / total {inbox_stats.get('total', 0)}</div></div></div>
      </div></div>
  </div>
</div>
<div class="card section-gap"><div class="card-head"><h2>执行层方案与验收进度</h2><a class="btn sm" href="/dashboard/plans.html">查看全部</a></div>
  <div class="card-body">{_plan_blocks(plans)}</div></div>
<div class="grid grid-2 section-gap">
  <div class="card"><div class="card-head"><h2>在线输入回执</h2><a class="btn sm" href="/dashboard/activity.html">运行与治理</a></div>
    <div class="card-body">{_reply_blocks(replies[-6:])}</div></div>
  <div class="card"><div class="card-head"><h2>人方向指令时间线</h2><a class="btn sm" href="/dashboard/tree.html">方向树</a></div>
    <div class="card-body">{_dialog_blocks(dialog[-6:])}</div></div>
</div>"""

    tree_page = f"""
<div class="page-head"><div><h1>方向环境树</h1>
<p>按父子阶段串联 · 父快照冻结保留可回滚 · 展开任意节点可看它的执行步骤、对话、方案与派发</p></div>
<div class="actions"><input class="input" style="width:220px" placeholder="筛选节点或工作..." data-filter-input="#tree-list">
<span class="small muted" data-filter-count></span></div></div>
<div class="kpis">{_kpi('关键节点', p.get('key_node_count', 0), '按阶段串联', 'accent')}{_kpi('活跃枝', p.get('active_branch_count', 0), '硬上限 2')}
{_kpi('当前节点', p.get('current_node'), esc(p.get('current_direction_statement') or p.get('current_branch') or '主干', 80))}{_kpi('待裁决', len(pending_items), '需人确认', 'warn' if pending_items else 'ok')}</div>
{_branch_snapshot_html(p)}
{review_html}
<div class="card"><div class="card-head"><h2>节点层级与工作</h2><span class="small muted">来源：{esc(p.get('direction_origin'), 50)} · 当前节点 {esc(p.get('current_node'), 80)}</span></div>
  <div class="card-body" id="tree-list">{_tree_hierarchy(nodes, p.get('current_node'))}</div></div>
<div class="card section-gap"><div class="card-head"><h2>基线事实（/init 只读盘点）</h2><span class="small muted">{len(facts)} 条</span></div>
  <div class="card-body">{facts_html}</div></div>"""

    plans_page = f"""
<div class="page-head"><div><h1>方案台账与验收</h1>
<p>多方案并行，完成度由验收条目推导，不虚报百分比</p></div>
<div class="actions"><input class="input" style="width:220px" placeholder="筛选方案..." data-filter-input="#plan-list">
<span class="small muted" data-filter-count></span></div></div>
<div class="kpis">{_kpi('方案数', len(plans), '', 'accent')}{_kpi('已验收条目', f'{done_total}/{crit_total}', '验收驱动')}
{_kpi('冲突 / 待裁决', len(p.get('conflicts') or []) + len(pending_items), '', 'warn' if (p.get('conflicts') or pending_items) else 'ok')}</div>
<div class="card"><div class="card-head"><h2>方案列表</h2></div><div class="card-body" id="plan-list">{_plan_blocks(plans)}</div></div>
<div class="card section-gap"><div class="card-head"><h2>冲突与风险</h2></div><div class="card-body">
{''.join('<div class="row"><div class="row-main"><div class="row-title">' + esc(c.get('type'), 60) + '</div><div class="row-sub">' + esc(c.get('message'), 300) + '</div></div></div>' for c in (p.get('conflicts') or [])) or '<div class="empty">无冲突</div>'}
</div></div>"""

    activity_page = f"""
<div class="page-head"><div><h1>运行与治理</h1>
<p>周期状态、Codex 模型工作判定、在线输入回执与人方向指令时间线</p></div></div>
<div class="kpis">{_kpi('总周期', st.get('total_cycles', 0), '', 'accent')}{_kpi('实际推进', st.get('total_advances', 0), '写 DS 上下文仅发生在推进时', 'ok')}
{_kpi('最近跳过', esc(st.get('last_skip_reason') or '-', 40), esc(st.get('last_cycle_at') or '-', 30))}
{_kpi('网络暂停', '暂停中' if st.get('paused_until') else '无', esc(st.get('paused_until') or '-', 30), 'warn' if st.get('paused_until') else 'ok')}</div>
<div class="grid grid-main"><div>{_codex_panel(st)}</div>
<div class="card"><div class="card-head"><h3>周期摘要</h3></div><div class="card-body">
  <div class="row"><div class="row-main"><div class="row-title">上次周期</div><div class="row-sub">{esc(st.get('last_cycle_at'), 40)}</div></div></div>
  <div class="row"><div class="row-main"><div class="row-title">上次推进</div><div class="row-sub">{esc(st.get('last_action_at'), 40)}</div></div></div>
  <div class="row"><div class="row-main"><div class="row-title">护栏</div><div class="row-sub">redline_ok={guard.get('redline_ok', True)} · non_disruptive={guard.get('non_disruptive', True)}</div></div></div>
</div></div></div>
<div class="grid grid-2 section-gap">
  <div class="card"><div class="card-head"><h2>在线输入回执</h2><span class="small muted">最近 25 条</span></div><div class="card-body">{_reply_blocks(replies)}</div></div>
  <div class="card"><div class="card-head"><h2>人方向指令时间线</h2><span class="small muted">最近 25 条</span></div><div class="card-body">{_dialog_blocks(dialog)}</div></div>
</div>"""

    pages = {
        "index.html": _page("静态项目看板 · 总览", "index.html", overview, gen),
        "tree.html": _page("静态项目看板 · 方向树", "tree.html", tree_page, gen),
        "plans.html": _page("静态项目看板 · 方案与验收", "plans.html", plans_page, gen),
        "activity.html": _page("静态项目看板 · 运行与治理", "activity.html", activity_page, gen),
    }
    site_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, content in pages.items():
        dest = site_dir / name
        store.atomic_write(dest, content)
        written.append(str(dest))
    store.atomic_write(out_path, pages["index.html"])
    return {
        "ok": True, "html_path": str(out_path), "site_dir": str(site_dir),
        "pages": written, "bytes": len(pages["index.html"].encode("utf-8")),
    }
