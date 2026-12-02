#!/usr/bin/env python3
"""Topological ordering, pre-start forward-shift renumbering, single-active scheduling,
and write-overlap non-regression preservers for DLM subtasks.
"""

from __future__ import annotations

import heapq
import re
from pathlib import Path
from typing import Any

import dlm_paths as paths
from dlm_config import DlmError, Host
from dlm_model import Ledger, resolve_external
from dlm_status import artifact_ready, obligation_status

DOC_ONLY_NAMES = {"readme.md", "changelog.md", "history.md", "release_notes.md"}


def _has_execution_history(ledger: Ledger, task: dict[str, Any]) -> bool:
    """True when a task has started, completed, or recorded execution artifacts/checkpoints."""
    tid = task["id"]
    if task.get("adopted"):
        return True
    if task.get("status") in {"active", "done", "dropped"}:
        return True
    if task.get("checkpoint") or task.get("checkpoints") or task.get("review") or task.get("reviews"):
        return True
    if task.get("started_git_heads"):
        return True
    if any(v.get("task") == tid for v in ledger.collection("V")):
        return True
    return False


def is_task_locked(ledger: Ledger, task: dict[str, Any]) -> bool:
    """True when a task has execution history or external/justification ID bindings and its S### ID must not shift."""
    if _has_execution_history(ledger, task):
        return True
    tid = task["id"]
    if task.get("handoff_tail"):
        return True
    if any(j.get("task") == tid for j in ledger.collection("J")):
        return True
    if any(o.get("owner") == tid and o.get("handoffs") for o in ledger.collection("O")):
        return True
    return False


def locked_prefix_index(ledger: Ledger) -> int:
    """Index of the last locked subtask (-1 when no subtask has started yet)."""
    last = -1
    for idx, t in enumerate(ledger.collection("S")):
        if is_task_locked(ledger, t):
            last = idx
    return last


def intra_epic_deps(ledger: Ledger) -> tuple[dict[str, set[str]], dict[tuple[str, str], str]]:
    """Return ``(deps_of_consumer, reason_by_edge)`` for intra-Epic subtask dependencies.

    ``deps_of[consumer]`` contains ``producer`` IDs that must precede ``consumer``.
    """
    tasks = {t["id"]: t for t in ledger.collection("S")}
    artifacts = {a["id"]: a for a in ledger.collection("A")}
    deps_of: dict[str, set[str]] = {tid: set() for tid in tasks}
    reasons: dict[tuple[str, str], str] = {}

    for tid, t in tasks.items():
        for need in t.get("needs") or []:
            art_ref = str(need.get("artifact") or "").strip()
            if "/" in art_ref:
                continue  # Cross-Epic artifact Exxx/Ay
            art = artifacts.get(art_ref)
            prod = art.get("producer") if art else None
            if prod and prod in tasks and prod != tid:
                deps_of[tid].add(prod)
                reasons.setdefault((prod, tid), f"产物 {art_ref}")
        for prev in t.get("after") or []:
            if prev in tasks and prev != tid:
                deps_of[tid].add(prev)
                reasons.setdefault((prev, tid), "显式顺序约束")
    return deps_of, reasons


def find_cycle(ledger: Ledger) -> list[str] | None:
    """Return a cycle path ``['S001', 'S002', 'S001']`` if one exists, else ``None``."""
    deps_of, _ = intra_epic_deps(ledger)
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(deps_of.get(node, ())):
            st = state.get(dep, 0)
            if st == 1:
                idx = stack.index(dep)
                return [*stack[idx:], dep]
            if st == 0:
                cyc = dfs(dep)
                if cyc is not None:
                    return cyc
        stack.pop()
        state[node] = 2
        return None

    for tid in deps_of:
        if state.get(tid, 0) == 0:
            hit = dfs(tid)
            if hit is not None:
                return hit
    return None


