#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 只读 Tools（15 个）：白名单 / 脱敏 / 24k 上限 / 5s 超时 / 全量审计 / 无写接口。"""
import re
import subprocess
from pathlib import Path

from store import clip, redact


class ReadOnlyTools:
    def __init__(self, store, cfg, tree=None, plans=None, ctx_mgr=None):
        self.store = store
        self.cfg = cfg
        self.tree = tree
        self.plans = plans
        self.ctx_mgr = ctx_mgr
        tc = cfg.get("tools", {})
        raw_roots = tc.get("project_roots")
        roots_list = raw_roots if isinstance(raw_roots, list) else [
            raw_roots or cfg.get("direction_tree", {}).get("repo_root") or "./workspace"
        ]
        self.roots = [Path(r).resolve() for r in roots_list]
        self.doc_aliases = tc.get("doc_aliases", {})
        self.max_chars = int(tc.get("max_total_chars", 24000))
        self.timeout = int(tc.get("timeout_seconds", 5))
        self.max_calls = int(tc.get("max_calls_per_cycle", 4))

    def _run(self, cmd):
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        return redact(clip((out.stdout or "") + "\n" + (out.stderr or ""), 12000))

    def _guard(self, target):
        ok, real, reason = self.store.check_readable(target, self.roots)
        if not ok:
            return {"ok": False, "error": reason}
        return {"ok": True, "real": real}

    def call(self, name, **args):
        """统一入口：任何工具都不提供写接口；全量审计。"""
        fn = getattr(self, "tool_" + str(name), None)
        if fn is None or not str(name).startswith(("list_", "read_", "search_", "get_")):
            res = {"ok": False, "error": "unknown_or_write_tool_denied", "tool": name}
        else:
            try:
                res = fn(**args)
            except Exception as e:
                res = {"ok": False, "error": redact(str(e))[:400]}
        text = clip(str(res), self.max_chars)
        self.store.audit("tool_call", tool=name, args=redact(str(args)[:300]),
                         ok=bool(res.get("ok")), chars=len(text), ds_context_written=False)
        return res

    # ---------- 基础 9 个 ----------
    def tool_list_dir(self, path=".", max_entries=100):
        g = self._guard(path)
        if not g["ok"]:
            return g
        real = g["real"]
        if real.is_file():
            real = real.parent
        items = []
        for p in sorted(real.iterdir())[:max_entries]:
            if self.store.is_denied(p.resolve(), self.roots):
                items.append({"name": p.name + " [DENY]", "type": "denied"})
                continue
            items.append({"name": p.name, "type": "dir" if p.is_dir() else "file"})
        return {"ok": True, "path": str(real), "items": items}

    def tool_read_file(self, path, max_chars=8000):
        g = self._guard(path)
        if not g["ok"]:
            return g
        real = g["real"]
        if not real.is_file():
            return {"ok": False, "error": "not_a_file"}
        return {"ok": True, "path": str(real), "content": redact(clip(real.read_text(encoding="utf-8", errors="replace"), max_chars))}

    def tool_read_doc(self, alias=None, path=None, max_chars=12000):
        target = path or self.doc_aliases.get(alias)
        if not target:
            return {"ok": False, "error": "unknown_doc_alias", "alias": alias}
        return self.tool_read_file(target, max_chars)

    def tool_search_text(self, path, pattern, max_hits=40):
        g = self._guard(path)
        if not g["ok"]:
            return g
        try:
            rx = re.compile(pattern, re.I)
        except re.error as e:
            return {"ok": False, "error": "bad_regex", "detail": str(e)}
        real = g["real"]
        files = [real] if real.is_file() else [p for p in real.rglob("*") if p.is_file()][:300]
        hits = []
        for p in files:
            g2 = self._guard(p)
            if not g2["ok"]:
                continue
            try:
                for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append({"file": str(p), "line": i, "text": redact(clip(line, 300))})
                        if len(hits) >= max_hits:
                            return {"ok": True, "hits": hits, "truncated": True}
            except Exception:
                continue
        return {"ok": True, "hits": hits, "truncated": False}

    def tool_get_session_tail(self, sessions_dir=None, max_lines=80):
        d = Path(sessions_dir or self.cfg.get("codex", {}).get("sessions_dir") or "./.codex/sessions")
        if not d.exists():
            return {"ok": False, "error": "sessions_dir_missing"}
        files = sorted(d.glob("**/*.jsonl"), key=lambda p: p.stat().st_mtime)[-3:]
        out = []
        for p in files:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
            out.append({"file": p.name, "tail": redact(clip("\n".join(lines), 4000))})
        return {"ok": True, "sessions": out}

    def tool_get_git_log(self, repo=None, max_count=15):
        repo = str(repo or self.roots[0])
        g = self._guard(repo)
        if not g["ok"]:
            return g
        return {"ok": True, "log": self._run(["git", "-C", repo, "log", "--oneline", "-n", str(max_count)])}

    def tool_get_git_status(self, repo=None):
        repo = str(repo or self.roots[0])
        g = self._guard(repo)
        if not g["ok"]:
            return g
        return {"ok": True, "status": self._run(["git", "-C", repo, "status", "--short"])}

    def tool_get_instruction_history(self, limit=10):
        recs = self.store.read_jsonl(self.store.path("instructions.jsonl"), limit=limit)
        return {"ok": True, "records": [{k: redact(v) for k, v in r.items()} for r in recs]}

    def tool_get_context_report(self):
        if not self.ctx_mgr:
            return {"ok": False, "error": "context_manager_unavailable"}
        view = self.ctx_mgr.store.load_json(self.ctx_mgr.compiled_path, {})
        return {"ok": True, "report": {
            "budget": view.get("budget"), "used_chars": view.get("used_chars"),
            "segments": {k: len(v) for k, v in (view.get("segments") or {}).items()},
            "checkpoint_exists": self.ctx_mgr.checkpoint_path.exists(),
            "recent_turns": len(self.ctx_mgr.load_recent().get("turns", [])),
            "archives": len(list(self.ctx_mgr.archive_dir.glob("checkpoint_*.json"))) if self.ctx_mgr.archive_dir.exists() else 0,
        }}

    # ---------- 护栏观测 3 个 ----------
    def tool_get_gpu_status(self):
        try:
            out = self._run(["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu", "--format=csv,noheader"])
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "gpu": out}

    def tool_get_disk_status(self, path=None):
        target = str(path or self.roots[0])
        try:
            out = self._run(["df", "-h", target])
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "disk": out}

    def tool_get_plan_dashboard(self):
        if not self.plans:
            return {"ok": False, "error": "plans_unavailable"}
        return {"ok": True, "dashboard": self.plans.dashboard()}

    # ---------- 方向树观测 3 个 ----------
    def tool_get_direction_tree(self, project=None):
        if not self.tree:
            return {"ok": False, "error": "tree_unavailable"}
        project = project or self.cfg.get("project", "DemoProject")
        return {"ok": True, "tree": self.tree.get_tree_state(project)}

    def tool_get_branch_snapshot(self, project=None, node_id=None):
        if not self.tree:
            return {"ok": False, "error": "tree_unavailable"}
        project = project or self.cfg.get("project", "DemoProject")
        node_id = node_id or self.tree.project(project)["current_node"]
        snap = self.tree.load_snapshot(project, node_id)
        return {"ok": True, "snapshot": snap} if snap else {"ok": False, "error": "snapshot_not_found"}

    def tool_get_pending_reviews(self, project=None):
        if not self.tree:
            return {"ok": False, "error": "tree_unavailable"}
        return {"ok": True, "pending": self.tree.pending_reviews(project)}
