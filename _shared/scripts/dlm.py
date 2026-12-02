#!/usr/bin/env python3
"""dlm — the single CLI of the DLM pack.

Exit codes: 0 ok; 1 deterministic rule failure (or unknown at a gate); 2 bad usage.
State only changes through these commands; every mutation is checked by the
shared invariants before it is written. Run ``dlm <command> -h`` for details.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:  # noqa: BLE001
    pass

import dlm_handoff as handoff  # noqa: E402
import dlm_inventory as inventory  # noqa: E402
import dlm_order as order  # noqa: E402
import dlm_paths as paths  # noqa: E402
import dlm_render as render  # noqa: E402
import dlm_scope as scope  # noqa: E402
from dlm_config import DlmError, DlmUsageError, Host, load_host  # noqa: E402
from dlm_invariants import (Report, blank, check_ledger, cold_start_required,  # noqa: E402
                            epic_cold_start_problems, locator_state, task_cold_start_problems,
                            unavailable_note, user_decision, validate_ledger_locator)
from dlm_model import (ARTIFACT_STATES, COVERAGE, DECISION_KINDS, DEPTHS, EPIC_DOC, HANDOFF_REF_RE,  # noqa: E402
                       HYPOTHESIS_STATUS, ITEM_STATUS, LEDGER, LIMIT_KINDS, ON_EXCEED, EVIDENCE_SCOPES,
                       Ledger, dlm_lock, find_epic_dir, epic_dirs, next_epic_id, now, slugify, split_list, today)
from dlm_signals import draft_report, ledger_signals  # noqa: E402
from dlm_status import TERMINAL_OBLIGATION, obligation_status, owned, preserved  # noqa: E402

REOPEN_CAUSES = ("regression", "omission", "new-requirement", "superseded", "evidence-lost")


# ------------------------------------------------------------------ helpers
def emit(lines: list[str] | str) -> None:
    if isinstance(lines, str):
        lines = [lines]
    for line in lines:
        print(line)


def print_report(report: Report, *, only_blocking: bool = False) -> None:
    for finding in report.findings:
        if only_blocking and finding.level == "warn":
            continue
        print(str(finding))


def commit(ledger: Ledger, args: argparse.Namespace, mutate: Callable[[], Any], *, label: str) -> Any:
    """Apply a mutation; refuse it if it introduces new blocking findings."""
    with dlm_lock(ledger.host, f"epic_{ledger.epic_id}"):
        before_report = check_ledger(ledger)
        ledger_signals(ledger, before_report)
        before = {str(f) for f in before_report.blocking}
        before_warn = {str(f) for f in before_report.findings if f.level == "warn"}
        result = mutate()
        after = check_ledger(ledger)
        ledger_signals(ledger, after)
        introduced = [f for f in after.blocking if str(f) not in before]
        if introduced:
            print_report_list(introduced)
            raise DlmError(f"{label}：会引入 {len(introduced)} 项规则违例，未写入")
        json_mode = bool(getattr(args, "json", False))
        for finding in after.findings:
            if finding.level == "warn" and str(finding) not in before_warn:
                print(str(finding), file=sys.stderr if json_mode else sys.stdout)
        if args.dry_run:
            if not json_mode:
                emit(f"[DRY-RUN] {label}：校验通过，未写入")
            return result
        ledger.save()
        render.write_readme(ledger)
        render.write_backlog(ledger.host)
        if not json_mode:
            emit(f"[OK] {label}")
        return result


def print_report_list(findings: list[Any]) -> None:
    for finding in findings:
        print(str(finding))


def parse_boundary_args(args: argparse.Namespace) -> dict[str, list[str]]:
    result = {}
    for kind, attr in (("write", "write"), ("generated", "generated"), ("read_only", "read_only"),
                       ("forbidden", "forbidden")):
        values = [paths.validate_pattern(v) for v in (getattr(args, attr, None) or [])]
        result[kind] = values
    return result


def parse_needs(values: list[str] | None) -> list[dict[str, str]]:
    needs = []
    for raw in values or []:
        ref, _, state = raw.partition(":")
        state = state or "contract"
        if state not in ARTIFACT_STATES:
            raise DlmUsageError(f"前置 {raw}：状态须为 {'/'.join(ARTIFACT_STATES)}")
        needs.append({"artifact": ref.strip(), "state": state})
    return needs


def parse_source(raw: str, ledger: Ledger | None = None) -> dict[str, str]:
    location, _, intent = raw.partition("::")
    path, _, heading = location.partition("#")
    if blank(intent):
        raise DlmUsageError(f"来源 {raw} 需要用 ::intent 写明本任务消费什么")
    norm_path = paths.validate_pattern(path)
    if ledger is not None and norm_path.startswith(("references/", "evidence/")):
        if (ledger.dir / norm_path).exists() or not (ledger.host.root / norm_path).exists():
            epic_rel = paths.norm(ledger.host.rel(ledger.dir))
            norm_path = f"{epic_rel}/{norm_path}"
    return {"path": norm_path, "heading": heading.strip(), "intent": intent.strip()}


def require_user_decision(ledger: Ledger, ref: str | None, what: str) -> dict[str, Any]:
    decision = user_decision(ledger, ref)
    if decision is None:
        raise DlmError(f"{what}需要引用记录原话的用户决议（--decision D#，先用 dlm decide --source user 记录）")
    return decision


def write_text(path: Path, text: str, dry_run: bool) -> None:
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


# --------------------------------------------------------------- epic group
ROUTE_QUESTIONS: dict[str, str] = {
    "Q1": "交付层级与验证方式",
    "Q2": "消费者与默认路由",
    "Q3": "底座就绪",
    "Q4": "复用检索",
    "Q5": "分母与工作单位",
    "Q6": "替代与退出",
    "Q7": "走错信号",
}


def parse_route_args(raw: list[str] | None) -> dict[str, str]:
    """`--route Qn=answer` (repeatable) -> {"Qn": answer}; see dlm-task/references/route-card.md."""
    answers: dict[str, str] = {}
    for item in raw or []:
        key, sep, text = item.partition("=")
        key = key.strip().upper()
        if not sep or key not in ROUTE_QUESTIONS:
            raise DlmUsageError(f"--route 需为 Q1..Q7=回答，收到 {item!r}")
        if blank(text):
            raise DlmUsageError(f"--route {key} 的回答为空；答不上来本身就是发现，先做调查或请用户裁定")
        answers[key] = text.strip()
    return answers


def missing_route_questions(answers: dict[str, str]) -> list[str]:
    return [q for q in ROUTE_QUESTIONS if blank(answers.get(q, ""))]


def cmd_epic_create(host: Host, args: argparse.Namespace) -> int:
    if args.dry_run:
        return _cmd_epic_create_impl(host, args)
    with dlm_lock(host, "epic_create"):
        return _cmd_epic_create_impl(host, args)


def _cmd_epic_create_impl(host: Host, args: argparse.Namespace) -> int:
    principles = [p for p in (args.principle or []) if not blank(p)]
    if not principles:
        raise DlmError("新建 Epic 需要已向用户展示并获确认的具体原则（--principle，可重复）")
    if blank(args.confirmation):
        raise DlmError("新建 Epic 需要用户确认原话（--confirmation）；参数只记录既有确认，不能代替确认")
    if blank(args.outcome):
        raise DlmError("新建 Epic 需要一个可观察成果（--outcome）")
    if not [a for a in (args.acceptance or []) if not blank(a)]:
        raise DlmError("新建 Epic 至少需要一条 Epic 级验收（--acceptance）")
    route_card = parse_route_args(args.route)
    missing = missing_route_questions(route_card)
    if missing and (host.policy.get("route_card") or {}).get("required"):
        raise DlmError("新建 Epic 需要随原则一并确认的完整路线卡（--route Qn=回答），缺少："
                       + "、".join(f"{q} {ROUTE_QUESTIONS[q]}" for q in missing)
                       + "；见 dlm-task/references/route-card.md")
    epic_id = next_epic_id(host)
    if args.id:
        # An explicit number reserves a gap (for example ids taken on other branches); it must stay unique.
        if not re.fullmatch(r"E\d{2,}", args.id):
            raise DlmUsageError(f"--id 需为 E 加数字（如 {epic_id}），收到 {args.id}")
        width = len(epic_id) - 1
        if len(args.id) - 1 != width:
            raise DlmUsageError(f"--id 需沿用现有 {width} 位编号宽度（如 {epic_id}），收到 {args.id}")
        taken = [p.name for p in epic_dirs(host) if re.match(rf"^{args.id}(?:_|$)", p.name)]
        if taken:
            raise DlmUsageError(f"--id {args.id} 已被 {taken[0]} 使用")
        epic_id = args.id
    epic_dir = host.tasks_dir / f"{epic_id}_{slugify(args.slug or args.title)}"
    relations = []
    for raw in args.relation or []:
        kind, _, target = raw.partition(":")
        relations.append({"kind": kind.strip(), "target": target.strip()})
    ledger = Ledger.new(host, epic_dir, {
        "id": epic_id, "title": args.title, "outcome": args.outcome, "status": "active",
        "created": today(), "domains": split_list(args.domain), "relations": relations, "extra_gates": [],
        "background": args.background or "", "design": args.design or "", "scope": args.scope or "",
        "route_card": route_card})
    ledger.data["boundary"] = parse_boundary_args(args)
    decision = ledger.add("D", {"source": "user", "kind": "principle", "quote": args.confirmation,
                                "session": args.session or "", "date": today(),
                                "summary": "Epic 原则与创建授权", "supersedes": [], "affects": []})
    for text in principles:
        ledger.add("P", {"text": text, "decision": decision["id"]})
    for text in args.acceptance:
        if not blank(text):
            ledger.add("O", {"text": text, "owner": "epic", "coverage": "single", "origin": decision["id"],
                             "preservers": [], "status": "open"})
    report = check_ledger(ledger)
    ledger_signals(ledger, report)
    print_report(report)
    if report.blocking:
        raise DlmError("Epic 未创建")
    if args.dry_run:
        emit(f"[DRY-RUN] 将创建 {host.rel(epic_dir)}（未写入）")
        return 0
    ledger.log("epic create", f"{epic_id} {args.title}；原则 {len(principles)} 条，确认：{args.confirmation}")
    ledger.save()
    render.write_views(ledger)
    render.write_backlog(host)
    emit(f"[OK] 已创建 {host.rel(epic_dir)}")
    return 0


def cmd_epic_route(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    answers = parse_route_args(args.route)
    if args.decision:
        require_user_decision(ledger, args.decision, "关联路线卡变更")

    def mutate() -> list[str]:
        card = dict(ledger.epic.get("route_card") or {})
        changed = [q for q, text in answers.items() if card.get(q) != text]
        card.update(answers)
        ledger.epic["route_card"] = card
        ledger.log("epic route", f"更新 {'、'.join(changed) or '（无变化）'}"
                   + (f"；决议 {args.decision}" if args.decision else "") + (f"；{args.note}" if args.note else ""))
        return changed

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 路线卡已更新")
    missing = missing_route_questions(ledger.epic.get("route_card") or {})
    if missing and not getattr(args, "json", False):
        emit(f"[INFO] 路线卡仍缺 {'、'.join(missing)}")
    return 0


def cmd_epic_edit(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    if args.outcome is not None and args.outcome != ledger.epic.get("outcome"):
        require_user_decision(ledger, args.decision, "修改 Epic 成果定义")

    def mutate() -> None:
        for field in ("title", "outcome", "background", "design", "scope"):
            val = getattr(args, field, None)
            if val is not None:
                ledger.epic[field] = val
        if args.domain:
            domains = list(ledger.epic.get("domains") or [])
            for d in split_list(args.domain):
                if d not in domains:
                    domains.append(d)
            ledger.epic["domains"] = domains
        ledger.log("epic edit", f"{ledger.epic_id} 字段已更新")

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 已更新")
    return 0


def cmd_epic_relate(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)

    def mutate() -> None:
        relations = ledger.epic.setdefault("relations", [])
        if args.verifies:
            relations.append({"kind": "verifies", "target": args.verifies, "note": args.note or ""})
        if args.artifact:
            relations.append({"kind": "artifact", "target": args.artifact, "note": args.note or ""})
        ledger.log("epic relate", json.dumps(relations[-1], ensure_ascii=False))

    if not (args.verifies or args.artifact):
        raise DlmUsageError("需要 --verifies Exxx 或 --artifact Exxx/Ay")
    commit(ledger, args, mutate, label=f"{ledger.epic_id} 关系已更新")
    return 0


def cmd_epic_boundary(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    expands = bool(args.add_write or args.add_generated or args.remove)
    if expands:
        require_user_decision(ledger, args.decision, "扩大写集或移除限制")

    def mutate() -> None:
        boundary = ledger.data.setdefault("boundary", {})
        for kind, values in (("write", args.add_write), ("generated", args.add_generated),
                             ("read_only", args.add_read_only), ("forbidden", args.add_forbidden)):
            for value in values or []:
                value = paths.validate_pattern(value)
                if value not in boundary.setdefault(kind, []):
                    boundary[kind].append(value)
        for value in args.remove or []:
            value = paths.norm(value)
            for kind in paths.BOUNDARY_KINDS:
                if value in boundary.get(kind, []):
                    boundary[kind].remove(value)
        ledger.log("epic boundary", f"决议 {args.decision or '—'}：{json.dumps(boundary, ensure_ascii=False)}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 修改边界已更新")
    return 0


def cmd_epic_gate(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    require_user_decision(ledger, args.decision, "新增 Epic 门禁")

    def mutate() -> None:
        ledger.epic.setdefault("extra_gates", []).append(
            {"name": args.name, "command": args.command or "", "decision": args.decision})
        ledger.log("epic gate", f"{args.name}（{args.decision}）")

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 门禁 {args.name} 已登记")
    return 0


def cmd_epic_status(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    if args.set == "done":
        raise DlmUsageError("完成请使用 dlm epic close")

    def mutate() -> None:
        ledger.epic["status"] = args.set
        ledger.log("epic status", f"{args.set}：{args.note or ''}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 状态 {args.set}")
    return 0


def cmd_epic_close(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    report = check_ledger(ledger)
    problems = [str(f) for f in report.blocking]
    for t in ledger.collection("S"):
        if t.get("status") not in {"done", "dropped"}:
            problems.append(f"[ERROR] I5: 子任务 {t['id']} 状态 {t.get('status')}")
    for o in ledger.collection("O"):
        status = obligation_status(ledger, o)
        if status not in TERMINAL_OBLIGATION:
            problems.append(f"[ERROR] I5: {o['id']} 为 {status}：{o.get('text', '')}")
    referenced = set()
    for d in ledger.collection("D"):
        referenced.update(d.get("basis", []) or [])
    for x in ledger.collection("L"):
        if x.get("basis"):
            referenced.add(x["basis"])
    for h in ledger.collection("H"):
        if h.get("status") == "unverified" and h["id"] in referenced:
            problems.append(f"[ERROR] I5: 被引用的假设 {h['id']} 仍未证实")
    ho_blockers, ho_reminders = handoff.epic_close_handoff_blockers(host, ledger)
    for hb in ho_blockers:
        code_tag = f"[{hb['external_code']}] " if hb["external_code"] else ""
        problems.append(
            f"[ERROR] H1: _handoffs 存在未收口阻断项 {hb['ref']} ({hb['severity']}/{hb['status']}) "
            f"{code_tag}{hb['title']} — {hb['reason']}（请通过 dlm handoff accept --into {ledger.epic_id} --new-task 收口）"
        )
    if problems:
        emit(problems)
        raise DlmError(f"{ledger.epic_id} 不能关闭（{len(problems)} 项）")
    if ho_reminders:
        emit([
            f"[HANDOFF-INFO] {ledger.epic_id} 存在 {len(ho_reminders)} 项非阻断复检评估项："
            + ", ".join(r["ref"] for r in ho_reminders[:8])
        ])
    if args.dry_run:
        emit(f"[DRY-RUN] {ledger.epic_id} 满足关闭的机械条件；语义完成仍须执行者判断")
        return 0
    with dlm_lock(host, f"epic_{ledger.epic_id}"):
        ledger.epic["status"] = "done"
        ledger.epic["closed_at"] = today()
        epic_heads = scope.collect_git_heads(host, (ledger.data.get("boundary") or {}).get("write"))
        if epic_heads:
            ledger.epic["closed_git_heads"] = epic_heads
        ledger.log("epic close", "全部义务已终结")
        ledger.save()
        render.write_views(ledger)
        render.write_backlog(host)
    emit(f"[OK] {ledger.epic_id} 已关闭（机械条件满足是必要条件，不代替语义判断）")
    return 0


# --------------------------------------------------------------- task group
def cmd_task_create(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    initial_id = ledger.next_id("S")
    file_rel = f"tasks/{initial_id}.md"
    captured_baseline: tuple[bool, dict[str, str], list[str]] = (False, {}, [])
    reorder_changes: list[tuple[str, str]] = []

    def mutate() -> dict[str, Any]:
        nonlocal captured_baseline, reorder_changes
        after_ids = [ledger.get(ref, "S")["id"] for ref in split_list(args.after)]
        before_ids = [ledger.get(ref, "S")["id"] for ref in split_list(args.before)]
        task = {"id": initial_id, "title": args.title, "file": file_rel, "status": "draft",
                "kind": args.kind, "priority": args.priority, "depth": args.depth,
                "depth_reason": args.depth_reason or "", "needs": parse_needs(args.needs),
                "boundary": {"write": [paths.validate_pattern(v) for v in args.write or []],
                             "generated": [paths.validate_pattern(v) for v in args.generated or []]},
                "sources": [parse_source(s, ledger=ledger) for s in args.source or []],
                "design": args.design or "",
                "entrypoints": [e.strip() for e in (args.entrypoint or []) if e and e.strip()],
                "notes": args.notes or ""}
        if after_ids:
            task["after"] = list(dict.fromkeys(after_ids))
        if args.owner_role:
            task["owner_role"] = args.owner_role.strip()
        if args.forbidden_sink:
            task["forbidden_sink"] = args.forbidden_sink.strip()
        if args.coupling_decision:
            task["coupling_decision"] = args.coupling_decision.strip()
        if args.kind == "investigation":
            task["question"] = args.question or ""
            task["stop"] = args.stop or ""
        captured_baseline = scope.baseline_for(host, task["boundary"])
        ledger.collection("S").append(task)
        for art_ref in split_list(args.produces):
            ledger.get(art_ref, "A")["producer"] = task["id"]
        for ref in split_list(args.owns):
            obligation = ledger.get(ref, "O")
            obligation["owner"] = task["id"]
        for text in args.oblige or []:
            ledger.add("O", {"text": text, "owner": task["id"], "coverage": args.coverage,
                             "population": args.population, "origin": args.origin, "derives": args.derives,
                             "sample_decision": args.sample_decision, "preservers": [], "status": "open"})
        if not getattr(args, "no_auto_reorder", False):
            reorder_changes = order.auto_reorder_unstarted(
                ledger,
                before_map={task["id"]: before_ids} if before_ids else None,
                host=None if args.dry_run else host,
            )
        elif before_ids:
            for tgt in before_ids:
                t_obj = ledger.get(tgt, "S")
                after_list = t_obj.setdefault("after", [])
                if task["id"] not in after_list:
                    after_list.append(task["id"])
        ledger.log("task create", f"{task['id']} {args.title}")
        if reorder_changes:
            ledger.log("auto-reorder", ", ".join(f"{a}→{b}" for a, b in reorder_changes))
        return task

    created = commit(ledger, args, mutate, label=f"{ledger.epic_id} 子任务已创建")
    final_id = created["id"]
    if reorder_changes:
        emit(f"[AUTO-ORDER] 未开工子任务已前置顺移重排：{', '.join(f'{a}→{b}' for a, b in reorder_changes)}（当前任务编号 {final_id}）")
    if not args.dry_run and captured_baseline[0]:
        scope.save_baseline(host, ledger.epic_id, final_id, captured_baseline[1],
                            preexisting_outside=captured_baseline[2], strict_post_start=False)
    return 0


def cmd_task_edit(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)
    reorder_changes: list[tuple[str, str]] = []

    def mutate() -> None:
        nonlocal reorder_changes
        for field in ("title", "priority", "depth", "depth_reason", "question", "stop",
                      "design", "notes", "owner_role", "forbidden_sink", "coupling_decision"):
            value = getattr(args, field, None)
            if value is not None:
                task[field] = value
        if args.add_entrypoint or args.remove_entrypoint:
            eps = list(task.get("entrypoints") or [])
            remove_set = set(args.remove_entrypoint or [])
            eps = [e for e in eps if e not in remove_set]
            for ep in args.add_entrypoint or []:
                if ep and ep.strip() and ep.strip() not in eps:
                    eps.append(ep.strip())
            task["entrypoints"] = eps
        task["needs"] = [n for n in task.get("needs", []) if n.get("artifact") not in set(args.remove_need or [])]
        task["needs"].extend(parse_needs(args.add_need))
        for art_ref in split_list(args.produces):
            ledger.get(art_ref, "A")["producer"] = task["id"]
        if args.add_after or args.remove_after:
            after_cur = [a for a in (task.get("after") or []) if a not in set(split_list(args.remove_after))]
            for ref in split_list(args.add_after):
                resolved_id = ledger.get(ref, "S")["id"]
                if resolved_id not in after_cur:
                    after_cur.append(resolved_id)
            if after_cur:
                task["after"] = after_cur
            else:
                task.pop("after", None)
        before_ids = [ledger.get(ref, "S")["id"] for ref in split_list(args.before)]
        boundary = task.setdefault("boundary", {"write": [], "generated": []})
        for kind, values in (("write", args.add_write), ("generated", args.add_generated)):
            for value in values or []:
                value = paths.validate_pattern(value)
                if value not in boundary.setdefault(kind, []):
                    boundary[kind].append(value)
        for value in args.remove_scope or []:
            for kind in ("write", "generated"):
                if paths.norm(value) in boundary.get(kind, []):
                    boundary[kind].remove(paths.norm(value))
        sources = task.setdefault("sources", [])
        epic_rel = paths.norm(host.rel(ledger.dir))
        rm_paths: set[str] = set()
        for rm in args.remove_source or []:
            rm_norm = paths.norm(rm.partition("#")[0])
            rm_paths.add(rm_norm)
            if rm_norm.startswith(("references/", "evidence/")):
                rm_paths.add(f"{epic_rel}/{rm_norm}")
        sources[:] = [s for s in sources if s.get("path") not in rm_paths]
        sources.extend(parse_source(s, ledger=ledger) for s in args.add_source or [])
        if not getattr(args, "no_auto_reorder", False):
            reorder_changes = order.auto_reorder_unstarted(
                ledger,
                before_map={task["id"]: before_ids} if before_ids else None,
                host=None if args.dry_run else host,
            )
        ledger.log("task edit", f"{task['id']}")
        if reorder_changes:
            ledger.log("auto-reorder", ", ".join(f"{a}→{b}" for a, b in reorder_changes))

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{task['id']} 已更新")
    if reorder_changes:
        emit(f"[AUTO-ORDER] 未开工子任务已前置顺移重排：{', '.join(f'{a}→{b}' for a, b in reorder_changes)}")
    return 0


def cmd_task_topo_sort(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    reorder_changes: list[tuple[str, str]] = []

    def mutate() -> None:
        nonlocal reorder_changes
        reorder_changes = order.auto_reorder_unstarted(ledger, host=None if args.dry_run else host)
        if reorder_changes:
            ledger.log("topo-sort", ", ".join(f"{a}→{b}" for a, b in reorder_changes))

    if not order.find_order_inversions(ledger) and order.find_cycle(ledger) is None:
        emit(f"[OK] {ledger.epic_id} 当前已处于单调拓扑执行序，无需重排")
        return 0
    commit(ledger, args, mutate, label=f"{ledger.epic_id} 拓扑顺排完成")
    if reorder_changes:
        emit(f"[AUTO-ORDER] 未开工子任务已前置顺移重排：{', '.join(f'{a}→{b}' for a, b in reorder_changes)}")
    return 0


def cmd_task_start(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)

    # 0. Pre-Start Cold-Start Completeness Gate (when host policy cold_start.required is true):
    if cold_start_required(host) and not task.get("adopted"):
        cs_problems = epic_cold_start_problems(ledger) + task_cold_start_problems(ledger, task)
        if cs_problems:
            raise DlmError(
                "\n".join(f"[ERROR] I16: {p}" for p in cs_problems)
                + f"\n（开工前须补齐冷启动上下文：用 dlm epic edit {ledger.epic_id} / dlm task edit {ledger.epic_id} {task['id']} 补充完整后再启动）"
            )

    # 1. Pre-Start Public-Layer Gate: prevent touching public layers before user-approved justification exists.
    public_hits = render.static_public_layers(host, task.get("boundary") or {})
    unjustified_layers = [
        layer for layer in public_hits
        if not [
            j for j in ledger.collection("J")
            if j.get("task") == task["id"] and j.get("layer") == layer and user_decision(ledger, j.get("decision")) is not None
        ]
    ]
    if unjustified_layers:
        raise DlmError(
            f"[ERROR] I9: {ledger.epic_id}/{task['id']} 写集触及公共层 {', '.join(unjustified_layers)}，"
            f"开工前必须先完成六项职责论证与用户授权决议（dlm justify {ledger.epic_id} {task['id']} --layer <layer> ... --decision D#），"
            "或先将子任务 --write 收窄到非公共层路径"
        )

    ready, missing = order.task_readiness(ledger, task)
    if ready:
        # 2. Single-Active Subtask Guard: prevent multiple active subtasks polluting shared uncommitted worktree.
        other_active = [
            t["id"] for t in ledger.collection("S")
            if t["id"] != task["id"] and t.get("status") == "active" and not t.get("adopted")
        ]
        if other_active and not getattr(args, "allow_parallel", None):
            raise DlmError(
                f"[ERROR] I9: {ledger.epic_id} 当前已有活跃子任务 {', '.join(other_active)} 正在共享工作树中执行；"
                f"为防止未提交改动交叉污染，请先完成 {', '.join(other_active)} 或用 dlm task block 挂起它"
                "（确属独立多代理并行工作树时传 --allow-parallel <原因>）"
            )
        cross_active = order.cross_epic_active_overlaps(
            host,
            ledger.epic_id,
            ((task.get("boundary") or {}).get("write") or []) + ((task.get("boundary") or {}).get("generated") or []),
        )
        if cross_active and not getattr(args, "allow_parallel", None):
            holders_desc = ", ".join(f"{ce}/{cs}（重叠写集 {cg}）" for ce, cs, cg in cross_active)
            raise DlmError(
                f"[ERROR] I9: {ledger.epic_id}/{task['id']} 与其他活跃 Epic 子任务写集重叠：{holders_desc}；"
                "共享工作树严禁跨 Epic 并发混改同一代码目录（请等待对方收口/挂起，或确属独立工作树时传 --allow-parallel <原因>）"
            )
        # 3. Monotonic Topological Order Guard: prevent arbitrary jump-ahead past ready earlier subtasks.
        if task.get("status") != "active" and not getattr(args, "allow_out_of_order", None) and not task.get("adopted"):
            tasks_list = ledger.collection("S")
            my_idx = next(i for i, x in enumerate(tasks_list) if x["id"] == task["id"])
            is_tail = bool(task.get("handoff_tail"))
            earlier_ready = []
            for t in tasks_list[:my_idx]:
                if t.get("adopted") or t.get("status") not in {"draft", "blocked"}:
                    continue
                if is_tail and t.get("status") == "blocked":
                    t_obls = [o for o in ledger.collection("O") if o.get("owner") == t["id"]]
                    if t_obls and all(obligation_status(ledger, o) != "open" for o in t_obls):
                        continue
                if order.task_readiness(ledger, t)[0]:
                    earlier_ready.append(t["id"])
            if earlier_ready:
                raise DlmError(
                    f"[ERROR] I6: {ledger.epic_id}/{task['id']} 前面仍有已就绪的前序子任务 {earlier_ready[0]} 尚未完成，"
                    f"禁止无故跳号乱序执行（请按拓扑序先运行 dlm task start {ledger.epic_id} {earlier_ready[0]}，"
                    "或传 --allow-out-of-order <原因> 留痕说明跳序理由）"
                )

    captured_baseline: tuple[bool, dict[str, str], list[str]] | None = None
    had_prior_baseline = scope.has_saved_baseline(host, ledger.epic_id, task)
    prior_digests = scope.load_baseline(host, ledger.epic_id, task) if had_prior_baseline else {}

    def mutate() -> None:
        nonlocal captured_baseline
        task.pop("explicit_block", None)
        if not ready:
            task["status"] = "blocked"
            task["blocked_on"] = missing
            ledger.log("task start", f"{task['id']} blocked：{'; '.join(missing)}")
        else:
            first = task.get("status") != "active"
            task["status"] = "active"
            task.pop("blocked_on", None)
            if getattr(args, "allow_parallel", None):
                task["parallel_reason"] = str(args.allow_parallel).strip()
                for oa_id in [
                    t["id"] for t in ledger.collection("S")
                    if t["id"] != task["id"] and t.get("status") == "active" and not t.get("parallel_reason")
                ]:
                    ledger.task(oa_id)["parallel_reason"] = f"与 {task['id']} 显式并行：{task['parallel_reason']}"
            if first or not scope.has_saved_baseline(host, ledger.epic_id, task, require_strict=True):
                captured_baseline = scope.baseline_for(host, task.get("boundary") or {})
            heads = scope.collect_git_heads(host, (task.get("boundary") or {}).get("write"))
            if heads and (first or not task.get("started_git_heads")):
                task["started_git_heads"] = heads
            extra_note = ""
            if getattr(args, "allow_out_of_order", None):
                extra_note += f"（跳序原因：{args.allow_out_of_order}）"
            if getattr(args, "allow_parallel", None):
                extra_note += f"（并行原因：{args.allow_parallel}）"
            ledger.log("task start", f"{task['id']} active{extra_note}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{task['id']} → {'blocked' if not ready else 'active'}")
    if not args.dry_run and captured_baseline is not None and captured_baseline[0]:
        effective_digests = prior_digests if had_prior_baseline else captured_baseline[1]
        scope.save_baseline(host, ledger.epic_id, task["id"], effective_digests,
                            preexisting_outside=captured_baseline[2], strict_post_start=True)
    if not ready:
        if getattr(args, "json", False):
            emit(json.dumps({"ok": False, "status": "blocked", "missing": missing}, ensure_ascii=False, indent=2))
        else:
            emit([f"  缺少前置：{m}" for m in missing])
        return 1
    if getattr(args, "json", False):
        emit(json.dumps(render.brief_dict(ledger, task), ensure_ascii=False, indent=2))
    else:
        emit(render.render_brief(ledger, task))
    return 0


def cmd_task_drop(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)
    require_user_decision(ledger, args.decision, "停止任务")

    def mutate() -> None:
        task["status"] = "dropped"
        task["drop"] = {"decision": args.decision, "reason": args.reason or "", "date": today()}
        ledger.log("task drop", f"{task['id']}（{args.decision}）{args.reason or ''}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{task['id']} → dropped")
    return 0


def cmd_task_block(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)

    def mutate() -> None:
        task["status"] = "blocked"
        task["blocked_on"] = [args.on]
        # Structured marker: an explicit park stays distinguishable from readiness/regression blocks,
        # which overwrite ``blocked_on`` (consumers compare both fields instead of parsing event text).
        task["explicit_block"] = args.on
        ledger.log("task block", f"{task['id']}：{args.on}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{task['id']} → blocked")
    return 0


# ---------------------------------------------------------- semantic objects
def cmd_decide(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    if args.source == "user" and blank(args.quote):
        raise DlmError("用户决议必须记录原话 --quote")

    def mutate() -> dict[str, Any]:
        decision = ledger.add("D", {"source": args.source, "kind": args.kind, "quote": args.quote or "",
                                    "summary": args.summary or "", "session": args.session or "",
                                    "date": today(), "supersedes": split_list(args.supersedes),
                                    "affects": split_list(args.affects), "basis": split_list(args.basis)})
        ledger.log("decide", f"{decision['id']} [{args.source}/{args.kind}] {args.summary or args.quote}")
        emit(decision["id"])
        return decision

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 决议已记录")
    return 0


def cmd_principle(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    require_user_decision(ledger, args.decision, "修改 Epic 原则")

    def mutate() -> None:
        if args.remove:
            principle = ledger.get(args.remove, "P")
            ledger.collection("P").remove(principle)
            ledger.log("principle", f"移除 {args.remove}（{args.decision}）")
        elif args.edit:
            principle = ledger.get(args.edit, "P")
            principle.update({"text": args.text, "decision": args.decision})
            ledger.log("principle", f"修改 {args.edit}（{args.decision}）")
        else:
            principle = ledger.add("P", {"text": args.text, "decision": args.decision})
            ledger.log("principle", f"新增 {principle['id']}（{args.decision}）")

    if not args.remove and blank(args.text):
        raise DlmUsageError("需要 --text")
    commit(ledger, args, mutate, label=f"{ledger.epic_id} 原则已更新（受影响任务的复盘需按实际影响重评）")
    return 0


def cmd_oblige(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)

    def mutate() -> None:
        obligation = ledger.add("O", {"text": args.text, "owner": args.owner, "coverage": args.coverage,
                                      "population": args.population, "origin": args.origin,
                                      "derives": args.derives,
                                      "sample_decision": args.sample_decision,
                                      "preservers": split_list(args.preservers), "status": "open"})
        ledger.log("oblige", f"{obligation['id']} → {args.owner}：{args.text}")
        emit(obligation["id"])

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 义务已登记")
    return 0


def cmd_obligation_edit(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    obligation = ledger.get(args.obligation, "O")
    # Strengthening (single → full, first population binding) needs no decision; swapping an existing
    # population, rewriting text or downgrading full coverage does.
    narrowing = (args.text is not None) or (args.coverage and args.coverage != obligation.get("coverage")
                                            and obligation.get("coverage") == "full") or (
        args.population is not None and bool(obligation.get("population"))
        and args.population != obligation.get("population"))
    if narrowing:
        require_user_decision(ledger, args.decision, "改写义务、降低覆盖或更换全集")

    def mutate() -> None:
        for field in ("text", "owner", "coverage", "population", "origin", "derives", "sample_decision"):
            value = getattr(args, field, None)
            if value is not None:
                obligation[field] = value
        preservers = set(obligation.get("preservers") or [])
        preservers |= set(split_list(args.add_preserver))
        preservers -= set(split_list(args.remove_preserver))
        obligation["preservers"] = sorted(preservers)
        ledger.log("obligation edit", f"{obligation['id']}（{args.decision or '—'}）")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{obligation['id']} 已更新")
    return 0


def cmd_artifact(host: Host, args: argparse.Namespace) -> int:
    from dlm_status import artifact_ready
    ledger = Ledger.load(host, args.epic)
    reorder_changes: list[tuple[str, str]] = []
    blocked_consumers: list[str] = []
    stale_done_consumers: list[str] = []

    def mutate() -> None:
        nonlocal reorder_changes
        if args.set:
            artifact = ledger.get(args.set, "A")
            if args.producer is not None:
                artifact["producer"] = ledger.get(args.producer, "S")["id"]
            for field in ("state", "locator", "version", "text"):
                value = getattr(args, field, None)
                if value is not None:
                    artifact[field] = value
            # If artifact state was downgraded below downstream consumers' requirements, auto-block active consumers!
            if args.state is not None:
                for t in ledger.collection("S"):
                    for need in t.get("needs") or []:
                        if need.get("artifact") == artifact["id"] and not artifact_ready(artifact["state"], need.get("state", "contract")):
                            if t.get("status") == "active":
                                t["status"] = "blocked"
                                reason = f"前置产物 {artifact['id']} 状态回退（{artifact['state']} < {need['state']}）"
                                t["blocked_on"] = [reason]
                                blocked_consumers.append(t["id"])
                            elif t.get("status") == "done":
                                stale_done_consumers.append(t["id"])
            if args.producer is not None and not getattr(args, "no_auto_reorder", False):
                reorder_changes = order.auto_reorder_unstarted(ledger, host=None if args.dry_run else host)
            ledger.log("artifact", f"{artifact['id']} → {artifact.get('state')}")
            if reorder_changes:
                ledger.log("auto-reorder", ", ".join(f"{a}→{b}" for a, b in reorder_changes))
        else:
            if blank(args.text):
                raise DlmUsageError("新产物需要 --text")
            prod_id = ledger.get(args.producer, "S")["id"] if args.producer else None
            artifact = ledger.add("A", {"text": args.text, "producer": prod_id, "state": args.state or "planned",
                                        "locator": args.locator or "", "version": args.version or ""})
            if prod_id and not getattr(args, "no_auto_reorder", False):
                reorder_changes = order.auto_reorder_unstarted(ledger, host=None if args.dry_run else host)
            ledger.log("artifact", f"{artifact['id']} {args.text}")
            if reorder_changes:
                ledger.log("auto-reorder", ", ".join(f"{a}→{b}" for a, b in reorder_changes))
            emit(artifact["id"])

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 产物已更新")
    if reorder_changes:
        emit(f"[AUTO-ORDER] 未开工子任务已前置顺移重排：{', '.join(f'{a}→{b}' for a, b in reorder_changes)}")
    if blocked_consumers:
        emit(f"[BLOCK] 因前置产物契约回退，已自动冻结下游活跃子任务：{', '.join(blocked_consumers)}")
    if stale_done_consumers:
        print(f"[WARN] I6: 已完成的下游子任务 {', '.join(stale_done_consumers)} 依赖该契约产物，契约变更后须复验受影响义务")
    return 0


def cmd_hypo(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)

    def mutate() -> None:
        if args.set:
            hypothesis = ledger.get(args.set, "H")
            hypothesis["status"] = args.status
            if args.evidence:
                hypothesis.setdefault("evidence", []).append(args.evidence)
            ledger.log("hypo", f"{hypothesis['id']} → {args.status}")
        else:
            hypothesis = ledger.add("H", {"claim": args.claim, "status": "unverified", "evidence": []})
            ledger.log("hypo", f"{hypothesis['id']} {args.claim}")
            emit(hypothesis["id"])

    if not args.set and blank(args.claim):
        raise DlmUsageError("新假设需要 --claim")
    commit(ledger, args, mutate, label=f"{ledger.epic_id} 假设已更新")
    return 0


def cmd_limit(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)

    def mutate() -> None:
        record = {"what": args.what, "kind": args.kind, "basis": args.basis or "", "on_exceed": args.on_exceed}
        if getattr(args, "dir_budget_mib", None) is not None:
            if args.kind != "product":
                raise DlmUsageError("--dir-budget-mib 只能用于 --kind product（任务目录体积是用户确认的产品边界）")
            if args.dir_budget_mib <= 0:
                raise DlmUsageError("--dir-budget-mib 须为正数")
            record["dir_budget_bytes"] = int(args.dir_budget_mib * 1024 * 1024)
        limit = ledger.add("L", record)
        ledger.log("limit", f"{limit['id']} [{args.kind}] {args.what}")
        emit(limit["id"])

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 限制已登记")
    return 0


def cmd_evidence(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    obligations = split_list(args.obligations)
    items = split_list(args.items)
    handoff_refs = split_list(getattr(args, "handoffs", None))
    for h_ref in handoff_refs:
        if not HANDOFF_REF_RE.match(h_ref):
            raise DlmUsageError(f"--handoffs 条目须写成 X###/F# 格式（收到 {h_ref!r}）")
    if not obligations and not items and not args.gate and not handoff_refs:
        raise DlmUsageError("证据至少关联 --obligations、--items、--gate 或 --handoffs 之一")
    validate_ledger_locator(host, args.locator)
    if locator_state(host, args.locator) == "unavailable":
        raise DlmError(f"证据 {args.locator} {unavailable_note(host.root, args.locator)}；"
                       "本机看不到的文件不能登记为证据，请在产生该证据的设备上登记，或改用 note: 写明来源")

    def mutate() -> None:
        scope_pats: list[str] = []
        if args.task:
            t_obj = ledger.find(args.task)
            if t_obj:
                scope_pats = list((t_obj.get("boundary") or {}).get("write") or [])
        if not scope_pats:
            scope_pats = list((ledger.data.get("boundary") or {}).get("write") or [])
        ev_heads = scope.collect_git_heads(host, scope_pats)
        ev_payload: dict[str, Any] = {
            "obligations": obligations, "items": items, "scope": args.scope,
            "locator": args.locator, "method": args.method or "",
            "answers": args.answers or "", "gate": args.gate or "",
            "duration": args.duration or "",
            "task": args.task or "", "date": today(), "status": "valid",
        }
        if handoff_refs:
            ev_payload["handoffs"] = handoff_refs
        if ev_heads:
            ev_payload["git_heads"] = ev_heads
        evidence = ledger.add("V", ev_payload)
        for ref in items:
            item = ledger.find(ref)
            if item is not None and args.item_status:
                item["status"] = args.item_status
                item.setdefault("evidence", []).append(evidence["id"])
        if not args.gate and not args.answers and not obligations and not handoff_refs:
            print("[WARN] I12: 该验证未说明回答的问题（--answers）或关联义务")
        ledger.log("evidence", f"{evidence['id']} [{args.scope}] {args.locator}")
        emit(evidence["id"])

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 证据已登记")
    return 0


def cmd_transfer(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    obligation = ledger.get(args.obligation, "O")

    def mutate() -> None:
        obligation["status"] = "transferred"
        obligation["transfer"] = {"from": obligation.get("owner"), "to": args.to, "entry": args.entry,
                                  "date": today()}
        ledger.log("transfer", f"{obligation['id']} {obligation.get('owner')} → {args.to}：{args.entry}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{obligation['id']} 已转交 {args.to}")
    return 0


def cmd_accept_transfer(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    obligation = ledger.get(args.obligation, "O")
    if obligation.get("status") != "transferred":
        raise DlmError(f"{obligation['id']} 不是转交状态")

    def mutate() -> None:
        obligation["owner"] = obligation["transfer"]["to"]
        obligation["status"] = "open"
        obligation.setdefault("history", []).append(obligation.pop("transfer"))
        ledger.log("accept", f"{obligation['id']} 由 {obligation['owner']} 接手")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{obligation['id']} 已接手")
    return 0


def cmd_resolve(host: Host, args: argparse.Namespace, status: str) -> int:
    ledger = Ledger.load(host, args.epic)
    obligation = ledger.get(args.obligation, "O")
    require_user_decision(ledger, args.decision, "豁免或替代义务")

    def mutate() -> None:
        obligation["status"] = status
        obligation["resolution"] = {"decision": args.decision, "date": today()}
        if status == "superseded" and args.text:
            new_payload: dict[str, Any] = {
                "text": args.text, "owner": args.owner or obligation.get("owner"),
                "coverage": obligation.get("coverage", "single"), "origin": args.decision,
                "preservers": obligation.get("preservers", []), "status": "open",
            }
            if obligation.get("handoffs"):
                new_payload["handoffs"] = list(obligation["handoffs"])
            new = ledger.add("O", new_payload)
            obligation["resolution"]["by"] = new["id"]
        ledger.log(status, f"{obligation['id']}（{args.decision}）")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{obligation['id']} → {status}")
    return 0


def cmd_reopen(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    obligation = ledger.get(args.obligation, "O")
    cause = args.cause

    def evidence_of(o: dict[str, Any]) -> list[dict[str, Any]]:
        chosen = set(split_list(args.evidence))
        o_handoffs = set(o.get("handoffs") or [])
        return [
            v for v in ledger.collection("V")
            if (o["id"] in v.get("obligations", []) or (o_handoffs and bool(o_handoffs & set(v.get("handoffs") or []))))
            and v.get("status", "valid") == "valid"
            and (not chosen or v["id"] in chosen)
        ]

    def invalidate_obligation_evidence(o: dict[str, Any], new_ev_status: str) -> None:
        import copy
        o_handoffs = set(o.get("handoffs") or [])
        for v in list(evidence_of(o)):
            cur_obls = list(v.get("obligations") or [])
            cur_ho = list(v.get("handoffs") or [])
            other_obls = [x for x in cur_obls if x != o["id"]]
            other_ho = [h for h in cur_ho if h not in o_handoffs]
            if new_ev_status != "unverifiable" and (other_obls or other_ho or v.get("items") or v.get("gate")):
                my_obls = [x for x in cur_obls if x == o["id"]]
                my_ho = [h for h in cur_ho if h in o_handoffs]
                v["obligations"] = other_obls
                if "handoffs" in v:
                    if other_ho:
                        v["handoffs"] = other_ho
                    else:
                        v.pop("handoffs", None)
                split_v = {
                    k: copy.deepcopy(val)
                    for k, val in v.items()
                    if k not in {"id", "obligations", "items", "handoffs", "gate"}
                }
                split_v["obligations"] = my_obls
                split_v["items"] = []
                if my_ho:
                    split_v["handoffs"] = my_ho
                split_v["status"] = new_ev_status
                ledger.add("V", split_v)
            else:
                v["status"] = new_ev_status

    def reset_items(o: dict[str, Any]) -> None:
        population = ledger.find(o.get("population") or "", "N")
        if population is None:
            return
        wanted = set(split_list(args.items))
        for item in population.get("items", []):
            if item.get("status") == "pass" and (not wanted or item["id"] in wanted):
                item["status"] = "pending"

    if cause in {"new-requirement", "superseded"}:
        require_user_decision(ledger, args.decision, f"{cause}")
    if cause == "regression" and not args.by:
        raise DlmUsageError("regression 需要 --by <引入回归的任务>")

    # Oscillation Circuit Breaker: >= 2 substantive reopens on the same obligation requires a user decision!
    prior_substantive = [
        r for r in (obligation.get("reopens") or [])
        if isinstance(r, dict) and r.get("cause") in {"regression", "omission"}
    ]
    if cause in {"regression", "omission"} and len(prior_substantive) >= 1:
        history_summary = " → ".join(f"{r.get('cause')}({r.get('by') or obligation.get('owner')})" for r in prior_substantive)
        require_user_decision(
            ledger,
            args.decision,
            f"{obligation['id']} 第 {len(prior_substantive) + 1} 次实质性重开（历史：{history_summary}；"
            "触发防乒乓震荡硬熔断！这表明相关子任务存在不可拆分的共享状态机或耦合不变量，请先向用户说明根因，"
            "取得用户决议以合并收敛义务或确立联合回归门禁后再重开）",
        )

    reopened_task_baseline: tuple[str, dict[str, str], list[str]] | None = None
    deferred_reopen_note: str | None = None

    def mutate() -> None:
        nonlocal reopened_task_baseline, deferred_reopen_note
        if ledger.epic.get("status") == "done" and cause != "evidence-lost":
            if cause != "superseded" or args.text:
                ledger.epic["status"] = "active"
                ledger.epic.pop("closed_at", None)
                ledger.epic.pop("closed_git_heads", None)
                ledger.log("epic reopen", f"因 {obligation['id']} reopen({cause}) 自动恢复 active")
        reopen_rec = {
            "date": today(),
            "ts": now(),
            "cause": cause,
            "by": args.by or "",
            "decision": args.decision or "",
            "note": args.note or "",
        }
        obligation.setdefault("reopens", []).append(reopen_rec)
        if cause == "regression":
            culprit = ledger.task(args.by)
            if culprit.get("status") == "dropped":
                raise DlmError(f"不能把回归责任指派给已停止的任务 {culprit['id']}")
            prev_owner = ledger.find(obligation.get("owner") or "")
            if prev_owner is not None and prev_owner.get("reviews"):
                prev_owner["reviews"][-1]["superseded_by_reopen"] = {
                    "date": today(), "obligation": obligation["id"], "cause": cause, "by": culprit["id"]
                }
            invalidate_obligation_evidence(obligation, "invalidated")
            reset_items(obligation)
            if obligation.get("owner") and obligation.get("owner") != culprit["id"]:
                obligation.setdefault("history", []).append({
                    "from": obligation.get("owner"),
                    "to": culprit["id"],
                    "cause": "regression",
                    "date": today(),
                })
            obligation["owner"] = culprit["id"]
            obligation["status"] = "open"
            # If culprit was already done and no other task is active, reactivate culprit (or block if another is active)
            if culprit.get("status") == "done":
                other_act = [t["id"] for t in ledger.collection("S") if t["id"] != culprit["id"] and t.get("status") == "active"]
                cross_act = order.cross_epic_active_overlaps(
                    host,
                    ledger.epic_id,
                    ((culprit.get("boundary") or {}).get("write") or []) + ((culprit.get("boundary") or {}).get("generated") or []),
                )
                if other_act:
                    culprit["status"] = "blocked"
                    culprit["blocked_on"] = [f"待修复回归 {obligation['id']}，等待当前活跃任务 {other_act[0]} 收口或挂起"]
                    deferred_reopen_note = f"{culprit['id']} 已置为 blocked（等待当前活跃任务 {other_act[0]}）"
                elif cross_act:
                    holders_str = ", ".join(f"{ce}/{cs}" for ce, cs, _ in cross_act)
                    culprit["status"] = "blocked"
                    culprit["blocked_on"] = [f"待修复回归 {obligation['id']}，等待跨 Epic 活跃重叠任务 {holders_str} 释放工作树"]
                    deferred_reopen_note = f"{culprit['id']} 已置为 blocked（等待跨 Epic 活跃重叠任务 {holders_str}）"
                else:
                    culprit["status"] = "active"
                    ok_b, b_digests, b_outside = scope.baseline_for(host, culprit.get("boundary") or {})
                    if ok_b:
                        reopened_task_baseline = (culprit["id"], b_digests, b_outside)
        elif cause == "omission":
            invalidate_obligation_evidence(obligation, "overclaimed")
            reset_items(obligation)
            obligation["status"] = "open"
            owner = ledger.find(obligation.get("owner") or "")
            if owner is not None and owner.get("id", "").startswith("S"):
                if owner.get("reviews"):
                    owner["reviews"][-1]["superseded_by_reopen"] = {
                        "date": today(), "obligation": obligation["id"], "cause": cause
                    }
                if owner.get("status") == "done":
                    other_act = [t["id"] for t in ledger.collection("S") if t["id"] != owner["id"] and t.get("status") == "active"]
                    cross_act = order.cross_epic_active_overlaps(
                        host,
                        ledger.epic_id,
                        ((owner.get("boundary") or {}).get("write") or []) + ((owner.get("boundary") or {}).get("generated") or []),
                    )
                    if other_act:
                        owner["status"] = "blocked"
                        owner["blocked_on"] = [
                            f"待返工（{obligation['id']} omission），等待当前活跃任务 {other_act[0]} 收口或挂起后通过 task start 独占工作树"
                        ]
                        deferred_reopen_note = (
                            f"{owner['id']} 已置为 blocked（当前 {other_act[0]} 正在共享工作树中执行，禁止双开交叉踩代码；"
                            f"若本次失败实由 {other_act[0]} 引起，应改用 --cause regression --by {other_act[0]} 就地合并收敛）"
                        )
                    elif cross_act:
                        holders_str = ", ".join(f"{ce}/{cs}" for ce, cs, _ in cross_act)
                        owner["status"] = "blocked"
                        owner["blocked_on"] = [f"待返工（{obligation['id']} omission），等待跨 Epic 活跃重叠任务 {holders_str} 释放工作树"]
                        deferred_reopen_note = f"{owner['id']} 已置为 blocked（等待跨 Epic 活跃重叠任务 {holders_str}）"
                    else:
                        owner["status"] = "active"
                        ok_b, b_digests, b_outside = scope.baseline_for(host, owner.get("boundary") or {})
                        if ok_b:
                            reopened_task_baseline = (owner["id"], b_digests, b_outside)
        elif cause == "evidence-lost":
            for v in evidence_of(obligation):
                v["status"] = "unverifiable"
        elif cause == "new-requirement":
            if blank(args.text) or not args.owner:
                raise DlmUsageError("new-requirement 需要 --text 与 --owner")
            ledger.add("O", {"text": args.text, "owner": args.owner, "coverage": "single", "origin": args.decision,
                             "preservers": [], "status": "open"})
        elif cause == "superseded":
            obligation["status"] = "superseded"
            obligation["resolution"] = {"decision": args.decision, "date": today()}
            if args.text:
                new_payload: dict[str, Any] = {
                    "text": args.text, "owner": args.owner or obligation.get("owner"),
                    "coverage": obligation.get("coverage", "single"), "origin": args.decision,
                    "preservers": [], "status": "open",
                }
                if obligation.get("handoffs"):
                    new_payload["handoffs"] = list(obligation["handoffs"])
                new = ledger.add("O", new_payload)
                obligation["resolution"]["by"] = new["id"]
        ledger.log("reopen", f"{obligation['id']} cause={cause} {args.note or ''}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{obligation['id']} reopen（{cause}）")
    if deferred_reopen_note:
        emit(f"[GUARD] {deferred_reopen_note}")
    if not args.dry_run and reopened_task_baseline is not None:
        scope.save_baseline(host, ledger.epic_id, reopened_task_baseline[0], reopened_task_baseline[1],
                            preexisting_outside=reopened_task_baseline[2], strict_post_start=True)
    return 0


def cmd_justify(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    ledger.task(args.task)
    fields = {}
    for raw in args.field or []:
        name, sep, value = raw.partition("=")
        if not sep:
            raise DlmUsageError(f"--field 需要 name=value：{raw}")
        fields[name.strip()] = value.strip()

    def mutate() -> None:
        j = ledger.add("J", {"task": args.task, "layer": args.layer, "fields": fields, "decision": args.decision,
                             "date": today()})
        ledger.log("justify", f"{j['id']} {args.task} {args.layer}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id} 职责说明已登记")
    return 0


# ------------------------------------------------------- checkpoint / close
def _summary(ledger: Ledger, task: dict[str, Any]) -> dict[str, str]:
    return {o["id"]: obligation_status(ledger, o) for o in owned(ledger, task["id"])}


def cmd_checkpoint(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)
    if args.verdict in {"deviated", "pending"} and blank(args.note):
        raise DlmError("deviated / pending 必须写 --note（偏离或待验证内容、纠偏与下一步）")
    current = _summary(ledger, task)
    previous = (task.get("checkpoint") or {}).get("summary", {})
    delta = [f"{k}: {previous.get(k, '—')} → {v}" for k, v in current.items() if previous.get(k) != v]
    result = scope.attribute_for_task(ledger, task, args.changed, args.foreign)
    if args.verdict == "aligned" and result.conflicts:
        emit(scope.describe(result, limit=20))
        raise DlmError(
            f"[ERROR] I9: {ledger.epic_id}/{task['id']} 存在 {len(result.conflicts)} 项越界/边界冲突，"
            "禁止记录 aligned（请回退越界修改、取得用户扩权决议，或如实记录 --verdict deviated）"
        )

    def mutate() -> None:
        cp_list = task.setdefault("checkpoints", [])
        if not cp_list and task.get("checkpoint"):
            cp_list.append(dict(task["checkpoint"]))
        cp_entry = {
            "seq": len(cp_list) + 1,
            "verdict": args.verdict,
            "note": args.note or "",
            "date": today(),
            "ts": now(),
            "attributed_count": len(result.attributed) if result.known else None,
            "foreign": list(result.foreign),
            "summary": current,
        }
        cp_list.append(cp_entry)
        task["checkpoint"] = cp_entry
        ledger.log("checkpoint", f"{task['id']} #{cp_entry['seq']} {args.verdict}；义务变化：{'; '.join(delta) or '无'}；"
                                 f"{scope.describe(result)[0]}；{args.note or ''}")

    commit(ledger, args, mutate, label=f"{ledger.epic_id}/{task['id']} checkpoint {args.verdict}")
    mine = [v for v in ledger.collection("V") if v.get("task") == task["id"]
            or set(v.get("obligations", [])) & set(current)]
    full = [v for v in mine if v.get("scope") == "full"]
    durations = [v["duration"] for v in mine if v.get("duration")]
    emit(["义务变化：" + ("; ".join(delta) or "无"),
          f"已登记验证 {len(mine)} 次（全量 {len(full)} 次）" + (f"，耗时 {', '.join(durations)}" if durations else "")]
         + scope.describe(result, limit=10))
    sweep_lines = handoff.tail_sweep_notice(host, ledger)
    if sweep_lines:
        emit(sweep_lines)
    return 0


def _review_lines(args: argparse.Namespace) -> dict[str, str]:
    lines: dict[str, str] = {}
    if args.review:
        data = json.loads(Path(args.review).read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise DlmUsageError("--review 文件必须是 {ID: 判断} 对象")
        lines.update({str(k): str(v) for k, v in data.items()})
    for raw in args.line or []:
        key, sep, value = raw.partition("=")
        if not sep:
            raise DlmUsageError(f"--line 需要 ID=判断：{raw}")
        lines[key.strip()] = value.strip()
    return lines


def _check_close_evidence(host: Host, ledger: Ledger, obligations: list[dict[str, Any]],
                          problems: list[str]) -> None:
    """Validate evidence locators for owned obligations and their bound populations.

    Obligation-level valid ``V#`` records are checked strictly (bad ones can be marked
    unverifiable via ``reopen --cause evidence-lost``). Population-item ``evidence`` lists
    are append-only across tasks, so:
      - ``V#`` references whose status is no longer ``valid`` are ignored;
      - ``machine_local`` / ``cache_forbidden`` entries ALWAYS fail ``I14``;
      - ``missing`` entries fail ``I14`` unless the same item already carries at least one
        verifiable live proof (``ok`` / ``external`` / ``unavailable``), in which case a
        transparent ``[WARN] I14`` is printed instead;
      - a ``pass`` item whose references are all invalidated (leaving zero live proof)
        fails ``I14``.
    """
    ids = {o["id"] for o in obligations}
    seen_obls: set[str] = set()
    for v in ledger.collection("V"):
        if v.get("status", "valid") == "valid" and ids & set(v.get("obligations", [])):
            locator = v.get("locator", "")
            if not locator or locator in seen_obls:
                continue
            seen_obls.add(locator)
            state = locator_state(host, locator)
            if state == "machine_local":
                problems.append(f"[ERROR] I14: 证明本任务义务的证据 {locator} 使用了本机绝对路径或临时缓存占位")
            elif state == "cache_forbidden":
                problems.append(f"[ERROR] I14: 证明本任务义务的证据 {locator} 位于临时缓存目录 {host.rel(host.cache_dir)}")
            elif state == "missing":
                problems.append(f"[UNKNOWN] I14: 证明本任务义务的证据 {locator} 不存在（丢失时用 reopen --cause evidence-lost）")
            elif state == "unavailable":
                print(f"[WARN] AVAIL: 证据 {locator} {unavailable_note(host.root, locator)}")

    seen_hard: set[str] = set()
    seen_missing_block: set[str] = set()
    seen_missing_warn: set[str] = set()
    seen_avail: set[str] = set()
    for o in obligations:
        population = ledger.find(o.get("population") or "", "N")
        for item in (population or {}).get("items", []):
            if item.get("status") != "pass":
                continue
            has_live_proof = False
            item_missing: list[str] = []
            for ref in item.get("evidence", []):
                v = ledger.find(ref, "V") if re.match(r"^V\d+$", ref) else None
                if v is not None:
                    if v.get("status", "valid") != "valid":
                        continue
                    locator = v.get("locator", "")
                else:
                    locator = ref
                if not locator:
                    continue
                state = locator_state(host, locator)
                if state == "machine_local":
                    if locator not in seen_hard:
                        seen_hard.add(locator)
                        problems.append(f"[ERROR] I14: 证明本任务义务的证据 {locator} 使用了本机绝对路径或临时缓存占位")
                elif state == "cache_forbidden":
                    if locator not in seen_hard:
                        seen_hard.add(locator)
                        problems.append(f"[ERROR] I14: 证明本任务义务的证据 {locator} 位于临时缓存目录 {host.rel(host.cache_dir)}")
                elif state in {"ok", "external", "unavailable"}:
                    has_live_proof = True
                    if state == "unavailable" and locator not in seen_avail:
                        seen_avail.add(locator)
                        print(f"[WARN] AVAIL: 证据 {locator} {unavailable_note(host.root, locator)}")
                elif state == "missing":
                    item_missing.append(locator)
            if has_live_proof:
                for locator in item_missing:
                    if locator not in seen_missing_warn:
                        seen_missing_warn.add(locator)
                        print(f"[WARN] I14: 全集条目 {item['id']} 存在已被有效存证替代的历史缺失路径 {locator}")
            elif item_missing:
                for locator in item_missing:
                    if locator not in seen_missing_block:
                        seen_missing_block.add(locator)
                        problems.append(f"[UNKNOWN] I14: 证明本任务义务的证据 {locator} 不存在（丢失时用 reopen --cause evidence-lost）")
            else:
                problems.append(f"[UNKNOWN] I14: 全集条目 {item['id']} 已无有效存证记录（全部引用已失效或缺失，请重新验证并登记证据）")


def cmd_close(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)
    boundary = task.get("boundary") or {}
    result = None
    _, _, strict_active = scope.load_baseline_state(host, ledger.epic_id, task)
    if boundary.get("write") or boundary.get("generated") or args.changed or strict_active:
        result = scope.attribute_for_task(ledger, task, args.changed, args.foreign)
    attr_paths = result.attributed if (result is not None and result.known) else None
    if args.print_checklist:
        emit(json.dumps(render.checklist(ledger, task, attributed_paths=attr_paths), ensure_ascii=False, indent=2))
        return 0
    if task.get("status") == "done":
        raise DlmError(f"{task['id']} 已完成")
    problems = [str(f) for f in check_ledger(ledger).blocking]
    if task.get("kind", "deliver") == "deliver" and not owned(ledger, task["id"]):
        problems.append(f"[ERROR] E3: {task['id']} 未承担任何义务，无法证明完成（dlm oblige 登记）")
    for o in owned(ledger, task["id"]):
        status = obligation_status(ledger, o)
        if status not in TERMINAL_OBLIGATION | {"transferred"}:
            problems.append(f"[ERROR] I3: {o['id']} 为 {render.obligation_label(ledger, o)}：{o.get('text', '')}"
                            "（继续实现、dlm transfer 到具名任务，或取得用户豁免）")
    for o in preserved(ledger, task["id"]):
        p_st = obligation_status(ledger, o)
        if p_st not in TERMINAL_OBLIGATION:
            problems.append(f"[ERROR] I3: 本任务需守卫的前序义务 {o['id']} 当前状态为 {p_st}，未维持通过")
    for o in ledger.collection("O"):
        if o.get("status") == "transferred" and (o.get("transfer") or {}).get("to") == task["id"]:
            problems.append(f"[ERROR] I3: {o['id']} 已转交给 {task['id']} 但未接手（dlm accept 后完成，或转交给其他具名任务）")
    _check_close_evidence(host, ledger, owned(ledger, task["id"]), problems)
    verdict = (task.get("checkpoint") or {}).get("verdict")
    if verdict != "aligned":
        problems.append(f"[ERROR] K3: 最近一次 checkpoint 为 {verdict or '无'}；先处理偏离/待验证并记录 aligned")
    if result is not None:
        if not result.known:
            problems.append(f"[UNKNOWN] I14: {result.reason}")
        else:
            for path, kind, rule in result.conflicts:
                if kind in {"read_only", "forbidden"}:
                    problems.append(f"[ERROR] I9: 变更 {path} 落在 Epic {kind} 规则 {rule}")
                else:
                    problems.append(f"[ERROR] I9: 变更 {path} 越出写集（{rule}）")
            for name, hits in result.gates.items():
                ok = [v for v in ledger.collection("V") if v.get("gate") == name and v.get("status", "valid") == "valid"
                      and v.get("task") in {"", task["id"]}]
                if not ok:
                    problems.append(f"[ERROR] I12: 门禁 {name} 由 {hits[0]} 等 {len(hits)} 个变更触发，缺少证据"
                                    f"（{scope.gate_command(host, name) or '见宿主 policy'}；完成后 dlm evidence --gate {name}）")
            for layer in result.public:
                if not [j for j in ledger.collection("J") if j.get("task") == task["id"] and j.get("layer") == layer]:
                    problems.append(f"[ERROR] I9: 变更触及公共层 {layer}，缺少职责说明与用户决议（dlm justify）")
            if result.uncommitted:
                sample = "、".join(result.uncommitted[:5]) + (f" 等 {len(result.uncommitted)} 个" if len(result.uncommitted) > 5 else "")
                require = bool((host.policy.get("close") or {}).get("require_committed"))
                allow = (getattr(args, "allow_uncommitted", None) or "").strip()
                if require and not allow:
                    problems.append(f"[ERROR] I15: 本任务归属改动尚未提交（{sample}）；关闭记录的 git_heads 将不含这些改动。"
                                    "先在各仓本地提交再关闭，或用 --allow-uncommitted \"<原因>\" 显式放行")
                else:
                    print(f"[WARN] COMMIT: 本任务归属改动尚未提交（{sample}）；关闭记录的 git_heads 不含这些改动")
            for path in result.committed_outside[:5]:
                print(f"[WARN] SCOPE: 开工后提交的 {path} 不在本任务写集内（多为并发工作；属本任务则补写集）")
    for gate in ledger.epic.get("extra_gates") or []:
        if not [v for v in ledger.collection("V") if v.get("gate") == gate.get("name") and v.get("status", "valid") == "valid"]:
            problems.append(f"[ERROR] I12: Epic 门禁 {gate.get('name')} 缺少证据")
    for h_item in handoff.accepted_handoffs_for_task(host, ledger.epic_id, task["id"], ledger=ledger):
        h_obl = ledger.find(h_item.get("obligation") or "", "O")
        if h_obl is not None and obligation_status(ledger, h_obl) in {"waived", "superseded", "transferred"}:
            continue
        matching_h_evs = [
            v for v in ledger.collection("V")
            if v.get("status", "valid") == "valid"
            and v.get("scope") == "full"
            and h_item["ref"] in (v.get("handoffs") or [])
        ]
        has_h_ev = False
        for hv in matching_h_evs:
            h_loc = str(hv.get("locator") or "")
            h_lstate = locator_state(host, h_loc)
            if h_lstate in {"ok", "external", "unavailable"}:
                has_h_ev = True
            elif h_lstate == "missing":
                problems.append(f"[UNKNOWN] I14: 复检交接项 {h_item['ref']} 的全量证据 {h_loc} 不存在")
            elif h_lstate in {"machine_local", "cache_forbidden"}:
                problems.append(f"[ERROR] I14: 复检交接项 {h_item['ref']} 的全量证据 {h_loc} 使用了非法路径（{h_lstate}）")
        if not has_h_ev:
            problems.append(
                f"[ERROR] H2: 本任务承接的复检交接项 {h_item['ref']} 缺少显式列名的有效全量证据"
                f"（运行 dlm evidence {ledger.epic_id} --obligations {h_item['obligation']} --handoffs {h_item['ref']} --scope full --locator ...）"
            )
    expected = render.checklist(ledger, task, attributed_paths=attr_paths)
    lines = _review_lines(args)
    missing = [k for k in expected if blank(lines.get(k)) or len(lines.get(k, "").strip()) < 4]
    if missing:
        auto_pres_ids = {o["id"]: why for o, why in order.auto_preserved_obligations(ledger, task, attributed_paths=attr_paths)}
        auto_hint = [f"{k}（防退化守卫：{auto_pres_ids[k]}）" for k in missing if k in auto_pres_ids]
        hint_suffix = f"；含写集重叠自动守卫项 {', '.join(auto_hint)}" if auto_hint else ""
        problems.append(f"[ERROR] K4: 复盘缺少逐条判断 {missing}{hint_suffix}（dlm close ... --print-checklist 获取清单）")
    if problems:
        emit(problems)
        raise DlmError(f"{ledger.epic_id}/{task['id']} 不能关闭（{len(problems)} 项）")
    if args.dry_run:
        emit(f"[DRY-RUN] {task['id']} 满足关闭的机械条件")
        return 0
    with dlm_lock(host, f"epic_{ledger.epic_id}"):
        task["status"] = "done"
        task.pop("baseline", None)
        rev_list = task.setdefault("reviews", [])
        if not rev_list and task.get("review"):
            rev_list.append(dict(task["review"]))
        close_heads = scope.collect_git_heads(host, (boundary.get("write") or []) + (boundary.get("generated") or []))
        rev_entry: dict[str, Any] = {
            "round": len(rev_list) + 1,
            "date": today(),
            "ts": now(),
            "lines": {k: lines[k] for k in expected},
        }
        if result is not None and result.known and result.in_scope_attributed:
            rev_entry["attributed_paths"] = list(result.in_scope_attributed)
        if result is not None and result.known and result.uncommitted:
            rev_entry["uncommitted_paths"] = list(result.uncommitted)
            if (getattr(args, "allow_uncommitted", None) or "").strip():
                rev_entry["uncommitted_reason"] = args.allow_uncommitted.strip()
        if close_heads:
            rev_entry["git_heads"] = close_heads
        rev_list.append(rev_entry)
        task["review"] = rev_entry
        ledger.log("close", f"{task['id']} 第 {rev_entry['round']} 轮完成；复盘 {len(expected)} 条")
        ledger.save()
        scope.clear_baseline(host, ledger.epic_id, task["id"])
        render.write_views(ledger)
        render.write_backlog(host)
    emit(f"[OK] {ledger.epic_id}/{task['id']} 已关闭（必要条件满足，不代替语义判断）")
    sweep_lines = handoff.tail_sweep_notice(host, ledger)
    if sweep_lines:
        emit(sweep_lines)
    if result is not None and result.known and result.attributed:
        try:
            import dlm_kb
            candidates = dlm_kb.sediment_candidates(host, result.attributed)
            if candidates:
                emit(["知识候选（按复用价值判断是否回写，非门禁）："] + [f"  {c}" for c in candidates[:15]])
        except Exception:  # noqa: BLE001
            pass
    return 0


# ---------------------------------------------------------------- views
def cmd_paths(host: Host, args: argparse.Namespace) -> int:
    info = host.paths_dict()
    if args.json:
        emit(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        for key in ("root", "knowledge_dir", "tasks_dir", "cache_dir", "policy_path", "locale"):
            emit(f"{key}: {info[key] if info[key] is not None else '—'}")
    return 0


def cmd_brief(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)
    if getattr(args, "json", False):
        emit(json.dumps(render.brief_dict(ledger, task), ensure_ascii=False, indent=2))
    else:
        emit(render.render_brief(ledger, task))
    return 0


def cmd_next(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    sched = order.next_schedule(ledger)
    if getattr(args, "json", False):
        emit(json.dumps(sched, ensure_ascii=False, indent=2))
        return 0
    rec = sched["recommended"]
    if rec is None and not sched["waiting"]:
        emit(f"{ledger.epic_id}: 全部子任务均已终结（done/dropped）")
        return 0
    if sched["active"]:
        cur = sched["active"][0]
        emit(f"当前活跃子任务：{cur['id']} [W{cur['wave']}] {cur['title']}")
    elif rec is not None:
        emit(f"下一就绪子任务：{rec['id']} [W{rec['wave']}] {rec['title']}（运行 dlm task start {ledger.epic_id} {rec['id']} --json）")
    else:
        emit(f"{ledger.epic_id}: 当前无就绪子任务（存在未满足前置）")
    if len(sched["ready"]) > (0 if sched["active"] else 1):
        others = sched["ready"] if sched["active"] else sched["ready"][1:]
        emit("后续已就绪队列：" + ", ".join(f"{r['id']}[W{r['wave']}]" for r in others))
    for w in sched["waiting"]:
        emit(f"  等待前置 {w['id']}[W{w['wave']}]：{'; '.join(w['waiting_on'])}")
    return 0


def cmd_status(host: Host, args: argparse.Namespace) -> int:
    targets = [find_epic_dir(host, e) for e in args.epic] if args.epic else [
        d for d in epic_dirs(host) if (d / LEDGER).is_file()
    ]
    items = [render.epic_status_dict(Ledger.load(host, d)) for d in targets]
    ho_summaries = handoff.handoff_status_summary_list(host)
    if args.json:
        payload: dict[str, Any] = {"epics": items}
        if ho_summaries:
            payload["handoffs"] = ho_summaries
        emit(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not items and not ho_summaries:
        emit("当前无持久化 Epic（ledger.json）")
        return 0
    by_target_blocking: dict[str, int] = {}
    for hs in ho_summaries:
        for b in hs["blocking_unresolved"]:
            if b.get("target_epic"):
                by_target_blocking[b["target_epic"]] = by_target_blocking.get(b["target_epic"], 0) + 1
    for item in items:
        prog = item["progress"]
        ho_cnt = by_target_blocking.get(item["id"], 0)
        ho_tag = f" [待收口 _handoffs: {ho_cnt} 项阻断]" if ho_cnt else ""
        emit(f"{item['id']} [{item['status']}] {prog['done']}/{prog['total']} — {item['title']}{ho_tag}")
        for t in item["tasks"]:
            cp = t.get("checkpoint") or {}
            cp_note = f" (checkpoint={cp['verdict']})" if cp.get("verdict") else ""
            emit(f"  - {t['id']} [{t['status']}] {t['title']}{cp_note}")
    if ho_summaries and not args.epic:
        emit("=== 跨任务复检交接 (_handoffs) ===")
        for hs in ho_summaries:
            c = hs["counts"]
            emit(
                f"{hs['id']} — {hs['title']}（未闭环阻断 {hs['blocking_unresolved_count']} 项："
                f"open={c.get('open', 0)}, in_progress={c.get('in_progress', 0)}, "
                f"verified={c.get('verified', 0)}, deferred={c.get('deferred', 0)}, dismissed={c.get('dismissed', 0)}）"
            )
            for ob in hs["unassigned_or_post_done_blocking"]:
                wait_s = f" [WAIT: {'; '.join(ob['waiting_on'])}]" if not ob["ready"] else " [READY]"
                emit(
                    f"  ! 全局跟踪阻断项 {ob['ref']} [{ob['severity']}] (源 {ob['source_epic'] or '—'} → 目标 {ob['target_epic'] or '未分配'}){wait_s}：{ob['title']}"
                )
    return 0


def cmd_render(host: Host, args: argparse.Namespace) -> int:
    targets = [d for d in epic_dirs(host) if (d / LEDGER).is_file()] if args.all else [find_epic_dir(host, e) for e in args.epic]
    for directory in targets:
        ledger = Ledger.load(host, directory)
        updates = render.write_views(ledger, args.dry_run)
        for rel_name, changed in updates.items():
            emit(f"{'[UPDATE]' if changed else '[OK]'} {host.rel(directory / rel_name)}")
    if render.write_backlog(host, args.dry_run):
        emit("[UPDATE] backlog")
    if args.all:
        for h_dir in handoff.handoff_dirs(host):
            if (h_dir / handoff.HANDOFF_JSON).is_file():
                ho = handoff.Handoff.load(host, h_dir)
                changed_h = handoff.write_handoff_readme(host, ho, dry_run=args.dry_run)
                emit(f"{'[UPDATE]' if changed_h else '[OK]'} {host.rel(h_dir / handoff.HANDOFF_README)}")
    return 0


def cmd_check(host: Host, args: argparse.Namespace) -> int:
    if args.epic:
        targets = [find_epic_dir(host, e) for e in args.epic]
    else:
        targets = [d for d in epic_dirs(host) if (d / LEDGER).is_file()]
    blocking = 0
    for directory in targets:
        ledger = Ledger.load(host, directory)
        report = check_ledger(ledger)
        ledger_signals(ledger, report)
        for view_path in render.generated_view_paths(ledger):
            rel_view = view_path.relative_to(directory).as_posix()
            state = render.verify_generated(view_path)
            if state is False:
                report.error("I13", f"{ledger.epic_id}: {rel_view} 被手改（人类阅读生成视图）；请通过 dlm 修改 ledger.json 后运行 dlm render")
            elif state is None:
                report.warn("I13", f"{ledger.epic_id}: {rel_view} 缺失或非生成视图；运行 dlm render")
        print_report(report)
        blocking += len(report.blocking)
        emit(f"{ledger.epic_id}: {'OK' if not report.blocking else f'{len(report.blocking)} 项阻断'}")
    if not args.epic:
        ho_report, ho_list = handoff.check_all_handoffs(host)
        if ho_list:
            print_report(ho_report)
            blocking += len(ho_report.blocking)
            emit(
                f"_handoffs ({len(ho_list)} 包): {'OK' if not ho_report.blocking else f'{len(ho_report.blocking)} 项阻断'}"
            )
    if not args.epic and len(targets) >= 3:
        from dlm_signals import host_web_report
        web = Report()
        host_web_report(host, [Ledger.load(host, d) for d in targets], web)
        print_report(web)
    if not targets and not (not args.epic and handoff.handoff_dirs(host)):
        emit("没有 v2 Epic（ledger.json）；历史记录用 dlm legacy check")
    return 1 if blocking else 0


def cmd_scope(host: Host, args: argparse.Namespace) -> int:
    ledger = Ledger.load(host, args.epic)
    task = ledger.task(args.task)
    result = scope.attribute_for_task(ledger, task, args.changed, args.foreign)
    if getattr(args, "json", False):
        emit(json.dumps(result.to_dict(host), ensure_ascii=False, indent=2))
    else:
        emit(scope.describe(result, limit=200))
        for name in result.gates:
            command = scope.gate_command(host, name)
            if command:
                emit(f"  门禁 {name} 命令：{command}")
    return 0 if result.known and not result.conflicts else 1


def cmd_plan_check(host: Host, args: argparse.Namespace) -> int:
    if args.draft:
        data = json.loads(Path(args.draft).read_text(encoding="utf-8-sig"))
        report = draft_report(data, host.policy, host.triggers)
    else:
        if not args.epic:
            raise DlmUsageError("需要 Epic 或 --draft")
        ledger = Ledger.load(host, args.epic)
        report = check_ledger(ledger)
        ledger_signals(ledger, report)
        for o in ledger.collection("O"):
            if o.get("coverage") == "full":
                population = ledger.find(o.get("population") or "", "N")
                if population is not None and not population.get("sources") and not population.get("items"):
                    report.error("D7", f"{ledger.epic_id}/{o['id']}: 全集 {population['id']} 尚无机械来源")
    print_report(report)
    signals = [f for f in report.findings if f.code == "SIGNAL"]
    emit(f"阻断 {len(report.blocking)}，粒度信号 {len(signals)}（信号需与 Epic 候选一起交用户判断）")
    return 1 if report.blocking else 0


# ---------------------------------------------------------------- inventory
def cmd_inv(host: Host, args: argparse.Namespace) -> int:
    action = args.inv_action
    if action == "new":
        # Only findings introduced by this inventory block the write; pre-existing ones are reported by check.
        args._before = ({str(f) for f in check_ledger(Ledger.load(host, args.epic)).blocking}
                        if args.epic else set())
        store = inventory.create(host, args.name, args.reference, args.target, args.epic, split_list(args.items),
                                 args.sample_quote, args.sample_decision)
        _save_store(store, args)
        emit(f"[OK] 盘点 {store.label} 已创建")
        return 0
    store = inventory.open_store(host, args.name, args.epic)
    before = {str(f) for f in check_ledger(store.ledger).blocking} if store.ledger is not None else set()
    args._before = before
    if action == "source":
        total, added, merged = inventory.add_source(host, store, args.side, args.kind, args.spec, args.within, args.key)
        _save_store(store, args)
        emit(f"[OK] 来源枚举 {total} 项：新增 {added}，两侧合并 {merged}")
    elif action == "add":
        added, _ = inventory.add_keys(store, args.side, split_list(args.key_value), manual=True, source_index=None,
                                      reason=args.reason)
        _save_store(store, args)
        emit(f"[OK] 手工补充 {added} 项（已标记，复审重点）")
    elif action == "diff":
        counts = inventory.diff(store)
        _save_store(store, args)
        emit(f"[OK] 两侧都有 {counts['both']}，目标缺失 {counts['ref']}（gap），目标多出 {counts['target']}（记录）")
    elif action == "mark":
        items = store.resolve_ids(split_list(args.ids)) if args.ids else []
        if args.filter:
            pattern = re.compile(args.filter)
            items += [i for i in store.items if pattern.search(i["key"]) and i not in items]
        if not items:
            raise DlmError("没有匹配的条目")
        inventory.mark(store, items, args.status, args.evidence, args.reason, args.decision)
        _save_store(store, args)
        emit(f"[OK] {len(items)} 个条目 → {args.status}：{', '.join(i['id'] for i in items[:20])}{' …' if len(items) > 20 else ''}")
    elif action == "report":
        lines, closed = inventory.report_lines(store, limit=args.limit)
        emit(lines)
        if args.gate and not closed:
            return 1
    elif action == "export-lease":
        summary = inventory.export_lease(
            host,
            store,
            work_items_path=args.work_items,
            runtime_path=args.runtime,
            no_runtime=args.no_runtime,
            claims_dir=args.claims_dir,
            task_id=args.task,
            sop_ref=args.sop_ref,
            priority_order=split_list(args.priority_order),
            priority_rules=args.priority_rule,
            default_priority=args.default_priority,
            remarks=args.remark,
            remarks_json=args.remarks_json,
            include_na=args.include_na,
            reset_state=args.reset_state,
            dry_run=args.dry_run,
        )
        _save_store(store, args)
        msg = f"[OK] {store.label} → {summary['work_items_path']}（导出 {summary['exported_count']} 项"
        if summary["runtime_path"]:
            msg += f"，runtime: {summary['runtime_path']}"
        msg += "）"
        emit(msg)
    elif action == "sync-lease":
        summary = inventory.sync_lease(
            host,
            store,
            work_items_path=args.work_items,
            runtime_path=args.runtime,
            evidence=args.evidence,
            blocked_status=args.blocked_status,
            require_zero_active=(args.require_zero_active or args.gate),
            task_id=args.task,
            obligations=split_list(args.obligations),
        )
        _save_store(store, args)
        lines, closed = inventory.report_lines(store, limit=args.limit)
        emit(
            f"[OK] {store.label} ← {summary['work_items_path']}（pass={summary['pass_count']} / "
            f"{args.blocked_status}={summary['blocked_count']} / pending={summary['pending_count']} / "
            f"active={summary['active_count']}"
            + (f" / 证据 {summary['evidence_id']}" if summary["evidence_id"] else "")
            + "）"
        )
        emit(lines)
        if args.gate and not closed:
            return 1
    return 0


def _save_store(store: inventory.Store, args: argparse.Namespace) -> None:
    if args.dry_run:
        emit("[DRY-RUN] 未写入")
        return
    if store.ledger is not None:
        before = getattr(args, "_before", set())
        introduced = [f for f in check_ledger(store.ledger).blocking if str(f) not in before]
        if introduced:
            print_report_list(introduced)
            raise DlmError(f"盘点修改会引入 {len(introduced)} 项规则违例，未写入")
        store.ledger.save()
        render.write_readme(store.ledger)
    else:
        store.save()


# ---------------------------------------------------------------- kb / legacy / adopt
def cmd_kb(host: Host, args: argparse.Namespace) -> int:
    import dlm_kb
    return dlm_kb.run(host, args)


def cmd_legacy(host: Host, args: argparse.Namespace) -> int:
    import dlm_kb
    return dlm_kb.legacy_check(host, args.path, strict=args.strict)


def cmd_adopt(host: Host, args: argparse.Namespace) -> int:
    import dlm_adopt
    return dlm_adopt.adopt(host, args)


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dlm", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="校验并预览，不写入")
    sub = parser.add_subparsers(dest="command", required=True)

    def boundary_opts(p: argparse.ArgumentParser, full: bool = True) -> None:
        p.add_argument("--write", action="append", help="可写路径或 glob（目录用 dir/**）")
        p.add_argument("--generated", action="append", help="生成物路径")
        if full:
            p.add_argument("--read-only", dest="read_only", action="append")
            p.add_argument("--forbidden", action="append")

    epic = sub.add_parser("epic", help="Epic 创建、关系、边界、状态与关闭").add_subparsers(dest="epic_action", required=True)
    p = epic.add_parser("create", help="创建 Epic（需已确认的原则与原话）")
    p.add_argument("title")
    p.add_argument("--outcome", required=True, help="一个可观察、可独立验收的成果")
    p.add_argument("--acceptance", action="append", help="Epic 级验收（owner=epic 的义务），可重复")
    p.add_argument("--principle", action="append", help="已获用户确认的原则，可重复")
    p.add_argument("--confirmation", help="用户确认原话")
    p.add_argument("--session", help="确认所在会话/日期")
    p.add_argument("--relation", action="append", help="verifies:Exxx 或 artifact:Exxx/Ay")
    p.add_argument("--domain", action="append")
    p.add_argument("--id", help="指定 Epic 编号（如 E070），默认取现有最大编号加一")
    p.add_argument("--slug")
    p.add_argument("--background")
    p.add_argument("--design")
    p.add_argument("--scope")
    p.add_argument("--route", action="append",
                   help="路线卡回答 Qn=文本（Q1..Q7，可重复；见 dlm-task/references/route-card.md）")
    boundary_opts(p)
    p.set_defaults(func=cmd_epic_create)
    p = epic.add_parser("route", help="补充或更新路线卡回答（重新规划时重做 Q6）")
    p.add_argument("epic")
    p.add_argument("--route", action="append", required=True, help="Qn=文本，可重复")
    p.add_argument("--decision", help="影响目标、取舍或验收时关联的用户决议 D#")
    p.add_argument("--note")
    p.set_defaults(func=cmd_epic_route)
    p = epic.add_parser("edit", help="更新 Epic 标题、背景、共享设计或范围（修改成果须用户决议）")
    p.add_argument("epic")
    for name in ("title", "outcome", "background", "design", "scope", "decision"):
        p.add_argument(f"--{name}", dest=name.replace("-", "_"))
    p.add_argument("--domain", action="append")
    p.set_defaults(func=cmd_epic_edit)
    p = epic.add_parser("relate", help="登记 verifies 或具名产物关系")
    p.add_argument("epic")
    p.add_argument("--verifies")
    p.add_argument("--artifact")
    p.add_argument("--note")
    p.set_defaults(func=cmd_epic_relate)
    p = epic.add_parser("boundary", help="修改 Epic 写集（扩大须用户决议）")
    p.add_argument("epic")
    for name in ("add-write", "add-generated", "add-read-only", "add-forbidden", "remove"):
        p.add_argument(f"--{name}", dest=name.replace("-", "_"), action="append")
    p.add_argument("--decision")
    p.set_defaults(func=cmd_epic_boundary)
    p = epic.add_parser("gate", help="新增 Epic 级门禁（须用户决议）")
    p.add_argument("epic")
    p.add_argument("--name", required=True)
    p.add_argument("--command")
    p.add_argument("--decision", required=True)
    p.set_defaults(func=cmd_epic_gate)
    p = epic.add_parser("status", help="暂停/恢复 Epic")
    p.add_argument("epic")
    p.add_argument("--set", choices=("active", "paused"), required=True)
    p.add_argument("--note")
    p.set_defaults(func=cmd_epic_status)
    p = epic.add_parser("close", help="关闭 Epic（全部义务终结）")
    p.add_argument("epic")
    p.set_defaults(func=cmd_epic_close)

    task = sub.add_parser("task", help="子任务创建、编辑、开工与阻塞").add_subparsers(dest="task_action", required=True)
    p = task.add_parser("create", help="创建子任务")
    p.add_argument("epic")
    p.add_argument("title")
    p.add_argument("--depth", choices=DEPTHS, required=True)
    p.add_argument("--depth-reason", dest="depth_reason", required=True)
    p.add_argument("--kind", choices=("deliver", "investigation"), default="deliver")
    p.add_argument("--question")
    p.add_argument("--stop")
    p.add_argument("--priority", default="P1")
    p.add_argument("--owns", action="append", help="已有义务编号")
    p.add_argument("--oblige", action="append", help="新建并承担的义务（可观察结果），可重复")
    p.add_argument("--coverage", choices=COVERAGE, default="single")
    p.add_argument("--population", help="coverage=full 时的全集 N#")
    p.add_argument("--origin", help="义务来源决议 D#")
    p.add_argument("--derives", help="派生自的既有义务 O#（义务需要 origin 或 derives）")
    p.add_argument("--sample-decision", dest="sample_decision")
    p.add_argument("--needs", action="append", help="前置产物 A#[:state] 或 Exxx/A#[:state]")
    p.add_argument("--source", action="append", help="必读来源 path[#heading]::intent")
    p.add_argument("--design", help="方案承接与实施设计正文（存入 ledger.json）")
    p.add_argument("--entrypoint", action="append", help="关键路径与入口（可重复，存入 ledger.json）")
    p.add_argument("--notes", help="执行补充与交付说明（存入 ledger.json）")
    p.add_argument("--owner-role", dest="owner_role", help="数据/状态唯一所有者与消费方职责")
    p.add_argument("--forbidden-sink", dest="forbidden_sink", help="明确禁止下沉或跨层复制的内容")
    p.add_argument("--coupling-decision", dest="coupling_decision", help="跨层混写时引用的专项用户决议 D#")
    p.add_argument("--produces", action="append", help="本子任务产出的具名产物 A#（可重复，自动触发未开工拓扑顺排）")
    p.add_argument("--before", action="append", help="插入到指定未开工子任务 S### 之前并自动前置顺移重排")
    p.add_argument("--after", action="append", help="显式声明须排在指定子任务 S### 之后")
    p.add_argument("--no-auto-reorder", dest="no_auto_reorder", action="store_true", help="跳过默认的未开工前置顺移重排")
    p.add_argument("--slug")
    boundary_opts(p, full=False)
    p.set_defaults(func=cmd_task_create)
    p = task.add_parser("edit", help="编辑子任务字段、设计、关键入口、职责契约、前置、写集与来源")
    p.add_argument("epic")
    p.add_argument("task")
    for name in ("title", "priority", "depth-reason", "question", "stop", "design", "notes",
                 "owner-role", "forbidden-sink", "coupling-decision"):
        p.add_argument(f"--{name}", dest=name.replace("-", "_"))
    p.add_argument("--depth", choices=DEPTHS)
    for name in ("add-entrypoint", "remove-entrypoint", "add-need", "remove-need",
                 "produces", "before", "add-after", "remove-after",
                 "add-write", "add-generated", "remove-scope", "add-source", "remove-source"):
        p.add_argument(f"--{name}", dest=name.replace("-", "_"), action="append")
    p.add_argument("--no-auto-reorder", dest="no_auto_reorder", action="store_true")
    p.set_defaults(func=cmd_task_edit)
    p = task.add_parser("topo-sort", help="对所有未开工子任务执行前置顺移拓扑重排并同步编号引用")
    p.add_argument("epic")
    p.set_defaults(func=cmd_task_topo_sort)
    p = task.add_parser("start", help="核对前置产物、单活跃锁与拓扑序并开工，输出简报")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--json", action="store_true", help="以结构化 JSON 输出任务简报")
    p.add_argument("--allow-out-of-order", dest="allow_out_of_order", help="存在已就绪前序任务时显式说明跳序原因并留痕")
    p.add_argument("--allow-parallel", dest="allow_parallel", help="独立多代理并行工作树时显式说明多活跃任务原因")
    p.set_defaults(func=cmd_task_start)
    p = task.add_parser("drop", help="按用户决议停止任务（其义务须先被替代、豁免或转交）")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--decision", required=True)
    p.add_argument("--reason")
    p.set_defaults(func=cmd_task_drop)
    p = task.add_parser("block", help="标记阻塞并写明所缺产物")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--on", required=True)
    p.set_defaults(func=cmd_task_block)

    p = sub.add_parser("decide", help="记录决议（用户决议须含原话）")
    p.add_argument("epic")
    p.add_argument("--source", choices=("user", "executor"), required=True)
    p.add_argument("--kind", choices=DECISION_KINDS, required=True)
    p.add_argument("--quote")
    p.add_argument("--summary")
    p.add_argument("--session")
    p.add_argument("--supersedes", action="append")
    p.add_argument("--affects", action="append")
    p.add_argument("--basis", action="append")
    p.set_defaults(func=cmd_decide)

    p = sub.add_parser("principle", help="增改删 Epic 原则（须用户决议）")
    p.add_argument("epic")
    p.add_argument("--text")
    p.add_argument("--edit")
    p.add_argument("--remove")
    p.add_argument("--decision", required=True)
    p.set_defaults(func=cmd_principle)

    p = sub.add_parser("oblige", help="登记义务（用户可观察结果）")
    p.add_argument("epic")
    p.add_argument("text")
    p.add_argument("--owner", required=True, help="S### 或 epic")
    p.add_argument("--coverage", choices=COVERAGE, default="single")
    p.add_argument("--population")
    p.add_argument("--origin")
    p.add_argument("--derives")
    p.add_argument("--sample-decision", dest="sample_decision")
    p.add_argument("--preservers", action="append")
    p.set_defaults(func=cmd_oblige)

    p = sub.add_parser("obligation", help="编辑义务（改写或降低覆盖须用户决议）")
    p.add_argument("epic")
    p.add_argument("obligation")
    for name in ("text", "owner", "population", "origin", "derives", "sample-decision", "decision"):
        p.add_argument(f"--{name}", dest=name.replace("-", "_"))
    p.add_argument("--coverage", choices=COVERAGE)
    p.add_argument("--add-preserver", dest="add_preserver", action="append")
    p.add_argument("--remove-preserver", dest="remove_preserver", action="append")
    p.set_defaults(func=cmd_obligation_edit)

    p = sub.add_parser("artifact", help="登记或更新产物（设置 --producer 时默认触发未开工拓扑顺排）")
    p.add_argument("epic")
    p.add_argument("--set", help="更新已有 A#")
    p.add_argument("--text")
    p.add_argument("--producer")
    p.add_argument("--state", choices=ARTIFACT_STATES)
    p.add_argument("--locator")
    p.add_argument("--version")
    p.add_argument("--no-auto-reorder", dest="no_auto_reorder", action="store_true")
    p.set_defaults(func=cmd_artifact)

    p = sub.add_parser("hypo", help="登记或判定假设")
    p.add_argument("epic")
    p.add_argument("--claim")
    p.add_argument("--set")
    p.add_argument("--status", choices=HYPOTHESIS_STATUS)
    p.add_argument("--evidence")
    p.set_defaults(func=cmd_hypo)

    p = sub.add_parser("limit", help="登记限制（产品边界 / 实现预算 / 资源事实）")
    p.add_argument("epic")
    p.add_argument("what")
    p.add_argument("--kind", choices=LIMIT_KINDS, required=True)
    p.add_argument("--basis")
    p.add_argument("--on-exceed", dest="on_exceed", choices=ON_EXCEED, required=True)
    p.add_argument("--dir-budget-mib", dest="dir_budget_mib", type=float,
                   help="Epic 任务目录体积预算（MiB，仅 product；路线体检在预算内不报目录增长）")
    p.set_defaults(func=cmd_limit)

    p = sub.add_parser("evidence", help="登记证据（必须列出覆盖的义务/条目/门禁/复检交接项）")
    p.add_argument("epic")
    p.add_argument("--obligations", action="append")
    p.add_argument("--items", action="append")
    p.add_argument("--handoffs", action="append", help="显式列出的复检交接条目 X###/F#（防搭便车核销）")
    p.add_argument("--item-status", dest="item_status", choices=ITEM_STATUS)
    p.add_argument("--scope", choices=EVIDENCE_SCOPES, required=True)
    p.add_argument("--locator", required=True)
    p.add_argument("--method")
    p.add_argument("--answers", help="本次验证回答的问题")
    p.add_argument("--duration", help="验证耗时（如 12m），用于暴露重复全量验证的成本")
    p.add_argument("--gate")
    p.add_argument("--task")
    p.set_defaults(func=cmd_evidence)

    p = sub.add_parser("transfer", help="把未完成义务转交给具名未完成任务")
    p.add_argument("epic")
    p.add_argument("obligation")
    p.add_argument("--to", required=True)
    p.add_argument("--entry", required=True, help="接手的进入条件")
    p.set_defaults(func=cmd_transfer)
    p = sub.add_parser("accept", help="接手被转交的义务")
    p.add_argument("epic")
    p.add_argument("obligation")
    p.set_defaults(func=cmd_accept_transfer)
    for name, status in (("waive", "waived"), ("supersede", "superseded")):
        p = sub.add_parser(name, help=f"{status}（须用户决议）")
        p.add_argument("epic")
        p.add_argument("obligation")
        p.add_argument("--decision", required=True)
        p.add_argument("--text")
        p.add_argument("--owner")
        p.set_defaults(func=lambda h, a, s=status: cmd_resolve(h, a, s))

    p = sub.add_parser("reopen", help="按五类原因重开，后果确定")
    p.add_argument("epic")
    p.add_argument("obligation")
    p.add_argument("--cause", choices=REOPEN_CAUSES, required=True)
    p.add_argument("--by")
    p.add_argument("--evidence", action="append")
    p.add_argument("--items", action="append")
    p.add_argument("--decision")
    p.add_argument("--text")
    p.add_argument("--owner")
    p.add_argument("--note")
    p.set_defaults(func=cmd_reopen)

    p = sub.add_parser("justify", help="触及公共层的职责说明（字段由宿主 policy 定义）")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--layer", required=True)
    p.add_argument("--field", action="append", help="name=value")
    p.add_argument("--decision", required=True)
    p.set_defaults(func=cmd_justify)

    p = sub.add_parser("checkpoint", help="每轮收尾核对（存在越界冲突时硬拒绝 aligned）")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--verdict", choices=("aligned", "deviated", "pending"), required=True)
    p.add_argument("--note")
    p.add_argument("--changed", nargs="*")
    p.add_argument("--foreign", action="append", help="显式声明确属外部并发修改的路径/glob（留痕豁免）")
    p.set_defaults(func=cmd_checkpoint)

    p = sub.add_parser("close", help="关闭子任务（机械条件 + 逐条复盘）")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--review", help="JSON：{P#/O#: 判断}")
    p.add_argument("--line", action="append", help="ID=判断")
    p.add_argument("--changed", nargs="*")
    p.add_argument("--foreign", action="append", help="显式声明确属外部并发修改的路径/glob（留痕豁免）")
    p.add_argument("--print-checklist", action="store_true")
    p.add_argument("--allow-uncommitted", help="本任务归属改动尚未提交时仍关闭的原因（宿主 close.require_committed 开启时必填）")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("paths", help="输出当前宿主解析后的根路径、知识/任务目录与有效缓存根")
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p.set_defaults(func=cmd_paths)
    p = sub.add_parser("next", help="按拓扑波次计算下一个就绪子任务与阻塞原因（支持 --json）")
    p.add_argument("epic")
    p.add_argument("--json", action="store_true", help="以结构化 JSON 输出")
    p.set_defaults(func=cmd_next)
    p = sub.add_parser("status", help="输出 Epic 与子任务状态概览（支持 --json 供 LLM 直接消费）")
    p.add_argument("epic", nargs="*")
    p.add_argument("--json", action="store_true", help="以结构化 JSON 输出")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("brief", help="从 ledger.json 输出任务简报（支持 --json 供 LLM 直接消费）")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--json", action="store_true", help="以结构化 JSON 输出任务简报")
    p.set_defaults(func=cmd_brief)
    p = sub.add_parser("render", help="从 ledger.json 重新生成人类阅读视图（README.md、tasks/S###.md 与 backlog.md）")
    p.add_argument("epic", nargs="*")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_render)
    p = sub.add_parser("check", help="只读检查 v2 Epic 及生成视图签名")
    p.add_argument("epic", nargs="*")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("scope", help="变更归属、边界冲突与门禁计算")
    p.add_argument("epic")
    p.add_argument("task")
    p.add_argument("--changed", nargs="*")
    p.add_argument("--foreign", action="append", help="显式声明确属外部并发修改的路径/glob（留痕豁免）")
    p.add_argument("--json", action="store_true", help="以结构化 JSON 输出")
    p.set_defaults(func=cmd_scope)
    p = sub.add_parser("plan-check", help="规划检查与粒度信号（--draft 不写盘）")
    p.add_argument("epic", nargs="?")
    p.add_argument("--draft")
    p.set_defaults(func=cmd_plan_check)

    inv = sub.add_parser("inv", help="全集盘点").add_subparsers(dest="inv_action", required=True)
    p = inv.add_parser("new")
    p.add_argument("name")
    p.add_argument("--reference", required=True, help="参照/全集定义")
    p.add_argument("--target", help="对齐模式的目标方")
    p.add_argument("--epic")
    p.add_argument("--items", action="append", help="小集合直接列出")
    p.add_argument("--sample-quote", dest="sample_quote", help="用户同意抽检的原话（独立盘点）")
    p.add_argument("--sample-decision", dest="sample_decision", help="用户抽检决议 D#（Epic 盘点）")
    p = inv.add_parser("source")
    p.add_argument("name")
    p.add_argument("--epic")
    p.add_argument("--side", choices=("ref", "target"), default="ref")
    p.add_argument("--kind", choices=("glob", "grep", "cmd", "list"), required=True)
    p.add_argument("--spec", required=True)
    p.add_argument("--in", dest="within")
    p.add_argument("--key", help="正则，group(1) 作为规范化 key")
    p = inv.add_parser("add")
    p.add_argument("name")
    p.add_argument("key_value", nargs="+")
    p.add_argument("--epic")
    p.add_argument("--side", choices=("ref", "target"), default="ref")
    p.add_argument("--reason", required=True, help="来源为何没有覆盖")
    p = inv.add_parser("diff")
    p.add_argument("name")
    p.add_argument("--epic")
    p = inv.add_parser("mark")
    p.add_argument("name")
    p.add_argument("--epic")
    p.add_argument("--ids", action="append")
    p.add_argument("--filter")
    p.add_argument("--status", choices=ITEM_STATUS, required=True)
    p.add_argument("--evidence")
    p.add_argument("--reason")
    p.add_argument("--decision", help="用户决议 D#（全量义务的参照条目判为 na 时必需）")
    p = inv.add_parser("report")
    p.add_argument("name")
    p.add_argument("--epic")
    p.add_argument("--gate", action="store_true", help="未闭合时返回 1")
    p.add_argument("--limit", type=int, default=40)
    p = inv.add_parser("export-lease", help="将盘点全集一键导出为 dlm-multi-llm-lease 的 work_items.md 与 work_item_runtime.json")
    p.add_argument("name")
    p.add_argument("--epic")
    p.add_argument("--work-items", dest="work_items", help="目标 work_items.md 路径（默认 <epic_dir>/references/work_items.md）")
    p.add_argument("--runtime", help="目标 work_item_runtime.json 路径")
    p.add_argument("--no-runtime", dest="no_runtime", action="store_true", help="仅生成 work_items.md，不生成/更新 work_item_runtime.json")
    p.add_argument("--claims-dir", dest="claims_dir", help="claims 目录（默认 <cache_dir>/work_item_claims/...）")
    p.add_argument("--task", help="关联的并行 worker 子任务编号 S###")
    p.add_argument("--sop-ref", dest="sop_ref", help="统一具体的 SOP / 任务指引路径")
    p.add_argument("--priority-order", dest="priority_order", action="append", help="优先级系列顺序（如 A,B,C）")
    p.add_argument("--priority-rule", dest="priority_rule", action="append", help="按正则分配优先级 TIER=REGEX（可重复）")
    p.add_argument("--default-priority", dest="default_priority", default="—", help="未命中规则时的默认优先级")
    p.add_argument("--remark", action="append", help="为指定模块或编号设置静态备注 KEY=REMARK（可重复，无备注默认留空）")
    p.add_argument("--remarks-json", dest="remarks_json", help="模块备注映射 JSON 文件 {模块: 备注}")
    p.add_argument("--include-na", dest="include_na", action="store_true", help="包含已判为 na 的条目")
    p.add_argument("--reset-state", dest="reset_state", action="store_true", help="忽略已有 work_items.md 中的运行态，按盘点状态重置")
    p = inv.add_parser("sync-lease", help="从 dlm-multi-llm-lease 的 work_items.md 一键回填盘点状态与证据")
    p.add_argument("name")
    p.add_argument("--epic")
    p.add_argument("--work-items", dest="work_items", help="源 work_items.md 路径")
    p.add_argument("--runtime", help="源 work_item_runtime.json 路径")
    p.add_argument("--evidence", help="pass 条目绑定的证据路径（默认指向 work_items.md）")
    p.add_argument("--blocked-status", dest="blocked_status", choices=("blocked", "fail"), default="blocked")
    p.add_argument("--require-zero-active", dest="require_zero_active", action="store_true", help="若仍有活跃 claim 则拒绝同步")
    p.add_argument("--gate", action="store_true", help="要求 0 活跃 claim 且盘点全集完全闭合，否则返回非 0")
    p.add_argument("--task", help="登记证据时关联的收口子任务编号 S###")
    p.add_argument("--obligations", action="append", help="额外关联的义务编号 O#")
    p.add_argument("--limit", type=int, default=40)
    for action_parser in inv.choices.values():
        action_parser.set_defaults(func=cmd_inv)

    kb = sub.add_parser("kb", help="知识库：check / route / scaffold / map / stale / sediment")
    kb.add_argument("kb_action", choices=("check", "route", "scaffold", "map", "stale", "sediment"))
    kb.add_argument("rest", nargs=argparse.REMAINDER)
    kb.set_defaults(func=cmd_kb)

    p = sub.add_parser("legacy", help="历史（v1）任务记录的只读报告")
    p.add_argument("legacy_action", choices=("check",))
    p.add_argument("path")
    p.add_argument("--strict", action="store_true")
    p.set_defaults(func=cmd_legacy)

    p = sub.add_parser("adopt", help="把续接的 v1 Epic 机械导入为 v2 账本")
    p.add_argument("epic")
    p.add_argument("--outcome")
    p.add_argument("--acceptance", action="append")
    p.add_argument("--confirmation", help="原则缺少确认记录时，提供用户确认原话")
    p.add_argument("--resume-quote", help="显式续接已完成历史 Epic 的用户原话；保留既有子任务状态")
    p.set_defaults(func=cmd_adopt)

    handoff.register_parser(sub)
    return parser


_READ_ONLY_TOP_COMMANDS = {"paths", "next", "status", "brief", "check", "scope", "plan-check", "legacy", "handoff"}


def _epic_lock_name_for_args(host: Host, args: argparse.Namespace) -> str | None:
    if getattr(args, "dry_run", False):
        return None
    cmd = getattr(args, "command", None)
    if cmd in _READ_ONLY_TOP_COMMANDS or cmd in {"render", "kb"}:
        return None
    if cmd == "epic" and getattr(args, "epic_action", None) == "create":
        return None
    if cmd == "inv" and getattr(args, "inv_action", None) in {"list", "show", "check", "export-lease"}:
        return None
    if cmd == "close" and getattr(args, "print_checklist", False):
        return None
    raw_epic = getattr(args, "epic", None)
    target_dir: Path | None = None
    if raw_epic:
        try:
            target_dir = find_epic_dir(host, str(raw_epic))
        except (DlmError, DlmUsageError):
            return None
    elif cmd == "inv":
        dirs = [d for d in epic_dirs(host) if (d / LEDGER).is_file()]
        if len(dirs) == 1:
            target_dir = dirs[0]
    if target_dir is None:
        return None
    m = re.match(r"^(E\d{2,})", target_dir.name)
    return f"epic_{m.group(1)}" if m else None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        host = load_host()
        lock_name = _epic_lock_name_for_args(host, args)
        if lock_name:
            with dlm_lock(host, lock_name):
                return int(args.func(host, args) or 0)
        return int(args.func(host, args) or 0)
    except DlmUsageError as exc:
        print(f"[USAGE] {exc}", file=sys.stderr)
        return 2
    except (DlmError, ValueError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
