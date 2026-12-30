#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v13 · 中英双语词典（前端渲染与后端提示共用）。"""

ZH = {
    "brand": "ManagerAgent 人机对话",
    "brand_sub": "你说 · Manager 判断并执行 · 步骤可见",
    "nav_chat": "人机对话", "nav_board": "项目看板",
    "nav_tree": "方向树", "nav_activity": "运行与治理",
    "low_resource": "低资源模式",
    "pane_chat_title": "与 Manager 对话",
    "pane_chat_sub": "指令 · 回复 · 执行步骤",
    "hide_sys": "隐藏系统审计",
    "empty_dialog": "暂无对话。输入一句指令，Manager 会即时判断并汇报执行步骤。",
    "bottom": "↓ 回到底部",
    "pane_side_title": "治理与排队",
    "pane_side_sub": "当前状态 · 待递交消息",
    "queue_title": "排队中的消息",
    "queue_empty": "暂无排队消息",
    "status_title": "当前治理状态",
    "quick_title": "快捷指令",
    "pin": "置顶", "force_submit": "强制递交会话",
    "queue_label": "队列 #{n}", "reply_label": "回复 #{n}",
    "pinned_done": "已置顶，等 Codex 空闲后优先递交",
    "forced_done": "已强制递交，正在顶入会话",
    "input_placeholder": "输入方向指令或命令，回车即入队…",
    "send": "发送",
    "overrides_placeholder": "可选覆盖键：branch:b_feature_x,autonomy:*.exploration",
    "composer_hint": "/override <方向> · /confirm <id> · /rollback <node> · /presence online|offline · /pause · /resume · /cycle",
    "role_you": "你", "role_manager": "Manager", "role_system": "系统",
    "history_phase": "历史回填段 · 队列编号已归入来源标签",
    "live_phase": "实时会话段",
    "steps_title": "执行步骤 · {n} 步",
    "details": "详情", "raw_json": "原始 JSON",
    "pending_banner": "有 {n} 项待裁决 · 离线自主枝或关键节点方向分歧。用 /confirm <review_id> 或 /rollback <node_id> 裁决。",
    "codex_busy": "Codex 模型工作中",
    "codex_idle": "Codex 空闲（{n} 常驻）",
    "enqueue_failed": "入队失败：", "enqueue_error": "入队异常：",
    "op_failed": "操作失败：", "op_error": "操作异常：",
    "main_branch": "主干", "online": "在线", "offline": "离线",
    "badge": {
        "direction_cmd": "方向指令", "command": "命令", "message": "留言",
        "decision": "决策", "ask": "待协商", "hold": "暂缓", "reply": "回复",
        "net_pause": "网络暂停", "skip": "跳过", "system": "系统",
        "queued": "排队", "done": "完成", "err": "错误",
    },
    "origin": {
        "human_input": "输入框", "human_directive": "绝对方向",
        "manager_reply": "Manager 回复", "manager_online_reply": "Manager 回复",
        "manager_queue_notice": "排队通知", "manager_note": "Manager 判断",
        "system_audit": "系统审计", "backfilled": "回填",
    },
    "field": {
        "last_skip_reason": "跳过原因", "codex_running": "Codex 进程",
        "codex_model_working": "模型工作中", "paused_now": "已暂停",
        "total_cycles": "周期数", "total_advances": "推进数",
        "pending_human_reviews": "待裁决", "pending_questions": "待协商",
        "last_cycle_at": "最近周期", "node": "节点", "branch": "枝",
        "rollback_point": "回滚点", "key_node_count": "关键节点",
        "active_branch_count": "活跃枝", "presence": "在线状态",
        "pending_reviews": "待裁决", "pending_messages": "队列",
        "action": "动作", "autonomy": "自治级别", "level": "授权级别",
    },
    "skip": {
        "codex_model_working": "Codex 模型工作中",
        "codex_model_working_before_dispatch": "派发前发现模型工作",
        "codex_running": "Codex 进程在（旧口径）",
        "paused_codex_network_error": "网络错误暂停中",
        "human_pause": "人工暂停中", "await_human": "等待人类裁决",
        "no_new_summary": "无新摘要", "guard_redline": "护栏红线降级",
        "initialized": "已建立基线", "hold": "暂不推进",
        "a3_redline": "A3 红线硬拦", "codex_network_error": "网络错误暂停",
    },
    "queue_notice": "Codex 正在回复中（{signals}），你的消息已排队准备递交，本轮不写 DS 上下文。可点「置顶」排到队首，或点「强制递交会话」立即顶入并派发独立新会话。",
    "trace_accept": "已接单，正在检查 Codex 状态并编译上下文",
    "trace_queued": "Codex 真工作中，消息进入排队，未写 DS 上下文",
    "trace_force": "用户显式强制递交：放行本次 DS 上下文写入与并发新会话派发",
    "trace_ds": "DS1214 判断：{decision}｜{reason}",
    "trace_policy": "授权判定：{level} / {action}{tail}",
    "trace_policy_hold_tail": "（决策为 {decision}，不派发）",
    "trace_hold": "Manager 判定暂不推进：{reason}",
    "trace_prepare": "准备派发 Codex（独立新会话）：{instruction}",
    "trace_dispatch": "Codex 派发完成（{mode}，exit={code}）：{instruction}",
    "dispatch_result": "Codex 已完成（{mode} 会话，exit={code}）：{output}",
    "llm_language": "中文",
    "init_done": "已完成 /init 基线构建：只读盘点 {files} 份本地文档与 git 历史，写入 {facts} 条结构化事实，新增 {nodes} 个初始节点（按阶段串联，均待你确认；当前节点已对齐至 {cur}，回滚点 {rollback}，未开互斥方向枝、未派发 Codex、未写 DS 上下文）。",
    "init_summary": "项目基线：{summary}",
    "init_nodes": "新增节点：{nodes}",
    "init_questions": "待你确认：{questions}",
    "init_no_nodes": "未新增节点：现有材料尚不足以判定新的基线阶段节点。",
    "init_idempotent": "方向树已完成过 /init 基线初始化（{ts}），现有 {nodes} 个关键节点、{facts} 条结构化事实，当前节点 {cur}。为保护不可变快照，默认不重复建树；如需重新盘点请用 /init --force。",
    "init_error": "已只读盘点 {files} 份项目文档与 git 历史（{names}），但 DS1214 初始化方案生成失败，未改写方向树：{error}。可重试 /init。",
}

