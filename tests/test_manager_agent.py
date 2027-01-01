#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 隔离回归测试：覆盖 I0-I14 与既有 guardian 保护规则。"""
import http.client
import json
import os
import sys
import tempfile
import threading
import urllib.parse
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import kernel as kernel_module
import online_turn as online_turn_module
from kernel import ManagerKernel
from inbox import MessageQueue
from dashboard_render import render_dashboard
from input_server import make_handler
from http.server import HTTPServer


ALTS = [
    {"branch_id": "b_a_alpha", "direction_statement": "方向方案一",
     "direction_layer": "narrative", "mutually_exclusive": True,
     "acceptance_criteria": ["统一评测口径", "完成方案 A 验收"], "score": 0.82},
    {"branch_id": "b_b_beta", "direction_statement": "方案 B 叙事",
     "direction_layer": "narrative", "mutually_exclusive": True,
     "acceptance_criteria": ["完成方案 B 实现", "完成消融"], "score": 0.71},
]


def base_decision(**over):
    d = {
        "decision": "advance", "reason": "上一步已完成，继续下一步",
        "next_instruction": "在 ./workspace 运行评测并保存结果到 work/eval.json",
        "confidence": 0.85, "estimated_minutes": 20, "reversible": True,
        "key_node": False, "key_reasons": [], "alternatives": [],
        "selected_branch": None, "exploration": False, "loop_guard": False, "redline": False,
    }
    d.update(over)
    return d


class TestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("repo v1\n", encoding="utf-8")
        (self.repo / "paper").mkdir()
        (self.repo / "paper" / "main.tex").write_text("paper v1\n", encoding="utf-8")
        self.sessions = self.base / "sessions"
        self.sessions.mkdir()
        self.session_file = self.sessions / "rollout-001.jsonl"
        self.session_file.write_text("", encoding="utf-8")
        self.cfg = {
            "project": "DemoProject",
            "interval_hours": 3,
            "direction_tree": {"repo_root": str(self.repo), "doc_root": str(self.repo / "paper"),
                               "max_active_branches": 2, "max_key_nodes_per_project": 12},
            "execution_profile": {"cwd": str(self.repo), "frequent_switch_disabled": True},
            "codex": {"sessions_dir": str(self.sessions), "cwd": str(self.repo)},
            "tools": {"project_roots": [str(self.repo)]},
            "autonomy": {"human_reply_timeout_minutes": 180, "offline_provisional_autonomy": True},
            "context": {"api_budget_chars": 32000, "compact_every_advances": 10},
        }
        self.k = ManagerKernel(base=self.base, cfg=self.cfg)
        self.k.store.verbose = False
        # 初始化偏移量基线
        st = self.k.state()
        st["file_offsets"] = {str(self.session_file): 0}
        st["initialized"] = True
        self.k.save_state(st)
        self.orig_codex_running = kernel_module.codex_running
        self.codex_running_flag = False
        kernel_module.codex_running = lambda exclude_pids=None: (self.codex_running_flag, [])
        self.orig_probe = kernel_module.probe_codex_activity
        self.orig_online_probe = online_turn_module.probe_codex_activity
        self.codex_busy_flag = False
        fake_probe = lambda cfg=None, state=None: {
            "busy": self.codex_busy_flag,
            "reasons": ["open_model_turn"] if self.codex_busy_flag else [],
            "open_turns": [], "recent_writes": [], "active_exec": [], "tool_children": [],
            "idle_processes": [{"pid": 424242}] if self.codex_running_flag else [],
            "resident_process_count": 1 if self.codex_running_flag else 0,
            "active_window_sec": 180,
            "checked_at": "2026-12-30T00:00:00+08:00",
        }
        kernel_module.probe_codex_activity = fake_probe
        online_turn_module.probe_codex_activity = fake_probe
        self.decision = base_decision()
        self.k.call_ds1214 = lambda messages: json.dumps(self.decision, ensure_ascii=False)
        self.dispatch_calls = []
        self.dispatch_flags = []
        self.dispatch_result = {"mode": "new", "codex_exit": 0, "network_error": None}
        self.k.dispatch_to_codex = self._fake_dispatch

    def _fake_dispatch(self, instruction, digests, force_new=False):
        self.dispatch_calls.append(instruction)
        self.dispatch_flags.append(force_new)
        return dict(self.dispatch_result)

    def tearDown(self):
        kernel_module.codex_running = self.orig_codex_running
        kernel_module.probe_codex_activity = self.orig_probe
        online_turn_module.probe_codex_activity = self.orig_online_probe
        self.tmp.cleanup()

    def append_session(self, content, error=False):
        if error:
            rec = {"type": "event_msg", "payload": {"type": "error", "message": content}}
        else:
            rec = {"type": "event_msg", "payload": {"type": "task_complete",
                                                    "last_agent_message": content}}
        with self.session_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def context_written(self):
        return self.k.ctx.checkpoint_path.exists() and len(self.k.ctx.load_recent().get("turns", [])) > 0


class TestGuardInvariants(TestBase):
    def test_I5_I6_network_error_pause_no_context(self):
        self.append_session("error sending request for url https://auth.openai.com/oauth/token", error=True)
        res = self.k.cycle()
        self.assertEqual(res["skipped"], "network_error_pause")
        self.assertFalse(self.context_written())
        st = self.k.state()
        self.assertTrue(st["paused_until"])
        self.assertEqual(st["last_skip_reason"], "codex_network_error")
        # 暂停窗口内再次运行：完全跳过，不写上下文
        self.append_session("更进一步的摘要")
        res2 = self.k.cycle()
        self.assertEqual(res2["skipped"], "paused")
        self.assertFalse(self.context_written())

    def test_I0_codex_model_working_no_context(self):
        self.append_session("已有新摘要")
        self.codex_running_flag = True
        self.codex_busy_flag = True
        res = self.k.cycle()
        self.assertEqual(res["skipped"], "codex_model_working")
        self.assertFalse(self.context_written())
        self.assertIn("有模型在工作", self.k.convo.all()[-1]["text"])

    def test_I0_idle_resident_codex_does_not_skip(self):
        """常驻 Codex CLI 空闲时不得阻塞 Manager 会话与派发。"""
        self.append_session("已有新摘要")
        self.codex_running_flag = True
        self.codex_busy_flag = False
        res = self.k.cycle()
        self.assertEqual(res.get("action"), "advanced")
        self.assertEqual(len(self.dispatch_calls), 1)
        self.assertTrue(self.context_written())

    def test_hold_no_context(self):
        self.decision = base_decision(decision="hold", next_instruction="")
        self.append_session("任务已完成，无下一步")
        res = self.k.cycle()
        self.assertEqual(res["action"], "hold")
        self.assertFalse(self.context_written())
        self.assertEqual(len(self.dispatch_calls), 0)

    def test_dispatch_network_error_pauses(self):
        self.dispatch_result = {"mode": "new", "codex_exit": 1,
                                "network_error": "connection failed"}
        self.append_session("新摘要")
        res = self.k.cycle()
        self.assertEqual(res["action"], "dispatch_network_error_pause")
        self.assertTrue(self.k.state()["paused_until"])
        self.assertFalse(self.context_written())

    def test_I9_a0_a1_autonomous_advance(self):
        self.append_session("A0 步骤完成")
        res = self.k.cycle()
        self.assertEqual(res["action"], "advanced")
        self.assertEqual(res["autonomy"], "A0")
        self.assertEqual(len(self.dispatch_calls), 1)
        self.assertTrue(self.context_written())

        self.decision = base_decision(estimated_minutes=120)
        self.append_session("A1 步骤完成")
        res2 = self.k.cycle()
        self.assertEqual(res2["autonomy"], "A1")
        self.assertEqual(len(self.dispatch_calls), 2)

    def test_dry_run_no_dispatch_no_context(self):
        self.append_session("灰度摘要")
        res = self.k.cycle(dry_run=True)
        self.assertEqual(res["action"], "dry_run_advance")
        self.assertEqual(len(self.dispatch_calls), 0)
        self.assertFalse(self.context_written())


