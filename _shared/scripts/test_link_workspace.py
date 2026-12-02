#!/usr/bin/env python3
"""Tests for scripts/link_workspace.py (junction/symlink & copy modes)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

PACK_ROOT = Path(__file__).resolve().parents[2]
LINK_SCRIPT = PACK_ROOT / "scripts" / "link_workspace.py"
SPEC = importlib.util.spec_from_file_location("dlm_link_workspace", LINK_SCRIPT)
assert SPEC is not None and SPEC.loader is not None
LINKER = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = LINKER
SPEC.loader.exec_module(LINKER)


class LinkWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="dlm_ws_link_")).resolve()

    def tearDown(self) -> None:
        # Remove junctions/symlinks safely before rmtree so targets in PACK_ROOT are never touched.
        for candidate in (
            self.ws / ".claude" / "skills",
            *(self.ws / ".agents" / "skills" / name for name in (*LINKER.SKILL_NAMES, "_shared")),
        ):
            if LINKER.is_link(candidate):
                if candidate.is_dir() and not candidate.is_symlink():
                    os.rmdir(candidate)  # Windows junction removal
                else:
                    candidate.unlink()
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_link_check_and_idempotent_apply_with_claude_placeholder(self) -> None:
        # Prepare Git's plain-file symlink placeholder at .claude/skills
        (self.ws / ".claude").mkdir(parents=True)
        (self.ws / ".claude" / "skills").write_bytes(b"../.agents/skills\n")

        check_before = LINKER.setup_links(self.ws, check=True)
        self.assertFalse(check_before["ok"])

        applied = LINKER.setup_links(self.ws, check=False)
        self.assertTrue(applied["ok"])

        check_after = LINKER.setup_links(self.ws, check=True)
        self.assertTrue(check_after["ok"])

        # Re-running is idempotent ("unchanged")
        second = LINKER.setup_links(self.ws, check=False)
        self.assertTrue(second["ok"])
        self.assertTrue(all(r["action"] == "unchanged" for r in second["links"]))

        # Verify forwarding CLI works through the linked entrypoint!
        (self.ws / "dlm.config.json").write_text('{"knowledge_dir": "docs_task", "cache_dir": "out"}\n', encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(self.ws / ".agents" / "skills" / "dlm-task" / "scripts" / "dlm.py"), "paths", "--json"],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["root"], self.ws.as_posix())
        self.assertEqual(data["knowledge_dir"], (self.ws / "docs_task").as_posix())

    def test_existing_real_directory_is_not_overwritten(self) -> None:
        real_dir = self.ws / ".agents" / "skills" / "dlm-task"
        real_dir.mkdir(parents=True)
        (real_dir / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(ValueError):
            LINKER.setup_links(self.ws, check=False)
        self.assertTrue((real_dir / "keep.txt").is_file())

    def test_copy_mode_populates_standalone_workspace(self) -> None:
        copied = LINKER.setup_copy(self.ws)
        self.assertTrue(copied["ok"])
        self.assertTrue((self.ws / ".agents" / "skills" / "dlm-task" / "SKILL.md").is_file())
        self.assertTrue((self.ws / ".agents" / "skills" / "dlm-dispatch-hub" / "SKILL.md").is_file())
        self.assertTrue((self.ws / ".agents" / "skills" / "_shared" / "scripts" / "dlm.py").is_file())
        with self.assertRaises(ValueError):
            LINKER.setup_copy(self.ws, force=False)


import os  # noqa: E402

if __name__ == "__main__":
    unittest.main()