EN = {
    "brand": "ManagerAgent Chat",
    "brand_sub": "You speak · Manager judges & acts · Steps visible",
    "nav_chat": "Chat", "nav_board": "Dashboard",
    "nav_tree": "Direction Tree", "nav_activity": "Activity",
    "low_resource": "Low-resource",
    "pane_chat_title": "Conversation with Manager",
    "pane_chat_sub": "Instructions · Replies · Execution steps",
    "hide_sys": "Hide system audits",
    "empty_dialog": "No messages yet. Give an instruction; Manager will judge and report each step.",
    "bottom": "↓ Back to bottom",
    "pane_side_title": "Governance & Queue",
    "pane_side_sub": "Current state · Queued messages",
    "queue_title": "Queued messages",
    "queue_empty": "No queued messages",
    "status_title": "Current governance state",
    "quick_title": "Quick commands",
    "pin": "Pin", "force_submit": "Force submit",
    "queue_label": "Queue #{n}", "reply_label": "Reply #{n}",
    "pinned_done": "Pinned — submits first when Codex is idle",
    "forced_done": "Force-submitted — injecting into session",
    "input_placeholder": "Enter a direction or command, press Enter to enqueue…",
    "send": "Send",
    "overrides_placeholder": "Optional override keys: branch:b_feature_x,autonomy:*.exploration",
    "composer_hint": "/override <direction> · /confirm <id> · /rollback <node> · /presence online|offline · /pause · /resume · /cycle",
    "role_you": "You", "role_manager": "Manager", "role_system": "System",
    "history_phase": "Historical backfill · queue IDs moved to source tags",
    "live_phase": "Live conversation",
    "steps_title": "Execution steps · {n}",
    "details": "Details", "raw_json": "Raw JSON",
    "pending_banner": "{n} pending reviews · Offline provisional branch or key-node direction conflict. Use /confirm <review_id> or /rollback <node_id>.",
    "codex_busy": "Codex model working",
    "codex_idle": "Codex idle ({n} resident)",
    "enqueue_failed": "Enqueue failed: ", "enqueue_error": "Enqueue error: ",
    "op_failed": "Action failed: ", "op_error": "Action error: ",
    "main_branch": "Mainline", "online": "Online", "offline": "Offline",
    "badge": {
        "direction_cmd": "Directive", "command": "Command", "message": "Message",
        "decision": "Decision", "ask": "Arbitration", "hold": "Hold", "reply": "Reply",
        "net_pause": "Net pause", "skip": "Skip", "system": "System",
        "queued": "Queued", "done": "Done", "err": "Error",
    },
    "origin": {
        "human_input": "Input box", "human_directive": "Absolute direction",
        "manager_reply": "Manager reply", "manager_online_reply": "Manager reply",
        "manager_queue_notice": "Queue notice", "manager_note": "Manager judgment",
        "system_audit": "System audit", "backfilled": "Backfilled",
    },
    "field": {
        "last_skip_reason": "Skip reason", "codex_running": "Codex process",
        "codex_model_working": "Model working", "paused_now": "Paused",
        "total_cycles": "Cycles", "total_advances": "Advances",
        "pending_human_reviews": "Pending reviews", "pending_questions": "Pending questions",
        "last_cycle_at": "Last cycle", "node": "Node", "branch": "Branch",
        "rollback_point": "Rollback", "key_node_count": "Key nodes",
        "active_branch_count": "Active branches", "presence": "Presence",
        "pending_reviews": "Pending reviews", "pending_messages": "Queue",
        "action": "Action", "autonomy": "Autonomy", "level": "Authorization",
    },
    "skip": {
        "codex_model_working": "Codex model working",
        "codex_model_working_before_dispatch": "Model busy before dispatch",
        "codex_running": "Codex resident (legacy)",
        "paused_codex_network_error": "Paused on network error",
        "human_pause": "Paused by human", "await_human": "Awaiting human review",
        "no_new_summary": "No new summary", "guard_redline": "Guard redline downgrade",
        "initialized": "Baseline initialized", "hold": "Hold",
        "a3_redline": "A3 redline blocked", "codex_network_error": "Network error pause",
    },
    "queue_notice": "Codex is responding ({signals}). Your message is queued for submission and no judge context is written this turn. Click Pin to prioritize it, or Force submit to inject immediately into an independent new session.",
    "trace_accept": "Accepted — checking Codex state and compiling context",
    "trace_queued": "Codex is genuinely working; message queued, no judge context written",
    "trace_force": "Human-authorized force submit: releasing judge context write and concurrent new-session dispatch",
    "trace_ds": "DS1214 judgment: {decision} | {reason}",
    "trace_policy": "Authorization: {level} / {action}{tail}",
    "trace_policy_hold_tail": " (decision={decision}, no dispatch)",
    "trace_hold": "Manager holds: {reason}",
    "trace_prepare": "Preparing Codex dispatch (independent new session): {instruction}",
    "trace_dispatch": "Codex dispatch complete ({mode}, exit={code}): {instruction}",
    "dispatch_result": "Codex finished ({mode} session, exit={code}): {output}",
    "llm_language": "English",
    "init_done": "/init baseline complete: read-only scan of {files} local docs and git history, wrote {facts} structured facts, added {nodes} initial nodes (chained by phase, pending your confirmation; current node aligned to {cur}, rollback {rollback}, no mutually exclusive branches, no Codex dispatch, no judge context written).",
    "init_summary": "Project baseline: {summary}",
    "init_nodes": "New nodes: {nodes}",
    "init_questions": "Pending your confirmation: {questions}",
    "init_no_nodes": "No new nodes: current material does not yet support a new baseline phase node.",
    "init_idempotent": "The direction tree was already initialized by /init ({ts}), with {nodes} key nodes and {facts} structured facts; current node {cur}. Existing immutable snapshots are protected; use /init --force to rescan.",
    "init_error": "Read-only scan of {files} docs and git history ({names}) succeeded, but DS1214 failed to produce a valid baseline plan; the direction tree was not modified: {error}. Retry /init.",
}


def lang_of(value):
    return "en" if str(value or "").lower().startswith("en") else "zh"


def t(lang, key, **kwargs):
    bundle = EN if lang_of(lang) == "en" else ZH
    val = bundle.get(key, ZH.get(key, key))
    if isinstance(val, str) and kwargs:
        try:
            return val.format(**kwargs)
        except Exception:
            return val
    return val


def dict_of(lang):
    """返回前端 JS 所需的扁平+嵌套词典。"""
    bundle = EN if lang_of(lang) == "en" else ZH
    return json_safe(bundle)


def json_safe(obj):
    import json
    return json.loads(json.dumps(obj, ensure_ascii=False))