def compute_waves(ledger: Ledger) -> dict[str, int]:
    """1-based execution wave for each subtask (1 = no intra-Epic prerequisites)."""
    deps_of, _ = intra_epic_deps(ledger)
    memo: dict[str, int] = {}

    def walk(tid: str, visiting: frozenset[str]) -> int:
        if tid in memo:
            return memo[tid]
        if tid in visiting:
            return 1
        preds = [d for d in deps_of.get(tid, ()) if d in deps_of]
        w = 1 if not preds else 1 + max(walk(p, visiting | {tid}) for p in preds)
        memo[tid] = w
        return w

    return {t["id"]: walk(t["id"], frozenset()) for t in ledger.collection("S")}


def find_order_inversions(ledger: Ledger) -> list[tuple[str, str, str]]:
    """Return ``(consumer_id, reason, producer_id)`` where ``idx(producer) > idx(consumer)``."""
    tasks = ledger.collection("S")
    idx_map = {t["id"]: idx for idx, t in enumerate(tasks)}
    deps_of, reasons = intra_epic_deps(ledger)
    inversions: list[tuple[str, str, str]] = []
    for t in tasks:
        if t.get("adopted"):
            continue
        tid = t["id"]
        for prod in sorted(deps_of.get(tid, ())):
            if idx_map[prod] > idx_map[tid]:
                inversions.append((tid, reasons.get((prod, tid), "前置依赖"), prod))
    return inversions


def _task_id_width(tasks: list[dict[str, Any]]) -> int:
    non_adopted = [
        len(m.group(1))
        for t in tasks
        if not t.get("adopted") and (m := re.fullmatch(r"S(\d+)", t.get("id", "")))
    ]
    if non_adopted:
        return max(non_adopted)
    all_widths = [
        len(m.group(1))
        for t in tasks
        if (m := re.fullmatch(r"S(\d+)", t.get("id", "")))
    ]
    return max(all_widths, default=3)


def _format_task_id(num: int, width: int) -> str:
    return f"S{num:0{width}d}"


def _rename_task_ids(ledger: Ledger, id_map: dict[str, str], host: Host | None = None) -> None:
    """Atomically rewrite all subtask ID references across ``ledger.data`` and cached baselines."""
    if not id_map or all(k == v for k, v in id_map.items()):
        return

    def tr(val: str | None) -> str | None:
        if not val:
            return val
        return id_map.get(val, val)

    for t in ledger.collection("S"):
        old_id = t["id"]
        new_id = id_map.get(old_id, old_id)
        t["id"] = new_id
        if not t.get("adopted"):
            t["file"] = f"tasks/{new_id}.md"
        if t.get("after"):
            t["after"] = [id_map.get(x, x) for x in t["after"]]

    for o in ledger.collection("O"):
        if o.get("owner") in id_map:
            o["owner"] = id_map[o["owner"]]
        if o.get("preservers"):
            o["preservers"] = [id_map.get(p, p) for p in o["preservers"]]
        if isinstance(o.get("transfer"), dict):
            for k in ("from", "to"):
                if o["transfer"].get(k) in id_map:
                    o["transfer"][k] = id_map[o["transfer"][k]]
        for h in o.get("history") or []:
            if isinstance(h, dict):
                for k in ("from", "to"):
                    if h.get(k) in id_map:
                        h[k] = id_map[h[k]]
        for r in o.get("reopens") or []:
            if isinstance(r, dict) and r.get("by") in id_map:
                r["by"] = id_map[r["by"]]

    for a in ledger.collection("A"):
        if a.get("producer") in id_map:
            a["producer"] = id_map[a["producer"]]

    for d in ledger.collection("D"):
        if d.get("affects"):
            d["affects"] = [id_map.get(x, x) for x in d["affects"]]

    for j in ledger.collection("J"):
        if j.get("task") in id_map:
            j["task"] = id_map[j["task"]]

    for v in ledger.collection("V"):
        if v.get("task") in id_map:
            v["task"] = id_map[v["task"]]

    # Rename transient baseline cache files in two phases to avoid swap collisions
    eff_host = host or ledger.host
    if eff_host is not None:
        from dlm_scope import baseline_cache_file
        staged: list[tuple[Path, str]] = []
        for old_id, new_id in id_map.items():
            if old_id == new_id:
                continue
            src = baseline_cache_file(eff_host, ledger.epic_id, old_id)
            if src.is_file():
                tmp = src.with_name(f"__reorder_tmp_{ledger.epic_id}_{new_id}.json")
                src.replace(tmp)
                staged.append((tmp, new_id))
        for tmp, new_id in staged:
            dst = baseline_cache_file(eff_host, ledger.epic_id, new_id)
            tmp.replace(dst)