class TestDirectionTree(TestBase):
    def test_I12_normal_boundary_zero_branch(self):
        self.append_session("普通调参完成")
        self.k.cycle()
        ts = self.k.tree.get_tree_state("DemoProject")
        self.assertEqual(ts["key_node_count"], 0)
        self.assertEqual(len(ts["nodes"]), 1)

    def test_I7_online_a2_asks_human(self):
        self.k.human.set_presence("online")
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="0.960 天花板证伪 novelty，叙事重定位",
                                      alternatives=ALTS, selected_branch="b_a_alpha")
        self.append_session("关键节点发现")
        res = self.k.cycle()
        self.assertEqual(res["action"], "ask_human")
        self.assertEqual(len(self.k.human.pending_questions()), 1)
        self.assertEqual(self.k.tree.get_tree_state("DemoProject")["key_node_count"], 0)

    def test_I13_I14_offline_branch_freezes_parent_and_pending(self):
        self.k.human.set_presence("offline")
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="核心假设证伪，需要完全不同的叙事方向",
                                      alternatives=ALTS, selected_branch="b_a_alpha")
        self.append_session("关键节点发现")
        res = self.k.cycle()
        self.assertEqual(res["action"], "offline_branch")
        tx = res["transaction"]
        self.assertTrue(tx["ok"])
        self.assertEqual(tx["decision_owner"], "manager_autonomous_offline")
        self.assertEqual(tx["human_review_state"], "pending")
        self.assertEqual(tx["rollback_point"], "n_000_root")
        self.assertEqual(len(self.k.tree.pending_reviews()), 1)
        # 父快照不可变且存在
        parent = self.k.tree.load_snapshot("DemoProject", "n_000_root")
        self.assertTrue(parent["immutable"])
        # 未选枝为 frozen 而非丢弃
        self.assertEqual(len(tx["branches"]), 2)
        self.assertEqual([b["state"] for b in tx["branches"]], ["active", "frozen"])
        # 不写 DS1214 上下文
        self.assertFalse(self.context_written())

    def test_sparse_branch_limit(self):
        self.k.human.set_presence("offline")
        def alts(tag):
            return [{**a, "branch_id": a["branch_id"] + "_" + tag} for a in ALTS]
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="核心假设证伪，叙事重定位",
                                      alternatives=alts("r1"), selected_branch="b_a_diagnostic_r1")
        self.append_session("第一处关键节点")
        self.k.cycle()
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="评测口径重构，叙事重定位",
                                      alternatives=alts("r2"), selected_branch="b_a_diagnostic_r2")
        self.append_session("第二处关键节点")
        self.k.cycle()
        ts = self.k.tree.get_tree_state("DemoProject")
        self.assertEqual(ts["active_branch_count"], 2)
        self.assertEqual(ts["key_node_count"], 2)
        # 第三次应因活跃枝超限被拒
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="阶段转换，叙事重定位",
                                      alternatives=alts("r3"), selected_branch="b_a_diagnostic_r3")
        self.append_session("第三个关键节点")
        res = self.k.cycle()
        self.assertEqual(res["action"], "hold")

    def test_I14_rollback_no_git_reset_keeps_archived_branch(self):
        self.k.human.set_presence("offline")
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="叙事重定位",
                                      alternatives=ALTS, selected_branch="b_a_alpha")
        self.append_session("关键节点")
        self.k.cycle()
        rid = self.k.tree.pending_reviews()[0]["review_id"]
        res = self.k.tree.resolve_review(rid, action="rollback")
        self.assertTrue(res["ok"])
        self.assertEqual(res["to_node"], "n_000_root")
        self.assertFalse(res["git_reset_executed"])
        self.assertEqual(self.k.tree.pending_reviews(), [])
        reg = self.k.tree.load()["projects"]["DemoProject"]["branches"]
        self.assertEqual(reg["b_a_alpha"]["state"], "archived")

    def test_I7_override_wins_and_marks_no_kill(self):
        self.k.human.set_presence("offline")
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="叙事重定位",
                                      alternatives=ALTS, selected_branch="b_a_alpha")
        self.append_session("关键节点")
        self.k.cycle()
        from cli import apply_override
        res = apply_override(self.k, "停下离线方向，回到原叙事", ["branch:b_a_alpha"])
        self.assertTrue(res["ok"])
        self.assertIsNotNone(res["rolled_back"])
        self.assertFalse(res["rolled_back"]["git_reset_executed"])
        self.assertEqual(self.k.tree.get_tree_state("DemoProject")["current_node"], "n_000_root")
        self.assertEqual(len(self.k.human.active_directives()), 1)
        self.assertTrue(self.k.human.is_online())

    def test_A3_redline_blocked_even_offline(self):
        self.k.human.set_presence("offline")
        self.decision = base_decision(next_instruction="rm -rf ./workspace/experiments 并重新训练")
        self.append_session("清理需求")
        res = self.k.cycle()
        self.assertEqual(res["action"], "a3_block")
        self.assertEqual(len(self.dispatch_calls), 0)


class TestContextToolsDashboard(TestBase):
    def test_I1_compact_blocked_by_pending_review(self):
        self.k.human.set_presence("offline")
        self.decision = base_decision(decision="ask_human", next_instruction="",
                                      key_node=True, key_reasons="叙事重定位",
                                      alternatives=ALTS, selected_branch="b_a_alpha")
        self.append_session("关键节点")
        self.k.cycle()
        res = self.k.ctx.compact("l1", force=False, tree_state=self.k.tree.get_tree_state("DemoProject"))
        self.assertFalse(res["applied"])
        self.assertEqual(res["reason"], "pending_human_review_or_unresolved_direction")
        rid = self.k.tree.pending_reviews()[0]["review_id"]
        self.k.tree.resolve_review(rid, action="confirm")
        self.k.ctx.append_turn({"ts": "t1", "summary": "s1", "decision": "advance"})
        res2 = self.k.ctx.compact("l1", force=False, tree_state=self.k.tree.get_tree_state("DemoProject"))
        self.assertTrue(res2["applied"])
        self.assertTrue(Path(res2["archive"]).exists())
        rb = self.k.ctx.rollback_compact()
        self.assertTrue(rb["ok"])

    def test_I2_I4_l3_budget_preserves_human_directive(self):
        self.k.human.post("方向绝对权威：只用 PA-checkpoint 后数据", kind="directive",
                          authority="absolute", overrides=["metric:*"])
        cp = self.k.ctx.load_checkpoint()
        cp["human_directives"] = self.k.human.active_directives()
        self.k.ctx.save_checkpoint(cp)
        view = self.k.ctx.compile_view({"checkpoint": cp, "cycle_digest": "X" * 50000})
        self.assertLessEqual(view["used_chars"], self.k.ctx.api_budget + 4000)
        self.assertIn("PA-checkpoint", view["messages"][1]["content"])

    def test_I3_readonly_tools_deny_and_audit(self):
        (self.repo / "config.json").write_text('{"api_key":"dummy-key-not-real"}', encoding="utf-8")
        r = self.k.tools.call("read_file", path=str(self.repo / "config.json"))
        self.assertFalse(r["ok"])
        w = self.k.tools.call("write_file", path=str(self.repo / "README.md"), text="x")
        self.assertFalse(w["ok"])
        ok = self.k.tools.call("read_file", path=str(self.repo / "README.md"))
        self.assertTrue(ok["ok"])
        audits = self.k.store.read_jsonl(self.k.store.path("audit.jsonl"))
        self.assertGreaterEqual(len([a for a in audits if a["event"] == "tool_call"]), 3)

    def test_I11_acceptance_derived_dashboard(self):
        self.k.plans.add_plan({
            "plan_id": "p_bg", "branch_id": None, "title": "Budget Generalization",
            "acceptance_criteria": ["train 50%", "10-50% 曲线", "Kendall τ"],
        })
        self.k.plans.verify_criterion("p_bg", "train 50%", "checkpoint 已保存")
        dash = self.k.progress.derive_dashboard(self.k.state())
        pl = dash["projects"][0]["plans"][0]
        self.assertEqual(pl["completion"], "1/3")
        self.assertEqual(dash["projects"][0]["view"], "direction_tree")
        self.assertIn("rollback_point", dash["projects"][0])


