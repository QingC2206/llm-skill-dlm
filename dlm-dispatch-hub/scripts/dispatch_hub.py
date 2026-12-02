#!/usr/bin/env python3
"""Deterministic wave planner and isolated git worktree manager for ``dlm-dispatch-hub``.

Supports both:
- DLM workspaces (``ledger.json`` across active Epics + ``_handoffs/``);
- Generic harness workspaces (``--manifest <tasks.json>`` and any git repository,
  even without ``dlm.config.json`` or ``docs-llm/``).

Pure Python 3.10+ standard library + ``git`` CLI. Never mutates DLM ``ledger.json``
or ``backlog.md``.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SHARED_SCRIPTS = Path(__file__).resolve().parents[2] / "_shared" / "scripts"
if str(SHARED_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SHARED_SCRIPTS))

import dlm_config
import dlm_handoff
import dlm_invariants
import dlm_model
import dlm_order
import dlm_paths
import dlm_render
import dlm_scope
import dlm_status

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TERMINAL_TASK_STATES = frozenset({"done", "dropped"})
ALLOWED_MANIFEST_STATES = frozenset(
    {"ready", "draft", "pending", "active", "blocked", "done", "dropped"}
)
ALLOWED_MANIFEST_KINDS = frozenset({"deliver", "investigation"})
DEFAULT_AGGRESSIVE_MAX_PARALLEL = 4
WORKTREES_DIRNAME = "dispatch_worktrees"
MANIFEST_SCHEMA = "dlm.dispatch_worktrees/1"
HUB_STATE_DIRNAME = "dispatch_hub"
PROFILE_SCHEMA = "dlm.dispatch_profile/1"
SESSION_SCHEMA = "dlm.dispatch_sessions/1"
DEFAULT_SESSION_ID = "default"
DEFAULT_CARRIER = "top_level_session"
DEFAULT_DISPATCH_PACING_MIN_SECONDS = 1.0
DEFAULT_DISPATCH_PACING_MAX_SECONDS = 2.0
ALLOWED_CARRIERS = frozenset({"top_level_session", "manual_window", "subagent"})
ACTIVE_WORKER_SESSION_STATES = frozenset(
    {"running", "idle", "awaiting_review", "paused"}
)
TERMINAL_WORKER_SESSION_STATES = frozenset(
    {"completed", "interrupted", "superseded", "unbound"}
)
ALLOWED_WORKER_SESSION_STATES = (
    ACTIVE_WORKER_SESSION_STATES | TERMINAL_WORKER_SESSION_STATES
)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class HubError(Exception):
    """Deterministic operational/safety refusal (exit code 1)."""


class HubUsageError(Exception):
    """Invalid CLI arguments or malformed input schema (exit code 2)."""


@dataclass
class HubContext:
    host: dlm_config.Host
    has_dlm: bool


@dataclass
class CandidateTask:
    id: str
    title: str
    source: str  # "dlm" | "manifest"
    status: str
    kind: str = "deliver"
    epic_id: str = ""
    task_id: str = ""
    index_in_epic: int = 0
    depth: str = ""
    tier: str = ""
    read_only: bool = False
    repo: str = "."
    repos: list[str] = field(default_factory=lambda: ["."])
    multi_repo: bool = False
    is_handoff_tail: bool = False
    adopted: bool = False
    epic_active: bool = True
    logical_group: str = ""
    notes: str = ""
    origin_round: str = ""
    write_globs: list[str] = field(default_factory=list)
    generated_globs: list[str] = field(default_factory=list)
    code_globs: list[str] = field(default_factory=list)
    doc_globs: list[str] = field(default_factory=list)
    unbounded_write_scope: bool = False
    direct_deps: list[str] = field(default_factory=list)
    external_missing: list[str] = field(default_factory=list)
    public_layer_blockers: list[str] = field(default_factory=list)
    public_layer_confirmation: str = ""
    unmet_readiness_missing: bool = False
    dag_wave: int = 1

    @property
    def all_write_globs(self) -> list[str]:
        return list(dict.fromkeys([*self.write_globs, *self.generated_globs]))

    @property
    def pre_start_blocked(self) -> bool:
        return bool(self.public_layer_blockers or self.external_missing)

    @property
    def is_in_flight(self) -> bool:
        return self.status == "active" and not self.adopted and self.epic_active


# --------------------------------------------------------- host & git helpers


def validate_safe_id(value: str, label: str) -> str:
    cleaned = (value or "").strip()
    if not SAFE_ID_RE.fullmatch(cleaned):
        raise HubUsageError(
            f"Invalid {label} {value!r}: must match {SAFE_ID_RE.pattern} (no slashes, '..', or spaces)"
        )
    return cleaned


def validate_branch_prefix(prefix: str) -> str:
    cleaned = (prefix or "").strip().strip("/")
    if not cleaned:
        raise HubUsageError("Branch prefix must not be empty")
    parts = cleaned.split("/")
    for part in parts:
        validate_safe_id(part, "branch-prefix segment")
    return "/".join(parts)


def run_git(repo: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.quotepath=off", *args],
            cwd=str(repo),
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise HubError(f"Failed to execute git in {repo}: {exc}") from exc


def git_text(repo: Path, args: list[str]) -> tuple[int, str, str]:
    proc = run_git(repo, args)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def _has_dlm_markers(directory: Path) -> bool:
    if (directory / dlm_config.CONFIG_FILE).is_file() or (
        directory / dlm_config.LOCAL_CONFIG_FILE
    ).is_file():
        return True
    return any((directory / name).is_dir() for name in dlm_config.KNOWN_KNOWLEDGE_DIRS)


def _resolve_host_paths(host: dlm_config.Host) -> dlm_config.Host:
    host.root = host.root.resolve()
    host.knowledge_dir = host.knowledge_dir.resolve()
    host.tasks_dir = host.tasks_dir.resolve()
    host.cache_dir = host.cache_dir.resolve()
    if host.policy_path is not None:
        host.policy_path = host.policy_path.resolve()
    return host


def _load_host_anchored(root: Path) -> dlm_config.Host:
    """Load the shared DLM host anchored at an already-bounded workspace root."""
    return _resolve_host_paths(dlm_config.load_host(root=root))


def _fallback_generic_host(root: Path) -> dlm_config.Host:
    root = root.resolve()
    cache = dlm_config.resolve_cache_dir(root, {})
    kb = (root / dlm_config.DEFAULT_KNOWLEDGE_DIR).resolve()
    return dlm_config.Host(
        root=root,
        knowledge_dir=kb,
        tasks_dir=(kb / "Tasks").resolve(),
        cache_dir=cache,
        locale="zh-CN",
        policy=dict(dlm_config.DEFAULT_POLICY),
        policy_path=None,
    )


def _superproject_of(repo_root: Path) -> Path | None:
    """Return immediate superproject working tree when ``repo_root`` is a gitfile submodule.

    Standalone Git repositories (``.git`` directory) and linked ``git worktree`` checkouts
    (``.git`` file pointing into ``.git/worktrees/...`` rather than ``.git/modules/...``)
    return ``None`` so discovery never walks past an independent Git boundary.
    """
    dot_git = repo_root / ".git"
    if not dot_git.is_file():
        return None
    code, out, _ = git_text(
        repo_root, ["rev-parse", "--show-superproject-working-tree"]
    )
    if code == 0 and out.strip():
        sup = Path(out.strip()).resolve()
        if sup != repo_root and repo_root.is_relative_to(sup):
            return sup
    code_gd, gd_out, _ = git_text(repo_root, ["rev-parse", "--git-dir"])
    if code_gd == 0 and gd_out.strip():
        raw_gd = Path(gd_out.strip())
        git_dir = (
            raw_gd.resolve() if raw_gd.is_absolute() else (repo_root / raw_gd).resolve()
        )
        for anc in repo_root.parents:
            if not (anc / ".git").exists():
                continue
            modules_dir = anc / ".git" / "modules"
            if modules_dir.is_dir() and git_dir.is_relative_to(modules_dir.resolve()):
                return anc.resolve()
            c_anc, anc_out, _ = git_text(
                anc, ["rev-parse", "--git-dir", "--git-common-dir"]
            )
            if c_anc == 0:
                anc_lines = [ln.strip() for ln in anc_out.splitlines() if ln.strip()]
                for idx_l, raw_agd in enumerate(anc_lines):
                    agd = (
                        Path(raw_agd).resolve()
                        if Path(raw_agd).is_absolute()
                        else (anc / raw_agd).resolve()
                    )
                    if idx_l > 0 and not (anc / ".gitmodules").is_file():
                        continue
                    mod_cand = agd / "modules"
                    if mod_cand.is_dir() and git_dir.is_relative_to(mod_cand.resolve()):
                        return anc.resolve()
    return None


def _normalize_discovery_cwd() -> Path:
    """Resolve discovery origin from ``cwd`` while guarding global skill symlinks and local skill dirs."""
    raw_cwd = Path.cwd().resolve()
    logical_cwd = raw_cwd
    pwd_env = os.environ.get("PWD", "").strip()
    if pwd_env:
        try:
            pwd_path = Path(pwd_env).expanduser()
            if pwd_path.exists() and pwd_path.resolve() == raw_cwd:
                logical_cwd = pwd_path
        except OSError:
            pass

    home_raw = Path.home()
    try:
        home_resolved = home_raw.resolve()
    except OSError:
        home_resolved = home_raw

    def _extract_skill_host(probe: Path) -> Path | None:
        parts = probe.parts
        for idx in range(len(parts) - 1):
            if (
                parts[idx] in dlm_config.SKILL_CONTAINER_DOTDIRS
                and parts[idx + 1] == "skills"
            ):
                host_cand = Path(*parts[:idx]) if idx > 0 else Path(parts[0])
                host_resolved = host_cand.resolve()
                if host_resolved in {home_raw, home_resolved}:
                    raise HubUsageError(
                        f"Cannot infer target workspace from global skill directory {probe}; "
                        "run from the target workspace or pass --workspace <dir>"
                    )
                return host_resolved
        return None

    # 1. Check logical_cwd first so global home skill symlinks (e.g. ~/.gemini/config/skills/...) are caught
    #    before raw_cwd dereferences into whatever repository hosts the target skill pack.
    logical_host = _extract_skill_host(logical_cwd)
    if logical_host is not None:
        return logical_host

    for home_base in (home_raw, home_resolved):
        if logical_cwd.is_relative_to(home_base):
            rel_parts = logical_cwd.relative_to(home_base).parts
            if (
                len(rel_parts) >= 2
                and rel_parts[0].startswith(".")
                and "skills" in rel_parts[1:]
            ):
                raise HubUsageError(
                    f"Cannot infer target workspace from global skill directory {logical_cwd}; "
                    "run from the target workspace or pass --workspace <dir>"
                )

    # 2. Check resolved raw_cwd for workspace-local <workspace>/<dotdir>/skills/... (e.g. subprocess cwd without PWD)
    raw_host = _extract_skill_host(raw_cwd)
    if raw_host is not None:
        return raw_host

    return raw_cwd


def _git_discovery_roots(start: Path) -> tuple[Path | None, Path | None]:
    """Return ``(inner_git_root, superproject_ceiling_root)`` for ``start``."""
    probe_dir = start.parent if start.is_file() else start
    code, out, _ = git_text(probe_dir, ["rev-parse", "--show-toplevel"])
    if code != 0 or not out.strip():
        return None, None
    inner_root = Path(out.strip()).resolve()
    ceiling = inner_root
    seen = {ceiling}
    for _ in range(8):
        sup = _superproject_of(ceiling)
        if sup is None or sup in seen:
            break
        seen.add(sup)
        ceiling = sup
    return inner_root, ceiling


def _find_bounded_dlm_root(start: Path, ceiling: Path | None) -> Path | None:
    """Locate nearest DLM root from ``start`` without crossing ``ceiling``."""
    current = start.parent if start.is_file() else start
    candidates = [
        c
        for c in (current, *current.parents)
        if (ceiling is None or c.is_relative_to(ceiling))
        and not dlm_config.is_inside_skills_tree(c)
    ]
    for candidate in candidates:
        if (candidate / dlm_config.CONFIG_FILE).is_file() or (
            candidate / dlm_config.LOCAL_CONFIG_FILE
        ).is_file():
            return candidate
    for candidate in candidates:
        if any((candidate / name).is_dir() for name in dlm_config.KNOWN_KNOWLEDGE_DIRS):
            return candidate
    return None


def resolve_hub_context(
    workspace: Path | None = None, cache_dir: Path | None = None
) -> HubContext:
    try:
        if workspace is not None:
            ws = workspace.expanduser()
            if not ws.exists() or not ws.is_dir():
                raise HubUsageError(
                    f"Workspace is not an existing directory: {workspace}"
                )
            ws = ws.resolve()
            if _has_dlm_markers(ws):
                host = _load_host_anchored(ws)
                has_dlm = True
            else:
                host = _fallback_generic_host(ws)
                has_dlm = False
        else:
            env_root = os.environ.get("DLM_PROJECT_ROOT", "").strip()
            if env_root:
                explicit_ws = Path(env_root).expanduser()
                if not explicit_ws.exists() or not explicit_ws.is_dir():
                    raise HubUsageError(
                        f"DLM_PROJECT_ROOT is not an existing directory: {env_root}"
                    )
                host = _resolve_host_paths(
                    dlm_config.load_host(start=Path.cwd().resolve())
                )
                has_dlm = _has_dlm_markers(host.root)
            else:
                origin = _normalize_discovery_cwd()
                inner_git_root, ceiling_root = _git_discovery_roots(origin)
                dlm_root = _find_bounded_dlm_root(origin, ceiling_root)
                if dlm_root is not None:
                    host = _load_host_anchored(dlm_root)
                    has_dlm = True
                else:
                    fallback_root = (
                        inner_git_root if inner_git_root is not None else origin
                    )
                    host = _fallback_generic_host(fallback_root)
                    has_dlm = False
    except dlm_config.DlmUsageError as exc:
        raise HubUsageError(str(exc)) from exc
    except dlm_config.DlmError as exc:
        raise HubError(str(exc)) from exc

    if cache_dir is not None:
        raw_cache = cache_dir.expanduser()
        host.cache_dir = (
            raw_cache.resolve()
            if raw_cache.is_absolute()
            else (host.root / raw_cache).resolve()
        )
    return HubContext(host=host, has_dlm=has_dlm)


@contextmanager
def worktree_lock(
    host: dlm_config.Host, run_id: str, timeout_sec: float = 15.0
) -> Iterator[None]:
    """Crash-safe kernel descriptor lock delegating to ``dlm_model.dlm_lock``."""
    try:
        with dlm_model.dlm_lock(host, f"dispatch_wt_{run_id}", timeout=timeout_sec):
            yield
    except dlm_config.DlmError as exc:
        raise HubError(str(exc)) from exc


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        dlm_model.atomic_write_text(path, text)
    except dlm_config.DlmError as exc:
        raise HubError(str(exc)) from exc


def ensure_worktrees_root(host: dlm_config.Host) -> Path:
    wt_root = (host.cache_dir / WORKTREES_DIRNAME).resolve()
    wt_root.mkdir(parents=True, exist_ok=True)
    gi = wt_root / ".gitignore"
    if not gi.is_file():
        dlm_model.atomic_write_text(gi, "*\n")
    return wt_root


def ensure_hub_state_root(host: dlm_config.Host) -> Path:
    hub_root = (host.cache_dir / HUB_STATE_DIRNAME).resolve()
    hub_root.mkdir(parents=True, exist_ok=True)
    gi = hub_root / ".gitignore"
    if not gi.is_file():
        dlm_model.atomic_write_text(gi, "*\n")
    return hub_root


def _require_clean_nonempty(value: str | None, label: str) -> str:
    if value is None or not isinstance(value, str):
        raise HubUsageError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned:
        raise HubUsageError(f"{label} must not be empty or whitespace")
    if CONTROL_CHAR_RE.search(cleaned):
        raise HubUsageError(f"{label} contains invalid control characters")
    return cleaned


def _profile_path(host: dlm_config.Host, session_id: str) -> Path:
    """Pure path computation; only ``profile set`` creates the hub state directory."""
    return (
        host.cache_dir / HUB_STATE_DIRNAME / "profiles" / f"{session_id}.json"
    ).resolve()


@contextmanager
def profile_lock(
    host: dlm_config.Host, session_id: str, timeout_sec: float = 15.0
) -> Iterator[None]:
    try:
        with dlm_model.dlm_lock(
            host, f"dispatch_profile_{session_id}", timeout=timeout_sec
        ):
            yield
    except dlm_config.DlmError as exc:
        raise HubError(str(exc)) from exc


def _parse_tier_spec(spec: str) -> tuple[str, dict[str, str]]:
    raw = _require_clean_nonempty(spec, "--tier")
    tier_part, eq, rest = raw.partition("=")
    if not eq:
        raise HubUsageError(
            f"Invalid --tier {spec!r}: expected '<tier>=<model>@<thinking_depth>'"
        )
    tier_name = validate_safe_id(tier_part, "tier name")
    model_part, at, depth_part = rest.rpartition("@")
    if not at:
        raise HubUsageError(
            f"Invalid --tier {spec!r}: expected '<tier>=<model>@<thinking_depth>'"
        )
    model_val = _require_clean_nonempty(model_part, f"tier {tier_name!r} model")
    depth_val = _require_clean_nonempty(
        depth_part, f"tier {tier_name!r} thinking_depth"
    )
    return tier_name.lower(), {
        "tier": tier_name,
        "model": model_val,
        "thinking_depth": depth_val,
    }


def _normalize_carrier(
    value: str | None, *, label: str = "--carrier", allow_default: bool = True
) -> str:
    if value is None:
        if allow_default:
            return DEFAULT_CARRIER
        raise HubUsageError(f"{label} must be specified")
    cleaned = _require_clean_nonempty(value, label).lower()
    if cleaned not in ALLOWED_CARRIERS:
        raise HubUsageError(
            f"Unsupported {label} {value!r}: choose one of {', '.join(sorted(ALLOWED_CARRIERS))} "
            f"(default: {DEFAULT_CARRIER})"
        )
    return cleaned


def profile_load(
    ctx: HubContext, *, session_id: str = DEFAULT_SESSION_ID
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    pfile = _profile_path(ctx.host, sid)
    if not pfile.is_file():
        return {
            "ok": True,
            "configured": False,
            "session": sid,
            "model": None,
            "thinking_depth": None,
            "carrier": DEFAULT_CARRIER,
            "carrier_backend": None,
            "carrier_downgrade_confirmation": None,
            "tiers": {},
            "confirmation_quote": None,
            "notes": None,
            "updated_epoch": None,
        }
    try:
        data = json.loads(pfile.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HubError(f"Corrupted worker profile {pfile}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != PROFILE_SCHEMA:
        raise HubError(f"Unsupported worker profile schema in {pfile}")
    model_val = str(data.get("model") or "").strip()
    depth_val = str(data.get("thinking_depth") or "").strip()
    quote_val = str(data.get("confirmation_quote") or "").strip()
    if not model_val or not depth_val or not quote_val:
        raise HubError(
            f"Incomplete worker profile in {pfile}: model, thinking_depth, and confirmation_quote are required"
        )
    raw_carrier = str(data.get("carrier") or "").strip().lower() or DEFAULT_CARRIER
    if raw_carrier not in ALLOWED_CARRIERS:
        raise HubError(
            f"Unsupported carrier {raw_carrier!r} in worker profile {pfile}: "
            f"expected one of {', '.join(sorted(ALLOWED_CARRIERS))}"
        )
    carrier_backend = str(data.get("carrier_backend") or "").strip() or None
    downgrade_quote = (
        str(data.get("carrier_downgrade_confirmation") or "").strip() or None
    )
    if raw_carrier == "subagent" and not downgrade_quote:
        raise HubError(
            f"Incomplete worker profile in {pfile}: carrier='subagent' requires "
            "carrier_downgrade_confirmation (verbatim user quote authorizing downgrade from top_level_session)"
        )
    raw_tiers = data.get("tiers") or {}
    if not isinstance(raw_tiers, dict):
        raise HubError(f"Invalid tiers map in worker profile {pfile}")
    norm_tiers: dict[str, dict[str, str]] = {}
    for raw_k, raw_v in raw_tiers.items():
        if not isinstance(raw_v, dict):
            raise HubError(
                f"Invalid tier entry {raw_k!r} in worker profile {pfile}: expected object"
            )
        t_mod = str(raw_v.get("model") or "").strip()
        t_dep = str(raw_v.get("thinking_depth") or "").strip()
        if not t_mod or not t_dep:
            raise HubError(
                f"Incomplete tier entry {raw_k!r} in worker profile {pfile}: model and thinking_depth are required"
            )
        t_label = str(raw_v.get("tier") or raw_k).strip()
        norm_tiers[str(raw_k).strip().lower()] = {
            "tier": t_label,
            "model": t_mod,
            "thinking_depth": t_dep,
        }
    return {
        "ok": True,
        "configured": True,
        "session": sid,
        "model": model_val,
        "thinking_depth": depth_val,
        "carrier": raw_carrier,
        "carrier_backend": carrier_backend,
        "carrier_downgrade_confirmation": downgrade_quote,
        "tiers": norm_tiers,
        "confirmation_quote": quote_val,
        "notes": str(data.get("notes") or "").strip() or None,
        "updated_epoch": data.get("updated_epoch"),
    }


def profile_set(
    ctx: HubContext,
    *,
    model: str,
    thinking_depth: str,
    confirmation: str,
    session_id: str = DEFAULT_SESSION_ID,
    carrier: str | None = None,
    carrier_backend: str | None = None,
    carrier_downgrade_confirmation: str | None = None,
    tier_specs: list[str] | None = None,
    tiers_json: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    model_val = _require_clean_nonempty(model, "--model")
    depth_val = _require_clean_nonempty(thinking_depth, "--thinking-depth")
    quote_val = _require_clean_nonempty(confirmation, "--confirmation")
    carrier_val = _normalize_carrier(carrier, label="--carrier", allow_default=True)
    backend_val = (
        _require_clean_nonempty(carrier_backend, "--carrier-backend")
        if carrier_backend is not None
        else None
    )
    downgrade_val = (
        _require_clean_nonempty(
            carrier_downgrade_confirmation, "--carrier-downgrade-confirmation"
        )
        if carrier_downgrade_confirmation is not None
        else None
    )
    if carrier_val == "subagent" and not downgrade_val:
        raise HubUsageError(
            "Downgrading --carrier to 'subagent' requires explicit user authorization via "
            "--carrier-downgrade-confirmation \"<verbatim user quote>\"; "
            f"default carrier is {DEFAULT_CARRIER!r} (independent top-level conversations)"
        )
    if carrier_val != "subagent" and downgrade_val is not None:
        raise HubUsageError(
            "--carrier-downgrade-confirmation is only valid when --carrier is 'subagent'"
        )
    notes_val = _require_clean_nonempty(notes, "--notes") if notes is not None else None

    tiers_map: dict[str, dict[str, str]] = {}
    if tiers_json is not None:
        try:
            parsed_tj = json.loads(tiers_json)
        except json.JSONDecodeError as exc:
            raise HubUsageError(f"Invalid --tiers-json JSON: {exc}") from exc
        if not isinstance(parsed_tj, dict):
            raise HubUsageError(
                "--tiers-json must be a JSON object mapping tier -> {model, thinking_depth}"
            )
        for raw_k, raw_v in parsed_tj.items():
            t_name = validate_safe_id(str(raw_k), "tier name")
            if not isinstance(raw_v, dict):
                raise HubUsageError(
                    f"Tier {t_name!r} in --tiers-json must map to an object with 'model' and 'thinking_depth'"
                )
            t_mod = _require_clean_nonempty(
                raw_v.get("model"), f"tier {t_name!r} model"
            )
            t_dep = _require_clean_nonempty(
                raw_v.get("thinking_depth"), f"tier {t_name!r} thinking_depth"
            )
            tiers_map[t_name.lower()] = {
                "tier": t_name,
                "model": t_mod,
                "thinking_depth": t_dep,
            }

    for spec in tier_specs or []:
        t_key, t_obj = _parse_tier_spec(spec)
        tiers_map[t_key] = t_obj

    pfile = _profile_path(ctx.host, sid)
    payload: dict[str, Any] = {
        "schema": PROFILE_SCHEMA,
        "session": sid,
        "model": model_val,
        "thinking_depth": depth_val,
        "carrier": carrier_val,
        "carrier_backend": backend_val,
        "carrier_downgrade_confirmation": downgrade_val,
        "tiers": tiers_map,
        "confirmation_quote": quote_val,
        "notes": notes_val,
        "updated_epoch": int(time.time()),
    }
    ensure_hub_state_root(ctx.host)
    with profile_lock(ctx.host, sid):
        pfile.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(pfile, payload)
    loaded = profile_load(ctx, session_id=sid)
    return {"action": "saved", **loaded}


def profile_clear(
    ctx: HubContext, *, session_id: str = DEFAULT_SESSION_ID
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    pfile = _profile_path(ctx.host, sid)
    existed = False
    if pfile.is_file():
        # Only take the lock (which creates lock files under cache_dir) when there is something to remove.
        with profile_lock(ctx.host, sid):
            existed = pfile.is_file()
            if existed:
                pfile.unlink(missing_ok=True)
    return {
        "ok": True,
        "action": "cleared",
        "cleared": existed,
        "session": sid,
    }


def _resolve_effective_worker(
    profile: dict[str, Any],
    depth: str = "",
    *,
    tier: str = "",
    kind: str = "deliver",
) -> dict[str, Any] | None:
    if not profile.get("configured"):
        return None
    tiers = profile.get("tiers") or {}
    for cand_key in (
        (tier or "").strip().lower(),
        "investigation" if (kind or "").strip().lower() == "investigation" else "",
        (depth or "").strip().lower(),
    ):
        if cand_key and cand_key in tiers:
            hit = tiers[cand_key]
            return {
                "model": hit["model"],
                "thinking_depth": hit["thinking_depth"],
                "matched_tier": hit.get("tier") or cand_key,
            }
    return {
        "model": profile["model"],
        "thinking_depth": profile["thinking_depth"],
        "matched_tier": None,
    }


# --------------------------------------------------------- top-level worker session registry


def _sessions_path(host: dlm_config.Host, session_id: str) -> Path:
    """Pure path computation; only mutating session commands create the hub state directory."""
    return (
        host.cache_dir / HUB_STATE_DIRNAME / "sessions" / f"{session_id}.json"
    ).resolve()


@contextmanager
def sessions_lock(
    host: dlm_config.Host, session_id: str, timeout_sec: float = 15.0
) -> Iterator[None]:
    try:
        with dlm_model.dlm_lock(
            host, f"dispatch_sessions_{session_id}", timeout=timeout_sec
        ):
            yield
    except dlm_config.DlmError as exc:
        raise HubError(str(exc)) from exc


def _empty_sessions_doc(session_id: str) -> dict[str, Any]:
    return {
        "schema": SESSION_SCHEMA,
        "session": session_id,
        "active_bindings": {},
        "history": [],
        "last_dispatch_timestamp": None,
    }


def _coerce_finite_timestamp(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _latest_top_level_dispatch_timestamp(doc: dict[str, Any]) -> float | None:
    candidates: list[float] = []
    top_ts = _coerce_finite_timestamp(doc.get("last_dispatch_timestamp"))
    if top_ts is not None:
        candidates.append(top_ts)
    for rec in (
        *(doc.get("active_bindings") or {}).values(),
        *(doc.get("history") or []),
    ):
        if not isinstance(rec, dict):
            continue
        rec_carrier = str(rec.get("carrier") or "").strip().lower() or DEFAULT_CARRIER
        if rec_carrier != DEFAULT_CARRIER:
            continue
        ts = _coerce_finite_timestamp(rec.get("bound_timestamp"))
        if ts is None:
            ts = _coerce_finite_timestamp(rec.get("bound_epoch"))
        if ts is not None:
            candidates.append(ts)
    return max(candidates) if candidates else None


def _read_sessions_readonly(
    host: dlm_config.Host, session_id: str = DEFAULT_SESSION_ID
) -> dict[str, Any]:
    """Strictly read-only loader for bound worker sessions (never creates cache dirs or locks)."""
    sid = validate_safe_id(session_id, "session")
    sfile = _sessions_path(host, sid)
    if not sfile.is_file():
        return _empty_sessions_doc(sid)
    try:
        data = json.loads(sfile.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HubError(f"Corrupted session registry {sfile}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SESSION_SCHEMA:
        raise HubError(f"Unsupported session registry schema in {sfile}")
    raw_active = data.get("active_bindings")
    raw_history = data.get("history")
    if not isinstance(raw_active, dict):
        raise HubError(f"Invalid active_bindings map in session registry {sfile}")
    if not isinstance(raw_history, list):
        raise HubError(f"Invalid history list in session registry {sfile}")
    norm_active: dict[str, dict[str, Any]] = {}
    for tid, rec in raw_active.items():
        if not isinstance(rec, dict):
            raise HubError(
                f"Invalid active binding for {tid!r} in session registry {sfile}"
            )
        norm_active[str(tid)] = dict(rec)
    norm_history = [dict(item) for item in raw_history if isinstance(item, dict)]
    return {
        "schema": SESSION_SCHEMA,
        "session": sid,
        "active_bindings": norm_active,
        "history": norm_history,
        "last_dispatch_timestamp": _coerce_finite_timestamp(
            data.get("last_dispatch_timestamp")
        ),
    }


def _find_active_binding_key(
    active_bindings: dict[str, dict[str, Any]],
    *,
    task_id: str | None = None,
    worker_session_id: str | None = None,
) -> str | None:
    if task_id is None and worker_session_id is None:
        raise HubUsageError(
            "Provide at least one of --task-id or --worker-session-id"
        )
    by_task: str | None = None
    if task_id is not None:
        clean_tid = _require_clean_nonempty(task_id, "--task-id")
        if clean_tid in active_bindings:
            by_task = clean_tid
    by_worker: str | None = None
    if worker_session_id is not None:
        clean_wid = _require_clean_nonempty(
            worker_session_id, "--worker-session-id"
        )
        for tid, rec in active_bindings.items():
            if rec.get("worker_session_id") == clean_wid:
                by_worker = tid
                break
    if task_id is not None and worker_session_id is not None:
        if by_task is not None and by_worker is not None and by_task != by_worker:
            raise HubError(
                f"--task-id {task_id!r} and --worker-session-id {worker_session_id!r} "
                f"point to different active bindings ({by_task!r} vs {by_worker!r})"
            )
        if by_task is not None and active_bindings[by_task].get("worker_session_id") != _require_clean_nonempty(
            worker_session_id, "--worker-session-id"
        ):
            raise HubError(
                f"Task {task_id!r} is bound to session {active_bindings[by_task].get('worker_session_id')!r}, "
                f"not {worker_session_id!r}"
            )
        return by_task if by_task is not None else by_worker
    return by_task if task_id is not None else by_worker


def session_bind(
    ctx: HubContext,
    *,
    task_id: str,
    worker_session_id: str,
    session_id: str = DEFAULT_SESSION_ID,
    carrier: str | None = None,
    carrier_downgrade_confirmation: str | None = None,
    backend: str | None = None,
    title: str | None = None,
    cwd: str | None = None,
    worktree_run_id: str | None = None,
    worktree_slot: str | None = None,
    model: str | None = None,
    thinking_depth: str | None = None,
    status: str = "running",
    notes: str | None = None,
    replace: bool = False,
    require_worker_profile: bool = False,
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    tid = _require_clean_nonempty(task_id, "--task-id")
    wid = _require_clean_nonempty(worker_session_id, "--worker-session-id")
    status_val = _require_clean_nonempty(status, "--status").lower()
    if status_val not in ACTIVE_WORKER_SESSION_STATES:
        raise HubUsageError(
            f"Invalid initial session --status {status!r}: choose one of "
            f"{', '.join(sorted(ACTIVE_WORKER_SESSION_STATES))}"
        )

    wp = profile_load(ctx, session_id=sid)
    if require_worker_profile and not wp["configured"]:
        raise HubError(
            f"Worker execution profile (model + thinking_depth) is not confirmed for session {wp['session']!r}; "
            "confirm with the user first and run 'dispatch_hub.py profile set'"
        )

    eff_carrier = (
        _normalize_carrier(carrier, label="--carrier", allow_default=False)
        if carrier is not None
        else (wp["carrier"] or DEFAULT_CARRIER)
    )
    downgrade_val = (
        _require_clean_nonempty(
            carrier_downgrade_confirmation, "--carrier-downgrade-confirmation"
        )
        if carrier_downgrade_confirmation is not None
        else None
    )
    if eff_carrier != "subagent" and downgrade_val is not None:
        raise HubUsageError(
            "--carrier-downgrade-confirmation is only valid when --carrier is 'subagent'"
        )
    if eff_carrier == "subagent":
        profile_authorized = (
            wp["configured"]
            and wp.get("carrier") == "subagent"
            and bool(wp.get("carrier_downgrade_confirmation"))
        )
        effective_downgrade_quote = downgrade_val or (
            wp.get("carrier_downgrade_confirmation") if profile_authorized else None
        )
        if not effective_downgrade_quote:
            raise HubError(
                "Refusing to bind a 'subagent' worker session: default Hub carrier is "
                f"{DEFAULT_CARRIER!r} (independent top-level conversations). Confirm explicit user "
                "downgrade authorization first via 'profile set --carrier subagent "
                "--carrier-downgrade-confirmation ...' or pass --carrier-downgrade-confirmation."
            )
    else:
        effective_downgrade_quote = None

    backend_val = (
        _require_clean_nonempty(backend, "--backend")
        if backend is not None
        else wp.get("carrier_backend")
    )
    title_val = _require_clean_nonempty(title, "--title") if title is not None else None
    cwd_val = _require_clean_nonempty(cwd, "--cwd") if cwd is not None else None
    wt_run_val = (
        validate_safe_id(worktree_run_id, "worktree-run-id")
        if worktree_run_id is not None
        else None
    )
    wt_slot_val = (
        validate_safe_id(worktree_slot, "worktree-slot")
        if worktree_slot is not None
        else None
    )
    model_val = (
        _require_clean_nonempty(model, "--model")
        if model is not None
        else (wp["model"] if wp["configured"] else None)
    )
    depth_val = (
        _require_clean_nonempty(thinking_depth, "--thinking-depth")
        if thinking_depth is not None
        else (wp["thinking_depth"] if wp["configured"] else None)
    )
    notes_val = _require_clean_nonempty(notes, "--notes") if notes is not None else None

    sfile = _sessions_path(ctx.host, sid)
    now_ts = round(time.time(), 3)
    now = int(now_ts)
    ensure_hub_state_root(ctx.host)
    with sessions_lock(ctx.host, sid):
        doc = _read_sessions_readonly(ctx.host, sid)
        active = doc["active_bindings"]
        history = doc["history"]

        for other_tid, other_rec in active.items():
            if other_tid != tid and other_rec.get("worker_session_id") == wid:
                raise HubError(
                    f"Worker session {wid!r} is already actively bound to task {other_tid!r} "
                    f"(status={other_rec.get('status')!r}); retire or unbind it before reusing"
                )

        existing = active.get(tid)
        if existing is not None and existing.get("worker_session_id") == wid:
            record = dict(existing)
            record["carrier"] = eff_carrier
            if effective_downgrade_quote is not None:
                record["carrier_downgrade_confirmation"] = effective_downgrade_quote
            elif eff_carrier != "subagent":
                record["carrier_downgrade_confirmation"] = None
            if backend_val is not None:
                record["backend"] = backend_val
            if title_val is not None:
                record["title"] = title_val
            if cwd_val is not None:
                record["cwd"] = cwd_val
            if wt_run_val is not None:
                record["worktree_run_id"] = wt_run_val
            if wt_slot_val is not None:
                record["worktree_slot"] = wt_slot_val
            if model_val is not None:
                record["model"] = model_val
            if depth_val is not None:
                record["thinking_depth"] = depth_val
            if notes_val is not None:
                record["notes"] = notes_val
            record["status"] = status_val
            record["updated_epoch"] = now
            active[tid] = record
            action = "updated"
        else:
            if existing is not None:
                if not replace:
                    raise HubError(
                        f"Task {tid!r} already has an active bound session "
                        f"{existing.get('worker_session_id')!r} (status={existing.get('status')!r}); "
                        "pass --replace to supersede it, or update/unbind it first"
                    )
                retired = dict(existing)
                retired["status"] = "superseded"
                retired["ended_epoch"] = now
                retired["updated_epoch"] = now
                retired["end_reason"] = f"replaced by {wid}"
                history.append(retired)
                action = "replaced"
            else:
                action = "bound"

            record = {
                "task_id": tid,
                "worker_session_id": wid,
                "carrier": eff_carrier,
                "carrier_downgrade_confirmation": effective_downgrade_quote,
                "backend": backend_val,
                "title": title_val,
                "cwd": cwd_val,
                "worktree_run_id": wt_run_val,
                "worktree_slot": wt_slot_val,
                "model": model_val,
                "thinking_depth": depth_val,
                "status": status_val,
                "notes": notes_val,
                "result_summary": None,
                "commit_sha": None,
                "bound_epoch": now,
                "bound_timestamp": now_ts,
                "updated_epoch": now,
            }
            active[tid] = record
            if eff_carrier == DEFAULT_CARRIER:
                doc["last_dispatch_timestamp"] = now_ts

        sfile.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(sfile, doc)

    return {
        "ok": True,
        "action": action,
        "session": sid,
        "binding": record,
    }


def session_update(
    ctx: HubContext,
    *,
    session_id: str = DEFAULT_SESSION_ID,
    task_id: str | None = None,
    worker_session_id: str | None = None,
    status: str | None = None,
    title: str | None = None,
    cwd: str | None = None,
    backend: str | None = None,
    worktree_run_id: str | None = None,
    worktree_slot: str | None = None,
    notes: str | None = None,
    result_summary: str | None = None,
    commit_sha: str | None = None,
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    if task_id is None and worker_session_id is None:
        raise HubUsageError(
            "Provide at least one of --task-id or --worker-session-id"
        )
    status_val: str | None = None
    if status is not None:
        status_val = _require_clean_nonempty(status, "--status").lower()
        if status_val not in ALLOWED_WORKER_SESSION_STATES:
            raise HubUsageError(
                f"Invalid session --status {status!r}: choose one of "
                f"{', '.join(sorted(ALLOWED_WORKER_SESSION_STATES))}"
            )
    title_val = _require_clean_nonempty(title, "--title") if title is not None else None
    cwd_val = _require_clean_nonempty(cwd, "--cwd") if cwd is not None else None
    backend_val = (
        _require_clean_nonempty(backend, "--backend") if backend is not None else None
    )
    wt_run_val = (
        validate_safe_id(worktree_run_id, "worktree-run-id")
        if worktree_run_id is not None
        else None
    )
    wt_slot_val = (
        validate_safe_id(worktree_slot, "worktree-slot")
        if worktree_slot is not None
        else None
    )
    notes_val = _require_clean_nonempty(notes, "--notes") if notes is not None else None
    summary_val = (
        _require_clean_nonempty(result_summary, "--result-summary")
        if result_summary is not None
        else None
    )
    sha_val = (
        _require_clean_nonempty(commit_sha, "--commit-sha")
        if commit_sha is not None
        else None
    )

    sfile = _sessions_path(ctx.host, sid)
    if not sfile.is_file():
        raise HubError(
            f"No active worker session found in session {sid!r} for "
            f"task_id={task_id!r}, worker_session_id={worker_session_id!r}"
        )

    now = int(time.time())
    with sessions_lock(ctx.host, sid):
        doc = _read_sessions_readonly(ctx.host, sid)
        active = doc["active_bindings"]
        key = _find_active_binding_key(
            active, task_id=task_id, worker_session_id=worker_session_id
        )
        if key is None:
            raise HubError(
                f"No active worker session found in session {sid!r} for "
                f"task_id={task_id!r}, worker_session_id={worker_session_id!r}"
            )
        rec = dict(active[key])
        if title_val is not None:
            rec["title"] = title_val
        if cwd_val is not None:
            rec["cwd"] = cwd_val
        if backend_val is not None:
            rec["backend"] = backend_val
        if wt_run_val is not None:
            rec["worktree_run_id"] = wt_run_val
        if wt_slot_val is not None:
            rec["worktree_slot"] = wt_slot_val
        if notes_val is not None:
            rec["notes"] = notes_val
        if summary_val is not None:
            rec["result_summary"] = summary_val
        if sha_val is not None:
            rec["commit_sha"] = sha_val
        rec["updated_epoch"] = now

        if status_val is not None and status_val in TERMINAL_WORKER_SESSION_STATES:
            rec["status"] = status_val
            rec["ended_epoch"] = now
            active.pop(key, None)
            doc["history"].append(rec)
            action = "retired"
        else:
            if status_val is not None:
                rec["status"] = status_val
            active[key] = rec
            action = "updated"

        atomic_write_json(sfile, doc)

    return {
        "ok": True,
        "action": action,
        "session": sid,
        "binding": rec,
    }


def session_list(
    ctx: HubContext,
    *,
    session_id: str = DEFAULT_SESSION_ID,
    task_id: str | None = None,
    status: str | None = None,
    include_history: bool = False,
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    tid_filter = (
        _require_clean_nonempty(task_id, "--task-id") if task_id is not None else None
    )
    status_filter: str | None = None
    if status is not None:
        status_filter = _require_clean_nonempty(status, "--status").lower()
        if status_filter not in ALLOWED_WORKER_SESSION_STATES:
            raise HubUsageError(
                f"Invalid --status filter {status!r}: choose one of "
                f"{', '.join(sorted(ALLOWED_WORKER_SESSION_STATES))}"
            )
    doc = _read_sessions_readonly(ctx.host, sid)
    active_list = [
        doc["active_bindings"][k] for k in sorted(doc["active_bindings"].keys())
    ]
    history_list = list(doc["history"])
    if tid_filter is not None:
        active_list = [b for b in active_list if b.get("task_id") == tid_filter]
        history_list = [b for b in history_list if b.get("task_id") == tid_filter]
    if status_filter is not None:
        active_list = [b for b in active_list if b.get("status") == status_filter]
        history_list = [b for b in history_list if b.get("status") == status_filter]
    out: dict[str, Any] = {
        "ok": True,
        "session": sid,
        "active_count": len(active_list),
        "history_count": len(history_list),
        "active_bindings": active_list,
    }
    if include_history:
        out["history"] = history_list
    return out


def session_show(
    ctx: HubContext,
    *,
    session_id: str = DEFAULT_SESSION_ID,
    task_id: str | None = None,
    worker_session_id: str | None = None,
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    doc = _read_sessions_readonly(ctx.host, sid)
    key = _find_active_binding_key(
        doc["active_bindings"], task_id=task_id, worker_session_id=worker_session_id
    )
    if key is not None:
        return {
            "ok": True,
            "session": sid,
            "active": True,
            "binding": doc["active_bindings"][key],
        }
    clean_tid = (
        _require_clean_nonempty(task_id, "--task-id") if task_id is not None else None
    )
    clean_wid = (
        _require_clean_nonempty(worker_session_id, "--worker-session-id")
        if worker_session_id is not None
        else None
    )
    for rec in reversed(doc["history"]):
        if clean_tid is not None and rec.get("task_id") != clean_tid:
            continue
        if clean_wid is not None and rec.get("worker_session_id") != clean_wid:
            continue
        return {
            "ok": True,
            "session": sid,
            "active": False,
            "binding": rec,
        }
    raise HubError(
        f"No bound worker session found in session {sid!r} for "
        f"task_id={task_id!r}, worker_session_id={worker_session_id!r}"
    )


def session_unbind(
    ctx: HubContext,
    *,
    session_id: str = DEFAULT_SESSION_ID,
    task_id: str | None = None,
    worker_session_id: str | None = None,
    reason: str | None = None,
    purge: bool = False,
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    if task_id is None and worker_session_id is None:
        raise HubUsageError(
            "Provide at least one of --task-id or --worker-session-id"
        )
    reason_val = (
        _require_clean_nonempty(reason, "--reason") if reason is not None else "unbound"
    )
    sfile = _sessions_path(ctx.host, sid)
    if not sfile.is_file():
        raise HubError(
            f"No active worker session found in session {sid!r} for "
            f"task_id={task_id!r}, worker_session_id={worker_session_id!r}"
        )
    now = int(time.time())
    with sessions_lock(ctx.host, sid):
        doc = _read_sessions_readonly(ctx.host, sid)
        active = doc["active_bindings"]
        key = _find_active_binding_key(
            active, task_id=task_id, worker_session_id=worker_session_id
        )
        if key is None:
            raise HubError(
                f"No active worker session found in session {sid!r} for "
                f"task_id={task_id!r}, worker_session_id={worker_session_id!r}"
            )
        rec = dict(active.pop(key))
        rec["status"] = "unbound"
        rec["ended_epoch"] = now
        rec["updated_epoch"] = now
        rec["end_reason"] = reason_val
        if not purge:
            doc["history"].append(rec)
        atomic_write_json(sfile, doc)
    return {
        "ok": True,
        "action": "purged" if purge else "unbound",
        "session": sid,
        "binding": rec,
    }


def session_clear(
    ctx: HubContext, *, session_id: str = DEFAULT_SESSION_ID
) -> dict[str, Any]:
    sid = validate_safe_id(session_id, "session")
    sfile = _sessions_path(ctx.host, sid)
    existed = False
    if sfile.is_file():
        # Only take the lock (which creates lock files under cache_dir) when there is something to remove.
        with sessions_lock(ctx.host, sid):
            existed = sfile.is_file()
            if existed:
                sfile.unlink(missing_ok=True)
    return {
        "ok": True,
        "action": "cleared",
        "cleared": existed,
        "session": sid,
    }


def session_pace(
    ctx: HubContext,
    *,
    session_id: str = DEFAULT_SESSION_ID,
    min_seconds: float = DEFAULT_DISPATCH_PACING_MIN_SECONDS,
    max_seconds: float = DEFAULT_DISPATCH_PACING_MAX_SECONDS,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Enforce randomized sequential stagger pacing between top-level worker dispatches (strictly read-only)."""
    sid = validate_safe_id(session_id, "session")
    if (
        isinstance(min_seconds, bool)
        or not isinstance(min_seconds, (int, float))
        or not math.isfinite(float(min_seconds))
        or float(min_seconds) < 0.0
    ):
        raise HubUsageError(
            f"Invalid --min-seconds {min_seconds!r}: must be a finite number >= 0"
        )
    if (
        isinstance(max_seconds, bool)
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(float(max_seconds))
        or float(max_seconds) < float(min_seconds)
    ):
        raise HubUsageError(
            f"Invalid --max-seconds {max_seconds!r}: must be a finite number >= --min-seconds ({min_seconds})"
        )
    min_val = float(min_seconds)
    max_val = float(max_seconds)
    target_interval = round(random.SystemRandom().uniform(min_val, max_val), 3)

    doc = _read_sessions_readonly(ctx.host, sid)
    last_ts = _latest_top_level_dispatch_timestamp(doc)
    now_ts = time.time()
    elapsed: float | None = (
        round(max(0.0, now_ts - last_ts), 3) if last_ts is not None else None
    )

    if force:
        wait_seconds = target_interval
        reason = "forced_stagger_interval"
    elif last_ts is None:
        wait_seconds = 0.0
        reason = "first_dispatch_no_prior_session"
    elif elapsed is not None and elapsed >= target_interval:
        wait_seconds = 0.0
        reason = "interval_already_elapsed"
    else:
        wait_seconds = round(max(0.0, target_interval - (elapsed or 0.0)), 3)
        reason = "staggered_from_last_dispatch"

    slept_seconds = 0.0
    if not dry_run and wait_seconds > 0.0:
        time.sleep(wait_seconds)
        slept_seconds = wait_seconds

    return {
        "ok": True,
        "action": "dry_run" if dry_run else "paced",
        "session": sid,
        "min_interval_seconds": min_val,
        "max_interval_seconds": max_val,
        "target_interval_seconds": target_interval,
        "last_dispatch_timestamp": last_ts,
        "elapsed_since_last_dispatch_seconds": elapsed,
        "required_wait_seconds": wait_seconds,
        "slept_seconds": slept_seconds,
        "forced": force,
        "dry_run": dry_run,
        "reason": reason,
    }