def auto_reorder_unstarted(
    ledger: Ledger,
    *,
    before_map: dict[str, list[str]] | None = None,
    host: Host | None = None,
) -> list[tuple[str, str]]:
    """Pre-start demand-driven topological forward-shift reordering on the unstarted suffix.

    - Locked prefix tasks (already active/done/dropped or holding evidence/checkpoints) keep their IDs.
    - Unstarted suffix tasks are ordered so every prerequisite is shifted right ahead of its earliest
      dependent consumer, and subsequent unstarted tasks shift forward cleanly (``S001 -> S002 -> ...``).
    - Raises ``DlmError`` if a dependency cycle exists or if ``--before`` targets a locked task.
    """
    tasks = ledger.collection("S")
    if len(tasks) <= 1:
        return []

    cyc = find_cycle(ledger)
    if cyc is not None:
        raise DlmError(f"[ERROR] I6: {ledger.epic_id}: 子任务依赖成环：{' → '.join(cyc)}")

    lock_idx = locked_prefix_index(ledger)
    is_contiguous_locked_prefix = all(
        is_task_locked(ledger, t) for t in tasks[: lock_idx + 1]
    )
    if is_contiguous_locked_prefix:
        locked = tasks[: lock_idx + 1]
        unlocked = list(tasks[lock_idx + 1 :])
    else:
        locked = [t for t in tasks if is_task_locked(ledger, t)]
        unlocked = [t for t in tasks if not is_task_locked(ledger, t)]

    locked_ids = {t["id"] for t in locked}
    unlocked_ids = {t["id"] for t in unlocked}

    # Validate explicit --before targets even when len(unlocked) == 1
    if before_map:
        for mover_id, targets in before_map.items():
            for tgt in targets:
                if tgt in locked_ids:
                    raise DlmError(
                        f"[ERROR] I6: {ledger.epic_id}/{tgt} 已开工或已有历史记录，编号已锁定，"
                        f"不能将 {mover_id} 插入到它前面"
                    )
                t_obj = ledger.find(tgt, "S")
                if t_obj is not None and mover_id != tgt:
                    after_list = t_obj.setdefault("after", [])
                    if mover_id not in after_list:
                        after_list.append(mover_id)

    cyc = find_cycle(ledger)
    if cyc is not None:
        raise DlmError(f"[ERROR] I6: {ledger.epic_id}: 子任务依赖成环：{' → '.join(cyc)}")

    deps_of, _ = intra_epic_deps(ledger)
    trans_ancestors: dict[str, set[str]] = {}

    def all_ancestors(tid: str) -> set[str]:
        if tid in trans_ancestors:
            return trans_ancestors[tid]
        anc: set[str] = set()
        for p in deps_of.get(tid, ()):
            anc.add(p)
            anc.update(all_ancestors(p))
        trans_ancestors[tid] = anc
        return anc

    for t in tasks:
        all_ancestors(t["id"])

    orig_idx_all = {t["id"]: i for i, t in enumerate(tasks)}
    unstarted_locked_inversion = any(
        not _has_execution_history(ledger, lt)
        and any(
            p in unlocked_ids or orig_idx_all[p] > orig_idx_all[lt["id"]]
            for p in trans_ancestors.get(lt["id"], ())
            if p in orig_idx_all
        )
        for lt in locked
    )
    use_contiguous_fast_path = (
        is_contiguous_locked_prefix and not unstarted_locked_inversion
    )

    if use_contiguous_fast_path and len(unlocked) <= 1:
        return []
    if not use_contiguous_fast_path and (
        not before_map and not find_order_inversions(ledger)
    ):
        return []

    orig_pos = {t["id"]: i for i, t in enumerate(unlocked)}

    # Build intra-unlocked graph (including transitive edges bridged through unstarted locked tasks)
    consumers_of: dict[str, set[str]] = {tid: set() for tid in unlocked_ids}
    indegree: dict[str, int] = {tid: 0 for tid in unlocked_ids}
    for tid in unlocked_ids:
        for prod in trans_ancestors.get(tid, ()):
            if prod in unlocked_ids and prod != tid and tid not in consumers_of[prod]:
                consumers_of[prod].add(tid)
                indegree[tid] += 1

    # Demand-driven rank: a prerequisite inherits the earliest slot of any consumer waiting on it,
    # so prerequisites naturally shift right in front of their earliest consumer!
    rank_memo: dict[str, int] = {}

    def demand_rank(tid: str) -> int:
        if tid in rank_memo:
            return rank_memo[tid]
        r = min([orig_pos[tid]] + [demand_rank(c) for c in consumers_of[tid]])
        rank_memo[tid] = r
        return r

    for tid in unlocked_ids:
        demand_rank(tid)

    heap: list[tuple[int, int, str]] = [
        (rank_memo[tid], orig_pos[tid], tid) for tid in unlocked_ids if indegree[tid] == 0
    ]
    heapq.heapify(heap)
    by_id = {t["id"]: t for t in unlocked}
    sorted_unlocked: list[dict[str, Any]] = []

    while heap:
        _r, _p, tid = heapq.heappop(heap)
        sorted_unlocked.append(by_id[tid])
        for cons in sorted(consumers_of[tid], key=lambda c: orig_pos[c]):
            indegree[cons] -= 1
            if indegree[cons] == 0:
                heapq.heappush(heap, (rank_memo[cons], orig_pos[cons], cons))

    if use_contiguous_fast_path:
        if [t["id"] for t in sorted_unlocked] == [t["id"] for t in unlocked]:
            return []

        # Assign contiguous sequential IDs starting right after the last locked task ID
        width = _task_id_width(tasks)
        start_num = 1
        for lt in locked:
            m = re.match(r"^S(\d+)", lt.get("id", ""))
            if m:
                start_num = max(start_num, int(m.group(1)) + 1)

        id_map: dict[str, str] = {}
        changes: list[tuple[str, str]] = []
        cand = start_num
        for t in sorted_unlocked:
            old_id = t["id"]
            while _format_task_id(cand, width) in locked_ids:
                cand += 1
            new_id = _format_task_id(cand, width)
            cand += 1
            id_map[old_id] = new_id
            if old_id != new_id:
                changes.append((old_id, new_id))

        tasks[:] = locked + sorted_unlocked
    else:
        # Interleaved locked/unlocked state (or unstarted locked tail/justified task depending on unlocked task):
        # keep every locked task's ID unchanged and slot sorted_unlocked into monotonic available S### numbers
        # strictly after each unlocked task's locked and unlocked prerequisites.
        width = _task_id_width(tasks)
        orig_task_idx = {t["id"]: i for i, t in enumerate(tasks)}
        locked_num_by_id: dict[str, int] = {}
        locked_sort_num_by_id: dict[str, int] = {}
        for lt in locked:
            m_exact = re.fullmatch(r"S(\d+)", lt.get("id", ""))
            if m_exact:
                num_v = int(m_exact.group(1))
                locked_num_by_id[lt["id"]] = num_v
                locked_sort_num_by_id[lt["id"]] = num_v
            else:
                m_lead = re.match(r"^S(\d+)", lt.get("id", ""))
                locked_sort_num_by_id[lt["id"]] = int(m_lead.group(1)) if m_lead else 0
        locked_nums_set = set(locked_num_by_id.values())

        first_unlocked_idx = next(
            (i for i, t in enumerate(tasks) if t["id"] in unlocked_ids), 0
        )
        floor_num = 1
        for lt in tasks[:first_unlocked_idx]:
            lead_n = locked_sort_num_by_id.get(lt["id"], 0)
            if lead_n > 0:
                floor_num = max(floor_num, lead_n + 1)

        assigned_num: dict[str, int] = {}
        prev_assigned = floor_num - 1
        id_map = {}
        changes = []
        for t in sorted_unlocked:
            old_id = t["id"]
            anc_ids = trans_ancestors.get(old_id, ())
            req_locked = max(
                (locked_sort_num_by_id[p] for p in anc_ids if p in locked_sort_num_by_id),
                default=0,
            )
            req_unlocked = max(
                (assigned_num[p] for p in anc_ids if p in assigned_num),
                default=0,
            )
            cand = max(prev_assigned + 1, req_locked + 1, req_unlocked + 1)
            while cand in locked_nums_set or _format_task_id(cand, width) in locked_ids:
                cand += 1
            assigned_num[old_id] = cand
            prev_assigned = cand
            new_id = _format_task_id(cand, width)
            id_map[old_id] = new_id
            if old_id != new_id:
                changes.append((old_id, new_id))

        # Merge locked and sorted_unlocked cleanly: order by numeric rank (preserving original relative
        # position on ties such as S01 / S01_b adopted tasks), and place any unstarted ID-locked task
        # (such as handoff_tail or J-justified draft/blocked task) after its prerequisites,
        # while never pushing an already-executed/active task behind any later task.
        pool: list[tuple[int, int, str, dict[str, Any]]] = [
            (locked_sort_num_by_id[t["id"]], orig_task_idx[t["id"]], t["id"], t)
            for t in locked
        ] + [
            (assigned_num[t["id"]], len(tasks) + pos_u, t["id"], t)
            for pos_u, t in enumerate(sorted_unlocked)
        ]
        pool.sort(key=lambda item: (item[0], item[1]))

        pool_pos = {orig_id: idx for idx, (_, _, orig_id, _) in enumerate(pool)}
        pool_by_id = {orig_id: obj for _, _, orig_id, obj in pool}
        exec_hist_ids = {
            orig_id
            for orig_id, obj in pool_by_id.items()
            if _has_execution_history(ledger, obj)
        }
        pool_consumers: dict[str, set[str]] = {orig_id: set() for orig_id in pool_pos}
        pool_indeg: dict[str, int] = {orig_id: 0 for orig_id in pool_pos}
        for orig_id in pool_pos:
            for p in deps_of.get(orig_id, ()):
                if p in pool_pos and p != orig_id:
                    if orig_id in exec_hist_ids and pool_pos[p] > pool_pos[orig_id]:
                        continue
                    pool_consumers[p].add(orig_id)
                    pool_indeg[orig_id] += 1
        p_heap = [
            (pool_pos[oid], oid) for oid, deg in pool_indeg.items() if deg == 0
        ]
        heapq.heapify(p_heap)
        merged_all: list[dict[str, Any]] = []
        while p_heap:
            _, oid = heapq.heappop(p_heap)
            merged_all.append(pool_by_id[oid])
            for cons in sorted(pool_consumers[oid], key=lambda c: pool_pos[c]):
                pool_indeg[cons] -= 1
                if pool_indeg[cons] == 0:
                    heapq.heappush(p_heap, (pool_pos[cons], cons))

        if [id_map.get(t["id"], t["id"]) for t in merged_all] == [
            t["id"] for t in tasks
        ] and not changes:
            return []
        tasks[:] = merged_all
    _rename_task_ids(ledger, id_map, host=host)
    max_num = max(
        (int(m.group(1)) for t in tasks if (m := re.fullmatch(r"S(\d+)", t.get("id", "")))),
        default=0,
    )
    ledger.data.setdefault("next_ids", {})["S"] = max_num + 1
    return changes