class TestMessageQueue(TestBase):
    def test_I16_order_idempotent_and_failure_nonblocking(self):
        q = self.k.inbox
        for t in ("m1", "m2", "m3"):
            self.assertTrue(q.enqueue(t)["ok"])

        def handler(rec):
            if rec["text"] == "m2":
                raise RuntimeError("boom")
            return "ok:" + rec["text"]

        res = q.drain(handler)
        self.assertEqual(res["processed"], [1, 2, 3])
        reps = q.replies_since(0)
        self.assertEqual([r["seq"] for r in reps], [1, 2, 3])
        self.assertEqual([r["ok"] for r in reps], [True, False, True])
        states = {m["seq"]: m["state"] for m in q.messages()}
        self.assertEqual(states, {1: "done", 2: "error", 3: "done"})
        # 幂等：再次 drain 不重复处理
        self.assertEqual(q.drain(handler)["count"], 0)

    def test_crash_processing_requeued(self):
        q = self.k.inbox
        q.enqueue("崩溃残留消息")
        q._set_state(1, "processing")
        pending = q.pending()
        self.assertEqual([m["seq"] for m in pending], [1])
        self.assertEqual(pending[0]["state"], "pending")

    def test_I15_commands_and_static_dashboard(self):
        q = self.k.inbox
        q.enqueue("/presence offline")
        q.enqueue("/override 回到原叙事", overrides=["branch:b_x"])
        q.enqueue("/tree")
        q.enqueue("/help")
        res = self.k.drain_inbox(allow_cycle=False)
        self.assertEqual(res["processed"], [1, 2, 3, 4])
        self.assertTrue(all(r["ok"] for r in q.replies_since(0)))
        self.assertEqual(len(self.k.human.active_directives()), 1)
        self.k.render_dashboard()
        html_text = self.k.store.path("dashboard.html").read_text(encoding="utf-8")
        self.assertIn("由 Manager 绘制的静态产物", html_text)
        self.assertIn("方向树", html_text)
        self.assertIn('data-nav-order="chat,codex,board,tree,plans,activity"', html_text)
        self.assertIn("在线输入回执", html_text)


class TestInputServer(TestBase):
    def test_input_box_token_enqueue_wake_and_replies(self):
        token = "test-token-local-only"
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.k.inbox, token, wake_cmd=None))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/replies?since=0")
            self.assertEqual(conn.getresponse().status, 401)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/")
            page = conn.getresponse().read().decode("utf-8")
            self.assertIn("<span>ManagerAgent</span>", page)
            self.assertIn('data-nav-order="chat,codex,board,tree,plans,activity"', page)
            self.assertIn('href="/dashboard/index.html?lang=zh"', page)
            # v10 主对话流 + 侧栏治理与排队；输入条为 flex 独立行，不覆盖会话
            self.assertIn('class="chat-page"', page)
            self.assertIn('id="thread"', page)
            self.assertIn('id="queuePanel"', page)
            self.assertIn('id="hideSys"', page)
            self.assertIn("body.chat-page .composer { position: relative; bottom: auto; flex: 0 0 auto; }", page)
            self.assertIn("跳过原因", page)
            # 输入框页面不承载看板维护
            self.assertNotIn("项目看板 · ManagerAgent</title>", page)
            self.k.render_dashboard()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/dashboard")
            dash_resp = conn.getresponse()
            dash = dash_resp.read().decode("utf-8")
            self.assertEqual(dash_resp.status, 200)
            self.assertIn("项目看板 · ManagerAgent</title>", dash)
            self.assertIn("方向树", dash)
            self.assertIn('data-nav-order="chat,codex,board,tree,plans,activity"', dash)
            for page_path in ("/dashboard/tree.html", "/dashboard/plans.html", "/dashboard/activity.html"):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", page_path)
                r = conn.getresponse()
                body_html = r.read().decode("utf-8")
                self.assertEqual(r.status, 200, page_path)
                self.assertIn("--accent:", body_html)  # 统一设计系统内联
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/dashboard/../config.json")
            self.assertIn(conn.getresponse().status, (404, 400))
            body = ("token=" + token + "&text=发一条留言").encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/input", body=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            resp = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["seq"], 1)
            self.assertFalse(resp["wake"]["woke"])
            body = ("token=" + token + "&text=/override%20%E5%9B%9E%E5%88%B0%E5%8E%9F%E5%8F%99%E4%BA%8B").encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/input", body=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(json.loads(conn.getresponse().read().decode("utf-8"))["seq"], 2)
            self.assertEqual(self.k.inbox.stats()["pending"], 2)
            self.k.call_ds1214 = lambda messages: json.dumps(
                {"reply": "我已收到这条留言，当前保持观察。", "decision": "hold", "reason": "普通留言"},
                ensure_ascii=False)
            self.k.drain_inbox()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/replies?since=0", headers={"X-Token": token})
            data = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertEqual([r["seq"] for r in data["replies"]], [1, 2])
            self.assertTrue(all(r["ok"] for r in data["replies"]))
            self.assertEqual(data["stats"]["pending"], 0)
        finally:
            srv.shutdown()


