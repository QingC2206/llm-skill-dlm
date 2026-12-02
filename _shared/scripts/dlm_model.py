#!/usr/bin/env python3
"""Ledger storage, identity allocation and reference resolution.

The ledger (``ledger.json``) is the only machine source of truth for a v2 Epic.
All mutating commands go through ``Ledger`` and ``dlm_invariants`` before saving.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

from dlm_config import DlmError, DlmUsageError, Host

SCHEMA = "dlm.ledger/1"
LEDGER = "ledger.json"
JOURNAL = "journal.md"
EPIC_DOC = "epic.md"
README = "README.md"

COLLECTIONS = {
    "P": "principles",
    "D": "decisions",
    "O": "obligations",
    "N": "populations",
    "A": "artifacts",
    "H": "hypotheses",
    "L": "limits",
    "V": "evidence",
    "J": "justifications",
}
TASK_PREFIX = "S"

EPIC_STATUS = ("active", "paused", "done")
TASK_STATUS = ("draft", "active", "blocked", "done", "dropped")
TASK_KINDS = ("deliver", "investigation")
DEPTHS = ("Ultra", "Max", "High", "Medium", "Lite")
DECISION_SOURCES = ("user", "executor")
DECISION_KINDS = ("principle", "scope", "waive", "supersede", "gate", "limit", "sample",
                  "requirement", "direction", "other")
OBLIGATION_STATUS = ("open", "transferred", "waived", "superseded")
COVERAGE = ("single", "full", "sample")
ARTIFACT_STATES = ("planned", "contract", "implemented", "verified")
HYPOTHESIS_STATUS = ("unverified", "confirmed", "refuted")
LIMIT_KINDS = ("product", "budget", "resource-fact")
ON_EXCEED = ("chunk", "degrade-with-record", "unmet", "reject")
EVIDENCE_SCOPES = ("full", "partial", "sample", "proxy")
EVIDENCE_STATUS = ("valid", "invalidated", "overclaimed", "unverifiable")
ITEM_STATUS = ("pending", "pass", "fail", "gap", "na", "blocked")
RELATION_KINDS = ("verifies", "artifact")

REF_RE = re.compile(r"^(?:(E\d{2,})/)?([A-Z])(\d+)(?:\.(\d+))?$")
TASK_REF_RE = re.compile(r"^(?:(E\d{2,})/)?(S\d{2,})$")
EPIC_RE = re.compile(r"^E\d{2,}$")
HANDOFF_ID_RE = re.compile(r"^X\d{2,}$")
HANDOFF_REF_RE = re.compile(r"^(X\d{2,})/(F\d+(?:\.\d+)*)$")

_HELD_LOCKS_GUARD = threading.Lock()
_HELD_LOCKS: dict[tuple[Path, int], int] = {}


@contextlib.contextmanager
def dlm_lock(host: Host, name: str, *, timeout: float = 10.0, stale_seconds: float = 120.0) -> Iterator[None]:
    """Cross-process and thread-safe re-entrant exclusive lock under ``<cache_dir>/dlm/locks/``."""
    del stale_seconds  # Kernel descriptor locks release immediately on process exit/crash.
    safe_name = re.sub(r"[^0-9A-Za-z_.-]+", "_", name)
    lock_dir = host.cache_dir / "dlm" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = (lock_dir / f"{safe_name}.lock").resolve()
    key = (lock_path, threading.get_ident())
    with _HELD_LOCKS_GUARD:
        if _HELD_LOCKS.get(key, 0) > 0:
            _HELD_LOCKS[key] += 1
            reentrant = True
        else:
            reentrant = False
    if reentrant:
        try:
            yield
        finally:
            with _HELD_LOCKS_GUARD:
                _HELD_LOCKS[key] -= 1
        return

    deadline = time.monotonic() + timeout
    attempt = 0
    fd: int | None = None
    while True:
        try:
            cand_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            if time.monotonic() >= deadline:
                raise DlmError(f"并发锁超时（{safe_name} 无法打开锁文件超过 {timeout:.1f}s）；请稍后重试")
            attempt += 1
            time.sleep(min(0.015 * attempt, 0.08))
            continue
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(cand_fd, 0, os.SEEK_SET)
                msvcrt.locking(cand_fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(cand_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    st_fd = os.fstat(cand_fd)
                    st_path = os.stat(lock_path)
                except OSError:
                    os.close(cand_fd)
                    continue
                if (st_fd.st_ino, st_fd.st_dev) != (st_path.st_ino, st_path.st_dev):
                    os.close(cand_fd)
                    continue
            try:
                os.ftruncate(cand_fd, 0)
                os.lseek(cand_fd, 0, os.SEEK_SET)
                payload = json.dumps({"pid": os.getpid(), "ts": time.time(), "name": safe_name}).encode("utf-8")
                os.write(cand_fd, payload)
            except OSError:
                pass
            fd = cand_fd
            break
        except OSError:
            os.close(cand_fd)
            if time.monotonic() >= deadline:
                raise DlmError(f"并发锁超时（{safe_name} 已被其他进程占用超过 {timeout:.1f}s）；请稍后重试")
            attempt += 1
            time.sleep(min(0.015 * attempt, 0.08))

    with _HELD_LOCKS_GUARD:
        _HELD_LOCKS[key] = 1
    try:
        yield
    finally:
        with _HELD_LOCKS_GUARD:
            cnt = _HELD_LOCKS.get(key, 1) - 1
            if cnt <= 0:
                _HELD_LOCKS.pop(key, None)
            else:
                _HELD_LOCKS[key] = cnt
        if cnt <= 0 and fd is not None:
            if os.name == "nt":
                import msvcrt
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                import fcntl
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass


def atomic_write_text(path: Path, text: str, *, expected_sha256: str | None = None) -> str:
    """Atomically write UTF-8 LF text with optional SHA-256 CAS check and Windows replace retry."""
    normalized = text.replace("\r\n", "\n")
    raw = normalized.encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    if expected_sha256 is not None and path.is_file():
        current_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if current_sha != expected_sha256:
            raise DlmError(
                f"{path.name}: 检测到并发写入冲突（磁盘 SHA-256 已变化），已中止覆盖以防丢失并发更新；请重新运行命令"
            )
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(1, 7):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except OSError as exc:
                last_err = exc
                time.sleep(0.025 * attempt)
        if last_err is not None:
            raise last_err
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return hashlib.sha256(raw).hexdigest()


def today() -> str:
    return _dt.date.today().isoformat()


def now() -> str:
    # Sessions run on hosts in different time zones; keep the UTC offset so
    # journal entries from different sessions stay comparable.
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z")


def slugify(title: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z]+", "_", title).strip("_").lower()
    if slug:
        return slug[:48]
    cjk_slug = re.sub(r"[^\w\u4e00-\u9fff]+", "_", title).strip("_")
    return cjk_slug[:24] or "epic"


def split_list(values: Iterable[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        for part in re.split(r"[,，\s]+", value or ""):
            if part:
                result.append(part)
    return result


def epic_dirs(host: Host) -> list[Path]:
    if not host.tasks_dir.is_dir():
        return []
    return sorted(p for p in host.tasks_dir.iterdir() if p.is_dir() and re.match(r"^E\d{2,}", p.name))


def find_epic_dir(host: Host, ref: str) -> Path:
    candidate = Path(ref)
    if not candidate.is_absolute():
        candidate = (Path.cwd() / ref)
    if candidate.is_dir() and (candidate / LEDGER).is_file():
        return candidate.resolve()
    if candidate.is_file() and candidate.name == LEDGER:
        return candidate.parent.resolve()
    match = re.match(r"^(E\d{2,})", Path(ref).name)
    if not match:
        raise DlmUsageError(f"无法识别 Epic：{ref}")
    hits = [p for p in epic_dirs(host) if re.match(rf"^{match.group(1)}(?:_|$)", p.name)]
    if len(hits) != 1:
        raise DlmUsageError(f"Epic {match.group(1)} 定位结果 {len(hits)} 个，需唯一")
    if not (hits[0] / LEDGER).is_file():
        raise DlmUsageError(f"{hits[0].name} 是历史（v1）记录：用 dlm legacy check 只读检查，续接需要持久化时 dlm adopt")
    return hits[0]


def next_epic_id(host: Host) -> str:
    matches = [re.match(r"^E(\d+)", p.name).group(1) for p in epic_dirs(host)]
    numbers = [int(m) for m in matches]
    # Follow the host's existing width (E01 or E001); default to three digits.
    width = max((len(m) for m in matches), default=3)
    return f"E{(max(numbers) + 1) if numbers else 1:0{width}d}"


class Ledger:
    def __init__(self, host: Host, epic_dir: Path, data: dict[str, Any], *, disk_sha256: str | None = None):
        self.host = host
        self.dir = epic_dir
        self.data = data
        self._original = copy.deepcopy(data)
        self._journal: list[str] = []
        self._disk_sha256 = disk_sha256

    # ---------------------------------------------------------------- storage
    @classmethod
    def load(cls, host: Host, ref: str | Path) -> "Ledger":
        epic_dir = find_epic_dir(host, str(ref))
        path = epic_dir / LEDGER
        raw_bytes = path.read_bytes()
        disk_sha = hashlib.sha256(raw_bytes).hexdigest()
        try:
            data = json.loads(raw_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DlmError(f"{host.rel(path)}: JSON 无法解析：{exc}") from exc
        if data.get("schema") != SCHEMA:
            raise DlmError(f"{host.rel(path)}: 不支持的 schema {data.get('schema')!r}（需要 {SCHEMA}）")
        return cls(host, epic_dir, data, disk_sha256=disk_sha)

    @classmethod
    def new(cls, host: Host, epic_dir: Path, epic: dict[str, Any]) -> "Ledger":
        data: dict[str, Any] = {"schema": SCHEMA, "epic": epic,
                                "boundary": {k: [] for k in ("write", "generated", "read_only", "forbidden")},
                                "tasks": []}
        for name in COLLECTIONS.values():
            data[name] = []
        data["events"] = []
        return cls(host, epic_dir, data, disk_sha256=None)

    @property
    def epic(self) -> dict[str, Any]:
        return self.data["epic"]

    @property
    def epic_id(self) -> str:
        return self.epic["id"]

    def changed(self) -> bool:
        return self.data != self._original

    def save(self, dry_run: bool = False) -> None:
        if dry_run:
            return
        with dlm_lock(self.host, f"epic_{self.epic_id}"):
            self.dir.mkdir(parents=True, exist_ok=True)
            if self._journal:
                events = self.data.setdefault("events", [])
                events.extend(self._journal)
                self._journal.clear()
            text = json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"
            self._disk_sha256 = atomic_write_text(
                self.dir / LEDGER,
                text,
                expected_sha256=self._disk_sha256,
            )
            self._original = copy.deepcopy(self.data)

    def log(self, command: str, text: str) -> None:
        self.data.setdefault("events", []).append({"ts": now(), "cmd": command, "detail": text})

    # --------------------------------------------------------------- identity
    def collection(self, prefix: str) -> list[dict[str, Any]]:
        if prefix == TASK_PREFIX:
            return self.data["tasks"]
        return self.data.setdefault(COLLECTIONS[prefix], [])

    def next_id(self, prefix: str) -> str:
        digits = [re.sub(r"\D", "", item["id"]) for item in self.collection(prefix)]
        numbers = [int(d or 0) for d in digits]
        number = (max(numbers) + 1) if numbers else 1
        if prefix == TASK_PREFIX:
            width = max((len(d) for d in digits), default=3)
            return f"S{number:0{width}d}"
        return f"{prefix}{number}"

    def add(self, prefix: str, entity: dict[str, Any]) -> dict[str, Any]:
        entity = {"id": self.next_id(prefix), **entity}
        self.collection(prefix).append(entity)
        return entity

    def get(self, ref: str, prefix: str | None = None) -> dict[str, Any]:
        found = self.find(ref, prefix)
        if found is None:
            raise DlmError(f"{self.epic_id}: 引用 {ref} 不存在")
        return found

    def find(self, ref: str, prefix: str | None = None) -> dict[str, Any] | None:
        ref = ref.strip()
        if TASK_REF_RE.match(ref):
            epic, task_id = TASK_REF_RE.match(ref).groups()
            if epic and epic != self.epic_id:
                return None
            return next((t for t in self.data["tasks"] if t["id"] == task_id), None)
        match = REF_RE.match(ref)
        if not match or (prefix and match.group(2) != prefix):
            return None
        epic, letter, number, item = match.groups()
        if epic and epic != self.epic_id:
            return None
        if letter not in COLLECTIONS:
            return None
        entity = next((e for e in self.collection(letter) if e["id"] == f"{letter}{number}"), None)
        if entity is not None and item is not None:
            return next((i for i in entity.get("items", []) if i["id"] == ref.split("/")[-1]), None)
        return entity

    def task(self, ref: str) -> dict[str, Any]:
        task = self.find(ref)
        if task is None or not task["id"].startswith(TASK_PREFIX):
            raise DlmError(f"{self.epic_id}: 任务 {ref} 不存在")
        return task


def resolve_external(host: Host, ref: str, current: Ledger) -> tuple[Ledger, dict[str, Any]] | None:
    """Resolve ``E012/A3`` style references, loading other ledgers when needed."""
    match = REF_RE.match(ref) or TASK_REF_RE.match(ref)
    if not match:
        return None
    epic = match.group(1)
    if not epic or epic == current.epic_id:
        found = current.find(ref)
        return (current, found) if found is not None else None
    try:
        other = Ledger.load(host, epic)
    except (DlmError, DlmUsageError):
        return None
    found = other.find(ref)
    return (other, found) if found is not None else None
