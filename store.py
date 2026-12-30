#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ManagerAgent v4 · 基础存储层：原子写、审计、只读路径守卫、脱敏与哈希。"""
import contextlib
import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None


def try_lock(fd):
    """跨平台非阻塞独占锁：Linux flock / Windows msvcrt；返回 bool。"""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    if msvcrt is not None:
        try:
            fd.seek(0)
            if not fd.read(1):
                fd.seek(0)
                fd.write("1")
                fd.flush()
                fd.seek(0)
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    return True


@contextlib.contextmanager
def short_lock(lock_path, timeout=30.0):
    """事务级短锁：只在单轮 cycle / drain 执行期间持有，空闲绝不占锁。"""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = open(path, "a+")
    got = try_lock(fd)
    deadline = time.monotonic() + timeout
    while not got and time.monotonic() < deadline:
        time.sleep(0.05)
        got = try_lock(fd)
    if not got:
        fd.close()
        raise RuntimeError("manager lock busy after timeout")
    try:
        yield
    finally:
        try:
            fd.close()
        except Exception:
            pass


DEFAULT_DENY_PATTERNS = [
    r"(^|[\\/])(\.ssh|\.aws|\.gnupg|\.codex[\\/]auth\.json|config\.json|.*\.env)(\.|[/\\]|$)",
    r"(api_key|secret|password|token|private_key|credential)",
    r"(auth\.json\.bak|guardian\.pid|manager\.pid|ui_token)",
]

SECRET_VALUE_PATTERNS = [
    (r"(sk-proj-[A-Za-z0-9_\-]{8,})", "<REDACTED_OPENAI_KEY>"),
    (r"(\b(?:pk|tp)-[A-Za-z0-9_\-]{8,})", "<REDACTED_API_KEY>"),
    (r"(Bearer\s+)[A-Za-z0-9_\-\.]{8,}", r"\1<REDACTED>"),
    (r"(?i)(password|api_key|token)\s*[:=]\s*[\"']?([^\s\"',}]{6,})", r"\1=<REDACTED>"),
]


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def clip(text, limit):
    text = "" if text is None else str(text).strip()
    return text if len(text) <= limit else text[:limit] + "\n...(已截断)"


def redact(text):
    out = "" if text is None else str(text)
    for pat, repl in SECRET_VALUE_PATTERNS:
        out = re.sub(pat, repl, out)
    return out


def sha256_text(text):
    return "sha256:" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def tree_hash(root, max_files=2000):
    """对目录下全部文件计算确定性树哈希（跳过临时与缓存文件）。"""
    root = Path(root)
    if not root.exists():
        return "sha256:empty"
    items = []
    for p in sorted(root.rglob("*")):
        if len(items) >= max_files:
            break
        if p.is_dir():
            continue
        rel = p.relative_to(root).as_posix()
        if "__pycache__" in rel or rel.endswith((".pyc", ".tmp", ".swp")):
            continue
        items.append(f"{rel}:{sha256_file(p)}")
    return "sha256:" + hashlib.sha256("\n".join(items).encode("utf-8")).hexdigest()


class Store:
    """所有持久化都经由 Store，保证原子写、全量审计与独立存盘。"""

    def __init__(self, root, deny_patterns=None, verbose=True):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.deny_patterns = deny_patterns or DEFAULT_DENY_PATTERNS
        self.verbose = verbose

    def path(self, *parts):
        return self.root.joinpath(*parts)

    def atomic_write(self, path, text):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def write_json(self, path, obj):
        self.atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n")

    def load_json(self, path, default=None):
        path = Path(path)
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def append_jsonl(self, path, obj):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")

    def read_jsonl(self, path, limit=None):
        path = Path(path)
        if not path.exists():
            return []
        out = []
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
                if limit and len(out) >= limit:
                    break
        return out

    def audit(self, event, **fields):
        rec = {"ts": now_iso(), "event": event}
        rec.update(fields)
        self.append_jsonl(self.path("audit.jsonl"), rec)
        if self.verbose:
            brief = {k: redact(v) for k, v in fields.items() if k not in ("summary", "detail", "text")}
            s = json.dumps(brief, ensure_ascii=False, default=str)[:400]
            print(f"[{rec['ts']}] {event} {s}", flush=True)
        return rec

    def is_denied(self, real_path, project_roots):
        s = str(real_path)
        for pat in self.deny_patterns:
            if re.search(pat, s, re.I):
                return True
        for root in project_roots:
            rp = Path(root).resolve()
            try:
                real_path.relative_to(rp)
                return False
            except ValueError:
                continue
        return True

    def check_readable(self, target, project_roots):
        """返回 (ok, realpath, reason)。只读工具统一入口。"""
        try:
            real = Path(target).resolve(strict=True)
        except Exception:
            return False, None, "路径不存在或不可解析"
        if not real.is_file() and not real.is_dir():
            return False, None, "不是文件或目录"
        if self.is_denied(real, project_roots):
            return False, None, "路径命中 DENY 白名单规则"
        return True, real, None