class TestConversationTimeline(TestBase):
    def test_v8_two_column_role_routing(self):
        from input_server import render_event_html, render_human_html
        self.k.inbox.enqueue("/tree")
        self.k.drain_inbox()
        items = self.k.convo.all()
        self.assertTrue(items)
        for x in items:
            left = render_event_html(x)
            right = render_human_html(x)
            if x["role"] == "human":
                self.assertEqual(left, "")
                self.assertIn("human-bubble", right)
            else:
                self.assertEqual(right, "")
                self.assertIn("chat-msg", left)

    def test_I17_queue_and_cycle_write_timeline_not_ds_context(self):
        # 入队 + 处理 → human/manager 两条，seq 连续
        self.k.inbox.enqueue("/tree")
        self.k.drain_inbox()
        items = self.k.convo.all()
        self.assertEqual([x["role"] for x in items], ["human", "manager"])
        self.assertEqual([x["seq"] for x in items], [1, 2])
        self.assertIn("当前节点", items[1]["text"])

        # 增量字节读取 + 半行安全
        snap = self.k.convo.read_since_offset(0)
        self.assertEqual(snap["items"], items)
        self.assertEqual(snap["offset"], self.k.convo.path.stat().st_size)
        with self.k.convo.path.open("a", encoding="utf-8") as f:
            f.write('{"seq":999,"role":"human"')
        half = self.k.convo.read_since_offset(snap["offset"])
        self.assertEqual(half["items"], [])
        self.assertEqual(half["offset"], snap["offset"])
        with self.k.convo.path.open("a", encoding="utf-8") as f:
            f.write(',"kind":"x","text":"ok"}\n')
        done = self.k.convo.read_since_offset(snap["offset"])
        self.assertEqual(len(done["items"]), 1)
        self.assertEqual(done["items"][0]["text"], "ok")
        self.assertEqual(done["offset"], self.k.convo.path.stat().st_size)
        # 修正人为插入的半行测试记录，避免影响后续
        recs = [x for x in self.k.convo.all() if x.get("seq") != 999]
        self.k.store.atomic_write(self.k.convo.path,
                                  "\n".join(json.dumps(x, ensure_ascii=False) for x in recs) + "\n")

        # Codex 有模型工作时周期跳过：写系统摘要，但不写 DS1214 上下文
        self.codex_running_flag = True
        self.codex_busy_flag = True
        self.append_session("Codex 模型工作中")
        res = self.k.cycle()
        self.assertEqual(res.get("skipped"), "codex_model_working")
        tail = self.k.convo.all()[-1]
        self.assertEqual(tail["role"], "system")
        self.assertIn("有模型在工作", tail["text"])
        self.assertEqual(self.k.ctx.load_recent().get("turns", []), [])

    def test_conversation_api_incremental_and_status(self):
        token = "test-token-local-only"
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.k.inbox, token, wake_cmd=None))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/conversation?offset=0")
            self.assertEqual(conn.getresponse().status, 401)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/status")
            self.assertEqual(conn.getresponse().status, 401)

            self.k.inbox.enqueue("/status")
            self.k.drain_inbox()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/conversation?offset=0", headers={"X-Token": token})
            data = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual([x["role"] for x in data["items"]], ["human", "manager"])
            off = data["offset"]
            self.assertEqual(data["status"]["project"], "DemoProject")
            self.assertEqual(data["status"]["pending_messages"], 0)

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/conversation?offset=" + str(off), headers={"X-Token": token})
            empty = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertEqual(empty["items"], [])
            self.assertEqual(empty["offset"], off)

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/", headers={"X-Token": token})
            page = conn.getresponse().read().decode("utf-8")
            self.assertIn("人机对话", page)
            self.assertIn("api/conversation?offset=", page)
            self.assertIn("/tree", page)
            self.assertIn("last_skip_reason", page)  # 首屏即渲染历史上下文
        finally:
            srv.shutdown()

    def test_conversation_backfill(self):
        self.k.inbox.messages_path.parent.mkdir(parents=True, exist_ok=True)
        self.k.store.append_jsonl(self.k.inbox.messages_path,
                                  {"seq": 1, "ts": "2026-12-30T10:00:00+08:00", "text": "/tree",
                                   "kind": "input", "overrides": [], "state": "done"})
        self.k.store.append_jsonl(self.k.inbox.replies_path,
                                  {"seq": 1, "ts": "2026-12-30T10:00:02+08:00", "ok": True,
                                   "text": "当前节点 n_000_root"})
        self.k.store.append_jsonl(self.k.store.path("audit.jsonl"),
                                  {"ts": "2026-12-30T10:05:00+08:00", "event": "skip_codex_running",
                                   "ds_context_written": False})
        res = self.k.convo.backfill()
        self.assertEqual(res["backfilled"], 3)
        items = self.k.convo.all()
        roles = [x["role"] for x in items]
        self.assertEqual(roles, ["human", "manager", "system"])
        self.assertEqual(items[0]["text"], "/tree")
        self.assertEqual(items[0]["origin"], "human_input")
        self.assertEqual(items[0]["inbox_seq"], 1)
        self.assertTrue(items[0]["backfilled"])
        self.assertEqual(items[1]["text"], "当前节点 n_000_root")
        self.assertEqual(items[1]["origin"], "manager_reply")
        self.assertEqual(items[1]["reply_to"], 1)
        self.assertEqual(items[2]["origin"], "system_audit")
        self.assertFalse(any("[" in x["text"] and "]" in x["text"] for x in items))
        self.assertEqual(self.k.convo.backfill()["skipped"], "already_exists")

    def test_migrate_origin_prefix_and_source_chips(self):
        from input_server import render_event_html, render_human_html, render_input_page
        recs = [
            {"seq": 1, "ts": "2026-12-30T17:49:39+08:00", "role": "human", "kind": "human_input",
             "text": "[3] > /status", "detail": None},
            {"seq": 2, "ts": "2026-12-30T17:49:39+08:00", "role": "manager", "kind": "manager_reply",
             "text": "[3] 已写入人机会话通道", "detail": None},
            {"seq": 3, "ts": "2026-12-30T17:36:35+08:00", "role": "system", "kind": "audit_skip_codex_running",
             "text": "Codex 正在运行，本轮跳过（未写 DS 上下文）", "detail": None},
            {"seq": 4, "ts": "2026-12-30T18:02:06+08:00", "role": "human", "kind": "human_input",
             "text": "> /tree", "detail": None, "origin": "human_input", "backfilled": False},
        ]
        self.k.store.atomic_write(self.k.convo.path,
                                  "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n")
        res = self.k.convo.migrate_origin_prefix()
        self.assertEqual(res["stripped"], 3)
        items = self.k.convo.all()
        self.assertEqual([x["seq"] for x in items], [1, 2, 3, 4])
        self.assertEqual(items[3]["text"], "/tree")
        self.assertEqual(items[0]["text"], "/status")
        self.assertEqual(items[0]["inbox_seq"], 3)
        self.assertEqual(items[0]["origin"], "human_input")
        self.assertTrue(items[0]["backfilled"])
        self.assertEqual(items[1]["text"], "已写入人机会话通道")
        self.assertEqual(items[1]["reply_to"], 3)
        self.assertEqual(items[2]["origin"], "system_audit")
        self.assertTrue(items[2]["backfilled"])
        self.assertEqual(self.k.convo.migrate_origin_prefix()["stripped"], 0)
        human = render_human_html(items[0])
        manager = render_event_html(items[1])
        self.assertIn("输入框 · 队列 #3", human)
        self.assertIn("回填", human)
        self.assertNotIn("[3]", human)
        self.assertIn("Manager 回复 · 回复 #3", manager)
        self.assertNotIn("[3]", manager)
        page = render_input_page("tok", 1500, initial_items=items, initial_offset=0)
        self.assertIn("隐藏系统审计", page)
        self.assertIn('data-origin="system_audit"', page)
        self.assertIn("历史回填段", page)
        self.assertIn("实时会话段", page)