def task_readiness(ledger: Ledger, task: dict[str, Any]) -> tuple[bool, list[str]]:
    """Return ``(is_ready, missing_reasons)`` for prerequisites (artifacts + explicit ``after``)."""
    missing: list[str] = []
    for need in task.get("needs") or []:
        resolved = resolve_external(ledger.host, need["artifact"], ledger)
        if resolved is None:
            missing.append(f"{need['artifact']}（无法解析）")
        elif not artifact_ready(resolved[1].get("state", ""), need["state"]):
            missing.append(f"{need['artifact']}（{resolved[1].get('state')} < {need['state']}）")
    is_tail = bool(task.get("handoff_tail"))
    for prev_id in task.get("after") or []:
        prev = ledger.find(prev_id, "S")
        if prev is None or prev.get("status") in {"done", "dropped"}:
            continue
        if is_tail and prev.get("status") == "blocked":
            prev_obls = [o for o in ledger.collection("O") if o.get("owner") == prev_id]
            if prev_obls and all(obligation_status(ledger, o) != "open" for o in prev_obls):
                continue
        missing.append(f"前序子任务 {prev_id}（当前 {prev.get('status')}）")
    return len(missing) == 0, missing


def cross_epic_active_overlaps(
    host: Host,
    current_epic_id: str,
    write_globs: list[str],
) -> list[tuple[str, str, str]]:
    """Return ``(other_epic_id, other_task_id, overlap_glob)`` for active subtasks in other Epics
    whose code write/generated globs overlap ``write_globs`` in the shared worktree.
    """
    from dlm_model import LEDGER, epic_dirs
    my_code_globs = [paths.norm(g) for g in (write_globs or []) if not _is_doc_only_glob_or_path(host, g)]
    if not my_code_globs:
        return []
    hits: list[tuple[str, str, str]] = []
    for d in epic_dirs(host):
        if not (d / LEDGER).is_file():
            continue
        m = re.match(r"^(E\d{2,})", d.name)
        if m and m.group(1) == current_epic_id:
            continue
        try:
            other = Ledger.load(host, d)
        except Exception:  # noqa: BLE001
            continue
        if other.epic_id == current_epic_id or other.epic.get("status") != "active":
            continue
        for ot in other.collection("S"):
            if ot.get("status") != "active" or ot.get("adopted") or ot.get("parallel_reason"):
                continue
            ob = ot.get("boundary") or {}
            other_globs = [
                paths.norm(g)
                for g in ((ob.get("write") or []) + (ob.get("generated") or []))
                if not _is_doc_only_glob_or_path(host, g)
            ]
            overlap = next(
                (mg for mg in my_code_globs for og in other_globs if paths.patterns_overlap(mg, og)),
                None,
            )
            if overlap is not None:
                hits.append((other.epic_id, ot["id"], overlap))
    return hits


