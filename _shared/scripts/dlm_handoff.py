#!/usr/bin/env python3
"""Cross-session / concurrent-worktree review handoff inbox (``_handoffs/X###_<slug>/``).

Design invariants:
1. Triage commands (``create``, ``add``, ``split``, ``route``, ``defer``, ``dismiss``) read and write
   exclusively under ``<tasks_dir>/_handoffs/X###_<slug>/``—never mutating concurrent ``Exxx/ledger.json``
   or ``backlog.md``.
2. Mid-stream subtasks ``S001..S00k`` are never interrupted by unaccepted external handoffs; blocking
   enforcement converges at ``dlm epic close <E>`` (with a non-blocking ``[HANDOFF-SWEEP]`` hint once all
   subtask obligations leave ``open``).
3. Static finding states live in ``handoff.json`` (``open | split | accepted | deferred | dismissed``);
   ``in_progress`` and ``verified`` are derived dynamically from the target Epic's ``ledger.json``
   requiring terminal obligation status, explicit ``V.handoffs`` full-scope evidence, and task review sign-off.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import dlm_order as order
import dlm_paths as paths
import dlm_render as render
import dlm_scope as scope
from dlm_config import DlmError, DlmUsageError, Host
from dlm_invariants import (
    Finding,
    Report,
    blank,
    check_ledger,
    find_ephemeral_context_ref,
    locator_state,
    markdown_headings,
    user_decision,
)
from dlm_model import (
    ARTIFACT_STATES,
    EPIC_RE,
    HANDOFF_ID_RE,
    HANDOFF_REF_RE,
    ITEM_STATUS,
    LEDGER,
    Ledger,
    atomic_write_text,
    dlm_lock,
    epic_dirs,
    find_epic_dir,
    now,
    slugify,
    split_list,
    today,
)
from dlm_signals import ledger_signals
from dlm_status import artifact_ready, obligation_status, owned

HANDOFFS_SUBDIR = "_handoffs"
HANDOFF_SCHEMA = "dlm.handoff/1"
HANDOFF_JSON = "handoff.json"
HANDOFF_README = "README.md"
HANDOFF_REPORT = "report.md"
HANDOFF_INVENTORY = "inventory.json"

HANDOFF_KINDS = ("review", "audit", "qa", "other")
SEVERITIES = ("P0", "P1", "P2")
CATEGORIES = ("defect", "gap", "regression", "boundary", "gate", "doc")
STORED_FINDING_STATUS = ("open", "split", "accepted", "deferred", "dismissed")
TERMINAL_DERIVED_STATUS = {"verified", "dismissed"}
NON_BLOCKING_DERIVED_STATUS = {"verified", "dismissed", "deferred"}

FINDING_ID_RE = re.compile(r"^F(\d+)(?:\.(\d+))*$")
FILE_URI_LINK_RE = re.compile(r"(\[[^\]]+\])\((file:///[^)\s]+)\)", re.IGNORECASE)
BARE_FILE_URI_RE = re.compile(r"file:///[^\s)`\"'>]+", re.IGNORECASE)


def _inline_code(text: str) -> str:
    return f"`` {text} ``" if "`" in text else f"`{text}`"


# ------------------------------------------------------------------ storage & lookup
def handoffs_root(host: Host) -> Path:
    return host.tasks_dir / HANDOFFS_SUBDIR


def handoff_dirs(host: Host) -> list[Path]:
    root = handoffs_root(host)
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and re.match(r"^X\d{2,}(?:_|$)", p.name))


def find_handoff_dir(host: Host, ref: str) -> Path:
    raw = str(ref or "").strip()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path.cwd() / raw
    if candidate.is_dir() and (candidate / HANDOFF_JSON).is_file():
        return candidate.resolve()
    if candidate.is_file() and candidate.name == HANDOFF_JSON:
        return candidate.parent.resolve()
    hid_part = raw.split("/", 1)[0]
    m = re.match(r"^(X\d{2,})", Path(hid_part).name)
    if not m:
        raise DlmUsageError(f"无法识别交接包编号：{ref}（示例：X001）")
    hid = m.group(1)
    hits = [p for p in handoff_dirs(host) if re.match(rf"^{hid}(?:_|$)", p.name)]
    if len(hits) != 1:
        raise DlmUsageError(f"交接包 {hid} 定位结果 {len(hits)} 个，需唯一存在")
    return hits[0]


def _canonical_handoff_id(host: Host, ref: str) -> tuple[Path, str]:
    directory = find_handoff_dir(host, ref)
    m = re.match(r"^(X\d{2,})", directory.name)
    if m:
        return directory, m.group(1)
    raw = json.loads((directory / HANDOFF_JSON).read_text(encoding="utf-8-sig"))
    return directory, str(raw.get("id") or directory.name)


def next_handoff_id(host: Host) -> str:
    matches = [m.group(1) for p in handoff_dirs(host) if (m := re.match(r"^X(\d+)", p.name))]
    numbers = [int(x) for x in matches]
    width = max((len(x) for x in matches), default=3)
    return f"X{(max(numbers) + 1) if numbers else 1:0{width}d}"


class Handoff:
    def __init__(self, host: Host, directory: Path, data: dict[str, Any], *, disk_sha256: str | None = None):
        self.host = host
        self.dir = directory
        self.data = data
        self._original = copy.deepcopy(data)
        self._disk_sha256 = disk_sha256

    @classmethod
    def load(cls, host: Host, ref: str | Path) -> "Handoff":
        directory = ref if isinstance(ref, Path) and ref.is_dir() else find_handoff_dir(host, str(ref))
        path = directory / HANDOFF_JSON
        if not path.is_file():
            raise DlmError(f"{host.rel(path)}: 缺失 {HANDOFF_JSON}")
        raw_bytes = path.read_bytes()
        disk_sha = hashlib.sha256(raw_bytes).hexdigest()
        try:
            data = json.loads(raw_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DlmError(f"{host.rel(path)}: JSON 无法解析：{exc}") from exc
        if data.get("schema") != HANDOFF_SCHEMA:
            raise DlmError(f"{host.rel(path)}: 不支持的 schema {data.get('schema')!r}（需要 {HANDOFF_SCHEMA}）")
        return cls(host, directory, data, disk_sha256=disk_sha)

    @classmethod
    def new(
        cls,
        host: Host,
        directory: Path,
        *,
        hid: str,
        slug: str,
        title: str,
        kind: str = "review",
        reviewer_context: str = "",
        baseline_git_heads: dict[str, str] | None = None,
    ) -> "Handoff":
        data: dict[str, Any] = {
            "schema": HANDOFF_SCHEMA,
            "id": hid,
            "slug": slug,
            "title": title,
            "kind": kind,
            "created": today(),
            "updated": now(),
            "reviewer_context": reviewer_context,
            "baseline_git_heads": baseline_git_heads or {},
            "report_file": "",
            "inventory_file": "",
            "inventory_summary": None,
            "findings": [],
            "events": [],
        }
        return cls(host, directory, data, disk_sha256=None)

    @property
    def id(self) -> str:
        return str(self.data.get("id") or "")

    @property
    def findings(self) -> list[dict[str, Any]]:
        return self.data.setdefault("findings", [])

    def log(self, cmd: str, detail: str) -> None:
        self.data["updated"] = now()
        self.data.setdefault("events", []).append({"ts": now(), "cmd": cmd, "detail": detail})

    def next_finding_id(self) -> str:
        nums = [
            int(m.group(1))
            for f in self.findings
            if (m := FINDING_ID_RE.match(str(f.get("id") or "")))
        ]
        return f"F{(max(nums) + 1) if nums else 1}"

    def find(self, ref: str) -> dict[str, Any] | None:
        token = (ref or "").strip()
        if "/" in token:
            h_part, f_part = token.split("/", 1)
            if h_part != self.id:
                return None
            token = f_part
        direct = next((f for f in self.findings if f.get("id") == token), None)
        if direct is not None:
            return direct
        ext_hits = [f for f in self.findings if f.get("external_code") == token]
        return ext_hits[0] if len(ext_hits) == 1 else None

    def get(self, ref: str) -> dict[str, Any]:
        found = self.find(ref)
        if found is None:
            raise DlmError(f"{self.id}: 复检条目 {ref!r} 不存在")
        return found

    def save(self, dry_run: bool = False) -> None:
        if dry_run:
            return
        with dlm_lock(self.host, f"handoff_{self.id}"):
            self.dir.mkdir(parents=True, exist_ok=True)
            text = json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"
            self._disk_sha256 = atomic_write_text(
                self.dir / HANDOFF_JSON,
                text,
                expected_sha256=self._disk_sha256,
            )
            self._original = copy.deepcopy(self.data)


def load_all_handoffs(host: Host) -> list[Handoff]:
    loaded: list[Handoff] = []
    for d in handoff_dirs(host):
        if (d / HANDOFF_JSON).is_file():
            loaded.append(Handoff.load(host, d))
    return loaded


def resolve_handoff_finding(host: Host, ref: str, cache: dict[str, Handoff] | None = None) -> tuple[Handoff, dict[str, Any]] | None:
    m = HANDOFF_REF_RE.match((ref or "").strip())
    if not m:
        return None
    hid, fid = m.groups()
    if cache is not None and hid in cache:
        ho = cache[hid]
    else:
        try:
            ho = Handoff.load(host, hid)
        except (DlmError, DlmUsageError):
            return None
        if cache is not None:
            cache[hid] = ho
    finding = ho.find(fid)
    return (ho, finding) if finding is not None else None


# ------------------------------------------------------------------ report & inventory sanitization
def _file_uri_to_rel_target(host: Host, handoff_dir: Path, uri: str) -> str | None:
    import posixpath
    from urllib.parse import unquote

    raw = uri.strip()
    if not raw.lower().startswith("file:///"):
        return None
    body, sep, frag = raw[len("file:///") :].partition("#")
    decoded = unquote(body)
    if os.name != "nt" and not decoded.startswith("/") and not re.match(r"^[A-Za-z]:", decoded):
        decoded = "/" + decoded
    dec_posix = decoded.replace("\\", "/")
    rel_to_root_str: str | None = None
    for root_cand in (host.root.as_posix().rstrip("/"), host.root.resolve().as_posix().rstrip("/")):
        if os.name == "nt":
            if dec_posix.lower().startswith(root_cand.lower() + "/"):
                rel_to_root_str = paths.norm(dec_posix[len(root_cand) + 1 :])
                break
        elif dec_posix.startswith(root_cand + "/"):
            rel_to_root_str = paths.norm(dec_posix[len(root_cand) + 1 :])
            break
    if rel_to_root_str is None:
        try:
            rel_to_root_str = paths.norm(Path(decoded).resolve().relative_to(host.root.resolve()).as_posix())
        except Exception:  # noqa: BLE001
            return None
    handoff_rel = paths.norm(host.rel(handoff_dir))
    if not handoff_rel or handoff_rel.startswith(".."):
        target_abs = (host.root / rel_to_root_str).resolve()
        rel_from_handoff = os.path.relpath(target_abs, handoff_dir.resolve()).replace("\\", "/")
    else:
        rel_from_handoff = posixpath.relpath(rel_to_root_str, handoff_rel)
    return f"{rel_from_handoff}#{frag}" if sep else rel_from_handoff


def sanitize_report_markdown(host: Host, handoff_dir: Path, raw_text: str) -> str:
    """Rewrite host-root ``file:///`` URIs into portable relative links and enforce ``I13`` hygiene."""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")

    def _repl_link(m: re.Match[str]) -> str:
        label, uri = m.group(1), m.group(2)
        rel_target = _file_uri_to_rel_target(host, handoff_dir, uri)
        if rel_target is not None:
            return f"{label}({rel_target})"
        return m.group(0)

    text = FILE_URI_LINK_RE.sub(_repl_link, text)

    def _repl_bare(m: re.Match[str]) -> str:
        uri = m.group(0)
        rel_target = _file_uri_to_rel_target(host, handoff_dir, uri)
        if rel_target is not None:
            return rel_target
        return uri

    text = BARE_FILE_URI_RE.sub(_repl_bare, text)

    eph = find_ephemeral_context_ref(text)
    if eph:
        raise DlmError(
            f"[ERROR] I13: 复检报告正文仍含跨设备不可复现的本机或临时会话路径 {eph!r}；请移除或改为仓库相对路径后再落盘"
        )
    if BARE_FILE_URI_RE.search(text):
        bad_uri = BARE_FILE_URI_RE.search(text).group(0)  # type: ignore[union-attr]
        raise DlmError(
            f"[ERROR] I13: 复检报告包含指向宿主仓库外的本机绝对 URI {bad_uri!r}；请改为仓库相对路径或纯文本说明"
        )
    if not text.endswith("\n"):
        text += "\n"
    return text


