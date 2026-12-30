#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 多方案台账（执行层，隶属于方向枝）。

状态机：candidate -> active -> paused -> done | archived | superseded
关系：alternative / complementary / dependency / conflict / cross_branch
primary 仅由人指定；人离线且旧 primary 随枝失效时标 provisional。
"""
from store import clip, now_iso

VALID_STATES = {"candidate", "active", "paused", "done", "archived", "superseded"}
VALID_RELATIONS = {"alternative", "complementary", "dependency", "conflict", "cross_branch"}


class PlanRegistry:
    def __init__(self, store, cfg):
        self.store = store
        self.cfg = cfg
        self.registry_path = store.path("plans", "registry.json")
        self.plans_dir = store.path("plans")

    def load(self):
        return self.store.load_json(self.registry_path, {"version": 4, "plans": {}, "primary": None})

    def save(self, reg):
        self.store.write_json(self.registry_path, reg)

    def add_plan(self, plan, authority="human"):
        if authority != "human":
            return {"ok": False, "reason": "primary_or_plan_creation_is_human_only"}
        pid = plan.get("plan_id")
        if not pid:
            return {"ok": False, "reason": "plan_id_required"}
        reg = self.load()
        if pid in reg["plans"]:
            return {"ok": False, "reason": "plan_already_exists"}
        rec = {
            "plan_id": pid,
            "branch_id": plan.get("branch_id"),
            "direction_layer": plan.get("direction_layer", "execution"),
            "title": plan.get("title", pid),
            "hypothesis": plan.get("hypothesis", ""),
            "state": plan.get("state", "candidate"),
            "priority": plan.get("priority", "P2"),
            "primary": bool(plan.get("primary", False)),
            "direction_owner": "human",
            "autonomy": plan.get("autonomy", "A0"),
            "acceptance_criteria": plan.get("acceptance_criteria", []),
            "criteria_verified": [],
            "relations": plan.get("relations", []),
            "resources": plan.get("resources", {}),
            "evidence": plan.get("evidence", []),
            "last_progress": plan.get("last_progress", ""),
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        if rec["state"] not in VALID_STATES:
            return {"ok": False, "reason": "invalid_state"}
        for r in rec["relations"]:
            if r.get("type") not in VALID_RELATIONS:
                return {"ok": False, "reason": "invalid_relation", "type": r.get("type")}
        reg["plans"][pid] = rec
        if rec["primary"] or not reg.get("primary"):
            reg["primary"] = pid
        self.save(reg)
        self.store.audit("plan_added", plan_id=pid, branch_id=rec["branch_id"], authority=authority, ds_context_written=False)
        return {"ok": True, "plan": rec}

    def set_state(self, plan_id, state):
        if state not in VALID_STATES:
            return {"ok": False, "reason": "invalid_state"}
        reg = self.load()
        p = reg["plans"].get(plan_id)
        if not p:
            return {"ok": False, "reason": "plan_not_found"}
        old = p["state"]
        p["state"] = state
        p["updated_at"] = now_iso()
        self.save(reg)
        self.store.audit("plan_state_changed", plan_id=plan_id, old=old, new=state, ds_context_written=False)
        return {"ok": True, "plan_id": plan_id, "old": old, "new": state}

    def set_primary(self, plan_id, authority="human", provisional=False):
        if authority != "human" and not provisional:
            return {"ok": False, "reason": "primary_owner_is_human"}
        reg = self.load()
        if plan_id not in reg["plans"]:
            return {"ok": False, "reason": "plan_not_found"}
        old = reg.get("primary")
        for pid, p in reg["plans"].items():
            p["primary"] = (pid == plan_id)
            if pid == plan_id:
                p["provisional_primary"] = bool(provisional)
                p["updated_at"] = now_iso()
        reg["primary"] = plan_id
        self.save(reg)
        self.store.audit("plan_primary_changed", old=old, new=plan_id,
                         authority=authority, provisional=provisional, ds_context_written=False)
        return {"ok": True, "old": old, "new": plan_id, "provisional": provisional}

    def verify_criterion(self, plan_id, criterion, evidence=""):
        """验收条目由只读证据驱动；写入 verified 列表，完成度由此推导。"""
        reg = self.load()
        p = reg["plans"].get(plan_id)
        if not p:
            return {"ok": False, "reason": "plan_not_found"}
        if criterion not in p.get("acceptance_criteria", []):
            return {"ok": False, "reason": "criterion_not_in_plan"}
        verified = p.setdefault("criteria_verified", [])
        if not any(v.get("criterion") == criterion for v in verified):
            verified.append({"criterion": criterion, "evidence": clip(evidence, 400), "ts": now_iso()})
            p["updated_at"] = now_iso()
            self.save(reg)
            self.store.audit("criterion_verified", plan_id=plan_id, criterion=clip(criterion, 200),
                             evidence=clip(evidence, 200), ds_context_written=False)
        return {"ok": True, "criteria_done": len(verified), "criteria_total": len(p["acceptance_criteria"])}

    def conflicts(self, branch_id=None):
        reg = self.load()
        plans = reg["plans"]
        active = {pid: p for pid, p in plans.items() if p.get("state") == "active" and
                  (branch_id is None or p.get("branch_id") == branch_id)}
        out = []
        for pid, p in active.items():
            for rel in p.get("relations", []):
                to = rel.get("to")
                rt = rel.get("type")
                if to not in active:
                    continue
                if rt in ("alternative", "conflict", "cross_branch"):
                    out.append({"a": pid, "b": to, "type": rt,
                                "message": f"{rt}: {pid} 与 {to} 同时 active，注意资源与方向冲突"})
                elif rt == "dependency" and active[to].get("state") == "active":
                    out.append({"a": pid, "b": to, "type": "dependency",
                                "message": f"dependency: {pid} 依赖 {to}，请确认执行顺序"})
        return out

    def plan_ids_for_branch(self, branch_id):
        reg = self.load()
        return [pid for pid, p in reg["plans"].items() if p.get("branch_id") == branch_id]

    def dashboard(self, branch_id=None):
        reg = self.load()
        items = []
        for pid, p in reg["plans"].items():
            if branch_id and p.get("branch_id") != branch_id:
                continue
            total = len(p.get("acceptance_criteria", []))
            done = len(p.get("criteria_verified", []))
            items.append({
                "plan_id": pid, "title": p.get("title"), "branch_id": p.get("branch_id"),
                "state": p.get("state"), "primary": bool(p.get("primary")),
                "provisional_primary": bool(p.get("provisional_primary")),
                "autonomy": p.get("autonomy"),
                "criteria_done": done, "criteria_total": total,
                "completion": f"{done}/{total}",
                "last_progress": p.get("last_progress", ""),
            })
        return {"primary": reg.get("primary"), "plans": items, "conflicts": self.conflicts(branch_id)}
