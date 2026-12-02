#!/usr/bin/env python3
"""Changed-path collection and boundary/gate attribution.

Git (including nested repositories) is the only automatic source; when it is
unavailable the result is *unknown*, never an empty pass. ``--changed`` lets
the executor provide paths explicitly.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import dlm_paths as paths
from dlm_config import Host


@dataclass
class ScopeResult:
    known: bool
    reason: str = ""
    changed: list[str] = field(default_factory=list)
    attributed: list[str] = field(default_factory=list)
    in_scope_attributed: list[str] = field(default_factory=list)
    out_of_task_scope: list[str] = field(default_factory=list)
    conflicts: list[tuple[str, str, str]] = field(default_factory=list)  # path, kind, rule
    unattributed: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)
    gates: dict[str, list[str]] = field(default_factory=dict)
    public: dict[str, list[str]] = field(default_factory=dict)
    # In-scope attributed paths that are still uncommitted (dirty in the worktree) at evaluation time.
    uncommitted: list[str] = field(default_factory=list)
    # Paths committed since the task started that fall outside the task write scope (likely concurrent work).
    committed_outside: list[str] = field(default_factory=list)

    def to_dict(self, host: Host | None = None) -> dict[str, Any]:
        gate_info = {
            name: {
                "triggered_by": hits,
                "command": gate_command(host, name) if host is not None else "",
            }
            for name, hits in self.gates.items()
        }
        return {
            "known": self.known,
            "reason": self.reason,
            "changed": self.changed,
            "attributed": self.attributed,
            "in_scope_attributed": self.in_scope_attributed,
            "out_of_task_scope": self.out_of_task_scope,
            "unattributed": self.unattributed,
            "foreign": self.foreign,
            "conflicts": [{"path": p, "kind": k, "rule": r} for p, k, r in self.conflicts],
            "gates": gate_info,
            "public_layers": self.public,
            "uncommitted": self.uncommitted,
            "committed_outside": self.committed_outside,
        }


def _git(root: Path, args: list[str]) -> tuple[int, str]:
    try:
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
    except OSError as exc:
        return 127, str(exc)
    return result.returncode, result.stdout


def git_changes(root: Path, prefix: str = "", depth: int = 0) -> tuple[bool, list[str], str]:
    code, out = _git(root, ["-c", "core.quotepath=off", "status", "--porcelain=v1", "-uall",
                            "--ignore-submodules=none"])
    if code != 0:
        return False, [], f"git status 失败（{root}）"
    changed: list[str] = []
    for line in out.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:]
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1]
        entry = entry.strip().strip('"')
        nested = root / entry
        if depth < 4 and nested.is_dir() and (nested / ".git").exists():
            ok, inner, reason = git_changes(nested, f"{prefix}{entry.rstrip('/')}/", depth + 1)
            if not ok:
                return False, [], reason
            changed.extend(inner)
        else:
            changed.append(paths.norm(prefix + entry))
    return True, changed, ""


def file_digest(root: Path, path: str) -> str:
    target = root / path
    if not target.is_file():
        return "deleted"
    import hashlib
    return hashlib.sha1(target.read_bytes()).hexdigest()


def baseline_for(host: Host, task_boundary: dict[str, list[str]]) -> tuple[bool, dict[str, str], list[str]]:
    """Capture in-scope file digests plus outside-scope pre-existing dirty path names (no outside hashing)."""
    ok, changed, _ = git_changes(host.root)
    if not ok:
        return False, {}, []
    rules = {"write": task_boundary.get("write", []) or [], "generated": task_boundary.get("generated", []) or []}
    digests: dict[str, str] = {}
    preexisting_outside: list[str] = []
    for path in changed:
        kind, _ = paths.classify(path, rules)
        if kind in {"write", "generated"}:
            digests[path] = file_digest(host.root, path)
        else:
            preexisting_outside.append(path)
    return True, digests, sorted(set(preexisting_outside))


def _is_under_host_dir(host: Host, dir_path: Path, rel_file: str) -> bool:
    rel_dir = paths.norm(host.rel(dir_path)).rstrip("/")
    if not rel_dir or rel_dir.startswith(".."):
        return False
    return rel_file == rel_dir or rel_file.startswith(rel_dir + "/")


def _is_dlm_exempt_path(host: Host, path: str, evidence_locators: set[str] | None = None) -> bool:
    if _is_under_host_dir(host, host.tasks_dir, path):
        return True
    if _is_under_host_dir(host, host.cache_dir, path):
        return True
    if evidence_locators and path in evidence_locators:
        return True
    return False


def committed_since(host: Host, heads: dict[str, str] | None) -> list[str]:
    """Paths changed by commits made since the recorded task-start heads (per repository, gitlinks skipped).

    Without this, an executor who commits before `close` would empty the worktree-based attribution and
    silently skip gate, public-layer and boundary checks. Unresolvable heads (other device, rewritten
    history) are skipped rather than guessed."""
    changed: list[str] = []
    for repo_rel, sha in (heads or {}).items():
        repo = host.root if repo_rel in ("", ".") else host.root / repo_rel
        if not (repo / ".git").exists():
            continue
        code, out = _git(repo, ["-c", "core.quotepath=off", "diff", "--name-only", f"{sha}..HEAD"])
        if code != 0:
            continue
        prefix = "" if repo_rel in ("", ".") else repo_rel.rstrip("/") + "/"
        for entry in out.splitlines():
            entry = entry.strip().strip('"')
            if not entry:
                continue
            target = repo / entry
            if target.is_dir() and (target / ".git").exists():
                continue  # gitlink of a nested repository; its own head entry covers it
            changed.append(paths.norm(prefix + entry))
    return sorted(set(changed))


def attribute(host: Host, epic_boundary: dict[str, list[str]], task_boundary: dict[str, list[str]],
              changed: list[str] | None, baseline: dict[str, str] | None = None, *,
              preexisting_outside: list[str] | None = None,
              strict_post_start: bool = False, foreign: list[str] | None = None,
              evidence_locators: set[str] | None = None,
              committed: list[str] | None = None) -> ScopeResult:
    explicit_list = [paths.norm(p) for p in (changed or []) if p and p.strip()]
    explicit_set = set(explicit_list)
    foreign_globs = [paths.validate_pattern(p) for p in (foreign or []) if p and p.strip()]
    outside_set = set(preexisting_outside or [])
    ok, git_list, reason = git_changes(host.root)
    if ok:
        # Explicit paths add to, never replace, what git observes.
        baseline = baseline or {}
        filtered_git = [
            p for p in git_list
            if p in explicit_set or not (p in baseline and baseline[p] == file_digest(host.root, p))
        ]
        merged = filtered_git + explicit_list
    elif changed is not None:
        merged = explicit_list
    else:
        return ScopeResult(known=False, reason=reason + "；可用 --changed 显式提供变更路径")
    dirty = set(filtered_git) if ok else set()
    committed_set = set(paths.norm(p) for p in (committed or []))
    result = ScopeResult(known=True, changed=sorted(set(merged)))
    task_rules = {"write": task_boundary.get("write", []) or [],
                  "generated": task_boundary.get("generated", []) or []}
    epic_has_write = bool((epic_boundary.get("write") or []) or (epic_boundary.get("generated") or []))
    for path in result.changed:
        kind, _rule = paths.classify(path, task_rules)
        if kind in {"write", "generated"}:
            epic_kind, epic_rule = paths.classify(path, epic_boundary)
            if epic_kind in {"read_only", "forbidden"}:
                result.conflicts.append((path, epic_kind, epic_rule or ""))
                result.out_of_task_scope.append(path)
            elif epic_has_write and epic_kind not in {"write", "generated"}:
                result.conflicts.append((path, "out_of_epic_scope", "不在 Epic write/generated 写集内"))
                result.out_of_task_scope.append(path)
            else:
                result.in_scope_attributed.append(path)
                result.attributed.append(path)
            continue
        if path in explicit_set:
            epic_kind, epic_rule = paths.classify(path, epic_boundary)
            if epic_kind in {"read_only", "forbidden"}:
                result.conflicts.append((path, epic_kind, epic_rule or ""))
            else:
                result.conflicts.append((path, "out_of_task_scope", "不在本任务 write/generated 写集内"))
            result.out_of_task_scope.append(path)
            continue
        if _is_dlm_exempt_path(host, path, evidence_locators):
            continue
        if foreign_globs and any(paths.matches(path, fg) for fg in foreign_globs):
            result.foreign.append(path)
            continue
        if strict_post_start and path not in outside_set:
            epic_kind, epic_rule = paths.classify(path, epic_boundary)
            if epic_kind in {"read_only", "forbidden"}:
                result.conflicts.append((path, epic_kind, epic_rule or ""))
            else:
                result.conflicts.append(
                    (path, "out_of_task_scope",
                     "开工后新增越界改动（不在本任务 write/generated 写集内；确属外部并发修改请用 --foreign 声明）")
                )
            result.out_of_task_scope.append(path)
            continue
        result.unattributed.append(path)
    # Commits made since task start count as this task's changes when they fall in the task write scope;
    # out-of-scope commits are reported for review (concurrent work) instead of becoming conflicts.
    for path in sorted(committed_set - set(result.changed)):
        kind, _rule = paths.classify(path, task_rules)
        if kind in {"write", "generated"}:
            epic_kind, epic_rule = paths.classify(path, epic_boundary)
            if epic_kind in {"read_only", "forbidden"}:
                result.conflicts.append((path, epic_kind, epic_rule or ""))
                result.out_of_task_scope.append(path)
            elif epic_has_write and epic_kind not in {"write", "generated"}:
                result.conflicts.append((path, "out_of_epic_scope", "不在 Epic write/generated 写集内"))
                result.out_of_task_scope.append(path)
            else:
                result.in_scope_attributed.append(path)
                result.attributed.append(path)
        elif not _is_dlm_exempt_path(host, path, evidence_locators):
            result.committed_outside.append(path)
    result.changed = sorted(set(result.changed) | committed_set)
    result.uncommitted = [p for p in result.in_scope_attributed if p in dirty]
    for gate in host.policy.get("gates", []) or []:
        hits = [p for p in result.in_scope_attributed if any(paths.matches(p, g) for g in gate.get("paths", []))]
        if hits:
            result.gates[gate.get("name", "?")] = hits
    for layer in host.policy.get("public_layers", []) or []:
        hits = [p for p in result.in_scope_attributed if paths.matches(p, layer)]
        if hits:
            result.public[layer] = hits
    return result


def describe(result: ScopeResult, limit: int = 30) -> list[str]:
    if not result.known:
        return [f"变更范围：未知 — {result.reason}"]
    foreign_part = f"，外部并发声明 {len(result.foreign)}" if result.foreign else ""
    lines = [f"变更：共 {len(result.changed)}，归属本任务写集 {len(result.attributed)}，"
             f"未归属 {len(result.unattributed)}{foreign_part}，边界冲突 {len(result.conflicts)}"]
    for path in result.attributed[:limit]:
        lines.append(f"  + {path}")
    for path in result.foreign[:limit]:
        lines.append(f"  ~ {path}（--foreign 外部并发豁免）")
    for path, kind, rule in result.conflicts[:limit]:
        label = f"Epic {kind}: {rule}" if kind in {"read_only", "forbidden"} else f"{kind}: {rule}"
        lines.append(f"  ! {path}（{label}）")
    for name, hits in result.gates.items():
        lines.append(f"  门禁 {name}：由 {len(hits)} 个变更触发")
    for layer, hits in result.public.items():
        lines.append(f"  公共层 {layer}：{len(hits)} 个变更，需要职责说明与用户决议")
    return lines


def gate_command(host: Host, name: str) -> str:
    for gate in host.policy.get("gates", []) or []:
        if gate.get("name") == name:
            return str(gate.get("command", ""))
    return ""


def baseline_cache_file(host: Host, epic_id: str, task_id: str) -> Path:
    return host.cache_dir / "dlm" / "baselines" / f"{epic_id}_{task_id}.json"


def has_saved_baseline(host: Host, epic_id: str, task: dict[str, Any], *, require_strict: bool = False) -> bool:
    if "baseline" in task and not require_strict:
        return True
    target = baseline_cache_file(host, epic_id, task["id"])
    if not target.is_file():
        return False
    if not require_strict:
        return True
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
        return bool(isinstance(data, dict) and data.get("strict_post_start"))
    except (OSError, json.JSONDecodeError):
        return False


def save_baseline(host: Host, epic_id: str, task_id: str, digests: dict[str, str], *,
                  preexisting_outside: list[str] | None = None,
                  strict_post_start: bool = False) -> None:
    target = baseline_cache_file(host, epic_id, task_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "epic": epic_id,
        "task": task_id,
        "captured": True,
        "strict_post_start": strict_post_start,
        "digests": digests,
        "preexisting_outside": sorted(set(preexisting_outside or [])),
    }
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def load_baseline_state(host: Host, epic_id: str, task: dict[str, Any]) -> tuple[dict[str, str], list[str], bool]:
    if isinstance(task.get("baseline"), dict):
        return dict(task["baseline"]), [], False
    target = baseline_cache_file(host, epic_id, task["id"])
    if not target.is_file():
        return {}, [], False
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}, [], False
    if isinstance(data, dict) and isinstance(data.get("digests"), dict):
        outside = [str(p) for p in (data.get("preexisting_outside") or []) if p]
        return (
            {str(k): str(v) for k, v in data["digests"].items()},
            outside,
            bool(data.get("strict_post_start")),
        )
    return {}, [], False


def load_baseline(host: Host, epic_id: str, task: dict[str, Any]) -> dict[str, str]:
    digests, _, _ = load_baseline_state(host, epic_id, task)
    return digests


def ledger_evidence_paths(ledger: Any) -> set[str]:
    locs: set[str] = set()
    for v in ledger.collection("V"):
        loc = str(v.get("locator") or "").strip()
        if loc and not loc.startswith(("note:", "http://", "https://")):
            locs.add(paths.norm(loc))
    return locs


def attribute_for_task(ledger: Any, task: dict[str, Any], changed: list[str] | None = None,
                       foreign: list[str] | None = None) -> ScopeResult:
    digests, preexisting_outside, strict_post_start = load_baseline_state(ledger.host, ledger.epic_id, task)
    return attribute(
        ledger.host,
        ledger.data.get("boundary", {}),
        task.get("boundary") or {},
        changed,
        digests,
        preexisting_outside=preexisting_outside,
        strict_post_start=strict_post_start,
        foreign=foreign,
        evidence_locators=ledger_evidence_paths(ledger),
        committed=committed_since(ledger.host, task.get("started_git_heads")),
    )


def clear_baseline(host: Host, epic_id: str, task_id: str) -> None:
    baseline_cache_file(host, epic_id, task_id).unlink(missing_ok=True)


def collect_git_heads(host: Host, scope_patterns: list[str] | None = None) -> dict[str, str]:
    """Collect lightweight ``git rev-parse --short=12 HEAD`` pointers (no file hashing)."""
    heads: dict[str, str] = {}
    code, out = _git(host.root, ["rev-parse", "--short=12", "HEAD"])
    if code == 0 and out.strip():
        heads["."] = out.strip()
    candidates: set[Path] = set()
    for pat in scope_patterns or []:
        prefix = paths.literal_prefix(paths.norm(pat)).strip("/")
        if not prefix:
            continue
        cur = host.root / prefix
        if not cur.exists():
            cur = cur.parent
        while cur != host.root and host.root in cur.parents:
            if (cur / ".git").exists():
                candidates.add(cur)
                break
            cur = cur.parent
    for repo in sorted(candidates):
        rel = repo.relative_to(host.root).as_posix()
        rc, sha = _git(repo, ["rev-parse", "--short=12", "HEAD"])
        if rc == 0 and sha.strip():
            heads[rel] = sha.strip()
    return heads


def boundary_dict(raw: dict[str, Any] | None) -> dict[str, list[str]]:
    raw = raw or {}
    return {k: list(raw.get(k, []) or []) for k in paths.BOUNDARY_KINDS}
