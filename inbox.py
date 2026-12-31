#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v5 · 持久化在线输入消息队列（保序、幂等、失败不阻塞）。

队列文件：
  inbox/messages.jsonl  只追加，seq 单调递增，state=pending|processing|done|error
  inbox/replies.jsonl   seq -> reply（同 seq 幂等，不重复写）
锁：inbox.lock（入队与消费互斥，并与 daemon 共用的 manager.lock 配合保证单写者）
"""
import contextlib
import json
import time
from pathlib import Path

from i18n import lang_of
from store import clip, now_iso, redact, try_lock
from conversation import ConversationLog


class MessageQueue:
    def __init__(self, store, lock_path=None):
        self.store = store
        self.dir = store.path("inbox")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.messages_path = self.dir / "messages.jsonl"
        self.replies_path = self.dir / "replies.jsonl"
        self.interventions_path = self.dir / "interventions.jsonl"
        self.lock_path = Path(lock_path) if lock_path else store.path("inbox.lock")
        self.convo = ConversationLog(store)

    @contextlib.contextmanager
    def locked(self, wait=False, timeout=10.0):
        fd = open(self.lock_path, "a+")
        got = try_lock(fd)
        deadline = time.monotonic() + timeout
        while not got and wait and time.monotonic() < deadline:
            time.sleep(0.05)
            got = try_lock(fd)
        if not got:
            fd.close()
            raise RuntimeError("inbox lock busy")
        try:
            yield
        finally:
            try:
                fd.close()
            except Exception:
                pass

    def messages(self):
        return self.store.read_jsonl(self.messages_path)

    def replies(self):
        return self.store.read_jsonl(self.replies_path)

    def next_seq(self):
        msgs = self.messages()
        return max([int(m.get("seq", 0)) for m in msgs] or [0]) + 1

    def enqueue(self, text, kind="message", overrides=None, force=False, priority=0, lang="zh"):
        text = clip(str(text or "").strip(), 4000)
        if not text:
            return {"ok": False, "error": "empty_text"}
        with self.locked(wait=True):
            seq = self.next_seq()
            turn_id = "t_" + now_iso().replace(":", "").replace("+", "_") + "_" + str(seq)
            rec = {
                "seq": seq, "ts": now_iso(), "text": redact(text),
                "kind": kind, "overrides": overrides or [], "state": "pending",
                "queue_state": "pending", "force": bool(force),
                "priority": int(priority), "turn_id": turn_id,
                "lang": lang_of(lang),
            }
            self.store.append_jsonl(self.messages_path, rec)
            self.convo.append("human", "human_input", rec["text"],
                              {"seq": seq, "overrides": rec["overrides"], "turn_id": turn_id},
                              origin="human_input", inbox_seq=seq, backfilled=False, turn_id=turn_id)
            self.store.audit("inbox_enqueued", seq=seq, kind=kind, chars=len(text),
                             force=bool(force), priority=int(priority), ds_context_written=False)
            return {"ok": True, "record": rec}

    def _rewrite_messages(self, msgs):
        self.store.atomic_write(self.messages_path, "\n".join(
            json.dumps(m, ensure_ascii=False) for m in msgs
        ) + ("\n" if msgs else ""))

    def pending(self):
        """置顶优先、同级按 seq 保序；崩溃残留的 processing 且无回复的消息自动重入队。"""
        msgs = sorted(self.messages(), key=lambda m: int(m.get("seq", 0)))
        replied = {int(r.get("seq", -1)) for r in self.replies()}
        out = []
        changed = False
        for m in msgs:
            seq = int(m.get("seq", 0))
            if m.get("state") == "processing" and seq not in replied:
                m["state"] = "pending"
                changed = True
            if m.get("state") == "pending" and seq not in replied:
                out.append(m)
        if changed:
            self._rewrite_messages(msgs)
        out.sort(key=lambda m: (-int(m.get("priority", 0) or 0), int(m.get("seq", 0))))
        return out

    def queued_busy(self):
        return [m for m in self.messages() if m.get("state") == "queued_busy"]

    def pin(self, seq):
        """把排队消息置顶：Codex 空闲后优先消费，不改变其不写上下文的约束。"""
        with self.locked(wait=True):
            msgs = self.messages()
            hit = None
            for m in msgs:
                if int(m.get("seq", 0)) == int(seq):
                    m["priority"] = 1
                    if m.get("queue_state") == "queued_busy":
                        m["queue_state"] = "pinned_busy"
                    hit = m
                    break
            if not hit:
                return {"ok": False, "error": "seq_not_found"}
            self._rewrite_messages(msgs)
            self.store.audit("inbox_pinned", seq=int(seq), ds_context_written=False)
            return {"ok": True, "record": hit}

    def force_dispatch(self, seq):
        """人工授权强制递交：置顶并重入队，允许本次 DS 上下文写入与并发新会话派发。"""
        with self.locked(wait=True):
            msgs = self.messages()
            hit = None
            for m in msgs:
                if int(m.get("seq", 0)) == int(seq):
                    m["priority"] = 1
                    m["force"] = True
                    m["state"] = "pending"
                    m["queue_state"] = "force_pending"
                    hit = m
                    break
            if not hit:
                return {"ok": False, "error": "seq_not_found"}
            self._rewrite_messages(msgs)
            self.store.audit("inbox_force_requested", seq=int(seq), user_authorized=True,
                             ds_context_written=False)
            return {"ok": True, "record": hit}

    def replies_since(self, since=0):
        return [r for r in self.replies() if int(r.get("seq", 0)) > int(since)]

    def reply(self, seq, text, ok=True, detail=None, write_convo=True, turn_id=None):
        """按 seq 幂等写回执：同一 seq 已有回执则不重复写。"""
        existing = {int(r.get("seq", -1)) for r in self.replies()}
        if int(seq) in existing:
            return {"ok": True, "duplicate": True}
        rec = {"seq": int(seq), "ts": now_iso(), "ok": bool(ok),
               "text": clip(redact(text), 4000), "detail": detail}
        self.store.append_jsonl(self.replies_path, rec)
        if write_convo:
            self.convo.append("manager" if ok else "system", "manager_reply", rec["text"],
                              {"seq": int(seq), "ok": bool(ok), "turn_id": turn_id},
                              origin="manager_reply", inbox_seq=int(seq),
                              reply_to=int(seq), backfilled=False, turn_id=turn_id)
        self.store.audit("inbox_replied", seq=seq, ok=bool(ok), ds_context_written=False)
        return {"ok": True, "duplicate": False, "record": rec}

    def _set_state(self, seq, state, queue_state=None):
        msgs = self.messages()
        hit = False
        for m in msgs:
            if int(m.get("seq", 0)) == int(seq):
                m["state"] = state
                if queue_state is not None:
                    m["queue_state"] = queue_state
                m["updated_at"] = now_iso()
                hit = True
                break
        if hit:
            self._rewrite_messages(msgs)
        return hit

    def drain(self, handler, force_seq=None):
        """短命进程单次消费：置顶优先、同级保序、幂等、单条异常不阻塞后续。

        handler(rec) -> str | {"text":..., "detail":...} | {"queue":"queued_busy", ...}
        返回 queue 表示消息继续留队等待 Codex 空闲/强制递交，不写回执。
        """
        processed = []
        queued = []
        with self.locked(wait=True):
            if force_seq is not None:
                targets = [m for m in self.messages()
                           if int(m.get("seq", 0)) == int(force_seq)
                           and m.get("state") == "pending" and m.get("force")]
            else:
                targets = self.pending()
            for rec in targets:
                seq = int(rec["seq"])
                self._set_state(seq, "processing")
                try:
                    out = handler(rec)
                    if isinstance(out, dict) and out.get("queue"):
                        qstate = str(out["queue"])
                        self._set_state(seq, qstate, queue_state=qstate)
                        self.store.audit("inbox_queued", seq=seq, queue_state=qstate,
                                         ds_context_written=False)
                        queued.append(seq)
                        processed.append(seq)
                        continue
                    text = out.get("text", "") if isinstance(out, dict) else str(out or "")
                    detail = out.get("detail") if isinstance(out, dict) else None
                    ok = out.get("ok", True) if isinstance(out, dict) else True
                    self.reply(seq, text, ok=ok, detail=detail,
                               write_convo=not bool(out.get("already_replied")) if isinstance(out, dict) else True,
                               turn_id=(out.get("turn_id") if isinstance(out, dict) else None) or rec.get("turn_id"))
                    self._set_state(seq, "done" if ok else "error", queue_state="done" if ok else "error")
                except Exception as e:
                    self.reply(seq, "处理失败：" + redact(str(e))[:300], ok=False)
                    self._set_state(seq, "error", queue_state="error")
                    self.store.audit("inbox_handler_error", seq=seq, error=redact(str(e))[:400],
                                     ds_context_written=False)
                processed.append(seq)
        if processed:
            self.store.audit("inbox_drained", seqs=processed, count=len(processed),
                             queued=queued, ds_context_written=False)
        return {"ok": True, "processed": processed, "queued": queued, "count": len(processed)}

    # ---------- 人对具体 Codex 会话的直接介入队列 ----------
    def interventions(self):
        return self.store.read_jsonl(self.interventions_path)

    def enqueue_intervention(self, session_id, text, lang="zh"):
        sid = str(session_id or "").strip().lower()
        body = clip(str(text or "").strip(), 20000)
        if not sid or not body:
            return {"ok": False, "error": "empty_text_or_session"}
        with self.locked(wait=True):
            rows = self.interventions()
            seq = max([int(r.get("seq", 0)) for r in rows] or [0]) + 1
            rec = {"seq": seq, "ts": now_iso(), "session_id": sid,
                   "text": redact(body), "lang": lang_of(lang), "state": "pending"}
            self.store.append_jsonl(self.interventions_path, rec)
            self.store.audit("intervention_enqueued", seq=seq, session_id=sid,
                             ds_context_written=False)
            return {"ok": True, "record": rec}

    def pending_interventions(self):
        return [r for r in self.interventions() if r.get("state") == "pending"]

    def drain_interventions(self, handler):
        processed = []
        with self.locked(wait=True):
            for rec in self.pending_interventions():
                try:
                    out = handler(rec)
                    ok = bool(out.get("ok", True)) if isinstance(out, dict) else True
                except Exception as e:
                    out = {"ok": False, "error": redact(str(e))[:300]}
                    ok = False
                self.convo.append("manager" if ok else "system", "manager_intervene",
                                  out.get("text", "") if isinstance(out, dict) else str(out or ""),
                                  {"seq": rec["seq"], "session_id": rec["session_id"],
                                   "codex_exit": out.get("codex_exit") if isinstance(out, dict) else None},
                                  origin="manager_intervene", inbox_seq=rec["seq"],
                                  reply_to=rec["seq"], turn_id=out.get("turn_id") if isinstance(out, dict) else None,
                                  backfilled=False)
                rows = self.interventions()
                for r in rows:
                    if int(r.get("seq", 0)) == int(rec["seq"]):
                        r["state"] = "done" if ok else "error"
                        r["updated_at"] = now_iso()
                self.store.atomic_write(self.interventions_path,
                                        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) +
                                        ("\n" if rows else ""))
                processed.append(rec["seq"])
        return {"ok": True, "processed": processed}

    def stats(self):
        msgs = self.messages()
        return {
            "total": len(msgs),
            "pending": len(self.pending()),
            "replied": len(self.replies()),
            "last_seq": max([int(m.get("seq", 0)) for m in msgs] or [0]),
        }
