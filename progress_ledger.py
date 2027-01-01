#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 推进账本与树状看板派生（验收条目驱动，不虚报百分比）。"""
from store import clip, now_iso


class ProgressLedger:
    def __init__(self, store, cfg, tree, plans, human, ctx_mgr):
        self.store = store
        self.cfg = cfg
        self.tree = tree
        self.plans = plans
        self.human = human
        self.ctx_mgr = ctx_mgr
        self.ledger_path = store.path("progress_ledger.jsonl")
        self.dashboard_path = store.path("dashboard.json")
        self.innovation_path = store.path("innovation_space.json")

    def record(self, event, **fields):
        rec = {"ts": now_iso(), "event": event, **fields}
        self.store.append_jsonl(self.ledger_path, rec)
        return rec

    def _node_work(self, ts, plans, p):
        """按 turn_id / node_id 把执行步骤、对话、方案与派发关联到每个节点。"""
        nt = p.get("node_turns") or {}
        turn_to_nodes = {}
        for nid, tid in nt.items():
            if nid in {n["node_id"] for n in ts["nodes"]} and tid:
                turn_to_nodes.setdefault(str(tid), []).append(nid)
        trace = self.store.read_jsonl(self.store.path("action_trace.jsonl"), limit=600)
        convo = self.store.read_jsonl(self.store.path("conversation.jsonl"), limit=400)
        ledger = self.store.read_jsonl(self.ledger_path, limit=300)
        by_node = {n["node_id"]: {"steps": [], "dialog": [], "plans": [], "dispatches": [], "evidence": []}
                   for n in ts["nodes"]}

        def owners(rec):
            nid = rec.get("node_id")
            if nid in by_node:
                return [nid]
            tid = str(rec.get("turn_id") or "")
            return turn_to_nodes.get(tid, []) if tid else []

        for r in trace:
            item = {
                "ts": r.get("ts"), "action": r.get("action"),
                "summary": clip(r.get("summary"), 220),
                "ok": bool(r.get("ok", True)),
                "ds_context_written": bool(r.get("ds_context_written", False)),
            }
            for nid in owners(r):
                by_node[nid]["steps"].append(item)
        for c in convo:
            if c.get("role") not in ("human", "manager"):
                continue
            item = {"ts": c.get("ts"), "role": c.get("role"), "text": clip(c.get("text"), 320)}
            for nid in owners(c):
                by_node[nid]["dialog"].append(item)
        for l in ledger:
            if not (l.get("instruction") or l.get("codex_exit") is not None):
                continue
            item = {
                "ts": l.get("ts"), "event": l.get("event"),
                "instruction": clip(l.get("instruction") or "", 260),
                "codex_exit": l.get("codex_exit"), "autonomy": l.get("autonomy"),
            }
            for nid in owners(l):
                by_node[nid]["dispatches"].append(item)
        for pl in (plans.get("plans") or []):
            nid = pl.get("node_id")
            if nid in by_node:
                by_node[nid]["plans"].append({
                    "plan_id": pl.get("plan_id"), "state": pl.get("state"),
                    "branch_id": pl.get("branch_id"),
                })
        for nid, b in by_node.items():
            for key, cap in (("steps", 30), ("dialog", 12), ("dispatches", 12), ("plans", 12)):
                b[key] = b[key][-cap:]
        return by_node

    def derive_dashboard(self, state=None, guard=None):
        state = state or self.store.load_json(self.store.path("state.json"), {})
        project = self.cfg.get("project", "DemoProject")
        ts = self.tree.get_tree_state(project)
        p_tree = self.tree.project(project)
        pd = self.plans.dashboard()
        pending = self.tree.pending_reviews(project, only_open=True)
        questions = self.human.pending_questions()
        view = self.ctx_mgr.store.load_json(self.ctx_mgr.compiled_path, {})
        cp = self.ctx_mgr.load_checkpoint()
        cur_snap = self.tree.load_snapshot(project, ts["current_node"]) or {}
        handoff_pending = self.tree.pending_handoff_branches(project)
        work = self._node_work(ts, pd, p_tree)
        nodes_with_work = [{**n, "work": work.get(n["node_id"], {})} for n in ts["nodes"]]
        dashboard = {
            "generated_at": now_iso(),
            "projects": [{
                "project": project,
                "view": "direction_tree",
                "root_node": ts["root_node"],
                "current_node": ts["current_node"],
                "current_branch": ts["current_branch"],
                "rollback_point": ts["rollback_point"],
                "key_node_count": ts["key_node_count"],
                "active_branch_count": ts["active_branch_count"],
                "pending_human_reviews": len(pending),
                "current_direction_statement": cur_snap.get("direction_statement"),
                "current_snapshot": {
                    "node_id": cur_snap.get("node_id"),
                    "parent_node_id": cur_snap.get("parent_node_id"),
                    "handoff": cur_snap.get("handoff"),
                    "parent_snapshot": cur_snap.get("parent_snapshot"),
                    "repo_tree_hash": (cur_snap.get("repo_state") or {}).get("tree_hash"),
                    "created_at": cur_snap.get("created_at"),
                    "decision_owner": cur_snap.get("decision_owner"),
                },
                "pending_handoff_branches": handoff_pending,
                "baseline_facts": (cp.get("facts") or [])[:30],
                "guard": guard or {"redline_ok": True, "non_disruptive": True},
                "tree": nodes_with_work,
                "plans": pd["plans"],
                "conflicts": pd["conflicts"] + self.tree_conflicts(ts),
                "direction_origin": (ts["nodes"][-1].get("decision_owner") if ts["nodes"] else "system"),
            }],
            "pending_human_items": [
                {"type": "handoff_review", "review_id": r["review_id"],
                 "handoff": r.get("handoff"), "node_id": r.get("candidate_node_id") or r["node_id"],
                 "branch_id": r.get("branch_id"), "selected_branch": r.get("selected_branch"),
                 "alternatives": r.get("alternatives") or [],
                 "parent_snapshot": r.get("parent_snapshot"),
                 "rollback_point": r["rollback_point"], "reason": r["key_node_reason"],
                 "context": r.get("context", "")}
                for r in handoff_pending
            ] + [
                {"type": "offline_branch_review", "review_id": r["review_id"],
                 "node_id": r["node_id"], "branch_id": r["branch_id"],
                 "rollback_point": r["rollback_point"], "reason": r["key_node_reason"]}
                for r in pending
                if not (r.get("handoff") == "--human-handoff"
                        and any(h.get("review_id") == r.get("review_id") for h in handoff_pending))
            ] + [
                {"type": "ask_human", "qid": q["qid"], "question": q["question"],
                 "alternatives": q["alternatives"]}
                for q in questions
            ],
            "context_budget": {
                "api_chars": view.get("used_chars", 0),
                "api_limit": view.get("budget", self.ctx_mgr.api_budget),
                "disk_chars": len(self.store.read_jsonl(self.ctx_mgr.raw_ledger)) * 500,
            },
            "state_summary": {
                "last_cycle_at": state.get("last_cycle_at"),
                "last_action_at": state.get("last_action_at"),
                "last_skip_reason": state.get("last_skip_reason"),
                "total_cycles": state.get("total_cycles", 0),
                "total_advances": state.get("total_advances", 0),
                "paused_until": state.get("paused_until"),
                "codex_activity": state.get("codex_activity"),
            },
        }
        self.store.write_json(self.dashboard_path, dashboard)
        return dashboard

    def tree_conflicts(self, tree_state):
        out = []
        for r in self.tree.pending_reviews(tree_state.get("project"), only_open=True):
            out.append({"type": "offline_provisional_branch", "branch_id": r["branch_id"],
                        "message": "离线自主方向待裁决，可确认、改选或回滚至 " + str(r["rollback_point"])})
        return out

    def innovation_space(self, ratio=0.20, total_cycles=0):
        if total_cycles <= 0:
            total_cycles = int(self.store.load_json(self.store.path("state.json"), {}).get("total_cycles", 0))
        data = self.store.load_json(self.innovation_path, {
            "exploration_ratio": ratio, "emergent_candidates": [], "used_explorations": 0,
        })
        data["cycle_budget"] = max(1, int(total_cycles * ratio))
        data["remaining"] = max(0, data["cycle_budget"] - int(data.get("used_explorations", 0)))
        self.store.write_json(self.innovation_path, data)
        return data

    def add_emergent(self, note, source="codex"):
        data = self.store.load_json(self.innovation_path, {
            "exploration_ratio": 0.20, "emergent_candidates": [], "used_explorations": 0,
        })
        rec = {"ts": now_iso(), "note": clip(note, 600), "source": source, "state": "pending_human_review"}
        if not any(x.get("note") == rec["note"] for x in data.get("emergent_candidates", [])):
            data.setdefault("emergent_candidates", []).append(rec)
            self.store.write_json(self.innovation_path, data)
            self.store.audit("emergent_candidate_recorded", note=clip(note, 200), ds_context_written=False)
        return rec
