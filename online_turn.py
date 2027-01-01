#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v10 · 在线对话执行链路（B：即时 DS1214 判断 + 可见执行步骤）。

规则：
  - 常驻在线 Codex 不算工作；只有 probe_codex_activity().busy 才视为真工作。
  - 真工作且未强制：不写 DS 上下文、不并发派发，Manager 即时回复「正在排队准备递交」，
    消息留队为 queued_busy，可置顶或强制递交。
  - 显式强制递交（force=True）：人工授权的例外，允许本次写 DS 上下文并立即并发派发
    独立新 Codex 会话；绝不 kill、不触碰现有 Codex 进程，A3 红线依旧硬拦。
"""
import json
from pathlib import Path

from action_trace import ActionTrace
from codex_activity import probe_codex_activity
from context_manager import SYSTEM_PROMPT
from i18n import lang_of, t as tr
from store import clip, now_iso

ONLINE_PROMPT = """当前时间：{now}
当前项目：{project}；当前枝：{branch}；回滚点：{rollback_point}；人在线：{human_online}
方向陈述：{direction_statement}

用户刚刚向你发出一条直接指令：
{user_text}

Codex 模型工作状态：{codex_busy}（信号：{codex_signals}）
用户是否显式强制递交会话：{force}
回复语言：{language}（reply 与 reason 必须使用该语言）

请以严格 JSON 输出你的回复与决策，不要 Markdown 代码块、不要额外解释：
{{"reply":"给用户的中文自然语言回复：先说明你理解了什么、基于当前状态准备做什么或为什么暂不执行，2-4 句","decision":"advance|hold|ask_human","reason":"中文简短理由","next_instruction":"给 Codex 的一条范围受限的可执行指令；hold/ask_human 时为空字符串","confidence":0.8,"estimated_minutes":30,"reversible":true,"key_node":false,"key_reasons":[],"alternatives":[],"selected_branch":null,"exploration":false,"loop_guard":false,"redline":false}}

