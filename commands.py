#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v5 · 在线输入消息处理（由短命 --drain-inbox 与 daemon 共用）。"""
import json

from dashboard_render import render_dashboard
from init_command import run_init
from online_turn import run_online_turn
from store import clip, now_iso


HELP = "命令：/init [--force] | /override <方向> | /handoff human|manager | /confirm <review_id> [branch] | /resolve <qid> [说明] | /rollback <node_id> | /presence online|offline | /pause | /resume | /tree | /status | /dashboard | /cycle | /help"


def apply_override(k, text, overrides=None):
    rec = k.human.post(text, kind="directive", authority="absolute", overrides=overrides or [])
    superseded = k.human.supersede_directives(overrides or [])
    scope = k.tree.branch_scope(k.project)
    rolled = None
    for key in overrides or []:
        if key.startswith("branch:") and key.split(":", 1)[1] == scope.get("current_branch"):
            rolled = k.tree.rollback_to(
                k.project, scope.get("rollback_point") or scope.get("current_node"),
                reason="human override " + rec["msg_id"],
            )
            break
    cp = k.ctx.load_checkpoint()
    cp.setdefault("human_directives", []).append(
        {"msg_id": rec["msg_id"], "text": text, "status": "active", "ts": rec["ts"], "overrides": overrides or []}
    )
    k.ctx.save_checkpoint(cp)
    k.progress.derive_dashboard(k.state())
    return {"ok": True, "record": rec, "superseded": superseded, "rolled_back": rolled}


def handle_message(k, rec, allow_cycle=True):
    raw = str(rec.get("text") or "").strip()
    if not raw.startswith("/"):
        res = run_online_turn(k, rec, force=bool(rec.get("force")))
        res["already_replied"] = True
        return res

    parts = raw.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    project = k.project

    if cmd == "/help":
        return {"ok": True, "text": HELP}
    if cmd == "/init":
        return run_init(k, rec, force=arg.lower() in ("--force", "-f", "force"))
    if cmd == "/override":
        if not arg:
            return {"ok": False, "text": "用法：/override <方向指令>（可选在表单 overrides 字段填覆盖键）"}
        res = apply_override(k, arg, rec.get("overrides") or [])
        msg = "绝对方向已生效：" + res["record"]["msg_id"]
        if res["rolled_back"]:
            msg += "；已回滚至 " + str(res["rolled_back"]["to_node"]) + "（未执行 git reset）"
        return {"ok": True, "text": msg, "detail": {"superseded": res["superseded"]}}
    if cmd == "/handoff":
        mode = "--human-handoff" if arg.lower() in ("human", "--human-handoff", "阻塞") else (
            "--manager-handoff" if arg.lower() in ("manager", "--manager-handoff", "自动") else "")
        if not mode:
            return {"ok": False, "text": "用法：/handoff human|manager"}
        st = k.state()
        st["handoff_mode"] = mode
        k.save_state(st)
        return {"ok": True, "text": "分支交接模式已设为 " + mode + ("（阻塞等待人裁决）" if mode == "--human-handoff" else "（保存快照后自动选定方向推进）")}
    if cmd == "/resolve":
        bits = arg.split(None, 1)
        qid = bits[0] if bits else ""
        note = bits[1] if len(bits) > 1 else "已由人处理"
        if not qid:
            return {"ok": False, "text": "用法：/resolve <qid> [说明]"}
        res = k.human.answer(qid, note)
        if "--manager-handoff" in note.lower():
            st = k.state()
            st["handoff_mode"] = "--manager-handoff"
            k.save_state(st)
        k.progress.derive_dashboard(k.state())
        return {"ok": bool(res.get("ok")),
                "text": ("已处理待裁决 " + qid + "：" + note) if res.get("ok") else ("处理失败：" + str(res.get("reason")))}
    if cmd == "/confirm":
        bits = arg.split(None, 1)
        rid = bits[0] if bits else ""
        chosen = bits[1].strip() if len(bits) > 1 else None
        if k.tree.pending_handoff_branches(project) and any(
                r.get("review_id") == rid for r in k.tree.pending_handoff_branches(project)):
            res = k.tree.confirm_handoff_review(rid, chosen_branch=chosen)
            if res.get("ok"):
                k.progress.derive_dashboard(k.state())
            return {"ok": bool(res.get("ok")),
                    "text": ("已冻结父快照并确认分支 " + str(res.get("chosen_branch")) +
                             " → " + str(res.get("node_id"))) if res.get("ok")
                    else ("裁决失败：" + str(res.get("reason")))}
        res = k.tree.resolve_review(rid, action="confirm")
        if res.get("ok"):
            k.progress.derive_dashboard(k.state())
        return {"ok": bool(res.get("ok")), "text": "已确认离线枝：" + rid if res.get("ok") else "裁决失败：" + str(res.get("reason"))}
    if cmd == "/rollback":
        res = k.tree.rollback_to(project, arg)
        if res.get("ok"):
            k.progress.derive_dashboard(k.state())
        return {"ok": bool(res.get("ok")),
                "text": ("已回滚治理视角至 " + arg + "（未执行 git reset）") if res.get("ok") else "回滚失败：" + str(res.get("reason"))}
    if cmd == "/presence":
        if arg not in ("online", "offline"):
            return {"ok": False, "text": "用法：/presence online|offline"}
        return {"ok": True, "text": "在线状态已设为 " + arg, "detail": k.human.set_presence(arg)}
    if cmd in ("/pause", "/resume"):
        st = k.state()
        st["human_pause"] = (cmd == "/pause")
        k.save_state(st)
        k.store.audit("human_pause_" + ("on" if st["human_pause"] else "off"), ds_context_written=False)
        return {"ok": True, "text": "已暂停" if st["human_pause"] else "已恢复"}
    if cmd == "/tree":
        ts = k.tree.get_tree_state(project)
        return {"ok": True, "text": f"当前节点 {ts['current_node']} / 枝 {ts['current_branch']} / 回滚点 {ts['rollback_point']} / 关键节点 {ts['key_node_count']} / 待裁决 {ts['pending_human_reviews']}"}
    if cmd == "/status":
        st = k.status()
        brief = {key: st.get(key) for key in ("last_skip_reason", "total_cycles", "total_advances",
                                              "paused_now", "codex_running", "pending_human_reviews")}
        return {"ok": True, "text": json.dumps(brief, ensure_ascii=False)}
    if cmd == "/dashboard":
        dash = k.progress.derive_dashboard(k.state())
        out = render_dashboard(k.store, inbox=k.inbox)
        return {"ok": True, "text": "静态看板已重绘：" + out["html_path"] + "（关键节点 " + str(dash["projects"][0]["key_node_count"]) + "）"}
    if cmd == "/cycle":
        if not allow_cycle:
            return {"ok": False, "text": "daemon 内不递归触发 /cycle"}
        res = k.cycle()
        return {"ok": True, "text": "周期结果：" + json.dumps(res, ensure_ascii=False)[:600]}
    k.human.post(raw, kind="message")
    return {"ok": True, "text": "未识别命令，已按普通留言写入：" + cmd + "；" + HELP}
