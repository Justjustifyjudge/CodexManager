#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 四层上下文、32k 编译视图、三级 compact 与预算自调优。

层与通道（全部独立存盘，不破坏 I0）：
  H  human_dialog.jsonl              人机会话，只追加
  T  direction_tree/                 方向快照与回滚点，不可变
  E  execution_profile.json / plans/registry.json / dashboard.json   护栏与执行派生
  L0 raw_ledger.jsonl / raw_digests.jsonl   无损账本，1M+
  L1 checkpoint.json                 结构化事实，2-6KB，归档可回滚
  L2 recent_turns.json               最近轮次明细，软预算 80k
  L3 compiled_view.json              实际注入 DS1214 的 messages，硬预算 32k
"""
from copy import deepcopy
from pathlib import Path

from store import clip, now_iso


DEFAULT_SEGMENTS = {
    "system": 2000,
    "human_directives": 4000,
    "direction_tree_state": 3000,
    "checkpoint": 5000,
    "recent_turns": 8000,
    "tool_observations": 5000,
    "cycle_digest": 5000,
}

SYSTEM_PROMPT = """你是 ManagerAgent v4 体系中的 DS1214 托管判断者，协助监督 Codex 推进项目。
权限边界：人对方向有绝对权威；你在 A0/A1 边界内拥有真实托管判断力，可自主选择执行顺序与常规排障；
处于关键节点且出现互斥的 A/B 叙事或开发方向时，结构化提出 alternatives；不得越过 A3 红线。
只输出严格 JSON，不要 Markdown 代码块、不要额外解释文字。"""


class ContextManager:
    def __init__(self, store, cfg):
        self.store = store
        self.cfg = cfg
        ctx_cfg = cfg.get("context", {})
        self.api_budget = int(ctx_cfg.get("api_budget_chars", 32000))
        self.api_budget_min = int(ctx_cfg.get("api_budget_min_chars", 12000))
        self.disk_max = int(ctx_cfg.get("disk_max_chars", 1048576))
        self.segments = dict(DEFAULT_SEGMENTS)
        self.segments.update(ctx_cfg.get("segments", {}))
        self.autotune_state_path = store.path("context", "budget_state.json")

    # ---------- 路径 ----------
    @property
    def raw_ledger(self):
        return self.store.path("context", "raw_ledger.jsonl")

    @property
    def raw_digests(self):
        return self.store.path("context", "raw_digests.jsonl")

    @property
    def checkpoint_path(self):
        return self.store.path("context", "checkpoint.json")

    @property
    def archive_dir(self):
        return self.store.path("context", "checkpoint_archive")

    @property
    def recent_path(self):
        return self.store.path("context", "recent_turns.json")

    @property
    def compiled_path(self):
        return self.store.path("context", "compiled_view.json")

    # ---------- 加载/保存 ----------
    def load_checkpoint(self):
        return self.store.load_json(self.checkpoint_path, {
            "version": 1, "created_at": now_iso(),
            "facts": [], "human_directives": [], "active_plans": [],
            "current_branch": None, "rollback_point": None, "superseded": [],
        })

    def save_checkpoint(self, cp):
        self.store.write_json(self.checkpoint_path, cp)

    def load_recent(self):
        return self.store.load_json(self.recent_path, {"turns": []})

    def save_recent(self, obj):
        self.store.write_json(self.recent_path, obj)

    def append_raw(self, rec, digest=None):
        self.store.append_jsonl(self.raw_ledger, rec)
        if digest is not None:
            self.store.append_jsonl(self.raw_digests, digest)

    def append_turn(self, turn):
        obj = self.load_recent()
        turns = obj.get("turns", [])
        turns.append(turn)
        soft_chars = int(self.cfg.get("context", {}).get("recent_turns", {}).get("soft_chars", 80000))
        while turns and len(clip("\n".join(str(t) for t in turns), soft_chars * 2)) > soft_chars:
            turns.pop(0)
        obj["turns"] = turns
        self.save_recent(obj)

    # ---------- 未结案方向保护 ----------
    def has_unresolved_direction(self, tree_state=None, human_directives=None):
        cp = self.load_checkpoint()
        if human_directives is None:
            human_directives = cp.get("human_directives", [])
        for d in human_directives:
            if isinstance(d, dict) and d.get("status") == "active":
                return True
            if isinstance(d, str) and d.strip():
                return True
        if tree_state and tree_state.get("pending_human_reviews"):
            return True
        pending_file = self.store.path("direction_tree", "pending_review.jsonl")
        if pending_file.exists():
            for rec in self.store.read_jsonl(pending_file):
                if rec.get("state") in ("pending", None):
                    return True
        return False

    # ---------- L3 编译视图 ----------
    def segment_limits(self):
        usage = self.store.load_json(self.autotune_state_path, {})
        scale = float(usage.get("scale", 1.0))
        scale = max(0.4, min(1.0, scale))
        total = max(self.api_budget_min, int(self.api_budget * scale))
        segs = deepcopy(self.segments)
        # 按比例缩放到总预算
        base = sum(segs.values()) or 1
        for k in segs:
            segs[k] = max(300, int(segs[k] * total / base))
        return segs

    def record_usage(self, used_chars):
        """预算自动调优：连续 3 轮 >75% 则下调 10%，低于 45% 缓慢回升。"""
        at = (self.cfg.get("context", {}) or {}).get("budget_autotune", {})
        if not at.get("enabled", True):
            return
        st = self.store.load_json(self.autotune_state_path, {"scale": 1.0, "high": 0, "low": 0})
        ratio = used_chars / max(1, self.api_budget)
        hi_threshold = float(at.get("window_usage_ratio", 0.75))
        down = float(at.get("downscale_pct", 0.10))
        need = int(at.get("consecutive_hits", 3))
        if ratio > hi_threshold:
            st["high"] = int(st.get("high", 0)) + 1
            st["low"] = 0
            if st["high"] >= need:
                st["scale"] = max(0.4, float(st.get("scale", 1.0)) * (1.0 - down))
                st["high"] = 0
        elif ratio < 0.45:
            st["low"] = int(st.get("low", 0)) + 1
            st["high"] = 0
            if st["low"] >= need:
                st["scale"] = min(1.0, float(st.get("scale", 1.0)) + 0.05)
                st["low"] = 0
        else:
            st["high"] = 0
            st["low"] = 0
        st["last_ratio"] = round(ratio, 3)
        st["updated_at"] = now_iso()
        self.store.write_json(self.autotune_state_path, st)

    def compile_view(self, bundle):
        """组装 L3 编译视图，硬预算 32k；未结案人方向优先保留，永不被裁。"""
        segs = self.segment_limits()
        system = clip(bundle.get("system_prompt") or SYSTEM_PROMPT, segs["system"])

        cp = bundle.get("checkpoint") or self.load_checkpoint()
        directives = cp.get("human_directives", [])
        dir_text = "\n".join(
            json_line for json_line in (
                __import__("json").dumps(d, ensure_ascii=False) if isinstance(d, dict) else str(d)
                for d in directives
            )
        )
        # 人的未结案方向永不被裁，若超限则单独抬升该段预算
        dir_seg = segs["human_directives"]
        if len(dir_text) > dir_seg and self.has_unresolved_direction(bundle.get("tree_state"), directives):
            dir_seg = min(self.api_budget // 2, len(dir_text))
        dir_text = clip(dir_text, dir_seg)

        tree_text = clip(__import__("json").dumps(bundle.get("tree_state", {}), ensure_ascii=False), segs["direction_tree_state"])
        cp_text = clip(__import__("json").dumps({
            "facts": cp.get("facts", []), "active_plans": cp.get("active_plans", []),
            "current_branch": cp.get("current_branch"), "rollback_point": cp.get("rollback_point"),
            "superseded": cp.get("superseded", []),
        }, ensure_ascii=False), segs["checkpoint"])

        recent = (bundle.get("recent_turns") or self.load_recent().get("turns", []))
        recent_tail = recent[-12:]
        recent_text = clip(__import__("json").dumps(recent_tail, ensure_ascii=False), segs["recent_turns"])
        tools_text = clip(__import__("json").dumps(bundle.get("tool_observations", {}), ensure_ascii=False), segs["tool_observations"])
        digest_text = clip(bundle.get("cycle_digest", ""), segs["cycle_digest"])

        segments_out = {
            "system": system,
            "human_directives": dir_text,
            "direction_tree_state": tree_text,
            "checkpoint": cp_text,
            "recent_turns": recent_text,
            "tool_observations": tools_text,
            "cycle_digest": digest_text,
        }
        user_parts = [
            "【人方向指令（绝对权威）】\n" + dir_text,
            "【方向环境树当前态】\n" + tree_text,
            "【结构化事实】\n" + cp_text,
            "【近期轮次】\n" + recent_text,
            "【只读工具观测】\n" + tools_text,
            "【本轮摘要】\n" + digest_text,
        ]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": "\n\n".join(user_parts)}]
        used = sum(len(m["content"]) for m in messages)
        if used > self.api_budget:
            # 硬顶兜底：从最低优先级段开始裁，但绝不裁 human_directives
            for key in ("tool_observations", "recent_turns", "cycle_digest", "checkpoint", "direction_tree_state"):
                if used <= self.api_budget:
                    break
                excess = used - self.api_budget
                cut = max(0, len(segments_out[key]) - excess)
                segments_out[key] = segments_out[key][:cut]
                used = sum(len(v) for v in segments_out.values()) + len("\n\n【人方向指令（绝对权威）】\n【方向环境树当前态】\n【结构化事实】\n【近期轮次】\n【只读工具观测】\n【本轮摘要】\n")
            messages[1]["content"] = "\n\n".join([
                "【人方向指令（绝对权威）】\n" + segments_out["human_directives"],
                "【方向环境树当前态】\n" + segments_out["direction_tree_state"],
                "【结构化事实】\n" + segments_out["checkpoint"],
                "【近期轮次】\n" + segments_out["recent_turns"],
                "【只读工具观测】\n" + segments_out["tool_observations"],
                "【本轮摘要】\n" + segments_out["cycle_digest"],
            ])
            used = sum(len(m["content"]) for m in messages)

        view = {"generated_at": now_iso(), "budget": self.api_budget, "used_chars": used,
                "segments": segments_out, "messages": messages}
        self.store.write_json(self.compiled_path, view)
        self.record_usage(used)
        return view

    # ---------- 三级 compact ----------
    def compact(self, level="auto", force=False, tree_state=None):
        """L0 确定性剪枝；L1 语义合并（归档后原子替换）；L2 紧急硬压缩（不调 LLM）。"""
        cp = self.load_checkpoint()
        recent_obj = self.load_recent()
        turns = list(recent_obj.get("turns", []))
        blocked = self.has_unresolved_direction(tree_state, cp.get("human_directives", []))
        if blocked and not force and level in ("auto", "l1"):
            self.store.audit("compact_blocked_unresolved_direction", requested_level=level,
                             ds_context_written=False)
            return {"applied": False, "reason": "pending_human_review_or_unresolved_direction", "level": level}

        if level == "auto":
            level = "l0" if len(turns) >= 8 else "l1"

        if level == "l0":
            before = len(turns)
            seen = set()
            pruned = []
            for t in turns:
                sig = __import__("json").dumps(t, ensure_ascii=False, sort_keys=True, default=str)
                if sig in seen:
                    continue
                seen.add(sig)
                pruned.append(t)
            recent_obj["turns"] = pruned
            self.save_recent(recent_obj)
            self.store.audit("compact_l0", before=before, after=len(pruned), ds_context_written=False)
            return {"applied": True, "level": "l0", "before": before, "after": len(pruned)}

        if level == "l1":
            if not turns:
                self.store.audit("compact_l1_noop", ds_context_written=False)
                return {"applied": False, "level": "l1", "reason": "no_turns"}
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            stamp = now_iso().replace(":", "").replace("+", "_")
            archive = self.archive_dir / f"checkpoint_{stamp}.json"
            self.store.write_json(archive, cp)
            merged = deepcopy(cp)
            facts = list(merged.get("facts", []))
            for t in turns[-20:]:
                fact = {"ts": t.get("ts"), "summary": clip(t.get("summary", ""), 400),
                        "decision": t.get("decision"), "branch_id": t.get("branch_id")}
                if fact not in facts:
                    facts.append(fact)
            merged["facts"] = facts[-60:]
            merged["compacted_at"] = now_iso()
            merged["compacted_from_archive"] = str(archive)
            self.save_checkpoint(merged)
            recent_obj["turns"] = turns[-3:]
            self.save_recent(recent_obj)
            self.store.audit("compact_l1", archived=str(archive), facts=len(merged["facts"]),
                             remaining_turns=len(recent_obj["turns"]), ds_context_written=False)
            return {"applied": True, "level": "l1", "archive": str(archive)}

        if level == "l2":
            keep = 2
            recent_obj["turns"] = turns[-keep:]
            cp["l2_emergency"] = True
            cp["l2_compacted_at"] = now_iso()
            self.save_checkpoint(cp)
            self.save_recent(recent_obj)
            self.store.audit("compact_l2_emergency", kept=keep, llm_called=False, ds_context_written=False)
            return {"applied": True, "level": "l2", "kept": keep}

        raise ValueError("unknown compact level: " + str(level))

    def rollback_compact(self, archive_path=None):
        archives = sorted(self.archive_dir.glob("checkpoint_*.json")) if self.archive_dir.exists() else []
        if not archives:
            return {"ok": False, "reason": "no_checkpoint_archive"}
        target = Path(archive_path) if archive_path else archives[-1]
        if not target.exists():
            return {"ok": False, "reason": "archive_not_found", "path": str(target)}
        cp = self.store.load_json(target, None)
        if cp is None:
            return {"ok": False, "reason": "archive_unreadable", "path": str(target)}
        self.save_checkpoint(cp)
        self.store.audit("compact_rollback", archive=str(target), ds_context_written=False)
        return {"ok": True, "archive": str(target)}
