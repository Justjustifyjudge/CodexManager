#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 方向环境树（稀疏关键节点分支 + 不可变父快照 + 可回滚）。

不变量：
  I12 仅「关键节点 K ∧ 互斥叙事/开发方向 M」同时成立才开枝；活跃枝 <= max_active_branches
  I13 先 freeze_snapshot(parent) 并 verify_rollback 再切换 current_branch，绝不原地改写父快照
  I14 离线自主开枝必写 pending_review；人回来可确认/改选/回滚，旧枝归档不删除
  A3 分支事务绝不执行 git reset、绝不覆盖实验数据或删除文件
"""
import re
from pathlib import Path

from store import clip, now_iso, tree_hash


DEFAULT_KEY_CRITERIA = [
    "阶段转换", "核心假设证伪", "评测口径重构", "叙事重定位", "跨项目重大取舍",
    "novelty", "重新定位", "证伪", "重构叙事", "paradigm", "reframe",
]


class DirectionTree:
    def __init__(self, store, cfg):
        self.store = store
        self.cfg = cfg
        dt = cfg.get("direction_tree", {})
        self.tree_path = store.path("direction_tree", "tree.json")
        self.nodes_dir = store.path("direction_tree", "nodes")
        self.pending_path = store.path("direction_tree", "pending_review.jsonl")
        self.rollback_path = store.path("direction_tree", "rollback_log.jsonl")
        self.max_active_branches = int(dt.get("max_active_branches", 2))
        self.max_key_nodes = int(dt.get("max_key_nodes_per_project", 12))
        self.freeze_first = bool(dt.get("freeze_parent_before_branch", True))
        self.verify_first = bool(dt.get("verify_rollback_before_switch", True))
        self.offline_pending = bool(dt.get("offline_branch_requires_pending_review", True))
        self.key_criteria = dt.get("key_node_criteria") or DEFAULT_KEY_CRITERIA
        self.require_exclusive = bool(dt.get("require_mutually_exclusive_narrative", True))

    # ---------- 索引 ----------
    def load(self):
        return self.store.load_json(self.tree_path, {"version": 4, "projects": {}})

    def save(self, obj):
        self.store.write_json(self.tree_path, obj)

    def project(self, name, create=True):
        t = self.load()
        p = t["projects"].get(name)
        if p is None and create:
            root_id = "n_000_root"
            p = {
                "project": name,
                "root_node": root_id,
                "current_node": root_id,
                "current_branch": None,
                "rollback_point": None,
                "key_node_count": 0,
                "nodes": [root_id],
                "parent_map": {},
                "branches": {},
            }
            t["projects"][name] = p
            self.save(t)
            self.freeze_snapshot(name, root_id, parent_node_id=None,
                                 key_node_reason="项目起点",
                                 direction_statement=f"{name} 初始方向",
                                 decision_owner="system", human_review_state="confirmed")
        else:
            p.setdefault("parent_map", {})
        return p

    def node_dir(self, project, node_id):
        return self.nodes_dir / project / node_id

    def snapshot_path(self, project, node_id):
        return self.node_dir(project, node_id) / "snapshot.json"

    def load_snapshot(self, project, node_id):
        return self.store.load_json(self.snapshot_path(project, node_id), None)

    # ---------- 关键节点与互斥方向判定 ----------
    def detect_key_node(self, evidence):
        """K 条件：返回 (is_key, reasons)。evidence 可为 dict 或文本。"""
        if isinstance(evidence, str):
            text = evidence
            flags = {}
        elif isinstance(evidence, dict):
            text = str(evidence.get("text") or "")
            flags = evidence.get("signals") or {}
            if isinstance(flags, list):
                flags = {str(x): True for x in flags}
        else:
            return False, ["evidence_invalid"]

        reasons = []
        for key, val in flags.items():
            if val and key in (
                "phase_transition", "hypothesis_falsified", "metric_reframe",
                "narrative_reframe", "cross_project_tradeoff",
            ):
                reasons.append("signal:" + key)
        for kw in self.key_criteria:
            if kw.lower() in text.lower():
                reasons.append("keyword:" + kw)
                if len(reasons) >= 4:
                    break
        return bool(reasons), list(dict.fromkeys(reasons))

    def validate_alternatives(self, alternatives):
        """M 条件：至少两个互斥的、独立叙事/开发方向。"""
        if not isinstance(alternatives, list) or len(alternatives) < 2:
            return False, "at_least_2_alternatives_required"
        exclusive = any(bool(a.get("mutually_exclusive")) for a in alternatives)
        if self.require_exclusive and not exclusive:
            return False, "mutually_exclusive_flag_missing"
        seen = set()
        for i, a in enumerate(alternatives):
            if not isinstance(a, dict):
                return False, f"alternative_{i}_not_object"
            bid = a.get("branch_id") or f"b_auto_{i}"
            if bid in seen:
                return False, "duplicate_branch_id"
            seen.add(bid)
            if not str(a.get("direction_statement", "")).strip():
                return False, f"alternative_{i}_missing_direction_statement"
            if a.get("direction_layer") not in ("narrative", "development", None):
                return False, f"alternative_{i}_invalid_direction_layer"
            if not a.get("acceptance_criteria"):
                return False, f"alternative_{i}_missing_acceptance_criteria"
        return True, "ok"

    def can_open_branch(self, project, key_reasons, alternatives):
        """准入判定：K ∧ M ∧ 稀疏上限。"""
        k_ok, k_reasons = self.detect_key_node(key_reasons)
        m_ok, m_reason = self.validate_alternatives(alternatives)
        if not k_ok:
            return False, {"reason": "not_key_node", "detail": k_reasons}
        if not m_ok:
            return False, {"reason": "not_mutually_exclusive_directions", "detail": m_reason}
        p = self.project(project)
        if int(p.get("key_node_count", 0)) >= self.max_key_nodes:
            return False, {"reason": "key_node_budget_exhausted", "detail": self.max_key_nodes}
        active = sum(1 for b in p.get("branches", {}).values() if b.get("state") == "active")
        if active >= self.max_active_branches:
            return False, {"reason": "active_branch_budget_exhausted", "detail": active}
        return True, {"key_reasons": k_reasons, "active_before": active}

    # ---------- 不可变快照 ----------
    def freeze_snapshot(self, project, node_id, parent_node_id, key_node_reason,
                        direction_statement, decision_owner="human",
                        human_review_state="confirmed", branches=None,
                        plan_ids=None, repo_root=None, doc_root=None):
        snap_path = self.snapshot_path(project, node_id)
        if snap_path.exists():
            # 已存在的父快照不可原地改写
            return self.load_snapshot(project, node_id), "existing_immutable"
        cfg_repo = repo_root or (self.cfg.get("direction_tree", {}).get("repo_root") or "./workspace")
        cfg_doc = doc_root or (self.cfg.get("direction_tree", {}).get("doc_root") or (str(cfg_repo) + "/paper"))
        snap = {
            "node_id": node_id,
            "project": project,
            "parent_node_id": parent_node_id,
            "created_at": now_iso(),
            "key_node_reason": clip(key_node_reason, 1000),
            "direction_statement": clip(direction_statement, 1000),
            "repo_state": {"root": cfg_repo, "tree_hash": tree_hash(cfg_repo) if Path(cfg_repo).exists() else "sha256:absent"},
            "doc_state": {"root": cfg_doc, "tree_hash": tree_hash(cfg_doc) if Path(cfg_doc).exists() else "sha256:absent"},
            "plan_ids": plan_ids or [],
            "decision_owner": decision_owner,
            "human_review_state": human_review_state,
            "rollback_point": parent_node_id,
            "branches": branches or [],
            "immutable": True,
        }
        self.store.write_json(snap_path, snap)
        return snap, "created"

    def verify_rollback(self, project, parent_node_id):
        snap = self.load_snapshot(project, parent_node_id)
        if not snap:
            return False, "parent_snapshot_missing"
        if not snap.get("immutable"):
            return False, "parent_snapshot_not_immutable"
        if not snap.get("rollback_point") and parent_node_id != "n_000_root":
            return False, "parent_rollback_point_missing"
        return True, "ok"

    # ---------- 分支事务 ----------
    def open_branch_transaction(self, project, key_node_reason, alternatives,
                                selected_branch_id, decision_owner="human",
                                key_reasons=None, repo_root=None, doc_root=None):
        """原子事务：freeze parent -> verify rollback -> create node/branches -> switch -> pending_review。"""
        p = self.project(project)
        ok, info = self.can_open_branch(project, key_reasons or key_node_reason, alternatives)
        if not ok:
            self.store.audit("branch_rejected", project=project, **info, ds_context_written=False)
            return {"ok": False, **info}
        dup = [a.get("branch_id") for a in alternatives if a.get("branch_id") in p.get("branches", {})]
        if dup:
            self.store.audit("branch_rejected_duplicate_id", project=project, branches=dup, ds_context_written=False)
            return {"ok": False, "reason": "branch_id_already_exists", "detail": dup}

        parent_id = p.get("current_node") or p["root_node"]
        if self.freeze_first and self.load_snapshot(project, parent_id) is None:
            node_list = p.get("nodes", [])
            idx = node_list.index(parent_id) if parent_id in node_list else -1
            parent_of_parent = node_list[idx - 1] if idx > 0 else None
            self.freeze_snapshot(
                project, parent_id,
                parent_node_id=parent_of_parent,
                key_node_reason="分支前冻结父环境",
                direction_statement="父节点方向",
                decision_owner="system", human_review_state="confirmed",
                repo_root=repo_root, doc_root=doc_root,
            )
        if self.verify_first:
            v_ok, v_reason = self.verify_rollback(project, parent_id)
            if not v_ok:
                self.store.audit("branch_rejected_rollback_verify", project=project,
                                 parent=parent_id, detail=v_reason, ds_context_written=False)
                return {"ok": False, "reason": "rollback_verify_failed", "detail": v_reason}

        node_id = f"n_{int(p['key_node_count']) + 1:03d}_" + re.sub(r"[^a-z0-9]+", "_", str(key_node_reason)[:24].lower()).strip("_") or f"n_{int(p['key_node_count']) + 1:03d}_key"
        # 确保唯一
        suffix = 1
        while self.load_snapshot(project, node_id):
            node_id = f"{node_id}_{suffix}"
            suffix += 1

        selected = next((a for a in alternatives if a.get("branch_id") == selected_branch_id), alternatives[0])
        is_offline = decision_owner == "manager_autonomous_offline"
        review_state = "pending" if (is_offline and self.offline_pending) else "confirmed"

        branches = []
        for a in alternatives:
            bid = a.get("branch_id")
            branches.append({
                "branch_id": bid,
                "direction_statement": a.get("direction_statement", ""),
                "direction_layer": a.get("direction_layer", "narrative"),
                "acceptance_criteria": a.get("acceptance_criteria", []),
                "mutually_exclusive": bool(a.get("mutually_exclusive")),
                "state": "active" if bid == selected.get("branch_id") else "frozen",
                "selected_offline": bool(is_offline and bid == selected.get("branch_id")),
                "score": a.get("score"),
            })

        snap, _ = self.freeze_snapshot(
            project, node_id, parent_node_id=parent_id,
            key_node_reason=key_node_reason,
            direction_statement=selected.get("direction_statement", ""),
            decision_owner=decision_owner, human_review_state=review_state,
            branches=branches, plan_ids=selected.get("plan_ids", []),
            repo_root=repo_root, doc_root=doc_root,
        )

        # 单事务更新索引
        t = self.load()
        p = t["projects"][project]
        p["current_node"] = node_id
        p["current_branch"] = selected.get("branch_id")
        p["rollback_point"] = parent_id
        p["key_node_count"] = int(p.get("key_node_count", 0)) + 1
        if node_id not in p["nodes"]:
            p["nodes"].append(node_id)
        p.setdefault("parent_map", {})[node_id] = parent_id
        for b in branches:
            p["branches"][b["branch_id"]] = {**b, "node_id": node_id}
        self.save(t)

        self.store.append_jsonl(self.rollback_path, {
            "ts": now_iso(), "project": project, "action": "branch_open",
            "from_node": parent_id, "to_node": node_id,
            "from_branch": None, "to_branch": selected.get("branch_id"),
            "decision_owner": decision_owner, "human_review_state": review_state,
            "rollback_point": parent_id, "reason": clip(key_node_reason, 400),
        })

        review_id = None
        if review_state == "pending":
            review_id = "r_" + now_iso().replace(":", "").replace("+", "_")
            self.store.append_jsonl(self.pending_path, {
                "review_id": review_id, "project": project, "node_id": node_id,
                "branch_id": selected.get("branch_id"), "alternatives": [b["branch_id"] for b in branches],
                "rollback_point": parent_id, "state": "pending",
                "created_at": now_iso(), "key_node_reason": clip(key_node_reason, 400),
                "direction_statement": selected.get("direction_statement", ""),
            })

        self.store.audit(
            "direction_branch_opened", project=project, node_id=node_id,
            parent_snapshot=parent_id, rollback_point=parent_id,
            selected_branch=selected.get("branch_id"), decision_owner=decision_owner,
            human_review_state=review_state, review_id=review_id,
            branches=[b["branch_id"] for b in branches], ds_context_written=False,
        )
        return {
            "ok": True, "node_id": node_id, "parent_node": parent_id,
            "rollback_point": parent_id, "selected_branch": selected.get("branch_id"),
            "decision_owner": decision_owner, "human_review_state": review_state,
            "review_id": review_id, "branches": branches,
        }

    # ---------- 人裁决与回滚 ----------
    def pending_reviews(self, project=None, only_open=True):
        recs = self.store.read_jsonl(self.pending_path)
        out = []
        for r in recs:
            if project and r.get("project") != project:
                continue
            if only_open and r.get("state") != "pending":
                continue
            out.append(r)
        return out

    def resolve_review(self, review_id, action="confirm", chosen_branch=None):
        """action: confirm | choose_other | rollback"""
        recs = self.store.read_jsonl(self.pending_path)
        target = None
        for r in recs:
            if r.get("review_id") == review_id:
                target = r
                break
        if not target or target.get("state") != "pending":
            return {"ok": False, "reason": "review_not_found_or_closed"}
        if action not in ("confirm", "choose_other", "rollback"):
            return {"ok": False, "reason": "invalid_action"}

        project = target["project"]
        node_id = target["node_id"]
        snap = self.load_snapshot(project, node_id)
        if not snap:
            return {"ok": False, "reason": "node_snapshot_missing"}

        if action == "rollback":
            result = self.rollback_to(project, target["rollback_point"], reason="human rejected offline branch")
        else:
            chosen = target["branch_id"] if action == "confirm" else chosen_branch
            branches = snap.get("branches", [])
            if not any(b.get("branch_id") == chosen for b in branches):
                return {"ok": False, "reason": "chosen_branch_not_in_node"}
            t = self.load()
            p = t["projects"][project]
            p["current_branch"] = chosen
            for bid in p.get("branches", {}):
                if bid in [b["branch_id"] for b in branches]:
                    p["branches"][bid]["state"] = "active" if bid == chosen else "archived"
            self.save(t)
            result = {"ok": True, "project": project, "node_id": node_id, "current_branch": chosen,
                      "archived_branches": [b["branch_id"] for b in branches if b["branch_id"] != chosen]}

        for r in recs:
            if r.get("review_id") == review_id:
                r["state"] = "confirmed" if action != "rollback" else "rolled_back"
                r["resolved_at"] = now_iso()
                r["resolution"] = action
                r["chosen_branch"] = chosen_branch if action == "choose_other" else (target["branch_id"] if action == "confirm" else None)
        self.store.atomic_write(self.pending_path, "\n".join(
            __import__("json").dumps(r, ensure_ascii=False) for r in recs
        ) + ("\n" if recs else ""))
        # 同步更新节点快照的 review_state（只改状态字段，不改方向/哈希内容）
        snap["human_review_state"] = "confirmed" if action != "rollback" else "rolled_back"
        self.store.write_json(self.snapshot_path(project, node_id), snap)
        self.store.audit("direction_review_resolved", review_id=review_id,
                         project=project, action=action, result=result, ds_context_written=False)
        return result

    # ---------- 分支交接：--human-handoff / --manager-handoff ----------
    def open_handoff_branch(self, project, key_node_reason, alternatives,
                            handoff="--human-handoff", selected_branch=None,
                            context="", repo_root=None, doc_root=None):
        """分支处先冻结父快照；human 阻塞待人裁决，manager 自动选方向推进。"""
        if handoff not in ("--human-handoff", "--manager-handoff"):
            return {"ok": False, "reason": "invalid_handoff", "detail": handoff}
        if not alternatives:
            return {"ok": False, "reason": "no_alternatives"}
        p = self.project(project)
        ok, info = self.can_open_branch(project, key_node_reason, alternatives)
        if not ok:
            self.store.audit("branch_rejected", project=project, handoff=handoff, **info,
                             ds_context_written=False)
            return {"ok": False, handoff: True, **info}

        parent_id = p.get("current_node") or p["root_node"]
        parent_snap = self.load_snapshot(project, parent_id)
        parent_created = False
        if parent_snap is None:
            idx = (p.get("nodes") or []).index(parent_id) if parent_id in (p.get("nodes") or []) else -1
            grand = p["nodes"][idx - 1] if idx > 0 else None
            parent_snap, _state = self.freeze_snapshot(
                project, parent_id, parent_node_id=grand,
                key_node_reason="分支前冻结父环境",
                direction_statement=(self.load_snapshot(project, grand) or {}).get("direction_statement", "父节点方向")
                if grand else "项目起点",
                decision_owner="system", human_review_state="confirmed",
                repo_root=repo_root, doc_root=doc_root,
            )
            parent_created = True
        v_ok, v_reason = self.verify_rollback(project, parent_id)
        if not v_ok:
            return {"ok": False, "reason": "rollback_verify_failed", "detail": v_reason}

        selected = next((a for a in alternatives if a.get("branch_id") == selected_branch), alternatives[0])
        node_id = f"n_{int(p['key_node_count']) + 1:03d}_" + (
            re.sub(r"[^a-z0-9]+", "_", str(key_node_reason)[:24].lower()).strip("_") or "handoff")
        suffix = 1
        while self.load_snapshot(project, node_id):
            node_id = f"{node_id}_{suffix}"
            suffix += 1
        branches = [{
            "branch_id": a.get("branch_id"),
            "direction_statement": a.get("direction_statement", ""),
            "direction_layer": a.get("direction_layer", "narrative"),
            "acceptance_criteria": a.get("acceptance_criteria", []),
            "mutually_exclusive": bool(a.get("mutually_exclusive")),
            "state": ("active" if handoff == "--manager-handoff" and a.get("branch_id") == selected.get("branch_id")
                      else ("candidate" if handoff == "--human-handoff" else "frozen")),
            "score": a.get("score"),
        } for a in alternatives]

        parent_info = {
            "node_id": parent_id, "created_at": parent_snap.get("created_at"),
            "tree_hash": (parent_snap.get("repo_state") or {}).get("tree_hash"),
            "doc_hash": (parent_snap.get("doc_state") or {}).get("tree_hash"),
            "frozen_now": parent_created,
        }

        if handoff == "--human-handoff":
            review_id = "r_" + now_iso().replace(":", "").replace("+", "_")
            rec = {
                "review_id": review_id, "project": project, "state": "pending",
                "handoff": "--human-handoff", "created_at": now_iso(),
                "node_id": node_id, "candidate_node_id": node_id,
                "branch_id": selected.get("branch_id"),
                "selected_branch": selected.get("branch_id"),
                "alternatives": branches, "rollback_point": parent_id,
                "parent_snapshot": parent_info,
                "key_node_reason": clip(key_node_reason, 400),
                "direction_statement": selected.get("direction_statement", ""),
                "context": clip(context, 1200),
            }
            self.store.append_jsonl(self.pending_path, rec)
            self.store.audit("handoff_branch_blocked", project=project, review_id=review_id,
                             handoff=handoff, parent=parent_id, candidate=node_id,
                             parent_tree_hash=parent_info["tree_hash"], ds_context_written=False)
            return {"ok": True, "handoff": handoff, "blocked": True, "review_id": review_id,
                    "parent_node": parent_id, "candidate_node": node_id,
                    "parent_snapshot": parent_info, "selected_branch": selected.get("branch_id"),
                    "branches": branches}

        # --manager-handoff：保存快照后自动选择一个方向推进
        snap, _state = self.freeze_snapshot(
            project, node_id, parent_node_id=parent_id,
            key_node_reason=key_node_reason,
            direction_statement=selected.get("direction_statement", ""),
            decision_owner="manager_handoff", human_review_state="confirmed",
            branches=branches, plan_ids=selected.get("plan_ids", []),
            repo_root=repo_root, doc_root=doc_root,
        )
        snap["handoff"] = "--manager-handoff"
        snap["parent_snapshot"] = parent_info
        self.store.write_json(self.snapshot_path(project, node_id), snap)
        t = self.load()
        p = t["projects"][project]
        p["current_node"] = node_id
        p["current_branch"] = selected.get("branch_id")
        p["rollback_point"] = parent_id
        p["key_node_count"] = int(p.get("key_node_count", 0)) + 1
        if node_id not in p["nodes"]:
            p["nodes"].append(node_id)
        p.setdefault("parent_map", {})[node_id] = parent_id
        for b in branches:
            p["branches"][b["branch_id"]] = {**b, "node_id": node_id}
        self.save(t)
        self.store.append_jsonl(self.rollback_path, {
            "ts": now_iso(), "project": project, "action": "branch_open",
            "from_node": parent_id, "to_node": node_id,
            "to_branch": selected.get("branch_id"),
            "decision_owner": "manager_handoff", "human_review_state": "confirmed",
            "handoff": "--manager-handoff", "rollback_point": parent_id,
            "parent_tree_hash": parent_info["tree_hash"],
            "reason": clip(key_node_reason, 400),
        })
        self.store.audit("handoff_branch_auto_advanced", project=project, node_id=node_id,
                         handoff=handoff, parent=parent_id, selected=selected.get("branch_id"),
                         parent_tree_hash=parent_info["tree_hash"], ds_context_written=False)
        return {"ok": True, "handoff": handoff, "blocked": False, "node_id": node_id,
                "parent_node": parent_id, "parent_snapshot": parent_info,
                "selected_branch": selected.get("branch_id"), "branches": branches}

    def confirm_handoff_review(self, review_id, chosen_branch=None):
        """人裁决 --human-handoff 阻塞项：从已冻结父快照落地选定分支。"""
        recs = self.store.read_jsonl(self.pending_path)
        target = next((r for r in recs if r.get("review_id") == review_id and r.get("state") == "pending"), None)
        if not target or target.get("handoff") != "--human-handoff":
            return {"ok": False, "reason": "handoff_review_not_found"}
        branches = target.get("alternatives") or []
        chosen = chosen_branch or target.get("selected_branch") or (branches[0].get("branch_id") if branches else None)
        chosen_rec = next((b for b in branches if b.get("branch_id") == chosen), None)
        if not chosen_rec:
            return {"ok": False, "reason": "chosen_branch_not_in_review"}

        project = target["project"]
        node_id = target.get("candidate_node_id") or target.get("node_id")
        parent_id = target["rollback_point"]
        final_branches = [{**b, "state": "active" if b.get("branch_id") == chosen else "frozen"} for b in branches]
        self.freeze_snapshot(
            project, node_id, parent_node_id=parent_id,
            key_node_reason=target.get("key_node_reason", ""),
            direction_statement=chosen_rec.get("direction_statement", ""),
            decision_owner="human_confirmed", human_review_state="confirmed",
            branches=final_branches, repo_root=(self.cfg.get("direction_tree") or {}).get("repo_root"),
            doc_root=(self.cfg.get("direction_tree") or {}).get("doc_root"),
        )
        snap = self.load_snapshot(project, node_id)
        snap["handoff"] = "--human-handoff"
        snap["parent_snapshot"] = target.get("parent_snapshot")
        self.store.write_json(self.snapshot_path(project, node_id), snap)

        t = self.load()
        p = t["projects"][project]
        p["current_node"] = node_id
        p["current_branch"] = chosen
        p["rollback_point"] = parent_id
        p["key_node_count"] = int(p.get("key_node_count", 0)) + 1
        if node_id not in p["nodes"]:
            p["nodes"].append(node_id)
        p.setdefault("parent_map", {})[node_id] = parent_id
        for b in final_branches:
            p["branches"][b["branch_id"]] = {**b, "node_id": node_id}
        self.save(t)
        self.store.append_jsonl(self.rollback_path, {
            "ts": now_iso(), "project": project, "action": "branch_open",
            "from_node": parent_id, "to_node": node_id, "to_branch": chosen,
            "decision_owner": "human_confirmed", "human_review_state": "confirmed",
            "handoff": "--human-handoff", "rollback_point": parent_id,
            "reason": clip(target.get("key_node_reason", ""), 400),
        })
        for r in recs:
            if r.get("review_id") == review_id:
                r["state"] = "confirmed"
                r["resolved_at"] = now_iso()
                r["resolution"] = "human_confirm"
                r["chosen_branch"] = chosen
        self.store.atomic_write(self.pending_path, "\n".join(
            __import__("json").dumps(r, ensure_ascii=False) for r in recs) + ("\n" if recs else ""))
        self.store.audit("handoff_review_resolved", review_id=review_id, chosen=chosen,
                         node_id=node_id, ds_context_written=False)
        return {"ok": True, "review_id": review_id, "node_id": node_id,
                "chosen_branch": chosen, "rollback_point": parent_id}

    def reject_handoff_review(self, review_id, reason="human rejected"):
        recs = self.store.read_jsonl(self.pending_path)
        hit = False
        for r in recs:
            if r.get("review_id") == review_id and r.get("state") == "pending":
                r["state"] = "rolled_back"
                r["resolved_at"] = now_iso()
                r["resolution"] = "human_reject"
                r["reject_reason"] = clip(reason, 300)
                hit = True
        if not hit:
            return {"ok": False, "reason": "handoff_review_not_found"}
        self.store.atomic_write(self.pending_path, "\n".join(
            __import__("json").dumps(r, ensure_ascii=False) for r in recs) + ("\n" if recs else ""))
        self.store.audit("handoff_review_rejected", review_id=review_id, ds_context_written=False)
        return {"ok": True, "review_id": review_id, "state": "rolled_back"}

    def pending_handoff_branches(self, project=None):
        return [r for r in self.store.read_jsonl(self.pending_path)
                if r.get("state") == "pending" and r.get("handoff") == "--human-handoff"
                and (project is None or r.get("project") == project)]

    def rollback_to(self, project, node_id, reason="human directive"):
        """恢复治理视角：current_node/current_branch/rollback_point；绝不执行 git reset。"""
        snap = self.load_snapshot(project, node_id)
        if not snap:
            return {"ok": False, "reason": "target_snapshot_missing", "node_id": node_id}
        t = self.load()
        p = t["projects"].get(project)
        if not p:
            return {"ok": False, "reason": "project_missing"}
        old = {"node": p.get("current_node"), "branch": p.get("current_branch")}
        p["current_node"] = node_id
        p["rollback_point"] = snap.get("rollback_point")
        active_b = [b for b in snap.get("branches", []) if b.get("state") == "active"]
        p["current_branch"] = active_b[0]["branch_id"] if active_b else None
        # 旧枝归档保留，不删除
        for bid, b in p.get("branches", {}).items():
            if b.get("node_id") == node_id:
                b["state"] = "active" if bid == p["current_branch"] else "frozen"
            elif b.get("state") == "active":
                b["state"] = "archived"
        self.save(t)
        self.store.append_jsonl(self.rollback_path, {
            "ts": now_iso(), "project": project, "action": "rollback_to",
            "from_node": old["node"], "from_branch": old["branch"],
            "to_node": node_id, "to_branch": p["current_branch"], "reason": clip(reason, 400),
            "git_reset_executed": False,
        })
        self.store.audit("direction_rolled_back", project=project, from_node=old["node"],
                         to_node=node_id, git_reset_executed=False, ds_context_written=False)
        return {
            "ok": True, "project": project, "from_node": old["node"], "to_node": node_id,
            "to_branch": p["current_branch"], "direction_statement": snap.get("direction_statement"),
            "git_reset_executed": False,
            "manual_code_checklist": [
                "确认仓库当前 commit 与目标快照 repo_state.tree_hash 的差异",
                "由人决定是否执行 git checkout / 恢复实验配置（Manager 不自动执行）",
            ],
        }

    # ---------- 派生视图 ----------
    def align_existing_linear(self, project):
        """把已存在的基线节点按编号串成父子链并对齐当前节点；绝不原地改写不可变快照。"""
        t = self.load()
        p = t["projects"].get(project)
        if not p:
            return {"ok": False, "reason": "project_not_found"}
        nodes = sorted(nid for nid in (p.get("nodes") or []) if nid != p["root_node"])
        pm = p.setdefault("parent_map", {})
        nt = p.setdefault("node_turns", {})
        cp = self.store.load_json(self.store.path("context", "checkpoint.json"), {}) or {}
        init_turn = str((cp.get("init_baseline") or {}).get("turn_id") or "")
        prev = p["root_node"]
        for nid in nodes:
            pm[nid] = prev
            if init_turn:
                nt.setdefault(nid, init_turn)
            prev = nid
        p["key_node_count"] = len(nodes)
        self.save(t)
        if nodes:
            return self.align_current_node(project, prev, reason="历史基线节点串联与当前节点对齐")
        return {"ok": True, "current_node": p["root_node"], "rollback_point": p.get("rollback_point")}

    def align_current_node(self, project, node_id, rollback_point=None, reason="当前节点对齐"):
        """把 current_node 对齐到已存在且有不可变快照的节点（不执行 git reset、不开枝）。"""
        t = self.load()
        p = t["projects"].get(project)
        if not p or node_id not in (p.get("nodes") or []):
            return {"ok": False, "reason": "node_not_found"}
        if not self.load_snapshot(project, node_id):
            return {"ok": False, "reason": "snapshot_missing"}
        parent = p.get("parent_map", {}).get(node_id)
        if parent is None:
            parent = (self.load_snapshot(project, node_id) or {}).get("parent_node_id")
        p["current_node"] = node_id
        p["rollback_point"] = rollback_point if rollback_point is not None else parent
        p.setdefault("parent_map", {})
        self.save(t)
        self.store.audit("current_node_aligned", project=project, node_id=node_id,
                         rollback_point=p["rollback_point"], reason=clip(reason, 300),
                         ds_context_written=False)
        return {"ok": True, "current_node": node_id, "rollback_point": p["rollback_point"]}

    def branch_scope(self, project):
        p = self.project(project)
        snap = self.load_snapshot(project, p.get("current_node") or p["root_node"])
        return {
            "project": project,
            "current_node": p.get("current_node"),
            "current_branch": p.get("current_branch"),
            "rollback_point": p.get("rollback_point"),
            "direction_statement": (snap or {}).get("direction_statement"),
            "human_review_state": (snap or {}).get("human_review_state"),
            "decision_owner": (snap or {}).get("decision_owner"),
            "branches": (snap or {}).get("branches", []),
        }

    def get_tree_state(self, project):
        p = self.project(project)
        nodes = []
        for nid in p.get("nodes", []):
            s = self.load_snapshot(project, nid)
            if not s:
                continue
            nodes.append({
                "node_id": nid,
                "kind": "root" if nid == p["root_node"] else "key_node",
                "parent_node_id": p.get("parent_map", {}).get(nid, s.get("parent_node_id")),
                "reason": s.get("key_node_reason"),
                "direction_statement": s.get("direction_statement"),
                "decision_owner": s.get("decision_owner"),
                "human_review_state": s.get("human_review_state"),
                "rollback_point": s.get("rollback_point"),
                "created_at": s.get("created_at"),
                "handoff": s.get("handoff"),
                "parent_snapshot": s.get("parent_snapshot"),
                "repo_tree_hash": (s.get("repo_state") or {}).get("tree_hash"),
                "branches": s.get("branches", []),
            })
        return {
            "project": project,
            "root_node": p["root_node"],
            "current_node": p.get("current_node"),
            "current_branch": p.get("current_branch"),
            "rollback_point": p.get("rollback_point"),
            "key_node_count": p.get("key_node_count", 0),
            "active_branch_count": sum(1 for b in p.get("branches", {}).values() if b.get("state") == "active"),
            "pending_human_reviews": len(self.pending_reviews(project, only_open=True)),
            "nodes": nodes,
        }
