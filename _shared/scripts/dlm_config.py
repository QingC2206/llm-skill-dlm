#!/usr/bin/env python3
"""Host discovery and configuration for the DLM pack.

The pack never embeds host paths. Everything host-specific comes from two optional JSON
files at the host root and one optional policy file in ``<knowledge_dir>/``:

- ``dlm.config.json`` (host root, tracked in Git, optional)::

      {"knowledge_dir": "docs_task", "tasks_dir": "docs_task/Tasks",
       "cache_dir": "out", "locale": "zh-CN",
       "policy": "docs_task/dlm.policy.json"}

- ``dlm.config.local.json`` (host root, gitignored per machine, optional)::

      {"cache_dir": "E:/dlm-cache/my-project"}

- policy file (optional, defaults to ``<knowledge_dir>/dlm.policy.json``).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILE = "dlm.config.json"
LOCAL_CONFIG_FILE = "dlm.config.local.json"
CACHE_DIR_TOKEN = "<cache_dir>"

ALLOWED_CONFIG_KEYS = frozenset({"knowledge_dir", "tasks_dir", "cache_dir", "locale", "policy"})
LOCAL_ALLOWED_KEYS = frozenset({"cache_dir"})

DEFAULT_KNOWLEDGE_DIR = "docs-llm"
KNOWN_KNOWLEDGE_DIRS = ("docs-llm", "doc_llm", "docs_llm", "docs_task")
_SKILL_CONTAINER_DOTDIRS = frozenset({".agents", ".agent", "_agents", "_agent", ".claude"})

DEFAULT_TRIGGERS = [
    "全面", "深度", "完整", "全量", "全部", "所有", "逐项", "一比一", "1:1", "对齐", "匹配",
    "无遗漏", "不要遗漏", "彻底", "无劣化", "完整复审",
    "comprehensive", "exhaustive", "all items", "every", "parity", "one-to-one", "full coverage",
]

# Compound words that contain a trigger but carry no coverage meaning
# (e.g. "所有权" = ownership, "深度图" = depth image).
NON_COVERAGE_COMPOUNDS = ("所有权", "所有者", "深度图")


def find_trigger(text: str, triggers: list[str]) -> str | None:
    """Return the first coverage trigger in ``text``, ignoring known non-coverage compounds."""
    lowered = (text or "").lower()
    for compound in NON_COVERAGE_COMPOUNDS:
        lowered = lowered.replace(compound, " ")
    return next((t for t in triggers if t and t.lower() in lowered), None)


DEFAULT_POLICY: dict[str, Any] = {
    # Paths whose modification by a task requires a responsibility justification.
    "public_layers": [],
    # Field names of that justification; each must be filled before close.
    "public_layer_justification": ["phenomenon", "why_here", "files", "how", "risk", "boundary"],
    # [{"name": "...", "paths": ["glob/**"], "command": "how to run (informational)"}]
    "gates": [],
    # [{"name": "...", "sides": [["layerA/**"], ["layerB/**"]], "message": "..."}]
    "layer_coupling_rules": [],
    # When true, persisted Epic ledger evidence locators may not point into cache_dir.
    "forbid_cache_evidence": False,
    "inventory_triggers_extra": [],
    # When required is true, `epic create` refuses an Epic without all seven route card answers (Q1–Q7).
    "route_card": {"required": False},
    # When required is true, creating/editing/starting an Epic or Subtask refuses incomplete cold-start context (I16).
    "cold_start": {
        "required": False,
        "min_epic_field_chars": 20,
        "min_epic_scope_chars": 15,
        "min_task_design_chars": 24,
    },
    # When require_committed is true, `close` refuses while this task's attributed changes are still uncommitted.
    "close": {"require_committed": False},
    "epic": {"max_subtasks": 10, "max_chain_depth": 4, "max_external_epics": 2,
             "max_task_owner_roots": 3, "max_task_obligations": 5,
             "max_task_body_lines": 200, "max_dated_lines": 12},
}


class DlmError(Exception):
    """Deterministic, user-facing failure (exit code 1)."""


class DlmUsageError(Exception):
    """Bad arguments or target (exit code 2)."""


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise DlmUsageError(f"{path}: JSON 无法解析：{exc}") from exc
    if not isinstance(data, dict):
        raise DlmUsageError(f"{path}: 顶层必须是对象")
    return data


def _read_host_config(root: Path) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    cfg_path = root / CONFIG_FILE
    if cfg_path.is_file():
        data = _read_json(cfg_path)
        unknown = sorted(set(data) - ALLOWED_CONFIG_KEYS)
        if unknown:
            raise DlmUsageError(
                f"{cfg_path}: 未知配置字段 {', '.join(repr(k) for k in unknown)}"
                f"（仅支持 {', '.join(sorted(ALLOWED_CONFIG_KEYS))}）"
            )
        merged.update(data)

    local_path = root / LOCAL_CONFIG_FILE
    if local_path.is_file():
        local_data = _read_json(local_path)
        unknown_local = sorted(set(local_data) - ALLOWED_CONFIG_KEYS)
        if unknown_local:
            raise DlmUsageError(
                f"{local_path}: 未知配置字段 {', '.join(repr(k) for k in unknown_local)}"
                f"（本机覆盖仅允许 {', '.join(sorted(LOCAL_ALLOWED_KEYS))}）"
            )
        disallowed_shared = sorted(set(local_data) - LOCAL_ALLOWED_KEYS)
        if disallowed_shared:
            raise DlmUsageError(
                f"{local_path}: 不允许在本机覆盖共享契约字段 {', '.join(repr(k) for k in disallowed_shared)}"
                f"（本机覆盖仅允许 {', '.join(sorted(LOCAL_ALLOWED_KEYS))}；共享字段请在 {CONFIG_FILE} 中维护）"
            )
        merged.update(local_data)
    return merged


def _is_inside_skills_tree(candidate: Path) -> bool:
    """True when ``candidate`` lies at or inside ``<dotdir>/skills/...``."""
    parts = candidate.parts
    for idx in range(len(parts) - 1):
        if parts[idx] in _SKILL_CONTAINER_DOTDIRS and parts[idx + 1] == "skills":
            return True
    return False


# Public names for sibling skills (e.g. dlm-dispatch-hub) that share host discovery rules.
SKILL_CONTAINER_DOTDIRS = _SKILL_CONTAINER_DOTDIRS
is_inside_skills_tree = _is_inside_skills_tree


def find_root(start: Path | None = None) -> Path:
    env = os.environ.get("DLM_PROJECT_ROOT", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    origins = [(start or Path.cwd()).resolve()]
    if start is None:
        origins.append(Path(__file__).resolve().parent)
    for origin in origins:
        current = origin.parent if origin.is_file() else origin
        candidates = [c for c in (current, *current.parents) if not _is_inside_skills_tree(c)]
        for candidate in candidates:
            if (candidate / CONFIG_FILE).is_file() or (candidate / LOCAL_CONFIG_FILE).is_file():
                return candidate
        for candidate in candidates:
            if any((candidate / name).is_dir() for name in KNOWN_KNOWLEDGE_DIRS):
                return candidate
    raise DlmUsageError(
        f"未找到宿主根目录：向上没有 {CONFIG_FILE} 或 {'/、'.join(KNOWN_KNOWLEDGE_DIRS)}/；"
        f"可设置 DLM_PROJECT_ROOT 或在宿主根创建空的 {DEFAULT_KNOWLEDGE_DIR}/。"
    )


def _resolve_dir_setting(root: Path, raw_value: Any, *, source_label: str) -> Path:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise DlmUsageError(f"{source_label}: 路径配置必须是非空字符串")
    raw_str = raw_value.strip()
    if os.name == "nt" and raw_str.startswith(("/", "\\")) and not raw_str.startswith(("\\\\", "//")):
        raise DlmUsageError(
            f"{source_label}: Windows 下不支持无盘符的根相对路径 {raw_str!r}；"
            "请填写带盘符的绝对路径（如 E:/dlm-cache/...）或相对于宿主根的路径"
        )
    expanded = Path(raw_str).expanduser()
    return expanded.resolve() if expanded.is_absolute() else (root / expanded).resolve()


def resolve_cache_dir(root: Path, config: dict[str, Any] | None = None) -> Path:
    """Resolve the active cache directory for ``root``.

    Priority:
      1. ``DLM_CACHE_DIR`` environment variable (when non-empty).
      2. ``cache_dir`` in ``dlm.config.local.json`` at ``root``.
      3. ``cache_dir`` in ``dlm.config.json`` at ``root``.
      4. ``out`` under ``root``.
    """
    env_cache = os.environ.get("DLM_CACHE_DIR", "").strip()
    if env_cache:
        return _resolve_dir_setting(root, env_cache, source_label="DLM_CACHE_DIR")
    if config is None:
        config = _read_host_config(root)
    if "cache_dir" in config:
        label = (
            f"{LOCAL_CONFIG_FILE}.cache_dir"
            if (root / LOCAL_CONFIG_FILE).is_file()
            else f"{CONFIG_FILE}.cache_dir"
        )
        return _resolve_dir_setting(root, config["cache_dir"], source_label=label)
    return (root / "out").resolve()


def resolve_knowledge_dir_name(root: Path, config: dict[str, Any] | None = None) -> str:
    """Resolve the active knowledge directory name (or path string) for ``root``.

    Priority:
      1. Explicit ``knowledge_dir`` in ``dlm.config.json`` at ``root``.
      2. Explicit ``DLM_DOC_LLM_DIR`` env var when it exists under ``root`` or no known
         directory exists yet under ``root``.
      3. Existing directory on disk among ``KNOWN_KNOWLEDGE_DIRS``
         (``docs-llm``, ``doc_llm``, ``docs_llm``, ``docs_task``).
      4. ``DEFAULT_KNOWLEDGE_DIR`` (``docs-llm``).
    """
    if config is None and (root / CONFIG_FILE).is_file():
        try:
            config = _read_json(root / CONFIG_FILE)
        except Exception:
            config = {}
    if config and config.get("knowledge_dir"):
        raw_kb = str(config["knowledge_dir"]).replace("\\", "/")
        return raw_kb.rstrip("/") if Path(raw_kb).is_absolute() or ":" in raw_kb else raw_kb.strip("/")
    env_dir = os.environ.get("DLM_DOC_LLM_DIR", "").replace("\\", "/").strip("/")
    if env_dir and ((root / env_dir).is_dir() or not any((root / d).is_dir() for d in KNOWN_KNOWLEDGE_DIRS)):
        return env_dir
    for name in KNOWN_KNOWLEDGE_DIRS:
        if (root / name).is_dir():
            return name
    return env_dir or DEFAULT_KNOWLEDGE_DIR


@dataclass
class Host:
    root: Path
    knowledge_dir: Path
    tasks_dir: Path
    cache_dir: Path
    locale: str
    policy: dict[str, Any] = field(default_factory=dict)
    policy_path: Path | None = None

    def rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return path.as_posix()

    def expand_cache_path(self, raw: str) -> Path:
        value = (raw or "").strip()
        if value == CACHE_DIR_TOKEN:
            return self.cache_dir.resolve()
        if value.startswith(f"{CACHE_DIR_TOKEN}/") or value.startswith(f"{CACHE_DIR_TOKEN}\\"):
            sub = value[len(CACHE_DIR_TOKEN) + 1:].lstrip("/\\")
            return (self.cache_dir / sub).resolve()
        expanded = Path(value).expanduser()
        return expanded.resolve() if expanded.is_absolute() else (self.root / expanded).resolve()

    def is_in_cache_dir(self, path: Path) -> bool:
        resolved = path.resolve()
        cache_root = self.cache_dir.resolve()
        return resolved == cache_root or cache_root in resolved.parents

    def paths_dict(self) -> dict[str, Any]:
        return {
            "root": self.root.resolve().as_posix(),
            "knowledge_dir": self.knowledge_dir.resolve().as_posix(),
            "tasks_dir": self.tasks_dir.resolve().as_posix(),
            "cache_dir": self.cache_dir.resolve().as_posix(),
            "policy_path": self.policy_path.resolve().as_posix() if self.policy_path else None,
            "locale": self.locale,
        }

    @property
    def triggers(self) -> list[str]:
        return DEFAULT_TRIGGERS + list(self.policy.get("inventory_triggers_extra") or [])


def load_host(start: Path | None = None, *, root: Path | None = None) -> Host:
    """Load the host configuration.

    ``root`` anchors the host at an already-discovered workspace root (skipping
    ``DLM_PROJECT_ROOT`` and upward discovery); otherwise the root is found from ``start``.
    """
    root = Path(root).expanduser().resolve() if root is not None else find_root(start)
    config = _read_host_config(root)
    if "knowledge_dir" in config:
        knowledge = _resolve_dir_setting(root, config["knowledge_dir"], source_label=f"{CONFIG_FILE}.knowledge_dir")
    else:
        kb_name = resolve_knowledge_dir_name(root, config)
        knowledge = root / kb_name
    if "tasks_dir" in config:
        tasks = _resolve_dir_setting(root, config["tasks_dir"], source_label=f"{CONFIG_FILE}.tasks_dir")
    else:
        tasks = knowledge / "Tasks"
    cache = resolve_cache_dir(root, config)
    if "policy" in config:
        policy_path: Path | None = _resolve_dir_setting(root, config["policy"], source_label=f"{CONFIG_FILE}.policy")
    else:
        policy_path = knowledge / "dlm.policy.json"
    policy = dict(DEFAULT_POLICY)
    if policy_path is not None and policy_path.is_file():
        policy = _merge(DEFAULT_POLICY, _read_json(policy_path))
    else:
        policy_path = None
    return Host(
        root=root,
        knowledge_dir=knowledge,
        tasks_dir=tasks,
        cache_dir=cache,
        locale=str(config.get("locale", "zh-CN")),
        policy=policy,
        policy_path=policy_path,
    )
