#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v10 · 在线 turn 执行轨迹（只追加、字节增量可读）。

每条记录对应 Manager 为一次用户输入执行的一个可观测步骤：
  {"seq": int, "ts": str, "turn_id": str, "inbox_seq": int|null,
   "action": str, "summary": str, "tool": str|null, "args": obj|null,
   "result": obj|str|null, "ok": bool, "ds_context_written": bool, "detail": obj|null}

与 DS1214 上下文严格分离：这里只是给人看的动作留痕，本身不构成上下文写入。
"""
import json

from store import clip, now_iso, redact, short_lock


class ActionTrace:
    def __init__(self, store):
        self.store = store
        self.path = store.path("action_trace.jsonl")
        self.lock_path = store.path("action_trace.lock")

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

    def add(self, turn_id, inbox_seq, action, summary, tool=None, args=None,
            result=None, ok=True, ds_context_written=False, detail=None):
        summary = clip(redact(str(summary or "")), 50000)
        if not summary:
            return None
        with short_lock(self.lock_path, timeout=8):
            rec = {
                "seq": self._next_seq(), "ts": now_iso(),
                "turn_id": str(turn_id or ""),
                "inbox_seq": int(inbox_seq) if inbox_seq is not None else None,
                "action": str(action or "step"),
                "summary": summary,
                "tool": tool, "args": args, "result": result,
                "ok": bool(ok), "ds_context_written": bool(ds_context_written),
                "detail": detail,
            }
            self.store.append_jsonl(self.path, rec)
            return rec

    def all(self):
        return self.store.read_jsonl(self.path)

    def by_turn(self, turn_id):
        return [r for r in self.all() if r.get("turn_id") == turn_id]

    def read_since_offset(self, offset=0, limit=500):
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
        return {"items": items, "offset": off + len(valid), "has_more": has_more}