class TestCodexActivityProbe(unittest.TestCase):
    def test_is_codex_cli_ignores_shell_wrappers(self):
        from codex_activity import _is_codex_cli
        self.assertTrue(_is_codex_cli("codex --yolo"))
        self.assertTrue(_is_codex_cli("/usr/local/bin/codex exec -C /workspace -"))
        self.assertTrue(_is_codex_cli("/opt/node/lib/node_modules/@openai/codex/vendor/x86_64/bin/codex --yolo"))
        self.assertFalse(_is_codex_cli("bash -c ps -eo args | grep codex"))
        self.assertFalse(_is_codex_cli("python3 codex_activity.py"))
        self.assertFalse(_is_codex_cli("codex app-server --listen unix://"))

    def test_open_turn_and_grace_window(self):
        import time
        from codex_activity import probe_codex_activity
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rollout-test.jsonl"
            cfg = {"codex": {"sessions_dir": d}, "codex_activity": {"active_window_sec": 180}}
            p.write_text(json.dumps({"timestamp": "2026-12-30T00:00:00Z", "type": "event_msg",
                                     "payload": {"type": "task_started", "turn_id": "t1"}}) + "\n", encoding="utf-8")
            a = probe_codex_activity(cfg)
            self.assertTrue(a["busy"])
            self.assertIn("open_model_turn", a["reasons"])
            self.assertIn("recent_session_write", a["reasons"])
            # 完成 turn 且把 mtime 推到窗口外 → 判定空闲（常驻进程不等于工作中）
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"timestamp": "2026-12-30T00:00:02Z", "type": "event_msg",
                                    "payload": {"type": "task_complete", "turn_id": "t1"}}) + "\n")
            old = time.time() - 600
            import os
            os.utime(p, (old, old))
            b = probe_codex_activity(cfg)
            self.assertFalse(b["busy"])
            self.assertEqual(b["open_turns"], [])
            self.assertEqual(b["recent_writes"], [])



