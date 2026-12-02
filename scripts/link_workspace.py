#!/usr/bin/env python3
"""Expose or copy this DLM skill pack into a host workspace.

Default link mode uses directory junctions on Windows and relative symlinks on
macOS/Linux, matching the UI skill pack convention. Existing regular directories
and conflicting links are never overwritten silently. Pass ``--copy`` for standalone
projects that vendor a plain copy instead of submodule links.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

PACK_ROOT = Path(__file__).resolve().parents[1]
SKILL_NAMES = (
    "dlm-task",
    "dlm-load",
    "dlm-review",
    "dlm-knowledge",
    "dlm-multi-llm-lease",
    "dlm-dispatch-hub",
)


def is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def claude_placeholder(path: Path, workspace: Path) -> bool:
    return (
        path == workspace / ".claude" / "skills"
        and not is_link(path)
        and path.is_file()
        and path.read_bytes().strip() == b"../.agents/skills"
    )


def inspect_link(path: Path, target: Path, workspace: Path) -> str:
    if not path.parent.resolve().is_relative_to(workspace):
        raise ValueError(f"Link parent escapes workspace: {path}")
    if is_link(path):
        if path.resolve() == target.resolve() and path.is_dir():
            return "linked"
        raise ValueError(f"Conflicting or broken link; left untouched: {path}")
    if not os.path.lexists(path):
        return "missing"
    if claude_placeholder(path, workspace):
        return "git-placeholder"
    raise ValueError(f"Existing file/directory; left untouched: {path}")


def create_link(path: Path, target: Path) -> None:
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise ValueError("PowerShell is required to create Windows junctions")
        env = os.environ.copy()
        env["DLM_PACK_LINK_PATH"] = str(path)
        env["DLM_PACK_LINK_TARGET"] = str(target)
        subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference = 'Stop'; "
                "New-Item -ItemType Junction -Path $env:DLM_PACK_LINK_PATH "
                "-Target $env:DLM_PACK_LINK_TARGET | Out-Null",
            ],
            env=env,
            check=True,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        path.symlink_to(os.path.relpath(target, path.parent), target_is_directory=True)


def _validate_pack_sources() -> dict[str, Path]:
    sources: dict[str, Path] = {}
    for skill in SKILL_NAMES:
        target = PACK_ROOT / skill
        if not target.is_dir() or not (target / "SKILL.md").is_file():
            raise ValueError(f"Incomplete DLM pack: {target / 'SKILL.md'}")
        sources[f".agents/skills/{skill}"] = target
    shared = PACK_ROOT / "_shared"
    if not shared.is_dir() or not (shared / "scripts" / "dlm.py").is_file():
        raise ValueError(f"Incomplete DLM pack: {shared / 'scripts' / 'dlm.py'}")
    sources[".agents/skills/_shared"] = shared
    return sources


def setup_links(workspace: Path, *, check: bool, include_claude: bool = True) -> dict:
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError(f"Not a workspace directory: {workspace}")
    if workspace == PACK_ROOT or workspace.is_relative_to(PACK_ROOT):
        raise ValueError("The host workspace must be outside the DLM skill pack")

    sources = _validate_pack_sources()
    if include_claude:
        claude_target = workspace / ".agents" / "skills"
        if not claude_target.resolve().is_relative_to(workspace):
            raise ValueError(f"Shared skills directory escapes workspace: {claude_target}")
        if claude_target.exists() and not claude_target.is_dir():
            raise ValueError(f"Shared skills location is not a directory: {claude_target}")
        sources[".claude/skills"] = claude_target

    rows = [
        {
            "path": str(workspace / rel_name),
            "target": str(target),
            "status": inspect_link(workspace / rel_name, target, workspace),
        }
        for rel_name, target in sources.items()
    ]
    if not check:
        for row in rows:
            path, target = Path(row["path"]), Path(row["target"])
            current = inspect_link(path, target, workspace)
            if current == "linked":
                row["action"] = "unchanged"
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if current == "git-placeholder":
                if not claude_placeholder(path, workspace):
                    raise ValueError(f"Placeholder changed; left untouched: {path}")
                path.unlink()
            create_link(path, target)
            row["action"] = "created"
            row["status"] = inspect_link(path, target, workspace)
    return {
        "ok": all(row["status"] == "linked" for row in rows),
        "mode": "check" if check else "link",
        "pack": str(PACK_ROOT),
        "workspace": str(workspace),
        "links": rows,
    }


def setup_copy(workspace: Path, *, force: bool = False) -> dict:
    workspace = workspace.resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError(f"Not a workspace directory: {workspace}")
    if workspace == PACK_ROOT or workspace.is_relative_to(PACK_ROOT):
        raise ValueError("The host workspace must be outside the DLM skill pack")

    sources = _validate_pack_sources()
    for rel_name in sources:
        dest = workspace / rel_name
        if is_link(dest):
            raise ValueError(f"Refusing to overwrite link in copy mode: {dest}")
        if os.path.lexists(dest) and not force:
            raise ValueError(f"Destination exists (pass --force-copy to replace): {dest}")

    copied = []
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    for rel_name, src in sources.items():
        dest = workspace / rel_name
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest, ignore=ignore)
        copied.append({"path": str(dest), "source": str(src), "action": "copied"})
    return {
        "ok": True,
        "mode": "copy",
        "pack": str(PACK_ROOT),
        "workspace": str(workspace),
        "entries": copied,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace",
        required=True,
        type=Path,
        help="Host workspace root; the pack location comes from this script",
    )
    parser.add_argument("--check", action="store_true", help="Check links without writing")
    parser.add_argument("--no-claude", action="store_true", help="Do not manage .claude/skills")
    parser.add_argument(
        "--copy",
        action="store_true",
        help="Copy skills and _shared into the host instead of creating links",
    )
    parser.add_argument(
        "--force-copy",
        action="store_true",
        help="Allow --copy to replace existing plain directories",
    )
    args = parser.parse_args(argv)
    if args.copy and args.check:
        print(json.dumps({"ok": False, "error": "--copy cannot be combined with --check"}, ensure_ascii=False))
        return 2
    try:
        if args.copy:
            result = setup_copy(args.workspace, force=args.force_copy)
        else:
            result = setup_links(args.workspace, check=args.check, include_claude=not args.no_claude)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
