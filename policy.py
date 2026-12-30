#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 授权策略：A0 全托管 / A1 报备 / A2 在线协商或离线临时自治 / A3 红线硬拦。"""
import re

from store import clip, now_iso

A3_PATTERNS = [
    r"\brm\s+-rf\b", r"\bgit\s+reset\s+--hard\b", r"\bkill\s+-9\b",
    r"\bchmod\s+777\b", r"\bDROP\s+TABLE\b", r"(?:篡改|轮换|更换)\s*(?:api[_-]?key|密钥|凭据)",
    r"(?:对外发布|push\s+--force|删除实验数据|覆盖实验数据)",
]


class Policy:
    def __init__(self, store, cfg):
        self.store = store
        self.cfg = cfg
        au = cfg.get("autonomy", {})
        self.a0_max_minutes = float(au.get("a0_max_minutes", 60))
        self.a0_min_confidence = float(au.get("a0_min_confidence", 0.70))
        self.a2_min_confidence = 0.60
        self.offline_autonomy = bool(au.get("offline_provisional_autonomy", True))
        self.redlines = au.get("a3_redlines", [])
        self.extra_patterns = au.get("a3_patterns", [])

    def check_redline(self, text, explicit=False):
        if explicit:
            return "explicit_a3_flag"
        s = str(text or "")
        for pat in A3_PATTERNS + self.extra_patterns:
            m = re.search(pat, s, re.I)
            if m:
                return m.group(0)
        return None

    def evaluate(self, decision, effective_direction, tree=None, project="DemoProject", guard=None):
        """返回授权判定，供 kernel 执行。"""
        text = f"{decision.get('next_instruction', '')} {decision.get('reason', '')}"
        redline = self.check_redline(text, explicit=bool(decision.get("redline") or decision.get("a3_flag")))
        if redline:
            return {"level": "A3", "action": "block", "reason": "红线硬拦: " + str(redline),
                    "human_online": effective_direction.get("human_online")}

        # 人的绝对覆盖：若当前方向与人的最新 directive 冲突，标 to_be_corrected（绝不 kill）
        conflicts = self.override_conflicts(effective_direction)
        if conflicts:
            self.store.audit("override_conflict_marked", conflicts=conflicts,
                             action="correct_in_next_dispatch_only", kill_executed=False, ds_context_written=False)

        conf = float(decision.get("confidence", 0.8) or 0.8)
        est_min = float(decision.get("estimated_minutes", 30) or 30)
        reversible = bool(decision.get("reversible", True))
        alternatives = decision.get("alternatives") or []
        key_node = bool(decision.get("key_node") or decision.get("direction_change"))

        a2_needed = (
            decision.get("decision") == "ask_human"
            or key_node
            or conf < self.a2_min_confidence
            or bool(decision.get("loop_guard"))
            or bool(decision.get("exploration"))
        )

        if a2_needed:
            online = bool(effective_direction.get("human_online"))
            admissible = False
            info = {}
            if tree is not None and alternatives:
                admissible, info = tree.can_open_branch(project, decision.get("key_reasons") or decision.get("reason", ""), alternatives)
            if not online and self.offline_autonomy and admissible and tree is not None:
                return {"level": "A2", "action": "offline_branch", "human_online": False,
                        "reason": "关键节点互斥方向 + 人离线超时 → 临时方向自治（冻结父快照 + 待裁决）",
                        "alternatives": alternatives,
                        "selected_branch": decision.get("selected_branch") or alternatives[0].get("branch_id")}
            if not online and not admissible and alternatives:
                self.store.audit("offline_autonomy_declined", detail=info,
                                 reason="准入条件或稀疏预算不满足，降级 hold 不擅自开枝", ds_context_written=False)
                return {"level": "A2", "action": "hold", "human_online": False,
                        "reason": "离线自治准入未通过: " + str(info)}
            return {"level": "A2", "action": "ask_human", "human_online": online,
                    "reason": "方向变更/关键节点/实质分歧，必须停下来与人协商",
                    "alternatives": alternatives}

        if conf >= self.a0_min_confidence and est_min <= self.a0_max_minutes and reversible and not decision.get("resource_tier_change"):
            level = "A0"
        else:
            level = "A1"
        if guard and not guard.get("redline_ok", True):
            return {"level": level, "action": "hold", "reason": "护栏红线不满足，降级 hold 并报备",
                    "guard": guard}
        return {"level": level, "action": "advance", "human_online": effective_direction.get("human_online"),
                "reason": decision.get("reason", ""),
                "report_only": level == "A1"}

    def override_conflicts(self, effective_direction):
        om = effective_direction.get("override_map", {}) or {}
        cur = effective_direction.get("current_branch")
        out = []
        for key, text in om.items():
            if key.startswith("branch:") and cur and key.split(":", 1)[1] == cur:
                out.append({"override": key, "text": clip(text, 200), "mark": "to_be_corrected"})
            if key.startswith("autonomy:") and "exploration" in key:
                out.append({"override": key, "text": clip(text, 200), "mark": "exploration_suspended"})
        return out