class TestOnlineTurnAndQueue(TestBase):
    """v10：在线 B 链路、Codex 忙时排队、置顶与强制递交例外。"""

    def test_online_hold_replies_and_traces(self):
        from action_trace import ActionTrace
        self.codex_running_flag = True  # 常驻在线 ≠ 工作
        self.decision = {**base_decision(decision="hold", reason="需先确认方向", next_instruction=""),
                         "reply": "我已读到当前仍在根节点，建议先确认关键节点再更新方向树。"}
        rec = self.k.inbox.enqueue("请你根据现有实验进展更新方向树")["record"]
        self.k.drain_inbox()
        items = self.k.convo.all()
        self.assertEqual([x["role"] for x in items], ["human", "manager"])
        self.assertIn("我已读到当前仍在根节点", items[1]["text"])
        self.assertNotIn("已写入人机会话通道", items[1]["text"])
        self.assertEqual(items[1]["origin"], "manager_online_reply")
        self.assertEqual(items[1]["turn_id"], rec["turn_id"])
        rows = ActionTrace(self.k.store).by_turn(rec["turn_id"])
        actions = [r["action"] for r in rows]
        for expected in ("accept", "tool", "ds1214", "policy", "hold"):
            self.assertIn(expected, actions)
        self.assertFalse(self.context_written())
        self.assertEqual(self.dispatch_calls, [])

    def test_busy_queues_without_ds_context(self):
        self.codex_busy_flag = True
        calls = []
        self.k.call_ds1214 = lambda messages: calls.append(messages) or "{}"
        self.k.inbox.enqueue("请整理项目看板")
        res = self.k.drain_inbox()
        self.assertEqual(res["queued"], [1])
        msgs = self.k.inbox.messages()
        self.assertEqual(msgs[0]["state"], "queued_busy")
        self.assertEqual(msgs[0]["queue_state"], "queued_busy")
        tail = self.k.convo.all()[-1]
        self.assertEqual(tail["origin"], "manager_queue_notice")
        self.assertIn("排队准备递交", tail["text"])
        self.assertIn("不写 DS 上下文", tail["text"])
        self.assertEqual(calls, [])
        self.assertFalse(self.context_written())
        self.assertEqual(self.dispatch_calls, [])

    def test_pin_and_force_dispatch_override(self):
        from action_trace import ActionTrace
        self.codex_busy_flag = True
        self.k.inbox.enqueue("立即更新方向树并派发")
        self.k.drain_inbox()
        pin = self.k.inbox.pin(1)
        self.assertEqual(pin["record"]["priority"], 1)
        forced = self.k.inbox.force_dispatch(1)
        self.assertTrue(forced["record"]["force"])
        self.assertEqual(forced["record"]["state"], "pending")
        self.decision = {**base_decision(), "reply": "已强制顶入会话并派发独立新会话。"}
        res = self.k.drain_inbox(force_seq=1)
        self.assertEqual(res["processed"], [1])
        self.assertEqual(res["queued"], [])
        self.assertEqual(len(self.dispatch_calls), 1)
        self.assertEqual(self.dispatch_flags, [True])  # 独立新会话，避免 resume 争用
        self.assertTrue(self.context_written())  # 人工显式授权例外
        tail = self.k.convo.all()[-1]
        self.assertIn("已强制顶入会话", tail["text"])
        rows = ActionTrace(self.k.store).by_turn(pin["record"]["turn_id"])
        actions = [r["action"] for r in rows]
        self.assertIn("force_override", actions)
        self.assertIn("codex_dispatch", actions)
        audit_events = [a.get("event") for a in self.k.store.read_jsonl(self.k.store.path("audit.jsonl"))]
        self.assertIn("force_dispatch_override", audit_events)

    def test_online_advance_shows_codex_result_in_reply(self):
        out = self.base / "dispatched/20261230_000000_1.result.txt"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.with_name("20261230_000000_1.last_message.txt").write_text(
            "MANAGER_DISPATCH_OK\n退出码：0\n验收通过", encoding="utf-8")
        self.dispatch_result = {
            "mode": "new", "codex_exit": 0, "network_error": None,
            "output_file": str(out),
            "tail": "OpenAI Codex v0.180.0\n[codex last message]\n...(已截断)",
        }
        self.decision = {**base_decision(decision="advance",
                                        next_instruction="运行 print('MANAGER_DISPATCH_OK')"),
                         "reply": "收到，我现在安排 Codex 新建一个独立会话执行。"}
        self.k.inbox.enqueue("请指挥 Codex 新建一个会话运行 print('MANAGER_DISPATCH_OK')")
        res = self.k.drain_inbox()
        self.assertEqual(res["processed"], [1])
        self.assertEqual(self.dispatch_flags, [True])
        tail = self.k.convo.all()[-1]
        self.assertIn("Codex 已完成（new 会话，exit=0）", tail["text"])
        self.assertIn("MANAGER_DISPATCH_OK", tail["text"])
        self.assertNotIn("OpenAI Codex v0.180.0", tail["text"])
        self.assertTrue(self.context_written())

    def test_dialog_render_steps_and_queue_actions(self):
        from input_server import _dialog_blocks, render_input_page, make_handler
        from action_trace import ActionTrace
        rec = self.k.inbox.enqueue("请更新方向树")["record"]
        self.k.inbox.pin(rec["seq"])
        self.k.inbox.force_dispatch(rec["seq"])
        self.decision = {**base_decision(decision="hold", reason="等待确认", next_instruction=""),
                         "reply": "我已读取方向树，需先确认关键节点。"}
        self.k.drain_inbox(force_seq=rec["seq"])
        items = self.k.convo.all()
        traces = ActionTrace(self.k.store).all()
        dialog = _dialog_blocks(items, traces, {"queued_busy": []})
        self.assertIn("human-bubble", dialog)
        self.assertIn("chat-msg", dialog)
        self.assertIn("执行步骤", dialog)
        self.assertIn("我已读取方向树", dialog)
        page = render_input_page("tok", 1500, initial_items=items, initial_trace=traces,
                                 queue_state={"queued_busy": []})
        self.assertIn('id="queuePanel"', page)
        self.assertIn("与 Manager 对话", page)
        self.assertIn("/api/pin", page)
        self.assertIn("/api/force", page)
        self.assertIn("执行步骤", page)
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.k.inbox, "tok", wake_cmd=None))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("POST", "/api/pin", body="token=tok&seq=1",
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(conn.getresponse().status, 200)
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("POST", "/api/force", body="token=tok&seq=1",
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(json.loads(conn.getresponse().read().decode("utf-8"))["ds_context_release"], True)
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("GET", "/api/conversation?offset=0&trace_offset=0", headers={"X-Token": "tok"})
            data = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertTrue(data["trace"])
            self.assertIn("queue", data)
        finally:
            srv.shutdown()


class TestInitCommand(TestBase):
    """/init：读本地文件建立基线 facts 与初始节点，幂等、不越权。"""

    def _seed_project_docs(self):
        (self.repo / "AGENTS.md").write_text("# DemoProject 约定\n核心：演示项目的治理与自动化\n", encoding="utf-8")
        (self.repo / "MEMORY.md").write_text("# 实验进展\nBaseline accuracy=0.72, variant A accuracy=0.75\n", encoding="utf-8")
        (self.repo / "PROJECT_SUMMARY.md").write_text("# 项目总结\n诊断叙事已收敛到 reparameterization noise\n", encoding="utf-8")
        (self.repo / "STATUS_SUMMARY_20261228.md").write_text("# 状态\nStatus: draft under review\n", encoding="utf-8")
        (self.repo / "paper" / "main_v1.md").write_text("# 论文\nDemo technical report\n", encoding="utf-8")

    def test_init_reads_local_files_and_builds_baseline(self):
        from action_trace import ActionTrace
        self._seed_project_docs()
        init_plan = {
            "summary": "DemoProject 聚焦自动化监督，当前基线已完成。",
            "facts": ["来源 MEMORY.md：Baseline accuracy=0.72", "来源 PROJECT_SUMMARY.md：主要瓶颈是评测口径不统一"],
            "initial_nodes": [{
                "parent_node_id": "n_000_root",
                "key_node_reason": "叙事重定位",
                "direction_statement": "方向方案一",
                "evidence": ["PROJECT_SUMMARY.md"],
            }],
            "pending_direction_questions": ["是否确认方向方案一为主叙事？"],
        }
        self.k.call_ds1214 = lambda messages: json.dumps(init_plan, ensure_ascii=False)
        rec = self.k.inbox.enqueue("/init")["record"]
        res = self.k.drain_inbox()
        self.assertTrue(res["processed"])
        tail = self.k.convo.all()[-1]
        self.assertEqual(tail["origin"], "manager_online_reply")
        self.assertIn("已完成 /init 基线构建", tail["text"])
        self.assertIn("n_001_init", tail["text"])
        self.assertIn("份本地文档与 git 历史", tail["text"])
        self.assertNotIn("只读盘点 0 份", tail["text"])
        self.assertNotIn("已写入人机会话通道", tail["text"])

        cp = self.k.ctx.load_checkpoint()
        self.assertIn("init_baseline", cp)
        self.assertIn("来源 MEMORY.md：Baseline accuracy=0.72", cp["facts"])
        for expected in ("MEMORY.md", "PROJECT_SUMMARY.md", "AGENTS.md"):
            self.assertIn(expected, cp["init_baseline"]["files"])
        tree = self.k.tree.get_tree_state("DemoProject")
        self.assertEqual(tree["key_node_count"], 1)
        self.assertEqual(tree["current_node"], "n_001_init")
        self.assertEqual(tree["rollback_point"], "n_000_root")
        self.assertIsNone(tree["current_branch"])
        node = tree["nodes"][-1]
        self.assertEqual(node["parent_node_id"], "n_000_root")
        self.assertEqual(node["human_review_state"], "pending")
        self.assertEqual(node["decision_owner"], "manager_init")

        actions = [r["action"] for r in ActionTrace(self.k.store).by_turn(rec["turn_id"])]
        for expected in ("init_start", "tool", "init_scan", "init_plan", "init_commit"):
            self.assertIn(expected, actions)
        self.assertFalse(self.context_written())
        self.assertEqual(self.dispatch_calls, [])

        # 幂等：再次 /init 不重复建树
        self.k.inbox.enqueue("/init")
        self.k.drain_inbox()
        self.assertEqual(self.k.tree.get_tree_state("DemoProject")["key_node_count"], 1)
        self.assertIn("已完成过 /init", self.k.convo.all()[-1]["text"])
        # --force 也不覆盖既有不可变快照、不重复同理由节点
        self.k.inbox.enqueue("/init --force")
        self.k.drain_inbox()
        self.assertEqual(self.k.tree.get_tree_state("DemoProject")["key_node_count"], 1)


class TestTreeAlignmentAndView(TestBase):
    """树父子链对齐、当前节点对齐与树形工作看板。"""

    def test_align_existing_linear_and_hierarchy_render(self):
        from dashboard_render import render_dashboard
        project = "DemoProject"
        k = self.k
        k.tree.project(project)
        # 模拟线上历史：4 个阶段节点全部平级挂在 root，current_node 停在 root
        ids = ["n_001_a", "n_002_b", "n_003_c", "n_004_d"]
        for i, nid in enumerate(ids, 1):
            k.tree.freeze_snapshot(project, nid, parent_node_id="n_000_root",
                                   key_node_reason="阶段" + str(i),
                                   direction_statement="方向陈述" + str(i),
                                   decision_owner="manager_init",
                                   human_review_state="pending")
        t = k.tree.load()
        p = t["projects"][project]
        p["nodes"] = ["n_000_root"] + ids
        p["key_node_count"] = len(ids)
        p["current_node"] = "n_000_root"
        k.tree.save(t)
        before = {nid: k.tree.load_snapshot(project, nid) for nid in ids}

        res = k.tree.align_existing_linear(project)
        self.assertTrue(res["ok"])
        self.assertEqual(res["current_node"], "n_004_d")
        self.assertEqual(res["rollback_point"], "n_003_c")
        ts = k.tree.get_tree_state(project)
        self.assertEqual([n["parent_node_id"] for n in ts["nodes"]],
                         [None, "n_000_root", "n_001_a", "n_002_b", "n_003_c"])
        # 不可变快照未被原地改写
        for nid in ids:
            self.assertEqual(k.tree.load_snapshot(project, nid), before[nid])

        cp = k.ctx.load_checkpoint()
        cp["facts"] = ["来源 AGENTS.md：项目基线"]
        k.ctx.save_checkpoint(cp)
        dash = k.progress.derive_dashboard(k.state())
        pj = dash["projects"][0]
        self.assertEqual(pj["current_node"], "n_004_d")
        self.assertEqual(pj["current_direction_statement"], "方向陈述4")
        self.assertIn("来源 AGENTS.md：项目基线", pj["baseline_facts"])
        self.assertTrue(all("work" in n and "steps" in n["work"] for n in pj["tree"]))

        out = render_dashboard(k.store)
        page = (Path(out["site_dir"]) / "tree.html").read_text(encoding="utf-8")
        self.assertIn("tree-hierarchy", page)
        self.assertIn("tree-branch depth-1", page)
        self.assertIn("tree-item current", page)
        self.assertIn("父子阶段 · 父快照冻结可回滚", page)
        self.assertIn('data-nav-order="chat,codex,board,tree,plans,activity"', page)
        self.assertIn("基线事实", page)
        self.assertIn("方向陈述4", page)
        idx = (Path(out["site_dir"]) / "index.html").read_text(encoding="utf-8")
        self.assertIn("当前方向陈述：方向陈述4", idx)


class TestI18N(TestBase):
    """v13：中英双语前端与排队提示。"""

    def test_chat_page_english_and_switch(self):
        from input_server import render_input_page, _queue_actions_html, _steps_html
        en = render_input_page("tok", lang="en")
        self.assertIn('<html lang="en">', en)
        self.assertIn("Conversation with Manager", en)
        self.assertIn("Hide system audits", en)
        self.assertIn("Force submit", en)
        self.assertIn('href="/?mode=manager&amp;lang=zh"', en)
        self.assertIn('href="/?mode=manager&amp;lang=en"', en)
        self.assertIn('data-nav-order="chat,codex,board,tree,plans,activity"', en)
        self.assertNotIn("与 Manager 对话", en)
        self.assertNotIn("__T_", en)
        zh = render_input_page("tok", lang="zh")
        self.assertIn('<html lang="zh">', zh)
        self.assertIn("与 Manager 对话", zh)
        self.assertIn("强制递交会话", zh)
        self.assertNotIn("__T_", zh)
        self.assertIn("Pin", _queue_actions_html(3, "en"))
        self.assertIn("置顶", _queue_actions_html(3, "zh"))
        self.assertIn("Execution steps · 2", _steps_html([{"seq": 1}, {"seq": 2}], "en"))
        self.assertIn("执行步骤 · 2 步", _steps_html([{"seq": 1}, {"seq": 2}], "zh"))

    def test_busy_queue_notice_english(self):
        self.codex_busy_flag = True
        rec = self.k.inbox.enqueue("Please update the direction tree", lang="en")["record"]
        self.assertEqual(rec["lang"], "en")
        self.k.drain_inbox()
        tail = self.k.convo.all()[-1]
        self.assertEqual(tail["origin"], "manager_queue_notice")
        self.assertIn("Codex is responding", tail["text"])
        self.assertIn("queued", tail["text"])
        self.assertIn("no judge context", tail["text"])
        self.assertNotIn("排队准备递交", tail["text"])

    def test_status_uses_live_codex_activity(self):
        import input_server
        import codex_activity
        orig_probe = codex_activity.probe_codex_activity
        orig_cache = dict(input_server._ACTIVITY_CACHE)
        try:
            input_server._ACTIVITY_CACHE = {"ts": 0.0, "data": None}
            codex_activity.probe_codex_activity = lambda cfg=None, state=None: {
                "busy": True, "reasons": ["open_model_turn", "recent_session_write"],
                "resident_process_count": 1,
            }
            st = input_server.lightweight_status(self.k.inbox)
            self.assertTrue(st["codex_model_working"])
            self.assertIn("open_model_turn", st["codex_activity_reasons"])
            self.assertEqual(st["codex_resident"], 1)
        finally:
            codex_activity.probe_codex_activity = orig_probe
            input_server._ACTIVITY_CACHE = orig_cache

    def test_status_key_node_count_matches_tree(self):
        from input_server import lightweight_status
        self.k.tree.project(self.k.project)
        t = self.k.tree.load()
        p = t["projects"][self.k.project]
        p["nodes"] = ["n_000_root", "n_001_alpha"]
        p["key_node_count"] = 1
        self.k.tree.save(t)
        st = lightweight_status(self.k.inbox)
        self.assertEqual(st["key_node_count"], 1)
        self.assertEqual(st["project"], self.k.project)
        self.assertEqual(st["key_node_count"], self.k.tree.get_tree_state(self.k.project)["key_node_count"])

    def test_api_status_and_page_language(self):
        from input_server import make_handler
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.k.inbox, "tok", wake_cmd=None))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/?lang=en")
            page = conn.getresponse().read().decode("utf-8")
            self.assertIn('<html lang="en">', page)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/input", body="token=tok&text=hello&lang=en",
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(json.loads(conn.getresponse().read().decode("utf-8"))["ok"], True)
            self.assertEqual(self.k.inbox.messages()[-1]["lang"], "en")
        finally:
            srv.shutdown()