def _list_active_worktree_slots(host: dlm_config.Host) -> list[dict[str, Any]]:
    wt_root = (host.cache_dir / WORKTREES_DIRNAME).resolve()
    if not wt_root.is_dir():
        return []
    active_slots: list[dict[str, Any]] = []
    for mfile in sorted(wt_root.glob("*/manifest.json")):
        try:
            data = json.loads(mfile.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
            continue
        run_id = str(data.get("run_id") or mfile.parent.name)
        slots = data.get("slots") or {}
        if not isinstance(slots, dict):
            continue
        for s_key in sorted(slots):
            rec = slots[s_key]
            if not isinstance(rec, dict):
                continue
            wt_p = Path(str(rec.get("worktree_path") or ""))
            if wt_p.is_dir() and (wt_p / ".git").exists():
                slot_entry: dict[str, Any] = {
                    "run_id": run_id,
                    "slot": str(rec.get("slot") or s_key),
                    "repo": str(rec.get("repo") or "."),
                    "branch": str(rec.get("branch") or ""),
                    "worktree_path": wt_p.resolve().as_posix(),
                }
                if rec.get("task_id"):
                    slot_entry["task_id"] = str(rec["task_id"])
                active_slots.append(slot_entry)
    return active_slots


def _task_has_isolated_worktree(
    host: dlm_config.Host, c: CandidateTask, active_wt_slots: list[dict[str, Any]]
) -> bool:
    valid_slot_names = {c.id}
    if c.source == "dlm" and c.epic_id and c.task_id:
        valid_slot_names.update(
            {
                f"{c.epic_id}_{c.task_id}",
                f"{c.epic_id}-{c.task_id}",
                f"{c.epic_id}.{c.task_id}",
            }
        )
    matched_repos: set[str] = set()
    for s in active_wt_slots:
        s_tid = str(s.get("task_id") or "").strip()
        s_slot = str(s.get("slot") or "").strip()
        if (s_tid and s_tid == c.id) or s_slot in valid_slot_names:
            matched_repos.add(str(s.get("repo") or "."))
    if not matched_repos:
        return False
    if c.multi_repo:
        return all(r in matched_repos for r in c.repos)
    if c.repo != "." and (host.root / c.repo / ".git").exists():
        return c.repo in matched_repos
    return "." in matched_repos or c.repo in matched_repos


def parse_porcelain_z(raw: bytes) -> list[str]:
    """Parse ``git status --porcelain=v1 -z -uall`` accurately (including renames and spaces)."""
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    changed: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        xy = entry[:2].decode("ascii", errors="replace")
        path_str = entry[3:].decode("utf-8", errors="replace")
        changed.append(dlm_paths.norm(path_str))
        if ("R" in xy or "C" in xy) and idx < len(tokens) and tokens[idx]:
            old_path = tokens[idx].decode("utf-8", errors="replace")
            idx += 1
            changed.append(dlm_paths.norm(old_path))
    return sorted({p for p in changed if p})


def parse_nul_paths(raw: bytes) -> list[str]:
    if not raw:
        return []
    return sorted(
        {
            dlm_paths.norm(tok.decode("utf-8", errors="replace"))
            for tok in raw.split(b"\x00")
            if tok
        }
    )


def _is_under_cache(host: dlm_config.Host, repo_root: Path, rel_in_repo: str) -> bool:
    abs_candidate = (repo_root / rel_in_repo).resolve()
    return host.is_in_cache_dir(abs_candidate)


def repo_dirty_files(
    host: dlm_config.Host, repo_root: Path, _prefix: str = "", _depth: int = 0
) -> list[str]:
    proc = run_git(
        repo_root,
        ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"],
    )
    if proc.returncode != 0:
        return []
    entries = parse_porcelain_z(proc.stdout)
    out: list[str] = []
    for p in entries:
        if _is_under_cache(host, repo_root, p):
            continue
        nested = repo_root / p
        if _depth < 4 and nested.is_dir() and (nested / ".git").exists():
            inner = repo_dirty_files(
                host, nested, _prefix=f"{_prefix}{p.rstrip('/')}/", _depth=_depth + 1
            )
            if inner:
                out.extend(inner)
            else:
                ptr_proc = run_git(
                    repo_root,
                    [
                        "status",
                        "--porcelain=v1",
                        "-z",
                        "-uall",
                        "--ignore-submodules=dirty",
                        "--",
                        p,
                    ],
                )
                if ptr_proc.returncode == 0 and ptr_proc.stdout:
                    out.append(dlm_paths.norm(f"{_prefix}{p}"))
        else:
            out.append(dlm_paths.norm(f"{_prefix}{p}"))
    return sorted(set(out))


# --------------------------------------------------------- candidate loading & DAG


def _split_code_and_doc_globs(
    host: dlm_config.Host, globs: list[str]
) -> tuple[list[str], list[str]]:
    code_globs: list[str] = []
    doc_globs: list[str] = []
    for g in globs:
        if dlm_order.is_doc_only_glob_or_path(host, g):
            doc_globs.append(g)
        else:
            code_globs.append(g)
    return code_globs, doc_globs


def _glob_repo(host: dlm_config.Host, pat: str) -> str:
    root = host.root.resolve()
    prefix = dlm_paths.literal_prefix(dlm_paths.norm(pat)).strip("/")
    if not prefix:
        return "."
    cur = root / prefix
    while cur != root and (cur == root or root in cur.parents):
        if cur.exists() and (cur / ".git").exists():
            return cur.relative_to(root).as_posix()
        cur = cur.parent
    return "."


def _infer_task_repos(
    host: dlm_config.Host, code_globs: list[str], all_globs: list[str]
) -> list[str]:
    basis = code_globs if code_globs else all_globs
    if not basis:
        return ["."]
    found = list(dict.fromkeys(_glob_repo(host, g) for g in basis))
    return found or ["."]


_REORDER_PAIR_RE = re.compile(r"(S\d+)\s*(?:→|->)\s*(S\d+)")


def _explicitly_blocked_task_ids(lg: dlm_model.Ledger) -> set[str]:
    """Return task IDs currently parked via ``dlm task block``.

    Ledgers written by the current ``dlm`` carry a structured ``explicit_block`` marker, which stays
    authoritative only while ``blocked_on`` still equals that single reason (readiness, regression, or
    handoff blocks overwrite ``blocked_on``). Tasks without the marker were blocked by an older ``dlm``;
    for those, fall back to replaying the event log (tracking auto-reorder renames).
    """
    structured: set[str] = set()
    legacy_candidates: list[dict[str, Any]] = []
    for t in lg.collection("S"):
        if t.get("status") != "blocked":
            continue
        marker = t.get("explicit_block")
        if marker is None:
            legacy_candidates.append(t)
        elif list(t.get("blocked_on") or []) == [marker]:
            structured.add(t["id"])
    if not legacy_candidates:
        return structured
    return structured | _legacy_event_blocked_ids(lg, legacy_candidates)


def _legacy_event_blocked_ids(
    lg: dlm_model.Ledger, candidates: list[dict[str, Any]]
) -> set[str]:
    exp_ids: set[str] = set()
    for ev in lg.data.get("events") or []:
        if not isinstance(ev, dict):
            continue
        cmd = str(ev.get("cmd") or "")
        note = str(ev.get("detail") or ev.get("note") or "")
        if cmd in {"auto-reorder", "topo-sort"}:
            pairs = _REORDER_PAIR_RE.findall(note)
            if pairs:
                id_map = {old_id: new_id for old_id, new_id in pairs}
                exp_ids = {id_map.get(tid, tid) for tid in exp_ids}
        elif cmd == "task block":
            tid = note.split("：", 1)[0].split(":", 1)[0].strip()
            if tid:
                exp_ids.add(tid)
        elif cmd in {"task start", "close"}:
            tid = note.split(" ", 1)[0].strip()
            exp_ids.discard(tid)
        elif cmd == "reopen":
            for tok in note.split():
                if tok.startswith("S") and tok[1:].isdigit():
                    exp_ids.discard(tok)
    return {t["id"] for t in candidates if t["id"] in exp_ids}


def _is_valid_split_parent(ho: dlm_handoff.Handoff, finding: dict[str, Any]) -> bool:
    if finding.get("status") != "split":
        return False
    children = list(finding.get("children") or [])
    return bool(children) and all(ho.find(str(cid)) is not None for cid in children)


def _collect_unresolved_handoffs(
    host: dlm_config.Host,
    ledgers: list[dlm_model.Ledger],
    *,
    workspace_wide: bool,
) -> list[dict[str, Any]]:
    """Collect deduplicated unresolved ``_handoffs/`` items.

    - When ``workspace_wide`` is False (``--epic`` specified), returns deduplicated unresolved
      items scoped strictly to ``ledgers``.
    - When ``workspace_wide`` is True (``--epic`` omitted), returns all unresolved items matched
      by active Epics plus any unassigned or non-active-Epic unresolved findings across ``_handoffs/``.
    """
    all_handoffs = dlm_handoff.load_all_handoffs(host)
    if not all_handoffs:
        return []

    l_cache: dict[str, dlm_model.Ledger | None] = {lg.epic_id: lg for lg in ledgers}
    h_cache: dict[str, dlm_handoff.Handoff] = {ho.id: ho for ho in all_handoffs}
    ok_g, dirty_files, _ = dlm_scope.git_changes(host.root)
    git_dirty = dirty_files if ok_g else []

    finding_by_ref: dict[str, tuple[dlm_handoff.Handoff, dict[str, Any]]] = {}
    for ho in all_handoffs:
        for f in ho.findings:
            fid = str(f.get("id") or "").strip()
            if fid:
                finding_by_ref[f"{ho.id}/{fid}"] = (ho, f)

    meta_cache: dict[str, dict[str, Any]] = {}

    def get_meta(ref: str) -> dict[str, Any]:
        if ref in meta_cache:
            return meta_cache[ref]
        pair = finding_by_ref.get(ref)
        if pair is None:
            empty_meta: dict[str, Any] = {
                "source_epic": None,
                "target_epic": None,
                "accepted_task": None,
                "paths": [],
                "ready": True,
                "waiting_on": [],
                "_owner_ranks": {},
            }
            meta_cache[ref] = empty_meta
            return empty_meta
        ho_obj, f_obj = pair
        acc = f_obj.get("accepted_by") or {}
        acc_epic = str(acc.get("epic") or "").strip()
        tgt_epic = str(f_obj.get("target_epic") or "").strip()
        src_epic = str(f_obj.get("source_epic") or "").strip()
        eff_target = acc_epic or tgt_epic
        f_paths = [
            dlm_paths.norm(str(p))
            for p in (f_obj.get("paths") or [])
            if p and str(p).strip()
        ]
        if _is_valid_split_parent(ho_obj, f_obj):
            w_ok, w_reasons = True, []
        else:
            w_ok, w_reasons = dlm_handoff.evaluate_wait_for(
                host,
                ho_obj,
                f_obj,
                handoff_cache=h_cache,
                ledger_cache=l_cache,
                git_dirty_cache=git_dirty,
            )
        # Match dlm_handoff.epic_close_handoff_blockers precedence:
        # accepted_by.epic (3) > target_epic (2) > unrouted source_epic (1) > indirect verifies/path hit (0)
        owner_ranks: dict[str, int] = {}
        if src_epic and not tgt_epic and not acc_epic:
            owner_ranks[src_epic] = 1
        if tgt_epic:
            owner_ranks[tgt_epic] = 2
        if acc_epic:
            owner_ranks[acc_epic] = 3
        computed = {
            "source_epic": src_epic or None,
            "target_epic": eff_target or None,
            "accepted_task": str(acc.get("task") or "").strip() or None,
            "paths": f_paths,
            "ready": w_ok,
            "waiting_on": w_reasons,
            "_owner_ranks": owner_ranks,
        }
        meta_cache[ref] = computed
        return computed

    by_ref: dict[str, dict[str, Any]] = {}

    for lg in ledgers:
        eid = lg.epic_id
        blockers, reminders = dlm_handoff.epic_close_handoff_blockers(host, lg)
        for item in [*blockers, *reminders]:
            ref = str(item["ref"])
            meta = get_meta(ref)
            rank = int(meta["_owner_ranks"].get(eid, 0))
            existing = by_ref.get(ref)
            if existing is None:
                by_ref[ref] = {
                    "epic": eid,
                    "matched_epics": [eid],
                    **item,
                    "source_epic": meta["source_epic"],
                    "target_epic": meta["target_epic"],
                    "accepted_task": meta["accepted_task"],
                    "paths": meta["paths"],
                    "ready": meta["ready"],
                    "waiting_on": meta["waiting_on"],
                    "_primary_rank": rank,
                }
            else:
                if eid not in existing["matched_epics"]:
                    existing["matched_epics"].append(eid)
                if rank > existing["_primary_rank"]:
                    existing["epic"] = eid
                    existing["reason"] = item["reason"]
                    existing["_primary_rank"] = rank

    # Surface remaining unresolved findings:
    # - In workspace_wide mode: all unresolved leaf (or broken-split) findings not matched by active Epics.
    # - In --epic mode: broken-split findings directly owned by a requested Epic (skipped by epic_close_handoff_blockers).
    for ho in all_handoffs:
        for f in ho.findings:
            if _is_valid_split_parent(ho, f):
                continue
            fid = str(f.get("id") or "").strip()
            if not fid:
                continue
            ref = f"{ho.id}/{fid}"
            if ref in by_ref:
                continue
            dst = dlm_handoff.derived_finding_status(host, ho, f, ledger_cache=l_cache)
            if dst in dlm_handoff.NON_BLOCKING_DERIVED_STATUS:
                continue

            meta = get_meta(ref)
            if not workspace_wide:
                ranked_req = [
                    (meta["_owner_ranks"][lg.epic_id], idx, lg.epic_id)
                    for idx, lg in enumerate(ledgers)
                    if meta["_owner_ranks"].get(lg.epic_id, 0) > 0
                ]
                if not ranked_req:
                    continue
                best_rank, _, primary_req = max(ranked_req, key=lambda x: (x[0], -x[1]))
                hit_req = [x[2] for x in ranked_req]
                by_ref[ref] = {
                    "epic": primary_req,
                    "matched_epics": hit_req,
                    "ref": ref,
                    "external_code": f.get("external_code", ""),
                    "severity": f.get("severity", ""),
                    "blocking": bool(f.get("blocking", True)),
                    "status": dst,
                    "title": f.get("title", ""),
                    "reason": f"异常拆分条目关联 {primary_req}（当前 {dst}）",
                    "source_epic": meta["source_epic"],
                    "target_epic": meta["target_epic"],
                    "accepted_task": meta["accepted_task"],
                    "paths": meta["paths"],
                    "ready": meta["ready"],
                    "waiting_on": meta["waiting_on"],
                    "_primary_rank": best_rank,
                }
                continue

            acc = f.get("accepted_by") or {}
            acc_epic = str(acc.get("epic") or "").strip()
            tgt_epic = str(f.get("target_epic") or "").strip()
            src_epic = str(f.get("source_epic") or "").strip()
            if acc_epic:
                t_lg = dlm_handoff.load_ledger_cached(host, acc_epic, l_cache)
                task_lbl = str(acc.get("task") or "?")
                if t_lg is None:
                    reason = f"已承接至 {acc_epic}/{task_lbl}，但目标账本不存在或无法解析（当前 {dst}）"
                else:
                    ep_st = str(t_lg.epic.get("status") or "unknown")
                    reason = f"已承接至非活跃 Epic {acc_epic}[{ep_st}]/{task_lbl} 且尚未闭环（当前 {dst}）"
                primary_epic: str | None = acc_epic
            elif tgt_epic:
                t_lg = dlm_handoff.load_ledger_cached(host, tgt_epic, l_cache)
                if t_lg is None:
                    reason = f"已路由至不存在的 Epic {tgt_epic}（当前 {dst}）"
                else:
                    ep_st = str(t_lg.epic.get("status") or "unknown")
                    reason = f"已路由至非活跃 Epic {tgt_epic}[{ep_st}] 且尚未闭环（当前 {dst}）"
                primary_epic = tgt_epic
            else:
                if src_epic:
                    s_lg = dlm_handoff.load_ledger_cached(host, src_epic, l_cache)
                    s_lbl = (
                        f"{src_epic}[{s_lg.epic.get('status')}]"
                        if s_lg is not None
                        else src_epic
                    )
                    reason = f"未分配 target_epic（源 Epic {s_lbl}，当前 {dst}，待全局分诊收口）"
                else:
                    reason = f"未分配 target_epic（当前 {dst}，待全局分诊收口）"
                primary_epic = None

            by_ref[ref] = {
                "epic": primary_epic,
                "matched_epics": [],
                "ref": ref,
                "external_code": f.get("external_code", ""),
                "severity": f.get("severity", ""),
                "blocking": bool(f.get("blocking", True)),
                "status": dst,
                "title": f.get("title", ""),
                "reason": reason,
                "source_epic": meta["source_epic"],
                "target_epic": meta["target_epic"],
                "accepted_task": meta["accepted_task"],
                "paths": meta["paths"],
                "ready": meta["ready"],
                "waiting_on": meta["waiting_on"],
                "_primary_rank": 0,
            }

    results: list[dict[str, Any]] = []
    for item in by_ref.values():
        cleaned = {k: v for k, v in item.items() if not k.startswith("_")}
        results.append(cleaned)
    return results


def _load_dlm_candidates(
    host: dlm_config.Host,
    epic_filters: list[str] | None,
) -> tuple[
    list[CandidateTask],
    dict[str, set[str]],
    list[dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    list[str],
]:
    """Return ``(candidates, active_epic_tasks_by_epic, handoff_items, raw_epic_tasks, terminal_ids)``."""
    ledgers: list[dlm_model.Ledger] = []
    try:
        if epic_filters:
            seen_eids: set[str] = set()
            for ref in epic_filters:
                lg = dlm_model.Ledger.load(host, ref)
                if lg.epic_id not in seen_eids:
                    seen_eids.add(lg.epic_id)
                    ledgers.append(lg)
        else:
            for d in dlm_model.epic_dirs(host):
                if not (d / dlm_model.LEDGER).is_file():
                    continue
                lg = dlm_model.Ledger.load(host, d)
                if lg.epic.get("status") == "active":
                    ledgers.append(lg)
        handoff_summary = _collect_unresolved_handoffs(
            host,
            ledgers,
            workspace_wide=not bool(epic_filters),
        )
    except dlm_config.DlmUsageError as exc:
        raise HubUsageError(str(exc)) from exc
    except (dlm_config.DlmError, ValueError) as exc:
        raise HubError(str(exc)) from exc

    ledger_by_id = {lg.epic_id: lg for lg in ledgers}
    candidates: list[CandidateTask] = []
    active_by_epic: dict[str, set[str]] = {}
    raw_epic_tasks: dict[str, list[dict[str, Any]]] = {}
    terminal_ids: list[str] = []

    for lg in ledgers:
        eid = lg.epic_id
        ep_status = str(lg.epic.get("status") or "active")
        epic_cs_probs = (
            dlm_invariants.epic_cold_start_problems(lg)
            if dlm_invariants.cold_start_required(host)
            else []
        )
        tasks_list = lg.collection("S")
        raw_epic_tasks[eid] = tasks_list
        explicitly_blocked_ids = _explicitly_blocked_task_ids(lg)
        active_by_epic[eid] = (
            {
                t["id"]
                for t in tasks_list
                if t.get("status") == "active" and not t.get("adopted")
            }
            if ep_status == "active"
            else set()
        )

        for idx, t in enumerate(tasks_list):
            st = str(t.get("status") or "draft")
            tid = t["id"]
            uid = f"{eid}/{tid}"
            if st in TERMINAL_TASK_STATES:
                terminal_ids.append(uid)
                continue
            t_kind = str(t.get("kind") or "deliver").strip().lower() or "deliver"
            is_tail = bool(t.get("handoff_tail"))
            is_adopted = bool(t.get("adopted"))
            boundary = t.get("boundary") or {}
            w_globs = [
                dlm_paths.validate_pattern(p)
                for p in (boundary.get("write") or [])
                if p and str(p).strip()
            ]
            g_globs = [
                dlm_paths.validate_pattern(p)
                for p in (boundary.get("generated") or [])
                if p and str(p).strip()
            ]
            all_globs = list(dict.fromkeys([*w_globs, *g_globs]))
            is_read_only = t_kind == "investigation" and len(all_globs) == 0
            code_globs, doc_globs = _split_code_and_doc_globs(host, all_globs)

            # Pre-start public layer gate check (mirrors dlm.py cmd_task_start)
            pub_hits = dlm_render.static_public_layers(host, boundary)
            unjustified = [
                layer
                for layer in pub_hits
                if not [
                    j
                    for j in lg.collection("J")
                    if j.get("task") == tid
                    and j.get("layer") == layer
                    and dlm_invariants.user_decision(lg, j.get("decision")) is not None
                ]
            ]

            direct_deps: list[str] = []
            external_missing: list[str] = []
            unmet_readiness_missing = False

            if ep_status != "active":
                external_missing.append(
                    f"epic {eid} status is {ep_status!r} (activate via 'dlm epic status {eid} --set active' first)"
                )

            if dlm_invariants.cold_start_required(host) and not is_adopted:
                for cs_prob in [
                    *epic_cs_probs,
                    *dlm_invariants.task_cold_start_problems(lg, t),
                ]:
                    external_missing.append(f"cold-start incomplete (I16): {cs_prob}")

            # Check explicit `dlm task block` parking first (rename-aware across auto-reorder)
            if st == "blocked" and tid in explicitly_blocked_ids:
                reasons_str = "; ".join(
                    str(x) for x in (t.get("blocked_on") or ["blocked"])
                )
                external_missing.append(f"explicitly blocked: {reasons_str}")

            # Evaluate intra- and cross-Epic artifact needs against live artifact state (matching dlm_order.task_readiness)
            for need in t.get("needs") or []:
                art_ref = str(need.get("artifact") or "").strip()
                req_state = str(need.get("state") or "implemented")
                resolved = dlm_model.resolve_external(host, art_ref, lg)
                if resolved is None:
                    external_missing.append(f"{art_ref} (unresolved)")
                    unmet_readiness_missing = True
                    continue
                ext_lg, art_obj = resolved
                if dlm_order.artifact_ready(str(art_obj.get("state") or ""), req_state):
                    continue
                prod_tid = str(art_obj.get("producer") or "").strip()
                if ext_lg.epic_id in ledger_by_id and prod_tid:
                    prod_task = ledger_by_id[ext_lg.epic_id].find(prod_tid, "S")
                    dep_uid = f"{ext_lg.epic_id}/{prod_tid}"
                    if (
                        prod_task is not None
                        and prod_task.get("status") not in TERMINAL_TASK_STATES
                        and dep_uid != uid
                    ):
                        if dep_uid not in direct_deps:
                            direct_deps.append(dep_uid)
                        continue
                external_missing.append(
                    f"{art_ref} ({art_obj.get('state')} < {req_state})"
                )
                unmet_readiness_missing = True

            # Evaluate explicit `after` ordering (including handoff_tail exemption when upstream obligations left 'open')
            for prev_id in t.get("after") or []:
                prev_tid = str(prev_id or "").strip()
                if not prev_tid or prev_tid == tid:
                    continue
                prev_obj = lg.find(prev_tid, "S")
                if prev_obj is None or prev_obj.get("status") in TERMINAL_TASK_STATES:
                    continue
                if is_tail and prev_obj.get("status") == "blocked":
                    prev_obls = [
                        o for o in lg.collection("O") if o.get("owner") == prev_tid
                    ]
                    if prev_obls and all(
                        dlm_status.obligation_status(lg, o) != "open" for o in prev_obls
                    ):
                        continue
                dep_uid = f"{eid}/{prev_tid}"
                if dep_uid not in direct_deps:
                    direct_deps.append(dep_uid)

            ready_now, missing_reasons = dlm_order.task_readiness(lg, t)
            if not ready_now and not direct_deps and not unmet_readiness_missing:
                external_missing.extend(missing_reasons)
                unmet_readiness_missing = True

            inferred_repos = _infer_task_repos(host, code_globs, all_globs)
            candidates.append(
                CandidateTask(
                    id=uid,
                    title=str(t.get("title") or ""),
                    source="dlm",
                    status=st,
                    kind=t_kind,
                    epic_id=eid,
                    task_id=tid,
                    index_in_epic=idx,
                    depth=str(t.get("depth") or ""),
                    read_only=is_read_only,
                    repo=inferred_repos[0] if len(inferred_repos) == 1 else ".",
                    repos=inferred_repos,
                    multi_repo=(len(inferred_repos) > 1),
                    is_handoff_tail=is_tail,
                    adopted=is_adopted,
                    epic_active=(ep_status == "active"),
                    write_globs=w_globs,
                    generated_globs=g_globs,
                    code_globs=code_globs,
                    doc_globs=doc_globs,
                    unbounded_write_scope=(len(all_globs) == 0 and not is_read_only),
                    direct_deps=direct_deps,
                    external_missing=external_missing,
                    public_layer_blockers=unjustified,
                    unmet_readiness_missing=unmet_readiness_missing,
                )
            )
    return candidates, active_by_epic, handoff_summary, raw_epic_tasks, terminal_ids


def _require_str_list(entry: dict[str, Any], key: str, tid: str) -> list[str]:
    val = entry.get(key)
    if val is None:
        return []
    if not isinstance(val, list) or any(
        not isinstance(x, str) or not x.strip() for x in val
    ):
        raise HubUsageError(
            f"Task {tid!r}: field {key!r} must be a JSON list of non-empty strings"
        )
    return [x.strip() for x in val]


def _qualify_repo_glob(repo_rel: str, pattern: str) -> str:
    if repo_rel in {"", "."}:
        return pattern
    prefix = repo_rel.rstrip("/") + "/"
    if pattern == repo_rel or pattern.startswith(prefix):
        return pattern
    return dlm_paths.norm(prefix + pattern)


def _parse_manifest_raw(
    host: dlm_config.Host,
    raw: Any,
    *,
    external_known_ids: dict[str, str] | None = None,
) -> tuple[list[CandidateTask], list[str]]:
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        items = raw["tasks"]
    else:
        raise HubUsageError(
            "Manifest must be a JSON list of tasks or an object containing a 'tasks' list"
        )

    parsed_by_id: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise HubUsageError(f"Manifest entry #{idx} must be a JSON object")
        raw_tid = entry.get("id")
        if raw_tid is None or not isinstance(raw_tid, str) or not raw_tid.strip():
            raise HubUsageError(f"Manifest entry #{idx} is missing a non-empty 'id'")
        tid = raw_tid.strip()
        if CONTROL_CHAR_RE.search(tid):
            raise HubUsageError(
                f"Task {tid!r}: 'id' contains invalid control characters"
            )
        if tid in parsed_by_id:
            raise HubUsageError(f"Duplicate task id in manifest: {tid!r}")
        st_raw = entry.get("status")
        if st_raw is not None and not isinstance(st_raw, str):
            raise HubUsageError(f"Task {tid!r}: 'status' must be a string")
        st_check = str(st_raw or "ready").strip().lower()
        if st_check not in ALLOWED_MANIFEST_STATES:
            raise HubUsageError(
                f"Task {tid!r}: unsupported status {st_check!r} "
                f"(allowed: {', '.join(sorted(ALLOWED_MANIFEST_STATES))})"
            )
        kind_raw = entry.get("kind")
        if kind_raw is not None and not isinstance(kind_raw, str):
            raise HubUsageError(f"Task {tid!r}: 'kind' must be a string")
        kind_check = str(kind_raw or "deliver").strip().lower() or "deliver"
        if kind_check not in ALLOWED_MANIFEST_KINDS:
            raise HubUsageError(
                f"Task {tid!r}: unsupported kind {kind_check!r} "
                f"(allowed: {', '.join(sorted(ALLOWED_MANIFEST_KINDS))})"
            )
        ro_raw = entry.get("read_only")
        if ro_raw is not None and not isinstance(ro_raw, bool):
            raise HubUsageError(f"Task {tid!r}: 'read_only' must be a boolean")
        plj_raw = entry.get("public_layer_justified")
        if plj_raw is not None and not isinstance(plj_raw, bool):
            raise HubUsageError(
                f"Task {tid!r}: 'public_layer_justified' must be a boolean"
            )
        plc_raw = entry.get("public_layer_confirmation")
        if plc_raw is not None and (
            not isinstance(plc_raw, str)
            or not plc_raw.strip()
            or CONTROL_CHAR_RE.search(plc_raw)
        ):
            raise HubUsageError(
                f"Task {tid!r}: 'public_layer_confirmation' must be a non-empty verbatim user quote"
            )
        if plj_raw is True and plc_raw is None:
            raise HubUsageError(
                f"Task {tid!r}: public_layer_justified=true requires 'public_layer_confirmation' "
                "(verbatim user authorization quote); pass --public-layer-confirmation"
            )
        parsed_by_id[tid] = entry

    candidates: list[CandidateTask] = []
    terminal_ids: list[str] = []
    for tid, entry in parsed_by_id.items():
        st = str(entry.get("status") or "ready").strip().lower()
        t_kind = str(entry.get("kind") or "deliver").strip().lower() or "deliver"
        raw_writes = _require_str_list(entry, "write", tid)
        raw_gens = _require_str_list(entry, "generated", tid)
        raw_deps = _require_str_list(entry, "deps", tid)
        try:
            repo_rel = str(entry.get("repo") or ".").strip() or "."
            if repo_rel != ".":
                repo_rel = dlm_paths.validate_pattern(repo_rel)
                if any(ch in repo_rel for ch in ("*", "?", "[")):
                    raise ValueError(
                        f"repo must be a concrete directory path, not a glob: {repo_rel}"
                    )
            w_globs = [
                _qualify_repo_glob(repo_rel, dlm_paths.validate_pattern(p))
                for p in raw_writes
            ]
            g_globs = [
                _qualify_repo_glob(repo_rel, dlm_paths.validate_pattern(p))
                for p in raw_gens
            ]
        except ValueError as exc:
            raise HubUsageError(f"Task {tid!r}: {exc}") from exc

        all_globs = list(dict.fromkeys([*w_globs, *g_globs]))
        ro_explicit = entry.get("read_only")
        if ro_explicit is True and all_globs:
            raise HubUsageError(
                f"Task {tid!r}: read_only=true cannot be combined with non-empty write/generated globs"
            )
        is_read_only = (
            bool(ro_explicit)
            if ro_explicit is not None
            else (t_kind == "investigation" and len(all_globs) == 0)
        )
        for dep_id in raw_deps:
            if dep_id == tid:
                raise HubError(f"Dependency cycle detected in manifest: {tid} -> {tid}")

        if st in TERMINAL_TASK_STATES:
            terminal_ids.append(tid)
            continue

        code_globs, doc_globs = _split_code_and_doc_globs(host, all_globs)

        pub_hits = dlm_render.static_public_layers(
            host, {"write": w_globs, "generated": g_globs}
        )
        # Validated above: a true flag always carries the verbatim user authorization quote.
        justified_flag = entry.get("public_layer_justified") is True
        pub_blockers = [] if justified_flag else pub_hits

        direct_deps: list[str] = []
        external_missing: list[str] = []
        if st == "blocked":
            blk_reason = str(
                entry.get("blocked_reason") or "task status is 'blocked'"
            ).strip()
            external_missing.append(f"explicitly blocked: {blk_reason}")
        for dep_id in raw_deps:
            if dep_id in parsed_by_id:
                dep_status = (
                    str(parsed_by_id[dep_id].get("status") or "ready").strip().lower()
                )
            elif external_known_ids is not None and dep_id in external_known_ids:
                dep_status = str(external_known_ids[dep_id] or "ready").strip().lower()
            else:
                external_missing.append(f"missing prerequisite task {dep_id!r}")
                continue
            if dep_status in TERMINAL_TASK_STATES:
                continue
            if dep_id not in direct_deps:
                direct_deps.append(dep_id)

        if repo_rel != ".":
            task_repos = [repo_rel]
            eff_repo = repo_rel
        else:
            task_repos = _infer_task_repos(host, code_globs, all_globs)
            eff_repo = task_repos[0] if len(task_repos) == 1 else "."

        raw_depth_only = str(entry.get("depth") or "").strip()
        raw_tier_only = str(entry.get("tier") or "").strip()
        depth_str = raw_depth_only or raw_tier_only

        candidates.append(
            CandidateTask(
                id=tid,
                title=str(entry.get("title") or tid),
                source="manifest",
                status=st,
                kind=t_kind,
                depth=depth_str,
                tier=raw_tier_only,
                read_only=is_read_only,
                repo=eff_repo,
                repos=task_repos,
                multi_repo=(len(task_repos) > 1),
                logical_group=str(entry.get("logical_group") or "").strip(),
                notes=str(entry.get("notes") or "").strip(),
                origin_round=str(entry.get("origin_round") or "").strip(),
                write_globs=w_globs,
                generated_globs=g_globs,
                code_globs=code_globs,
                doc_globs=doc_globs,
                unbounded_write_scope=(len(all_globs) == 0 and not is_read_only),
                direct_deps=direct_deps,
                external_missing=external_missing,
                public_layer_blockers=pub_blockers,
                public_layer_confirmation=(
                    str(entry.get("public_layer_confirmation") or "").strip()
                    if justified_flag
                    else ""
                ),
            )
        )
    return candidates, terminal_ids


def _load_manifest_candidates(
    host: dlm_config.Host,
    manifest_path: Path,
    *,
    external_known_ids: dict[str, str] | None = None,
) -> tuple[list[CandidateTask], list[str]]:
    if not manifest_path.is_file():
        raise HubUsageError(f"Manifest file not found: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise HubUsageError(f"Invalid JSON in manifest {manifest_path}: {exc}") from exc
    return _parse_manifest_raw(host, raw, external_known_ids=external_known_ids)


def _resolve_manifest_file(
    ctx: HubContext, raw_manifest: Path, *, allow_create: bool = False
) -> Path:
    raw_m = raw_manifest.expanduser()
    if raw_m.is_absolute() or raw_m.is_file():
        return raw_m.resolve()
    ws_cand = (ctx.host.root / raw_m).resolve()
    if ws_cand.is_file() or allow_create:
        return ws_cand
    return raw_m.resolve()


@contextmanager
def manifest_file_lock(
    host: dlm_config.Host, manifest_path: Path, timeout_sec: float = 15.0
) -> Iterator[None]:
    digest = hashlib.sha1(
        str(manifest_path.resolve()).encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    try:
        with dlm_model.dlm_lock(
            host, f"dispatch_manifest_{digest}", timeout=timeout_sec
        ):
            yield
    except dlm_config.DlmError as exc:
        raise HubError(str(exc)) from exc


_AUTO_ID_PARSE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9._-]*?)(\d+)$")


def _next_manifest_task_id(
    existing_ids: set[str],
    ordered_ids: list[str],
    id_prefix: str | None = None,
) -> str:
    if id_prefix is not None:
        prefix = _require_clean_nonempty(id_prefix, "--id-prefix")
        if any(ch in prefix for ch in ("/", "\\", " ")):
            raise HubUsageError(
                f"Invalid --id-prefix {id_prefix!r}: slashes and spaces are not allowed"
            )
        matched_nums: list[tuple[int, int]] = []
        for eid in ordered_ids:
            if eid.startswith(prefix):
                tail = eid[len(prefix) :]
                if tail.isdigit():
                    matched_nums.append((int(tail), len(tail)))
        width = max((w for _, w in matched_nums), default=3)
        nxt = max((n for n, _ in matched_nums), default=0) + 1
    else:
        prefix = "T"
        width = 3
        for eid in reversed(ordered_ids):
            m = _AUTO_ID_PARSE_RE.fullmatch(eid)
            if m:
                prefix = m.group(1)
                width = len(m.group(2))
                break
        matched_nums = []
        for eid in ordered_ids:
            if eid.startswith(prefix):
                tail = eid[len(prefix) :]
                if tail.isdigit():
                    matched_nums.append((int(tail), len(tail)))
        if matched_nums:
            width = max(width, *(w for _, w in matched_nums))
            nxt = max(n for n, _ in matched_nums) + 1
        else:
            nxt = 1

    while True:
        cand = f"{prefix}{nxt:0{width}d}"
        if cand not in existing_ids:
            return cand
        nxt += 1


def _read_manifest_document(
    manifest_path: Path, *, allow_missing: bool
) -> tuple[Any, list[dict[str, Any]], bool]:
    if not manifest_path.exists():
        if not allow_missing:
            raise HubUsageError(f"Manifest file not found: {manifest_path}")
        doc: dict[str, Any] = {"tasks": []}
        return doc, doc["tasks"], True
    if not manifest_path.is_file():
        raise HubUsageError(f"Manifest path is not a file: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise HubUsageError(f"Invalid JSON in manifest {manifest_path}: {exc}") from exc
    if isinstance(raw, list):
        return raw, raw, False
    if isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        return raw, raw["tasks"], True
    raise HubUsageError(
        "Manifest must be a JSON list of tasks or an object containing a 'tasks' list"
    )


def _load_hybrid_dlm_for_validation(
    ctx: HubContext, epic_filters: list[str] | None
) -> tuple[list[CandidateTask], dict[str, str] | None]:
    if not epic_filters:
        return [], None
    if any(not str(e or "").strip() for e in epic_filters):
        raise HubUsageError("--epic identifier must not be empty")
    if not ctx.has_dlm:
        raise HubUsageError(
            f"--epic ({', '.join(epic_filters)}) requires a DLM workspace "
            f"(no {dlm_config.CONFIG_FILE} or knowledge directory found under {ctx.host.root})"
        )
    dlm_cands, _, _, _, dlm_terms = _load_dlm_candidates(ctx.host, epic_filters)
    known = {
        **{c.id: c.status for c in dlm_cands},
        **{tid: "done" for tid in dlm_terms},
    }
    return dlm_cands, known


def manifest_append(
    ctx: HubContext,
    *,
    manifest_path: Path,
    incoming_entries: list[dict[str, Any]],
    id_prefix: str | None = None,
    origin_round: str | None = None,
    replan: bool = False,
    strategy: str = "default",
    epic_filters: list[str] | None = None,
    max_parallel: int | None = None,
    session_id: str = DEFAULT_SESSION_ID,
    require_worker_profile: bool = False,
) -> dict[str, Any]:
    if not incoming_entries:
        raise HubUsageError(
            "manifest append requires at least one task via --from-json, --task, or --title"
        )
    round_val = (
        _require_clean_nonempty(origin_round, "--origin-round")
        if origin_round is not None
        else None
    )
    hybrid_dlm_cands, hybrid_known = _load_hybrid_dlm_for_validation(ctx, epic_filters)

    with manifest_file_lock(ctx.host, manifest_path):
        doc, tasks_list, is_dict_doc = _read_manifest_document(
            manifest_path, allow_missing=True
        )
        candidate_tasks_list = copy.deepcopy(tasks_list)
        # Validate existing tasks before appending so corrupted files fail closed cleanly
        if candidate_tasks_list:
            existing_cands, _ = _parse_manifest_raw(
                ctx.host,
                {"tasks": candidate_tasks_list},
                external_known_ids=hybrid_known,
            )
            _compute_dag_waves_and_ancestors([*hybrid_dlm_cands, *existing_cands])

        ordered_ids = [str(item["id"]).strip() for item in candidate_tasks_list]
        existing_id_set = set(ordered_ids)
        appended_ids: list[str] = []

        # Pre-validate and reserve all explicit IDs across incoming_entries so auto-generated IDs
        # never collide with an explicit ID supplied later in the same batch.
        explicit_incoming_ids: set[str] = set()
        for idx, raw_item in enumerate(incoming_entries):
            if not isinstance(raw_item, dict):
                raise HubUsageError(
                    f"Incoming task #{idx} must be a JSON object, got {type(raw_item).__name__}"
                )
            raw_id = raw_item.get("id")
            if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
                continue
            if not isinstance(raw_id, str):
                raise HubUsageError(
                    f"Incoming task #{idx}: 'id' must be a string when provided"
                )
            clean_id = _require_clean_nonempty(raw_id, f"task #{idx} id")
            if clean_id in existing_id_set or clean_id in explicit_incoming_ids:
                raise HubUsageError(
                    f"Duplicate task id in manifest append: {clean_id!r}"
                )
            explicit_incoming_ids.add(clean_id)

        reserved_id_set = set(existing_id_set) | explicit_incoming_ids

        for idx, raw_item in enumerate(incoming_entries):
            item = copy.deepcopy(raw_item)
            raw_id = item.get("id")
            if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
                gen_id = _next_manifest_task_id(
                    reserved_id_set, ordered_ids, id_prefix=id_prefix
                )
                item["id"] = gen_id
            else:
                item["id"] = _require_clean_nonempty(raw_id, f"task #{idx} id")

            tid = item["id"]
            if tid in existing_id_set:
                raise HubUsageError(f"Duplicate task id in manifest append: {tid!r}")
            item.setdefault("status", "ready")
            item.setdefault("title", tid)
            if round_val and not item.get("origin_round"):
                item["origin_round"] = round_val

            existing_id_set.add(tid)
            reserved_id_set.add(tid)
            ordered_ids.append(tid)
            appended_ids.append(tid)
            candidate_tasks_list.append(item)

        # Full schema, glob, and DAG cycle validation in memory BEFORE writing to disk
        merged_cands, _ = _parse_manifest_raw(
            ctx.host,
            {"tasks": candidate_tasks_list},
            external_known_ids=hybrid_known,
        )
        all_val_cands = [*hybrid_dlm_cands, *merged_cands]
        seen_val: set[str] = set()
        for c in all_val_cands:
            if c.id in seen_val:
                raise HubUsageError(
                    f"Duplicate candidate task ID across sources: {c.id}"
                )
            seen_val.add(c.id)
        _compute_dag_waves_and_ancestors(all_val_cands)

        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        out_payload: Any
        if is_dict_doc:
            out_doc = dict(doc)
            out_doc["tasks"] = candidate_tasks_list
            out_payload = out_doc
        else:
            out_payload = candidate_tasks_list
        text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
        try:
            dlm_model.atomic_write_text(manifest_path, text)
        except dlm_config.DlmError as exc:
            raise HubError(str(exc)) from exc

    res: dict[str, Any] = {
        "ok": True,
        "action": "appended",
        "manifest": manifest_path.as_posix(),
        "appended_ids": appended_ids,
        "total_tasks": len(candidate_tasks_list),
    }
    if replan:
        res["plan"] = build_dispatch_plan(
            ctx,
            strategy=strategy,
            epic_filters=epic_filters,
            manifest_path=manifest_path,
            max_parallel=max_parallel,
            session_id=session_id,
            require_worker_profile=require_worker_profile,
        )
    return res


def manifest_update(
    ctx: HubContext,
    *,
    manifest_path: Path,
    target_ids: list[str],
    status: str | None = None,
    blocked_reason: str | None = None,
    clear_blocked: bool = False,
    title: str | None = None,
    kind: str | None = None,
    read_only: bool | None = None,
    depth: str | None = None,
    tier: str | None = None,
    logical_group: str | None = None,
    public_layer_justified: bool | None = None,
    public_layer_confirmation: str | None = None,
    add_write: list[str] | None = None,
    remove_write: list[str] | None = None,
    add_generated: list[str] | None = None,
    remove_generated: list[str] | None = None,
    add_deps: list[str] | None = None,
    remove_deps: list[str] | None = None,
    notes: str | None = None,
    replan: bool = False,
    strategy: str = "default",
    epic_filters: list[str] | None = None,
    max_parallel: int | None = None,
    session_id: str = DEFAULT_SESSION_ID,
    require_worker_profile: bool = False,
) -> dict[str, Any]:
    norm_ids = [_require_clean_nonempty(x, "--id") for x in (target_ids or [])]
    if not norm_ids:
        raise HubUsageError("manifest update requires at least one --id")
    if title is not None and len(norm_ids) > 1:
        raise HubUsageError("--title can only be used with a single --id")
    if clear_blocked and status is not None and status.strip().lower() == "blocked":
        raise HubUsageError("--clear-blocked cannot be combined with --status blocked")
    if clear_blocked and blocked_reason is not None:
        raise HubUsageError("--clear-blocked cannot be combined with --blocked-reason")
    confirmation_val = (
        _require_clean_nonempty(public_layer_confirmation, "--public-layer-confirmation")
        if public_layer_confirmation is not None
        else None
    )
    if public_layer_justified is True and confirmation_val is None:
        raise HubUsageError(
            "--public-layer-justified true requires --public-layer-confirmation "
            "'<verbatim user authorization quote>'"
        )
    if public_layer_justified is False and confirmation_val is not None:
        raise HubUsageError(
            "--public-layer-confirmation cannot be combined with --public-layer-justified false"
        )
    if confirmation_val is not None and public_layer_justified is None:
        raise HubUsageError(
            "--public-layer-confirmation must be passed together with --public-layer-justified true"
        )
    has_mutation = any(
        [
            status is not None,
            blocked_reason is not None,
            clear_blocked,
            title is not None,
            kind is not None,
            read_only is not None,
            depth is not None,
            tier is not None,
            logical_group is not None,
            public_layer_justified is not None,
            bool(add_write),
            bool(remove_write),
            bool(add_generated),
            bool(remove_generated),
            bool(add_deps),
            bool(remove_deps),
            notes is not None,
        ]
    )
    if not has_mutation:
        raise HubUsageError("manifest update requires at least one field update flag")
    hybrid_dlm_cands, hybrid_known = _load_hybrid_dlm_for_validation(ctx, epic_filters)

    with manifest_file_lock(ctx.host, manifest_path):
        doc, tasks_list, is_dict_doc = _read_manifest_document(
            manifest_path, allow_missing=False
        )
        candidate_tasks_list = copy.deepcopy(tasks_list)
        by_id: dict[str, dict[str, Any]] = {}
        for idx, item in enumerate(candidate_tasks_list):
            if not isinstance(item, dict) or not str(item.get("id") or "").strip():
                raise HubUsageError(
                    f"Manifest entry #{idx} is malformed or missing 'id'"
                )
            by_id[str(item["id"]).strip()] = item

        missing = [tid for tid in norm_ids if tid not in by_id]
        if missing:
            raise HubError(
                f"Task id(s) not found in manifest {manifest_path}: {', '.join(missing)}"
            )

        for tid in norm_ids:
            entry = by_id[tid]
            if status is not None:
                st_norm = status.strip().lower()
                if st_norm not in ALLOWED_MANIFEST_STATES:
                    raise HubUsageError(f"Unsupported --status {status!r}")
                entry["status"] = st_norm
                if st_norm != "blocked" and blocked_reason is None:
                    entry.pop("blocked_reason", None)
            if clear_blocked:
                entry.pop("blocked_reason", None)
                if (
                    str(entry.get("status") or "").strip().lower() == "blocked"
                    and status is None
                ):
                    entry["status"] = "ready"
            if blocked_reason is not None:
                entry["blocked_reason"] = _require_clean_nonempty(
                    blocked_reason, "--blocked-reason"
                )
            if title is not None:
                entry["title"] = _require_clean_nonempty(title, "--title")
            if kind is not None:
                k_norm = kind.strip().lower()
                if k_norm not in ALLOWED_MANIFEST_KINDS:
                    raise HubUsageError(f"Unsupported --kind {kind!r}")
                entry["kind"] = k_norm
            if read_only is not None:
                entry["read_only"] = bool(read_only)
            if depth is not None:
                entry["depth"] = depth.strip()
            if tier is not None:
                entry["tier"] = tier.strip()
            if logical_group is not None:
                entry["logical_group"] = logical_group.strip()
            if public_layer_justified is True:
                entry["public_layer_justified"] = True
                entry["public_layer_confirmation"] = confirmation_val
            elif public_layer_justified is False:
                entry["public_layer_justified"] = False
                entry.pop("public_layer_confirmation", None)
            if notes is not None:
                entry["notes"] = notes.strip()

            repo_rel = str(entry.get("repo") or ".").strip() or "."
            try:
                if repo_rel != ".":
                    repo_rel = dlm_paths.validate_pattern(repo_rel)
            except ValueError as exc:
                raise HubUsageError(f"Task {tid!r}: {exc}") from exc

            for field_key, adds, removes, is_glob_field in (
                ("write", add_write, remove_write, True),
                ("generated", add_generated, remove_generated, True),
                ("deps", add_deps, remove_deps, False),
            ):
                if not adds and not removes:
                    continue
                cur_vals = _require_str_list(entry, field_key, tid)
                if is_glob_field:
                    try:
                        rm_norms = {
                            dlm_paths.validate_pattern(
                                _require_clean_nonempty(r, f"--remove-{field_key}")
                            )
                            for r in (removes or [])
                        }
                        rm_qual = {_qualify_repo_glob(repo_rel, rn) for rn in rm_norms}
                        kept_vals: list[str] = []
                        seen_qual: set[str] = set()
                        for v in cur_vals:
                            vn = dlm_paths.validate_pattern(v)
                            vq = _qualify_repo_glob(repo_rel, vn)
                            if vn in rm_norms or vq in rm_norms or vq in rm_qual:
                                continue
                            if vq not in seen_qual:
                                kept_vals.append(vn)
                                seen_qual.add(vq)
                        for a in adds or []:
                            an = dlm_paths.validate_pattern(
                                _require_clean_nonempty(a, f"--add-{field_key}")
                            )
                            aq = _qualify_repo_glob(repo_rel, an)
                            if aq not in seen_qual:
                                kept_vals.append(an)
                                seen_qual.add(aq)
                    except ValueError as exc:
                        raise HubUsageError(f"Task {tid!r}: {exc}") from exc
                    entry[field_key] = kept_vals
                else:
                    rm_set = {
                        _require_clean_nonempty(r, f"--remove-{field_key}")
                        for r in (removes or [])
                    }
                    cur_vals = [v for v in cur_vals if v not in rm_set]
                    for a in adds or []:
                        a_clean = _require_clean_nonempty(a, f"--add-{field_key}")
                        if a_clean not in cur_vals:
                            cur_vals.append(a_clean)
                    entry[field_key] = cur_vals

        updated_cands, _ = _parse_manifest_raw(
            ctx.host,
            {"tasks": candidate_tasks_list},
            external_known_ids=hybrid_known,
        )
        all_val_cands = [*hybrid_dlm_cands, *updated_cands]
        seen_val = set()
        for c in all_val_cands:
            if c.id in seen_val:
                raise HubUsageError(
                    f"Duplicate candidate task ID across sources: {c.id}"
                )
            seen_val.add(c.id)
        _compute_dag_waves_and_ancestors(all_val_cands)

        out_payload: Any
        if is_dict_doc:
            out_doc = dict(doc)
            out_doc["tasks"] = candidate_tasks_list
            out_payload = out_doc
        else:
            out_payload = candidate_tasks_list
        text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
        try:
            dlm_model.atomic_write_text(manifest_path, text)
        except dlm_config.DlmError as exc:
            raise HubError(str(exc)) from exc

    res = {
        "ok": True,
        "action": "updated",
        "manifest": manifest_path.as_posix(),
        "updated_ids": list(dict.fromkeys(norm_ids)),
    }
    if replan:
        res["plan"] = build_dispatch_plan(
            ctx,
            strategy=strategy,
            epic_filters=epic_filters,
            manifest_path=manifest_path,
            max_parallel=max_parallel,
            session_id=session_id,
            require_worker_profile=require_worker_profile,
        )
    return res


def _compute_dag_waves_and_ancestors(
    candidates: list[CandidateTask],
) -> dict[str, set[str]]:
    by_id = {c.id: c for c in candidates}
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs_cycle(uid: str) -> list[str] | None:
        state[uid] = 1
        stack.append(uid)
        for dep in by_id[uid].direct_deps:
            if dep not in by_id:
                continue
            st = state.get(dep, 0)
            if st == 1:
                idx = stack.index(dep)
                return [*stack[idx:], dep]
            if st == 0:
                hit = dfs_cycle(dep)
                if hit is not None:
                    return hit
        stack.pop()
        state[uid] = 2
        return None

    for c in candidates:
        if state.get(c.id, 0) == 0:
            cyc = dfs_cycle(c.id)
            if cyc is not None:
                # Reverse stack segment so producer -> consumer direction reads naturally
                raise HubError(
                    f"Task dependency cycle detected: {' -> '.join(reversed(cyc))}"
                )

    ancestors: dict[str, set[str]] = {}
    waves: dict[str, int] = {}

    def solve(uid: str) -> tuple[int, set[str]]:
        if uid in waves:
            return waves[uid], ancestors[uid]
        c = by_id[uid]
        anc: set[str] = set()
        max_dep_wave = 0
        for dep in c.direct_deps:
            if dep in by_id:
                dw, d_anc = solve(dep)
                max_dep_wave = max(max_dep_wave, dw)
                anc.add(dep)
                anc.update(d_anc)
        w = 1 + max_dep_wave
        waves[uid] = w
        ancestors[uid] = anc
        c.dag_wave = w
        return w, anc

    for c in candidates:
        solve(c.id)
    return ancestors


def _cross_task_layer_coupling(
    host: dlm_config.Host,
    a: CandidateTask,
    b: CandidateTask,
) -> str | None:
    a_globs = a.all_write_globs
    b_globs = b.all_write_globs
    if not a_globs or not b_globs:
        return None
    for rule in host.policy.get("layer_coupling_rules") or []:
        sides = rule.get("sides") or []
        if len(sides) < 2:
            continue
        side_a_hits = [
            idx
            for idx, side_globs in enumerate(sides)
            if any(
                dlm_paths.patterns_overlap(ag, sg)
                for ag in a_globs
                for sg in (side_globs or [])
            )
        ]
        side_b_hits = [
            idx
            for idx, side_globs in enumerate(sides)
            if any(
                dlm_paths.patterns_overlap(bg, sg)
                for bg in b_globs
                for sg in (side_globs or [])
            )
        ]
        if any(ia != ib for ia in side_a_hits for ib in side_b_hits):
            return str(rule.get("name") or "layer_coupling")
    return None


def _classify_pair_conflict(
    host: dlm_config.Host,
    a: CandidateTask,
    b: CandidateTask,
    ancestors: dict[str, set[str]],
) -> dict[str, Any] | None:
    if a.id in ancestors.get(b.id, set()):
        return {
            "task_a": a.id,
            "task_b": b.id,
            "kind": "dag_dependency",
            "detail": f"{b.id} depends on {a.id}",
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": True,
            "overlap_risk": "prerequisite",
        }
    if b.id in ancestors.get(a.id, set()):
        return {
            "task_a": b.id,
            "task_b": a.id,
            "kind": "dag_dependency",
            "detail": f"{a.id} depends on {b.id}",
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": True,
            "overlap_risk": "prerequisite",
        }
    if a.logical_group and a.logical_group == b.logical_group:
        return {
            "task_a": a.id,
            "task_b": b.id,
            "kind": "logical_coupling",
            "detail": f"shared logical_group={a.logical_group!r}",
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": True,
            "overlap_risk": "semantic_coupling",
        }
    coupled_rule = _cross_task_layer_coupling(host, a, b)
    if coupled_rule is not None:
        return {
            "task_a": a.id,
            "task_b": b.id,
            "kind": "layer_coupling",
            "detail": f"cross-layer coupling rule {coupled_rule!r}",
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": True,
            "overlap_risk": "semantic_coupling",
        }
    if a.unbounded_write_scope or b.unbounded_write_scope:
        missing_who = ", ".join(x.id for x in (a, b) if x.unbounded_write_scope)
        return {
            "task_a": a.id,
            "task_b": b.id,
            "kind": "unknown_write_scope",
            "detail": f"undeclared empty write/generated scope on {missing_who}",
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": False,
            "overlap_risk": "high_unknown_scope",
        }

    a_code_set = set(a.code_globs)
    b_code_set = set(b.code_globs)
    code_overlap_set: set[str] = set()
    doc_overlap_set: set[str] = set()
    for ga in a.all_write_globs:
        for gb in b.all_write_globs:
            if not dlm_paths.patterns_overlap(ga, gb):
                continue
            label = f"{ga} <-> {gb}" if ga != gb else ga
            if ga in a_code_set and gb in b_code_set:
                code_overlap_set.add(label)
            else:
                doc_overlap_set.add(label)

    if code_overlap_set:
        code_overlaps = sorted(code_overlap_set)
        return {
            "task_a": a.id,
            "task_b": b.id,
            "kind": "code_write_overlap",
            "detail": "; ".join(code_overlaps[:4]),
            "overlapping_globs": code_overlaps,
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": False,
            "overlap_risk": "medium_code_overlap",
        }

    if doc_overlap_set:
        doc_overlaps = sorted(doc_overlap_set)
        return {
            "task_a": a.id,
            "task_b": b.id,
            "kind": "doc_write_overlap",
            "detail": "; ".join(doc_overlaps[:4]),
            "overlapping_globs": doc_overlaps,
            "blocks_default_parallel": True,
            "blocks_aggressive_parallel": False,
            "overlap_risk": "low_doc_overlap",
        }
    return None


def _compute_dlm_start_flags(
    host: dlm_config.Host,
    task: CandidateTask,
    batch_peers_before: list[CandidateTask],
    deferred_earlier_in_epic: set[tuple[str, int]],
    remaining_active_by_epic: dict[str, set[str]],
    finished_task_uids: set[str],
) -> list[str]:
    if task.source != "dlm" or task.status == "active":
        return []
    flags: list[str] = []
    eid = task.epic_id
    prior_same_epic_active = bool(
        remaining_active_by_epic.get(eid, set()) - {task.task_id}
    ) or any(p.source == "dlm" and p.epic_id == eid for p in batch_peers_before)
    if prior_same_epic_active:
        flags.append("--allow-parallel")
    else:
        cross_batch_overlap = any(
            peer.source == "dlm"
            and peer.epic_id != eid
            and any(
                dlm_paths.patterns_overlap(mg, og)
                for mg in task.code_globs
                for og in peer.code_globs
            )
            for peer in batch_peers_before
        )
        cross_existing_overlap = any(
            f"{ce}/{cs}" not in finished_task_uids
            for ce, cs, _ in dlm_order.cross_epic_active_overlaps(
                host, eid, task.all_write_globs
            )
        )
        if cross_batch_overlap or cross_existing_overlap:
            flags.append("--allow-parallel")

    has_unstarted_ready_before = not task.adopted and any(
        d_eid == eid and d_idx < task.index_in_epic
        for d_eid, d_idx in deferred_earlier_in_epic
    )
    if has_unstarted_ready_before:
        flags.append("--allow-out-of-order")
    return flags


def build_dispatch_plan(
    ctx: HubContext,
    *,
    strategy: str = "default",
    epic_filters: list[str] | None = None,
    manifest_path: Path | None = None,
    max_parallel: int | None = None,
    session_id: str = DEFAULT_SESSION_ID,
    require_worker_profile: bool = False,
) -> dict[str, Any]:
    if strategy not in {"default", "aggressive"}:
        raise HubUsageError(
            f"Unsupported strategy {strategy!r}: choose 'default' or 'aggressive'"
        )
    if max_parallel is not None and max_parallel <= 0:
        raise HubUsageError("--max-parallel must be a positive integer")
    effective_max_parallel = (
        max_parallel
        if max_parallel is not None
        else (DEFAULT_AGGRESSIVE_MAX_PARALLEL if strategy == "aggressive" else None)
    )
    worker_profile = profile_load(ctx, session_id=session_id)
    if require_worker_profile and not worker_profile["configured"]:
        raise HubError(
            f"Worker execution profile (model + thinking_depth) is not confirmed for session {worker_profile['session']!r}; "
            "confirm with the user first and run 'dispatch_hub.py profile set --model ... --thinking-depth ... --confirmation ...'"
        )
    effective_carrier = worker_profile["carrier"] or DEFAULT_CARRIER
    subagent_downgrade_allowed = (
        effective_carrier == "subagent"
        and bool(worker_profile.get("carrier_downgrade_confirmation"))
    )

    host = ctx.host
    session_reg = _read_sessions_readonly(host, session_id)
    active_bindings: dict[str, dict[str, Any]] = session_reg["active_bindings"]
    dlm_candidates: list[CandidateTask] = []
    dlm_terminal_ids: list[str] = []
    active_by_epic: dict[str, set[str]] = {}
    handoff_summary: list[dict[str, Any]] = []
    raw_epic_tasks: dict[str, list[dict[str, Any]]] = {}

    if epic_filters:
        if any(not str(e or "").strip() for e in epic_filters):
            raise HubUsageError("--epic identifier must not be empty")
        if not ctx.has_dlm:
            raise HubUsageError(
                f"--epic ({', '.join(epic_filters)}) requires a DLM workspace "
                f"(no {dlm_config.CONFIG_FILE} or knowledge directory found under {host.root})"
            )

    use_dlm = ctx.has_dlm and (manifest_path is None or bool(epic_filters))
    if use_dlm:
        (
            dlm_candidates,
            active_by_epic,
            handoff_summary,
            raw_epic_tasks,
            dlm_terminal_ids,
        ) = _load_dlm_candidates(host, epic_filters)

    dlm_known_for_hybrid: dict[str, str] | None = None
    if use_dlm:
        dlm_known_for_hybrid = {
            **{c.id: c.status for c in dlm_candidates},
            **{tid: "done" for tid in dlm_terminal_ids},
        }

    manifest_candidates: list[CandidateTask] = []
    manifest_terminal_ids: list[str] = []
    if manifest_path is not None:
        manifest_candidates, manifest_terminal_ids = _load_manifest_candidates(
            host, manifest_path, external_known_ids=dlm_known_for_hybrid
        )

    if use_dlm and manifest_path is not None:
        mode = "hybrid"
    elif manifest_path is not None:
        mode = "manifest"
    else:
        mode = "dlm"

    completed_task_ids = list(
        dict.fromkeys([*dlm_terminal_ids, *manifest_terminal_ids])
    )
    seen_ids: set[str] = set()
    all_candidates: list[CandidateTask] = []
    for c in [*dlm_candidates, *manifest_candidates]:
        if c.id in seen_ids:
            raise HubUsageError(f"Duplicate candidate task ID across sources: {c.id}")
        seen_ids.add(c.id)
        all_candidates.append(c)

    ancestors = _compute_dag_waves_and_ancestors(all_candidates)
    active_wt_slots = _list_active_worktree_slots(host)

    # Propagate pre-start blockers transitively: if an ancestor is blocked pre-start, downstream waits on it
    blocked_ids = {c.id for c in all_candidates if c.pre_start_blocked}
    changed = True
    while changed:
        changed = False
        for c in all_candidates:
            if c.id in blocked_ids:
                continue
            blocked_deps = [d for d in c.direct_deps if d in blocked_ids]
            if blocked_deps:
                c.external_missing.append(
                    f"upstream blocked pre-start: {', '.join(blocked_deps)}"
                )
                blocked_ids.add(c.id)
                changed = True

    schedulable = [
        c for c in all_candidates if c.id not in blocked_ids or c.is_in_flight
    ]
    pre_start_blocked_list = [
        c for c in all_candidates if c.id in blocked_ids and not c.is_in_flight
    ]

    # Pairwise conflict matrix across all candidates
    pairwise_conflicts: list[dict[str, Any]] = []
    conflict_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for i, a in enumerate(all_candidates):
        for b in all_candidates[i + 1 :]:
            info = _classify_pair_conflict(host, a, b, ancestors)
            if info is not None:
                pairwise_conflicts.append(info)
                conflict_lookup[(a.id, b.id)] = info
                conflict_lookup[(b.id, a.id)] = info

    def _pair_blocks_strategy(ta_id: str, tb_id: str) -> bool:
        cinfo = conflict_lookup.get((ta_id, tb_id))
        if cinfo is None:
            return False
        if strategy == "default":
            return bool(cinfo["blocks_default_parallel"])
        return bool(cinfo["blocks_aggressive_parallel"])

    cand_by_id = {c.id: c for c in all_candidates}

    # Global in-flight diagnostics across all candidates (supporting live mid-flight appends)
    all_in_flight = [c for c in all_candidates if c.is_in_flight]
    isolated_in_flight_ids = {
        c.id
        for c in all_in_flight
        if _task_has_isolated_worktree(host, c, active_wt_slots)
    }

    def _pair_blocks_concurrent_in_flight(cand_id: str, inf_id: str) -> bool:
        """Check concurrent resource/coupling conflict ignoring pure 'inf depends on cand' edges."""
        c_cand = cand_by_id[cand_id]
        c_inf = cand_by_id[inf_id]
        if inf_id in ancestors.get(cand_id, set()):
            return True
        direct_cinfo = _classify_pair_conflict(host, c_cand, c_inf, {})
        if direct_cinfo is None:
            return False
        # Un-isolated in-flight tasks mutate the shared primary worktree directly, so default write
        # overlap rules apply even when replanning with --strategy aggressive!
        if strategy == "default" or inf_id not in isolated_in_flight_ids:
            return bool(direct_cinfo["blocks_default_parallel"])
        return bool(direct_cinfo["blocks_aggressive_parallel"])

    in_flight_warnings: list[str] = []
    for inf in all_in_flight:
        if inf.pre_start_blocked:
            reasons = [*inf.public_layer_blockers, *inf.external_missing]
            in_flight_warnings.append(
                f"in-flight task {inf.id} has pre-start blocker(s): {'; '.join(reasons)}"
            )
        elif inf.dag_wave > 1:
            in_flight_warnings.append(
                f"in-flight task {inf.id} sits at dag_wave={inf.dag_wave} behind unfinished prerequisite(s): "
                f"{', '.join(inf.direct_deps)}"
            )
        if strategy == "aggressive" and inf.id not in isolated_in_flight_ids:
            in_flight_warnings.append(
                f"in-flight task {inf.id} has no isolated worktree slot (executing in shared worktree); "
                f"overlapping tasks wait until {inf.id} finishes or is isolated"
            )
    for i_inf, a_inf in enumerate(all_in_flight):
        for b_inf in all_in_flight[i_inf + 1 :]:
            cinfo_inf = conflict_lookup.get((a_inf.id, b_inf.id))
            if cinfo_inf is None:
                continue
            both_isolated = (
                strategy == "aggressive"
                and a_inf.id in isolated_in_flight_ids
                and b_inf.id in isolated_in_flight_ids
            )
            blocks_inf = (
                bool(cinfo_inf["blocks_aggressive_parallel"])
                if both_isolated
                else bool(cinfo_inf["blocks_default_parallel"])
            )
            if blocks_inf:
                in_flight_warnings.append(
                    f"concurrent in-flight tasks {a_inf.id} and {b_inf.id} conflict ({cinfo_inf['kind']}: {cinfo_inf['detail']})"
                )

    completed_task_id_set = set(completed_task_ids)
    for b_tid in sorted(active_bindings.keys()):
        brec = active_bindings[b_tid]
        b_wid = brec.get("worker_session_id")
        b_status = brec.get("status")
        if brec.get("carrier") == "subagent" and not subagent_downgrade_allowed:
            in_flight_warnings.append(
                f"bound session {b_wid} for task {b_tid} uses carrier='subagent' without an authorized subagent downgrade"
            )
        if b_tid in completed_task_id_set:
            in_flight_warnings.append(
                f"completed task {b_tid} still has an active bound session {b_wid} (status={b_status}); "
                f"retire it via 'dispatch_hub.py session update --task-id {b_tid} --status completed'"
            )
        elif b_tid in cand_by_id and not cand_by_id[b_tid].is_in_flight:
            in_flight_warnings.append(
                f"task {b_tid} has an active bound session {b_wid} (status={b_status}) while task status is "
                f"{cand_by_id[b_tid].status!r}; mark task active or update/unbind the session to avoid duplicate dispatch"
            )

    conflicts_in_flight_map = {
        c.id: (
            not c.is_in_flight
            and any(
                _pair_blocks_concurrent_in_flight(c.id, inf.id) for inf in all_in_flight
            )
        )
        for c in schedulable
    }

    # Group schedulable tasks by DAG wave and partition into strategy sub-batches
    waves_out: list[dict[str, Any]] = []
    risk_rank = {
        "none": 0,
        "low_doc_overlap": 1,
        "medium_code_overlap": 2,
        "high_unknown_scope": 3,
    }
    distinct_dag_waves = sorted({c.dag_wave for c in schedulable})

    # Track tail-exempt blocked tasks and DLM candidates per Epic for exact `--allow-out-of-order` flags
    tail_exempt_blocked_by_epic: dict[str, set[int]] = {}
    dlm_cands_by_epic: dict[str, list[CandidateTask]] = {}
    for c in dlm_candidates:
        dlm_cands_by_epic.setdefault(c.epic_id, []).append(c)
    for eid, t_list in raw_epic_tasks.items():
        lg = dlm_model.Ledger.load(host, eid)
        tail_exempt: set[int] = set()
        for idx, raw_t in enumerate(t_list):
            if raw_t.get("adopted") or raw_t.get("status") != "blocked":
                continue
            t_obls = [o for o in lg.collection("O") if o.get("owner") == raw_t["id"]]
            if t_obls and all(
                dlm_status.obligation_status(lg, o) != "open" for o in t_obls
            ):
                tail_exempt.add(idx)
        tail_exempt_blocked_by_epic[eid] = tail_exempt

    completed_or_started_dlm: set[tuple[str, int]] = set()
    finished_task_uids: set[str] = set()
    dispatch_now_ids: list[str] = []
    wait_in_flight_ids: list[str] = []
    wait_subwave_ids: list[str] = []
    wait_wave_ids: list[str] = []

    batches_by_wave: dict[int, list[list[CandidateTask]]] = {}
    action_by_id: dict[str, str] = {}
    slot_isolated_by_id: dict[str, bool] = {}

    for w_num in distinct_dag_waves:
        # Place already-active tasks first (tier 0), then hot-dispatchable tasks free of any in-flight
        # collision (tier 1), and tasks blocked by in-flight peers last (tier 2) so tier-2 tasks never
        # hijack Wave 1.1 or starve conflict-free tier-1 tasks!
        wave_tasks = sorted(
            (c for c in schedulable if c.dag_wave == w_num),
            key=(
                (
                    lambda c: (
                        0
                        if c.is_in_flight
                        else (1 if not conflicts_in_flight_map[c.id] else 2)
                    )
                )
                if w_num == 1
                else (lambda c: 0 if c.is_in_flight else 1)
            ),
        )
        batches: list[list[CandidateTask]] = []

        for task in wave_tasks:
            placed = False
            for b_idx, batch in enumerate(batches):
                if task.is_in_flight:
                    # Never evict an already-running task from a non-conflicting active batch due to max_parallel
                    if not all(p.is_in_flight for p in batch):
                        continue
                else:
                    # Tasks conflicting with any in-flight worker cannot share Wave 1.1 or an in-flight batch
                    if (
                        w_num == 1
                        and conflicts_in_flight_map[task.id]
                        and any(
                            p.is_in_flight or not conflicts_in_flight_map[p.id]
                            for p in batch
                        )
                    ):
                        continue
                    if effective_max_parallel is not None:
                        if (
                            w_num == 1
                            and b_idx == 0
                            and not conflicts_in_flight_map[task.id]
                        ):
                            new_in_batch = sum(1 for p in batch if not p.is_in_flight)
                            if (
                                len(all_in_flight) + new_in_batch
                            ) >= effective_max_parallel:
                                continue
                        elif len(batch) >= effective_max_parallel:
                            continue

                can_share = True
                for peer in batch:
                    if task.is_in_flight and peer.is_in_flight:
                        both_iso = (
                            strategy == "aggressive"
                            and task.id in isolated_in_flight_ids
                            and peer.id in isolated_in_flight_ids
                        )
                        cinfo_p = conflict_lookup.get((task.id, peer.id))
                        if cinfo_p is not None and (
                            bool(cinfo_p["blocks_aggressive_parallel"])
                            if both_iso
                            else bool(cinfo_p["blocks_default_parallel"])
                        ):
                            can_share = False
                            break
                    elif peer.is_in_flight and not task.is_in_flight:
                        if _pair_blocks_concurrent_in_flight(task.id, peer.id):
                            can_share = False
                            break
                    elif _pair_blocks_strategy(task.id, peer.id):
                        can_share = False
                        break
                if can_share:
                    batch.append(task)
                    placed = True
                    break
            if not placed:
                batches.append([task])

        batches_by_wave[w_num] = batches
        for sub_idx, batch in enumerate(batches, start=1):
            is_parallel = len(batch) > 1
            for t in batch:
                if t.is_in_flight:
                    action = "keep_running"
                elif w_num > 1:
                    action = "wait_wave"
                    wait_wave_ids.append(t.id)
                else:
                    conflicts_in_flight = conflicts_in_flight_map[t.id]
                    at_capacity = (
                        effective_max_parallel is not None
                        and (len(all_in_flight) + len(dispatch_now_ids))
                        >= effective_max_parallel
                    )
                    if sub_idx == 1 and not conflicts_in_flight and not at_capacity:
                        action = "dispatch_now"
                        dispatch_now_ids.append(t.id)
                    elif all_in_flight and (conflicts_in_flight or at_capacity):
                        action = "wait_in_flight"
                        wait_in_flight_ids.append(t.id)
                    else:
                        action = "wait_subwave"
                        wait_subwave_ids.append(t.id)
                action_by_id[t.id] = action
                slot_isolated_by_id[t.id] = (
                    t.id in isolated_in_flight_ids
                    if t.is_in_flight
                    else (
                        strategy == "aggressive"
                        and (
                            is_parallel
                            or (action == "dispatch_now" and bool(all_in_flight))
                        )
                    )
                )

    concurrent_live_tasks = [
        c
        for c in schedulable
        if c.is_in_flight or action_by_id.get(c.id) == "dispatch_now"
    ]
    concurrent_shared_tasks = [
        c for c in concurrent_live_tasks if not slot_isolated_by_id[c.id]
    ]

    for w_num in distinct_dag_waves:
        batches = batches_by_wave[w_num]
        for sub_idx, batch in enumerate(batches, start=1):
            wave_label = f"{w_num}.{sub_idx}" if len(batches) > 1 else f"{w_num}"
            is_parallel = len(batch) > 1

            # Determine remaining unstarted ready earlier tasks in the same Epic at batch start
            batch_slots: list[dict[str, Any]] = []
            merge_candidates: list[tuple[int, int, int, str]] = []

            for pos, t in enumerate(batch):
                peers_before = batch[:pos]
                other_peers = [p for p in batch if p.id != t.id]
                dispatch_action = action_by_id[t.id]
                t_isolated = slot_isolated_by_id[t.id]
                is_live_now = t.is_in_flight or dispatch_action == "dispatch_now"

                overlapping_peers: list[dict[str, Any]] = []
                max_slot_risk = "none"
                for p in other_peers:
                    cinfo = conflict_lookup.get((t.id, p.id))
                    if cinfo is not None:
                        r = str(cinfo.get("overlap_risk") or "none")
                        if risk_rank.get(r, 0) > risk_rank.get(max_slot_risk, 0):
                            max_slot_risk = r
                        overlapping_peers.append(
                            {
                                "peer": p.id,
                                "kind": cinfo["kind"],
                                "detail": cinfo["detail"],
                                "overlap_risk": r,
                            }
                        )
                if is_live_now:
                    for ext_p in concurrent_live_tasks:
                        if ext_p.id == t.id or any(p.id == ext_p.id for p in batch):
                            continue
                        ext_cinfo = _classify_pair_conflict(host, t, ext_p, {})
                        if ext_cinfo is not None:
                            r_ext = str(ext_cinfo.get("overlap_risk") or "none")
                            if risk_rank.get(r_ext, 0) > risk_rank.get(
                                max_slot_risk, 0
                            ):
                                max_slot_risk = r_ext
                            overlapping_peers.append(
                                {
                                    "peer": ext_p.id,
                                    "kind": ext_cinfo["kind"],
                                    "detail": ext_cinfo["detail"],
                                    "overlap_risk": r_ext,
                                }
                            )

                deferred_earlier: set[tuple[str, int]] = set()
                if t.source == "dlm":
                    started_now = completed_or_started_dlm | {
                        (p.epic_id, p.index_in_epic)
                        for p in peers_before
                        if p.source == "dlm"
                    }
                    tail_exempt = tail_exempt_blocked_by_epic.get(t.epic_id, set())
                    for r_cand in dlm_cands_by_epic.get(t.epic_id, ()):
                        r_idx = r_cand.index_in_epic
                        if r_idx >= t.index_in_epic:
                            continue
                        if r_cand.adopted or r_cand.status not in {"draft", "blocked"}:
                            continue
                        if (t.epic_id, r_idx) in started_now:
                            continue
                        if t.is_handoff_tail and r_idx in tail_exempt:
                            continue
                        if not r_cand.unmet_readiness_missing and all(
                            dep in finished_task_uids for dep in r_cand.direct_deps
                        ):
                            deferred_earlier.add((t.epic_id, r_idx))

                remaining_active_by_epic = {
                    eid: {
                        tid for tid in tids if f"{eid}/{tid}" not in finished_task_uids
                    }
                    for eid, tids in active_by_epic.items()
                }
                dlm_flags = _compute_dlm_start_flags(
                    host,
                    t,
                    peers_before,
                    deferred_earlier,
                    remaining_active_by_epic,
                    finished_task_uids,
                )

                if t_isolated:
                    exec_mode = "parallel_isolated_worktree"
                    sibling_foreign = []
                else:
                    shared_batch_peers = [
                        p for p in other_peers if not slot_isolated_by_id[p.id]
                    ]
                    extra_shared_live = (
                        [
                            lp
                            for lp in concurrent_shared_tasks
                            if lp.id != t.id and all(p.id != lp.id for p in batch)
                        ]
                        if is_live_now
                        else []
                    )
                    all_shared_siblings = [*shared_batch_peers, *extra_shared_live]
                    if all_shared_siblings:
                        exec_mode = "parallel_shared_worktree"
                        sibling_foreign = sorted(
                            {g for p in all_shared_siblings for g in p.all_write_globs}
                        )
                    else:
                        exec_mode = "serial_shared_worktree"
                        sibling_foreign = []

                eff_worker = _resolve_effective_worker(
                    worker_profile, t.depth, tier=t.tier, kind=t.kind
                )
                batch_slots.append(
                    {
                        "id": t.id,
                        "title": t.title,
                        "status": t.status,
                        "kind": t.kind,
                        "depth": t.depth,
                        "read_only": t.read_only,
                        "in_flight": t.is_in_flight,
                        "in_isolated_worktree": t.id in isolated_in_flight_ids,
                        "dispatch_action": dispatch_action,
                        "effective_worker": eff_worker,
                        "bound_session": active_bindings.get(t.id),
                        "repo": t.repo,
                        "repos": t.repos,
                        "multi_repo": t.multi_repo,
                        "execution_mode": exec_mode,
                        "authorized_write_globs": t.all_write_globs,
                        "sibling_foreign_globs": sibling_foreign,
                        "dlm_start_flags": dlm_flags,
                        "overlap_risk": max_slot_risk,
                        "overlapping_peers": overlapping_peers,
                    }
                )
                if exec_mode == "parallel_isolated_worktree":
                    merge_candidates.append(
                        (
                            len(overlapping_peers),
                            risk_rank.get(max_slot_risk, 0),
                            pos,
                            t.id,
                        )
                    )

            for t in batch:
                finished_task_uids.add(t.id)
                if t.source == "dlm":
                    completed_or_started_dlm.add((t.epic_id, t.index_in_epic))

            has_isolated_slot = any(
                s["execution_mode"] == "parallel_isolated_worktree" for s in batch_slots
            )
            has_parallel_shared_slot = any(
                s["execution_mode"] == "parallel_shared_worktree" for s in batch_slots
            )
            batch_mode = (
                "parallel_isolated_worktree"
                if has_isolated_slot
                else (
                    "parallel_shared_worktree"
                    if (is_parallel or has_parallel_shared_slot)
                    else "serial"
                )
            )
            batch_entry: dict[str, Any] = {
                "wave": wave_label,
                "dag_wave": w_num,
                "mode": batch_mode,
                "slot_count": len(batch_slots),
                "slots": batch_slots,
            }
            if batch_mode == "parallel_isolated_worktree":
                merge_candidates.sort()
                batch_entry["suggested_merge_order"] = [
                    item[3] for item in merge_candidates
                ]
            waves_out.append(batch_entry)

    dirty_now = repo_dirty_files(host, host.root)
    requires_confirmation = strategy == "aggressive"
    requires_profile_confirmation = not worker_profile["configured"]
    base_confirmation_note = (
        "Aggressive strategy uses isolated git branches/worktrees to bypass file/sandbox collisions; "
        "present the wave risk matrix and obtain explicit user confirmation on the concrete parallelism degree before running worktree create."
        if requires_confirmation
        else "Default strategy executes prerequisites/conflicts serially and promotes only uncoupled, disjoint-write tasks to parallel waves."
    )
    base_confirmation_note += (
        f" Worker carrier defaults to '{DEFAULT_CARRIER}' (independent top-level conversations); "
        "silent downgrade to subagents is prohibited without explicit user downgrade authorization. "
        f"Dispatch top-level worker conversations strictly one by one with a randomized "
        f"{DEFAULT_DISPATCH_PACING_MIN_SECONDS:.1f}-{DEFAULT_DISPATCH_PACING_MAX_SECONDS:.1f}s "
        "interval between consecutive launches ('dispatch_hub.py session pace') to avoid burst/anomaly detection."
    )
    if requires_profile_confirmation:
        base_confirmation_note += (
            " Confirm worker carrier/channel, model, and thinking_depth with the user and persist via "
            "'dispatch_hub.py profile set' before dispatching worker slots."
        )

    active_sessions_list = [
        active_bindings[k] for k in sorted(active_bindings.keys())
    ]
    unbound_in_flight_ids = [
        c.id for c in all_in_flight if c.id not in active_bindings
    ]

    dispatch_pacing = {
        "mode": "sequential_staggered",
        "min_interval_seconds": DEFAULT_DISPATCH_PACING_MIN_SECONDS,
        "max_interval_seconds": DEFAULT_DISPATCH_PACING_MAX_SECONDS,
        "randomized": True,
        "applies_to_carriers": [DEFAULT_CARRIER],
        "pace_command": f"dispatch_hub.py session pace --session {worker_profile['session']}",
        "rule": (
            "Dispatch top-level worker conversations strictly one by one (never in a parallel burst); "
            f"wait a randomized {DEFAULT_DISPATCH_PACING_MIN_SECONDS:.1f}-{DEFAULT_DISPATCH_PACING_MAX_SECONDS:.1f}s "
            "interval between consecutive top-level conversation dispatches to avoid anomaly/rate-limit triggers."
        ),
    }

    return {
        "ok": True,
        "mode": mode,
        "strategy": strategy,
        "hub_role_guard": "orchestrate_only",
        "default_worker_carrier": DEFAULT_CARRIER,
        "worker_carrier": effective_carrier,
        "subagent_downgrade_allowed": subagent_downgrade_allowed,
        "dispatch_pacing": dispatch_pacing,
        "requires_user_confirmation": requires_confirmation,
        "requires_worker_profile_confirmation": requires_profile_confirmation,
        "worker_profile": worker_profile,
        "confirmation_note": base_confirmation_note,
        "workspace": host.root.as_posix(),
        "cache_dir": host.cache_dir.as_posix(),
        "max_parallel": effective_max_parallel,
        "workspace_dirty_files": dirty_now,
        "live_sync": {
            "completed_task_ids": completed_task_ids,
            "in_flight_task_ids": [c.id for c in all_in_flight],
            "dispatch_now_task_ids": dispatch_now_ids,
            "wait_in_flight_task_ids": wait_in_flight_ids,
            "wait_subwave_task_ids": wait_subwave_ids,
            "wait_wave_task_ids": wait_wave_ids,
            "pre_start_blocked_task_ids": [c.id for c in pre_start_blocked_list],
            "in_flight_warnings": in_flight_warnings,
            "active_worktree_slots": active_wt_slots,
            "active_sessions": active_sessions_list,
            "unbound_in_flight_task_ids": unbound_in_flight_ids,
        },
        "tasks": [
            {
                "id": c.id,
                "title": c.title,
                "source": c.source,
                "status": c.status,
                "kind": c.kind,
                "depth": c.depth,
                "tier": c.tier,
                "read_only": c.read_only,
                "in_flight": c.is_in_flight,
                "in_isolated_worktree": c.id in isolated_in_flight_ids,
                "effective_worker": _resolve_effective_worker(
                    worker_profile, c.depth, tier=c.tier, kind=c.kind
                ),
                "bound_session": active_bindings.get(c.id),
                "dag_wave": c.dag_wave,
                "repo": c.repo,
                "repos": c.repos,
                "multi_repo": c.multi_repo,
                "logical_group": c.logical_group,
                "origin_round": c.origin_round,
                "notes": c.notes,
                "write_globs": c.write_globs,
                "generated_globs": c.generated_globs,
                "unbounded_write_scope": c.unbounded_write_scope,
                "direct_deps": c.direct_deps,
                "pre_start_blocked": c.pre_start_blocked,
                "public_layer_blockers": c.public_layer_blockers,
                "public_layer_confirmation": c.public_layer_confirmation or None,
                "external_missing": c.external_missing,
            }
            for c in all_candidates
        ],
        "pre_start_blocked_tasks": [
            {
                "id": c.id,
                "title": c.title,
                "public_layer_blockers": c.public_layer_blockers,
                "external_missing": c.external_missing,
            }
            for c in pre_start_blocked_list
        ],
        "pairwise_conflicts": pairwise_conflicts,
        "waves": waves_out,
        "unresolved_handoffs": handoff_summary,
    }


def render_plan_markdown(plan: dict[str, Any]) -> str:
    wp = plan.get("worker_profile") or {}
    wp_summary = (
        f"`{wp['model']}` @ `{wp['thinking_depth']}`"
        if wp.get("configured")
        else "_unconfirmed (confirm model + thinking_depth with user before dispatching)_"
    )
    carrier = plan.get("worker_carrier") or wp.get("carrier") or DEFAULT_CARRIER
    carrier_backend = wp.get("carrier_backend")
    carrier_display = (
        f"`{carrier}` via `{carrier_backend}`" if carrier_backend else f"`{carrier}`"
    )
    pacing = plan.get("dispatch_pacing") or {}
    p_min = pacing.get("min_interval_seconds", DEFAULT_DISPATCH_PACING_MIN_SECONDS)
    p_max = pacing.get("max_interval_seconds", DEFAULT_DISPATCH_PACING_MAX_SECONDS)
    lines: list[str] = [
        f"# Dispatch Hub Plan (`{plan['strategy']}`)",
        "",
        f"- **Workspace**: `{plan['workspace']}`",
        f"- **Source Mode**: `{plan['mode']}`",
        f"- **Hub Role Guard**: `{plan.get('hub_role_guard', 'orchestrate_only')}`",
        f"- **Worker Carrier**: {carrier_display} (default: `{DEFAULT_CARRIER}`; silent subagent downgrade prohibited)",
        f"- **Dispatch Pacing**: `sequential_staggered` (one by one, randomized `{p_min:.1f}–{p_max:.1f}s` interval between consecutive top-level conversation launches; never burst-dispatch)",
        f"- **Requires User Confirmation**: `{plan['requires_user_confirmation']}`",
        f"- **Requires Worker Profile Confirmation**: `{plan.get('requires_worker_profile_confirmation', True)}` ({wp_summary})",
        f"- **Pre-existing Dirty Files**: `{len(plan['workspace_dirty_files'])}`",
        "",
    ]
    live = plan.get("live_sync") or {}
    if (
        live.get("completed_task_ids")
        or live.get("in_flight_task_ids")
        or live.get("active_sessions")
        or live.get("in_flight_warnings")
    ):
        lines.append("## Live Sync Status")
        lines.append("")
        lines.append(
            f"- **Completed**: `{len(live.get('completed_task_ids') or [])}` | "
            f"**In-Flight (`keep_running`)**: `{len(live.get('in_flight_task_ids') or [])}` | "
            f"**Bound Active Sessions**: `{len(live.get('active_sessions') or [])}` | "
            f"**Hot-Dispatchable (`dispatch_now`)**: `{len(live.get('dispatch_now_task_ids') or [])}`"
        )
        for warn in live.get("in_flight_warnings") or []:
            lines.append(f"- **Warning**: {warn}")
        lines.append("")

    if plan["pre_start_blocked_tasks"]:
        lines.append("## Pre-Start Blocked Tasks")
        lines.append("")
        for b in plan["pre_start_blocked_tasks"]:
            reasons = [*b["public_layer_blockers"], *b["external_missing"]]
            lines.append(f"- `{b['id']}` ({b['title']}): {'; '.join(reasons)}")
        lines.append("")

    lines.append("## Wave Schedule")
    lines.append("")
    if not plan["waves"]:
        lines.append("_No schedulable tasks found._")
    else:
        lines.append(
            "| Wave | Mode | Action | Task | Write Globs | Overlap Risk | Notes |"
        )
        lines.append("|---|---|---|---|---|---|---|")
        for w in plan["waves"]:
            for s in w["slots"]:
                globs = ", ".join(f"`{g}`" for g in s["authorized_write_globs"]) or (
                    "_read-only_" if s.get("read_only") else "_undeclared_"
                )
                notes_parts: list[str] = []
                ew = s.get("effective_worker")
                if ew:
                    notes_parts.append(f"worker={ew['model']}@{ew['thinking_depth']}")
                bs = s.get("bound_session")
                if bs:
                    notes_parts.append(
                        f"session={bs['worker_session_id']}({bs['status']})"
                    )
                if s.get("multi_repo"):
                    notes_parts.append(f"multi-repo ({', '.join(s['repos'])})")
                elif s.get("repo") and s["repo"] != ".":
                    notes_parts.append(f"repo={s['repo']}")
                if s["dlm_start_flags"]:
                    notes_parts.append(" ".join(s["dlm_start_flags"]))
                if s["sibling_foreign_globs"]:
                    notes_parts.append(
                        f"--foreign ({len(s['sibling_foreign_globs'])} globs)"
                    )
                if s["overlapping_peers"]:
                    peers = ", ".join(p["peer"] for p in s["overlapping_peers"])
                    notes_parts.append(f"overlaps: {peers}")
                lines.append(
                    f"| {w['wave']} | `{s['execution_mode']}` | `{s.get('dispatch_action', 'dispatch_now')}` | `{s['id']}` {s['title']} | {globs} | `{s['overlap_risk']}` | {'; '.join(notes_parts) or '—'} |"
                )
    if plan["unresolved_handoffs"]:
        lines.append("")
        lines.append("## Unresolved Handoffs")
        lines.append("")
        for ho in plan["unresolved_handoffs"]:
            scope_epics = ho.get("matched_epics") or (
                [ho["epic"]] if ho.get("epic") else []
            )
            scope_label = ", ".join(scope_epics) if scope_epics else "unassigned"
            wait_suffix = (
                f" [WAIT: {'; '.join(ho['waiting_on'])}]"
                if not ho.get("ready", True) and ho.get("waiting_on")
                else ""
            )
            lines.append(
                f"- `{scope_label}` <- `{ho['ref']}` ({ho['severity']}/{ho['status']}): {ho['title']} — {ho['reason']}{wait_suffix}"
            )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------- git worktree lifecycle


def _resolve_target_repo(host: dlm_config.Host, repo_arg: str) -> tuple[str, Path]:
    cleaned = (repo_arg or ".").strip() or "."
    if cleaned == ".":
        rel_repo = "."
        target_repo = host.root.resolve()
    else:
        try:
            rel_repo = dlm_paths.validate_pattern(cleaned)
        except ValueError as exc:
            raise HubUsageError(f"Invalid --repo {repo_arg!r}: {exc}") from exc
        if any(ch in rel_repo for ch in ("*", "?", "[")):
            raise HubUsageError(
                f"--repo must be a concrete directory path, not a glob: {repo_arg!r}"
            )
        target_repo = (host.root / rel_repo).resolve()
        if not target_repo.is_relative_to(host.root.resolve()):
            raise HubUsageError(f"--repo escapes workspace root: {repo_arg!r}")
    if not target_repo.is_dir() or not (target_repo / ".git").exists():
        raise HubError(
            f"Target path is not a git repository (missing .git): {target_repo}"
        )
    return rel_repo, target_repo


def _run_dir(host: dlm_config.Host, run_id: str, *, create: bool = False) -> Path:
    """Run directory path; only ``worktree create`` passes ``create=True`` to provision the root."""
    wt_root = (
        ensure_worktrees_root(host)
        if create
        else (host.cache_dir / WORKTREES_DIRNAME).resolve()
    )
    return (wt_root / run_id).resolve()


def _load_run_manifest(run_dir: Path, run_id: str) -> dict[str, Any]:
    mpath = run_dir / "manifest.json"
    if not mpath.is_file():
        return {
            "schema": MANIFEST_SCHEMA,
            "run_id": run_id,
            "slots": {},
            "cleaned_slots": [],
        }
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HubError(f"Corrupted worktree manifest {mpath}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        raise HubError(f"Unsupported worktree manifest schema in {mpath}")
    data.setdefault("slots", {})
    data.setdefault("cleaned_slots", [])
    return data


def _branch_exists(repo: Path, branch: str) -> str | None:
    code, out, _ = git_text(repo, ["rev-parse", "--verify", f"refs/heads/{branch}"])
    return out.strip() if code == 0 and out.strip() else None


def worktree_create(
    ctx: HubContext,
    *,
    run_id: str,
    slot_id: str,
    task_id: str | None = None,
    repo_arg: str = ".",
    base_ref: str = "HEAD",
    branch_prefix: str = "dispatch",
    allow_dirty_base: bool = False,
    session_id: str = DEFAULT_SESSION_ID,
    require_worker_profile: bool = False,
) -> dict[str, Any]:
    run_id = validate_safe_id(run_id, "run-id")
    slot_id = validate_safe_id(slot_id, "slot")
    clean_task_id = (
        _require_clean_nonempty(task_id, "--task-id") if task_id is not None else None
    )
    prefix = validate_branch_prefix(branch_prefix)
    if require_worker_profile:
        wp = profile_load(ctx, session_id=session_id)
        if not wp["configured"]:
            raise HubError(
                f"Worker execution profile (model + thinking_depth) is not confirmed for session {wp['session']!r}; "
                "confirm with the user first and run 'dispatch_hub.py profile set'"
            )
    rel_repo, target_repo = _resolve_target_repo(ctx.host, repo_arg)

    code, out, err = git_text(
        target_repo, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"]
    )
    if code != 0 or not out.strip():
        raise HubError(
            f"Cannot resolve base commit {base_ref!r} in {target_repo} "
            f"(ensure the repository has at least one commit): {err.strip()}"
        )
    base_sha = out.strip()

    base_dirty = repo_dirty_files(ctx.host, target_repo)
    run_dir = _run_dir(ctx.host, run_id, create=True)
    slot_path = (run_dir / "slots" / slot_id).resolve()
    branch_name = f"{prefix}/{run_id}/{slot_id}"

    with worktree_lock(ctx.host, run_id):
        manifest = _load_run_manifest(run_dir, run_id)
        existing = manifest["slots"].get(slot_id)
        if (
            existing is not None
            and slot_path.is_dir()
            and (slot_path / ".git").exists()
        ):
            code_b, cur_branch, _ = git_text(
                slot_path, ["symbolic-ref", "--short", "HEAD"]
            )
            if (
                code_b == 0
                and cur_branch.strip() == branch_name
                and Path(existing.get("repo_path", "")).resolve() == target_repo
            ):
                if clean_task_id and existing.get("task_id") != clean_task_id:
                    existing["task_id"] = clean_task_id
                    atomic_write_json(run_dir / "manifest.json", manifest)
                return {
                    "ok": True,
                    "action": "unchanged",
                    "run_id": run_id,
                    "slot": slot_id,
                    "task_id": existing.get("task_id"),
                    "repo": rel_repo,
                    "repo_path": target_repo.as_posix(),
                    "worktree_path": slot_path.as_posix(),
                    "branch": branch_name,
                    "base_sha": existing.get("base_sha", base_sha),
                    "base_dirty_files": base_dirty,
                }
            raise HubError(
                f"Slot {slot_id!r} in run {run_id!r} already exists with conflicting state at {slot_path}"
            )

        if base_dirty and not allow_dirty_base:
            raise HubError(
                f"Base repository {target_repo} has {len(base_dirty)} uncommitted file(s) "
                f"({', '.join(base_dirty[:5])}); commit/clean first or pass --allow-dirty-base if intentional"
            )

        if slot_path.exists():
            raise HubError(
                f"Slot destination already exists on disk and is not a managed slot: {slot_path}"
            )

        existing_branch_sha = _branch_exists(target_repo, branch_name)
        if existing_branch_sha is not None:
            raise HubError(
                f"Branch {branch_name!r} already exists in {target_repo} ({existing_branch_sha[:12]}); "
                "choose a fresh --run-id / --slot or clean up the old run first"
            )

        slot_path.parent.mkdir(parents=True, exist_ok=True)
        add_code, _, add_err = git_text(
            target_repo,
            ["worktree", "add", "-b", branch_name, str(slot_path), base_sha],
        )
        if add_code != 0:
            raise HubError(f"git worktree add failed for {slot_id}: {add_err.strip()}")

        slot_record: dict[str, Any] = {
            "slot": slot_id,
            "repo": rel_repo,
            "repo_path": target_repo.as_posix(),
            "worktree_path": slot_path.as_posix(),
            "branch": branch_name,
            "base_ref": base_ref,
            "base_sha": base_sha,
            "created_epoch": int(time.time()),
        }
        if clean_task_id:
            slot_record["task_id"] = clean_task_id
        manifest["slots"][slot_id] = slot_record
        atomic_write_json(run_dir / "manifest.json", manifest)

    return {
        "ok": True,
        "action": "created",
        "run_id": run_id,
        "slot": slot_id,
        "task_id": clean_task_id,
        "repo": rel_repo,
        "repo_path": target_repo.as_posix(),
        "worktree_path": slot_path.as_posix(),
        "branch": branch_name,
        "base_sha": base_sha,
        "base_dirty_files": base_dirty,
    }


def _expand_slot_patterns(
    host: dlm_config.Host,
    repo_rel: str,
    patterns: list[str],
    *,
    single_slot_query: bool,
) -> list[str]:
    if repo_rel in {"", "."} or not single_slot_query:
        return patterns
    prefix = repo_rel.rstrip("/") + "/"
    expanded: list[str] = []
    for pat in patterns:
        expanded.append(pat)
        if pat == repo_rel or pat.startswith(prefix):
            continue
        pat_repo = _glob_repo(host, pat)
        if pat_repo not in {".", repo_rel}:
            continue
        expanded.append(_qualify_repo_glob(repo_rel, pat))
    return list(dict.fromkeys(expanded))


def _inspect_single_slot(
    host: dlm_config.Host,
    slot_rec: dict[str, Any],
    *,
    allowed_write: list[str],
    forbidden: list[str],
    single_slot_query: bool = False,
) -> dict[str, Any]:
    wt_path = Path(slot_rec["worktree_path"]).resolve()
    repo_rel = str(slot_rec.get("repo") or ".")
    base_sha = str(slot_rec["base_sha"])
    slot_branch = str(slot_rec["branch"])
    repo_path = Path(str(slot_rec.get("repo_path") or "")).resolve()
    branch_sha = (
        _branch_exists(repo_path, slot_branch)
        if repo_path.is_dir() and (repo_path / ".git").exists()
        else None
    )
    if not wt_path.is_dir() or not (wt_path / ".git").exists():
        return {
            "slot": slot_rec["slot"],
            "exists": False,
            "repo": repo_rel,
            "worktree_path": wt_path.as_posix(),
            "branch": slot_branch,
            "branch_sha": branch_sha,
            "head_branch": None,
            "head_on_slot_branch": False,
            "base_sha": base_sha,
            "head_sha": None,
            "diverged_from_base": False,
            "commits_ahead": 0,
            "committed_files": [],
            "dirty_files": [],
            "all_changed_files": [],
            "workspace_changed_files": [],
            "boundary_violations": [],
            "ready_for_merge": False,
            "no_op": False,
        }

    _, head_out, _ = git_text(wt_path, ["rev-parse", "HEAD"])
    head_sha = head_out.strip()
    # Workers may switch branches or detach HEAD inside their slot; every merge/cleanup decision must
    # then fail closed because HEAD no longer represents the recorded slot branch.
    sym_code, sym_out, _ = git_text(wt_path, ["symbolic-ref", "--quiet", "--short", "HEAD"])
    head_branch = sym_out.strip() if sym_code == 0 and sym_out.strip() else None
    head_on_slot_branch = head_branch == slot_branch

    anc_code, _, _ = git_text(
        wt_path, ["merge-base", "--is-ancestor", base_sha, head_sha]
    )
    diverged_from_base = anc_code != 0

    code_cnt, cnt_out, _ = git_text(
        wt_path, ["rev-list", "--count", f"{base_sha}..HEAD"]
    )
    commits_ahead = (
        int(cnt_out.strip()) if code_cnt == 0 and cnt_out.strip().isdigit() else 0
    )

    diff_proc = run_git(
        wt_path, ["diff", "--name-only", "--no-renames", "-z", f"{base_sha}..HEAD"]
    )
    diff_files = parse_nul_paths(diff_proc.stdout) if diff_proc.returncode == 0 else []
    log_proc = run_git(
        wt_path,
        [
            "log",
            "-m",
            "--name-only",
            "--no-renames",
            "--pretty=format:",
            "-z",
            f"{base_sha}..HEAD",
        ],
    )
    log_files = parse_nul_paths(log_proc.stdout) if log_proc.returncode == 0 else []
    committed_files = sorted(set(diff_files) | set(log_files))

    status_proc = run_git(
        wt_path, ["status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"]
    )
    dirty_files = (
        parse_porcelain_z(status_proc.stdout) if status_proc.returncode == 0 else []
    )

    all_changed = sorted(set(committed_files) | set(dirty_files))
    ws_changed = [
        p if repo_rel in {"", "."} else dlm_paths.norm(f"{repo_rel.rstrip('/')}/{p}")
        for p in all_changed
    ]

    eff_allowed = _expand_slot_patterns(
        host, repo_rel, allowed_write, single_slot_query=single_slot_query
    )
    eff_forbidden = _expand_slot_patterns(
        host, repo_rel, forbidden, single_slot_query=single_slot_query
    )

    violations: list[dict[str, str]] = []
    for ws_path in ws_changed:
        if eff_forbidden:
            hit_forb = next(
                (fg for fg in eff_forbidden if dlm_paths.matches(ws_path, fg)), None
            )
            if hit_forb is not None:
                violations.append(
                    {"path": ws_path, "kind": "forbidden", "rule": hit_forb}
                )
                continue
        if eff_allowed and not any(
            dlm_paths.matches(ws_path, ag) for ag in eff_allowed
        ):
            violations.append(
                {
                    "path": ws_path,
                    "kind": "out_of_allowed_write",
                    "rule": ", ".join(allowed_write),
                }
            )

    return {
        "slot": slot_rec["slot"],
        "exists": True,
        "repo": repo_rel,
        "repo_path": slot_rec["repo_path"],
        "worktree_path": wt_path.as_posix(),
        "branch": slot_branch,
        "branch_sha": branch_sha,
        "head_branch": head_branch,
        "head_on_slot_branch": head_on_slot_branch,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diverged_from_base": diverged_from_base,
        "commits_ahead": commits_ahead,
        "committed_files": committed_files,
        "dirty_files": dirty_files,
        "all_changed_files": all_changed,
        "workspace_changed_files": ws_changed,
        "boundary_violations": violations,
        "ready_for_merge": bool(
            head_on_slot_branch
            and not diverged_from_base
            and commits_ahead > 0
            and not dirty_files
            and not violations
        ),
        "no_op": bool(
            head_on_slot_branch
            and not diverged_from_base
            and commits_ahead == 0
            and not dirty_files
        ),
    }


def worktree_inspect(
    ctx: HubContext,
    *,
    run_id: str,
    slot_id: str | None = None,
    allowed_write: list[str] | None = None,
    forbidden: list[str] | None = None,
) -> dict[str, Any]:
    run_id = validate_safe_id(run_id, "run-id")
    if slot_id is not None:
        slot_id = validate_safe_id(slot_id, "slot")
    try:
        norm_allowed = [
            dlm_paths.validate_pattern(p.strip())
            for p in (allowed_write or [])
            if p is not None
        ]
        norm_forbidden = [
            dlm_paths.validate_pattern(p.strip())
            for p in (forbidden or [])
            if p is not None
        ]
    except ValueError as exc:
        raise HubUsageError(str(exc)) from exc

    run_dir = _run_dir(ctx.host, run_id)
    if not (run_dir / "manifest.json").is_file():
        raise HubError(f"No worktree run found for run_id={run_id!r} under {run_dir}")
    manifest = _load_run_manifest(run_dir, run_id)

    slots_map = manifest["slots"]
    if slot_id is not None:
        if slot_id not in slots_map:
            raise HubError(f"Slot {slot_id!r} not found in run {run_id!r}")
        target_records = [slots_map[slot_id]]
    else:
        target_records = [slots_map[k] for k in sorted(slots_map)]

    single_query = slot_id is not None
    inspected = [
        _inspect_single_slot(
            ctx.host,
            rec,
            allowed_write=norm_allowed,
            forbidden=norm_forbidden,
            single_slot_query=single_query,
        )
        for rec in target_records
    ]
    all_ok = all(
        item["exists"]
        and item["head_on_slot_branch"]
        and not item["diverged_from_base"]
        and not item["dirty_files"]
        and not item["boundary_violations"]
        for item in inspected
    )
    return {
        "ok": all_ok,
        "run_id": run_id,
        "slots": inspected,
    }


def _is_integrated_into_target(repo: Path, head_sha: str, target_ref: str) -> bool:
    anc_code, _, _ = git_text(
        repo, ["merge-base", "--is-ancestor", head_sha, target_ref]
    )
    if anc_code == 0:
        return True
    # Accept cherry-picked / rebased commit series where every commit is patch-equivalent ('- <sha>')
    cherry_code, cherry_out, _ = git_text(repo, ["cherry", target_ref, head_sha])
    if cherry_code == 0:
        lines = [ln.strip() for ln in cherry_out.splitlines() if ln.strip()]
        if lines and all(ln.startswith("- ") for ln in lines):
            return True
    # Accept squash merges (single- or multi-commit) where 3-way merging head_sha into target_ref yields target_ref's exact tree
    tree_code, tree_out, _ = git_text(
        repo, ["rev-parse", "--verify", f"{target_ref}^{{tree}}"]
    )
    if tree_code == 0 and tree_out.strip():
        target_tree = tree_out.strip()
        mt_code, mt_out, _ = git_text(
            repo, ["merge-tree", "--write-tree", target_ref, head_sha]
        )
        if mt_code == 0 and mt_out.strip():
            merged_tree = mt_out.splitlines()[0].strip()
            if merged_tree == target_tree:
                return True
    return False


def worktree_cleanup(
    ctx: HubContext,
    *,
    run_id: str,
    slot_id: str | None = None,
    target_ref: str = "HEAD",
    delete_branches: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    run_id = validate_safe_id(run_id, "run-id")
    if slot_id is not None:
        slot_id = validate_safe_id(slot_id, "slot")

    run_dir = _run_dir(ctx.host, run_id)
    if not (run_dir / "manifest.json").is_file():
        raise HubError(f"No worktree run found for run_id={run_id!r} under {run_dir}")

    with worktree_lock(ctx.host, run_id):
        manifest = _load_run_manifest(run_dir, run_id)
        slots_map = manifest["slots"]
        if slot_id is not None:
            if slot_id not in slots_map:
                raise HubError(f"Slot {slot_id!r} not found in run {run_id!r}")
            keys = [slot_id]
        else:
            keys = sorted(slots_map)

        # Pre-validate ALL requested slots before removing any, so cleanup fails atomically on unmerged work
        inspections: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        verified_targets: set[Path] = set()
        slots_root = (run_dir / "slots").resolve()
        for k in keys:
            rec = slots_map[k]
            rec_wt = Path(str(rec.get("worktree_path") or "")).resolve()
            if rec_wt.parent != slots_root:
                raise HubError(
                    f"Refusing to clean slot {k!r}: recorded worktree_path {rec_wt} is outside the "
                    f"managed slots directory {slots_root} (corrupted or hand-edited run manifest)"
                )
            info = _inspect_single_slot(ctx.host, rec, allowed_write=[], forbidden=[])
            repo_path = Path(rec["repo_path"]).resolve()
            if not force:
                if (
                    repo_path not in verified_targets
                    and repo_path.is_dir()
                    and (repo_path / ".git").exists()
                ):
                    t_code, t_out, t_err = git_text(
                        repo_path, ["rev-parse", "--verify", f"{target_ref}^{{commit}}"]
                    )
                    if t_code != 0 or not t_out.strip():
                        raise HubError(
                            f"Cannot resolve --target-ref {target_ref!r} in {repo_path}: {t_err.strip()}"
                        )
                    verified_targets.add(repo_path)
                if info["exists"]:
                    if info["dirty_files"]:
                        raise HubError(
                            f"Refusing to remove dirty worktree slot {k!r} ({len(info['dirty_files'])} uncommitted file(s): "
                            f"{', '.join(info['dirty_files'][:5])}); commit/integrate first or pass --force"
                        )
                    if (
                        (info["commits_ahead"] > 0 or info["diverged_from_base"])
                        and info["head_sha"]
                        and not _is_integrated_into_target(
                            repo_path, info["head_sha"], target_ref
                        )
                    ):
                        head_label = (
                            f"branch {info['head_branch']!r}"
                            if info["head_branch"]
                            else "detached HEAD"
                        )
                        raise HubError(
                            f"Refusing to remove unmerged worktree slot {k!r}: {head_label} "
                            f"has commit(s) not integrated into {target_ref!r}; "
                            "merge/cherry-pick/squash first or pass --force"
                        )
                # Always verify the recorded slot branch tip itself: the worktree HEAD may have been switched
                # to another branch or detached, leaving unique commits reachable only from the slot branch.
                branch_sha = info["branch_sha"]
                if (
                    delete_branches
                    and branch_sha is not None
                    and branch_sha != str(rec.get("base_sha") or "")
                    and not _is_integrated_into_target(repo_path, branch_sha, target_ref)
                ):
                    raise HubError(
                        f"Refusing to delete unmerged branch {rec['branch']!r} for slot {k!r}: its tip "
                        f"{branch_sha[:12]} has commit(s) not integrated into {target_ref!r} "
                        "(merge/cherry-pick/squash first or pass --force to override)"
                    )
            inspections.append((k, rec, info))

        removed_results: list[dict[str, Any]] = []
        for k, rec, info in inspections:
            repo_path = Path(rec["repo_path"]).resolve()
            wt_path = Path(rec["worktree_path"]).resolve()
            branch = str(rec["branch"])

            if wt_path.exists():
                rm_args = [
                    "worktree",
                    "remove",
                    *(["--force"] if force else []),
                    str(wt_path),
                ]
                rm_code, _, rm_err = git_text(repo_path, rm_args)
                if rm_code != 0:
                    if force:
                        shutil.rmtree(wt_path, ignore_errors=True)
                    else:
                        raise HubError(
                            f"git worktree remove failed for slot {k!r}: {rm_err.strip()}"
                        )
            if repo_path.is_dir() and (repo_path / ".git").exists():
                git_text(repo_path, ["worktree", "prune"])

            branch_deleted = False
            if (
                delete_branches
                and repo_path.is_dir()
                and _branch_exists(repo_path, branch) is not None
            ):
                del_code, _, del_err = git_text(repo_path, ["branch", "-D", branch])
                if del_code != 0:
                    raise HubError(
                        f"Failed to delete branch {branch!r}: {del_err.strip()}"
                    )
                branch_deleted = True

            slots_map.pop(k, None)
            cleaned_entry = {
                "slot": k,
                "branch": branch,
                "branch_deleted": branch_deleted,
                "head_sha": info["head_sha"],
                "cleaned_epoch": int(time.time()),
            }
            manifest["cleaned_slots"].append(cleaned_entry)
            removed_results.append(cleaned_entry)

        slots_dir = run_dir / "slots"
        if not slots_map and slots_dir.is_dir():
            try:
                slots_dir.rmdir()
            except OSError:
                pass
        atomic_write_json(run_dir / "manifest.json", manifest)

    return {
        "ok": True,
        "run_id": run_id,
        "removed": removed_results,
        "remaining_slots": sorted(manifest["slots"]),
    }


# --------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dispatch_hub.py",
        description="Deterministic wave planner, live append synchronizer, worker profile registry, and isolated git worktree manager for dlm-dispatch-hub.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser(
        "plan",
        help="Compute DAG waves, write-scope conflicts, live in-flight sync, and parallel batches",
    )
    p_plan.add_argument(
        "--workspace",
        type=Path,
        help="Workspace root directory (auto-detected when omitted)",
    )
    p_plan.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_plan.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier for worker profile lookup (default: 'default')",
    )
    p_plan.add_argument(
        "--require-worker-profile",
        action="store_true",
        help="Fail closed (exit 1) if worker model + thinking_depth have not been confirmed via 'profile set'",
    )
    p_plan.add_argument(
        "--strategy",
        choices=("default", "aggressive"),
        default="default",
        help="Parallelism tier: 'default' (disjoint shared worktree) or 'aggressive' (isolated git worktrees)",
    )
    p_plan.add_argument(
        "--epic", action="append", help="Specific DLM Epic ID(s) to plan (repeatable)"
    )
    p_plan.add_argument(
        "--manifest", type=Path, help="JSON manifest of generic harness tasks"
    )
    p_plan.add_argument(
        "--max-parallel", type=int, help="Cap simultaneous slots per parallel batch"
    )
    p_plan.add_argument(
        "--format",
        choices=("json", "md"),
        default="json",
        help="Output format (default: json)",
    )

    p_prof = sub.add_parser(
        "profile",
        help="Manage user-confirmed worker model and thinking_depth for Hub dispatch (zero hardcoded models)",
    )
    prof_sub = p_prof.add_subparsers(dest="prof_cmd", required=True)

    p_pshow = prof_sub.add_parser(
        "show", help="Show the active session's worker model and thinking_depth profile"
    )
    p_pshow.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_pshow.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_pshow.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )

    p_pset = prof_sub.add_parser(
        "set",
        help="Record user-confirmed worker model and thinking_depth (reused across waves and live appends)",
    )
    p_pset.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_pset.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_pset.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_pset.add_argument(
        "--model",
        required=True,
        help="User-confirmed default worker model identifier (never hardcoded; e.g. harness model ID or 'inherit_host')",
    )
    p_pset.add_argument(
        "--thinking-depth",
        required=True,
        help="User-confirmed default thinking/reasoning depth (e.g. harness effort level or 'inherit_host')",
    )
    p_pset.add_argument(
        "--confirmation",
        required=True,
        help="Verbatim user confirmation quote authorizing this worker model and thinking depth",
    )
    p_pset.add_argument(
        "--carrier",
        help="Worker carrier mode: 'top_level_session' (default; independent top-level conversations), "
        "'manual_window' (user-opened top-level windows), or 'subagent' (requires --carrier-downgrade-confirmation)",
    )
    p_pset.add_argument(
        "--carrier-backend",
        help="Optional top-level conversation backend label (e.g. codex_desktop, antigravity_conversations, claude_desktop, claude_desktop_peer, manual_window)",
    )
    p_pset.add_argument(
        "--carrier-downgrade-confirmation",
        help="Verbatim user quote explicitly authorizing downgrade from top-level conversations to 'subagent' (required when --carrier subagent)",
    )
    p_pset.add_argument(
        "--tier",
        action="append",
        help="Optional complexity tier override '<tier>=<model>@<thinking_depth>' (repeatable, matched against task depth/tier)",
    )
    p_pset.add_argument(
        "--tiers-json",
        help="Optional JSON object mapping tier -> {'model': ..., 'thinking_depth': ...}",
    )
    p_pset.add_argument("--notes", help="Optional session notes")

    p_pclear = prof_sub.add_parser(
        "clear", help="Clear the saved worker execution profile for a session"
    )
    p_pclear.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_pclear.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_pclear.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )

    p_sess = sub.add_parser(
        "session",
        help="Track task-to-top-level-conversation bindings (prevent duplicate dispatch and coordinate across turns)",
    )
    sess_sub = p_sess.add_subparsers(dest="sess_cmd", required=True)

    p_sbind = sess_sub.add_parser(
        "bind",
        help="Bind a dispatched task slot to its independent top-level conversation / thread ID",
    )
    p_sbind.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_sbind.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_sbind.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_sbind.add_argument(
        "--task-id",
        required=True,
        help="Task ID being dispatched (e.g. 'E001/S002' or 'T001')",
    )
    p_sbind.add_argument(
        "--worker-session-id",
        required=True,
        help="External top-level conversation/thread ID (or manual window label)",
    )
    p_sbind.add_argument(
        "--carrier",
        help="Carrier override ('top_level_session', 'manual_window', or authorized 'subagent'; defaults to active profile carrier)",
    )
    p_sbind.add_argument(
        "--carrier-downgrade-confirmation",
        help="Verbatim user quote authorizing 'subagent' carrier when not already recorded in the active profile",
    )
    p_sbind.add_argument(
        "--backend",
        help="Optional backend/channel identifier (defaults to profile carrier_backend)",
    )
    p_sbind.add_argument("--title", help="Top-level conversation title")
    p_sbind.add_argument(
        "--cwd", help="Working directory or worktree root assigned to the conversation"
    )
    p_sbind.add_argument(
        "--worktree-run-id", help="Optional aggressive worktree run_id bound to this slot"
    )
    p_sbind.add_argument(
        "--worktree-slot", help="Optional aggressive worktree slot_id bound to this slot"
    )
    p_sbind.add_argument(
        "--model", help="Effective model passed to the worker conversation"
    )
    p_sbind.add_argument(
        "--thinking-depth",
        help="Effective thinking/reasoning depth passed to the worker conversation",
    )
    p_sbind.add_argument(
        "--status",
        choices=tuple(sorted(ACTIVE_WORKER_SESSION_STATES)),
        default="running",
        help="Initial binding status (default: running)",
    )
    p_sbind.add_argument("--notes", help="Optional coordination notes")
    p_sbind.add_argument(
        "--replace",
        action="store_true",
        help="Supersede an existing active binding on the same --task-id",
    )
    p_sbind.add_argument(
        "--require-worker-profile",
        action="store_true",
        help="Fail closed if worker profile has not been confirmed via 'profile set'",
    )

    p_supd = sess_sub.add_parser(
        "update",
        help="Update a bound worker conversation's status/metadata or retire it to history on terminal states",
    )
    p_supd.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_supd.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_supd.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_supd.add_argument("--task-id", help="Target task ID")
    p_supd.add_argument("--worker-session-id", help="Target worker conversation/thread ID")
    p_supd.add_argument(
        "--status",
        choices=tuple(sorted(ALLOWED_WORKER_SESSION_STATES)),
        help="Updated status (terminal states: completed, interrupted, superseded, unbound retire binding to history)",
    )
    p_supd.add_argument("--title", help="Updated conversation title")
    p_supd.add_argument("--cwd", help="Updated working directory")
    p_supd.add_argument("--backend", help="Updated backend label")
    p_supd.add_argument("--worktree-run-id", help="Updated worktree run_id")
    p_supd.add_argument("--worktree-slot", help="Updated worktree slot_id")
    p_supd.add_argument("--notes", help="Updated coordination notes")
    p_supd.add_argument("--result-summary", help="Verified return summary / outcome note")
    p_supd.add_argument("--commit-sha", help="Verified commit SHA produced by the worker")

    p_slist = sess_sub.add_parser(
        "list", help="List bound worker conversations (strictly read-only)"
    )
    p_slist.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_slist.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_slist.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_slist.add_argument("--task-id", help="Filter by task ID")
    p_slist.add_argument(
        "--status",
        choices=tuple(sorted(ALLOWED_WORKER_SESSION_STATES)),
        help="Filter by binding status",
    )
    p_slist.add_argument(
        "--include-history",
        action="store_true",
        help="Include retired historical bindings",
    )

    p_sshow = sess_sub.add_parser(
        "show",
        help="Show the active or latest historical binding for a task or worker conversation ID (strictly read-only)",
    )
    p_sshow.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_sshow.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_sshow.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_sshow.add_argument("--task-id", help="Target task ID")
    p_sshow.add_argument("--worker-session-id", help="Target worker conversation/thread ID")

    p_sunbind = sess_sub.add_parser(
        "unbind",
        help="Detach an active worker conversation binding (retires to history unless --purge)",
    )
    p_sunbind.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_sunbind.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_sunbind.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_sunbind.add_argument("--task-id", help="Target task ID")
    p_sunbind.add_argument("--worker-session-id", help="Target worker conversation/thread ID")
    p_sunbind.add_argument("--reason", help="Optional reason recorded on retirement")
    p_sunbind.add_argument(
        "--purge",
        action="store_true",
        help="Delete the binding without keeping a history entry",
    )

    p_sclear = sess_sub.add_parser(
        "clear", help="Clear the saved worker session registry for a Hub session"
    )
    p_sclear.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_sclear.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_sclear.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )

    p_space = sess_sub.add_parser(
        "pace",
        help="Wait a randomized 1.0-2.0s stagger interval since the last top-level conversation dispatch (strictly read-only)",
    )
    p_space.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_space.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_space.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier (default: 'default')",
    )
    p_space.add_argument(
        "--min-seconds",
        type=float,
        default=DEFAULT_DISPATCH_PACING_MIN_SECONDS,
        help=f"Minimum randomized stagger interval in seconds (default: {DEFAULT_DISPATCH_PACING_MIN_SECONDS})",
    )
    p_space.add_argument(
        "--max-seconds",
        type=float,
        default=DEFAULT_DISPATCH_PACING_MAX_SECONDS,
        help=f"Maximum randomized stagger interval in seconds (default: {DEFAULT_DISPATCH_PACING_MAX_SECONDS})",
    )
    p_space.add_argument(
        "--force",
        action="store_true",
        help="Always wait a full freshly sampled random interval even if no prior dispatch is bound or enough time has elapsed",
    )
    p_space.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute the randomized stagger interval and required wait without sleeping",
    )

    p_man = sub.add_parser(
        "manifest",
        help="Atomically append or update generic harness tasks during live mid-flight dispatch",
    )
    man_sub = p_man.add_subparsers(dest="man_cmd", required=True)

    p_mappend = man_sub.add_parser(
        "append",
        help="Append new task(s) with monotonic auto-IDs, cycle/glob validation, and optional live replan",
    )
    p_mappend.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_mappend.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_mappend.add_argument(
        "--manifest",
        type=Path,
        required=True,
        help="Target JSON manifest path (created automatically if not yet present)",
    )
    p_mappend.add_argument(
        "--from-json",
        type=Path,
        help="JSON file containing a list of tasks or {'tasks': [...]}",
    )
    p_mappend.add_argument(
        "--task",
        action="append",
        help="Inline JSON object string for a task to append (repeatable)",
    )
    p_mappend.add_argument("--id", help="Explicit task ID for single-flag append")
    p_mappend.add_argument(
        "--id-prefix",
        help="Prefix for auto-generated monotonic IDs when 'id' is omitted (default: inferred or 'T')",
    )
    p_mappend.add_argument("--title", help="Task title for single-flag append")
    p_mappend.add_argument(
        "--write",
        action="append",
        help="Authorized write glob for single-flag append (repeatable)",
    )
    p_mappend.add_argument(
        "--generated",
        action="append",
        help="Authorized generated glob for single-flag append (repeatable)",
    )
    p_mappend.add_argument(
        "--deps",
        action="append",
        help="Prerequisite task ID for single-flag append (repeatable)",
    )
    p_mappend.add_argument("--repo", help="Relative git repository/submodule path")
    p_mappend.add_argument("--logical-group", help="Shared semantic coupling group")
    p_mappend.add_argument(
        "--kind",
        choices=tuple(sorted(ALLOWED_MANIFEST_KINDS)),
        help="Task kind for single-flag append ('deliver' or read-only 'investigation')",
    )
    p_mappend.add_argument(
        "--read-only",
        action="store_true",
        help="Mark single-flag append task as read-only (zero write scope without unknown-scope serialization)",
    )
    p_mappend.add_argument("--depth", help="Task complexity/depth label")
    p_mappend.add_argument("--tier", help="Explicit worker profile tier override label")
    p_mappend.add_argument(
        "--status",
        choices=tuple(sorted(ALLOWED_MANIFEST_STATES)),
        default=None,
        help="Initial task status for single-flag append (default: ready)",
    )
    p_mappend.add_argument("--blocked-reason", help="Reason when status is 'blocked'")
    p_mappend.add_argument(
        "--public-layer-justified",
        action="store_true",
        help="Mark public-layer write scope justified by user decision for single-flag append "
        "(requires --public-layer-confirmation)",
    )
    p_mappend.add_argument(
        "--public-layer-confirmation",
        help="Verbatim user quote authorizing the public-layer write scope (required with --public-layer-justified)",
    )
    p_mappend.add_argument("--notes", help="Task notes / settled contracts")
    p_mappend.add_argument(
        "--origin-round",
        help="Tag appended task(s) with user append round/batch provenance",
    )
    p_mappend.add_argument(
        "--replan",
        action="store_true",
        help="Immediately compute and embed the updated dispatch plan in the JSON response",
    )
    p_mappend.add_argument(
        "--strategy",
        choices=("default", "aggressive"),
        default="default",
        help="Strategy when --replan is enabled (default: default)",
    )
    p_mappend.add_argument(
        "--epic",
        action="append",
        help="Optional DLM Epic ID(s) when replanning in hybrid mode",
    )
    p_mappend.add_argument(
        "--max-parallel",
        type=int,
        help="Optional max parallel slots when --replan is enabled",
    )
    p_mappend.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier when --replan is enabled",
    )
    p_mappend.add_argument(
        "--require-worker-profile",
        action="store_true",
        help="Require confirmed worker profile when --replan is enabled",
    )

    p_mupdate = man_sub.add_parser(
        "update",
        help="Update task status, authorization, write scope, or dependencies mid-flight",
    )
    p_mupdate.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_mupdate.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_mupdate.add_argument(
        "--manifest", type=Path, required=True, help="Existing JSON manifest path"
    )
    p_mupdate.add_argument(
        "--id",
        dest="ids",
        action="append",
        required=True,
        help="Task ID to update (repeatable)",
    )
    p_mupdate.add_argument(
        "--status",
        choices=tuple(sorted(ALLOWED_MANIFEST_STATES)),
        help="New task status (e.g. active, done, ready, blocked, dropped)",
    )
    p_mupdate.add_argument("--blocked-reason", help="Set/update blocked reason")
    p_mupdate.add_argument(
        "--clear-blocked",
        action="store_true",
        help="Clear blocked_reason (and transition 'blocked' -> 'ready' unless --status overrides)",
    )
    p_mupdate.add_argument("--title", help="Update task title (single --id only)")
    p_mupdate.add_argument(
        "--kind",
        choices=tuple(sorted(ALLOWED_MANIFEST_KINDS)),
        help="Update task kind ('deliver' or 'investigation')",
    )
    p_mupdate.add_argument(
        "--read-only",
        choices=("true", "false"),
        help="Update read_only boolean flag",
    )
    p_mupdate.add_argument("--depth", help="Update task depth label")
    p_mupdate.add_argument("--tier", help="Update explicit worker tier label")
    p_mupdate.add_argument("--logical-group", help="Update logical_group")
    p_mupdate.add_argument(
        "--public-layer-justified",
        choices=("true", "false"),
        help="Set public_layer_justified boolean flag ('true' requires --public-layer-confirmation)",
    )
    p_mupdate.add_argument(
        "--public-layer-confirmation",
        help="Verbatim user quote authorizing the public-layer write scope (required with --public-layer-justified true)",
    )
    p_mupdate.add_argument(
        "--add-write", action="append", help="Append write glob (repeatable)"
    )
    p_mupdate.add_argument(
        "--remove-write", action="append", help="Remove write glob (repeatable)"
    )
    p_mupdate.add_argument(
        "--add-generated", action="append", help="Append generated glob (repeatable)"
    )
    p_mupdate.add_argument(
        "--remove-generated",
        action="append",
        help="Remove generated glob (repeatable)",
    )
    p_mupdate.add_argument(
        "--add-dep", action="append", help="Append prerequisite task ID (repeatable)"
    )
    p_mupdate.add_argument(
        "--remove-dep", action="append", help="Remove prerequisite task ID (repeatable)"
    )
    p_mupdate.add_argument("--notes", help="Update task notes")
    p_mupdate.add_argument(
        "--replan",
        action="store_true",
        help="Immediately compute and embed the updated dispatch plan in the JSON response",
    )
    p_mupdate.add_argument(
        "--strategy",
        choices=("default", "aggressive"),
        default="default",
        help="Strategy when --replan is enabled (default: default)",
    )
    p_mupdate.add_argument(
        "--epic",
        action="append",
        help="Optional DLM Epic ID(s) when replanning in hybrid mode",
    )
    p_mupdate.add_argument(
        "--max-parallel",
        type=int,
        help="Optional max parallel slots when --replan is enabled",
    )
    p_mupdate.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier when --replan is enabled",
    )
    p_mupdate.add_argument(
        "--require-worker-profile",
        action="store_true",
        help="Require confirmed worker profile when --replan is enabled",
    )

    p_wt = sub.add_parser(
        "worktree", help="Manage isolated git worktrees for aggressive parallel waves"
    )
    wt_sub = p_wt.add_subparsers(dest="wt_cmd", required=True)

    p_create = wt_sub.add_parser(
        "create", help="Create an isolated git worktree + branch under <cache_dir>"
    )
    p_create.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_create.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_create.add_argument(
        "--session",
        default=DEFAULT_SESSION_ID,
        help="Hub session identifier when --require-worker-profile is enabled",
    )
    p_create.add_argument(
        "--require-worker-profile",
        action="store_true",
        help="Refuse worktree creation if worker model + thinking_depth have not been confirmed",
    )
    p_create.add_argument(
        "--run-id", required=True, help="Safe identifier for this dispatch wave/run"
    )
    p_create.add_argument(
        "--slot", required=True, help="Safe identifier for this worker slot"
    )
    p_create.add_argument(
        "--task-id",
        help="Optional candidate task ID (e.g. 'E001/S002' or 'T001') bound to this isolated worktree slot",
    )
    p_create.add_argument(
        "--repo",
        default=".",
        help="Relative git repository/submodule path (default: '.')",
    )
    p_create.add_argument(
        "--base",
        default="HEAD",
        help="Base commit/ref for the slot branch (default: HEAD)",
    )
    p_create.add_argument(
        "--branch-prefix",
        default="dispatch",
        help="Branch prefix (default: 'dispatch')",
    )
    p_create.add_argument(
        "--allow-dirty-base",
        action="store_true",
        help="Allow creating a slot worktree even when the base repository has uncommitted changes",
    )

    p_inspect = wt_sub.add_parser(
        "inspect",
        help="Audit commits, dirty files, and write boundaries of slot worktrees",
    )
    p_inspect.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_inspect.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_inspect.add_argument("--run-id", required=True, help="Dispatch run identifier")
    p_inspect.add_argument(
        "--slot",
        help="Specific slot identifier (inspects all slots in run when omitted)",
    )
    p_inspect.add_argument(
        "--allowed-write",
        action="append",
        help="Allowed relative write glob (repeatable)",
    )
    p_inspect.add_argument(
        "--forbidden",
        action="append",
        help="Forbidden relative write glob (repeatable)",
    )

    p_clean = wt_sub.add_parser(
        "cleanup", help="Safely remove merged worktrees and temporary slot branches"
    )
    p_clean.add_argument("--workspace", type=Path, help="Workspace root directory")
    p_clean.add_argument("--cache-dir", type=Path, help="Override cache directory")
    p_clean.add_argument("--run-id", required=True, help="Dispatch run identifier")
    p_clean.add_argument(
        "--slot", help="Specific slot identifier (cleans all slots in run when omitted)"
    )
    p_clean.add_argument(
        "--target-ref",
        default="HEAD",
        help="Integration ref that slot commits must be merged/cherry-picked into (default: HEAD)",
    )
    p_clean.add_argument(
        "--delete-branches",
        action="store_true",
        help="Also delete merged temporary slot branches",
    )
    p_clean.add_argument(
        "--force", action="store_true", help="Force removal even if dirty or unmerged"
    )

    return parser


