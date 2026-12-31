#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v9 · 人机会话时间线（低资源、增量可读、来源结构化）。

conversation.jsonl 只追加，每条：
  {"seq": int, "ts": str, "role": "human"|"manager"|"system", "kind": str,
   "text": str, "detail": obj|null,
   "origin": str, "inbox_seq": int|null, "reply_to": int|null, "backfilled": bool}

正文 text 永远只保存真实内容；队列编号、来源、回填标记一律放结构化字段，
不拼进正文（消除 "[3] > ..." 这类易误读前缀）。

与 DS1214 上下文严格分离：任何写入都不代表写 DS 上下文（ds_context_written=False）。
浏览器按字节 offset 增量读取，服务端零计算、O(增量)，无需常驻看板或 SSE 长连接。
"""
import json
import re
from pathlib import Path

from store import clip, now_iso, redact, short_lock

MAX_TEXT_CHARS = 200000  # DS1214 / Codex 长回复在前端完整展示，不做内容截断

AUDIT_EVENT_LABELS = {
    "skip_codex_running": ("system", "Codex 正在运行，本轮跳过（未写 DS 上下文）"),
    "skip_human_pause": ("system", "人工暂停中，本轮跳过"),
    "skip_await_human": ("manager", "等待人类裁决关键节点，本轮跳过"),
    "skip_no_new_summary": ("system", "无新增 Codex 摘要，本轮跳过"),
    "skip_paused_codex_network_error": ("system", "网络错误暂停窗口内，本轮跳过"),
    "pause_codex_network_error": ("system", "检测到 Codex 网络错误，暂停至下一 3h 节点"),
    "guard_hold": ("system", "护栏红线不满足，降级 hold 并报备"),
    "policy_decision": ("system", "授权判定"),
    "advanced": ("manager", "Manager 已推进并向 Codex 派发指令"),
    "hold": ("manager", "Manager 判定暂不推进（hold）"),
}


class ConversationLog:
    def __init__(self, store):
        self.store = store
        self.path = store.path("conversation.jsonl")
        self.lock_path = store.path("conversation.lock")

    def _next_seq(self):
        if not self.path.exists():
            return 1
        last = 0
        with self.path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    last = max(last, int(json.loads(line).get("seq", 0) or 0))
                except Exception:
                    continue
        return last + 1

    def append(self, role, kind, text, detail=None, origin=None,
               inbox_seq=None, reply_to=None, backfilled=False, turn_id=None):
        text = clip(redact(str(text or "")), MAX_TEXT_CHARS)
        if not text:
            return None
        with short_lock(self.lock_path, timeout=8):
            rec = {
                "seq": self._next_seq(), "ts": now_iso(),
                "role": role if role in ("human", "manager", "system") else "system",
                "kind": str(kind or "message"), "text": text, "detail": detail,
                "origin": str(origin or kind or "message"),
                "inbox_seq": int(inbox_seq) if inbox_seq is not None else None,
                "reply_to": int(reply_to) if reply_to is not None else None,
                "backfilled": bool(backfilled),
                "turn_id": str(turn_id) if turn_id else None,
            }
            self.store.append_jsonl(self.path, rec)
            return rec

    def all(self):
        return self.store.read_jsonl(self.path)

    def read_since_offset(self, offset=0, limit=300):
        """按字节偏移只读新增完整行；O(增量)，半行不推进 offset。"""
        p = self.path
        if not p.exists():
            return {"items": [], "offset": 0, "has_more": False}
        size = p.stat().st_size
        off = max(0, min(int(offset or 0), size))
        if off == size:
            return {"items": [], "offset": off, "has_more": False}
        with p.open("rb") as f:
            f.seek(off)
            raw = f.read()
        cut = raw.rfind(b"\n")
        if cut < 0:
            return {"items": [], "offset": off, "has_more": False}
        valid = raw[:cut + 1]
        next_offset = off + len(valid)
        items = []
        for line in valid.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except Exception:
                continue
        has_more = bool(limit and len(items) > limit)
        if limit and len(items) > limit:
            items = items[-limit:]
        return {"items": items, "offset": next_offset, "has_more": has_more}

    def backfill(self, force=False):
        """把既有队列、人机会话与关键审计事件回填到时间线（幂等）。"""
        if self.path.exists() and not force:
            return {"skipped": "already_exists", "count": len(self.all())}
        events = []
        msgs = self.store.read_jsonl(self.store.path("inbox/messages.jsonl"))
        replies = self.store.read_jsonl(self.store.path("inbox/replies.jsonl"))
        dialog = self.store.read_jsonl(self.store.path("human_dialog.jsonl"))
        audit = self.store.read_jsonl(self.store.path("audit.jsonl"))

        for m in msgs:
            events.append((str(m.get("ts") or ""), 0, "human", "human_input",
                           str(m.get("text") or ""), None,
                           "human_input", int(m.get("seq", 0) or 0) or None, None))
        for r in replies:
            qseq = int(r.get("seq", 0) or 0) or None
            events.append((str(r.get("ts") or ""), 2, "manager", "manager_reply",
                           str(r.get("text") or ""), r.get("detail"),
                           "manager_reply", qseq, qseq))
        for d in dialog:
            kind = str(d.get("kind") or "")
            if kind in ("directive", "override"):
                txt = str(d.get("text") or "")
                if not any(txt and txt in e[4] for e in events):
                    events.append((str(d.get("ts") or ""), 1, "human", "human_" + kind,
                                   "绝对方向：" + txt, None,
                                   "human_directive", None, None))
        for a in audit:
            ev = str(a.get("event") or "")
            if ev not in AUDIT_EVENT_LABELS:
                continue
            role, label = AUDIT_EVENT_LABELS[ev]
            detail_bits = []
            if a.get("reason"):
                detail_bits.append("理由：" + clip(str(a["reason"]), 300))
            if a.get("level"):
                detail_bits.append("授权：" + str(a["level"]))
            if a.get("paused_until"):
                detail_bits.append("恢复：" + str(a["paused_until"]))
            if a.get("instruction"):
                detail_bits.append("指令：" + clip(str(a["instruction"]), 300))
            text = label + (" · " + "；".join(detail_bits) if detail_bits else "")
            events.append((str(a.get("ts") or ""), 3, role, "audit_" + ev, text, None,
                           "system_audit", None, None))

        events.sort(key=lambda x: (x[0], x[1]))
        lines = []
        for i, (ts, _ord, role, kind, text, detail, origin, inbox_seq, reply_to) in enumerate(events, 1):
            rec = {
                "seq": i, "ts": ts or now_iso(), "role": role,
                "kind": kind, "text": clip(redact(text), MAX_TEXT_CHARS), "detail": detail,
                "origin": origin, "inbox_seq": inbox_seq, "reply_to": reply_to,
                "backfilled": True, "turn_id": None,
            }
            lines.append(json.dumps(rec, ensure_ascii=False, default=str))
        with short_lock(self.lock_path, timeout=8):
            self.store.atomic_write(self.path, "\n".join(lines) + ("\n" if lines else ""))
        return {"backfilled": len(lines)}

    def migrate_origin_prefix(self):
        """就地迁移历史记录：剥离正文里的 "[N] > " 前缀，编号退到结构化字段。

        保持原有 conversation.seq 不变，幂等，不触碰 inbox/audit/DS 上下文。
        """
        if not self.path.exists():
            return {"scanned": 0, "stripped": 0, "annotated": 0}
        rows = self.store.read_jsonl(self.path)
        stripped = 0
        annotated = 0
        dirty = False
        prefix_re = re.compile(r"^\[(\d+)\]\s*(> )?(.*)$", re.S)
        for r in rows:
            text = str(r.get("text") or "")
            m = prefix_re.match(text)
            if m:
                qseq = int(m.group(1))
                body = m.group(3)
                r["text"] = body
                r["inbox_seq"] = qseq
                r["backfilled"] = True
                if m.group(2) and r.get("role") == "human":
                    r["origin"] = "human_input"
                    r["reply_to"] = None
                elif r.get("role") == "manager":
                    r["origin"] = "manager_reply"
                    r["reply_to"] = qseq
                stripped += 1
                dirty = True
            elif (r.get("role") == "human" and r.get("kind") == "human_input"
                  and text.startswith("> ")):
                r["text"] = text[2:]
                stripped += 1
                dirty = True
            if "origin" not in r:
                kind = str(r.get("kind") or "")
                if kind.startswith("audit_"):
                    r["origin"] = "system_audit"
                    r["backfilled"] = True
                elif kind == "manager_note":
                    r["origin"] = "manager_note"
                elif kind == "manager_reply":
                    r["origin"] = "manager_reply"
                elif kind.startswith("human_"):
                    r["origin"] = "human_input" if kind == "human_input" else "human_directive"
                else:
                    r["origin"] = kind or "message"
                annotated += 1
                dirty = True
            if "inbox_seq" not in r:
                r["inbox_seq"] = None
                dirty = True
            if "reply_to" not in r:
                r["reply_to"] = None
                dirty = True
            if "backfilled" not in r:
                r["backfilled"] = bool(r.get("origin") == "system_audit")
                dirty = True
            if "turn_id" not in r:
                r["turn_id"] = None
                dirty = True
        if dirty:
            lines = [json.dumps(r, ensure_ascii=False, default=str) for r in rows]
            with short_lock(self.lock_path, timeout=8):
                self.store.atomic_write(self.path, "\n".join(lines) + ("\n" if lines else ""))
        return {"scanned": len(rows), "stripped": stripped, "annotated": annotated}