class TestRichDisplayAndIntervention(TestBase):
    """v14：Markdown/公式渲染、DS 内容不截断、人对具体 Codex 会话直接介入。"""

    def test_markdown_math_assets_and_rich_cards(self):
        from input_server import render_input_page, _md_math_js, _steps_html, _intervene_box_html
        js = _md_math_js()
        self.assertIn("global.renderRich = renderRich", js)
        self.assertIn("Math/MathML", js)
        sid = "01a2c760-f180-7e80-8ad1-64937ac4cd35"
        rows = [{"seq": 1, "ts": "2026-12-31T11:00:00+08:00", "turn_id": "t1",
                 "action": "codex_dispatch", "summary": "完整派发指令 " + "A" * 3000,
                 "result": {"mode": "new", "session_id": sid, "instruction": "B" * 3000},
                 "ok": True}]
        steps = _steps_html(rows, "zh")
        self.assertIn("A" * 3000, steps)
        self.assertIn("B" * 3000, steps)
        self.assertIn('data-session="' + sid + '"', steps)
        self.assertIn("data-intervene-form", _intervene_box_html(sid, "en"))
        page = render_input_page("tok", lang="zh", initial_items=[
            {"seq": 1, "ts": "2026-12-31T11:00:00+08:00", "role": "manager",
             "origin": "manager_online_reply", "text": "# 标题\n\n$E=mc^2$"}
        ], initial_trace=rows)
        self.assertIn("data-rich=\"1\"", page)
        self.assertIn("global.renderRich = renderRich", page)
        self.assertNotIn(".slice(0,2500)", page)
        self.assertNotIn("[:2500]", page)

    def test_long_ds_reply_not_truncated(self):
        from action_trace import ActionTrace
        long_reply = "【长回复】\n" + ("这是完整的 DS1214 判断内容，包含公式 $a^2+b^2=c^2$。\n" * 120)
        self.decision = {**base_decision(decision="hold", next_instruction=""), "reply": long_reply}
        self.k.inbox.enqueue("请做一次完整汇报")
        self.k.drain_inbox()
        tail = self.k.convo.all()[-1]
        self.assertEqual(tail["text"], long_reply.strip())
        self.assertGreater(len(tail["text"]), 2000)
        self.assertNotIn("已截断", tail["text"])
        rows = ActionTrace(self.k.store).all()
        self.assertTrue(all("已截断" not in str(r.get("summary")) for r in rows))

    def test_session_id_extraction_and_intervention_redline(self):
        from kernel import extract_session_id
        sid = "01a2c760-f180-7e80-8ad1-64937ac4cd35"
        self.assertEqual(extract_session_id("session id: " + sid + "\ntokens used 5837"), sid)
        self.assertIsNone(extract_session_id("no session here"))
        self.cfg["autonomy"]["a3_redlines"] = ["rm -rf", "kill"]
        blocked = self.k.intervene_codex_session(sid, "rm -rf ./data")
        self.assertTrue(blocked.get("a3_block"))
        self.assertFalse(blocked.get("ok"))
        bad = self.k.intervene_codex_session("not-a-session", "hello")
        self.assertEqual(bad.get("error"), "invalid_session_id")

    def test_intervention_api_and_drain(self):
        from input_server import make_handler
        sid = "01a2c760-f180-7e80-8ad1-64937ac4cd35"
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.k.inbox, "tok", wake_cmd=None))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/intervene",
                         body=urllib.parse.urlencode({"token": "tok", "session_id": sid,
                                                      "text": "请只回报当前分支名"}),
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
            res = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["session_id"], sid)
            calls = []
            self.k.intervene_codex_session = lambda s, t: calls.append((s, t)) or {
                "ok": True, "codex_exit": 0, "text": "会话介入完成：main", "turn_id": "iv_1"}
            drained = self.k.inbox.drain_interventions(lambda rec: self.k.intervene_codex_session(rec["session_id"], rec["text"]))
            self.assertEqual(drained["processed"], [1])
            self.assertEqual(calls, [(sid, "请只回报当前分支名")])
            tail = self.k.convo.all()[-1]
            self.assertEqual(tail["origin"], "manager_intervene")
            self.assertIn("会话介入完成", tail["text"])
        finally:
            srv.shutdown()