def _collect_cli_append_entries(args: argparse.Namespace) -> list[dict[str, Any]]:
    incoming: list[dict[str, Any]] = []
    if args.from_json is not None:
        src = args.from_json.expanduser()
        if not src.is_file():
            raise HubUsageError(f"--from-json file not found: {args.from_json}")
        try:
            raw_src = json.loads(src.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise HubUsageError(
                f"Invalid JSON in --from-json {args.from_json}: {exc}"
            ) from exc
        if isinstance(raw_src, list):
            incoming.extend(raw_src)
        elif isinstance(raw_src, dict) and isinstance(raw_src.get("tasks"), list):
            incoming.extend(raw_src["tasks"])
        else:
            raise HubUsageError(
                "--from-json must contain a JSON list of tasks or {'tasks': [...]}"
            )

    for idx, raw_t in enumerate(args.task or []):
        try:
            parsed_t = json.loads(raw_t)
        except json.JSONDecodeError as exc:
            raise HubUsageError(f"Invalid JSON in --task #{idx}: {exc}") from exc
        if not isinstance(parsed_t, dict):
            raise HubUsageError(f"--task #{idx} must be a JSON object")
        incoming.append(parsed_t)

    has_single_flags = any(
        [
            args.title is not None,
            args.id is not None,
            args.status is not None,
            args.kind is not None,
            args.read_only,
            bool(args.write),
            bool(args.generated),
            bool(args.deps),
            args.repo is not None,
            args.logical_group is not None,
            args.depth is not None,
            args.tier is not None,
            args.blocked_reason is not None,
            args.public_layer_justified,
            args.public_layer_confirmation is not None,
            args.notes is not None,
        ]
    )
    if has_single_flags:
        if args.title is None and args.id is None:
            raise HubUsageError(
                "Single-task flag append requires at least --title (or --id)"
            )
        single: dict[str, Any] = {"status": args.status or "ready"}
        if args.id is not None:
            single["id"] = args.id
        if args.title is not None:
            single["title"] = args.title
        if args.kind is not None:
            single["kind"] = args.kind
        if args.read_only:
            single["read_only"] = True
        if args.write:
            single["write"] = list(args.write)
        if args.generated:
            single["generated"] = list(args.generated)
        if args.deps:
            single["deps"] = list(args.deps)
        if args.repo is not None:
            single["repo"] = args.repo
        if args.logical_group is not None:
            single["logical_group"] = args.logical_group
        if args.depth is not None:
            single["depth"] = args.depth
        if args.tier is not None:
            single["tier"] = args.tier
        if args.blocked_reason is not None:
            single["blocked_reason"] = args.blocked_reason
        if args.public_layer_confirmation is not None and not args.public_layer_justified:
            raise HubUsageError(
                "--public-layer-confirmation must be passed together with --public-layer-justified"
            )
        if args.public_layer_justified:
            single["public_layer_justified"] = True
            if args.public_layer_confirmation is not None:
                single["public_layer_confirmation"] = _require_clean_nonempty(
                    args.public_layer_confirmation, "--public-layer-confirmation"
                )
        if args.notes is not None:
            single["notes"] = args.notes
        incoming.append(single)

    return incoming


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Shared DLM helpers also shell out to `git status`; never let the Hub refresh the index
    # (an optional lock) while workers may be running git in the same worktree.
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        ctx = resolve_hub_context(
            getattr(args, "workspace", None), getattr(args, "cache_dir", None)
        )
        if args.cmd == "plan":
            manifest_path = (
                _resolve_manifest_file(ctx, args.manifest, allow_create=False)
                if args.manifest is not None
                else None
            )
            result = build_dispatch_plan(
                ctx,
                strategy=args.strategy,
                epic_filters=args.epic,
                manifest_path=manifest_path,
                max_parallel=args.max_parallel,
                session_id=args.session,
                require_worker_profile=args.require_worker_profile,
            )
            if args.format == "md":
                sys.stdout.write(render_plan_markdown(result))
            else:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "profile":
            if args.prof_cmd == "show":
                res = profile_load(ctx, session_id=args.session)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.prof_cmd == "set":
                res = profile_set(
                    ctx,
                    model=args.model,
                    thinking_depth=args.thinking_depth,
                    confirmation=args.confirmation,
                    session_id=args.session,
                    carrier=args.carrier,
                    carrier_backend=args.carrier_backend,
                    carrier_downgrade_confirmation=args.carrier_downgrade_confirmation,
                    tier_specs=args.tier,
                    tiers_json=args.tiers_json,
                    notes=args.notes,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.prof_cmd == "clear":
                res = profile_clear(ctx, session_id=args.session)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

        if args.cmd == "session":
            if args.sess_cmd == "bind":
                res = session_bind(
                    ctx,
                    task_id=args.task_id,
                    worker_session_id=args.worker_session_id,
                    session_id=args.session,
                    carrier=args.carrier,
                    carrier_downgrade_confirmation=args.carrier_downgrade_confirmation,
                    backend=args.backend,
                    title=args.title,
                    cwd=args.cwd,
                    worktree_run_id=args.worktree_run_id,
                    worktree_slot=args.worktree_slot,
                    model=args.model,
                    thinking_depth=args.thinking_depth,
                    status=args.status,
                    notes=args.notes,
                    replace=args.replace,
                    require_worker_profile=args.require_worker_profile,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.sess_cmd == "update":
                res = session_update(
                    ctx,
                    session_id=args.session,
                    task_id=args.task_id,
                    worker_session_id=args.worker_session_id,
                    status=args.status,
                    title=args.title,
                    cwd=args.cwd,
                    backend=args.backend,
                    worktree_run_id=args.worktree_run_id,
                    worktree_slot=args.worktree_slot,
                    notes=args.notes,
                    result_summary=args.result_summary,
                    commit_sha=args.commit_sha,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.sess_cmd == "list":
                res = session_list(
                    ctx,
                    session_id=args.session,
                    task_id=args.task_id,
                    status=args.status,
                    include_history=args.include_history,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.sess_cmd == "show":
                res = session_show(
                    ctx,
                    session_id=args.session,
                    task_id=args.task_id,
                    worker_session_id=args.worker_session_id,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.sess_cmd == "unbind":
                res = session_unbind(
                    ctx,
                    session_id=args.session,
                    task_id=args.task_id,
                    worker_session_id=args.worker_session_id,
                    reason=args.reason,
                    purge=args.purge,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.sess_cmd == "clear":
                res = session_clear(ctx, session_id=args.session)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.sess_cmd == "pace":
                res = session_pace(
                    ctx,
                    session_id=args.session,
                    min_seconds=args.min_seconds,
                    max_seconds=args.max_seconds,
                    force=args.force,
                    dry_run=args.dry_run,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

        if args.cmd == "manifest":
            if args.man_cmd == "append":
                mpath = _resolve_manifest_file(ctx, args.manifest, allow_create=True)
                entries = _collect_cli_append_entries(args)
                res = manifest_append(
                    ctx,
                    manifest_path=mpath,
                    incoming_entries=entries,
                    id_prefix=args.id_prefix,
                    origin_round=args.origin_round,
                    replan=args.replan,
                    strategy=args.strategy,
                    epic_filters=args.epic,
                    max_parallel=args.max_parallel,
                    session_id=args.session,
                    require_worker_profile=args.require_worker_profile,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.man_cmd == "update":
                mpath = _resolve_manifest_file(ctx, args.manifest, allow_create=False)
                pub_j: bool | None = None
                if args.public_layer_justified is not None:
                    pub_j = args.public_layer_justified == "true"
                ro_val: bool | None = None
                if args.read_only is not None:
                    ro_val = args.read_only == "true"
                res = manifest_update(
                    ctx,
                    manifest_path=mpath,
                    target_ids=args.ids,
                    status=args.status,
                    blocked_reason=args.blocked_reason,
                    clear_blocked=args.clear_blocked,
                    title=args.title,
                    kind=args.kind,
                    read_only=ro_val,
                    depth=args.depth,
                    tier=args.tier,
                    logical_group=args.logical_group,
                    public_layer_justified=pub_j,
                    public_layer_confirmation=args.public_layer_confirmation,
                    add_write=args.add_write,
                    remove_write=args.remove_write,
                    add_generated=args.add_generated,
                    remove_generated=args.remove_generated,
                    add_deps=args.add_dep,
                    remove_deps=args.remove_dep,
                    notes=args.notes,
                    replan=args.replan,
                    strategy=args.strategy,
                    epic_filters=args.epic,
                    max_parallel=args.max_parallel,
                    session_id=args.session,
                    require_worker_profile=args.require_worker_profile,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

        if args.cmd == "worktree":
            if args.wt_cmd == "create":
                res = worktree_create(
                    ctx,
                    run_id=args.run_id,
                    slot_id=args.slot,
                    task_id=args.task_id,
                    repo_arg=args.repo,
                    base_ref=args.base,
                    branch_prefix=args.branch_prefix,
                    allow_dirty_base=args.allow_dirty_base,
                    session_id=args.session,
                    require_worker_profile=args.require_worker_profile,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.wt_cmd == "inspect":
                res = worktree_inspect(
                    ctx,
                    run_id=args.run_id,
                    slot_id=args.slot,
                    allowed_write=args.allowed_write,
                    forbidden=args.forbidden,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0 if res["ok"] else 1
            if args.wt_cmd == "cleanup":
                res = worktree_cleanup(
                    ctx,
                    run_id=args.run_id,
                    slot_id=args.slot,
                    target_ref=args.target_ref,
                    delete_branches=args.delete_branches,
                    force=args.force,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
    except HubUsageError as exc:
        print(
            json.dumps(
                {"ok": False, "error_kind": "usage", "error": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    except HubError as exc:
        print(
            json.dumps(
                {"ok": False, "error_kind": "operational", "error": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
