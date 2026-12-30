#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · H 层人机会话通道（独立于 DS1214 上下文，只追加）。

职责：人的绝对方向指令 / 覆盖、离线报备、协商提问与答复、离线枝待裁决入口。
"""
from store import clip, now_iso, parse_iso, redact


class HumanChannel:
    def __init__(self, store, cfg):
        self.store = store
        self.cfg = cfg
        self.dialog_path = store.path("human_dialog.jsonl")
        self.presence_path = store.path("human_presence.json")
        self.questions_path = store.path("pending_questions.json")
        self.timeout_minutes = int((cfg.get("autonomy") or {}).get("human_reply_timeout_minutes", 180))

    def post(self, text, kind="directive", authority="human", overrides=None, msg_id=None):
        rec = {
            "msg_id": msg_id or "h_" + now_iso().replace(":", "").replace("+", "_"),
            "ts": now_iso(), "from": "human", "kind": kind,
            "authority": authority, "text": clip(text, 4000),
            "overrides": overrides or [], "status": "active" if kind == "directive" else "info",
        }
        self.store.append_jsonl(self.dialog_path, rec)
        if authority == "absolute" and kind == "directive":
            # 人开口下发绝对指令即视为在线，覆盖此前的离线判定
            self.set_presence("online", note="absolute directive " + rec["msg_id"])
        self.store.audit("human_message", msg_id=rec["msg_id"], kind=kind,
                         authority=authority, overrides=overrides or [], ds_context_written=False)
        return rec

    def report(self, text, **fields):
        rec = {"ts": now_iso(), "from": "manager", "kind": "report",
               "text": clip(text, 2000), **fields}
        self.store.append_jsonl(self.dialog_path, rec)
        return rec

    def ask(self, question, alternatives=None, context=None):
        qid = "q_" + now_iso().replace(":", "").replace("+", "_")
        rec = {"qid": qid, "ts": now_iso(), "question": clip(question, 1000),
               "alternatives": alternatives or [], "context": clip(str(context or ""), 1000),
               "state": "pending"}
        qs = self.store.load_json(self.questions_path, {"items": []})
        qs["items"] = [x for x in qs.get("items", []) if x.get("state") == "pending"]
        qs["items"].append(rec)
        self.store.write_json(self.questions_path, qs)
        self.store.append_jsonl(self.dialog_path, {"ts": now_iso(), "from": "manager", "kind": "ask_human", **rec})
        self.store.audit("ask_human", qid=qid, ds_context_written=False)
        return rec

    def answer(self, qid, answer, authority="human"):
        qs = self.store.load_json(self.questions_path, {"items": []})
        for q in qs.get("items", []):
            if q.get("qid") == qid:
                q["state"] = "answered"
                q["answer"] = clip(answer, 2000)
                q["answered_at"] = now_iso()
                q["authority"] = authority
                break
        else:
            return {"ok": False, "reason": "question_not_found"}
        self.store.write_json(self.questions_path, qs)
        self.post(answer, kind="directive", authority=authority, overrides=[f"question:{qid}"])
        return {"ok": True, "qid": qid, "answer": answer}

    def pending_questions(self):
        return [x for x in self.store.load_json(self.questions_path, {"items": []}).get("items", [])
                if x.get("state") == "pending"]

    def active_directives(self, limit=12):
        """按时间倒序取有效 directive，同字段后者覆盖前者。"""
        recs = self.store.read_jsonl(self.dialog_path, limit=400)
        dirs = [r for r in recs if r.get("from") == "human" and r.get("kind") == "directive"
                and r.get("authority") == "absolute" and r.get("status") == "active"]
        return list(reversed(dirs))[-limit:]

    def supersede_directives(self, overrides):
        """覆盖生效：冲突的 pending 提案标 superseded。"""
        if not overrides:
            return 0
        recs = self.store.read_jsonl(self.dialog_path)
        changed = 0
        for r in recs:
            if r.get("from") == "manager" and r.get("kind") == "proposal" and r.get("state") == "pending":
                if any(o in str(r.get("overrides", [])) or o in str(r.get("text", "")) for o in overrides):
                    r["state"] = "superseded"
                    changed += 1
        if changed:
            self.store.atomic_write(self.dialog_path, "\n".join(
                __import__("json").dumps(r, ensure_ascii=False) for r in recs
            ) + "\n")
        return changed

    def set_presence(self, mode="online", note=""):
        """mode: online | offline；用于显式模拟人离线，超时亦自动判离线。"""
        st = {"mode": mode, "note": note, "updated_at": now_iso()}
        self.store.write_json(self.presence_path, st)
        self.store.audit("human_presence_changed", mode=mode, note=clip(note, 200), ds_context_written=False)
        return st

    def is_online(self):
        st = self.store.load_json(self.presence_path, {"mode": "online"})
        if st.get("mode") == "offline":
            return False
        recs = self.store.read_jsonl(self.dialog_path)
        last_human = None
        for r in reversed(recs):
            if r.get("from") == "human":
                last_human = r
                break
        if not last_human:
            return True  # 从未留言但显式 online 时按在线处理
        dt = parse_iso(last_human.get("ts"))
        if dt and (__import__("datetime").datetime.now().astimezone() - dt).total_seconds() > self.timeout_minutes * 60:
            return False
        return True

    def effective_direction(self, tree_scope=None, checkpoint=None):
        cp = checkpoint or {}
        dirs = self.active_directives()
        latest_by_key = {}
        for d in dirs:
            keys = d.get("overrides") or ["*"]
            for k in keys:
                latest_by_key[k] = d
        return {
            "human_directives": dirs,
            "override_map": {k: redact(v.get("text", ""))[:500] for k, v in latest_by_key.items()},
            "current_branch": (tree_scope or {}).get("current_branch") or cp.get("current_branch"),
            "rollback_point": (tree_scope or {}).get("rollback_point") or cp.get("rollback_point"),
            "direction_statement": (tree_scope or {}).get("direction_statement"),
            "human_review_state": (tree_scope or {}).get("human_review_state"),
            "human_online": self.is_online(),
            "active_plans": cp.get("active_plans", []),
            "constraints": cp.get("constraints", []),
        }