def next_schedule(ledger: Ledger) -> dict[str, Any]:
    """Compute current active subtask, ordered ready queue, and blocked subtasks."""
    waves = compute_waves(ledger)
    active: list[dict[str, Any]] = []
    ready: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []

    for idx, t in enumerate(ledger.collection("S")):
        st = t.get("status")
        if st in {"done", "dropped"}:
            continue
        entry = {
            "id": t["id"],
            "title": t.get("title", ""),
            "status": st,
            "wave": waves.get(t["id"], 1),
            "index": idx,
        }
        if st == "active":
            active.append(entry)
            continue
        ok, reasons = task_readiness(ledger, t)
        if ok:
            ready.append(entry)
        else:
            entry["waiting_on"] = reasons
            waiting.append(entry)

    recommended = active[0] if active else (ready[0] if ready else None)
    return {
        "epic": ledger.epic_id,
        "recommended": recommended,
        "active": active,
        "ready": ready,
        "waiting": waiting,
    }


def _is_doc_only_glob_or_path(host: Host, pat_or_path: str) -> bool:
    normed = paths.norm(pat_or_path).strip("/")
    if not normed:
        return True
    tasks_rel = paths.norm(host.rel(host.tasks_dir)).rstrip("/")
    cache_rel = paths.norm(host.rel(host.cache_dir)).rstrip("/")
    kb_rel = paths.norm(host.rel(host.knowledge_dir)).rstrip("/")
    for rel_root in (tasks_rel, cache_rel, kb_rel):
        if rel_root and not rel_root.startswith("..") and (normed == rel_root or normed.startswith(rel_root + "/")):
            return True
    base = normed.rsplit("/", 1)[-1].lower()
    if base in DOC_ONLY_NAMES or normed.endswith(".md"):
        return True
    return False