规则：
- 这是人与 Manager 的直接对话；reply 必须正面回应这句话，不得只回「已记录」或「已写入通道」。
- reply 给出完整内容，保留表格、列表、公式与原始符号；用完整分段表达长内容，避免省略号、「已截断」或「略」等占位。
- 若用户要求的是治理动作（更新看板、更新方向树、查询进度），优先 hold 并在 reply 中给出明确结论或需确认的方案；涉及开枝/回滚等结构性变更须走 ask_human 让人裁决。
- 只有用户明确要求派发 Codex 执行具体任务、且给出可验收目标时才用 advance；next_instruction 须自带路径/目标/验收标准。
- 若指令涉及删除数据、rm -rf、git reset --hard、kill、改密钥、对外发布，设 redline=true。"""


def _extract_reply(raw_text, fallback):
    try:
        s = str(raw_text or "").strip()
        a, b = s.find("{"), s.rfind("}")
        if a >= 0 and b > a:
            obj = json.loads(s[a:b + 1])
            rep = str(obj.get("reply") or "").strip()
            if rep:
                return clip(rep, 100000)
    except Exception:
        pass
    return fallback


def _trace_tool(k, trace, turn_id, seq, name, args, lang="zh"):
    verb = "读取 " if lang_of(lang) == "zh" else "read "
    try:
        out = k.tools.call(name, **args)
        trace.add(turn_id, seq, "tool", verb + name, tool=name, args=args,
                  result=clip(json.dumps(out, ensure_ascii=False, default=str), 600), ok=True)
        return out
    except Exception as e:
        trace.add(turn_id, seq, "tool", verb + name + (" 失败" if lang_of(lang) == "zh" else " failed"),
                  tool=name, args=args, result=str(e)[:300], ok=False)
        return {}


def run_online_turn(k, rec, force=False):
    """执行一次在线对话 turn；返回 handler 结果（含 queue 标记时不结束队列消息）。"""
    seq = int(rec["seq"])
    text = str(rec.get("text") or "").strip()
    lang = lang_of(rec.get("lang"))
    turn_id = str(rec.get("turn_id") or ("t_" + now_iso().replace(":", "").replace("+", "_") + "_" + str(seq)))
    trace = ActionTrace(k.store)
    state = k.state()
    act = probe_codex_activity(k.cfg, state)
    state["codex_activity"] = {key: act[key] for key in ("busy", "reasons", "resident_process_count")}
    busy = bool(act["busy"])
    trace.add(turn_id, seq, "accept", tr(lang, "trace_accept"),
              detail={"busy": busy, "reasons": act["reasons"], "force": bool(force)})

    if busy and not force:
        signals = "、".join(act["reasons"]) if lang == "zh" else ", ".join(act["reasons"])
        signals = signals or ("模型工作中" if lang == "zh" else "model working")
        reply = tr(lang, "queue_notice", signals=signals)
        trace.add(turn_id, seq, "queued", tr(lang, "trace_queued"),
                  detail={"busy": busy, "reasons": act["reasons"]})
        k.convo.append("manager", "manager_queued", reply,
                       {"seq": seq, "turn_id": turn_id, "queued": True},
                       origin="manager_queue_notice", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        k.store.audit("online_queued_busy", seq=seq, turn_id=turn_id,
                      reasons=act["reasons"], ds_context_written=False)
        return {"ok": True, "queue": "queued_busy", "text": reply, "turn_id": turn_id}

    if busy and force:
        trace.add(turn_id, seq, "force_override", tr(lang, "trace_force"),
                  detail={"reasons": act["reasons"], "user_authorized": True, "no_kill": True})
        k.store.audit("force_dispatch_override", seq=seq, turn_id=turn_id,
                      reasons=act["reasons"], user_authorized=True,
                      ds_context_written=False, no_kill=True)

    scope = k.tree.branch_scope(k.project)
    eff = k.human.effective_direction(scope, k.ctx.load_checkpoint())
    guard = k.guard_watch()
    obs = {}
    for name, args in (("get_direction_tree", {}), ("get_pending_reviews", {}), ("get_context_report", {})):
        obs[name] = _trace_tool(k, trace, turn_id, seq, name, args, lang)
    bundle = {
        "checkpoint": k.ctx.load_checkpoint(),
        "tree_state": obs.get("get_direction_tree") or k.tree.get_tree_state(k.project),
        "recent_turns": k.ctx.load_recent().get("turns", []),
        "cycle_digest": clip(state.get("last_summary") or "", 4000),
    }
    view = k.ctx.compile_view(bundle)
    prompt = ONLINE_PROMPT.format(
        now=now_iso(), project=k.project,
        branch=scope.get("current_branch"), rollback_point=scope.get("rollback_point"),
        human_online=eff.get("human_online"), direction_statement=scope.get("direction_statement"),
        user_text=clip(text, 2000),
        codex_busy=(("是（" if lang == "zh" else "yes (") + "、".join(act["reasons"]) +
                    ("）" if lang == "zh" else ")")) if busy else ("否" if lang == "zh" else "no"),
        codex_signals="、".join(act["reasons"]) or ("无" if lang == "zh" else "none"),
        force=("是" if force else "否") if lang == "zh" else ("yes" if force else "no"),
        language=tr(lang, "llm_language"),
    )
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": view["messages"][1]["content"] + "\n\n" + prompt}]
    try:
        raw = k.call_ds1214(messages)
        decision = k.parse_decision(raw)
        reply = _extract_reply(raw, "")
        trace.add(turn_id, seq, "ds1214", tr(lang, "trace_ds", decision=decision["decision"], reason=decision["reason"]),
                  result={"decision": decision["decision"], "reason": decision["reason"],
                          "next_instruction": decision["next_instruction"]},
                  detail={"confidence": decision["confidence"], "force": bool(force)})
    except Exception as e:
        state["last_error"] = str(e)[:500]
        k.save_state(state)
        k.store.audit("online_ds1214_error", seq=seq, turn_id=turn_id, error=str(e)[:500],
                      ds_context_written=False)
        reply = "DS1214 本轮判断失败，未执行任何动作：" + clip(str(e), 200)
        trace.add(turn_id, seq, "ds1214_error", reply, ok=False)
        k.convo.append("manager", "manager_reply", reply, {"seq": seq, "turn_id": turn_id},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        return {"ok": False, "text": reply, "turn_id": turn_id}

    auth = k.policy.evaluate(decision, eff, tree=k.tree, project=k.project, guard=guard)
    k.store.audit("online_policy_decision", seq=seq, turn_id=turn_id,
                  level=auth["level"], action=auth["action"], decision=decision["decision"],
                  force=bool(force), ds_context_written=False)
    tail = ""
    if decision["decision"] != "advance" and auth["action"] not in ("ask_human", "offline_branch"):
        tail = tr(lang, "trace_policy_hold_tail", decision=decision["decision"])
    policy_note = tr(lang, "trace_policy", level=str(auth["level"]), action=str(auth["action"]), tail=tail)
    trace.add(turn_id, seq, "policy", policy_note,
              result={"level": auth["level"], "action": auth["action"]})

    if auth["level"] == "A3":
        msg = "A3 红线硬拦：" + auth["reason"]
        state["last_skip_reason"] = "a3_redline"
        k.save_state(state)
        trace.add(turn_id, seq, "a3_block", msg, ok=False)
        k.convo.append("manager", "manager_reply", reply or msg, {"seq": seq, "turn_id": turn_id, "blocked": True},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        return {"ok": True, "text": reply or msg, "turn_id": turn_id, "a3_block": True}

    handoff_mode = str(rec.get("handoff") or decision.get("handoff") or state.get("handoff_mode")
                       or (k.cfg.get("autonomy") or {}).get("handoff_mode")
                       or "--human-handoff")
    if handoff_mode not in ("--human-handoff", "--manager-handoff"):
        handoff_mode = "--human-handoff"
    state["handoff_mode"] = handoff_mode

    if auth["action"] in ("ask_human", "offline_branch") and decision.get("alternatives"):
        tx = k.tree.open_handoff_branch(
            k.project, decision["reason"], decision["alternatives"],
            handoff=handoff_mode, selected_branch=auth.get("selected_branch") or decision.get("selected_branch"),
            context=decision["reason"],
        )
        if tx.get("ok"):
            state["last_skip_reason"] = "await_human" if tx.get("blocked") else None
            k.save_state(state)
            k.progress.record("handoff_branch", **{key: val for key, val in tx.items()
                                                   if key not in ("branches", "alternatives")})
            k.progress.derive_dashboard(state, guard)
            trace.add(turn_id, seq, "handoff_branch",
                      ("冻结父快照并阻塞等待人裁决：" + str(tx.get("review_id"))) if tx.get("blocked")
                      else ("冻结父快照并自动选定方向：" + str(tx.get("selected_branch"))),
                      result={key: val for key, val in tx.items() if key != "branches"})
            msg = reply or (("已冻结父快照（" + str((tx.get("parent_snapshot") or {}).get("node_id")) +
                             "），分支阻塞等待你的裁决：" + str(tx.get("review_id"))) if tx.get("blocked")
                            else ("已冻结父快照并自动推进至 " + str(tx.get("node_id")) +
                                  "，选定方向 " + str(tx.get("selected_branch"))))
            k.convo.append("manager", "manager_reply", msg,
                           {"seq": seq, "turn_id": turn_id, "transaction": tx, "handoff": handoff_mode},
                           origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                           turn_id=turn_id, backfilled=False)
            return {"ok": True, "text": msg, "turn_id": turn_id, "transaction": tx,
                    "handoff": handoff_mode, "blocked": bool(tx.get("blocked"))}

    if auth["action"] == "ask_human":
        q = k.human.ask(decision["reason"] or "关键节点方向分歧，请裁决 A/B 方向或回滚",
                        alternatives=decision["alternatives"], context=decision["reason"])
        state["last_skip_reason"] = "await_human"
        k.save_state(state)
        k.progress.derive_dashboard(state, guard)
        trace.add(turn_id, seq, "ask_human", "生成待裁决提案：" + q["qid"],
                  result={"qid": q["qid"], "alternatives": decision["alternatives"]})
        msg = reply or ("关键节点方向分歧，请裁决：" + decision["reason"])
        k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": turn_id, "qid": q["qid"]},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        return {"ok": True, "text": msg, "turn_id": turn_id, "qid": q["qid"]}

    if auth["action"] == "offline_branch":
        tx = k.tree.open_branch_transaction(
            k.project, decision["reason"], decision["alternatives"],
            auth.get("selected_branch"), decision_owner="manager_online",
            key_reasons=decision["key_reasons"] or decision["reason"],
        )
        k.progress.record("offline_branch", **{key: val for key, val in tx.items() if key != "branches"})
        k.progress.derive_dashboard(state, guard)
        trace.add(turn_id, seq, "offline_branch", "冻结父快照并开枝：" + str(tx.get("branch_id")),
                  result={key: val for key, val in tx.items() if key != "branches"})
        msg = reply or ("已冻结父快照并开枝（待裁决）：" + str(tx.get("branch_id")) + "：" + decision["reason"])
        k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": turn_id, "transaction": tx},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        return {"ok": True, "text": msg, "turn_id": turn_id, "transaction": tx}

    if decision["decision"] != "advance":
        state["last_skip_reason"] = "hold"
        k.save_state(state)
        k.progress.derive_dashboard(state, guard)
        msg = reply or ("暂不推进：" + decision["reason"])
        trace.add(turn_id, seq, "hold", tr(lang, "trace_hold", reason=decision["reason"]))
        k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": turn_id},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        return {"ok": True, "text": msg, "turn_id": turn_id, "action": "hold"}

    # advance：在线派发始终使用独立新会话，避免与正在工作的 Codex 争用 resume session
    instruction = decision["next_instruction"]
    trace.add(turn_id, seq, "codex_dispatch_prepare", tr(lang, "trace_prepare", instruction=instruction),
              result={"mode": "new", "force": bool(force), "busy": busy})
    result = k.dispatch_to_codex(instruction, [], force_new=True)
    k.store.append_jsonl(k.ledger_path, {"ts": now_iso(), "event": "online_dispatch_result",
                                          "turn_id": turn_id, "inbox_seq": seq,
                                          "force": bool(force), **result})
    if result.get("network_error"):
        k.enter_network_pause(state, "online_dispatch/" + str(result["mode"]) + ": " + result["network_error"])
        msg = "派发 Codex 遇网络错误，暂停至下一 3h 节点；期间不写 DS 上下文：" + result["network_error"]
        trace.add(turn_id, seq, "codex_dispatch_error", msg, ok=False, result=result)
        k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": turn_id},
                       origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                       turn_id=turn_id, backfilled=False)
        return {"ok": False, "text": msg, "turn_id": turn_id}

    # 仅在确实推进且无网络错误后写 DS 上下文（强制递交为人工授权例外）
    k.ctx.append_raw({
        "ts": now_iso(), "decision": "advance", "autonomy": auth["level"],
        "source": "force_online" if force else "online",
        "turn_id": turn_id, "branch_id": scope.get("current_branch"),
        "reason": decision["reason"], "instruction": clip(instruction, 6000),
        "codex_exit": result.get("codex_exit"),
    }, digest={"ts": now_iso(), "summary": clip(reply or decision["reason"], 16000)})
    k.ctx.append_turn({
        "ts": now_iso(), "summary": clip(reply or decision["reason"], 12000),
        "decision": "advance", "reason": decision["reason"],
        "instruction": clip(instruction, 6000), "codex_exit": result.get("codex_exit"),
        "codex_mode": result.get("mode"), "branch_id": scope.get("current_branch"),
        "autonomy": auth["level"], "source": "force_online" if force else "online",
    })
    cp = k.ctx.load_checkpoint()
    cp["current_branch"] = scope.get("current_branch")
    cp["rollback_point"] = scope.get("rollback_point")
    k.ctx.save_checkpoint(cp)
    state["total_advances"] = int(state.get("total_advances", 0)) + 1
    state["last_action_at"] = now_iso()
    state["last_skip_reason"] = None
    k.save_state(state)
    k.progress.record("advanced", autonomy=auth["level"],
                      branch_id=scope.get("current_branch"), codex_exit=result.get("codex_exit"))
    k.progress.derive_dashboard(state, guard)
    k.store.audit("force_online_advanced" if force else "online_advanced",
                  ds_context_written=True, seq=seq, turn_id=turn_id,
                  autonomy=auth["level"], codex_exit=result.get("codex_exit"),
                  instruction=clip(instruction, 300))
    trace.add(turn_id, seq, "codex_dispatch", tr(lang, "trace_dispatch",
              mode=result.get("mode", "new"), code=str(result.get("codex_exit")),
              instruction=instruction),
              result={"mode": result.get("mode"), "codex_exit": result.get("codex_exit"),
                      "output_file": result.get("output_file"),
                      "session_id": result.get("session_id")},
              ds_context_written=True)

    tail = str(result.get("tail") or "").strip()
    marker = "[codex last message]"
    if marker in tail:
        tail = tail.split(marker, 1)[1].strip()
    out_file = str(result.get("output_file") or "")
    if out_file.endswith(".result.txt"):
        last_msg = Path(out_file[:-len(".result.txt")] + ".last_message.txt")
        if last_msg.exists():
            tail = last_msg.read_text(encoding="utf-8", errors="replace").strip()
    output_preview = clip(" ".join(tail.split()), 20000) or ("-" if lang == "zh" else "none")
    result_line = tr(lang, "dispatch_result", mode=str(result.get("mode") or "new"),
                     code=str(result.get("codex_exit")), output=output_preview)
    msg = reply or ("已派发 Codex（" + str(result.get("mode")) + "，exit=" +
                    str(result.get("codex_exit")) + "）：" + clip(instruction, 300) +
                    "｜理由：" + decision["reason"])
    msg = msg + "\n\n" + result_line
    k.convo.append("manager", "manager_reply", msg, {"seq": seq, "turn_id": turn_id,
                                                     "codex_exit": result.get("codex_exit"),
                                                     "force": bool(force)},
                   origin="manager_online_reply", inbox_seq=seq, reply_to=seq,
                   turn_id=turn_id, backfilled=False)
    return {"ok": True, "text": msg, "turn_id": turn_id, "action": "advanced",
            "codex_exit": result.get("codex_exit")}