def normalize_inventory_snapshot(raw_data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
    items = raw_data.get("items")
    if not isinstance(items, list) or not items:
        raise DlmError("复检盘点快照 inventory.json 必须包含非空 items 数组")
    counts_counter: Counter[str] = Counter()
    normalized_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise DlmError(f"inventory.json 第 {idx} 项必须是对象")
        iid = str(item.get("id") or f"OBJ-{idx:02d}").strip()
        if iid in seen_ids:
            raise DlmError(f"inventory.json 条目编号重复：{iid}")
        seen_ids.add(iid)
        st = str(item.get("status") or "").strip().lower()
        if st not in ITEM_STATUS:
            raise DlmError(f"inventory.json 条目 {iid} 状态 {st!r} 非法（允许 {'/'.join(ITEM_STATUS)}）")
        counts_counter[st] += 1
        entry = dict(item)
        entry["id"] = iid
        entry["status"] = st
        normalized_items.append(entry)
    summary = {
        "total": len(normalized_items),
        "pass": counts_counter["pass"],
        "fail": counts_counter["fail"],
        "gap": counts_counter["gap"],
        "na": counts_counter["na"],
        "blocked": counts_counter["blocked"],
        "pending": counts_counter["pending"],
    }
    declared = raw_data.get("counts") or raw_data.get("summary")
    if isinstance(declared, dict):
        for k, v in summary.items():
            if k in declared and int(declared[k]) != v:
                raise DlmError(f"inventory.json 声明的 {k}={declared[k]} 与明细统计 {v} 不一致")
    snapshot = {
        "name": str(raw_data.get("name") or "review_inventory"),
        "reference": str(raw_data.get("reference") or ""),
        "counts": summary,
        "items": normalized_items,
    }
    return snapshot, summary


# ------------------------------------------------------------------ derived status & wait_for
def _load_ledger_cached(host: Host, epic_id: str, cache: dict[str, Ledger | None]) -> Ledger | None:
    if epic_id not in cache:
        try:
            cache[epic_id] = Ledger.load(host, epic_id)
        except (DlmError, DlmUsageError):
            cache[epic_id] = None
    return cache[epic_id]


# Public name for sibling skills (e.g. dlm-dispatch-hub) that share one ledger cache with handoff checks.
load_ledger_cached = _load_ledger_cached


def _resolve_active_obligation_and_owner(
    ledger: Ledger,
    obl_id: str,
    fallback_task_id: str,
) -> tuple[dict[str, Any] | None, str]:
    """Follow ``superseded`` ``resolution.by`` replacement chains and return ``(effective_obl, effective_task_id)``."""
    obl = ledger.find(obl_id, "O")
    seen: set[str] = set()
    while obl is not None and obl["id"] not in seen:
        seen.add(obl["id"])
        if obligation_status(ledger, obl) == "superseded":
            by_id = str((obl.get("resolution") or {}).get("by") or "").strip()
            if by_id:
                nxt = ledger.find(by_id, "O")
                if nxt is not None:
                    obl = nxt
                    continue
        break
    if obl is None:
        return None, fallback_task_id
    owner_val = str(obl.get("owner") or "").strip()
    eff_task = owner_val if owner_val.startswith("S") else fallback_task_id
    return obl, eff_task


def derived_finding_status(
    host: Host,
    handoff: Handoff,
    finding: dict[str, Any],
    *,
    ledger_cache: dict[str, Ledger | None] | None = None,
) -> str:
    """Compute live status without mutating ``handoff.json`` on task/Epic completion."""
    cache = ledger_cache if ledger_cache is not None else {}
    stored = str(finding.get("status") or "open")
    if stored == "split":
        children_ids = list(finding.get("children") or [])
        if not children_ids:
            return "open"
        c_states = []
        for cid in children_ids:
            child = handoff.find(cid)
            c_states.append(
                derived_finding_status(host, handoff, child, ledger_cache=cache) if child is not None else "unknown"
            )
        if "unknown" in c_states:
            return "unknown"
        if all(s == "dismissed" for s in c_states):
            return "dismissed"
        if all(s in TERMINAL_DERIVED_STATUS for s in c_states):
            return "verified"
        if all(s in NON_BLOCKING_DERIVED_STATUS for s in c_states):
            return "deferred"
        if any(s in {"in_progress", "verified"} for s in c_states):
            return "in_progress"
        return "open"
    if stored in {"open", "deferred", "dismissed"}:
        return stored
    if stored != "accepted":
        return "unknown"

    acc = finding.get("accepted_by") or {}
    epic_id = str(acc.get("epic") or "").strip()
    fallback_task_id = str(acc.get("task") or "").strip()
    obl_id = str(acc.get("obligation") or "").strip()
    full_ref = f"{handoff.id}/{finding['id']}"
    if not epic_id or not obl_id:
        return "unknown"
    ledger = _load_ledger_cached(host, epic_id, cache)
    if ledger is None:
        return "unknown"
    obl, task_id = _resolve_active_obligation_and_owner(ledger, obl_id, fallback_task_id)
    if obl is None:
        return "unknown"
    ost = obligation_status(ledger, obl)
    if ost in {"waived", "superseded"}:
        # Already backed by user decision I8 in target ledger (with no active replacement obligation)
        return "verified"
    if ost != "verified":
        return "in_progress"
    # Anti-free-riding: require explicit V.handoffs full-scope valid evidence + task close review line!
    has_valid_ev = False
    for v in ledger.collection("V"):
        if v.get("status", "valid") != "valid" or v.get("scope") != "full":
            continue
        if full_ref not in (v.get("handoffs") or []):
            continue
        lstate = locator_state(host, str(v.get("locator") or ""))
        if lstate in {"ok", "external", "unavailable"}:
            has_valid_ev = True
            break
    if not has_valid_ev:
        return "in_progress"
    if task_id:
        t_obj = ledger.find(task_id, "S")
        if t_obj is None or t_obj.get("status") != "done":
            return "in_progress"
        rev_lines = ((t_obj.get("review") or {}).get("lines")) or {}
        if blank(rev_lines.get(full_ref)):
            return "in_progress"
    return "verified"


def accepted_handoffs_for_task(
    host: Host,
    epic_id: str,
    task_id: str,
    *,
    ledger: Ledger | None = None,
) -> list[dict[str, Any]]:
    """Return all handoff findings currently owned by ``(epic_id, task_id)``."""
    results: list[dict[str, Any]] = []
    ledger_cache: dict[str, Ledger | None] = {epic_id: ledger} if ledger is not None else {}
    lg = ledger if ledger is not None else _load_ledger_cached(host, epic_id, ledger_cache)
    for ho in load_all_handoffs(host):
        for f in ho.findings:
            if f.get("status") != "accepted":
                continue
            acc = f.get("accepted_by") or {}
            if acc.get("epic") != epic_id:
                continue
            raw_obl_id = str(acc.get("obligation") or "").strip()
            fallback_tid = str(acc.get("task") or "").strip()
            eff_obl_id = raw_obl_id
            eff_tid = fallback_tid
            if lg is not None and raw_obl_id:
                eff_obl, eff_tid = _resolve_active_obligation_and_owner(lg, raw_obl_id, fallback_tid)
                if eff_obl is not None:
                    eff_obl_id = eff_obl["id"]
                    if obligation_status(lg, eff_obl) == "transferred":
                        continue
            if eff_tid == task_id:
                results.append({
                    "ref": f"{ho.id}/{f['id']}",
                    "handoff_id": ho.id,
                    "finding_id": f["id"],
                    "external_code": f.get("external_code", ""),
                    "severity": f.get("severity", ""),
                    "blocking": bool(f.get("blocking", True)),
                    "title": f.get("title", ""),
                    "obligation": eff_obl_id,
                    "derived_status": derived_finding_status(host, ho, f, ledger_cache=ledger_cache),
                })
    return results


def evaluate_wait_for(
    host: Host,
    handoff: Handoff,
    finding: dict[str, Any],
    *,
    handoff_cache: dict[str, Handoff] | None = None,
    ledger_cache: dict[str, Ledger | None] | None = None,
    git_dirty_cache: list[str] | None = None,
    ignore_epic_worktree: str | None = None,
) -> tuple[bool, list[str]]:
    """Evaluate ``finding['wait_for']`` tokens. Returns ``(is_ready, unmet_reasons)``."""
    waits = list(finding.get("wait_for") or [])
    if not waits:
        return True, []
    h_cache = handoff_cache if handoff_cache is not None else {handoff.id: handoff}
    l_cache = ledger_cache if ledger_cache is not None else {}
    unmet: list[str] = []

    if git_dirty_cache is None and any(str(w).startswith("worktree:") for w in waits):
        ok_g, dirty, _ = scope.git_changes(host.root)
        git_dirty_cache = dirty if ok_g else []

    for raw in waits:
        tok = str(raw or "").strip()
        if not tok:
            continue
        if tok.startswith("worktree:"):
            glob_pat = paths.validate_pattern(tok[len("worktree:") :])
            # Check active subtasks in other Epics holding overlapping write globs
            active_holders = order.cross_epic_active_overlaps(
                host, ignore_epic_worktree or "", [glob_pat]
            )
            if active_holders:
                holders_str = ", ".join(f"{e}/{s}" for e, s, _ in active_holders)
                unmet.append(f"{tok}（活跃任务占用：{holders_str}）")
                continue
            if not ignore_epic_worktree and git_dirty_cache is not None:
                dirty_hits = [p for p in git_dirty_cache if paths.matches(p, glob_pat)]
                if dirty_hits:
                    sample = ", ".join(dirty_hits[:2]) + (f" 等 {len(dirty_hits)} 项" if len(dirty_hits) > 2 else "")
                    unmet.append(f"{tok}（未提交改动：{sample}）")
            continue
        if tok.startswith("epic:"):
            eid = tok[len("epic:") :].strip()
            lg = _load_ledger_cached(host, eid, l_cache)
            if lg is None:
                unmet.append(f"{tok}（Epic 不存在）")
            elif lg.epic.get("status") != "done":
                unmet.append(f"{tok}（当前 {lg.epic.get('status')}）")
            continue
        # Handoff finding ref: X###/F# or local F#
        f_ref = tok if "/" in tok else f"{handoff.id}/{tok}"
        if HANDOFF_REF_RE.match(f_ref):
            resolved = resolve_handoff_finding(host, f_ref, cache=h_cache)
            if resolved is None:
                unmet.append(f"{f_ref}（不存在）")
            else:
                dst = derived_finding_status(host, resolved[0], resolved[1], ledger_cache=l_cache)
                if dst not in TERMINAL_DERIVED_STATUS:
                    unmet.append(f"{f_ref}（当前 {dst}）")
            continue
        # Artifact ref: Exxx/Ay[:state]
        art_part, _, req_state = tok.partition(":")
        req_state = req_state or "verified"
        m_art = re.match(r"^(E\d{2,})/(A\d+)$", art_part)
        if m_art and req_state in ARTIFACT_STATES:
            lg = _load_ledger_cached(host, m_art.group(1), l_cache)
            art = lg.find(m_art.group(2), "A") if lg is not None else None
            if art is None:
                unmet.append(f"{tok}（产物不存在）")
            elif not artifact_ready(str(art.get("state") or ""), req_state):
                unmet.append(f"{art_part}（{art.get('state')} < {req_state}）")
            continue
        unmet.append(f"{tok}（未识别等待条件）")
    return len(unmet) == 0, unmet


# ------------------------------------------------------------------ Epic-close 4-condition gate & tail sweep
def persisted_epic_attributed_paths(ledger: Ledger) -> set[str]:
    """Union of persisted subtask ``attributed_paths`` plus current in-scope dirty paths for ``ledger``."""
    collected: set[str] = set()
    for t in ledger.collection("S"):
        rev = t.get("review") or {}
        for p in rev.get("attributed_paths") or []:
            collected.add(paths.norm(p))
        for r_item in t.get("reviews") or []:
            for p in r_item.get("attributed_paths") or []:
                collected.add(paths.norm(p))
        if t.get("status") in {"active", "blocked"}:
            res = scope.attribute_for_task(ledger, t)
            if res.known:
                for p in res.in_scope_attributed:
                    collected.add(paths.norm(p))
    return collected


def _untriaged_finding_hits_epic(ledger: Ledger, epic_paths: set[str], f_paths: list[str]) -> bool:
    if not epic_paths or not f_paths:
        return False
    epic_boundary = ledger.data.get("boundary") or {}
    for fp in f_paths:
        kind, _ = paths.classify(paths.sample_path(fp), epic_boundary)
        if kind in {"read_only", "forbidden"}:
            return False
    return any(paths.matches(ep, fp) or paths.patterns_overlap(ep, fp) for ep in epic_paths for fp in f_paths)


def epic_close_handoff_blockers(
    host: Host,
    ledger: Ledger,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(blocking_items, non_blocking_reminders)`` for ``dlm epic close <E>``."""
    all_ho = load_all_handoffs(host)
    if not all_ho:
        return [], []
    eid = ledger.epic_id
    l_cache: dict[str, Ledger | None] = {eid: ledger}
    epic_paths = persisted_epic_attributed_paths(ledger)
    verifies_targets = {
        str(r.get("target") or "")
        for r in (ledger.epic.get("relations") or [])
        if r.get("kind") == "verifies" and r.get("target")
    }
    verified_epic_paths: dict[str, set[str]] = {}
    for v_eid in verifies_targets:
        v_lg = _load_ledger_cached(host, v_eid, l_cache)
        if v_lg is not None:
            verified_epic_paths[v_eid] = persisted_epic_attributed_paths(v_lg)

    blockers: list[dict[str, Any]] = []
    reminders: list[dict[str, Any]] = []
    for ho in all_ho:
        for f in ho.findings:
            if f.get("status") == "split":
                continue
            dst = derived_finding_status(host, ho, f, ledger_cache=l_cache)
            if dst in NON_BLOCKING_DERIVED_STATUS:
                continue
            acc_epic = str((f.get("accepted_by") or {}).get("epic") or "")
            tgt_epic = str(f.get("target_epic") or "")
            src_epic = str(f.get("source_epic") or "")
            f_paths = [paths.norm(p) for p in (f.get("paths") or []) if p]
            reason = ""
            if acc_epic == eid:
                reason = f"已承接至 {eid}/{(f.get('accepted_by') or {}).get('task') or '?'}（当前 {dst}，需登记 V.handoffs 全量证据并完成复盘）"
            elif tgt_epic == eid:
                reason = f"已路由至 {eid}（当前 {dst}）"
            elif src_epic == eid and not tgt_epic and not acc_epic:
                reason = f"源头归属 {eid} 且尚未路由或收口（当前 {dst}）"
            elif not tgt_epic and not src_epic and not acc_epic and _untriaged_finding_hits_epic(ledger, epic_paths, f_paths):
                reason = f"未分诊条目命中 {eid} 实际改动文件"
            elif verifies_targets:
                for v_eid in sorted(verifies_targets):
                    if acc_epic == v_eid or tgt_epic == v_eid or (src_epic == v_eid and not tgt_epic and not acc_epic):
                        reason = f"被验证 Epic {v_eid} 仍存未闭环项（当前 {dst}）"
                        break
                    v_lg = _load_ledger_cached(host, v_eid, l_cache)
                    if (
                        v_lg is not None
                        and not tgt_epic
                        and not src_epic
                        and not acc_epic
                        and _untriaged_finding_hits_epic(v_lg, verified_epic_paths.get(v_eid, set()), f_paths)
                    ):
                        reason = f"被验证 Epic {v_eid} 改动路径存在未分诊阻断项"
                        break
            if not reason:
                continue
            item_info = {
                "ref": f"{ho.id}/{f['id']}",
                "external_code": f.get("external_code", ""),
                "severity": f.get("severity", ""),
                "blocking": bool(f.get("blocking", True)),
                "status": dst,
                "title": f.get("title", ""),
                "reason": reason,
            }
            if f.get("blocking", True):
                blockers.append(item_info)
            else:
                reminders.append(item_info)
    return blockers, reminders


def is_epic_at_tail_sweep_point(ledger: Ledger) -> bool:
    """True when no ``draft`` subtasks remain and every subtask-owned obligation has left ``open``."""
    tasks = ledger.collection("S")
    if not tasks:
        return False
    if any(t.get("status") == "draft" for t in tasks):
        return False
    subtask_obls = [o for o in ledger.collection("O") if str(o.get("owner") or "").startswith("S")]
    if any(obligation_status(ledger, o) == "open" for o in subtask_obls):
        return False
    return True


def tail_sweep_notice(host: Host, ledger: Ledger) -> list[str]:
    """Non-blocking tail sweep prompt printed once mainline subtask obligations are finished."""
    if not is_epic_at_tail_sweep_point(ledger):
        return []
    blockers, reminders = epic_close_handoff_blockers(host, ledger)
    if not blockers and not reminders:
        return []
    out: list[str] = []
    if blockers:
        unaccepted = [b["ref"] for b in blockers if b["status"] == "open"]
        in_prog = [b["ref"] for b in blockers if b["status"] != "open"]
        out.append(
            f"[HANDOFF-SWEEP] {ledger.epic_id} 主线义务已收尾，检测到 _handoffs 中有 {len(blockers)} 项待收口阻断项"
            "（尝试 dlm epic close 时将硬性拦截；请在提请全量最终验收前合并收口）："
        )
        for b in blockers[:8]:
            code_tag = f"[{b['external_code']}] " if b["external_code"] else ""
            out.append(f"  - {b['ref']} ({b['severity']}/{b['status']}) {code_tag}{b['title']} — {b['reason']}")
        if len(blockers) > 8:
            out.append(f"  - … 其余 {len(blockers) - 8} 项（运行 dlm handoff list --epic {ledger.epic_id} 查看完整清单）")
        if unaccepted:
            by_ho: dict[str, list[str]] = {}
            for ref in unaccepted:
                hid, fid = ref.split("/", 1)
                by_ho.setdefault(hid, []).append(fid)
            cmds = [
                f"dlm handoff accept {hid} {','.join(fids)} --into {ledger.epic_id} --new-task"
                for hid, fids in by_ho.items()
            ]
            out.append("  ↳ 尾部一键承接建议：" + " ； ".join(cmds))
        elif in_prog:
            out.append(f"  ↳ 已承接项待闭环：{', '.join(in_prog)}（登记 dlm evidence --handoffs ... --scope full 后关闭收口子任务）")
    if reminders:
        refs = ", ".join(r["ref"] for r in reminders[:6])
        out.append(f"[HANDOFF-INFO] {ledger.epic_id} 另有 {len(reminders)} 项非阻断评估/打磨项可顺带核对：{refs}")
    return out


# ------------------------------------------------------------------ validation & authorization
def _resolve_user_auth(
    host: Host,
    *,
    decision_ref: str | None,
    user_quote: str | None,
    session: str | None,
    what: str,
) -> dict[str, str]:
    """Validate dual-track I8 user authorization (either Exxx/D# user decision or verbatim quote)."""
    if decision_ref:
        raw = decision_ref.strip()
        m = re.match(r"^(E\d{2,})/(D\d+)$", raw)
        if not m:
            raise DlmError(f"[ERROR] I8: {what}引用的决议必须写成 Exxx/D# 格式（收到 {raw!r}）")
        lg = Ledger.load(host, m.group(1))
        dec = user_decision(lg, m.group(2))
        if dec is None:
            raise DlmError(f"[ERROR] I8: {raw} 不是含用户确认原话的 user 决议")
        return {
            "auth_kind": "decision",
            "decision": raw,
            "user_quote": str(dec.get("quote") or "").strip(),
            "session": str(session or dec.get("session") or ""),
        }
    if not blank(user_quote):
        return {
            "auth_kind": "user_quote",
            "decision": "",
            "user_quote": str(user_quote).strip(),
            "session": str(session or ""),
        }
    raise DlmError(
        f"[ERROR] I8: {what}需要明确的用户授权留痕（传 --decision Exxx/D# 或 --user-quote \"<用户确认原话>\"）"
    )


def validate_target_epic_for_paths(host: Host, target_epic: str, f_paths: list[str], *, allow_done: bool = False) -> Ledger:
    if not EPIC_RE.match(target_epic):
        raise DlmUsageError(f"目标 Epic 编号格式非法：{target_epic}")
    lg = Ledger.load(host, target_epic)
    if not allow_done and lg.epic.get("status") == "done":
        raise DlmError(
            f"目标 Epic {lg.epic_id} 已处于 done 状态，禁止将未闭环复检项静默甩给已关闭 Epic；"
            "请路由给当前活跃的承接 Epic，或保持 target_epic 为空并在全局待办中专项收口"
        )
    epic_boundary = lg.data.get("boundary") or {}
    parents = (epic_boundary.get("write") or []) + (epic_boundary.get("generated") or [])
    for pat in f_paths:
        pat_norm = paths.validate_pattern(pat)
        if parents and not any(paths.within(pat_norm, p) or paths.matches(pat_norm, p) for p in parents):
            raise DlmError(
                f"[ERROR] I9: 条目路径 {pat_norm!r} 超出目标 {lg.epic_id} 的 write/generated 写集；"
                "跨写集复检项请先用 dlm handoff split 按模块边界拆分后再分别路由"
            )
        eff_kind, eff_rule = paths.classify(paths.sample_path(pat_norm), epic_boundary)
        if eff_kind in {"read_only", "forbidden"}:
            raise DlmError(
                f"[ERROR] I9: 条目路径 {pat_norm!r} 命中目标 {lg.epic_id} 的 {eff_kind} 禁区规则 {eff_rule!r}；"
                "请用 dlm handoff split 拆分跨层条目或路由给真实负责方"
            )
    return lg


def check_handoff(host: Host, handoff: Handoff, *, ledger_cache: dict[str, Ledger | None] | None = None) -> Report:
    report = Report()
    l_cache = ledger_cache if ledger_cache is not None else {}
    h_cache = {handoff.id: handoff}
    hid = handoff.id
    if not HANDOFF_ID_RE.match(hid):
        report.error("SCHEMA", f"{handoff.dir.name}: id {hid!r} 必须为 X### 格式")
    if blank(handoff.data.get("title")):
        report.error("SCHEMA", f"{hid}: 缺少标题 title")
    if handoff.data.get("kind", "review") not in HANDOFF_KINDS:
        report.error("SCHEMA", f"{hid}: kind 取值 {handoff.data.get('kind')!r} 非法")
    eph_ctx = find_ephemeral_context_ref(str(handoff.data.get("reviewer_context") or ""))
    if eph_ctx:
        report.error("I13", f"{hid}.reviewer_context: 包含临时本机路径 {eph_ctx!r}")

    report_headings: set[str] = set()
    rep_file = str(handoff.data.get("report_file") or "").strip()
    if rep_file:
        rep_path = handoff.dir / rep_file
        if not rep_path.is_file():
            report.error("I1", f"{hid}: 声明的复检报告 {rep_file!r} 不存在")
        else:
            rep_text = rep_path.read_text(encoding="utf-8-sig", errors="replace")
            eph_rep = find_ephemeral_context_ref(rep_text)
            if eph_rep:
                report.error("I13", f"{hid}/{rep_file}: 引用了跨设备不可复现的本机路径 {eph_rep!r}")
            if BARE_FILE_URI_RE.search(rep_text):
                report.error("I13", f"{hid}/{rep_file}: 包含未净化的 file:/// 绝对路径链接")
            report_headings = set(markdown_headings(rep_path))

    inv_file = str(handoff.data.get("inventory_file") or "").strip()
    if inv_file:
        inv_path = handoff.dir / inv_file
        if not inv_path.is_file():
            report.error("I1", f"{hid}: 声明的盘点文件 {inv_file!r} 不存在")
        else:
            try:
                inv_raw = json.loads(inv_path.read_text(encoding="utf-8-sig"))
                _, actual_summary = normalize_inventory_snapshot(inv_raw)
                if handoff.data.get("inventory_summary") and handoff.data["inventory_summary"] != actual_summary:
                    report.error("INV", f"{hid}: inventory_summary 与 {inv_file} 统计不一致")
            except Exception as exc:  # noqa: BLE001
                report.error("INV", f"{hid}/{inv_file}: {exc}")

    readme_state = render.verify_generated(handoff.dir / HANDOFF_README)
    if readme_state is False:
        report.error("I13", f"{hid}: README.md 被手改（人类阅读生成视图）；请运行 dlm handoff render {hid}")
    elif readme_state is None:
        report.warn("I13", f"{hid}: README.md 缺失或非生成视图；运行 dlm handoff render {hid}")

    ids = [str(f.get("id") or "") for f in handoff.findings]
    dupes = sorted({x for x in ids if ids.count(x) > 1})
    if dupes:
        report.error("I1", f"{hid}: 复检条目编号重复 {dupes}")
    by_id = {str(f.get("id") or ""): f for f in handoff.findings}
    known_epics = {
        m.group(1)
        for p in epic_dirs(host)
        if (m := re.match(r"^(E\d{2,})", p.name))
    }

    for f in handoff.findings:
        fid = str(f.get("id") or "?")
        where = f"{hid}/{fid}"
        if not FINDING_ID_RE.match(fid):
            report.error("SCHEMA", f"{where}: 条目编号格式必须为 F# 或 F#.#")
        if blank(f.get("title")):
            report.error("SCHEMA", f"{where}: 缺少标题 title")
        if f.get("severity") not in SEVERITIES:
            report.error("SCHEMA", f"{where}: severity {f.get('severity')!r} 非法")
        if f.get("category", "defect") not in CATEGORIES:
            report.error("SCHEMA", f"{where}: category {f.get('category')!r} 非法")
        st = f.get("status")
        if st not in STORED_FINDING_STATUS:
            report.error("SCHEMA", f"{where}: status {st!r} 非法")
        for key in ("title", "summary", "fix_hint", "triage_note"):
            eph_f = find_ephemeral_context_ref(str(f.get(key) or ""))
            if eph_f:
                report.error("I13", f"{where}.{key}: 包含本机或临时路径 {eph_f!r}")
        for pat in f.get("paths") or []:
            try:
                paths.validate_pattern(pat)
            except ValueError as exc:
                report.error("I9", f"{where}: {exc}")
        r_head = str(f.get("report_heading") or "").strip()
        if r_head and rep_file and report_headings and r_head not in report_headings:
            report.error("I1", f"{where}: report_heading {r_head!r} 在 {rep_file} 中不存在")
        src_epic = str(f.get("source_epic") or "").strip()
        if src_epic and src_epic not in known_epics:
            report.error("I1", f"{where}: source_epic {src_epic!r} 不存在")
        tgt_epic = str(f.get("target_epic") or "").strip()
        if tgt_epic:
            if tgt_epic not in known_epics:
                report.error("I1", f"{where}: target_epic {tgt_epic!r} 不存在")
            elif st == "open":
                tgt_lg = _load_ledger_cached(host, tgt_epic, l_cache)
                if tgt_lg is not None:
                    eb = tgt_lg.data.get("boundary") or {}
                    ep_parents = (eb.get("write") or []) + (eb.get("generated") or [])
                    for pat in f.get("paths") or []:
                        p_norm = paths.norm(pat)
                        if ep_parents and not any(paths.within(p_norm, w) or paths.matches(p_norm, w) for w in ep_parents):
                            report.error("I9", f"{where}: 路径 {p_norm!r} 超出 target_epic {tgt_epic} 写集")
                        ek, er = paths.classify(paths.sample_path(p_norm), eb)
                        if ek in {"read_only", "forbidden"}:
                            report.error("I9", f"{where}: 路径 {p_norm!r} 命中 target_epic {tgt_epic} {ek} 规则 {er!r}")
        if st == "split":
            ch = list(f.get("children") or [])
            if len(ch) < 2:
                report.error("SCHEMA", f"{where}: split 状态条目至少需要 2 个子条目")
            for cid in ch:
                if cid not in by_id or by_id[cid].get("parent") != fid:
                    report.error("I1", f"{where}: split 子条目 {cid!r} 不存在或 parent 指针不一致")
        if f.get("parent") and f["parent"] not in by_id:
            report.error("I1", f"{where}: parent {f['parent']!r} 不存在")
        if st == "accepted":
            acc = f.get("accepted_by") or {}
            a_epic = str(acc.get("epic") or "")
            a_obl = str(acc.get("obligation") or "")
            a_task = str(acc.get("task") or "")
            lg = _load_ledger_cached(host, a_epic, l_cache) if a_epic else None
            if lg is None or lg.find(a_obl, "O") is None:
                report.error("I1", f"{where}: accepted_by 指向的 {a_epic}/{a_obl} 无法解析")
            elif a_task and lg.find(a_task, "S") is None:
                report.error("I1", f"{where}: accepted_by 指向的任务 {a_epic}/{a_task} 不存在")
        if st in {"deferred", "dismissed"}:
            res = f.get("resolution") or {}
            if blank(res.get("reason")):
                report.error("SCHEMA", f"{where}: {st} 必须记录原因 reason")
            if f.get("blocking", True):
                dec_ref = str(res.get("decision") or "").strip()
                u_quote = str(res.get("user_quote") or "").strip()
                ok_auth = False
                if dec_ref:
                    m_d = re.match(r"^(E\d{2,})/(D\d+)$", dec_ref)
                    if m_d:
                        d_lg = _load_ledger_cached(host, m_d.group(1), l_cache)
                        if d_lg is not None and user_decision(d_lg, m_d.group(2)) is not None:
                            ok_auth = True
                if not ok_auth and not blank(u_quote):
                    ok_auth = True
                if not ok_auth:
                    report.error("I8", f"{where}: 阻断级条目置为 {st} 必须具备用户决议或用户确认原话")
        for w_tok in f.get("wait_for") or []:
            tok = str(w_tok or "").strip()
            if tok.startswith("worktree:"):
                try:
                    paths.validate_pattern(tok[len("worktree:") :])
                except ValueError as exc:
                    report.error("I9", f"{where}: wait_for {tok!r} 非法：{exc}")
            elif tok.startswith("epic:"):
                if tok[len("epic:") :].strip() not in known_epics:
                    report.error("I1", f"{where}: wait_for {tok!r} 指向未知 Epic")
            else:
                f_cand = tok if "/" in tok else f"{hid}/{tok}"
                if HANDOFF_REF_RE.match(f_cand):
                    if resolve_handoff_finding(host, f_cand, cache=h_cache) is None:
                        report.error("I1", f"{where}: wait_for {tok!r} 无法解析")
                else:
                    a_part, _, a_st = tok.partition(":")
                    a_st = a_st or "verified"
                    m_a = re.match(r"^(E\d{2,})/(A\d+)$", a_part)
                    if not m_a or a_st not in ARTIFACT_STATES:
                        report.error("SCHEMA", f"{where}: wait_for {tok!r} 格式非法")
                    else:
                        a_lg = _load_ledger_cached(host, m_a.group(1), l_cache)
                        if a_lg is None or a_lg.find(m_a.group(2), "A") is None:
                            report.error("I1", f"{where}: wait_for 产物 {a_part!r} 不存在")

        # Global visibility warning for unassigned or post-done-Epic open blocking leaf items
        if st != "split" and f.get("blocking", True):
            dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
            if dst not in NON_BLOCKING_DERIVED_STATUS:
                if not tgt_epic and st == "open":
                    report.warn(
                        "HANDOFF",
                        f"{where} [{f.get('severity')}] 阻断项当前未绑定活跃 target_epic（源 {src_epic or '未标'}）：{f.get('title', '')}",
                    )
                elif tgt_epic:
                    t_lg = _load_ledger_cached(host, tgt_epic, l_cache)
                    if t_lg is not None and t_lg.epic.get("status") == "done":
                        report.warn(
                            "HANDOFF",
                            f"{where} [{f.get('severity')}] 指向已关闭 Epic {tgt_epic} 且仍为 {dst}：{f.get('title', '')}",
                        )
    return report


def check_all_handoffs(host: Host) -> tuple[Report, list[Handoff]]:
    combined = Report()
    l_cache: dict[str, Ledger | None] = {}
    handoffs = load_all_handoffs(host)
    for ho in handoffs:
        combined.extend(check_handoff(host, ho, ledger_cache=l_cache))
    return combined, handoffs


# ------------------------------------------------------------------ human Markdown view
HANDOFF_STATUS_BADGE = {
    "open": "⬜ open",
    "split": "🔀 split",
    "in_progress": "🔵 in_progress",
    "verified": "✅ verified",
    "deferred": "⏸ deferred",
    "dismissed": "⚪ dismissed",
    "unknown": "❓ unknown",
}


def _cell(val: Any) -> str:
    return str(val if val not in (None, "") else "—").replace("|", "\\|").replace("\r\n", "\n").replace("\n", "<br>")


def render_handoff_readme(host: Host, handoff: Handoff) -> str:
    L = render.locale(host)
    l_cache: dict[str, Ledger | None] = {}
    h_cache = {handoff.id: handoff}
    ok_g, dirty_files, _ = scope.git_changes(host.root)
    git_dirty = dirty_files if ok_g else []

    leaf_counts: Counter[str] = Counter()
    blocking_open = 0
    for f in handoff.findings:
        dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
        if f.get("status") != "split":
            leaf_counts[dst] += 1
            if f.get("blocking", True) and dst not in NON_BLOCKING_DERIVED_STATUS:
                blocking_open += 1

    heads = handoff.data.get("baseline_git_heads") or {}
    heads_str = ", ".join(f"{k}@`{v}`" for k, v in heads.items()) if heads else "—"
    rep_file = handoff.data.get("report_file") or ""
    inv_file = handoff.data.get("inventory_file") or ""

    lines = [
        f"# {handoff.id}: {handoff.data.get('title', '')}",
        "",
        f"| {L['field']} | {L['value']} |",
        "|---|---|",
        f"| 交接包类型 | `{_cell(handoff.data.get('kind', 'review'))}` |",
        f"| 创建 / 更新时间 | {_cell(handoff.data.get('created'))} / {_cell(handoff.data.get('updated'))} |",
        f"| 核查上下文 | {_cell(handoff.data.get('reviewer_context'))} |",
        f"| 基线 Git 锚点 | {_cell(heads_str)} |",
        f"| 复检规格正文 | {f'[{rep_file}]({rep_file})' if rep_file else '—'} |",
        f"| 全集盘点快照 | {f'[{inv_file}]({inv_file})' if inv_file else '—'} |",
        f"| 叶子条目进展 | 共 {sum(leaf_counts.values())} 项（未闭环阻断 **{blocking_open}** 项 · "
        f"open {leaf_counts['open']} / in_progress {leaf_counts['in_progress']} / "
        f"verified {leaf_counts['verified']} / deferred {leaf_counts['deferred']} / dismissed {leaf_counts['dismissed']}） |",
    ]

    inv_sum = handoff.data.get("inventory_summary")
    if isinstance(inv_sum, dict):
        lines += [
            "",
            "## 复检全集盘点快照计数",
            "",
            "| 总数 (total) | pass | fail | gap | na | blocked | pending |",
            "|---:|---:|---:|---:|---:|---:|---:|",
            f"| {inv_sum.get('total', 0)} | {inv_sum.get('pass', 0)} | {inv_sum.get('fail', 0)} | "
            f"{inv_sum.get('gap', 0)} | {inv_sum.get('na', 0)} | {inv_sum.get('blocked', 0)} | {inv_sum.get('pending', 0)} |",
        ]

    lines += [
        "",
        "## 复检交接条目总览",
        "",
        "| ID | 原编号 | 级别 | 阻断 | 派生状态 | 源 → 目标 Epic | 等待/就绪 | 涉及路径 | 标题 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for f in handoff.findings:
        dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
        raw_badge = HANDOFF_STATUS_BADGE.get(dst, dst)
        badge = f"🔀 split ({raw_badge})" if f.get("status") == "split" else raw_badge
        src_e = f.get("source_epic") or "—"
        acc = f.get("accepted_by") or {}
        if acc.get("epic"):
            tgt_e = f"{acc['epic']}/{acc.get('task') or '?'} ({acc.get('obligation') or '?'})"
        else:
            tgt_e = f.get("target_epic") or "未分配(全局跟踪)"
        if f.get("status") == "split":
            wait_str = f"已拆分 → {', '.join(f.get('children') or [])}"
        else:
            w_ok, w_reasons = evaluate_wait_for(
                host, handoff, f, handoff_cache=h_cache, ledger_cache=l_cache, git_dirty_cache=git_dirty
            )
            wait_str = "READY" if w_ok else "; ".join(w_reasons)
        p_list = f.get("paths") or []
        p_str = ", ".join(f"`{p}`" for p in p_list[:2]) + (f" 等 {len(p_list)} 项" if len(p_list) > 2 else "")
        lines.append(
            f"| **{f['id']}** | {_cell(f.get('external_code'))} | `{_cell(f.get('severity'))}` | "
            f"{'是' if f.get('blocking', True) else '否'} | {_cell(badge)} | {_cell(f'{src_e} → {tgt_e}')} | "
            f"{_cell(wait_str)} | {_cell(p_str or '—')} | {_cell(f.get('title'))} |"
        )

    lines += ["", "## 条目交接与收口明细", ""]
    for f in handoff.findings:
        dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
        raw_badge = HANDOFF_STATUS_BADGE.get(dst, dst)
        badge = f"🔀 split ({raw_badge})" if f.get("status") == "split" else raw_badge
        ext = f" `[{f['external_code']}]`" if f.get("external_code") else ""
        lines.append(f"### {f['id']}{ext}: {f.get('title', '')}（{badge}）")
        lines.append("")
        meta_bits = [
            f"级别 `{f.get('severity')}`",
            f"类别 `{f.get('category', 'defect')}`",
            f"阻断 `{'true' if f.get('blocking', True) else 'false'}`",
            f"源 Epic `{f.get('source_epic') or '—'}`",
            f"目标 Epic `{f.get('target_epic') or '—'}`",
        ]
        lines.append("- **属性**：" + " | ".join(meta_bits))
        if f.get("paths"):
            lines.append("- **路径**：" + ", ".join(f"`{p}`" for p in f["paths"]))
        if f.get("report_heading") and rep_file:
            lines.append(f"- **报告锚点**：[{rep_file}]({rep_file}) ({_inline_code('#' + str(f['report_heading']))})")
        if f.get("summary"):
            lines.append(f"- **缺陷与契约摘要**：{f['summary']}")
        if f.get("fix_hint"):
            lines.append(f"- **收口方向**：{f['fix_hint']}")
        if f.get("owner_role") or f.get("forbidden_sink"):
            lines.append(
                f"- **职责边界**：owner_role={f.get('owner_role') or '—'}；forbidden_sink={f.get('forbidden_sink') or '—'}"
            )
        if f.get("wait_for"):
            lines.append("- **前置等待条件**：" + ", ".join(f"`{w}`" for w in f["wait_for"]))
        if f.get("triage_note"):
            lines.append(f"- **分诊备注**：{f['triage_note']}")
        if f.get("children"):
            lines.append("- **拆分子项**：" + ", ".join(f"`{c}`" for c in f["children"]))
        if f.get("accepted_by"):
            acc = f["accepted_by"]
            lines.append(
                f"- **承接绑定**：`{acc.get('epic')}/{acc.get('task')}` · 义务 `{acc.get('obligation')}`（{acc.get('date', '—')}）"
            )
        if f.get("resolution"):
            res = f["resolution"]
            auth_desc = res.get("decision") or (f"用户原话：“{res['user_quote']}”" if res.get("user_quote") else "executor")
            lines.append(f"- **处置决议**：`{f.get('status')}`（{auth_desc} · {res.get('date', '—')}）— {res.get('reason', '')}")
        lines.append("")

    events = handoff.data.get("events") or []
    if events:
        shown = events[-80:]
        lines += [
            "<details>",
            f"<summary>{L['audit_log']}（共 {len(events)} 条）</summary>",
            "",
            *[f"- {ev.get('ts', '')} `{ev.get('cmd', '')}` {ev.get('detail', '')}" for ev in shown],
            "",
            "</details>",
            "",
        ]
    body = "\n".join(lines)
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    note = L["generated_note"].replace("ledger.json", "handoff.json")
    return f"<!-- dlm:generated sha256={digest} — {note} -->\n{body}"


def write_handoff_readme(host: Host, handoff: Handoff, dry_run: bool = False) -> bool:
    target = handoff.dir / HANDOFF_README
    content = render_handoff_readme(host, handoff)
    old = target.read_text(encoding="utf-8-sig").replace("\r\n", "\n") if target.is_file() else None
    if old == content:
        return False
    if not dry_run:
        atomic_write_text(target, content)
    return True


def handoff_status_summary_list(host: Host) -> list[dict[str, Any]]:
    l_cache: dict[str, Ledger | None] = {}
    h_cache: dict[str, Handoff] = {}
    ok_g, dirty_files, _ = scope.git_changes(host.root)
    git_dirty = dirty_files if ok_g else []
    summaries: list[dict[str, Any]] = []
    for ho in load_all_handoffs(host):
        h_cache[ho.id] = ho
    for ho in h_cache.values():
        counts: Counter[str] = Counter()
        blocking_unresolved: list[dict[str, Any]] = []
        orphan_or_post_done: list[dict[str, Any]] = []
        for f in ho.findings:
            if f.get("status") == "split":
                continue
            dst = derived_finding_status(host, ho, f, ledger_cache=l_cache)
            counts[dst] += 1
            if f.get("blocking", True) and dst not in NON_BLOCKING_DERIVED_STATUS:
                w_ok, w_unmet = evaluate_wait_for(
                    host, ho, f, handoff_cache=h_cache, ledger_cache=l_cache, git_dirty_cache=git_dirty
                )
                tgt = str((f.get("accepted_by") or {}).get("epic") or f.get("target_epic") or "")
                entry = {
                    "ref": f"{ho.id}/{f['id']}",
                    "external_code": f.get("external_code", ""),
                    "severity": f.get("severity", ""),
                    "status": dst,
                    "source_epic": f.get("source_epic") or None,
                    "target_epic": tgt or None,
                    "ready": w_ok,
                    "waiting_on": w_unmet,
                    "title": f.get("title", ""),
                }
                blocking_unresolved.append(entry)
                if not tgt:
                    orphan_or_post_done.append(entry)
                else:
                    t_lg = _load_ledger_cached(host, tgt, l_cache)
                    if t_lg is not None and t_lg.epic.get("status") == "done":
                        orphan_or_post_done.append(entry)
        summaries.append({
            "id": ho.id,
            "dir": host.rel(ho.dir),
            "title": ho.data.get("title", ""),
            "counts": dict(counts),
            "blocking_unresolved_count": len(blocking_unresolved),
            "blocking_unresolved": blocking_unresolved,
            "unassigned_or_post_done_blocking": orphan_or_post_done,
        })
    return summaries


# ------------------------------------------------------------------ layer partitioning & accept helpers
def _violates_coupling_rules(host: Host, write_globs: list[str]) -> str | None:
    for rule in host.policy.get("layer_coupling_rules", []) or []:
        sides = rule.get("sides") or []
        if len(sides) < 2:
            continue
        matched_all = all(
            any(paths.patterns_overlap(w, g) for w in write_globs for g in (side or []))
            for side in sides
        )
        if matched_all:
            return str(rule.get("name") or "cross-layer")
    return None


def _infer_boundary_for_finding(host: Host, ledger: Ledger, f_paths: list[str]) -> tuple[list[str], list[str]]:
    epic_boundary = ledger.data.get("boundary") or {}
    epic_writes = list(epic_boundary.get("write") or [])
    epic_gens = list(epic_boundary.get("generated") or [])
    existing_task_writes = list(dict.fromkeys(
        paths.norm(w)
        for t in ledger.collection("S")
        for w in ((t.get("boundary") or {}).get("write") or [])
        if w
    ))
    pub_layers = list(host.policy.get("public_layers") or [])
    forbid_ro = list((epic_boundary.get("forbidden") or []) + (epic_boundary.get("read_only") or []))
    chosen_w: list[str] = []
    chosen_g: list[str] = []

    for fp in f_paths:
        fp_norm = paths.norm(fp)
        eff_kind, _ = paths.classify(paths.sample_path(fp_norm), epic_boundary)
        if eff_kind == "generated" or (
            not any(paths.within(fp_norm, ew) or paths.matches(fp_norm, ew) for ew in epic_writes)
            and any(paths.within(fp_norm, eg) or paths.matches(fp_norm, eg) for eg in epic_gens)
        ):
            g_cands = [
                eg for eg in epic_gens
                if (paths.within(fp_norm, eg) or paths.matches(fp_norm, eg))
                and paths.classify(paths.sample_path(eg), epic_boundary)[0] == "generated"
                and _violates_coupling_rules(host, [eg]) is None
            ]
            best_g = max(g_cands, key=lambda g: len(paths.literal_prefix(g))) if g_cands else fp_norm
            if best_g not in chosen_g:
                chosen_g.append(best_g)
            continue

        fp_pubs = {pl for pl in pub_layers if paths.patterns_overlap(fp_norm, pl)}
        fp_forb = {fb for fb in forbid_ro if paths.patterns_overlap(fp_norm, fb)}
        pool = list(dict.fromkeys(existing_task_writes + [paths.norm(ew) for ew in epic_writes]))
        candidates = [
            ew for ew in pool
            if (paths.within(fp_norm, ew) or paths.matches(fp_norm, ew))
            and (not epic_writes or any(paths.within(ew, p) for p in epic_writes))
            and (not epic_writes or paths.classify(paths.sample_path(ew), epic_boundary)[0] == "write")
            and _violates_coupling_rules(host, [ew]) is None
            and {pl for pl in pub_layers if paths.patterns_overlap(ew, pl)} == fp_pubs
            and {fb for fb in forbid_ro if paths.patterns_overlap(ew, fb)} <= fp_forb
        ]
        if candidates:
            best_w = max(candidates, key=lambda g: len(paths.literal_prefix(g)))
            if best_w not in chosen_w:
                chosen_w.append(best_w)
        elif fp_norm not in chosen_w:
            chosen_w.append(fp_norm)
    return chosen_w, chosen_g


def _partition_findings_by_coupling(
    host: Host,
    ledger: Ledger,
    items: list[tuple[Handoff, dict[str, Any]]],
    explicit_writes: list[str] | None,
    has_coupling_decision: bool,
) -> list[tuple[list[tuple[Handoff, dict[str, Any]]], list[str], list[str]]]:
    if explicit_writes:
        validated = [paths.validate_pattern(w) for w in explicit_writes]
        return [(items, validated, [])]
    if has_coupling_decision:
        merged_w: list[str] = []
        merged_g: list[str] = []
        for _ho, f in items:
            fw, fg = _infer_boundary_for_finding(host, ledger, f.get("paths") or [])
            for g in fw:
                if g not in merged_w:
                    merged_w.append(g)
            for g in fg:
                if g not in merged_g:
                    merged_g.append(g)
        return [(items, merged_w, merged_g)]

    buckets: list[tuple[list[tuple[Handoff, dict[str, Any]]], list[str], list[str]]] = []
    for pair in items:
        fw, fg = _infer_boundary_for_finding(host, ledger, pair[1].get("paths") or [])
        placed = False
        for b_items, b_writes, b_gens in buckets:
            trial_w = list(dict.fromkeys(b_writes + fw))
            trial_g = list(dict.fromkeys(b_gens + fg))
            if _violates_coupling_rules(host, trial_w + trial_g) is None:
                b_items.append(pair)
                b_writes[:] = trial_w
                b_gens[:] = trial_g
                placed = True
                break
        if not placed:
            buckets.append(([pair], list(fw), list(fg)))
    return buckets


def _build_finding_entry(
    handoff: Handoff,
    raw: dict[str, Any],
    *,
    fid: str | None = None,
    parent: str | None = None,
) -> dict[str, Any]:
    sev = str(raw.get("severity") or "P1").strip().upper()
    if sev not in SEVERITIES:
        raise DlmUsageError(f"severity 必须为 P0/P1/P2，收到 {sev!r}")
    cat = str(raw.get("category") or ("defect" if sev == "P0" else ("gap" if sev == "P1" else "boundary"))).strip()
    if cat not in CATEGORIES:
        raise DlmUsageError(f"category 非法：{cat!r}")
    default_blocking = sev in {"P0", "P1"}
    blocking = bool(raw.get("blocking", default_blocking))
    f_paths = [paths.validate_pattern(p) for p in (raw.get("paths") or []) if p and str(p).strip()]
    return {
        "id": fid or str(raw.get("id") or handoff.next_finding_id()),
        "external_code": str(raw.get("external_code") or raw.get("code") or "").strip(),
        "severity": sev,
        "blocking": blocking,
        "category": cat,
        "title": str(raw.get("title") or "").strip(),
        "summary": str(raw.get("summary") or "").strip(),
        "paths": f_paths,
        "report_heading": str(raw.get("report_heading") or "").strip(),
        "owner_role": str(raw.get("owner_role") or "").strip(),
        "forbidden_sink": str(raw.get("forbidden_sink") or "").strip(),
        "fix_hint": str(raw.get("fix_hint") or "").strip(),
        "source_epic": str(raw.get("source_epic") or "").strip() or None,
        "target_epic": str(raw.get("target_epic") or "").strip() or None,
        "wait_for": [str(w).strip() for w in (raw.get("wait_for") or []) if str(w).strip()],
        "status": "open",
        "parent": parent,
        "children": [],
        "accepted_by": None,
        "resolution": None,
        "triage_note": str(raw.get("triage_note") or raw.get("note") or "").strip(),
    }


def _save_handoff_checked(host: Host, handoff: Handoff, dry_run: bool, label: str, *, json_mode: bool = False) -> None:
    rep = check_handoff(host, handoff)
    # Ignore README missing warning before first render!
    blocking = [f for f in rep.blocking if "README.md" not in f.message]
    if blocking:
        for b in blocking:
            print(str(b), file=sys.stderr)
        raise DlmError(f"{label}：会引入 {len(blocking)} 项交接包规则违例，未写入")
    if dry_run:
        if not json_mode:
            print(f"[DRY-RUN] {label}：校验通过，未写入")
        return
    handoff.save()
    write_handoff_readme(host, handoff)
    if not json_mode:
        print(f"[OK] {label}")


# ------------------------------------------------------------------ CLI subcommands
def cmd_handoff_create(host: Host, args: argparse.Namespace) -> int:
    with dlm_lock(host, "handoff_create"):
        return _cmd_handoff_create_locked(host, args)


def _cmd_handoff_create_locked(host: Host, args: argparse.Namespace) -> int:
    spec_data: dict[str, Any] = {}
    if args.from_json:
        spec_data = json.loads(Path(args.from_json).read_text(encoding="utf-8-sig"))
        if not isinstance(spec_data, dict):
            raise DlmUsageError("--from-json 顶层必须是 JSON 对象")

    title = (args.title or spec_data.get("title") or "").strip()
    if blank(title):
        raise DlmUsageError("handoff create 需要标题 title")
    hid = next_handoff_id(host)
    explicit_id = args.id or spec_data.get("id")
    if explicit_id:
        if not HANDOFF_ID_RE.match(str(explicit_id)):
            raise DlmUsageError(f"--id 必须为 X### 格式，收到 {explicit_id!r}")
        taken = [p.name for p in handoff_dirs(host) if re.match(rf"^{explicit_id}(?:_|$)", p.name)]
        if taken:
            raise DlmUsageError(f"--id {explicit_id} 已被 {taken[0]} 使用")
        hid = str(explicit_id)

    slug = slugify(args.slug or spec_data.get("slug") or title)
    target_dir = handoffs_root(host) / f"{hid}_{slug}"
    kind = args.kind or spec_data.get("kind") or "review"
    reviewer_ctx = args.reviewer_context or spec_data.get("reviewer_context") or ""
    heads = spec_data.get("baseline_git_heads") or scope.collect_git_heads(host)
    handoff = Handoff.new(
        host,
        target_dir,
        hid=hid,
        slug=slug,
        title=title,
        kind=kind,
        reviewer_context=reviewer_ctx,
        baseline_git_heads=heads,
    )

    sanitized_report: str | None = None
    rep_src = args.report_file or spec_data.get("report_file_source")
    if rep_src:
        rep_src_path = Path(rep_src)
        if not rep_src_path.is_file():
            raise DlmUsageError(f"报告源文件不存在：{rep_src}")
        sanitized_report = sanitize_report_markdown(
            host, target_dir, rep_src_path.read_text(encoding="utf-8-sig")
        )
        handoff.data["report_file"] = HANDOFF_REPORT

    inv_snapshot: dict[str, Any] | None = None
    inv_src = args.inventory_file or spec_data.get("inventory_file_source")
    if inv_src:
        inv_src_path = Path(inv_src)
        if not inv_src_path.is_file():
            raise DlmUsageError(f"盘点源文件不存在：{inv_src}")
        inv_raw = json.loads(inv_src_path.read_text(encoding="utf-8-sig"))
        inv_snapshot, inv_summary = normalize_inventory_snapshot(inv_raw)
        handoff.data["inventory_file"] = HANDOFF_INVENTORY
        handoff.data["inventory_summary"] = inv_summary
    elif isinstance(spec_data.get("inventory"), dict):
        inv_snapshot, inv_summary = normalize_inventory_snapshot(spec_data["inventory"])
        handoff.data["inventory_file"] = HANDOFF_INVENTORY
        handoff.data["inventory_summary"] = inv_summary

    # Populate initial findings (including optional pre-split children) from --from-json
    for raw_f in spec_data.get("findings") or []:
        entry = _build_finding_entry(handoff, raw_f)
        if entry["severity"] in {"P0", "P1"} and not entry["blocking"]:
            auth = _resolve_user_auth(
                host,
                decision_ref=raw_f.get("decision"),
                user_quote=raw_f.get("user_quote"),
                session=raw_f.get("session"),
                what=f"将 {entry['severity']} 条目设为非阻断",
            )
            entry["triage_note"] = (entry["triage_note"] + f"（非阻断授权：{auth['decision'] or auth['user_quote']}）").strip()
        if entry["target_epic"] and not raw_f.get("parts"):
            validate_target_epic_for_paths(host, entry["target_epic"], entry["paths"])
        handoff.findings.append(entry)
        parts = raw_f.get("parts") or []
        if parts:
            if len(parts) < 2:
                raise DlmUsageError(f"{entry['id']}: split parts 至少需要 2 个子项")
            entry["status"] = "split"
            entry["target_epic"] = None
            child_ids: list[str] = []
            for idx, part in enumerate(parts, 1):
                cid = str(part.get("id") or f"{entry['id']}.{idx}")
                merged_part = {
                    "severity": entry["severity"],
                    "blocking": entry["blocking"],
                    "category": entry["category"],
                    "report_heading": entry["report_heading"],
                    "source_epic": entry["source_epic"],
                    **part,
                }
                if not merged_part.get("external_code") and entry["external_code"]:
                    merged_part["external_code"] = f"{entry['external_code']}.{idx}"
                child = _build_finding_entry(handoff, merged_part, fid=cid, parent=entry["id"])
                if child["target_epic"]:
                    validate_target_epic_for_paths(host, child["target_epic"], child["paths"])
                if _violates_coupling_rules(host, child["paths"]) is not None:
                    raise DlmError(
                        f"[ERROR] I9: 拆分子项 {cid} 路径 {child['paths']} 仍跨越禁混写边界，请继续按单层拆分"
                    )
                handoff.findings.append(child)
                child_ids.append(cid)
            entry["children"] = child_ids

    # Validate headings against sanitized_report before touching disk!
    if sanitized_report is not None:
        rep_headings: set[str] = set()
        fence = False
        for ln in sanitized_report.splitlines():
            if re.match(r"^\s*(```|~~~)", ln):
                fence = not fence
                continue
            if not fence and (m_h := re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", ln)):
                rep_headings.add(m_h.group(1).strip())
        for f in handoff.findings:
            rh = f.get("report_heading")
            if rh and rh not in rep_headings:
                raise DlmError(f"[ERROR] I1: {hid}/{f['id']} report_heading {rh!r} 在报告中不存在")

    handoff.log("handoff create", f"{hid} {title}（条目 {len(handoff.findings)} 项）")

    # Pre-check invariants before writing files (disable file-existence check on not-yet-written report/inv in dry-run)
    if args.dry_run:
        saved_rep = handoff.data["report_file"]
        saved_inv = handoff.data["inventory_file"]
        handoff.data["report_file"] = ""
        handoff.data["inventory_file"] = ""
        try:
            _save_handoff_checked(host, handoff, True, f"创建交接包 {host.rel(target_dir)}")
        finally:
            handoff.data["report_file"] = saved_rep
            handoff.data["inventory_file"] = saved_inv
        return 0

    with dlm_lock(host, f"handoff_{hid}"):
        target_dir.mkdir(parents=True, exist_ok=True)
        if sanitized_report is not None:
            atomic_write_text(target_dir / HANDOFF_REPORT, sanitized_report)
        if inv_snapshot is not None:
            atomic_write_text(
                target_dir / HANDOFF_INVENTORY,
                json.dumps(inv_snapshot, ensure_ascii=False, indent=2) + "\n",
            )
        _save_handoff_checked(host, handoff, False, f"已创建交接包 {host.rel(target_dir)}（{hid}）")
    return 0


def cmd_handoff_add(host: Host, args: argparse.Namespace) -> int:
    handoff_dir, hid = _canonical_handoff_id(host, args.handoff)
    with dlm_lock(host, f"handoff_{hid}"):
        handoff = Handoff.load(host, handoff_dir)
        blocking = args.severity in {"P0", "P1"}
        if args.blocking:
            blocking = True
        elif args.non_blocking:
            if args.severity in {"P0", "P1"}:
                _resolve_user_auth(
                    host,
                    decision_ref=args.decision,
                    user_quote=args.user_quote,
                    session=args.session,
                    what=f"将 {args.severity} 复检项设为非阻断",
                )
            blocking = False
        raw = {
            "title": args.title,
            "severity": args.severity,
            "blocking": blocking,
            "external_code": args.code or "",
            "category": args.category or ("defect" if args.severity == "P0" else ("gap" if args.severity == "P1" else "boundary")),
            "paths": split_list(args.path),
            "summary": args.summary or "",
            "fix_hint": args.fix_hint or "",
            "report_heading": args.report_heading or "",
            "owner_role": args.owner_role or "",
            "forbidden_sink": args.forbidden_sink or "",
            "source_epic": args.source_epic or "",
            "target_epic": args.target_epic or "",
            "wait_for": split_list(args.wait_for),
            "triage_note": args.note or "",
        }
        entry = _build_finding_entry(handoff, raw)
        if entry["target_epic"]:
            validate_target_epic_for_paths(host, entry["target_epic"], entry["paths"])
        handoff.findings.append(entry)
        handoff.log("handoff add", f"{entry['id']} [{entry['severity']}] {entry['title']}")
        _save_handoff_checked(host, handoff, args.dry_run, f"{handoff.id}/{entry['id']} 已添加")
    return 0


def cmd_handoff_split(host: Host, args: argparse.Namespace) -> int:
    handoff_dir, hid = _canonical_handoff_id(host, args.handoff)
    with dlm_lock(host, f"handoff_{hid}"):
        handoff = Handoff.load(host, handoff_dir)
        parent = handoff.get(args.finding)
        if parent.get("status") != "open":
            raise DlmError(f"{handoff.id}/{parent['id']} 当前状态为 {parent.get('status')}，仅 open 条目允许拆分")
        parts_raw: list[dict[str, Any]] = []
        if args.from_json:
            loaded = json.loads(Path(args.from_json).read_text(encoding="utf-8-sig"))
            if not isinstance(loaded, list):
                raise DlmUsageError("--from-json 必须是子项数组")
            parts_raw.extend(loaded)
        for p_str in args.part or []:
            obj = json.loads(p_str)
            if not isinstance(obj, dict):
                raise DlmUsageError("--part 必须是 JSON 对象字符串")
            parts_raw.append(obj)
        if len(parts_raw) < 2:
            raise DlmUsageError("split 至少需要提供 2 个子项（--part '{...}' 或 --from-json）")

        parent["status"] = "split"
        parent["target_epic"] = None
        child_ids: list[str] = []
        for idx, part in enumerate(parts_raw, 1):
            cid = str(part.get("id") or f"{parent['id']}.{idx}")
            merged = {
                "severity": parent["severity"],
                "blocking": parent.get("blocking", True),
                "category": parent.get("category", "defect"),
                "report_heading": parent.get("report_heading", ""),
                "source_epic": parent.get("source_epic"),
                **part,
            }
            if not merged.get("external_code") and parent.get("external_code"):
                merged["external_code"] = f"{parent['external_code']}.{idx}"
            child = _build_finding_entry(handoff, merged, fid=cid, parent=parent["id"])
            if child["target_epic"]:
                validate_target_epic_for_paths(host, child["target_epic"], child["paths"])
            if _violates_coupling_rules(host, child["paths"]) is not None:
                raise DlmError(f"[ERROR] I9: 拆分子项 {cid} 路径 {child['paths']} 仍触发跨层禁混写规则")
            handoff.findings.append(child)
            child_ids.append(cid)
        parent["children"] = child_ids
        handoff.log("handoff split", f"{parent['id']} → {', '.join(child_ids)}")
        _save_handoff_checked(host, handoff, args.dry_run, f"{handoff.id}/{parent['id']} 已拆分为 {', '.join(child_ids)}")
    return 0


def cmd_handoff_route(host: Host, args: argparse.Namespace) -> int:
    if bool(args.target) == bool(args.clear_target):
        raise DlmUsageError("需要二选一指定 --target Exxx 或 --clear-target")
    handoff_dir, hid = _canonical_handoff_id(host, args.handoff)
    with dlm_lock(host, f"handoff_{hid}"):
        handoff = Handoff.load(host, handoff_dir)
        fids = split_list([args.findings])
        if not fids:
            raise DlmUsageError("请指定至少一个条目编号 F#")
        targets = [handoff.get(fid) for fid in fids]
        for f in targets:
            if f.get("status") in {"split", "accepted", "dismissed"}:
                raise DlmError(f"{handoff.id}/{f['id']} 状态为 {f.get('status')}，不能重新路由")
            if args.target:
                validate_target_epic_for_paths(host, args.target, f.get("paths") or [])
                f["target_epic"] = args.target
                if args.wait_for is not None:
                    f["wait_for"] = split_list(args.wait_for)
                if args.note:
                    f["triage_note"] = args.note
            else:
                if f.get("blocking", True) and f.get("target_epic"):
                    auth = _resolve_user_auth(
                        host,
                        decision_ref=args.decision,
                        user_quote=args.user_quote,
                        session=args.session,
                        what=f"清空阻断项 {handoff.id}/{f['id']} 已绑定的 target_epic ({f['target_epic']})",
                    )
                    note_prefix = f"清空路由授权（{auth['decision'] or auth['user_quote']}）"
                    f["triage_note"] = f"{note_prefix}：{args.note or ''}".rstrip("：")
                elif args.note:
                    f["triage_note"] = args.note
                f["target_epic"] = None
                if args.wait_for is not None:
                    f["wait_for"] = split_list(args.wait_for)
        dest_label = args.target if args.target else "null"
        handoff.log("handoff route", f"{', '.join(f['id'] for f in targets)} → {dest_label}")
        _save_handoff_checked(host, handoff, args.dry_run, f"{handoff.id}: {', '.join(f['id'] for f in targets)} 已路由至 {dest_label}")
    return 0


def _cmd_handoff_resolve(host: Host, args: argparse.Namespace, new_status: str) -> int:
    if blank(args.reason):
        raise DlmError(f"{new_status} 必须提供事实说明 --reason")
    handoff_dir, hid = _canonical_handoff_id(host, args.handoff)
    with dlm_lock(host, f"handoff_{hid}"):
        handoff = Handoff.load(host, handoff_dir)
        fids = split_list([args.findings])
        targets = [handoff.get(fid) for fid in fids]
        for f in targets:
            if f.get("status") == "split":
                raise DlmError(f"{handoff.id}/{f['id']} 已拆分为子项 {', '.join(f.get('children') or [])}，请对子项操作")
            if f.get("status") == "accepted":
                raise DlmError(f"{handoff.id}/{f['id']} 已 accept 入目标 Epic，请在目标 Epic 内通过 dlm waive/supersede 处置")
            auth_info = {"auth_kind": "executor", "decision": "", "user_quote": "", "session": args.session or ""}
            if f.get("blocking", True):
                auth_info = _resolve_user_auth(
                    host,
                    decision_ref=args.decision,
                    user_quote=args.user_quote,
                    session=args.session,
                    what=f"将阻断项 {handoff.id}/{f['id']} 置为 {new_status}",
                )
            f["status"] = new_status
            f["resolution"] = {
                "status": new_status,
                "reason": args.reason.strip(),
                "date": today(),
                **auth_info,
            }
            if getattr(args, "wait_for", None):
                f["wait_for"] = split_list(args.wait_for)
        handoff.log(f"handoff {new_status}", f"{', '.join(f['id'] for f in targets)}：{args.reason}")
        _save_handoff_checked(host, handoff, args.dry_run, f"{handoff.id}: {', '.join(f['id'] for f in targets)} → {new_status}")
    return 0


def cmd_handoff_accept(host: Host, args: argparse.Namespace) -> int:
    if bool(args.new_task) == bool(args.task):
        raise DlmUsageError("handoff accept 需二选一指定 --new-task（推荐：追加尾部收口子任务）或 --task S###")

    handoff_dir, hid_guess = _canonical_handoff_id(host, args.handoff)
    epic_dir = find_epic_dir(host, args.into)
    eid_guess = re.match(r"^(E\d{2,})", epic_dir.name).group(1)  # type: ignore[union-attr]
    lock_a, lock_b = sorted((f"epic_{eid_guess}", f"handoff_{hid_guess}"))

    with dlm_lock(host, lock_a), dlm_lock(host, lock_b):
        handoff = Handoff.load(host, handoff_dir)
        ledger = Ledger.load(host, epic_dir)
        eid = ledger.epic_id
        fids = split_list([args.findings])
        if not fids:
            raise DlmUsageError("请提供至少一个待承接条目编号 F#")

        selected: list[tuple[Handoff, dict[str, Any]]] = []
        selected_refs: list[str] = []
        seen_fids: set[str] = set()
        for fid in fids:
            f = handoff.get(fid)
            if f["id"] in seen_fids:
                continue
            seen_fids.add(f["id"])
            if f.get("status") == "split":
                raise DlmError(
                    f"{handoff.id}/{f['id']} 已拆分为子项 {', '.join(f.get('children') or [])}；请直接承接对应层的子条目"
                )
            if f.get("status") == "dismissed":
                raise DlmError(f"{handoff.id}/{f['id']} 已 dismissed，无需承接")
            if f.get("status") == "accepted":
                cur_epic = (f.get("accepted_by") or {}).get("epic")
                raise DlmError(f"{handoff.id}/{f['id']} 已被 {cur_epic} 承接，禁止重复承接")
            selected.append((handoff, f))
            selected_refs.append(f"{handoff.id}/{f['id']}")

        # If target Epic was done, require user authorization to reopen Epic cleanly
        if ledger.epic.get("status") == "done":
            auth = _resolve_user_auth(
                host,
                decision_ref=args.decision if args.decision and "/" in args.decision else (f"{eid}/{args.decision}" if args.decision else None),
                user_quote=args.user_quote,
                session=args.session,
                what=f"重开已完成 Epic {eid} 以承接复检收口任务",
            )
            if not args.decision and auth["user_quote"]:
                dec_obj = ledger.add("D", {
                    "source": "user",
                    "kind": "requirement",
                    "quote": auth["user_quote"],
                    "session": auth["session"],
                    "date": today(),
                    "summary": f"重开 {eid} 承接复检交接包 {handoff.id} 尾部收口",
                    "supersedes": [],
                    "affects": [],
                })
                args.decision = dec_obj["id"]
            ledger.epic["status"] = "active"
            ledger.epic.pop("closed_at", None)
            ledger.epic.pop("closed_git_heads", None)
            ledger.log("epic reopen", f"因承接 {handoff.id} 条目重新激活")

        # Validate every finding's paths against Epic boundary & check upstream handoff wait_for
        h_cache = {handoff.id: handoff}
        l_cache: dict[str, Ledger | None] = {eid: ledger}
        artifact_needs_by_finding: dict[str, list[dict[str, str]]] = {}
        for _ho, f in selected:
            validate_target_epic_for_paths(host, eid, f.get("paths") or [], allow_done=True)
            for w_tok in f.get("wait_for") or []:
                tok = str(w_tok).strip()
                if tok.startswith(("worktree:", "epic:")):
                    continue
                f_cand = tok if "/" in tok else f"{handoff.id}/{tok}"
                if HANDOFF_REF_RE.match(f_cand):
                    if f_cand in selected_refs:
                        continue
                    res_dep = resolve_handoff_finding(host, f_cand, cache=h_cache)
                    if res_dep is not None:
                        dep_acc = (res_dep[1].get("accepted_by") or {}).get("epic")
                        dst = derived_finding_status(host, res_dep[0], res_dep[1], ledger_cache=l_cache)
                        if dst not in TERMINAL_DERIVED_STATUS and dep_acc != eid and not args.allow_wait:
                            raise DlmError(
                                f"{handoff.id}/{f['id']} 依赖跨层前置条目 {f_cand}（当前 {dst}）尚未收口；"
                                "请先完成上游条目，或传 --allow-wait 显式留痕承接"
                            )
                else:
                    a_part, _, a_st = tok.partition(":")
                    a_st = a_st or "verified"
                    if re.match(r"^E\d{2,}/A\d+$", a_part) and a_st in ARTIFACT_STATES:
                        if not a_part.startswith(f"{eid}/"):
                            artifact_needs_by_finding.setdefault(f["id"], []).append({"artifact": a_part, "state": a_st})

        before_blocking = {str(x) for x in check_ledger(ledger).blocking}
        created_tasks: list[dict[str, Any]] = []
        created_baselines: list[tuple[str, dict[str, str], list[str], bool]] = []
        rep_rel_to_root = (
            paths.norm(host.rel(handoff.dir / handoff.data["report_file"]))
            if handoff.data.get("report_file")
            else ""
        )

        # Primary root obligation (or user decision fallback) for I12 provenance
        epic_obls = [o for o in ledger.collection("O") if o.get("owner") == "epic"]
        all_obls = ledger.collection("O")
        root_obl_id = epic_obls[0]["id"] if epic_obls else (all_obls[0]["id"] if all_obls else None)
        local_dec_id = None
        if args.decision:
            d_local = args.decision.split("/", 1)[-1] if args.decision.startswith(f"{eid}/") else args.decision
            if ledger.find(d_local, "D") is not None:
                local_dec_id = d_local
        if not local_dec_id and not root_obl_id:
            user_decs = [d["id"] for d in ledger.collection("D") if d.get("source") == "user"]
            if user_decs:
                local_dec_id = user_decs[0]

        if args.task:
            # Bind into an existing unfinished subtask
            target_task = ledger.task(args.task)
            if target_task.get("status") in {"done", "dropped"}:
                raise DlmError(
                    f"{eid}/{target_task['id']} 已处于 {target_task.get('status')}；"
                    "为避免污染历史子任务记录，请改用 --new-task 追加尾部收口子任务"
                )
            tb = target_task.get("boundary") or {}
            tw = (tb.get("write") or []) + (tb.get("generated") or [])
            for _ho, f in selected:
                for fp in f.get("paths") or []:
                    if not any(paths.within(fp, w) or paths.matches(fp, w) for w in tw):
                        raise DlmError(
                            f"[ERROR] I9: 条目 {f['id']} 路径 {fp!r} 不在子任务 {eid}/{target_task['id']} 写集内；"
                            "请使用 --new-task 自动创建匹配模块写集的尾部收口子任务"
                        )
            if args.obligation:
                obl_obj = ledger.get(args.obligation, "O")
                if obl_obj.get("owner") != target_task["id"]:
                    raise DlmError(f"{obl_obj['id']} 不归属 {target_task['id']}")
                existing_ho = obl_obj.setdefault("handoffs", [])
                for ref_str in selected_refs:
                    if ref_str not in existing_ho:
                        existing_ho.append(ref_str)
            else:
                refs_txt = ", ".join(selected_refs)
                obl_obj = ledger.add("O", {
                    "text": f"闭环复检交接项（{refs_txt}）并通过针对性回归验证",
                    "owner": target_task["id"],
                    "coverage": "single",
                    "origin": local_dec_id,
                    "derives": None if local_dec_id else root_obl_id,
                    "preservers": [],
                    "status": "open",
                    "handoffs": list(selected_refs),
                })
            src_list = target_task.setdefault("sources", [])
            for _ho, f in selected:
                if rep_rel_to_root:
                    rh = f.get("report_heading") or ""
                    if not any(s.get("path") == rep_rel_to_root and s.get("heading") == rh for s in src_list):
                        src_list.append({
                            "path": rep_rel_to_root,
                            "heading": rh,
                            "intent": f"闭环复检交接项 {handoff.id}/{f['id']} 契约与修复落点",
                        })
                f["status"] = "accepted"
                f["target_epic"] = eid
                f["accepted_by"] = {
                    "epic": eid,
                    "task": target_task["id"],
                    "obligation": obl_obj["id"],
                    "date": today(),
                }
            ledger.log("handoff accept", f"绑定 {', '.join(selected_refs)} → {target_task['id']} ({obl_obj['id']})")
        else:
            # --new-task: Append tail subtask(s) S_{k+1} without touching S001..S00k!
            cdec_id = None
            if args.coupling_decision:
                if user_decision(ledger, args.coupling_decision) is None:
                    raise DlmError(f"--coupling-decision {args.coupling_decision} 必须是 {eid} 内含原话的用户决议")
                cdec_id = args.coupling_decision
            buckets = _partition_findings_by_coupling(
                host, ledger, selected, args.write, has_coupling_decision=bool(cdec_id)
            )
            existing_tasks = ledger.collection("S")
            prev_last_id = existing_tasks[-1]["id"] if existing_tasks else None
            chain_prev_id = prev_last_id

            for b_idx, (b_items, b_writes, b_gens) in enumerate(buckets, 1):
                new_tid = ledger.next_id("S")
                b_refs = [f"{ho.id}/{f['id']}" for ho, f in b_items]
                max_sev = "P0" if any(f.get("severity") == "P0" for _, f in b_items) else (
                    "P1" if any(f.get("severity") == "P1" for _, f in b_items) else "P2"
                )
                depth = args.depth or ("Max" if max_sev == "P0" else ("High" if max_sev == "P1" else "Medium"))
                suffix = f"（第 {b_idx}/{len(buckets)} 组）" if len(buckets) > 1 else ""
                t_title = args.title or f"复检交接尾部收口：{', '.join(b_refs[:4])}{' 等 ' + str(len(b_refs)) + ' 项' if len(b_refs) > 4 else ''}{suffix}"

                # Inherit owner_role / forbidden_sink from findings or matching earlier subtask in same Epic
                owner_role = next((f["owner_role"] for _, f in b_items if f.get("owner_role")), "")
                forbidden_sink = next((f["forbidden_sink"] for _, f in b_items if f.get("forbidden_sink")), "")
                if not owner_role:
                    for old_t in reversed(existing_tasks):
                        old_w = ((old_t.get("boundary") or {}).get("write") or []) + ((old_t.get("boundary") or {}).get("generated") or [])
                        if old_t.get("owner_role") and any(paths.patterns_overlap(w1, w2) for w1 in (b_writes + b_gens) for w2 in old_w):
                            owner_role = str(old_t["owner_role"])
                            if not forbidden_sink and old_t.get("forbidden_sink"):
                                forbidden_sink = str(old_t["forbidden_sink"])
                            break
                if not owner_role:
                    owner_role = f"{eid} 模块真实状态所有者内聚闭环复检缺陷，保持单源契约自足"
                if not forbidden_sink:
                    forbidden_sink = "严禁跨写集就地补偿、复制第二套状态或静默吞掉错误返回"

                sources: list[dict[str, str]] = []
                entrypoints: list[str] = []
                design_lines: list[str] = []
                anti_drift_lines: list[str] = []
                needs_list: list[dict[str, str]] = []
                seen_needs: set[tuple[str, str]] = set()
                for ho, f in b_items:
                    ref_tag = f"{ho.id}/{f['id']}"
                    code_tag = f"[{f['external_code']}] " if f.get("external_code") else ""
                    design_lines.append(
                        f"- **{ref_tag}** {code_tag}{f.get('title', '')}：{f.get('fix_hint') or f.get('summary') or '按复检报告契约闭环'}"
                    )
                    if f.get("summary"):
                        anti_drift_lines.append(f"{ref_tag} 防退化断言：{f['summary']}")
                    for fp in f.get("paths") or []:
                        if fp not in entrypoints:
                            entrypoints.append(fp)
                    if rep_rel_to_root:
                        rh = f.get("report_heading") or ""
                        if not any(s["path"] == rep_rel_to_root and s["heading"] == rh for s in sources):
                            sources.append({
                                "path": rep_rel_to_root,
                                "heading": rh,
                                "intent": f"核对 {ref_tag} 复检根因、真实负责方与修复落点",
                            })
                    for nd in artifact_needs_by_finding.get(f["id"], []):
                        key_nd = (nd["artifact"], nd["state"])
                        if key_nd not in seen_needs:
                            seen_needs.add(key_nd)
                            needs_list.append(nd)

                if not entrypoints:
                    for gw in [*b_writes, *b_gens]:
                        if gw not in entrypoints:
                            entrypoints.append(gw)
                design_lines.append(
                    f"验证与归属要求：在受权写集内完成修复并通过目标回归门禁，使用 dlm evidence --handoffs {','.join(b_refs)} --scope full 登记证据。"
                )

                notes_txt = (
                    "【尾部复检收口防漂移红线】"
                    + "；".join(anti_drift_lines[:4])
                    + f"；验证证据须显式传入 --handoffs {','.join(b_refs)} 且不得破坏前序已完成子任务契约。"
                )
                task_obj: dict[str, Any] = {
                    "id": new_tid,
                    "title": t_title,
                    "file": f"tasks/{new_tid}.md",
                    "status": "draft",
                    "handoff_tail": True,
                    "kind": "deliver",
                    "priority": max_sev,
                    "depth": depth,
                    "depth_reason": f"承接 {handoff.id} 复检项（最高 {max_sev}），错误将直接破坏 {eid} 出口契约与下游消费者",
                    "needs": needs_list,
                    "boundary": {"write": b_writes, "generated": b_gens},
                    "sources": sources,
                    "design": "\n".join(design_lines),
                    "entrypoints": entrypoints,
                    "notes": notes_txt,
                    "owner_role": owner_role,
                    "forbidden_sink": forbidden_sink,
                }
                if chain_prev_id:
                    task_obj["after"] = [chain_prev_id]
                if cdec_id:
                    task_obj["coupling_decision"] = cdec_id
                existing_tasks.append(task_obj)
                chain_prev_id = new_tid

                obl_obj = ledger.add("O", {
                    "text": f"闭环 {handoff.id} 复检交接项（{', '.join(b_refs)}）并通过回归验证无退化",
                    "owner": new_tid,
                    "coverage": "single",
                    "origin": local_dec_id,
                    "derives": None if local_dec_id else root_obl_id,
                    "preservers": [],
                    "status": "open",
                    "handoffs": b_refs,
                })

                # Optional one-shot public-layer justification registration when supplied on CLI
                if args.justify_decision and args.justify_field:
                    j_fields: dict[str, str] = {}
                    for raw_jf in args.justify_field:
                        k, sep, v = raw_jf.partition("=")
                        if not sep:
                            raise DlmUsageError(f"--justify-field 需要 name=value：{raw_jf}")
                        j_fields[k.strip()] = v.strip()
                    for pub_layer in render.static_public_layers(host, task_obj["boundary"]):
                        ledger.add("J", {
                            "task": new_tid,
                            "layer": pub_layer,
                            "fields": dict(j_fields),
                            "decision": args.justify_decision,
                            "date": today(),
                        })

                ok_b, b_digests, b_outside = scope.baseline_for(host, task_obj["boundary"])
                if ok_b:
                    created_baselines.append((new_tid, b_digests, b_outside, False))

                for _ho, f in b_items:
                    f["status"] = "accepted"
                    f["target_epic"] = eid
                    f["accepted_by"] = {
                        "epic": eid,
                        "task": new_tid,
                        "obligation": obl_obj["id"],
                        "date": today(),
                    }
                created_tasks.append(task_obj)
                ledger.log("handoff accept", f"追加尾部子任务 {new_tid} 承接 {', '.join(b_refs)} ({obl_obj['id']})")

            # Exit Artifact Forward-Shift Guard: advance Epic exit artifact producer from prev_last_id -> final tail task
            if prev_last_id and created_tasks and not args.keep_producers:
                intra_needed_arts = {
                    str(nd.get("artifact") or "")
                    for t in existing_tasks
                    for nd in (t.get("needs") or [])
                }
                final_tail_id = created_tasks[-1]["id"]
                has_blocking = any(f.get("blocking", True) for _, f in selected)
                for art in ledger.collection("A"):
                    if art.get("producer") == prev_last_id and art["id"] not in intra_needed_arts:
                        if has_blocking or art.get("state") != "verified":
                            art["producer"] = final_tail_id
                            if has_blocking and art.get("state") in {"implemented", "verified"}:
                                art["state"] = "contract"
                            ledger.log("artifact shift", f"出口产物 {art['id']} 终态把关顺延至尾部子任务 {final_tail_id}")

            # Optional --start on the first created tail subtask
            if args.start and created_tasks:
                first_tail = created_tasks[0]
                first_globs = first_tail["boundary"]["write"] + first_tail["boundary"]["generated"]
                pub_hits = render.static_public_layers(host, first_tail["boundary"])
                unjust = [
                    pl for pl in pub_hits
                    if not [
                        j for j in ledger.collection("J")
                        if j.get("task") == first_tail["id"] and j.get("layer") == pl
                        and user_decision(ledger, j.get("decision")) is not None
                    ]
                ]
                if unjust:
                    raise DlmError(
                        f"[ERROR] I9: {eid}/{first_tail['id']} 触及公共层 {', '.join(unjust)}，"
                        f"开启 --start 前需提供 --justify-decision D# 与全部 --justify-field，或先不带 --start 创建后运行 dlm justify"
                    )
                cross_hits = order.cross_epic_active_overlaps(host, eid, first_globs)
                other_intra = [
                    t["id"] for t in existing_tasks
                    if t["id"] != first_tail["id"] and t.get("status") == "active" and not t.get("adopted")
                ]
                ready_now, missing_now = order.task_readiness(ledger, first_tail)
                if cross_hits:
                    holders = ", ".join(f"{ce}/{cs}({cg})" for ce, cs, cg in cross_hits)
                    first_tail["status"] = "blocked"
                    first_tail["blocked_on"] = [f"等待跨 Epic 重叠活跃任务释放工作树：{holders}"]
                elif other_intra:
                    first_tail["status"] = "blocked"
                    first_tail["blocked_on"] = [f"等待本 Epic 当前活跃任务 {other_intra[0]} 完成或挂起"]
                elif not ready_now:
                    first_tail["status"] = "blocked"
                    first_tail["blocked_on"] = missing_now
                else:
                    first_tail["status"] = "active"
                    heads = scope.collect_git_heads(host, first_globs)
                    if heads:
                        first_tail["started_git_heads"] = heads
                    ok_s, s_dig, s_out = scope.baseline_for(host, first_tail["boundary"])
                    if ok_s:
                        created_baselines = [
                            (first_tail["id"], s_dig, s_out, True) if tid == first_tail["id"] else (tid, dg, ot, st)
                            for tid, dg, ot, st in created_baselines
                        ]

        # Validate both Ledger and Handoff invariants before committing any file!
        after_ledger_rep = check_ledger(ledger)
        ledger_signals(ledger, after_ledger_rep)
        introduced_ledger = [f for f in after_ledger_rep.blocking if str(f) not in before_blocking]
        if introduced_ledger:
            for item in introduced_ledger:
                print(str(item), file=sys.stderr)
            raise DlmError(f"handoff accept 会引入 {len(introduced_ledger)} 项账本规则违例，未写入")

        handoff.log("handoff accept", f"{', '.join(selected_refs)} → {eid}")
        after_ho_rep = check_handoff(host, handoff, ledger_cache={eid: ledger})
        ho_blocking = [f for f in after_ho_rep.blocking if "README.md" not in f.message]
        if ho_blocking:
            for item in ho_blocking:
                print(str(item), file=sys.stderr)
            raise DlmError(f"handoff accept 会引入 {len(ho_blocking)} 项交接包规则违例，未写入")

        if args.dry_run:
            task_summary = ", ".join(t["id"] for t in created_tasks) if created_tasks else args.task
            print(f"[DRY-RUN] {handoff.id} → {eid}/{task_summary}：校验通过，未写入")
            return 0

        ledger.save()
        for tid, dg, ot, strict_flag in created_baselines:
            scope.save_baseline(host, eid, tid, dg, preexisting_outside=ot, strict_post_start=strict_flag)
        render.write_views(ledger)
        render.write_backlog(host)
        handoff.save()
        write_handoff_readme(host, handoff)

        if created_tasks:
            t_ids = ", ".join(f"{eid}/{t['id']}[{t['status']}]" for t in created_tasks)
            print(f"[OK] 已追加尾部收口子任务 {t_ids}，承接 {', '.join(selected_refs)}")
            for ct in created_tasks:
                pub_needed = render.static_public_layers(host, ct["boundary"])
                has_j = [j for j in ledger.collection("J") if j.get("task") == ct["id"]]
                if pub_needed and not has_j:
                    print(
                        f"  ↳ 开工前提示：{eid}/{ct['id']} 写集触及公共层 {', '.join(pub_needed)}，"
                        f"运行 dlm task start {eid} {ct['id']} 前请按授权登记 dlm justify"
                    )
        else:
            print(f"[OK] 已将 {', '.join(selected_refs)} 绑定至 {eid}/{args.task}")
    return 0


def cmd_handoff_list(host: Host, args: argparse.Namespace) -> int:
    handoffs = load_all_handoffs(host)
    l_cache: dict[str, Ledger | None] = {}
    h_cache = {h.id: h for h in handoffs}
    ok_g, dirty_files, _ = scope.git_changes(host.root)
    git_dirty = dirty_files if ok_g else []

    rows: list[dict[str, Any]] = []
    unresolved_blocking = 0
    for ho in handoffs:
        for f in ho.findings:
            if f.get("status") == "split" and not args.include_split:
                continue
            dst = derived_finding_status(host, ho, f, ledger_cache=l_cache)
            acc = f.get("accepted_by") or {}
            eff_epic = acc.get("epic") or f.get("target_epic") or ""
            if args.epic and eff_epic != args.epic and f.get("source_epic") != args.epic:
                continue
            if args.status and dst != args.status:
                continue
            if args.blocking_only and not f.get("blocking", True):
                continue
            w_ok, w_reasons = (
                (True, [])
                if f.get("status") == "split"
                else evaluate_wait_for(
                    host, ho, f, handoff_cache=h_cache, ledger_cache=l_cache, git_dirty_cache=git_dirty
                )
            )
            if f.get("status") != "split" and f.get("blocking", True) and dst not in NON_BLOCKING_DERIVED_STATUS:
                unresolved_blocking += 1
            rows.append({
                "ref": f"{ho.id}/{f['id']}",
                "handoff": ho.id,
                "id": f["id"],
                "external_code": f.get("external_code", ""),
                "severity": f.get("severity", ""),
                "blocking": bool(f.get("blocking", True)),
                "status": dst,
                "stored_status": f.get("status"),
                "source_epic": f.get("source_epic"),
                "target_epic": eff_epic or None,
                "accepted_task": acc.get("task"),
                "ready": w_ok,
                "waiting_on": w_reasons,
                "paths": list(f.get("paths") or []),
                "title": f.get("title", ""),
            })

    if args.json:
        print(json.dumps({"items": rows, "unresolved_blocking": unresolved_blocking}, ensure_ascii=False, indent=2))
    elif not handoffs:
        print("当前无复检交接包（_handoffs/）")
    elif not rows:
        print("没有匹配的复检交接条目")
    else:
        for r in rows:
            code = f"[{r['external_code']}] " if r["external_code"] else ""
            tgt = (
                f"{r['target_epic']}/{r['accepted_task']}"
                if r.get("accepted_task")
                else (r["target_epic"] or "未分配(全局跟踪)")
            )
            wait_tag = "" if r["ready"] else f" [WAIT: {'; '.join(r['waiting_on'])}]"
            blk_tag = "BLOCK" if r["blocking"] else "INFO"
            print(
                f"{r['ref']} [{r['severity']}/{blk_tag}] ({r['status']}) "
                f"{r['source_epic'] or '—'} → {tgt}{wait_tag} — {code}{r['title']}"
            )
        print(f"共 {len(rows)} 项（其中未闭环阻断项 {unresolved_blocking} 项）")
    if args.gate and unresolved_blocking > 0:
        return 1
    return 0


def cmd_handoff_show(host: Host, args: argparse.Namespace) -> int:
    handoff = Handoff.load(host, args.handoff)
    l_cache: dict[str, Ledger | None] = {}
    h_cache = {handoff.id: handoff}
    if args.finding:
        f = handoff.get(args.finding)
        dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
        w_ok, w_reasons = evaluate_wait_for(host, handoff, f, handoff_cache=h_cache, ledger_cache=l_cache)
        payload = {**f, "handoff": handoff.id, "derived_status": dst, "ready": w_ok, "waiting_on": w_reasons}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"# {handoff.id}/{f['id']} [{f.get('severity')}] ({dst}): {f.get('title', '')}")
            if f.get("external_code"):
                print(f"原编号：{f['external_code']}")
            print(f"源 → 目标：{f.get('source_epic') or '—'} → {f.get('target_epic') or '未分配'}")
            print(f"就绪状态：{'READY' if w_ok else '; '.join(w_reasons)}")
            if f.get("paths"):
                print("路径：" + ", ".join(f["paths"]))
            if f.get("summary"):
                print(f"摘要：{f['summary']}")
            if f.get("fix_hint"):
                print(f"修复建议：{f['fix_hint']}")
        return 0

    if args.json:
        enriched = []
        for f in handoff.findings:
            dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
            enriched.append({**f, "derived_status": dst})
        out = {**handoff.data, "dir": host.rel(handoff.dir), "findings": enriched}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"{handoff.id}: {handoff.data.get('title', '')}（{host.rel(handoff.dir)}）")
        if handoff.data.get("inventory_summary"):
            s = handoff.data["inventory_summary"]
            print(
                f"盘点计数：总数 (total)={s['total']} / pass={s['pass']} / fail={s['fail']} / "
                f"gap={s['gap']} / na={s['na']} / blocked={s['blocked']} / pending={s['pending']}"
            )
        for f in handoff.findings:
            dst = derived_finding_status(host, handoff, f, ledger_cache=l_cache)
            print(f"  - {f['id']} [{f.get('severity')}] ({dst}) → {f.get('target_epic') or '—'}：{f.get('title', '')}")
    return 0


def cmd_handoff_render(host: Host, args: argparse.Namespace) -> int:
    targets = handoff_dirs(host) if (args.all or not args.handoff) else [find_handoff_dir(host, h) for h in args.handoff]
    for d in targets:
        if not (d / HANDOFF_JSON).is_file():
            continue
        ho = Handoff.load(host, d)
        changed = write_handoff_readme(host, ho, dry_run=args.dry_run)
        print(f"{'[UPDATE]' if changed else '[OK]'} {host.rel(d / HANDOFF_README)}")
    return 0


def cmd_handoff_check(host: Host, args: argparse.Namespace) -> int:
    targets = handoff_dirs(host) if not args.handoff else [find_handoff_dir(host, h) for h in args.handoff]
    blocking = 0
    l_cache: dict[str, Ledger | None] = {}
    for d in targets:
        if not (d / HANDOFF_JSON).is_file():
            continue
        ho = Handoff.load(host, d)
        rep = check_handoff(host, ho, ledger_cache=l_cache)
        for item in rep.findings:
            print(str(item))
        blocking += len(rep.blocking)
        print(f"{ho.id}: {'OK' if not rep.blocking else f'{len(rep.blocking)} 项阻断'}")
    if not targets:
        print("当前无复检交接包（_handoffs/）")
    return 1 if blocking else 0


def register_parser(sub: Any) -> None:
    ho = sub.add_parser("handoff", help="多并发工作树复检资料交接盒（_handoffs/X###，Epic 关闭前集中触发收口）")
    ho_sub = ho.add_subparsers(dest="handoff_action", required=True)

    p = ho_sub.add_parser("create", help="创建独立复检交接包（零触碰并发 Exxx/ledger.json 与 backlog.md）")
    p.add_argument("title", nargs="?")
    p.add_argument("--id", help="指定交接包编号（如 X001），默认自动递增")
    p.add_argument("--slug")
    p.add_argument("--kind", choices=HANDOFF_KINDS, default="review")
    p.add_argument("--reviewer-context", dest="reviewer_context")
    p.add_argument("--report-file", dest="report_file", help="源 Markdown 报告路径（自动净化 file:/// 本机链接并写入 report.md）")
    p.add_argument("--inventory-file", dest="inventory_file", help="源盘点 JSON 路径（校验统计后写入 inventory.json）")
    p.add_argument("--from-json", dest="from_json", help="批量加载交接包定义与条目列表 JSON")
    p.set_defaults(func=cmd_handoff_create)

    p = ho_sub.add_parser("add", help="向交接包新增单条复检发现")
    p.add_argument("handoff")
    p.add_argument("title")
    p.add_argument("--severity", choices=SEVERITIES, required=True)
    p.add_argument("--code", help="原报告条目编号（如 P0-1）")
    p.add_argument("--category", choices=CATEGORIES)
    p.add_argument("--blocking", action="store_true")
    p.add_argument("--non-blocking", dest="non_blocking", action="store_true")
    p.add_argument("--path", action="append", help="涉及的仓库相对路径或 glob（可重复）")
    p.add_argument("--summary")
    p.add_argument("--fix-hint", dest="fix_hint")
    p.add_argument("--report-heading", dest="report_heading")
    p.add_argument("--owner-role", dest="owner_role")
    p.add_argument("--forbidden-sink", dest="forbidden_sink")
    p.add_argument("--source-epic", dest="source_epic")
    p.add_argument("--target-epic", dest="target_epic")
    p.add_argument("--wait-for", dest="wait_for", action="append")
    p.add_argument("--note")
    p.add_argument("--decision", help="将 P0/P1 设为非阻断时的用户决议 Exxx/D#")
    p.add_argument("--user-quote", dest="user_quote", help="将 P0/P1 设为非阻断时的用户确认原话")
    p.add_argument("--session")
    p.set_defaults(func=cmd_handoff_add)

    p = ho_sub.add_parser("split", help="将横跨禁混写边界的复检条目拆分为独立子项 F#.1, F#.2")
    p.add_argument("handoff")
    p.add_argument("finding")
    p.add_argument("--part", action="append", help="子项 JSON 字符串（可重复，至少 2 项）")
    p.add_argument("--from-json", dest="from_json", help="子项数组 JSON 文件")
    p.set_defaults(func=cmd_handoff_split)

    p = ho_sub.add_parser("route", help="分诊路由条目至目标 Epic（强校验目标未 done 且写集兼容）")
    p.add_argument("handoff")
    p.add_argument("findings", help="逗号分隔的 F# 列表")
    p.add_argument("--target", help="目标 Epic 编号 Exxx")
    p.add_argument("--clear-target", dest="clear_target", action="store_true", help="清空 target_epic（阻断项需用户授权）")
    p.add_argument("--wait-for", dest="wait_for", action="append")
    p.add_argument("--note")
    p.add_argument("--decision", help="清空已有阻断项路由时引用的 Exxx/D#")
    p.add_argument("--user-quote", dest="user_quote", help="清空已有阻断项路由时的用户确认原话")
    p.add_argument("--session")
    p.set_defaults(func=cmd_handoff_route)

    for act, st_val, help_txt in (
        ("defer", "deferred", "延后复检条目（P0/P1 阻断项须提供用户决议或原话）"),
        ("dismiss", "dismissed", "驳回误报/无需修改的条目（P0/P1 阻断项须提供用户决议或原话）"),
    ):
        p = ho_sub.add_parser(act, help=help_txt)
        p.add_argument("handoff")
        p.add_argument("findings", help="逗号分隔的 F# 列表")
        p.add_argument("--reason", required=True)
        p.add_argument("--decision", help="Exxx/D# 用户决议")
        p.add_argument("--user-quote", dest="user_quote", help="用户确认原话")
        p.add_argument("--session")
        if act == "defer":
            p.add_argument("--wait-for", dest="wait_for", action="append")
        p.set_defaults(func=lambda h, a, s=st_val: _cmd_handoff_resolve(h, a, s))

    p = ho_sub.add_parser("accept", help="在目标 Epic 尾部承接复检条目（推荐 --new-task 自动追加 S_{k+1}，不重开旧子任务）")
    p.add_argument("handoff")
    p.add_argument("findings", help="逗号分隔的 F# 列表")
    p.add_argument("--into", required=True, help="目标 Epic 编号 Exxx")
    p.add_argument("--new-task", dest="new_task", action="store_true", help="在末尾自动追加收口子任务 S_{k+1}（跨层自动分拆）")
    p.add_argument("--task", help="绑定到已有的未关闭子任务 S###")
    p.add_argument("--obligation", help="--task 模式下复用已有义务 O#")
    p.add_argument("--title", help="自定义尾部子任务标题")
    p.add_argument("--depth", choices=("Ultra", "Max", "High", "Medium", "Lite"))
    p.add_argument("--write", action="append", help="显式指定尾部子任务写集 glob")
    p.add_argument("--start", action="store_true", help="创建尾部子任务后立即尝试开工（若前序等待全量 CLI 挂起则允许先行开工）")
    p.add_argument("--decision", help="义务溯源或重开已完成 Epic 引用的决议 D# / Exxx/D#")
    p.add_argument("--user-quote", dest="user_quote", help="重开已完成 Epic 时的用户确认原话")
    p.add_argument("--session")
    p.add_argument("--coupling-decision", dest="coupling_decision", help="跨层混写时引用的本 Epic 用户决议 D#")
    p.add_argument("--justify-decision", dest="justify_decision", help="一步登记公共层职责说明时引用的本 Epic 用户决议 D#")
    p.add_argument("--justify-field", dest="justify_field", action="append", help="公共层职责说明字段 name=value")
    p.add_argument("--allow-wait", dest="allow_wait", action="store_true", help="允许在跨层前置条目未终结时先行建档承接")
    p.add_argument("--keep-producers", dest="keep_producers", action="store_true", help="不自动顺延出口产物 A# 的 producer")
    p.set_defaults(func=cmd_handoff_accept)

    p = ho_sub.add_parser("list", help="列出交接包条目、实时派生状态与等待就绪情况")
    p.add_argument("--epic", help="按目标/源 Epic 过滤")
    p.add_argument("--status", help="按派生状态过滤（open/in_progress/verified/deferred/dismissed）")
    p.add_argument("--blocking-only", dest="blocking_only", action="store_true")
    p.add_argument("--include-split", dest="include_split", action="store_true")
    p.add_argument("--gate", action="store_true", help="存在未闭环阻断项时返回 1")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_handoff_list)

    p = ho_sub.add_parser("show", help="查看单个交接包或单条发现详情")
    p.add_argument("handoff")
    p.add_argument("finding", nargs="?")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_handoff_show)

    p = ho_sub.add_parser("render", help="重新生成 _handoffs/X###/README.md 人类阅读视图")
    p.add_argument("handoff", nargs="*")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_handoff_render)

    p = ho_sub.add_parser("check", help="只读校验 _handoffs/X### 结构不变量与视图签名")
    p.add_argument("handoff", nargs="*")
    p.set_defaults(func=cmd_handoff_check)