class TestHandoffAndReviewBanner(TestBase):
    """v16：--human-handoff / --manager-handoff 与可处理即消失的裁决条。"""

    def _alts(self):
        return [
            {"branch_id": "b_alpha", "direction_statement": "方向 Alpha", "mutually_exclusive": True,
             "direction_layer": "narrative", "acceptance_criteria": ["完成 Alpha 验收"]},
            {"branch_id": "b_beta", "direction_statement": "方向 Beta", "mutually_exclusive": True,
             "direction_layer": "narrative", "acceptance_criteria": ["完成 Beta 验收"]},
        ]

    def test_human_handoff_freezes_parent_and_blocks(self):
        (self.repo / "README.md").write_text("version 2\n", encoding="utf-8")
        self.k.tree.project(self.k.project)
        parent = self.k.tree.get_tree_state(self.k.project)["current_node"]
        tx = self.k.tree.open_handoff_branch(self.k.project, "阶段转换：互斥方向", self._alts(),
                                             handoff="--human-handoff", selected_branch="b_alpha")
        self.assertTrue(tx["ok"])
        self.assertTrue(tx["blocked"])
        self.assertEqual(self.k.tree.get_tree_state(self.k.project)["current_node"], parent)
        ps = tx["parent_snapshot"]
        self.assertTrue(str(ps["tree_hash"]).startswith("sha256:"))
        self.assertEqual(len(self.k.tree.pending_handoff_branches(self.k.project)), 1)
        done = self.k.tree.confirm_handoff_review(tx["review_id"], chosen_branch="b_beta")
        self.assertTrue(done["ok"])
        self.assertEqual(done["chosen_branch"], "b_beta")
        self.assertEqual(self.k.tree.get_tree_state(self.k.project)["current_node"], tx["candidate_node"])
        self.assertEqual(self.k.tree.get_tree_state(self.k.project)["current_branch"], "b_beta")
        self.assertEqual(self.k.tree.pending_handoff_branches(self.k.project), [])
        snap = self.k.tree.load_snapshot(self.k.project, tx["candidate_node"])
        self.assertEqual(snap["handoff"], "--human-handoff")
        self.assertEqual(snap["parent_snapshot"]["node_id"], parent)

    def test_manager_handoff_auto_advances_after_snapshot(self):
        (self.repo / "README.md").write_text("version 3\n", encoding="utf-8")
        self.k.tree.project(self.k.project)
        parent = self.k.tree.get_tree_state(self.k.project)["current_node"]
        tx = self.k.tree.open_handoff_branch(self.k.project, "阶段转换：自动选定", self._alts(),
                                             handoff="--manager-handoff", selected_branch="b_alpha")
        self.assertTrue(tx["ok"])
        self.assertFalse(tx["blocked"])
        ts = self.k.tree.get_tree_state(self.k.project)
        self.assertEqual(ts["current_node"], tx["node_id"])
        self.assertEqual(ts["current_branch"], "b_alpha")
        self.assertEqual(ts["rollback_point"], parent)
        self.assertTrue(str(tx["parent_snapshot"]["tree_hash"]).startswith("sha256:"))
        self.assertEqual(self.k.tree.pending_handoff_branches(self.k.project), [])
        snap = self.k.tree.load_snapshot(self.k.project, tx["node_id"])
        self.assertEqual(snap["handoff"], "--manager-handoff")

    def test_status_pending_items_and_resolve_clears_banner(self):
        from commands import handle_message
        from input_server import lightweight_status
        q = self.k.human.ask("请裁决方向", alternatives=[], context="等待人确认")
        st = lightweight_status(self.k.inbox)
        self.assertEqual(len(st["pending_items"]), 1)
        self.assertEqual(st["pending_items"][0]["id"], q["qid"])
        res = handle_message(self.k, {"seq": 1, "text": "/resolve " + q["qid"] + " 已由人确认"})
        self.assertTrue(res["ok"])
        st2 = lightweight_status(self.k.inbox)
        self.assertEqual(st2["pending_items"], [])
        h = handle_message(self.k, {"seq": 2, "text": "/handoff manager"})
        self.assertTrue(h["ok"])
        self.assertEqual(self.k.state()["handoff_mode"], "--manager-handoff")
        h2 = handle_message(self.k, {"seq": 3, "text": "/handoff human"})
        self.assertTrue(h2["ok"])
        self.assertEqual(self.k.state()["handoff_mode"], "--human-handoff")


class TestUnifiedShell(TestBase):
    """v17：在线对话与静态看板共享同一顶栏、导航顺序与子标题。"""

    def test_identical_topbar_and_nav_across_all_pages(self):
        import re
        from input_server import render_input_page, make_handler
        from shell import render_topbar
        from store import Store
        chat_zh = render_input_page("tok", lang="zh")
        chat_en = render_input_page("tok", lang="en")
        for active, code, page in (("chat", "zh", chat_zh), ("chat", "en", chat_en)):
            bar = re.search(r"<header class=\"topbar\">.*?</header>", page, re.S).group(0)
            self.assertEqual(bar, render_topbar(active, code,
                                                meta=__import__("i18n").t(code, "low_resource")))
        self.k.render_dashboard()
        srv = HTTPServer(("127.0.0.1", 0), make_handler(self.k.inbox, "tok", wake_cmd=None))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            port = srv.server_address[1]
            paths = ["/dashboard", "/dashboard/tree.html", "/dashboard/plans.html",
                     "/dashboard/activity.html"]
            bars = []
            for path in paths + [p + "?lang=en" for p in paths]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", path)
                html_text = conn.getresponse().read().decode("utf-8")
                bars.append((path, re.search(r"<header class=\"topbar\">.*?</header>", html_text, re.S).group(0)))
                self.assertIn('data-nav-order="chat,codex,board,tree,plans,activity"', html_text)
            zh_bars = [b for p, b in bars if "lang=en" not in p]
            en_bars = [b for p, b in bars if "lang=en" in p]
            norm = lambda s: re.sub(r'href="/dashboard/[^"]*"', 'href="DASH"',
                                    re.sub(r'class="active"', 'class=""', s))
            self.assertEqual(len(set(norm(b) for b in zh_bars)), 1)
            self.assertEqual(len(set(norm(b) for b in en_bars)), 1)
            self.assertEqual(norm(zh_bars[0]), norm(render_topbar("board", "zh", meta="静态产物")))
            self.assertEqual(norm(en_bars[0]), norm(render_topbar("board", "en", meta="Static view")))
            self.assertEqual(zh_bars[0].count('class="active"'), en_bars[0].count('class="active"'))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