# Public name for sibling skills (e.g. dlm-dispatch-hub) that classify code vs. doc write scopes.
is_doc_only_glob_or_path = _is_doc_only_glob_or_path


def auto_preserved_obligations(
    ledger: Ledger,
    task: dict[str, Any],
    attributed_paths: list[str] | None = None,
) -> list[tuple[dict[str, Any], str]]:
    """Find verified obligations of earlier ``done`` subtasks whose code write scope is touched by ``task``.

    - When ``attributed_paths`` is provided (at ``scope`` / ``close``), only non-doc files actually
      modified by ``task`` trigger the preserver requirement (zero false positives on untouched files).
    - When ``attributed_paths`` is ``None`` (at ``brief``), static write-glob overlap is used as an
      upfront non-regression guardrail warning.
    """
    host = ledger.host
    tid = task["id"]
    explicit_ids = {o["id"] for o in ledger.collection("O") if o.get("owner") == tid or tid in (o.get("preservers") or [])}
    tasks = ledger.collection("S")
    my_writes = [w for w in ((task.get("boundary") or {}).get("write") or []) if not _is_doc_only_glob_or_path(host, w)]
    code_changed = (
        [p for p in attributed_paths if not _is_doc_only_glob_or_path(host, p)]
        if attributed_paths is not None
        else None
    )

    hits: list[tuple[dict[str, Any], str]] = []
    seen: set[str] = set()
    for prev in tasks:
        pid = prev["id"]
        if pid == tid or prev.get("status") != "done" or prev.get("adopted"):
            continue
        prev_writes = [w for w in ((prev.get("boundary") or {}).get("write") or []) if not _is_doc_only_glob_or_path(host, w)]
        if not prev_writes:
            continue
        overlap_example = ""
        if code_changed is not None:
            for p in code_changed:
                if any(paths.matches(p, pw) for pw in prev_writes):
                    overlap_example = p
                    break
        else:
            for mw in my_writes:
                for pw in prev_writes:
                    if paths.patterns_overlap(mw, pw):
                        overlap_example = mw
                        break
                if overlap_example:
                    break
        if not overlap_example:
            continue
        for o in ledger.collection("O"):
            if o.get("owner") == pid and o["id"] not in explicit_ids and o["id"] not in seen:
                if obligation_status(ledger, o) == "verified":
                    seen.add(o["id"])
                    hits.append((o, f"触及前序已完成 {pid} 写集（{overlap_example}）"))
    # Guard already-verified Epic-level acceptance obligations when a subsequent/tail task edits code
    if (code_changed is not None and len(code_changed) > 0) or (code_changed is None and task.get("handoff_tail")):
        for o in ledger.collection("O"):
            if o.get("owner") != "epic" or o["id"] in explicit_ids or o["id"] in seen:
                continue
            if obligation_status(ledger, o) != "verified":
                continue
            if o.get("coverage") == "full":
                pop = ledger.find(o.get("population") or "", "N")
                ev_refs = {
                    ref
                    for item in (pop.get("items") if pop else ()) or ()
                    for ref in (item.get("evidence") or ())
                }
                v_by_id = {v["id"]: v for v in ledger.collection("V")}
                ev_tasks = {
                    v_by_id[r].get("task")
                    for r in ev_refs
                    if r in v_by_id and v_by_id[r].get("status", "valid") == "valid"
                }
                proved_earlier = bool(pop is not None and (not ev_tasks or any(t_ref != tid for t_ref in ev_tasks)))
            else:
                proved_earlier = any(
                    v.get("status", "valid") == "valid"
                    and v.get("scope") in {"full", "sample"}
                    and o["id"] in (v.get("obligations") or [])
                    and v.get("task") != tid
                    for v in ledger.collection("V")
                )
            if proved_earlier:
                seen.add(o["id"])
                hits.append((o, "触及已验真的 Epic 顶层验收义务"))
    return hits
