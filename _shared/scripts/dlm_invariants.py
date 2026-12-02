#!/usr/bin/env python3
"""Deterministic invariants shared by every command (create, check, close, brief).

Each finding is (level, code, message). ``unknown`` means the tool could not
establish a fact; gates treat it as failure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import dlm_paths as paths
from dlm_config import CACHE_DIR_TOKEN, DlmError, Host, find_trigger
from dlm_model import (ARTIFACT_STATES, COVERAGE, DECISION_KINDS, DECISION_SOURCES, DEPTHS,
                       EPIC_STATUS, EVIDENCE_SCOPES, EVIDENCE_STATUS, HYPOTHESIS_STATUS, ITEM_STATUS,
                       LIMIT_KINDS, OBLIGATION_STATUS, ON_EXCEED, RELATION_KINDS, TASK_KINDS, TASK_STATUS,
                       Ledger, resolve_external)
from dlm_status import TERMINAL_OBLIGATION, obligation_status, owned

HISTORICAL_MARKERS = ("dlm: historical", "<!-- dlm:historical -->")
PLACEHOLDER_RE = re.compile(r"^\s*(\{[^{}]*\}|TODO|TBD|待填|待补|\.\.\.|…)?\s*$", re.IGNORECASE)
COMPANION_DOC_EXTS = {".md", ".markdown", ".txt", ".tsv", ".csv"}
DOC_TREE_ROOTS = {"doc", "docs", "spec", "specs", "plan", "plans"}
EPHEMERAL_CONTEXT_RE = re.compile(
    r"(?:"
    r"conversation://[^\s)`\"']+"
    r"|(?:file:///)?[A-Za-z]:[/\\]Users[/\\][^\s)`\"']+"
    r"|(?:^|[\s(`\"'])[/\\]Users[/\\][^/\s`\"']+[/\\]\.[^\s)`\"']+"
    r"|(?:^|[\s(`\"'/\\])\.gemini[/\\][^\s)`\"']+"
    r"|antigravity[/\\]brain[/\\][^\s)`\"']+"
    r"|AppData[/\\]Local[/\\]Temp[/\\][^\s)`\"']+"
    r")",
    re.IGNORECASE,
)
PROSE_DOC_CANDIDATE_RE = re.compile(
    r"(?:\[[^\]]*\]\(([^)\s]+)\)|`([^`\s]+)`|(?<![A-Za-z0-9_./\\-])([\w./\\-\u4e00-\u9fff]+\.(?:md|markdown|tsv|csv|txt|json|yaml|yml)))",
    re.IGNORECASE,
)
OUT_OF_SCOPE_SYNC_PROSE_RE = re.compile(
    r"(?:"
    r"(?:在)?(?:另一台|其他|别的)(?:设备|机器|主机|电脑)[^。\n]{0,40}(?:拉取|克隆|同步|检出|更新|运行|执行)"
    r"|(?:拉取|克隆)(?:聚合)?(?:根仓|父仓|主仓|仓库|远端|最新代码)后"
    r"|跨设备(?:拉取|克隆|同步|检出)"
    r"|(?:after\s+)?(?:cloning|pulling|fetching|syncing)\s+(?:the\s+)?(?:aggregate\s+)?(?:repo|repository|workspace)(?:\s+on\s+another\s+(?:machine|device|host))?"
    r"|(?:^|\n)\s*(?:[$>#]\s*)?git\s+(?:clone|pull|fetch|submodule\s+update)\b"
    r")",
    re.IGNORECASE,
)
GIT_TOOLING_WRITE_RE = re.compile(r"(?:\.gitmodules|git|submodule)", re.IGNORECASE)


@dataclass
class Finding:
    level: str  # error | warn | unknown
    code: str
    message: str

    def __str__(self) -> str:
        return f"[{self.level.upper()}] {self.code}: {self.message}"


class Report:
    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def add(self, level: str, code: str, message: str) -> None:
        self.findings.append(Finding(level, code, message))

    def error(self, code: str, message: str) -> None:
        self.add("error", code, message)

    def warn(self, code: str, message: str) -> None:
        self.add("warn", code, message)

    def unknown(self, code: str, message: str) -> None:
        self.add("unknown", code, message)

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.level in {"error", "unknown"}]

    def extend(self, other: "Report") -> None:
        self.findings.extend(other.findings)


def blank(value: Any) -> bool:
    return not isinstance(value, str) or bool(PLACEHOLDER_RE.match(value))


EXTERNAL_LOCATOR = ("note:", "http://", "https://")


def is_machine_local_locator(locator: str) -> bool:
    value = (locator or "").strip()
    if not value or value.lower().startswith(EXTERNAL_LOCATOR) or re.match(r"^V\d+$", value):
        return False
    if value == CACHE_DIR_TOKEN or value.startswith((f"{CACHE_DIR_TOKEN}/", f"{CACHE_DIR_TOKEN}\\")):
        return True
    if value.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", value):
        return True
    return Path(value).is_absolute()


def validate_ledger_locator(host: Host, locator: str) -> None:
    value = (locator or "").strip()
    if blank(value):
        raise DlmError("证据必须提供非空定位符")
    if value.lower().startswith(EXTERNAL_LOCATOR) or re.match(r"^V\d+$", value):
        return
    if is_machine_local_locator(value):
        raise DlmError(
            f"账本证据定位 {value!r} 不能使用本机绝对路径或临时 {CACHE_DIR_TOKEN} 路径（避免跨设备失效或缓存清理后失真）；"
            f"需跨会话保留的正式回执请归入 {host.rel(host.tasks_dir)}/<Epic>/ 并填仓库相对路径，非文件证据用 note: 前缀"
        )
    if host.policy.get("forbid_cache_evidence"):
        resolved = (host.root / value).resolve()
        if host.is_in_cache_dir(resolved):
            raise DlmError(
                f"宿主策略禁止将临时缓存目录（{host.rel(host.cache_dir)}）下的文件 {value!r} 登记为账本证据；"
                f"请将需长期保留的回执或摘要归入 {host.rel(host.tasks_dir)}/<Epic>/ 或使用 note: 前缀"
            )


def locator_state(root_or_host: Path | Host, locator: str) -> str:
    """external (declared non-file evidence), machine_local (non-portable absolute/<cache_dir> path),
    ok (file exists), unavailable (inside a submodule not checked out on this device) or missing."""
    host = root_or_host if isinstance(root_or_host, Host) else None
    root = host.root if host is not None else root_or_host
    value = (locator or "").strip()
    if value.lower().startswith(EXTERNAL_LOCATOR):
        return "external"
    if re.match(r"^V\d+$", value):
        return "ok"
    if is_machine_local_locator(value):
        return "machine_local"
    path = Path(value)
    candidate = path if path.is_absolute() else root / value
    if host is not None and host.policy.get("forbid_cache_evidence") and host.is_in_cache_dir(candidate):
        return "cache_forbidden"
    if candidate.exists():
        return "ok"
    if not path.is_absolute() and paths.unavailable_submodule(root, value):
        return "unavailable"
    return "missing"


def unavailable_note(root: Path, rel: str) -> str:
    """Non-blocking explanation for a path that lives in a submodule absent on this device."""
    sub = paths.unavailable_submodule(root, rel)
    return f"位于本机未初始化的子模块 {sub}，本机不核对（不要求为此下载该仓库）"


def is_historical(path: Path) -> bool:
    try:
        head = path.read_text(encoding="utf-8-sig", errors="replace")[:600]
    except OSError:
        return False
    return any(marker in head for marker in HISTORICAL_MARKERS)


def is_external_epic_companion(ledger: Ledger, raw_path: str) -> bool:
    """True when an Epic-specific companion spec/table (e.g. docs/E011_*.md) sits outside <tasks>/<EpicDir>/."""
    clean = (raw_path or "").strip().strip("`'\"<>")
    clean, _, _ = clean.partition("#")
    clean = clean.strip()
    if not clean or clean.lower().startswith((*EXTERNAL_LOCATOR, "mailto:", "file://", "conversation://")):
        return False
    if any(ch in clean for ch in ("*", "?", "{", "}")):
        return False
    norm = clean.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith(("references/", "evidence/", "tasks/", "../references/", "../evidence/", "../tasks/")):
        return False
    norm_clean = norm.lstrip("/")
    while norm_clean.startswith("../"):
        norm_clean = norm_clean[3:]
    if not norm_clean:
        return False
    epic_rel = paths.norm(ledger.host.rel(ledger.dir))
    tasks_rel = paths.norm(ledger.host.rel(ledger.host.tasks_dir))
    if norm_clean == epic_rel or norm_clean.startswith(f"{epic_rel}/"):
        return False
    if norm_clean == tasks_rel or norm_clean.startswith(f"{tasks_rel}/"):
        return False
    p_obj = Path(norm_clean)
    ext = p_obj.suffix.lower()
    parts_lower = [pt.lower() for pt in p_obj.parts[:-1]]
    is_doc_like = ext in COMPANION_DOC_EXTS or (
        ext in {".json", ".yaml", ".yml"} and (not parts_lower or parts_lower[0] in DOC_TREE_ROOTS)
    )
    if not is_doc_like:
        return False
    eid_pat = re.compile(rf"^{re.escape(ledger.epic_id)}(?:[_.\-\s]|$)", re.IGNORECASE)
    return bool(eid_pat.match(p_obj.stem) or any(eid_pat.match(pt) for pt in p_obj.parts[:-1]))


def find_ephemeral_context_ref(text: str) -> str | None:
    match = EPHEMERAL_CONTEXT_RE.search(text or "")
    if not match:
        return None
    return match.group(0).strip(" \t\r\n(`\"'")


def _owns_git_sync_tooling(ledger: Ledger) -> bool:
    writes = (ledger.data.get("boundary") or {}).get("write") or []
    return any(GIT_TOOLING_WRITE_RE.search(str(g or "")) for g in writes)


def find_out_of_scope_sync_instruction(ledger: Ledger, text: str) -> str | None:
    if not text or _owns_git_sync_tooling(ledger):
        return None
    match = OUT_OF_SCOPE_SYNC_PROSE_RE.search(text)
    if not match:
        return None
    return match.group(0).strip()


def _check_prose_context_hygiene(ledger: Ledger, where: str, text: str, report: Report) -> None:
    if not text:
        return
    epic_rel = paths.norm(ledger.host.rel(ledger.dir))
    eph = find_ephemeral_context_ref(text)
    if eph:
        report.error(
            "I13",
            f"{where}: 引用了跨会话/跨设备不可复现的临时会话或本机用户路径 {eph!r}；"
            f"核心分析与执行规格必须落入 {epic_rel}/references/ 或账本字段",
        )
    sync_hit = find_out_of_scope_sync_instruction(ledger, text)
    if sync_hit:
        report.error(
            "I13",
            f"{where}: 包含不属于本 Epic 职责的仓库拉取/克隆/跨设备同步操作说明 {sync_hit!r}；"
            "Epic 与 references/ 只记录本任务的领域契约、源码边界与构建测试事实",
        )
    seen_ext: set[str] = set()
    for m in PROSE_DOC_CANDIDATE_RE.finditer(text):
        cand = next((g for g in m.groups() if g), "")
        if cand and cand not in seen_ext and is_external_epic_companion(ledger, cand):
            seen_ext.add(cand)
            report.error(
                "I13",
                f"{where}: Epic 专属规格/参考文档 {cand!r} 不得散落在任务目录外（如 docs/）；"
                f"请归入 {epic_rel}/references/ 并更新引用",
            )


def markdown_headings(path: Path) -> list[str]:
    headings = []
    fence = False
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            fence = not fence
            continue
        if not fence:
            match = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
            if match:
                headings.append(match.group(1).strip())
    return headings


def user_decision(ledger: Ledger, ref: str | None) -> dict[str, Any] | None:
    if not ref:
        return None
    decision = ledger.find(ref, "D")
    if decision and decision.get("source") == "user" and not blank(decision.get("quote")):
        return decision
    return None


BOILERPLATE_NOTES_WORDS_RE = re.compile(
    r"(?:交付|实现|完成|并登记|登记|实测|测试|单元|集成|回归|回执|证据|通过|验证|以及|与|和)"
)
PATH_TOKEN_RE = re.compile(r"(?:[\w./\\*-]+/[\w./\\*-]+|[\w.-]+\.[A-Za-z0-9_]{1,8})")


def substantive_notes(task: dict[str, Any]) -> str:
    raw = str(task.get("notes") or "").strip()
    if not raw:
        return ""
    cleaned = raw
    for ep in task.get("entrypoints") or []:
        ep_str = str(ep or "").strip()
        if ep_str:
            cleaned = cleaned.replace(ep_str, " ")
    cleaned = PATH_TOKEN_RE.sub(" ", cleaned)
    cleaned = BOILERPLATE_NOTES_WORDS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[\s,，.。;；:：、()（）\[\]'\"`·\-]+", "", cleaned)
    return cleaned


def _non_ws_len(text: str | None) -> int:
    return len(re.sub(r"\s+", "", str(text or "")))


def _norm_cmp(text: str | None) -> str:
    return re.sub(r"[\s,，.。;；:：、()（）\[\]'\"`·\-]+", "", str(text or "")).lower()


def cold_start_required(host: Host) -> bool:
    return bool((host.policy.get("cold_start") or {}).get("required"))


def epic_cold_start_problems(ledger: Ledger) -> list[str]:
    epic = ledger.epic
    if epic.get("status") == "done" or epic.get("adopted"):
        return []
    cfg = ledger.host.policy.get("cold_start") or {}
    min_field = int(cfg.get("min_epic_field_chars", 20))
    min_scope = int(cfg.get("min_epic_scope_chars", 15))
    eid = ledger.epic_id
    title_cmp = _norm_cmp(epic.get("title"))
    outcome_cmp = _norm_cmp(epic.get("outcome"))
    problems: list[str] = []

    bg = str(epic.get("background") or "").strip()
    if not bg or _non_ws_len(bg) < min_field or _norm_cmp(bg) in {title_cmp, outcome_cmp}:
        problems.append(
            f"{eid}: 缺少满足无上下文冷启动的 --background（需写明现状/根因与目标背景，不少于 {min_field} 个非空白字符且不得仅复读标题或成果）"
        )
    design = str(epic.get("design") or "").strip()
    if not design or _non_ws_len(design) < min_field or _norm_cmp(design) in {title_cmp, outcome_cmp}:
        problems.append(
            f"{eid}: 缺少满足无上下文冷启动的 --design（需写明共享契约、关键接口/数据流与架构取舍，不少于 {min_field} 个非空白字符且不得仅复读标题或成果）"
        )
    scope_txt = str(epic.get("scope") or "").strip()
    if not scope_txt or _non_ws_len(scope_txt) < min_scope or _norm_cmp(scope_txt) == title_cmp:
        problems.append(
            f"{eid}: 缺少满足无上下文冷启动的 --scope（需写明本 Epic 修改范围与非目标边界，不少于 {min_scope} 个非空白字符）"
        )
    b = ledger.data.get("boundary") or {}
    has_boundary = bool(
        (b.get("write") or []) or (b.get("generated") or []) or (b.get("read_only") or [])
    )
    if not has_boundary:
        problems.append(
            f"{eid}: 缺少 Epic 边界声明（请通过 --write / --generated 指定可写路径，纯只读调查型 Epic 请传 --read-only）"
        )
    return problems


def task_cold_start_problems(ledger: Ledger, task: dict[str, Any]) -> list[str]:
    if task.get("adopted") or task.get("status") in {"done", "dropped"}:
        return []
    cfg = ledger.host.policy.get("cold_start") or {}
    min_design = int(cfg.get("min_task_design_chars", 24))
    tid = task["id"]
    where = f"{ledger.epic_id}/{tid}"
    kind = str(task.get("kind") or "deliver").strip().lower() or "deliver"
    epic_rel = paths.norm(ledger.host.rel(ledger.dir))
    ref_prefix = f"{epic_rel}/references/"

    tb = task.get("boundary") or {}
    w_list = [x for x in (tb.get("write") or []) if not blank(str(x))]
    g_list = [x for x in (tb.get("generated") or []) if not blank(str(x))]
    eps = [str(e).strip() for e in (task.get("entrypoints") or []) if e and str(e).strip()]
    sources = task.get("sources") or []
    design_text = str(task.get("design") or "").strip()
    raw_notes = str(task.get("notes") or "").strip()
    sub_notes = substantive_notes(task)
    problems: list[str] = []

    if kind == "deliver":
        if not w_list and not g_list:
            problems.append(
                f"{where}: 交付子任务缺少可写边界（--write 或 --generated；纯只读排查任务请设 --kind investigation）"
            )
        if not eps:
            problems.append(
                f"{where}: 缺少关键源码入口 --entrypoint（至少提供 1 个具体文件路径、模块路径或符号触点，供无上下文 LLM 直接定位）"
            )
        if (
            blank(design_text)
            or _non_ws_len(design_text) < min_design
            or _norm_cmp(design_text) == _norm_cmp(task.get("title"))
        ):
            problems.append(
                f"{where}: 缺少满足无上下文冷启动的方案承接 --design（需写明已定接口/数据契约、具体改动触点与目标验证命令，不少于 {min_design} 个非空白字符且不得仅复读标题）"
            )
        if raw_notes and (eps or "/" in raw_notes) and len(sub_notes) < 12:
            problems.append(
                f"{where}: 执行补充 --notes 仅重复罗列交付路径而无实质防漂移约束（编译/发布前置、基线计数、禁做红线或反向断言）；请补充实质内容或清空冗余复读"
            )
        has_epic_ref_source = any(
            paths.norm(str(s.get("path") or "")).startswith(ref_prefix)
            and str(s.get("path") or "").lower().endswith((".md", ".markdown"))
            for s in sources
        )
        for o in ledger.collection("O"):
            if o.get("owner") != tid or o.get("coverage") != "full":
                continue
            pop = ledger.find(o.get("population") or "", "N") or {}
            total = len(pop.get("items") or [])
            if total >= 10 and not has_epic_ref_source and (_non_ws_len(design_text) + len(sub_notes)) < 300:
                problems.append(
                    f"{where}: 承担 {total} 项全集 {pop.get('id')} 但未在 {epic_rel}/references/ 落盘并经 --source 绑定逐项契约规格（且任务设计/防坑说明不足），不满足冷启动完备度"
                )
    else:
        if not eps and not sources:
            problems.append(
                f"{where}: 调查子任务缺少冷启动排查锚点（至少提供 1 个 --entrypoint 或 --source 指向待排查代码/日志/文档入口）"
            )
    return problems


def _enum(report: Report, where: str, value: Any, allowed: tuple[str, ...], code: str) -> None:
    if value not in allowed:
        report.error(code, f"{where}: 取值 {value!r} 不在 {'/'.join(allowed)} 中")


def check_ledger(ledger: Ledger) -> Report:
    report = Report()
    host = ledger.host
    epic = ledger.epic
    eid = ledger.epic_id

    # ---- epic (E1/E2)
    if blank(epic.get("title")):
        report.error("E1", f"{eid}: 缺少标题")
    if blank(epic.get("outcome")):
        report.error("E1", f"{eid}: 缺少可观察成果 outcome")
    _enum(report, f"{eid}.status", epic.get("status"), EPIC_STATUS, "SCHEMA")
    if not [o for o in ledger.collection("O") if o.get("owner") == "epic"]:
        report.error("E1", f"{eid}: 至少需要一条 owner=epic 的 Epic 级验收义务")
    if epic.get("status") != "done" and not epic.get("adopted"):
        for prose_key in ("background", "design", "scope"):
            _check_prose_context_hygiene(ledger, f"{eid}.{prose_key}", str(epic.get(prose_key) or ""), report)
        if cold_start_required(host):
            for prob in epic_cold_start_problems(ledger):
                report.error("I16", prob)
        refs_dir = ledger.dir / "references"
        if refs_dir.is_dir():
            for ref_doc in sorted(refs_dir.rglob("*")):
                if ref_doc.is_file() and ref_doc.suffix.lower() in {".md", ".markdown", ".txt"}:
                    try:
                        ref_text = ref_doc.read_text(encoding="utf-8-sig", errors="replace")
                    except OSError:
                        continue
                    rel_ref = paths.norm(ref_doc.relative_to(ledger.dir).as_posix())
                    _check_prose_context_hygiene(ledger, f"{eid}/{rel_ref}", ref_text, report)
    for relation in epic.get("relations", []) or []:
        kind, target = relation.get("kind"), relation.get("target", "")
        if kind not in RELATION_KINDS:
            report.error("E2", f"{eid}: Epic 关系只允许 verifies / artifact，发现 {kind!r}")
            continue
        if kind == "verifies":
            if not re.match(r"^E\d{2,}$", target) or not _epic_exists(ledger, target):
                report.error("E2", f"{eid}: verifies 目标 {target!r} 不是存在的 Epic")
        else:
            resolved = resolve_external(host, target, ledger)
            if not re.match(r"^E\d{2,}/A\d+$", target) or resolved is None:
                report.error("E2", f"{eid}: artifact 关系须指向存在的具名产物 Exxx/Ay，得到 {target!r}")
    # The external-dependency signal (relations + task needs) lives in dlm_signals.

    # ---- uniqueness
    for prefix in ("P", "D", "O", "N", "A", "H", "L", "V", "J", "S"):
        ids = [e.get("id") for e in ledger.collection(prefix)]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            report.error("I1", f"{eid}: 编号重复 {sorted(dupes)}")

    tasks = {t["id"]: t for t in ledger.collection("S")}

    # ---- decisions
    for d in ledger.collection("D"):
        where = f"{eid}/{d['id']}"
        _enum(report, where + ".source", d.get("source"), DECISION_SOURCES, "SCHEMA")
        _enum(report, where + ".kind", d.get("kind"), DECISION_KINDS, "SCHEMA")
        if d.get("source") == "user" and blank(d.get("quote")):
            report.error("I8", f"{where}: 用户决议必须记录原话 quote")
        for ref in d.get("supersedes", []) or []:
            if ledger.find(ref, "D") is None:
                report.error("I1", f"{where}: supersedes {ref} 不存在")
        for ref in d.get("affects", []) or []:
            if resolve_external(host, ref, ledger) is None:
                report.error("I1", f"{where}: affects {ref} 无法解析")
        for ref in d.get("basis", []) or []:
            hypo = ledger.find(ref, "H") if ref.startswith("H") else None
            if ref.startswith("H") and hypo is None:
                report.error("I1", f"{where}: basis {ref} 不存在")
            elif hypo is not None and hypo.get("status") != "confirmed" and d.get("kind") in {"scope", "gate", "limit"}:
                report.error("I6", f"{where}: {d['kind']} 决议以未确认假设 {ref} 为依据")

    # ---- principles
    for p in ledger.collection("P"):
        if blank(p.get("text")):
            report.error("SCHEMA", f"{eid}/{p['id']}: 原则正文为空")
        if user_decision(ledger, p.get("decision")) is None:
            report.error("I8", f"{eid}/{p['id']}: 原则必须引用记录原话的用户决议")

    # ---- populations
    full_bound = {o.get("population") for o in ledger.collection("O") if o.get("coverage") == "full"}
    for n in ledger.collection("N"):
        keys = [i.get("key") for i in n.get("items", [])]
        if len(keys) != len(set(keys)):
            report.error("INV", f"{eid}/{n['id']}: 条目 key 重复")
        for item in n.get("items", []):
            _enum(report, f"{eid}/{item.get('id')}.status", item.get("status"), ITEM_STATUS, "SCHEMA")
            if item.get("status") == "na" and blank(item.get("reason")):
                report.error("INV", f"{eid}/{item['id']}: na 必须写原因")
            if (item.get("status") == "na" and n["id"] in full_bound and item.get("side") != "target"
                    and user_decision(ledger, item.get("decision")) is None):
                report.error("I8", f"{eid}/{item['id']}: 全量义务的全集中，把参照条目判为 na 需要用户决议（inv mark --decision D#）")
            if item.get("status") == "pass" and not item.get("evidence"):
                report.error("I4", f"{eid}/{item['id']}: pass 必须有列出该条目的证据")
        if not n.get("sources") and not n.get("items"):
            report.warn("INV", f"{eid}/{n['id']}: 全集尚无来源与条目")
        for source in n.get("sources", []) or []:
            if source.get("unavailable"):
                absent = source["unavailable"]
                shown = ", ".join(absent[:5]) + (f" 等 {len(absent)} 个" if len(absent) > 5 else "")
                report.warn("AVAIL", f"{eid}/{n['id']}: 来源 {source.get('spec')} 枚举时未计入当时设备未初始化的子模块 "
                                     f"{shown}；需要覆盖它们时在具备这些仓库的设备上重新枚举")
        if n.get("sample") and user_decision(ledger, n.get("sample", {}).get("decision")) is None:
            report.error("I8", f"{eid}/{n['id']}: 抽检必须引用用户决议")

    # ---- obligations
    triggers = [t.lower() for t in host.triggers]
    for o in ledger.collection("O"):
        where = f"{eid}/{o['id']}"
        if blank(o.get("text")):
            report.error("SCHEMA", f"{where}: 义务正文为空")
        _enum(report, where + ".coverage", o.get("coverage", "single"), COVERAGE, "SCHEMA")
        _enum(report, where + ".status", o.get("status", "open"), OBLIGATION_STATUS, "SCHEMA")
        owner = o.get("owner")
        if owner != "epic" and owner not in tasks:
            report.error("I2", f"{where}: owner {owner!r} 不是本 Epic 任务或 epic")
        if o.get("origin") and ledger.find(o["origin"], "D") is None:
            report.error("I6" if str(o["origin"]).startswith("H") else "I1",
                         f"{where}: origin 必须是本 Epic 的决议，得到 {o['origin']!r}")
        derives = o.get("derives")
        if derives and (derives == o["id"] or ledger.find(derives, "O") is None):
            report.error("I1", f"{where}: derives {derives!r} 不是本 Epic 的其他义务")
        if not o.get("origin") and not derives:
            report.error("I12", f"{where}: 义务需要来源——用户决议（origin D#）或派生自既有义务（derives O#）；"
                                "执行者不能凭空增加收口条件")
        elif not derives:
            origin = ledger.find(o.get("origin") or "", "D")
            if origin is not None and origin.get("source") != "user":
                report.warn("I12", f"{where}: 义务来源是执行者决议；若它扩大了验收范围，需要用户确认")
        for ref in o.get("preservers", []) or []:
            if ref not in tasks:
                report.error("I1", f"{where}: preserver {ref} 不存在")
        if o.get("coverage") == "full":
            if ledger.find(o.get("population") or "", "N") is None:
                report.error("I4", f"{where}: coverage=full 必须关联全集 N")
        elif o.get("coverage") == "sample":
            if user_decision(ledger, o.get("sample_decision")) is None:
                report.error("I8", f"{where}: coverage=sample 必须引用用户决议")
        else:
            hit = find_trigger(o.get("text") or "", triggers)
            if hit:
                report.warn("D7", f"{where}: 义务含覆盖型用词“{hit}”但未关联全集，先盘点（dlm inv）")
        status = o.get("status", "open")
        if status == "transferred":
            transfer = o.get("transfer") or {}
            target = transfer.get("to")
            if target not in tasks:
                report.error("I3", f"{where}: transfer 目标 {target!r} 不存在")
            elif tasks[target].get("status") == "done":
                report.error("I3", f"{where}: transfer 目标 {target} 已完成，义务无人承接")
            if blank(transfer.get("entry")):
                report.error("I3", f"{where}: transfer 必须写进入条件")
        if status in {"waived", "superseded"}:
            if user_decision(ledger, (o.get("resolution") or {}).get("decision")) is None:
                report.error("I8", f"{where}: {status} 必须引用用户决议")

    # ---- artifacts
    epic_rel = paths.norm(host.rel(ledger.dir))
    for a in ledger.collection("A"):
        where = f"{eid}/{a['id']}"
        _enum(report, where + ".state", a.get("state"), ARTIFACT_STATES, "SCHEMA")
        if a.get("producer") and a["producer"] not in tasks:
            report.error("I1", f"{where}: producer {a['producer']} 不存在")
        art_loc = str(a.get("locator") or "").strip()
        if art_loc and epic.get("status") != "done" and not epic.get("adopted"):
            if find_ephemeral_context_ref(art_loc):
                report.error("I13", f"{where}: 产物定位符使用了跨会话不可复现的临时路径 {art_loc!r}")
            elif is_external_epic_companion(ledger, art_loc):
                report.error(
                    "I13",
                    f"{where}: Epic 专属规格/参考文档 {art_loc!r} 不得散落在任务目录外（如 docs/）；"
                    f"请归入 {epic_rel}/references/ 并更新定位符",
                )

    # ---- hypotheses
    for h in ledger.collection("H"):
        where = f"{eid}/{h['id']}"
        _enum(report, where + ".status", h.get("status"), HYPOTHESIS_STATUS, "SCHEMA")
        if h.get("status") in {"confirmed", "refuted"} and not h.get("evidence"):
            report.error("I6", f"{where}: {h['status']} 必须附证据")

    # ---- limits
    for lim in ledger.collection("L"):
        where = f"{eid}/{lim['id']}"
        _enum(report, where + ".kind", lim.get("kind"), LIMIT_KINDS, "SCHEMA")
        _enum(report, where + ".on_exceed", lim.get("on_exceed"), ON_EXCEED, "SCHEMA")
        if lim.get("kind") == "product" and user_decision(ledger, lim.get("basis")) is None:
            report.error("I10", f"{where}: 产品限制必须以用户决议为依据")
        if lim.get("kind") == "budget" and lim.get("on_exceed") == "reject":
            report.error("I10", f"{where}: 实现预算不能拒绝业务输入；改为 chunk / degrade-with-record / unmet")
        if lim.get("kind") == "resource-fact" and blank(lim.get("basis")):
            report.error("I10", f"{where}: 资源事实必须给出依据")

    # ---- evidence
    gate_names = {g.get("name") for g in host.policy.get("gates", [])} | {
        g.get("name") for g in epic.get("extra_gates", []) or []}
    for v in ledger.collection("V"):
        where = f"{eid}/{v['id']}"
        _enum(report, where + ".scope", v.get("scope"), EVIDENCE_SCOPES, "SCHEMA")
        _enum(report, where + ".status", v.get("status", "valid"), EVIDENCE_STATUS, "SCHEMA")
        if blank(v.get("locator")):
            report.error("SCHEMA", f"{where}: 证据必须有 locator")
        elif v.get("status", "valid") == "valid":
            state = locator_state(host, v["locator"])
            if state == "machine_local":
                report.error("I14", f"{where}: 证据 {v['locator']} 使用了本机绝对路径或临时 {CACHE_DIR_TOKEN} 路径，跨设备不可复核")
            elif state == "cache_forbidden":
                report.error("I14", f"{where}: 证据 {v['locator']} 位于临时缓存目录 {host.rel(host.cache_dir)}，违反宿主策略")
            elif state == "missing":
                report.warn("I14", f"{where}: 证据 {v['locator']} 不存在；若已丢失用 reopen --cause evidence-lost，"
                                   "非文件证据用 note: 前缀写明")
            elif state == "unavailable":
                report.warn("AVAIL", f"{where}: 证据 {v['locator']} {unavailable_note(host.root, v['locator'])}")
        for ref in v.get("obligations", []) or []:
            if ledger.find(ref, "O") is None:
                report.error("I1", f"{where}: 义务 {ref} 不存在")
        for ref in v.get("items", []) or []:
            if ledger.find(ref) is None:
                report.error("I1", f"{where}: 条目 {ref} 不存在")
        if v.get("handoffs"):
            import dlm_handoff
            for h_ref in v.get("handoffs") or []:
                resolved_h = dlm_handoff.resolve_handoff_finding(host, str(h_ref))
                if resolved_h is None:
                    report.error("I1", f"{where}: 复检交接项 {h_ref!r} 不存在（须为 X###/F#）")
                elif resolved_h[1].get("status") == "split":
                    report.error("I1", f"{where}: 复检交接项 {h_ref!r} 已拆分为子项，请列出具体子条目")
        if v.get("gate") and v["gate"] not in gate_names:
            report.warn("I12", f"{where}: 门禁 {v['gate']!r} 未在 policy 或 Epic 门禁中声明")
        if v.get("task") and v["task"] not in tasks:
            report.error("I1", f"{where}: task {v['task']} 不存在")
    for gate in epic.get("extra_gates", []) or []:
        if user_decision(ledger, gate.get("decision")) is None:
            report.error("I8", f"{eid}: 额外门禁 {gate.get('name')!r} 必须引用用户决议")

    # ---- justifications
    fields = host.policy.get("public_layer_justification", [])
    for j in ledger.collection("J"):
        where = f"{eid}/{j['id']}"
        if j.get("task") not in tasks:
            report.error("I1", f"{where}: task 不存在")
        for name in fields:
            if blank((j.get("fields") or {}).get(name)):
                report.error("I9", f"{where}: 职责说明缺少 {name}")
        if user_decision(ledger, j.get("decision")) is None:
            report.error("I9", f"{where}: 触及公共层必须引用用户决议")

    # ---- boundary
    boundary = ledger.data.get("boundary", {})
    for kind in paths.BOUNDARY_KINDS:
        for pattern in boundary.get(kind, []) or []:
            try:
                paths.validate_pattern(pattern)
            except ValueError as exc:
                report.error("I9", f"{eid}: {exc}")
    if not (boundary.get("write") or boundary.get("generated")):
        report.warn("I9", f"{eid}: Epic 尚无写集；实施前须按用户授权写明")

    # ---- tasks
    for t in tasks.values():
        _check_task(ledger, t, report)

    # ---- subtask DAG cycle, topological order & single-active guard
    import dlm_order
    cyc = dlm_order.find_cycle(ledger)
    if cyc is not None:
        report.error("I6", f"{eid}: 子任务前置依赖成环：{' → '.join(cyc)}")
    for cons_id, reason, prod_id in dlm_order.find_order_inversions(ledger):
        cons_t = tasks.get(cons_id, {})
        prod_t = tasks.get(prod_id, {})
        both_historical_terminal = (
            cons_t.get("status") in {"done", "dropped"} and prod_t.get("status") in {"done", "dropped"}
        )
        if both_historical_terminal:
            report.warn("I6", f"{eid}/{cons_id}: 历史记录中前序任务依赖后序 {prod_id}（{reason}）")
        else:
            report.error(
                "I6",
                f"{eid}/{cons_id}: 前序子任务依赖后序子任务 {prod_id}（{reason}），违背单调拓扑执行序；"
                f"未开工任务请运行 dlm task topo-sort {eid} 自动前置顺移重排",
            )
    active_non_parallel = [
        t["id"] for t in tasks.values()
        if t.get("status") == "active" and not t.get("adopted") and not t.get("parallel_reason")
    ]
    if len(active_non_parallel) > 1:
        report.error(
            "I9",
            f"{eid}: 同时存在多个活跃子任务 {active_non_parallel}（共享未提交工作树严禁隐式双开混改；"
            "请先完成或 dlm task block 挂起当前活跃任务）",
        )

    # ---- completed states (I3/I5) cannot be produced by hand edits
    if epic.get("status") == "done":
        for o in ledger.collection("O"):
            if obligation_status(ledger, o) not in TERMINAL_OBLIGATION:
                report.error("I5", f"{eid}: Epic 已标完成但 {o['id']} 仍为 {obligation_status(ledger, o)}")
    return report


def _epic_exists(ledger: Ledger, epic_id: str) -> bool:
    from dlm_model import epic_dirs
    return any(re.match(rf"^{epic_id}(?:_|$)", p.name) for p in epic_dirs(ledger.host))


def _check_task(ledger: Ledger, t: dict[str, Any], report: Report) -> None:
    eid = ledger.epic_id
    where = f"{eid}/{t['id']}"
    host = ledger.host
    _enum(report, where + ".status", t.get("status"), TASK_STATUS, "SCHEMA")
    _enum(report, where + ".kind", t.get("kind", "deliver"), TASK_KINDS, "SCHEMA")
    if not t.get("adopted"):
        _enum(report, where + ".depth", t.get("depth"), DEPTHS, "SCHEMA")
        if blank(t.get("depth_reason")):
            report.error("SCHEMA", f"{where}: 任务深度需要评估依据 depth_reason")
    mine = owned(ledger, t["id"])
    formerly_owned = any(
        isinstance(h, dict) and h.get("from") == t["id"]
        for o in ledger.collection("O")
        for h in (o.get("history") or [])
    )
    if t.get("kind", "deliver") == "investigation":
        if blank(t.get("question")) or blank(t.get("stop")):
            report.error("E3", f"{where}: investigation 必须写问题 question 与停止线 stop")
    elif not mine and not t.get("adopted") and t.get("status") != "dropped":
        if not (t.get("status") == "done" and formerly_owned):
            report.error("E3", f"{where}: 任务未承担任何义务")
    if t.get("adopted") and t.get("file"):
        if not (ledger.dir / t["file"]).is_file():
            report.error("I1", f"{where}: 历史导入任务正文 {t['file']} 不存在")
    for prev_ref in t.get("after", []) or []:
        if prev_ref == t["id"] or prev_ref not in {x["id"] for x in ledger.collection("S")}:
            report.error("I1", f"{where}: 顺序前置任务 {prev_ref!r} 不存在或指向自身")
    for need in t.get("needs", []) or []:
        ref = need.get("artifact", "")
        if re.match(r"^(E\d+/)?H\d+$", ref):
            report.error("I6", f"{where}: 假设 {ref} 不能作为前置；先验证或改为具名产物")
            continue
        resolved = resolve_external(host, ref, ledger)
        if resolved is None or not resolved[1].get("id", "").startswith("A"):
            report.error("I1", f"{where}: 前置 {ref!r} 必须是存在的产物 A（可跨 Epic：Exxx/Ay）")
        elif need.get("state") not in ARTIFACT_STATES:
            report.error("SCHEMA", f"{where}: 前置 {ref} 的要求状态非法")
    # boundary subset (I9)
    epic_boundary = ledger.data.get("boundary", {})
    task_boundary = t.get("boundary") or {}
    for kind in ("write", "generated"):
        for pattern in task_boundary.get(kind, []) or []:
            try:
                pattern = paths.validate_pattern(pattern)
            except ValueError as exc:
                report.error("I9", f"{where}: {exc}")
                continue
            parents = epic_boundary.get(kind, []) or []
            if not any(paths.within(pattern, parent) for parent in parents):
                report.error("I9", f"{where}: {kind} {pattern} 超出 Epic {kind} 写集")
                continue
            effective, rule = paths.classify(paths.sample_path(pattern), epic_boundary)
            if effective != kind:
                report.error("I9", f"{where}: {kind} {pattern} 被 Epic 的 {effective} 规则 {rule} 覆盖")
    owner_limit = host.policy["epic"].get("max_task_owner_roots", 3)
    write_globs = task_boundary.get("write", []) or []
    roots = paths.top_roots(write_globs)
    if len(roots) > owner_limit:
        report.warn("SIGNAL", f"{where}: 写集跨越 {len(roots)} 个模块根，检查是否混装多个结果")
    # Cross-layer coupling guardrails (prevent responsibility imbalance)
    for rule in host.policy.get("layer_coupling_rules", []) or []:
        sides = rule.get("sides") or []
        if len(sides) < 2:
            continue
        matched_all_sides = all(
            any(
                paths.patterns_overlap(w, g)
                for w in write_globs
                for g in (side or [])
            )
            for side in sides
        )
        if matched_all_sides and not t.get("adopted"):
            cdec = user_decision(ledger, t.get("coupling_decision"))
            if cdec is None:
                rname = rule.get("name", "cross-layer")
                rmsg = rule.get("message") or f"同一子任务禁止默认跨层混写（{rname}）"
                report.error(
                    "I9",
                    f"{where}: 触发跨层耦合限制 [{rname}] — {rmsg}（确需同任务修改时先记录用户决议并传 --coupling-decision D#）",
                )
    hits_public = any(
        paths.patterns_overlap(w, pl)
        for w in write_globs
        for pl in (host.policy.get("public_layers") or [])
    )
    if not t.get("adopted") and (len(roots) >= 2 or hits_public) and blank(t.get("owner_role")):
        report.warn(
            "SIGNAL",
            f"{where}: 写集跨越多个模块或触及公共层，建议填写 --owner-role 与 --forbidden-sink 明确数据所有者与禁止下沉边界",
        )
    origins = {o.get("origin") for o in mine if o.get("origin")}
    if len(origins) > 2:
        report.warn("SIGNAL", f"{where}: 承担的义务来自 {len(origins)} 个不同决议，检查是否混装")
    obligation_limit = host.policy["epic"].get("max_task_obligations", 5)
    if len(mine) > obligation_limit:
        report.warn("SIGNAL", f"{where}: 承担 {len(mine)} 项义务 > {obligation_limit}，检查是否混装了多个独立结果"
                              "（提高深度不能替代拆分）")
    task_terminal = t.get("status") in {"done", "dropped"}
    epic_rel = paths.norm(host.rel(ledger.dir))
    if not t.get("adopted") and not task_terminal:
        for prose_key in ("design", "notes"):
            _check_prose_context_hygiene(ledger, f"{where}.{prose_key}", str(t.get(prose_key) or ""), report)
        for ep in t.get("entrypoints") or []:
            _check_prose_context_hygiene(ledger, f"{where}.entrypoints", str(ep or ""), report)
        if ledger.epic.get("status") != "done" and not ledger.epic.get("adopted") and cold_start_required(host):
            for prob in task_cold_start_problems(ledger, t):
                report.error("I16", prob)
    for source in t.get("sources", []) or []:
        src_rel = str(source.get("path", "") or "")
        if not t.get("adopted") and not task_terminal:
            if find_ephemeral_context_ref(src_rel):
                report.error(
                    "I13",
                    f"{where}: 必读来源 {src_rel!r} 使用了跨会话不可复现的临时路径；"
                    f"请落盘至 {epic_rel}/references/ 后引用",
                )
                continue
            if is_external_epic_companion(ledger, src_rel):
                report.error(
                    "I13",
                    f"{where}: Epic 专属规格/参考文档 {src_rel!r} 不得散落在任务目录外（如 docs/）；"
                    f"请归入 {epic_rel}/references/ 并更新引用",
                )
                continue
        path = host.root / src_rel
        if not path.is_file():
            if paths.unavailable_submodule(host.root, source.get("path", "")):
                report.warn("AVAIL", f"{where}: 必读来源 {source.get('path')} {unavailable_note(host.root, source.get('path', ''))}")
            elif task_terminal:
                report.warn("I1", f"{where}: 已完成任务的历史必读来源 {source.get('path')} 当前已迁移或删除")
            else:
                report.error("I1", f"{where}: 必读来源 {source.get('path')} 不存在")
            continue
        if is_historical(path):
            if task_terminal:
                report.warn("I13", f"{where}: 已完成任务曾引用后归档的历史文件 {source.get('path')}")
            else:
                report.error("I13", f"{where}: 历史文件 {source.get('path')} 不能作为必读来源")
        heading = source.get("heading")
        if heading and path.suffix.lower() in {".md", ".markdown"} and heading not in markdown_headings(path):
            if task_terminal:
                report.warn("I1", f"{where}: 已完成任务的历史来源 {source.get('path')} 标题 {heading!r} 已重构")
            else:
                report.error("I1", f"{where}: {source.get('path')} 中不存在标题 {heading!r}")
    if t.get("status") == "dropped":
        if not t.get("adopted") and user_decision(ledger, (t.get("drop") or {}).get("decision")) is None:
            report.error("I8", f"{where}: 停止任务必须引用用户决议")
        for o in mine:
            if obligation_status(ledger, o) not in {"waived", "superseded", "transferred"}:
                report.error("I3", f"{where}: 已停止但承担的 {o['id']} 未被替代、豁免或转交")
    if t.get("status") == "done" and not t.get("adopted"):
        for o in mine:
            status = obligation_status(ledger, o)
            # stale = evidence later became unverifiable; the completion fact stands (not reopened).
            if status not in TERMINAL_OBLIGATION and status not in {"transferred", "stale"}:
                report.error("I3", f"{where}: 已完成但承担的 {o['id']} 为 {status}")
