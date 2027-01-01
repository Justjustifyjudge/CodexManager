#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v6 · CLI 入口（方向树治理 + 静态看板 + 唤醒式输入队列 + 人机会话时间线）。"""
import argparse
import json
import os
import signal
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import kernel as kernel_module
from kernel import ManagerKernel, codex_running
from store import clip, now_iso, try_lock, short_lock
from commands import apply_override


def dump(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def with_dashboard(k, res):
    try:
        k.render_dashboard()
    except Exception as e:
        k.store.audit("dashboard_render_error", error=str(e)[:300], ds_context_written=False)
    return res


def main():
    global STOP_REQUESTED
    ap = argparse.ArgumentParser(description="ManagerAgent v6")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只做观测/编译/判定，不派发、不写上下文、不切枝")
    ap.add_argument("--input-box", action="store_true", help="仅启动轻量在线输入框（不加载内核、不绘制看板）")
    ap.add_argument("--drain-inbox", action="store_true", help="短命唤醒：按 seq 消费输入消息队列并重绘看板")
    ap.add_argument("--drain-interventions", action="store_true", help="短命唤醒：消费人对具体 Codex 会话的直接介入队列")
    ap.add_argument("--force-seq", type=int, default=None, help="配合 --drain-inbox：仅强制消费指定 seq（需 force=True）")
    ap.add_argument("--render-dashboard", action="store_true", help="Manager 绘制静态 dashboard.html")
    ap.add_argument("--backfill-conversation", action="store_true", help="把既有队列/人机/审计记录回填到会话时间线")
    ap.add_argument("--migrate-conversation", action="store_true", help="剥离历史正文中的 [N] 前缀并补全来源字段")
    ap.add_argument("--align-tree", action="store_true", help="把既有基线节点按阶段串联并对齐当前节点（不改不可变快照）")
    ap.add_argument("--conversation", action="store_true", help="查看人机会话时间线")
    ap.add_argument("--conversation-limit", type=int, default=40)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--init", action="store_true", help="仅建立会话偏移量基线")
    # 人机通道
    ap.add_argument("--say", type=str)
    ap.add_argument("--handoff", choices=["human", "manager"], default=None,
                    help="设置分支交接模式：human=--human-handoff 阻塞等待，manager=--manager-handoff 快照后自动推进")
    ap.add_argument("--override", type=str)
    ap.add_argument("--overrides", type=str, default="", help="逗号分隔覆盖键")
    ap.add_argument("--ask", type=str)
    ap.add_argument("--inbox", action="store_true")
    ap.add_argument("--approve", type=str, help="qid")
    ap.add_argument("--reject", type=str, help="qid")
    ap.add_argument("--presence", choices=["online", "offline"])
    ap.add_argument("--pause", action="store_true")
    ap.add_argument("--resume", action="store_true")
    # 方向树
    ap.add_argument("--tree", action="store_true")
    ap.add_argument("--branch-info", type=str)
    ap.add_argument("--confirm-branch", type=str)
    ap.add_argument("--rollback-to", type=str)
    # 可视化与规划
    ap.add_argument("--dashboard", action="store_true")
    ap.add_argument("--progress", type=str)
    ap.add_argument("--innovation", action="store_true")
    ap.add_argument("--profile", action="store_true")
    ap.add_argument("--plan-add", type=str, help="JSON 字符串或 JSON 文件路径")
    ap.add_argument("--plan-state", type=str, help="plan_id=state")
    ap.add_argument("--plan-primary", type=str)
    # 上下文与可观测性
    ap.add_argument("--compact", action="store_true")
    ap.add_argument("--level", choices=["auto", "l0", "l1", "l2"], default="auto")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--rollback", action="store_true", help="回滚最近一次 compact checkpoint")
    ap.add_argument("--archive", type=str)
    ap.add_argument("--inspect", action="store_true")
    ap.add_argument("--budget", action="store_true")
    ap.add_argument("--doctor", action="store_true")
    args = ap.parse_args()

    # 轻量输入框：不构造 ManagerKernel，不触碰内核状态
    if args.input_box:
        from input_server import main as input_main
        return input_main()

    k = ManagerKernel()
    project = k.project

    if args.backfill_conversation:
        return dump(k.convo.backfill(force=False))
    if args.migrate_conversation:
        return dump(k.convo.migrate_origin_prefix())
    if args.align_tree:
        res = k.tree.align_existing_linear(project)
        k.progress.derive_dashboard(k.state())
        return dump(res)
    if args.conversation:
        return dump(k.convo.all()[-args.conversation_limit:])
    if args.status:
        return dump(k.status())
    if args.stop:
        return k.stop_daemon()
    if args.init:
        st = k.state()
        sessions = Path(k.cfg["codex"]["sessions_dir"])
        for p in sessions.glob("**/*.jsonl"):
            st["file_offsets"][str(p)] = p.stat().st_size
        st["initialized"] = True
        k.save_state(st)
        k.store.audit("initialized", files=len(st["file_offsets"]), ds_context_written=False)
        return dump({"initialized": True, "files": len(st["file_offsets"])})
    if args.say:
        return dump(k.human.post(args.say, kind="message"))
    if args.override:
        ov = [x.strip() for x in args.overrides.split(",") if x.strip()]
        return dump(with_dashboard(k, apply_override(k, args.override, ov)))
    if args.ask:
        return dump(k.human.ask(args.ask))
    if args.inbox:
        return dump({"pending_questions": k.human.pending_questions(),
                     "pending_reviews": k.tree.pending_reviews(project),
                     "recent_dialog": k.store.read_jsonl(k.human.dialog_path, limit=20)})
    if args.approve:
        return dump(k.human.answer(args.approve, "approved", authority="human"))
    if args.reject:
        return dump(k.human.answer(args.reject, "rejected", authority="human"))
    if args.presence:
        return dump(k.human.set_presence(args.presence))
    if args.pause:
        st = k.state()
        st["human_pause"] = True
        k.save_state(st)
        k.store.audit("human_pause_on", ds_context_written=False)
        return dump({"human_pause": True})
    if args.resume:
        st = k.state()
        st["human_pause"] = False
        k.save_state(st)
        k.store.audit("human_pause_off", ds_context_written=False)
        return dump({"human_pause": False})
    if args.tree:
        return dump(k.tree.get_tree_state(project))
    if args.branch_info:
        return dump({"scope": k.tree.branch_scope(project),
                     "snapshot": k.tree.load_snapshot(project, args.branch_info)})
    if args.confirm_branch:
        return dump(with_dashboard(k, k.tree.resolve_review(args.confirm_branch, action="confirm")))
    if args.rollback_to:
        return dump(with_dashboard(k, k.tree.rollback_to(project, args.rollback_to)))
    if args.dashboard:
        return dump(k.render_dashboard())
    if args.progress:
        return dump(k.plans.dashboard(args.progress))
    if args.innovation:
        return dump(k.progress.innovation_space())
    if args.profile:
        return dump(k.cfg.get("execution_profile", {}))
    if args.plan_add:
        raw = args.plan_add
        p = Path(raw)
        obj = json.loads(p.read_text(encoding="utf-8")) if p.exists() else json.loads(raw)
        return dump(with_dashboard(k, k.plans.add_plan(obj, authority="human")))
    if args.plan_state:
        pid, state = args.plan_state.split("=", 1)
        return dump(with_dashboard(k, k.plans.set_state(pid, state)))
    if args.plan_primary:
        return dump(with_dashboard(k, k.plans.set_primary(args.plan_primary, authority="human")))
    if args.compact:
        return dump(k.ctx.compact(args.level, force=args.force,
                                  tree_state=k.tree.get_tree_state(project)))
    if args.rollback:
        return dump(k.ctx.rollback_compact(args.archive))
    if args.inspect:
        return dump({"status": k.status(), "plans": k.plans.dashboard(),
                     "checkpoint": k.ctx.load_checkpoint(), "budget": k.ctx.segment_limits(),
                     "audit_tail": k.store.read_jsonl(k.store.path("audit.jsonl"), limit=10)})
    if args.budget:
        return dump({"api_budget": k.ctx.api_budget, "segments": k.ctx.segment_limits(),
                     "state": k.store.load_json(k.store.path("context", "budget_state.json"), {})})
    if args.doctor:
        running, procs = codex_running()
        return dump({
            "python": sys.version.split()[0], "base": str(k.base),
            "config_api_key_set": bool(k.cfg["ds1214"].get("api_key")),
            "proxy": k.resolve_proxy(), "codex_running": running, "codex_procs": procs,
            "tree_nodes": len(k.tree.get_tree_state(project)["nodes"]),
            "pending_reviews": len(k.tree.pending_reviews(project)),
            "pending_questions": len(k.human.pending_questions()),
            "ui_token_file": str(BASE / "ui_token.txt"),
        })

    def handle_sig(_s, _f):
        kernel_module.STOP_REQUESTED = True
    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    if args.daemon:
        # 启动时按 PID 防重复，空闲不持有任何锁，便于在线输入短命唤醒
        if k.pid_path.exists():
            try:
                old_pid = int(k.pid_path.read_text().strip())
                os.kill(old_pid, 0)
                print("ManagerAgent daemon 已在运行 PID=", old_pid, flush=True)
                return 0
            except Exception:
                pass
        k.pid_path.write_text(str(os.getpid()) + "\n", encoding="utf-8")
        try:
            k.render_dashboard()
            k.run_daemon(dry_run=args.dry_run)
        finally:
            if k.pid_path.exists():
                try:
                    if int(k.pid_path.read_text().strip()) == os.getpid():
                        k.pid_path.unlink()
                except Exception:
                    pass
        return 0

    with short_lock(k.lock_path, timeout=60):
        if args.render_dashboard:
            return dump(k.render_dashboard())
        if args.drain_inbox:
            res = k.drain_inbox(allow_cycle=True, force_seq=args.force_seq)
            out = k.render_dashboard()
            return dump({"drain": res, "dashboard_html": out["html"]["html_path"]})
        if args.drain_interventions:
            from action_trace import ActionTrace
            from i18n import t as tr
            trace = ActionTrace(k.store)

            def handle_intervention(rec):
                seq = int(rec["seq"])
                sid = str(rec["session_id"])
                lang = rec.get("lang") or "zh"
                tid = "iv_" + now_iso().replace(":", "").replace("+", "_") + "_" + str(seq)
                trace.add(tid, seq, "human_intervene",
                          ("人对会话 " + sid[:8] + " 直接介入：" + clip(rec["text"], 300)),
                          result={"session_id": sid, "text": rec["text"]}, ds_context_written=False)
                res = k.intervene_codex_session(sid, rec["text"])
                body = res.get("last_message") or res.get("tail") or res.get("error") or ""
                if res.get("a3_block"):
                    msg = tr(lang, "intervene_blocked", reason=str(res.get("error") or ""))
                elif res.get("error"):
                    msg = tr(lang, "intervene_failed", error=str(res.get("error") or ""))
                else:
                    msg = tr(lang, "intervene_done", sid=sid[:8], code=str(res.get("codex_exit"))) + "\n\n" + body
                trace.add(tid, seq, "human_intervene_result",
                          tr(lang, "intervene_trace", sid=sid[:8], code=str(res.get("codex_exit"))),
                          result={"session_id": sid, "codex_exit": res.get("codex_exit"),
                                  "output_file": res.get("output_file")},
                          ok=bool(res.get("ok")), ds_context_written=False)
                k.progress.record("human_intervene", session_id=sid,
                                  codex_exit=res.get("codex_exit"))
                k.progress.derive_dashboard(k.state(), k.guard_watch())
                return {"ok": bool(res.get("ok")), "text": msg, "turn_id": tid,
                        "codex_exit": res.get("codex_exit"), "already_replied": False}

            return dump(k.inbox.drain_interventions(handle_intervention))
        k.render_dashboard()
        res = k.cycle(dry_run=args.dry_run)
        dump(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
