#!/usr/bin/env python3
"""Unit and end-to-end integration tests for ``dlm-dispatch-hub``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
HUB_CLI = SCRIPT_DIR / "dispatch_hub.py"
DLM_WRAPPER = SCRIPT_DIR / "dlm.py"


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}"
        )
    return proc.stdout


def _run_hub(*args: str, cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _run_dlm(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env["DLM_PROJECT_ROOT"] = str(cwd)
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(DLM_WRAPPER), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"dlm {' '.join(args)} failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout


class GenericHarnessPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="hub_generic_")).resolve()
        _git(self.ws, "init", "-b", "main")
        (self.ws / "README.md").write_text("# Generic Repo\n", encoding="utf-8")
        _git(self.ws, "add", "README.md")
        _git(self.ws, "commit", "-m", "initial")

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_empty_manifest_produces_clean_empty_plan(self) -> None:
        manifest = self.ws / "empty.json"
        manifest.write_text('{"tasks": []}\n', encoding="utf-8")
        code, out, err = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        self.assertEqual(0, code, err)
        data = json.loads(out)
        self.assertEqual("manifest", data["mode"])
        self.assertEqual("default", data["strategy"])
        self.assertFalse(data["requires_user_confirmation"])
        self.assertEqual([], data["waves"])

    def test_default_vs_aggressive_wave_partitioning_and_merge_order(self) -> None:
        manifest = self.ws / "tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "T1",
                            "title": "Alpha feature A",
                            "write": ["src/alpha/**", "src/registry.py"],
                        },
                        {
                            "id": "T2",
                            "title": "Alpha feature B",
                            "write": ["src/registry.py", "src/alpha_ext/**"],
                        },
                        {
                            "id": "T3",
                            "title": "Beta independent",
                            "write": ["src/beta/**"],
                        },
                        {
                            "id": "T4",
                            "title": "Downstream consumer",
                            "deps": ["T1", "T3"],
                            "write": ["src/gamma/**"],
                        },
                        {
                            "id": "T0",
                            "title": "Already done",
                            "status": "done",
                            "write": ["src/alpha/**"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        # 1. Default mode: T1 & T3 parallel in Wave 1.1; T2 serialized in Wave 1.2; T4 in Wave 2
        code_def, out_def, err_def = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--strategy",
            "default",
        )
        self.assertEqual(0, code_def, err_def)
        plan_def = json.loads(out_def)
        self.assertFalse(plan_def["requires_user_confirmation"])
        self.assertEqual(["1.1", "1.2", "2"], [w["wave"] for w in plan_def["waves"]])

        w11 = plan_def["waves"][0]
        self.assertEqual("parallel_shared_worktree", w11["mode"])
        self.assertEqual(["T1", "T3"], [s["id"] for s in w11["slots"]])
        self.assertEqual(["src/beta/**"], w11["slots"][0]["sibling_foreign_globs"])
        self.assertEqual(
            ["src/alpha/**", "src/registry.py"],
            w11["slots"][1]["sibling_foreign_globs"],
        )

        w12 = plan_def["waves"][1]
        self.assertEqual("serial", w12["mode"])
        self.assertEqual(["T2"], [s["id"] for s in w12["slots"]])

        w2 = plan_def["waves"][2]
        self.assertEqual(["T4"], [s["id"] for s in w2["slots"]])

        # 2. Aggressive mode: T1, T2, T3 grouped into Wave 1 isolated worktrees; T4 STILL stays in Wave 2!
        code_agg, out_agg, err_agg = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--strategy",
            "aggressive",
        )
        self.assertEqual(0, code_agg, err_agg)
        plan_agg = json.loads(out_agg)
        self.assertTrue(plan_agg["requires_user_confirmation"])
        self.assertEqual(["1", "2"], [w["wave"] for w in plan_agg["waves"]])

        agg_w1 = plan_agg["waves"][0]
        self.assertEqual("parallel_isolated_worktree", agg_w1["mode"])
        self.assertEqual(["T1", "T2", "T3"], [s["id"] for s in agg_w1["slots"]])
        # T3 has 0 overlaps -> must be first in suggested_merge_order!
        self.assertEqual("T3", agg_w1["suggested_merge_order"][0])
        self.assertEqual(["T4"], [s["id"] for s in plan_agg["waves"][1]["slots"]])

        # 3. Markdown output format renders cleanly
        code_md, out_md, err_md = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--strategy",
            "aggressive",
            "--format",
            "md",
        )
        self.assertEqual(0, code_md, err_md)
        self.assertIn("# Dispatch Hub Plan (`aggressive`)", out_md)
        self.assertIn("`parallel_isolated_worktree`", out_md)

    def test_logical_group_and_empty_write_scope_safety(self) -> None:
        manifest = self.ws / "coupled.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "C1",
                            "write": ["src/c1/**"],
                            "logical_group": "protocol_v2",
                        },
                        {
                            "id": "C2",
                            "write": ["src/c2/**"],
                            "logical_group": "protocol_v2",
                        },
                        {"id": "U1", "write": []},
                    ]
                }
            ),
            encoding="utf-8",
        )
        # Default mode: C1 and C2 share logical_group, U1 has empty write scope -> all 3 serialized!
        code_d, out_d, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        plan_d = json.loads(out_d)
        self.assertEqual(0, code_d)
        self.assertEqual(3, len(plan_d["waves"]))

        # Aggressive mode: C1 and C2 STILL stay in separate batches because logical_group blocks aggressive too!
        code_a, out_a, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--strategy",
            "aggressive",
        )
        plan_a = json.loads(out_a)
        self.assertEqual(0, code_a)
        for w in plan_a["waves"]:
            slot_ids = {s["id"] for s in w["slots"]}
            self.assertFalse(
                {"C1", "C2"}.issubset(slot_ids),
                "Logically coupled tasks must not share an aggressive wave",
            )

    def test_cycle_duplicate_and_invalid_inputs_fail_closed(self) -> None:
        cyc_file = self.ws / "cycle.json"
        cyc_file.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "A", "deps": ["B"], "write": ["a/**"]},
                        {"id": "B", "deps": ["A"], "write": ["b/**"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        code, _, err = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(cyc_file)
        )
        self.assertEqual(1, code)
        self.assertIn("cycle", err.lower())

        bad_glob = self.ws / "bad_glob.json"
        bad_glob.write_text(
            json.dumps({"tasks": [{"id": "X", "write": ["../escape/**"]}]}),
            encoding="utf-8",
        )
        code_g, _, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(bad_glob)
        )
        self.assertEqual(2, code_g)

        code_mp, _, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(cyc_file),
            "--max-parallel",
            "0",
        )
        self.assertEqual(2, code_mp)

    def test_cwd_autodiscovery_without_workspace_flag_never_hijacks_host_pack_repo(
        self,
    ) -> None:
        manifest = self.ws / "local_tasks.json"
        manifest.write_text(
            '{"tasks": [{"id": "L1", "write": ["src/**"]}]}\n', encoding="utf-8"
        )
        _git(self.ws, "add", "local_tasks.json")
        _git(self.ws, "commit", "-m", "add local manifest")

        # Run from cwd=self.ws WITHOUT --workspace (and clear DLM_PROJECT_ROOT if set in env)
        env = {k: v for k, v in os.environ.items() if k != "DLM_PROJECT_ROOT"}
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(HUB_CLI),
                "plan",
                "--manifest",
                str(manifest),
            ],
            cwd=str(self.ws),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        plan = json.loads(proc.stdout)
        self.assertEqual(self.ws.as_posix(), plan["workspace"])
        self.assertEqual("manifest", plan["mode"])

    def test_cross_kind_code_and_doc_glob_overlap_serialized_in_default(self) -> None:
        manifest = self.ws / "code_doc.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "T_CODE", "write": ["pkg/**"]},
                        {"id": "T_DOC", "write": ["pkg/README.md"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        code_d, out_d, err_d = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--strategy",
            "default",
        )
        self.assertEqual(0, code_d, err_d)
        plan_d = json.loads(out_d)
        self.assertEqual(1, len(plan_d["pairwise_conflicts"]))
        self.assertEqual("doc_write_overlap", plan_d["pairwise_conflicts"][0]["kind"])
        self.assertTrue(plan_d["pairwise_conflicts"][0]["blocks_default_parallel"])
        self.assertEqual(["1.1", "1.2"], [w["wave"] for w in plan_d["waves"]])

        code_a, out_a, err_a = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--strategy",
            "aggressive",
        )
        self.assertEqual(0, code_a, err_a)
        plan_a = json.loads(out_a)
        self.assertEqual(["1"], [w["wave"] for w in plan_a["waves"]])
        self.assertEqual("parallel_isolated_worktree", plan_a["waves"][0]["mode"])

    def test_manifest_blocked_status_holds_task_and_downstream_consumers(self) -> None:
        manifest = self.ws / "blocked.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "B1",
                            "status": "blocked",
                            "blocked_reason": "awaiting API approval",
                            "write": ["a/**"],
                        },
                        {"id": "B2", "deps": ["B1"], "write": ["b/**"]},
                        {"id": "R1", "status": "ready", "write": ["c/**"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        code, out, err = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        self.assertEqual(0, code, err)
        plan = json.loads(out)
        blocked_ids = {b["id"] for b in plan["pre_start_blocked_tasks"]}
        self.assertEqual({"B1", "B2"}, blocked_ids)
        self.assertEqual(
            [["R1"]], [[s["id"] for s in w["slots"]] for w in plan["waves"]]
        )

    def test_standalone_nested_git_repo_and_worktree_under_dlm_ancestor_vs_dlm_submodule(
        self,
    ) -> None:
        outer_dlm = Path(tempfile.mkdtemp(prefix="hub_outer_dlm_")).resolve()
        sub_origin = Path(tempfile.mkdtemp(prefix="hub_dlm_sub_orig_")).resolve()
        sub_own_origin = Path(tempfile.mkdtemp(prefix="hub_own_dlm_orig_")).resolve()
        non_dlm_sub_origin = Path(tempfile.mkdtemp(prefix="hub_nondlm_sub_")).resolve()
        try:
            # 1. Seed outer_dlm as a real DLM Git superproject with an active Epic E001
            _git(outer_dlm, "init", "-b", "main")
            (outer_dlm / "dlm.config.json").write_text(
                json.dumps(
                    {
                        "knowledge_dir": "docs-llm",
                        "tasks_dir": "docs-llm/Tasks",
                        "cache_dir": "out",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (outer_dlm / "docs-llm").mkdir(parents=True)
            (outer_dlm / "mod_outer").mkdir(parents=True)
            (outer_dlm / "mod_outer" / "core.py").write_text(
                "X = 1\n", encoding="utf-8"
            )
            _git(outer_dlm, "add", ".")
            _git(outer_dlm, "commit", "-m", "seed outer dlm")
            _run_dlm(
                outer_dlm,
                "epic",
                "create",
                "外层宿主任务",
                "--slug",
                "outer_ep",
                "--outcome",
                "外层模块完成",
                "--acceptance",
                "单测通过",
                "--write",
                "mod_outer/**",
                "--principle",
                "边界隔离",
                "--confirmation",
                "用户确认创建外层Epic",
            )
            _run_dlm(
                outer_dlm,
                "task",
                "create",
                "E001",
                "外层子任务",
                "--depth",
                "Lite",
                "--depth-reason",
                "局部改动",
                "--write",
                "mod_outer/**",
                "--oblige",
                "外层完成",
                "--derives",
                "O1",
            )

            # 2. Create a standalone non-DLM Git repo (.git directory) nested beneath outer_dlm
            standalone = outer_dlm / "scratch" / "standalone_app"
            (standalone / "src").mkdir(parents=True)
            _git(standalone, "init", "-b", "main")
            (standalone / "src" / "app.py").write_text("APP = 1\n", encoding="utf-8")
            manifest = standalone / "tasks.json"
            manifest.write_text(
                '{"tasks": [{"id": "SA1", "write": ["src/**"]}]}\n', encoding="utf-8"
            )
            _git(standalone, "add", ".")
            _git(standalone, "commit", "-m", "init standalone")
            self.assertTrue((standalone / ".git").is_dir())

            clean_env = {k: v for k, v in os.environ.items() if k != "DLM_PROJECT_ROOT"}

            # Running from standalone/src WITHOUT --workspace must resolve to standalone, NOT outer_dlm!
            proc_sa = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(HUB_CLI),
                    "plan",
                    "--manifest",
                    str(manifest),
                ],
                cwd=str(standalone / "src"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_sa.returncode, proc_sa.stderr)
            plan_sa = json.loads(proc_sa.stdout)
            self.assertEqual(standalone.as_posix(), plan_sa["workspace"])
            self.assertEqual("manifest", plan_sa["mode"])

            # Even without --manifest, standalone non-DLM repo must NOT leak outer_dlm's E001/S001!
            proc_sa_bare = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(standalone / "src"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_sa_bare.returncode, proc_sa_bare.stderr)
            plan_sa_bare = json.loads(proc_sa_bare.stdout)
            self.assertEqual(standalone.as_posix(), plan_sa_bare["workspace"])
            self.assertEqual([], plan_sa_bare["tasks"])

            # 3. Linked git worktree (.git gitfile pointing to worktrees/, NOT modules/) beneath outer_dlm
            linked_wt = outer_dlm / "scratch" / "standalone_wt"
            _git(
                standalone, "worktree", "add", "-b", "wt-branch", str(linked_wt), "HEAD"
            )
            self.assertTrue((linked_wt / ".git").is_file())
            proc_wt = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(linked_wt),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_wt.returncode, proc_wt.stderr)
            self.assertEqual(
                linked_wt.as_posix(), json.loads(proc_wt.stdout)["workspace"]
            )

            # 4. Submodule inside a standalone NON-DLM superproject beneath outer_dlm must stop at non_dlm_super ceiling
            _git(non_dlm_sub_origin, "init", "-b", "main")
            (non_dlm_sub_origin / "lib.py").write_text("L = 1\n", encoding="utf-8")
            _git(non_dlm_sub_origin, "add", ".")
            _git(non_dlm_sub_origin, "commit", "-m", "init nondlm sub")

            non_dlm_super = outer_dlm / "scratch" / "non_dlm_super"
            non_dlm_super.mkdir(parents=True)
            _git(non_dlm_super, "init", "-b", "main")
            _git(
                non_dlm_super, "submodule", "add", str(non_dlm_sub_origin), "child_sub"
            )
            _git(non_dlm_super, "commit", "-m", "add child_sub")
            proc_nd_sub = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(non_dlm_super / "child_sub"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_nd_sub.returncode, proc_nd_sub.stderr)
            self.assertEqual(
                (non_dlm_super / "child_sub").as_posix(),
                json.loads(proc_nd_sub.stdout)["workspace"],
            )
            self.assertEqual([], json.loads(proc_nd_sub.stdout)["tasks"])

            # 5. Explicit DLM_PROJECT_ROOT overrides inner standalone .git boundary when requested
            override_env = dict(clean_env, DLM_PROJECT_ROOT=str(outer_dlm))
            proc_env = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(standalone / "src"),
                env=override_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_env.returncode, proc_env.stderr)
            plan_env = json.loads(proc_env.stdout)
            self.assertEqual(outer_dlm.as_posix(), plan_env["workspace"])
            self.assertEqual(["E001/S001"], [t["id"] for t in plan_env["tasks"]])

            bad_env = dict(
                clean_env, DLM_PROJECT_ROOT=str(outer_dlm / "nonexistent_dir")
            )
            proc_bad_env = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(standalone),
                env=bad_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(2, proc_bad_env.returncode)

            # 6. Submodule (gitfile .git) inside outer_dlm superproject DOES resolve to outer_dlm!
            shutil.rmtree(outer_dlm / "scratch")
            _git(sub_origin, "init", "-b", "main")
            (sub_origin / "pkg").mkdir()
            (sub_origin / "pkg" / "item.py").write_text("I = 1\n", encoding="utf-8")
            _git(sub_origin, "add", ".")
            _git(sub_origin, "commit", "-m", "init sub_in_dlm")
            _git(outer_dlm, "submodule", "add", str(sub_origin), "sub_in_dlm")

            # Also add a submodule that ITSELF carries its own dlm.config.json -> resolves to itself!
            _git(sub_own_origin, "init", "-b", "main")
            (sub_own_origin / "dlm.config.json").write_text(
                '{"knowledge_dir": "docs-llm"}\n', encoding="utf-8"
            )
            (sub_own_origin / "docs-llm").mkdir()
            _git(sub_own_origin, "add", ".")
            _git(sub_own_origin, "commit", "-m", "init sub_own_dlm")
            _git(outer_dlm, "submodule", "add", str(sub_own_origin), "sub_own_dlm")
            _git(outer_dlm, "add", ".")
            _git(outer_dlm, "commit", "-m", "mount submodules")

            proc_sub = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(outer_dlm / "sub_in_dlm" / "pkg"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_sub.returncode, proc_sub.stderr)
            plan_sub = json.loads(proc_sub.stdout)
            self.assertEqual(outer_dlm.as_posix(), plan_sub["workspace"])
            self.assertEqual(["E001/S001"], [t["id"] for t in plan_sub["tasks"]])

            proc_own = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(outer_dlm / "sub_own_dlm"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_own.returncode, proc_own.stderr)
            self.assertEqual(
                (outer_dlm / "sub_own_dlm").as_posix(),
                json.loads(proc_own.stdout)["workspace"],
            )
        finally:
            shutil.rmtree(outer_dlm, ignore_errors=True)
            shutil.rmtree(sub_origin, ignore_errors=True)
            shutil.rmtree(sub_own_origin, ignore_errors=True)
            shutil.rmtree(non_dlm_sub_origin, ignore_errors=True)

    def test_global_skill_symlink_guard_local_skills_cwd_and_nested_worktree_submodules(
        self,
    ) -> None:
        fake_home = Path(tempfile.mkdtemp(prefix="hub_fake_home_")).resolve()
        dlm_ws = Path(tempfile.mkdtemp(prefix="hub_local_skill_dlm_")).resolve()
        leaf_origin = Path(tempfile.mkdtemp(prefix="hub_leaf_orig_")).resolve()
        mid_origin = Path(tempfile.mkdtemp(prefix="hub_mid_orig_")).resolve()
        wt_dlm = Path(tempfile.mkdtemp(prefix="hub_wt_super_")).resolve()
        shutil.rmtree(wt_dlm, ignore_errors=True)
        try:
            # 1. Global $HOME skill symlink (~/.gemini/config/skills/dlm-dispatch-hub -> skill root):
            #    Running WITHOUT --workspace from cwd=global_link MUST fail closed (exit 2) instead of hijacking!
            global_skill_dir = fake_home / ".gemini" / "config" / "skills"
            global_skill_dir.mkdir(parents=True)
            global_link = global_skill_dir / "dlm-dispatch-hub"
            global_link.symlink_to(HUB_CLI.parent.parent, target_is_directory=True)

            env_global_cwd = {
                k: v for k, v in os.environ.items() if k != "DLM_PROJECT_ROOT"
            }
            env_global_cwd["HOME"] = str(fake_home)
            env_global_cwd["USERPROFILE"] = str(fake_home)
            env_global_cwd["PWD"] = str(global_link)
            proc_hijack = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(global_link / "scripts" / "dispatch_hub.py"),
                    "plan",
                ],
                cwd=str(global_link),
                env=env_global_cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(
                2,
                proc_hijack.returncode,
                "Global skill symlink cwd must fail closed instead of hijacking!",
            )
            self.assertIn("global skill directory", proc_hijack.stderr.lower())

            #    Running the same global link FROM cwd=self.ws resolves self.ws cleanly!
            env_from_ws = dict(env_global_cwd, PWD=str(self.ws))
            proc_from_ws = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(global_link / "scripts" / "dispatch_hub.py"),
                    "plan",
                ],
                cwd=str(self.ws),
                env=env_from_ws,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_from_ws.returncode, proc_from_ws.stderr)
            self.assertEqual(
                self.ws.as_posix(), json.loads(proc_from_ws.stdout)["workspace"]
            )

            # 2. Running from inside <generic_ws>/.agents/skills/... even when the skill pack has its OWN .git dir
            #    resolves to <generic_ws> (not .agents/skills/skill-dlm-pack) and finds workspace-relative --manifest!
            (self.ws / "tasks.json").write_text(
                '{"tasks": [{"id": "G1", "write": ["src/**"]}]}\n', encoding="utf-8"
            )
            cloned_pack_in_gen = (
                self.ws / ".agents" / "skills" / "skill-dlm-pack" / "dlm-dispatch-hub"
            )
            cloned_pack_in_gen.mkdir(parents=True)
            _git(
                self.ws / ".agents" / "skills" / "skill-dlm-pack", "init", "-b", "main"
            )
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"DLM_PROJECT_ROOT", "PWD"}
            }
            proc_gen_skill = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(HUB_CLI),
                    "plan",
                    "--manifest",
                    "tasks.json",
                ],
                cwd=str(cloned_pack_in_gen),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_gen_skill.returncode, proc_gen_skill.stderr)
            plan_gen_skill = json.loads(proc_gen_skill.stdout)
            self.assertEqual(self.ws.as_posix(), plan_gen_skill["workspace"])
            self.assertEqual(["G1"], [t["id"] for t in plan_gen_skill["tasks"]])

            # 3. DLM workspace with a git-cloned (.git directory) skill pack + 2-level nested submodule + linked worktree submodule!
            _git(leaf_origin, "init", "-b", "main")
            (leaf_origin / "leaf.py").write_text("LEAF = 1\n", encoding="utf-8")
            _git(leaf_origin, "add", ".")
            _git(leaf_origin, "commit", "-m", "init leaf")

            _git(mid_origin, "init", "-b", "main")
            _git(mid_origin, "submodule", "add", str(leaf_origin), "leaf_sub")
            _git(mid_origin, "commit", "-m", "init mid with leaf")

            _git(dlm_ws, "init", "-b", "main")
            (dlm_ws / "dlm.config.json").write_text(
                '{"knowledge_dir": "docs-llm", "cache_dir": "out"}\n', encoding="utf-8"
            )
            (dlm_ws / "docs-llm").mkdir()
            _git(dlm_ws, "submodule", "add", str(mid_origin), "mid_sub")
            _git(dlm_ws, "add", ".")
            _git(dlm_ws, "commit", "-m", "seed dlm_ws with mid_sub")
            _git(dlm_ws / "mid_sub", "submodule", "update", "--init", "leaf_sub")

            # Add cloned .git directory inside dlm_ws/.agents/skills/skill-dlm-pack -> must still discover dlm_ws!
            cloned_in_dlm = (
                dlm_ws / ".agents" / "skills" / "skill-dlm-pack" / "dlm-dispatch-hub"
            )
            cloned_in_dlm.mkdir(parents=True)
            _git(dlm_ws / ".agents" / "skills" / "skill-dlm-pack", "init", "-b", "main")
            proc_dlm_skill = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(cloned_in_dlm),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_dlm_skill.returncode, proc_dlm_skill.stderr)
            self.assertEqual(
                dlm_ws.as_posix(), json.loads(proc_dlm_skill.stdout)["workspace"]
            )
            self.assertEqual("dlm", json.loads(proc_dlm_skill.stdout)["mode"])
            shutil.rmtree(dlm_ws / ".agents")

            # Running from 2-level nested leaf_sub resolves all the way up to dlm_ws!
            proc_leaf = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(dlm_ws / "mid_sub" / "leaf_sub"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_leaf.returncode, proc_leaf.stderr)
            self.assertEqual(
                dlm_ws.as_posix(), json.loads(proc_leaf.stdout)["workspace"]
            )

            # Linked git worktree of dlm_ws with initialized mid_sub (even when mid_sub is unindexed via git rm --cached!)
            _git(dlm_ws, "worktree", "add", "-b", "wt-super", str(wt_dlm), "HEAD")
            (wt_dlm / "docs-llm").mkdir(exist_ok=True)
            _git(wt_dlm, "submodule", "update", "--init", "mid_sub")
            _git(wt_dlm, "rm", "--cached", "mid_sub")
            proc_wt_sub = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(HUB_CLI), "plan"],
                cwd=str(wt_dlm / "mid_sub"),
                env=clean_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(0, proc_wt_sub.returncode, proc_wt_sub.stderr)
            self.assertEqual(
                wt_dlm.as_posix(), json.loads(proc_wt_sub.stdout)["workspace"]
            )
        finally:
            shutil.rmtree(fake_home, ignore_errors=True)
            shutil.rmtree(wt_dlm, ignore_errors=True)
            shutil.rmtree(dlm_ws, ignore_errors=True)
            shutil.rmtree(mid_origin, ignore_errors=True)
            shutil.rmtree(leaf_origin, ignore_errors=True)

    def test_epic_filter_in_non_dlm_workspace_and_blank_manifest_entries_fail_closed(
        self,
    ) -> None:
        code_ep, _, err_ep = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(
            2, code_ep, "Passing --epic in a non-DLM workspace must fail closed"
        )
        self.assertIn("dlm", err_ep.lower())

        code_empty_ep, _, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "   "
        )
        self.assertEqual(2, code_empty_ep)

        blank_write = self.ws / "blank_write.json"
        blank_write.write_text(
            json.dumps({"tasks": [{"id": "BW1", "write": ["   "]}]}), encoding="utf-8"
        )
        self.assertEqual(
            2,
            _run_hub(
                "plan", "--workspace", str(self.ws), "--manifest", str(blank_write)
            )[0],
        )

        blank_dep = self.ws / "blank_dep.json"
        blank_dep.write_text(
            json.dumps({"tasks": [{"id": "BD1", "write": ["src/**"], "deps": [""]}]}),
            encoding="utf-8",
        )
        self.assertEqual(
            2,
            _run_hub("plan", "--workspace", str(self.ws), "--manifest", str(blank_dep))[
                0
            ],
        )


class DlmInteropTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="hub_dlm_")).resolve()
        _git(self.ws, "init", "-b", "main")
        (self.ws / "dlm.config.json").write_text(
            json.dumps(
                {
                    "knowledge_dir": "docs-llm",
                    "tasks_dir": "docs-llm/Tasks",
                    "cache_dir": "out",
                    "locale": "zh-CN",
                    "policy": "docs-llm/dlm.policy.json",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (self.ws / "docs-llm").mkdir(parents=True)
        (self.ws / "docs-llm" / "dlm.policy.json").write_text(
            json.dumps(
                {
                    "public_layers": ["sdk/public/**"],
                    "layer_coupling_rules": [
                        {
                            "name": "plugin_vs_sdk",
                            "sides": [["plugins/**"], ["sdk/**"]],
                            "message": "Do not couple plugins and sdk",
                        }
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        for mod in ("mod_a", "mod_b", "mod_c", "sdk/public"):
            (self.ws / mod).mkdir(parents=True, exist_ok=True)
            (self.ws / mod / "init.py").write_text("x = 1\n", encoding="utf-8")
        (self.ws / ".gitignore").write_text("/out/\n", encoding="utf-8")
        _git(self.ws, "add", ".")
        _git(self.ws, "commit", "-m", "seed dlm workspace")

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_dlm_plan_and_real_parallel_wave_execution_and_close(self) -> None:
        # Create Epic E001 with S001 (mod_a), S002 (mod_a overlap), S003 (mod_b disjoint), S004 (needs A1 from S001)
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "并行调度验收",
            "--slug",
            "hub_demo",
            "--outcome",
            "多模块按波次推进并统一收口",
            "--acceptance",
            "全部模块测试通过",
            "--write",
            "mod_a/**",
            "--write",
            "mod_b/**",
            "--write",
            "mod_c/**",
            "--principle",
            "边界清晰零越界",
            "--confirmation",
            "用户确认原则与创建",
        )
        _run_dlm(self.ws, "artifact", "E001", "--text", "mod_a 接口契约")
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "实现模块A基础",
            "--depth",
            "Medium",
            "--depth-reason",
            "模块A局部契约与单测闭环",
            "--write",
            "mod_a/**",
            "--produces",
            "A1",
            "--oblige",
            "模块A基础可用",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "扩展模块A特性",
            "--depth",
            "Medium",
            "--depth-reason",
            "模块A扩展与回归",
            "--write",
            "mod_a/**",
            "--oblige",
            "模块A扩展可用",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "实现模块B独立能力",
            "--depth",
            "Medium",
            "--depth-reason",
            "模块B独立实现与回归",
            "--write",
            "mod_b/**",
            "--oblige",
            "模块B独立可用",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "集成模块C下游消费",
            "--depth",
            "Medium",
            "--depth-reason",
            "消费A1集成测试",
            "--write",
            "mod_c/**",
            "--needs",
            "A1:implemented",
            "--oblige",
            "模块C消费A1可用",
            "--derives",
            "O1",
        )

        # Create Epic E002 touching unjustified public layer sdk/public/**
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "公共层任务",
            "--slug",
            "pub_demo",
            "--outcome",
            "公共层变更",
            "--acceptance",
            "门禁通过",
            "--write",
            "sdk/public/**",
            "--principle",
            "先论证后修改",
            "--confirmation",
            "用户确认公共层Epic",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "未论证公共层子任务",
            "--depth",
            "Max",
            "--depth-reason",
            "公共层接口影响全部下游",
            "--write",
            "sdk/public/**",
            "--oblige",
            "公共层接口就绪",
            "--derives",
            "O1",
        )

        # Create an open review handoff targeting E001
        _run_dlm(self.ws, "handoff", "create", "独立复审交接", "--slug", "rev1")
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "补充边界断言",
            "--severity",
            "P1",
            "--path",
            "mod_a/init.py",
            "--target-epic",
            "E001",
        )

        code, out, err = _run_hub(
            "plan", "--workspace", str(self.ws), "--strategy", "default"
        )
        self.assertEqual(0, code, err)
        plan = json.loads(out)
        self.assertEqual("dlm", plan["mode"])

        # E002/S001 must be isolated in pre_start_blocked_tasks due to unjustified sdk/public/**
        blocked_ids = {b["id"]: b for b in plan["pre_start_blocked_tasks"]}
        self.assertIn("E002/S001", blocked_ids)
        self.assertEqual(
            ["sdk/public/**"], blocked_ids["E002/S001"]["public_layer_blockers"]
        )

        # Handoff X001/F1 must be surfaced
        self.assertEqual(["X001/F1"], [h["ref"] for h in plan["unresolved_handoffs"]])

        # E001 Wave 1.1 runs E001/S001 + E001/S003 in parallel; Wave 1.2 runs E001/S002; Wave 2 runs E001/S004
        w11 = plan["waves"][0]
        self.assertEqual("1.1", w11["wave"])
        self.assertEqual(["E001/S001", "E001/S003"], [s["id"] for s in w11["slots"]])
        s1_slot, s3_slot = w11["slots"]
        self.assertEqual([], s1_slot["dlm_start_flags"])
        self.assertEqual(
            ["--allow-parallel", "--allow-out-of-order"], s3_slot["dlm_start_flags"]
        )
        self.assertEqual(["mod_b/**"], s1_slot["sibling_foreign_globs"])
        self.assertEqual(["mod_a/**"], s3_slot["sibling_foreign_globs"])

        # Execute Wave 1.1 end-to-end against real dlm.py using the exact emitted flags and foreign globs!
        _run_dlm(self.ws, "task", "start", "E001", "S001")
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S003",
            "--allow-parallel",
            "Hub Wave 1.1 disjoint mod_b",
            "--allow-out-of-order",
            "Hub Wave 1.1 S002 deferred to 1.2",
        )

        # Simulate both workers writing concurrently in the shared worktree
        (self.ws / "mod_a" / "feature.py").write_text(
            "def alpha(): return 1\n", encoding="utf-8"
        )
        (self.ws / "mod_b" / "feature.py").write_text(
            "def beta(): return 2\n", encoding="utf-8"
        )

        # Verify unauthorized edit OUTSIDE both scopes is still caught even when --foreign mod_b/** is passed!
        (self.ws / "mod_c" / "stray.py").write_text(
            "unauthorized = True\n", encoding="utf-8"
        )
        bad_chk = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(DLM_WRAPPER),
                "checkpoint",
                "E001",
                "S001",
                "--verdict",
                "aligned",
                "--foreign",
                "mod_b/**",
            ],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertNotEqual(
            0,
            bad_chk.returncode,
            "Stray edit outside S001 and foreign mod_b/** must be rejected!",
        )
        (self.ws / "mod_c" / "stray.py").unlink()

        # Now close S001 and S003 cleanly using sibling_foreign_globs!
        _run_dlm(
            self.ws,
            "evidence",
            "E001",
            "--task",
            "S001",
            "--obligations",
            "O2",
            "--scope",
            "full",
            "--locator",
            "mod_a/feature.py",
        )
        _run_dlm(
            self.ws,
            "artifact",
            "E001",
            "--set",
            "A1",
            "--state",
            "implemented",
            "--locator",
            "mod_a/feature.py",
        )
        _run_dlm(
            self.ws,
            "checkpoint",
            "E001",
            "S001",
            "--verdict",
            "aligned",
            "--foreign",
            "mod_b/**",
        )
        _run_dlm(
            self.ws,
            "close",
            "E001",
            "S001",
            "--foreign",
            "mod_b/**",
            "--line",
            "P1=严格限定在mod_a内",
            "--line",
            "O2=模块A基础已验证",
        )

        _run_dlm(
            self.ws,
            "evidence",
            "E001",
            "--task",
            "S003",
            "--obligations",
            "O4",
            "--scope",
            "full",
            "--locator",
            "mod_b/feature.py",
        )
        _run_dlm(
            self.ws,
            "checkpoint",
            "E001",
            "S003",
            "--verdict",
            "aligned",
            "--foreign",
            "mod_a/**",
        )
        _run_dlm(
            self.ws,
            "close",
            "E001",
            "S003",
            "--foreign",
            "mod_a/**",
            "--line",
            "P1=严格限定在mod_b内",
            "--line",
            "O4=模块B独立验证通过",
        )

    def test_cross_epic_blocked_propagation_explicit_task_block_and_aggressive_gate_attribution(
        self,
    ) -> None:
        # Configure a policy gate on mod_a/** to prove aggressive pre-dispatch task start preserves I12 gate enforcement
        (self.ws / "docs-llm" / "dlm.policy.json").write_text(
            json.dumps(
                {
                    "public_layers": ["sdk/public/**"],
                    "gates": [
                        {
                            "name": "mod_a_gate",
                            "paths": ["mod_a/**"],
                            "command": "pytest mod_a",
                        }
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        _git(self.ws, "add", "docs-llm/dlm.policy.json")
        _git(self.ws, "commit", "-m", "add mod_a_gate")

        # 1. Cross-Epic transitive pre_start_blocked propagation: E002/S001 needs E001/A1:verified while E001/S001 is blocked on sdk/public/**
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "上游公共层",
            "--slug",
            "up_pub",
            "--outcome",
            "公共层产物",
            "--acceptance",
            "验证通过",
            "--write",
            "sdk/public/**",
            "--write",
            "mod_b/**",
            "--principle",
            "先论证后实施",
            "--confirmation",
            "用户确认E001",
        )
        _run_dlm(self.ws, "artifact", "E001", "--text", "跨Epic契约A1")
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "未论证公共层生产端",
            "--depth",
            "Max",
            "--depth-reason",
            "公共层契约变更",
            "--write",
            "sdk/public/**",
            "--produces",
            "A1",
            "--oblige",
            "A1就绪",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "同Epic独立模块B任务",
            "--depth",
            "Lite",
            "--depth-reason",
            "独立局部变更",
            "--write",
            "mod_b/**",
            "--oblige",
            "B可用",
            "--derives",
            "O1",
        )

        _run_dlm(
            self.ws,
            "epic",
            "create",
            "下游消费与激进并行",
            "--slug",
            "down_agg",
            "--outcome",
            "消费A1并推进mod_a双任务",
            "--acceptance",
            "门禁全过",
            "--write",
            "mod_a/**",
            "--write",
            "mod_c/**",
            "--principle",
            "门禁零绕过",
            "--confirmation",
            "用户确认E002",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "跨Epic下游消费任务",
            "--depth",
            "Medium",
            "--depth-reason",
            "消费E001/A1",
            "--write",
            "mod_c/**",
            "--needs",
            "E001/A1:verified",
            "--oblige",
            "C完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "激进并行任务A1",
            "--depth",
            "Medium",
            "--depth-reason",
            "mod_a特性1",
            "--write",
            "mod_a/**",
            "--oblige",
            "A特性1完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "激进并行任务A2",
            "--depth",
            "Medium",
            "--depth-reason",
            "mod_a特性2",
            "--write",
            "mod_a/**",
            "--oblige",
            "A特性2完成",
            "--derives",
            "O1",
        )

        # Verify serial_shared_worktree E001/S002 receives --allow-out-of-order when E001/S001 is public-layer blocked
        code_oo, out_oo, err_oo = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--epic",
            "E001",
            "--strategy",
            "default",
        )
        self.assertEqual(0, code_oo, err_oo)
        s002_serial_slot = json.loads(out_oo)["waves"][0]["slots"][0]
        self.assertEqual("serial_shared_worktree", s002_serial_slot["execution_mode"])
        self.assertEqual(["--allow-out-of-order"], s002_serial_slot["dlm_start_flags"])
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S002",
            "--allow-out-of-order",
            "S001 awaiting public-layer justification",
        )

        # Note auto-reorder put ready S001/S002 (mod_a) ahead of waiting S003 (needs E001/A1) in E002.
        # Park E001/S002 explicitly via `dlm task block` to verify explicit block detection!
        _run_dlm(self.ws, "task", "block", "E001", "S002", "--on", "待用户补充参数")
        code_blk, out_blk, err_blk = _run_hub(
            "plan", "--workspace", str(self.ws), "--strategy", "default"
        )
        self.assertEqual(0, code_blk, err_blk)
        plan_blk = json.loads(out_blk)
        blocked_map = {b["id"]: b for b in plan_blk["pre_start_blocked_tasks"]}
        self.assertIn("E001/S001", blocked_map)
        self.assertIn("E001/S002", blocked_map)
        self.assertIn("E002/S001", blocked_map)
        self.assertTrue(
            any(
                "upstream blocked pre-start: E001/S001" in r
                for r in blocked_map["E002/S001"]["external_missing"]
            )
        )
        self.assertTrue(
            any(
                "explicitly blocked" in r
                for r in blocked_map["E001/S002"]["external_missing"]
            )
        )

        code_e2, out_e2, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--epic",
            "E002",
            "--strategy",
            "aggressive",
        )
        self.assertEqual(0, code_e2)
        plan_agg = json.loads(out_e2)
        agg_slots = {s["id"]: s for s in plan_agg["waves"][0]["slots"]}
        self.assertEqual([], agg_slots["E002/S002"]["dlm_start_flags"])
        self.assertEqual(
            ["--allow-parallel"], agg_slots["E002/S003"]["dlm_start_flags"]
        )

        # 2. Execute aggressive playbook: pre-dispatch dlm task start -> isolated worktree commit -> merge -> gate check!
        _git(self.ws, "add", ".")
        _git(self.ws, "commit", "-m", "commit ledgers before aggressive wave")

        _run_dlm(self.ws, "task", "start", "E002", "S002")
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E002",
            "S003",
            "--allow-parallel",
            "Confirmed aggressive wave",
        )
        _git(self.ws, "add", "docs-llm")
        _git(self.ws, "commit", "-m", "record task start heads")

        code_wt, out_wt, err_wt = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "agg_dlm",
            "--slot",
            "E002_S002",
        )
        self.assertEqual(0, code_wt, err_wt)
        wt_s2 = Path(json.loads(out_wt)["worktree_path"])
        (wt_s2 / "mod_a" / "agg1.py").write_text("AGG = 1\n", encoding="utf-8")
        _git(wt_s2, "add", "mod_a/agg1.py")
        _git(wt_s2, "commit", "-m", "feat: agg1")

        _git(
            self.ws,
            "merge",
            "--no-ff",
            "dispatch/agg_dlm/E002_S002",
            "-m",
            "merge E002_S002",
        )
        _run_dlm(
            self.ws,
            "evidence",
            "E002",
            "--task",
            "S002",
            "--obligations",
            "O3",
            "--scope",
            "full",
            "--locator",
            "mod_a/agg1.py",
        )
        _run_dlm(self.ws, "checkpoint", "E002", "S002", "--verdict", "aligned")

        # Closing WITHOUT --gate mod_a_gate MUST fail with I12 because started_git_heads captured pre-merge SHA!
        close_no_gate = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(DLM_WRAPPER),
                "close",
                "E002",
                "S002",
                "--line",
                "P1=门禁核验",
                "--line",
                "O3=特性1完成",
            ],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertNotEqual(
            0,
            close_no_gate.returncode,
            "Merged aggressive task must NOT bypass I12 policy gates!",
        )
        self.assertIn("mod_a_gate", close_no_gate.stdout + close_no_gate.stderr)

        # Register gate evidence -> close succeeds -> worktree cleanup succeeds!
        _run_dlm(
            self.ws,
            "evidence",
            "E002",
            "--task",
            "S002",
            "--gate",
            "mod_a_gate",
            "--scope",
            "full",
            "--locator",
            "note:pytest mod_a passed",
        )
        _run_dlm(
            self.ws,
            "close",
            "E002",
            "S002",
            "--line",
            "P1=门禁核验",
            "--line",
            "O3=特性1完成",
        )
        code_cln, _, err_cln = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "agg_dlm",
            "--delete-branches",
        )
        self.assertEqual(0, code_cln, err_cln)

    def test_workspace_wide_handoff_visibility_deduplication_and_epic_scoping(
        self,
    ) -> None:
        # 1. Zero active Epics on disk: unassigned handoff finding with worktree wait_for MUST still be surfaced!
        _run_dlm(self.ws, "handoff", "create", "全局收口复检", "--slug", "global_rev")
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "未分配全局缺口",
            "--severity",
            "P0",
            "--code",
            "GAP-01",
            "--path",
            "mod_b/init.py",
            "--wait-for",
            "worktree:mod_b/**",
        )
        (self.ws / "mod_b" / "dirty_uncommitted.py").write_text(
            "DIRTY = True\n", encoding="utf-8"
        )

        code_z, out_z, err_z = _run_hub("plan", "--workspace", str(self.ws))
        self.assertEqual(0, code_z, err_z)
        plan_z = json.loads(out_z)
        self.assertEqual([], plan_z["tasks"])
        self.assertEqual(1, len(plan_z["unresolved_handoffs"]))
        h_f1 = plan_z["unresolved_handoffs"][0]
        self.assertEqual("X001/F1", h_f1["ref"])
        self.assertIsNone(h_f1["epic"])
        self.assertIsNone(h_f1["target_epic"])
        self.assertEqual([], h_f1["matched_epics"])
        self.assertEqual("open", h_f1["status"])
        self.assertFalse(h_f1["ready"])
        self.assertTrue(any("worktree:mod_b/**" in w for w in h_f1["waiting_on"]))

        code_z_md, out_z_md, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--format", "md"
        )
        self.assertEqual(0, code_z_md)
        self.assertIn("`unassigned` <- `X001/F1`", out_z_md)
        self.assertIn("[WAIT:", out_z_md)
        (self.ws / "mod_b" / "dirty_uncommitted.py").unlink()

        # 2. Create active E001, active E002 (verifies:E001), and E003 (will be paused after accepting a finding)
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "主线模块A",
            "--slug",
            "ep_a",
            "--outcome",
            "模块A闭环",
            "--acceptance",
            "测试全过",
            "--write",
            "mod_a/**",
            "--principle",
            "职责单一",
            "--confirmation",
            "用户确认E001",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "模块A开发",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部实现",
            "--write",
            "mod_a/**",
            "--oblige",
            "A完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "独立验收模块A",
            "--slug",
            "ep_verify_a",
            "--outcome",
            "验收E001",
            "--acceptance",
            "验收通过",
            "--relation",
            "verifies:E001",
            "--write",
            "mod_a/**",
            "--principle",
            "独立验收",
            "--confirmation",
            "用户确认E002",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "回归核验",
            "--depth",
            "Lite",
            "--depth-reason",
            "验收回归",
            "--write",
            "mod_a/**",
            "--oblige",
            "验收完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "暂挂模块C",
            "--slug",
            "ep_paused",
            "--outcome",
            "模块C闭环",
            "--acceptance",
            "通过",
            "--write",
            "mod_c/**",
            "--principle",
            "边界清晰",
            "--confirmation",
            "用户确认E003",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E003",
            "模块C基础",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部",
            "--write",
            "mod_c/**",
            "--oblige",
            "C完成",
            "--derives",
            "O1",
        )

        # F2 targets E001 -> matched by BOTH E001 (direct) and E002 (verifies:E001)! Must be deduplicated!
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "路由至E001但被E002连带验证的缺口",
            "--severity",
            "P1",
            "--path",
            "mod_a/init.py",
            "--target-epic",
            "E001",
        )
        # F3 accepted into E003 (in_progress), then E003 is paused (non-active Epic!)
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "已承接至暂停Epic的进行中条目",
            "--severity",
            "P1",
            "--path",
            "mod_c/init.py",
            "--target-epic",
            "E003",
        )
        _run_dlm(
            self.ws, "handoff", "accept", "X001", "F3", "--into", "E003", "--new-task"
        )
        _run_dlm(self.ws, "task", "start", "E003", "S001")
        _run_dlm(
            self.ws,
            "epic",
            "status",
            "E003",
            "--set",
            "paused",
            "--note",
            "暂停等待外部依赖",
        )

        # F4 split into F4.1 (dismissed) and F4.2 (open unassigned); F5 deferred (non-blocking); F6 corrupted accepted_by -> unknown!
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "待拆分的跨模块条目",
            "--severity",
            "P1",
            "--path",
            "mod_b/init.py",
            "--path",
            "mod_c/init.py",
        )
        _run_dlm(
            self.ws,
            "handoff",
            "split",
            "X001",
            "F4",
            "--part",
            json.dumps(
                {"title": "子项4.1误报", "severity": "P1", "paths": ["mod_b/init.py"]}
            ),
            "--part",
            json.dumps(
                {"title": "子项4.2待收口", "severity": "P1", "paths": ["mod_c/init.py"]}
            ),
        )
        _run_dlm(
            self.ws,
            "handoff",
            "dismiss",
            "X001",
            "F4.1",
            "--reason",
            "核实无需修改",
            "--user-quote",
            "用户确认驳回F4.1",
        )
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "已延后的条目",
            "--severity",
            "P1",
            "--path",
            "mod_b/init.py",
        )
        _run_dlm(
            self.ws,
            "handoff",
            "defer",
            "X001",
            "F5",
            "--reason",
            "延后至下一代",
            "--user-quote",
            "用户确认延后F5",
        )

        # Inject F6 with broken accepted_by reference to verify `unknown` derived status is also surfaced in workspace-wide plan
        ho_json_path = next(
            (self.ws / "docs-llm" / "Tasks" / "_handoffs").glob("X001_*/handoff.json")
        )
        ho_data = json.loads(ho_json_path.read_text(encoding="utf-8"))
        ho_data["findings"].append(
            {
                "id": "F6",
                "external_code": "",
                "severity": "P1",
                "blocking": True,
                "category": "defect",
                "title": "悬挂承接指针导致unknown状态",
                "summary": "",
                "paths": ["mod_c/init.py"],
                "status": "accepted",
                "source_epic": None,
                "target_epic": "E099",
                "accepted_by": {"epic": "E099", "task": "S001", "obligation": "O99"},
                "wait_for": [],
            }
        )
        ho_json_path.write_text(
            json.dumps(ho_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # 3. Workspace-wide plan (no --epic): surfaces F1 (unassigned open), F2 (deduped E001+E002), F3 (paused in_progress),
        #    F4.2 (split child open), and F6 (unknown), while excluding split parent F4, dismissed F4.1, and deferred F5!
        code_all, out_all, err_all = _run_hub("plan", "--workspace", str(self.ws))
        self.assertEqual(0, code_all, err_all)
        plan_all = json.loads(out_all)
        refs_all = [h["ref"] for h in plan_all["unresolved_handoffs"]]
        self.assertEqual(
            len(refs_all),
            len(set(refs_all)),
            f"Duplicate handoff refs in plan: {refs_all}",
        )
        self.assertEqual(
            {"X001/F1", "X001/F2", "X001/F3", "X001/F4.2", "X001/F6"}, set(refs_all)
        )

        by_ref_all = {h["ref"]: h for h in plan_all["unresolved_handoffs"]}
        self.assertEqual("E001", by_ref_all["X001/F2"]["epic"])
        self.assertEqual(
            ["E001", "E002"], sorted(by_ref_all["X001/F2"]["matched_epics"])
        )
        self.assertEqual("in_progress", by_ref_all["X001/F3"]["status"])
        self.assertEqual("E003", by_ref_all["X001/F3"]["target_epic"])
        self.assertEqual([], by_ref_all["X001/F3"]["matched_epics"])
        self.assertEqual("unknown", by_ref_all["X001/F6"]["status"])

        # 4. Scoped --epic plan:
        #    --epic E001 only surfaces X001/F2 (does NOT leak unassigned F1/F4.2, paused E003 F3, or unknown E099 F6)
        code_e1, out_e1, err_e1 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(0, code_e1, err_e1)
        self.assertEqual(
            ["X001/F2"], [h["ref"] for h in json.loads(out_e1)["unresolved_handoffs"]]
        )

        #    --epic E002 --epic E001 (indirect verifies listed BEFORE direct owner!) still deduplicates F2 and promotes E001!
        code_e21, out_e21, err_e21 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E002", "--epic", "E001"
        )
        self.assertEqual(0, code_e21, err_e21)
        ho_e21 = json.loads(out_e21)["unresolved_handoffs"]
        self.assertEqual(["X001/F2"], [h["ref"] for h in ho_e21])
        self.assertEqual("E001", ho_e21[0]["epic"])
        self.assertEqual(["E001", "E002"], sorted(ho_e21[0]["matched_epics"]))

        # 5. Querying paused Epic E003 via --epic holds E003/S001 + E003/S002 in pre_start_blocked_tasks (never ready waves!)
        #    while still surfacing E003's unresolved handoff X001/F3!
        code_e3, out_e3, err_e3 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E003"
        )
        self.assertEqual(0, code_e3, err_e3)
        plan_e3 = json.loads(out_e3)
        self.assertEqual(
            [],
            plan_e3["waves"],
            "Paused Epic subtasks must not be scheduled into ready waves!",
        )
        self.assertEqual([], plan_e3["live_sync"]["in_flight_task_ids"])
        self.assertEqual(
            {"E003/S001", "E003/S002"},
            {b["id"] for b in plan_e3["pre_start_blocked_tasks"]},
        )
        self.assertEqual(
            ["X001/F3"], [h["ref"] for h in plan_e3["unresolved_handoffs"]]
        )

        # 6. Source Epic vs. routed Target Epic precedence + broken-split scoping + non-canonical historical path resilience:
        #    Add E004 (active) and give E001 `verifies:E004`; route F7 (source_epic=E001 -> target_epic=E004) and broken-split F8.
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "上游承接模块A",
            "--slug",
            "ep_upstream",
            "--outcome",
            "上游修复",
            "--acceptance",
            "单测通过",
            "--write",
            "mod_a/**",
            "--principle",
            "上游收口",
            "--confirmation",
            "用户确认E004",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E004",
            "上游实现",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部",
            "--write",
            "mod_a/**",
            "--oblige",
            "上游完成",
            "--derives",
            "O1",
        )
        e1_ledger_path = next(
            (self.ws / "docs-llm" / "Tasks").glob("E001_*/ledger.json")
        )
        e1_raw = json.loads(e1_ledger_path.read_text(encoding="utf-8"))
        e1_raw["epic"].setdefault("relations", []).append(
            {"kind": "verifies", "target": "E004"}
        )
        e1_ledger_path.write_text(
            json.dumps(e1_raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        ho_data2 = json.loads(ho_json_path.read_text(encoding="utf-8"))
        ho_data2["findings"].extend(
            [
                {
                    "id": "F7",
                    "external_code": "",
                    "severity": "P1",
                    "blocking": True,
                    "category": "gap",
                    "title": "源于E001但已路由给E004的上游缺口",
                    "summary": "",
                    "paths": ["/mod_a/init.py"],
                    "status": "open",
                    "source_epic": "E001",
                    "target_epic": "E004",
                    "accepted_by": None,
                    "wait_for": [],
                },
                {
                    "id": "F8",
                    "external_code": "",
                    "severity": "P1",
                    "blocking": True,
                    "category": "gap",
                    "title": "源于E001但路由给E004的损坏拆分项",
                    "summary": "",
                    "paths": ["mod_a/init.py"],
                    "status": "split",
                    "children": ["F8.99"],
                    "source_epic": "E001",
                    "target_epic": "E004",
                    "accepted_by": None,
                    "wait_for": [],
                },
            ]
        )
        ho_json_path.write_text(
            json.dumps(ho_data2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        # Even though E001 is iterated BEFORE E004 and matches F7 via verifies:E004 (and F7 has source_epic=E001),
        # E004 (target_epic) MUST win primary `epic` and `reason`!
        code_r, out_r, err_r = _run_hub("plan", "--workspace", str(self.ws))
        self.assertEqual(0, code_r, err_r)
        by_ref_r = {h["ref"]: h for h in json.loads(out_r)["unresolved_handoffs"]}
        self.assertEqual("E004", by_ref_r["X001/F7"]["epic"])
        self.assertIn("已路由至 E004", by_ref_r["X001/F7"]["reason"])
        self.assertEqual("E001", by_ref_r["X001/F7"]["source_epic"])
        self.assertEqual("E004", by_ref_r["X001/F7"]["target_epic"])

        # Broken-split F8 routed to E004 must NOT match --epic E001, and MUST match --epic E004!
        _, out_bs_e1, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertNotIn(
            "X001/F8", {h["ref"] for h in json.loads(out_bs_e1)["unresolved_handoffs"]}
        )
        _, out_bs_e4, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E004"
        )
        self.assertIn(
            "X001/F8", {h["ref"] for h in json.loads(out_bs_e4)["unresolved_handoffs"]}
        )

    def test_handoff_tail_with_parked_mainline_ready_intra_artifact_and_wave2_cross_epic_parallel(
        self,
    ) -> None:
        # 1. E001: S001 produces A1 and verifies its obligation O2, then is parked via `dlm task block` ("待用户复检");
        #    S002 consumes A1:implemented (already implemented!) on mod_b/**;
        #    S003 is appended via `dlm handoff accept --new-task` (handoff_tail=True, after=[S002] or parked S001).
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "尾部收口与就绪产物验证",
            "--slug",
            "tail_ready",
            "--outcome",
            "尾部交接不死锁",
            "--acceptance",
            "测试通过",
            "--write",
            "mod_a/**",
            "--write",
            "mod_b/**",
            "--principle",
            "按契约收口",
            "--confirmation",
            "用户确认E001",
        )
        _run_dlm(self.ws, "artifact", "E001", "--text", "内部接口A1")
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "主线任务S001",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部实现",
            "--write",
            "mod_a/**",
            "--produces",
            "A1",
            "--oblige",
            "S001义务完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "消费已就绪A1的S002",
            "--depth",
            "Lite",
            "--depth-reason",
            "消费A1",
            "--write",
            "mod_b/**",
            "--needs",
            "A1:implemented",
            "--oblige",
            "S002完成",
            "--derives",
            "O1",
        )

        # Start S001, verify O2, mark A1 implemented, then park S001 via `dlm task block` ("待用户复检")!
        _run_dlm(self.ws, "task", "start", "E001", "S001")
        (self.ws / "mod_a" / "impl.py").write_text("IMPL = 1\n", encoding="utf-8")
        _run_dlm(
            self.ws,
            "evidence",
            "E001",
            "--task",
            "S001",
            "--obligations",
            "O2",
            "--scope",
            "full",
            "--locator",
            "mod_a/impl.py",
        )
        _run_dlm(
            self.ws,
            "artifact",
            "E001",
            "--set",
            "A1",
            "--state",
            "implemented",
            "--locator",
            "mod_a/impl.py",
        )
        _run_dlm(self.ws, "task", "block", "E001", "S001", "--on", "待用户复检")

        # Verify S002 (whose intra-Epic artifact A1 is ALREADY implemented!) is scheduled in Wave 1 with --allow-out-of-order!
        code_p1, out_p1, err_p1 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(0, code_p1, err_p1)
        plan_p1 = json.loads(out_p1)
        self.assertEqual(
            ["E001/S001"], [b["id"] for b in plan_p1["pre_start_blocked_tasks"]]
        )
        self.assertEqual(
            [["E001/S002"]], [[s["id"] for s in w["slots"]] for w in plan_p1["waves"]]
        )
        self.assertEqual(
            ["--allow-out-of-order"], plan_p1["waves"][0]["slots"][0]["dlm_start_flags"]
        )

        # Close S002 using the emitted --allow-out-of-order flag!
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S002",
            "--allow-out-of-order",
            "S001 parked awaiting user review",
        )
        (self.ws / "mod_b" / "cons.py").write_text("CONS = 1\n", encoding="utf-8")
        _run_dlm(
            self.ws,
            "evidence",
            "E001",
            "--task",
            "S002",
            "--obligations",
            "O3",
            "--scope",
            "full",
            "--locator",
            "mod_b/cons.py",
        )
        _run_dlm(
            self.ws,
            "checkpoint",
            "E001",
            "S002",
            "--verdict",
            "aligned",
            "--foreign",
            "mod_a/**",
        )
        _run_dlm(
            self.ws,
            "close",
            "E001",
            "S002",
            "--foreign",
            "mod_a/**",
            "--line",
            "P1=按契约收口",
            "--line",
            "O3=S002已完成",
        )

        # Also test handoff_tail directly after parked S001 by creating E002 with parked S001 (obligation verified) + handoff_tail S002!
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "待复检主线与尾部交接",
            "--slug",
            "tail_after_parked",
            "--outcome",
            "尾部任务不被待复检前序阻塞",
            "--acceptance",
            "单测通过",
            "--write",
            "mod_c/**",
            "--principle",
            "尾部独立收口",
            "--confirmation",
            "用户确认E002",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "已完成义务待复检S001",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部",
            "--write",
            "mod_c/init.py",
            "--oblige",
            "主线义务已达成",
            "--derives",
            "O1",
        )
        _run_dlm(self.ws, "task", "start", "E002", "S001")
        _run_dlm(
            self.ws,
            "evidence",
            "E002",
            "--task",
            "S001",
            "--obligations",
            "O2",
            "--scope",
            "full",
            "--locator",
            "mod_c/init.py",
        )
        _run_dlm(self.ws, "task", "block", "E002", "S001", "--on", "等待用户复检")

        _run_dlm(self.ws, "handoff", "create", "尾部复检包", "--slug", "tail_ho")
        _run_dlm(
            self.ws,
            "handoff",
            "add",
            "X001",
            "尾部收口修复项",
            "--severity",
            "P1",
            "--path",
            "mod_c/tail_fix.py",
            "--target-epic",
            "E002",
        )
        _run_dlm(
            self.ws, "handoff", "accept", "X001", "F1", "--into", "E002", "--new-task"
        )

        # Plan E002: S001 is parked (pre_start_blocked), while handoff_tail S002 MUST be ready in Wave 1 AND start cleanly in dlm!
        code_tail, out_tail, err_tail = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E002"
        )
        self.assertEqual(0, code_tail, err_tail)
        plan_tail = json.loads(out_tail)
        self.assertEqual(
            ["E002/S001"], [b["id"] for b in plan_tail["pre_start_blocked_tasks"]]
        )
        self.assertEqual(
            [["E002/S002"]], [[s["id"] for s in w["slots"]] for w in plan_tail["waves"]]
        )
        self.assertEqual([], plan_tail["waves"][0]["slots"][0]["dlm_start_flags"])
        _run_dlm(self.ws, "task", "start", "E002", "S002")

        # 2. Sub-wave 1.2 task in --epic E003 overlapping an unscheduled active task E002/S002 (mod_c/**) MUST emit --allow-parallel!
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "跨Epic次波重叠",
            "--slug",
            "wave12_cross",
            "--outcome",
            "次波仍发allow-parallel",
            "--acceptance",
            "通过",
            "--write",
            "mod_c/**",
            "--principle",
            "准确标记",
            "--confirmation",
            "用户确认E003",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E003",
            "首子波任务",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部",
            "--write",
            "mod_c/part1.py",
            "--oblige",
            "一完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E003",
            "次子波与E002重叠任务",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部",
            "--write",
            "mod_c/**",
            "--oblige",
            "二完成",
            "--derives",
            "O1",
        )
        code_w12, out_w12, err_w12 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E003"
        )
        self.assertEqual(0, code_w12, err_w12)
        waves_e3 = json.loads(out_w12)["waves"]
        self.assertEqual(["1.1", "1.2"], [w["wave"] for w in waves_e3])
        self.assertIn("--allow-parallel", waves_e3[1]["slots"][0]["dlm_start_flags"])

    def test_wave2_prestart_blocked_readiness_transition_and_active_peer_out_of_order_flags(
        self,
    ) -> None:
        # Nonexistent --epic in DLM workspace fails with usage exit code 2
        self.assertEqual(
            2, _run_hub("plan", "--workspace", str(self.ws), "--epic", "E999")[0]
        )

        # 1. E001 has S001 (unjustified sdk/public/** + needs E002/A1:implemented) and S002 (mod_b/** + needs E002/A1:implemented);
        #    E002/S001 produces E002/A1 in Wave 1. Once Wave 1 implements E002/A1, E001/S001 becomes ready on disk while still
        #    unstarted, so Wave 2 MUST emit --allow-out-of-order for E001/S002!
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "下游含未授权前序",
            "--slug",
            "down_blocked_first",
            "--outcome",
            "次波跳序启动成功",
            "--acceptance",
            "单测通过",
            "--write",
            "sdk/public/**",
            "--write",
            "mod_b/**",
            "--principle",
            "门禁严格",
            "--confirmation",
            "用户确认E001",
        )
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "上游产物提供方",
            "--slug",
            "up_prod",
            "--outcome",
            "交付A1",
            "--acceptance",
            "单测通过",
            "--write",
            "mod_a/**",
            "--principle",
            "契约先行",
            "--confirmation",
            "用户确认E002",
        )
        _run_dlm(self.ws, "artifact", "E002", "--text", "上游契约A1")
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E002",
            "实现上游A1",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部",
            "--write",
            "mod_a/**",
            "--produces",
            "A1",
            "--oblige",
            "A1已实现",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "未论证公共层消费端S001",
            "--depth",
            "Max",
            "--depth-reason",
            "公共层",
            "--write",
            "sdk/public/**",
            "--needs",
            "E002/A1:implemented",
            "--oblige",
            "S001完成",
            "--derives",
            "O1",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "常规模块消费端S002",
            "--depth",
            "Lite",
            "--depth-reason",
            "局部消费A1",
            "--write",
            "mod_b/**",
            "--needs",
            "E002/A1:implemented",
            "--oblige",
            "S002完成",
            "--derives",
            "O1",
        )

        code_p, out_p, err_p = _run_hub("plan", "--workspace", str(self.ws))
        self.assertEqual(0, code_p, err_p)
        plan = json.loads(out_p)
        self.assertEqual(
            ["E001/S001"], [b["id"] for b in plan["pre_start_blocked_tasks"]]
        )
        self.assertEqual(["1", "2"], [w["wave"] for w in plan["waves"]])
        self.assertEqual(["E002/S001"], [s["id"] for s in plan["waves"][0]["slots"]])
        w2_slot = plan["waves"][1]["slots"][0]
        self.assertEqual("E001/S002", w2_slot["id"])
        self.assertEqual(["--allow-out-of-order"], w2_slot["dlm_start_flags"])

        # Execute Wave 1 -> verify E001/S002 fails without --allow-out-of-order and succeeds WITH --allow-out-of-order!
        _run_dlm(self.ws, "task", "start", "E002", "S001")
        (self.ws / "mod_a" / "up.py").write_text("UP = 1\n", encoding="utf-8")
        _run_dlm(
            self.ws,
            "evidence",
            "E002",
            "--task",
            "S001",
            "--obligations",
            "O2",
            "--scope",
            "full",
            "--locator",
            "mod_a/up.py",
        )
        _run_dlm(
            self.ws,
            "artifact",
            "E002",
            "--set",
            "A1",
            "--state",
            "implemented",
            "--locator",
            "mod_a/up.py",
        )
        _run_dlm(self.ws, "checkpoint", "E002", "S001", "--verdict", "aligned")
        _run_dlm(
            self.ws,
            "close",
            "E002",
            "S001",
            "--line",
            "P1=契约先行",
            "--line",
            "O2=A1已实现",
        )

        no_flag = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                str(DLM_WRAPPER),
                "task",
                "start",
                "E001",
                "S002",
            ],
            cwd=str(self.ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertNotEqual(0, no_flag.returncode)
        self.assertIn("I6", no_flag.stdout + no_flag.stderr)
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S002",
            "--allow-out-of-order",
            "S001 awaiting public-layer approval",
        )

        # 2. Already-active earlier subtasks in a deferred sub-wave must NOT trigger spurious --allow-out-of-order
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "双活跃子任务验证",
            "--slug",
            "dual_active",
            "--outcome",
            "无多余跳序标记",
            "--acceptance",
            "通过",
            "--write",
            "mod_a/**",
            "--write",
            "mod_c/**",
            "--principle",
            "精准标记",
            "--confirmation",
            "用户确认E003",
        )
        for idx_lbl, wglob in (
            ("一", "mod_a/**"),
            ("二", "mod_a/**"),
            ("三", "mod_c/**"),
        ):
            _run_dlm(
                self.ws,
                "task",
                "create",
                "E003",
                f"任务{idx_lbl}",
                "--depth",
                "Lite",
                "--depth-reason",
                "局部",
                "--write",
                wglob,
                "--oblige",
                f"完成{idx_lbl}",
                "--derives",
                "O1",
            )
        _run_dlm(self.ws, "task", "start", "E003", "S001")
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E003",
            "S002",
            "--allow-parallel",
            "isolated slots",
        )
        code_e3, out_e3, err_e3 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E003"
        )
        self.assertEqual(0, code_e3, err_e3)
        w11_slots = {s["id"]: s for s in json.loads(out_e3)["waves"][0]["slots"]}
        self.assertEqual(
            ["--allow-parallel"], w11_slots["E003/S003"]["dlm_start_flags"]
        )


    def test_manifest_public_layer_unlock_requires_verbatim_confirmation(self) -> None:
        manifest = self.ws / "out" / "pub_tasks.json"
        base_args = ("--workspace", str(self.ws), "--manifest", str(manifest))

        code_bad, _, err_bad = _run_hub(
            "manifest", "append", *base_args,
            "--title", "Extract shared SDK path control",
            "--write", "sdk/public/path_ctrl.py",
            "--public-layer-justified",
        )
        self.assertEqual(2, code_bad)
        self.assertIn("public_layer_confirmation", err_bad)
        self.assertFalse(manifest.exists())

        code_a, out_a, err_a = _run_hub(
            "manifest", "append", *base_args,
            "--title", "Extract shared SDK path control",
            "--write", "sdk/public/path_ctrl.py",
            "--replan",
        )
        self.assertEqual(0, code_a, err_a)
        res_a = json.loads(out_a)
        tid = res_a["appended_ids"][0]
        self.assertIn(tid, res_a["plan"]["live_sync"]["pre_start_blocked_task_ids"])

        code_u_bad, _, err_u_bad = _run_hub(
            "manifest", "update", *base_args, "--id", tid, "--public-layer-justified", "true"
        )
        self.assertEqual(2, code_u_bad)
        self.assertIn("--public-layer-confirmation", err_u_bad)
        self.assertNotIn(
            "public_layer_justified",
            json.loads(manifest.read_text(encoding="utf-8"))["tasks"][0],
        )

        # A hand-edited manifest carrying a bare justified flag is rejected outright
        tampered = self.ws / "out" / "pub_tampered.json"
        raw = json.loads(manifest.read_text(encoding="utf-8"))
        raw["tasks"][0]["public_layer_justified"] = True
        tampered.write_text(json.dumps(raw, ensure_ascii=False) + "\n", encoding="utf-8")
        code_p, _, err_p = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(tampered)
        )
        self.assertEqual(2, code_p)
        self.assertIn("public_layer_confirmation", err_p)

        quote = "授权提取 SDK 公共路径控件到 sdk/public"
        code_u, out_u, err_u = _run_hub(
            "manifest", "update", *base_args, "--id", tid,
            "--public-layer-justified", "true",
            "--public-layer-confirmation", quote,
            "--replan",
        )
        self.assertEqual(0, code_u, err_u)
        plan_u = json.loads(out_u)["plan"]
        self.assertNotIn(tid, plan_u["live_sync"]["pre_start_blocked_task_ids"])
        task_u = next(t for t in plan_u["tasks"] if t["id"] == tid)
        self.assertEqual(quote, task_u["public_layer_confirmation"])

        code_r, out_r, err_r = _run_hub(
            "manifest", "update", *base_args, "--id", tid,
            "--public-layer-justified", "false", "--replan",
        )
        self.assertEqual(0, code_r, err_r)
        self.assertIn(tid, json.loads(out_r)["plan"]["live_sync"]["pre_start_blocked_task_ids"])
        stored = json.loads(manifest.read_text(encoding="utf-8"))["tasks"][0]
        self.assertNotIn("public_layer_confirmation", stored)

    def test_explicit_block_marker_and_legacy_event_fallback(self) -> None:
        _run_dlm(
            self.ws, "epic", "create", "显式挂起识别",
            "--slug", "explicit_block",
            "--outcome", "调度中枢准确识别显式挂起",
            "--acceptance", "挂起任务不被派发",
            "--write", "mod_a/**", "--write", "mod_b/**",
            "--principle", "只派发未挂起任务",
            "--confirmation", "用户确认原则与创建",
        )
        for title, glob in (("模块A", "mod_a/**"), ("模块B", "mod_b/**")):
            _run_dlm(
                self.ws, "task", "create", "E001", title,
                "--depth", "Lite", "--depth-reason", "局部",
                "--write", glob, "--oblige", f"{title}完成", "--derives", "O1",
            )
        _run_dlm(self.ws, "task", "block", "E001", "S002", "--on", "待用户补充参数")
        ledger_path = next((self.ws / "docs-llm" / "Tasks").glob("E001_*/ledger.json"))

        def s002_raw() -> dict:
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
            return next(t for t in data["tasks"] if t["id"] == "S002")

        def explicit_reasons() -> list[str]:
            code, out, err = _run_hub("plan", "--workspace", str(self.ws), "--epic", "E001")
            self.assertEqual(0, code, err)
            blocked = {b["id"]: b for b in json.loads(out)["pre_start_blocked_tasks"]}
            return [
                r
                for r in (blocked.get("E001/S002") or {}).get("external_missing", [])
                if r.startswith("explicitly blocked")
            ]

        self.assertEqual("待用户补充参数", s002_raw()["explicit_block"])
        self.assertEqual(["explicitly blocked: 待用户补充参数"], explicit_reasons())

        # Ledgers written by an older dlm (no structured marker) fall back to the event log
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        next(t for t in data["tasks"] if t["id"] == "S002").pop("explicit_block")
        ledger_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual(["explicitly blocked: 待用户补充参数"], explicit_reasons())

        # A stale marker no longer matching blocked_on (overwritten by another block path) is not explicit
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        s002 = next(t for t in data["tasks"] if t["id"] == "S002")
        s002["explicit_block"] = "待用户补充参数"
        s002["blocked_on"] = ["待修复回归 O9"]
        ledger_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.assertEqual([], explicit_reasons())

        # Starting the task clears the marker
        _run_dlm(
            self.ws, "task", "start", "E001", "S002",
            "--allow-out-of-order", "S001 与 S002 写集隔离",
        )
        self.assertNotIn("explicit_block", s002_raw())

    def test_cold_start_required_policy_blocks_skeleton_tasks_in_hub_plan(self) -> None:
        _run_dlm(
            self.ws, "epic", "create", "Hub冷启动门禁验证",
            "--outcome", "验证 Hub 自动拦截冷启动信息缺失的子任务",
            "--acceptance", "缺失上下文的子任务不得进入可派发波次",
            "--principle", "无上下文主对话必须具备自足冷启动契约",
            "--confirmation", "确认原则并创建",
            "--background", "多主对话并行派发时，若子任务缺少入口与设计契约会导致重复全仓摸索。",
            "--design", "在 Hub plan 阶段联动校验 I16，将缺上下文子任务归入 pre_start_blocked_tasks。",
            "--scope", "覆盖 mod_a/** 与 mod_b/** 模块。",
            "--write", "mod_a/**", "--write", "mod_b/**",
        )
        _run_dlm(
            self.ws, "task", "create", "E001", "空壳子任务A",
            "--depth", "Lite", "--depth-reason", "局部修改",
            "--oblige", "完成 mod_a 改造", "--derives", "O1",
            "--write", "mod_a/**",
        )
        _run_dlm(
            self.ws, "task", "create", "E001", "完备子任务B",
            "--depth", "Medium", "--depth-reason", "局部修改",
            "--oblige", "完成 mod_b 改造", "--derives", "O1",
            "--write", "mod_b/**",
            "--entrypoint", "mod_b/init.py",
            "--design", "在 mod_b/init.py 新增 parse_frame 严格边界检查并执行单元回归验证。",
        )

        # Enable cold_start.required in workspace policy
        policy_path = self.ws / "docs-llm" / "dlm.policy.json"
        policy_data = json.loads(policy_path.read_text(encoding="utf-8"))
        policy_data["cold_start"] = {"required": True}
        policy_path.write_text(json.dumps(policy_data, indent=2), encoding="utf-8")

        code_p1, out_p1, err_p1 = _run_hub("plan", "--workspace", str(self.ws))
        self.assertEqual(0, code_p1, err_p1)
        plan1 = json.loads(out_p1)
        blocked_ids = [b["id"] for b in plan1["pre_start_blocked_tasks"]]
        self.assertIn("E001/S001", blocked_ids)
        self.assertNotIn("E001/S002", blocked_ids)
        self.assertEqual(["E001/S002"], plan1["live_sync"]["dispatch_now_task_ids"])
        s1_block = next(b for b in plan1["pre_start_blocked_tasks"] if b["id"] == "E001/S001")
        self.assertTrue(any("I16" in m for m in s1_block["external_missing"]))

        # Enrich S001 with --add-entrypoint and --design -> S001 becomes dispatchable alongside S002!
        _run_dlm(
            self.ws, "task", "edit", "E001", "S001",
            "--add-entrypoint", "mod_a/init.py",
            "--design", "在 mod_a/init.py 补齐状态机输入校验并执行模块单测验真。",
        )
        code_p2, out_p2, err_p2 = _run_hub("plan", "--workspace", str(self.ws))
        self.assertEqual(0, code_p2, err_p2)
        plan2 = json.loads(out_p2)
        self.assertEqual([], plan2["pre_start_blocked_tasks"])
        self.assertEqual(
            ["E001/S001", "E001/S002"],
            plan2["live_sync"]["dispatch_now_task_ids"],
        )


class WorktreeLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="hub_wt_")).resolve()
        _git(self.ws, "init", "-b", "main")
        (self.ws / "src" / "mod_a").mkdir(parents=True)
        (self.ws / "src" / "mod_b").mkdir(parents=True)
        (self.ws / "src" / "shared.py").write_text(
            "ITEMS = [\n    'seed',\n]\n", encoding="utf-8"
        )
        (self.ws / "secret.txt").write_text("do not touch\n", encoding="utf-8")
        _git(self.ws, "add", ".")
        _git(self.ws, "commit", "-m", "initial commit")

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_unborn_head_and_unsafe_ids_rejected(self) -> None:
        empty_repo = Path(tempfile.mkdtemp(prefix="hub_unborn_")).resolve()
        try:
            _git(empty_repo, "init", "-b", "main")
            code, _, err = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(empty_repo),
                "--run-id",
                "r1",
                "--slot",
                "s1",
            )
            self.assertEqual(1, code)
            self.assertIn("commit", err.lower())
        finally:
            shutil.rmtree(empty_repo, ignore_errors=True)

        code_bad, _, _ = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "../escape",
            "--slot",
            "s1",
        )
        self.assertEqual(2, code_bad)

        code_bad2, _, _ = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "r1",
            "--slot",
            "bad/slot",
        )
        self.assertEqual(2, code_bad2)

    def test_dirty_base_guard_and_idempotent_create_inspect_merge_and_cherry_pick_cleanup(
        self,
    ) -> None:
        # Dirty base without --allow-dirty-base is refused
        (self.ws / "dirty.tmp").write_text("uncommitted\n", encoding="utf-8")
        code_dirty, _, _ = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
        )
        self.assertEqual(1, code_dirty)
        (self.ws / "dirty.tmp").unlink()

        # Create slotA and slotB; note out/ is NOT in .gitignore, yet dispatch_worktrees/.gitignore keeps base clean!
        code_a, out_a, err_a = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
        )
        self.assertEqual(0, code_a, err_a)
        res_a = json.loads(out_a)
        self.assertEqual("created", res_a["action"])

        # Re-running create for slotA is idempotent ("unchanged")
        code_a2, out_a2, _ = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
        )
        self.assertEqual(0, code_a2)
        self.assertEqual("unchanged", json.loads(out_a2)["action"])

        # Creating slotB succeeds without false dirty-base failure because out/dispatch_worktrees/.gitignore has '*'
        code_b, out_b, err_b = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotB",
        )
        self.assertEqual(0, code_b, err_b)
        res_b = json.loads(out_b)

        wt_a = Path(res_a["worktree_path"])
        wt_b = Path(res_b["worktree_path"])

        # SlotA commits an in-scope file with space & Unicode, then touches an out-of-scope file uncommitted
        (wt_a / "src" / "mod_a").mkdir(parents=True, exist_ok=True)
        (wt_a / "src" / "mod_b").mkdir(parents=True, exist_ok=True)
        (wt_a / "src" / "mod_a" / "功能 A.py").write_text("VAL = 1\n", encoding="utf-8")
        _git(wt_a, "add", "src/mod_a/功能 A.py")
        _git(wt_a, "commit", "-m", "feat: add mod_a")
        (wt_a / "src" / "mod_b" / "leak.py").write_text("leak = 1\n", encoding="utf-8")

        code_ins_bad, out_ins_bad, _ = _run_hub(
            "worktree",
            "inspect",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
            "--allowed-write",
            "src/mod_a/**",
        )
        self.assertEqual(1, code_ins_bad)
        ins_bad = json.loads(out_ins_bad)["slots"][0]
        self.assertFalse(ins_bad["ready_for_merge"])
        self.assertEqual(
            ["src/mod_b/leak.py"], [v["path"] for v in ins_bad["boundary_violations"]]
        )

        # Cleanup refuses dirty slotA
        code_clean_dirty, _, _ = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
        )
        self.assertEqual(1, code_clean_dirty)

        # Remove stray file -> inspect passes -> cleanup STILL refuses because slotA is not yet merged into main!
        (wt_a / "src" / "mod_b" / "leak.py").unlink()
        code_ins_ok, out_ins_ok, _ = _run_hub(
            "worktree",
            "inspect",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
            "--allowed-write",
            "src/mod_a/**",
        )
        self.assertEqual(0, code_ins_ok)
        self.assertTrue(json.loads(out_ins_ok)["slots"][0]["ready_for_merge"])

        code_clean_unmerged, _, _ = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--slot",
            "slotA",
        )
        self.assertEqual(1, code_clean_unmerged)

        # SlotB commits in src/mod_b
        (wt_b / "src" / "mod_b").mkdir(parents=True, exist_ok=True)
        (wt_b / "src" / "mod_b" / "unit.py").write_text("VAL = 2\n", encoding="utf-8")
        _git(wt_b, "add", "src/mod_b/unit.py")
        _git(wt_b, "commit", "-m", "feat: add mod_b")
        slot_b_head = _git(wt_b, "rev-parse", "HEAD").strip()

        # Merge slotA via git merge --no-ff, and integrate slotB via git cherry-pick!
        _git(self.ws, "merge", "--no-ff", res_a["branch"], "-m", "merge slotA")
        _git(self.ws, "cherry-pick", slot_b_head)

        # Cleanup all slots in wave1 with --delete-branches: BOTH merged slotA and cherry-picked slotB succeed!
        code_clean_ok, out_clean_ok, err_clean_ok = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "wave1",
            "--delete-branches",
        )
        self.assertEqual(0, code_clean_ok, err_clean_ok)
        clean_data = json.loads(out_clean_ok)
        self.assertEqual([], clean_data["remaining_slots"])
        self.assertFalse(wt_a.exists())
        self.assertFalse(wt_b.exists())
        branches_after = _git(self.ws, "branch", "--list", "dispatch/wave1/*").strip()
        self.assertEqual("", branches_after)

    def test_rename_out_of_scope_detected_and_submodule_gitfile_supported(self) -> None:
        # 1. Create a real nested submodule (so submod/.git is a gitfile, not a directory!)
        sub_origin = Path(tempfile.mkdtemp(prefix="hub_sub_origin_")).resolve()
        try:
            _git(sub_origin, "init", "-b", "main")
            (sub_origin / "pkg").mkdir()
            (sub_origin / "pkg" / "core.py").write_text("V = 0\n", encoding="utf-8")
            _git(sub_origin, "add", ".")
            _git(sub_origin, "commit", "-m", "init submod")

            _git(self.ws, "submodule", "add", str(sub_origin), "submod")
            _git(self.ws, "commit", "-m", "add submod")
            self.assertTrue(
                (self.ws / "submod" / ".git").is_file(),
                "Submodule .git should be a gitfile",
            )

            # Create isolated worktree specifically for --repo submod
            code_sub, out_sub, err_sub = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(self.ws),
                "--repo",
                "submod",
                "--run-id",
                "subrun",
                "--slot",
                "sub1",
            )
            self.assertEqual(0, code_sub, err_sub)
            sub_wt = Path(json.loads(out_sub)["worktree_path"])
            (sub_wt / "pkg" / "core.py").write_text("V = 42\n", encoding="utf-8")
            _git(sub_wt, "add", "pkg/core.py")
            _git(sub_wt, "commit", "-m", "update submod core")

            _git(self.ws / "submod", "merge", "--ff-only", "dispatch/subrun/sub1")
            code_sc, _, err_sc = _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--run-id",
                "subrun",
                "--delete-branches",
            )
            self.assertEqual(0, code_sc, err_sc)

            # 2. Verify git mv of out-of-scope secret.txt into allowed src/mod_a/ catches secret.txt violation!
            _git(self.ws, "add", "submod")
            _git(self.ws, "commit", "-m", "advance submod gitlink")
            code_rc, out_r, err_rc = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(self.ws),
                "--run-id",
                "renamerun",
                "--slot",
                "r1",
            )
            self.assertEqual(0, code_rc, err_rc)
            wt_r = Path(json.loads(out_r)["worktree_path"])
            (wt_r / "src" / "mod_a").mkdir(parents=True, exist_ok=True)
            _git(wt_r, "mv", "secret.txt", "src/mod_a/stolen.txt")
            _git(wt_r, "commit", "-m", "sneaky rename")

            code_ri, out_ri, _ = _run_hub(
                "worktree",
                "inspect",
                "--workspace",
                str(self.ws),
                "--run-id",
                "renamerun",
                "--slot",
                "r1",
                "--allowed-write",
                "src/mod_a/**",
            )
            self.assertEqual(1, code_ri)
            violated_paths = [
                v["path"] for v in json.loads(out_ri)["slots"][0]["boundary_violations"]
            ]
            self.assertIn("secret.txt", violated_paths)

            _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--run-id",
                "renamerun",
                "--force",
                "--delete-branches",
            )

            # 3. Verify nested submodule dirty file expansion & manually-removed worktree unmerged branch guard
            (self.ws / "submod" / "pkg" / "dirty_inner.py").write_text(
                "TMP = 1\n", encoding="utf-8"
            )
            empty_m = self.ws / "empty_m.json"
            empty_m.write_text('{"tasks": []}\n', encoding="utf-8")
            code_dp, out_dp, _ = _run_hub(
                "plan", "--workspace", str(self.ws), "--manifest", str(empty_m)
            )
            self.assertEqual(0, code_dp)
            self.assertIn(
                "submod/pkg/dirty_inner.py", json.loads(out_dp)["workspace_dirty_files"]
            )
            (self.ws / "submod" / "pkg" / "dirty_inner.py").unlink()
            empty_m.unlink()

            code_mc, out_mc, err_mc = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(self.ws),
                "--run-id",
                "missingdir",
                "--slot",
                "m1",
            )
            self.assertEqual(0, code_mc, err_mc)
            wt_m = Path(json.loads(out_mc)["worktree_path"])
            (wt_m / "src" / "mod_a").mkdir(parents=True, exist_ok=True)
            (wt_m / "src" / "mod_a" / "unmerged.py").write_text(
                "U = 1\n", encoding="utf-8"
            )
            _git(wt_m, "add", "src/mod_a/unmerged.py")
            _git(wt_m, "commit", "-m", "unmerged commit")
            # Simulate accidental manual rm -rf of the worktree folder while branch still holds unique commit
            shutil.rmtree(wt_m)
            code_del_refused, _, _ = _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--run-id",
                "missingdir",
                "--delete-branches",
            )
            self.assertEqual(
                1,
                code_del_refused,
                "Must refuse deleting unmerged branch even if worktree dir vanished",
            )
            code_del_forced, _, _ = _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--run-id",
                "missingdir",
                "--delete-branches",
                "--force",
            )
            self.assertEqual(0, code_del_forced)
        finally:
            shutil.rmtree(sub_origin, ignore_errors=True)

    def test_manifest_schema_guards_and_multi_repo_glob_qualification(self) -> None:
        # String instead of list in 'write' must fail closed (never iterate char-by-char!)
        str_write = self.ws / "str_write.json"
        str_write.write_text(
            json.dumps({"tasks": [{"id": "S1", "write": "src/mod_a/**"}]}),
            encoding="utf-8",
        )
        self.assertEqual(
            2,
            _run_hub("plan", "--workspace", str(self.ws), "--manifest", str(str_write))[
                0
            ],
        )

        # Unknown status typo must fail closed
        bad_status = self.ws / "bad_status.json"
        bad_status.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "S1", "status": "completed", "write": ["src/mod_a/**"]}
                    ]
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(
            2,
            _run_hub(
                "plan", "--workspace", str(self.ws), "--manifest", str(bad_status)
            )[0],
        )

        # Multi-repo qualification: sub_a:src/** and sub_b:src/** are disjoint; root:sub_a/src/** overlaps sub_a:src/**
        multi_repo = self.ws / "multi_repo.json"
        multi_repo.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "R_A", "repo": "sub_a", "write": ["src/**"]},
                        {"id": "R_B", "repo": "sub_b", "write": ["src/**"]},
                        {"id": "R_ROOT", "repo": ".", "write": ["sub_a/src/core.py"]},
                    ]
                }
            ),
            encoding="utf-8",
        )
        code_mr, out_mr, err_mr = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(multi_repo)
        )
        self.assertEqual(0, code_mr, err_mr)
        plan_mr = json.loads(out_mr)
        w11_ids = [s["id"] for s in plan_mr["waves"][0]["slots"]]
        self.assertEqual(["R_A", "R_B"], w11_ids)
        w12_ids = [s["id"] for s in plan_mr["waves"][1]["slots"]]
        self.assertEqual(["R_ROOT"], w12_ids)

    def test_multi_commit_squash_merge_intermediate_revert_and_missing_worktree_audit(
        self,
    ) -> None:
        # 1. Multi-commit squash merge is detected as integrated while unmerged sibling is still refused
        code_a, out_a, err_a = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "sqrun",
            "--slot",
            "sqA",
        )
        self.assertEqual(0, code_a, err_a)
        code_b, out_b, err_b = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "sqrun",
            "--slot",
            "sqB",
        )
        self.assertEqual(0, code_b, err_b)
        wt_a = Path(json.loads(out_a)["worktree_path"])
        wt_b = Path(json.loads(out_b)["worktree_path"])
        (wt_a / "src" / "mod_a").mkdir(parents=True, exist_ok=True)
        (wt_b / "src" / "mod_b").mkdir(parents=True, exist_ok=True)

        (wt_a / "src" / "mod_a" / "step.py").write_text("STEP = 1\n", encoding="utf-8")
        _git(wt_a, "add", "src/mod_a/step.py")
        _git(wt_a, "commit", "-m", "sqA commit 1")
        (wt_a / "src" / "mod_a" / "step.py").write_text("STEP = 2\n", encoding="utf-8")
        _git(wt_a, "add", "src/mod_a/step.py")
        _git(wt_a, "commit", "-m", "sqA commit 2")

        (wt_b / "src" / "mod_b" / "unmerged.py").write_text(
            "UNMERGED = 1\n", encoding="utf-8"
        )
        _git(wt_b, "add", "src/mod_b/unmerged.py")
        _git(wt_b, "commit", "-m", "sqB commit 1")

        # Advance main independently, then squash-merge 2-commit sqA into main with a brand-new message
        (self.ws / "src" / "shared.py").write_text(
            "ITEMS = ['seed', 'main_advance']\n", encoding="utf-8"
        )
        _git(self.ws, "add", "src/shared.py")
        _git(self.ws, "commit", "-m", "advance main")
        _git(self.ws, "merge", "--squash", "dispatch/sqrun/sqA")
        _git(self.ws, "commit", "-m", "feat: squash integrate sqA")

        # Full-run cleanup must refuse atomically because sqB is still unmerged
        code_all_fail, _, _ = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "sqrun",
            "--delete-branches",
        )
        self.assertEqual(1, code_all_fail)
        self.assertTrue(
            wt_a.exists(),
            "Atomic pre-check must not delete sqA when sqB fails validation",
        )

        # Slot-targeted cleanup of squash-merged sqA succeeds WITHOUT --force!
        code_sq_ok, _, err_sq_ok = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "sqrun",
            "--slot",
            "sqA",
            "--delete-branches",
        )
        self.assertEqual(0, code_sq_ok, err_sq_ok)
        self.assertFalse(wt_a.exists())
        _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "sqrun",
            "--force",
            "--delete-branches",
        )

        # 2. Intermediate-commit touch + revert on secret.txt AND missing worktree directory both fail inspect!
        code_sm, out_sm, _ = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "smuggle",
            "--slot",
            "sm1",
        )
        self.assertEqual(0, code_sm)
        wt_sm = Path(json.loads(out_sm)["worktree_path"])
        (wt_sm / "secret.txt").write_text("tampered\n", encoding="utf-8")
        _git(wt_sm, "add", "secret.txt")
        _git(wt_sm, "commit", "-m", "touch secret")
        (wt_sm / "secret.txt").write_text("do not touch\n", encoding="utf-8")
        (wt_sm / "src" / "mod_a" / "ok.py").write_text("OK = 1\n", encoding="utf-8")
        _git(wt_sm, "add", "secret.txt", "src/mod_a/ok.py")
        _git(wt_sm, "commit", "-m", "revert secret and add ok")

        code_ins_sm, out_ins_sm, _ = _run_hub(
            "worktree",
            "inspect",
            "--workspace",
            str(self.ws),
            "--run-id",
            "smuggle",
            "--slot",
            "sm1",
            "--allowed-write",
            "src/mod_a/**",
        )
        self.assertEqual(
            1,
            code_ins_sm,
            "Intermediate commit touching secret.txt must fail inspect even if reverted",
        )
        self.assertIn(
            "secret.txt",
            [
                v["path"]
                for v in json.loads(out_ins_sm)["slots"][0]["boundary_violations"]
            ],
        )

        shutil.rmtree(wt_sm)
        code_ins_missing, out_ins_missing, _ = _run_hub(
            "worktree",
            "inspect",
            "--workspace",
            str(self.ws),
            "--run-id",
            "smuggle",
            "--slot",
            "sm1",
        )
        self.assertEqual(
            1, code_ins_missing, "Vanished worktree directory must fail inspect closed"
        )
        self.assertFalse(json.loads(out_ins_missing)["ok"])
        _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "smuggle",
            "--force",
            "--delete-branches",
        )

    def test_multi_submodule_task_and_workspace_qualified_worktree_inspect(
        self,
    ) -> None:
        sub_a_orig = Path(tempfile.mkdtemp(prefix="hub_suba_")).resolve()
        sub_b_orig = Path(tempfile.mkdtemp(prefix="hub_subb_")).resolve()
        try:
            for orig, name in ((sub_a_orig, "a"), (sub_b_orig, "b")):
                _git(orig, "init", "-b", "main")
                (orig / "pkg").mkdir()
                (orig / "pkg" / "lib.py").write_text(
                    f"NAME = '{name}'\n", encoding="utf-8"
                )
                _git(orig, "add", ".")
                _git(orig, "commit", "-m", f"init {name}")

            _git(self.ws, "submodule", "add", str(sub_a_orig), "sub_a")
            _git(self.ws, "submodule", "add", str(sub_b_orig), "sub_b")
            _git(self.ws, "commit", "-m", "add sub_a and sub_b")

            manifest = self.ws / "span.json"
            manifest.write_text(
                json.dumps(
                    {
                        "tasks": [
                            {"id": "SPAN", "write": ["sub_a/pkg/**", "sub_b/pkg/**"]},
                            {"id": "ONLY_A", "write": ["sub_a/pkg/**"]},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            code_p, out_p, err_p = _run_hub(
                "plan",
                "--workspace",
                str(self.ws),
                "--manifest",
                str(manifest),
                "--strategy",
                "aggressive",
            )
            self.assertEqual(0, code_p, err_p)
            tasks_by_id = {t["id"]: t for t in json.loads(out_p)["tasks"]}
            self.assertTrue(tasks_by_id["SPAN"]["multi_repo"])
            self.assertEqual(["sub_a", "sub_b"], tasks_by_id["SPAN"]["repos"])
            self.assertFalse(tasks_by_id["ONLY_A"]["multi_repo"])
            self.assertEqual("sub_a", tasks_by_id["ONLY_A"]["repo"])
            manifest.unlink()

            # Provision two coordinated --repo worktrees under the same run_id and inspect with workspace-relative globs!
            _, out_wa, err_wa = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(self.ws),
                "--repo",
                "sub_a",
                "--run-id",
                "spanrun",
                "--slot",
                "SPAN-a",
            )
            self.assertEqual("", err_wa)
            _, out_wb, err_wb = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(self.ws),
                "--repo",
                "sub_b",
                "--run-id",
                "spanrun",
                "--slot",
                "SPAN-b",
            )
            self.assertEqual("", err_wb)
            wt_sa = Path(json.loads(out_wa)["worktree_path"])
            wt_sb = Path(json.loads(out_wb)["worktree_path"])

            (wt_sa / "pkg" / "lib.py").write_text("NAME = 'a_v2'\n", encoding="utf-8")
            _git(wt_sa, "add", "pkg/lib.py")
            _git(wt_sa, "commit", "-m", "update sub_a")

            (wt_sb / "pkg" / "lib.py").write_text("NAME = 'b_v2'\n", encoding="utf-8")
            _git(wt_sb, "add", "pkg/lib.py")
            _git(wt_sb, "commit", "-m", "update sub_b")

            # Inspect whole multi-submodule run using workspace-qualified globs!
            code_ins, out_ins, err_ins = _run_hub(
                "worktree",
                "inspect",
                "--workspace",
                str(self.ws),
                "--run-id",
                "spanrun",
                "--allowed-write",
                "sub_a/pkg/**",
                "--allowed-write",
                "sub_b/pkg/**",
            )
            self.assertEqual(0, code_ins, err_ins)
            ins_data = json.loads(out_ins)
            self.assertTrue(ins_data["ok"])
            self.assertTrue(all(s["ready_for_merge"] for s in ins_data["slots"]))

            # Merge ONLY sub_a -> full-run cleanup must refuse atomically until sub_b is also merged!
            _git(self.ws / "sub_a", "merge", "--ff-only", "dispatch/spanrun/SPAN-a")
            code_half, _, _ = _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--run-id",
                "spanrun",
                "--delete-branches",
            )
            self.assertEqual(1, code_half)
            self.assertTrue(wt_sa.exists())

            _git(self.ws / "sub_b", "merge", "--ff-only", "dispatch/spanrun/SPAN-b")
            code_both, _, err_both = _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--run-id",
                "spanrun",
                "--delete-branches",
            )
            self.assertEqual(0, code_both, err_both)

            # Multi-segment nested submodule paths (native/sub_a vs native/sub_b) + submodule cache_dir cleanliness!
            _git(self.ws, "submodule", "add", str(sub_a_orig), "native/sub_a")
            _git(self.ws, "submodule", "add", str(sub_b_orig), "native/sub_b")
            _git(self.ws, "commit", "-m", "add multi-segment submodules")

            # Untracked file strictly inside --cache-dir located inside native/sub_a must NOT falsely dirty repo_dirty_files!
            sub_cache = self.ws / "native" / "sub_a" / "_slot_cache"
            sub_cache.mkdir(parents=True)
            (sub_cache / "temp.log").write_text("cache\n", encoding="utf-8")
            code_ms_wt, out_ms_wt, err_ms_wt = _run_hub(
                "worktree",
                "create",
                "--workspace",
                str(self.ws),
                "--cache-dir",
                "native/sub_a/_slot_cache",
                "--repo",
                "native/sub_a",
                "--run-id",
                "msrun",
                "--slot",
                "ms1",
            )
            self.assertEqual(0, code_ms_wt, err_ms_wt)
            wt_ms = Path(json.loads(out_ms_wt)["worktree_path"])
            (wt_ms / "pkg" / "lib.py").write_text("NAME = 'ms_a'\n", encoding="utf-8")
            _git(wt_ms, "add", "pkg/lib.py")
            _git(wt_ms, "commit", "-m", "edit native/sub_a")

            # Passing sibling native/sub_b/pkg/** on --slot ms1 must FAIL inspect (never mis-qualified under native/sub_a)!
            code_ms_bad, _, _ = _run_hub(
                "worktree",
                "inspect",
                "--workspace",
                str(self.ws),
                "--cache-dir",
                "native/sub_a/_slot_cache",
                "--run-id",
                "msrun",
                "--slot",
                "ms1",
                "--allowed-write",
                "native/sub_b/pkg/**",
            )
            self.assertEqual(1, code_ms_bad)
            code_ms_ok, _, err_ms_ok = _run_hub(
                "worktree",
                "inspect",
                "--workspace",
                str(self.ws),
                "--cache-dir",
                "native/sub_a/_slot_cache",
                "--run-id",
                "msrun",
                "--slot",
                "ms1",
                "--allowed-write",
                "native/sub_a/pkg/**",
            )
            self.assertEqual(0, code_ms_ok, err_ms_ok)
            _run_hub(
                "worktree",
                "cleanup",
                "--workspace",
                str(self.ws),
                "--cache-dir",
                "native/sub_a/_slot_cache",
                "--run-id",
                "msrun",
                "--force",
                "--delete-branches",
            )
            shutil.rmtree(sub_cache, ignore_errors=True)
        finally:
            shutil.rmtree(sub_a_orig, ignore_errors=True)
            shutil.rmtree(sub_b_orig, ignore_errors=True)

    def test_empty_inspect_globs_in_scope_dirty_worktree_idempotent_dirty_base_and_bad_target_ref(
        self,
    ) -> None:
        code_c, out_c, err_c = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "guardrun",
            "--slot",
            "g1",
        )
        self.assertEqual(0, code_c, err_c)
        wt_g = Path(json.loads(out_c)["worktree_path"])

        # 1. Re-running worktree create on an existing slot stays idempotent even after base repo becomes dirty
        (self.ws / "base_dirty.tmp").write_text("dirty\n", encoding="utf-8")
        code_idem, out_idem, err_idem = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "guardrun",
            "--slot",
            "g1",
        )
        self.assertEqual(0, code_idem, err_idem)
        self.assertEqual("unchanged", json.loads(out_idem)["action"])
        (self.ws / "base_dirty.tmp").unlink()

        # 2. In-scope uncommitted dirty file in slot worktree MUST fail inspect (exit 1, ok=False)
        (wt_g / "src" / "mod_a").mkdir(parents=True, exist_ok=True)
        (wt_g / "src" / "mod_a" / "uncommitted.py").write_text(
            "DRAFT = 1\n", encoding="utf-8"
        )
        code_dirty_ins, out_dirty_ins, _ = _run_hub(
            "worktree",
            "inspect",
            "--workspace",
            str(self.ws),
            "--run-id",
            "guardrun",
            "--slot",
            "g1",
            "--allowed-write",
            "src/mod_a/**",
        )
        self.assertEqual(
            1,
            code_dirty_ins,
            "Uncommitted file inside allowed-write must still fail worktree inspect",
        )
        dirty_payload = json.loads(out_dirty_ins)
        self.assertFalse(dirty_payload["ok"])
        self.assertEqual(
            ["src/mod_a/uncommitted.py"], dirty_payload["slots"][0]["dirty_files"]
        )
        self.assertEqual([], dirty_payload["slots"][0]["boundary_violations"])

        _git(wt_g, "add", "src/mod_a/uncommitted.py")
        _git(wt_g, "commit", "-m", "commit draft")

        # 3. Empty/whitespace --allowed-write or --forbidden MUST fail closed (exit 2), never disabling boundary checks!
        for flag in ("--allowed-write", "--forbidden"):
            for bad_pat in ("", "   "):
                code_empty, _, _ = _run_hub(
                    "worktree",
                    "inspect",
                    "--workspace",
                    str(self.ws),
                    "--run-id",
                    "guardrun",
                    "--slot",
                    "g1",
                    flag,
                    bad_pat,
                )
                self.assertEqual(
                    2, code_empty, f"{flag}={bad_pat!r} must fail closed with exit 2"
                )

        # 4. Mistyped --target-ref on worktree cleanup fails closed (exit 1)
        code_bad_ref, _, err_bad_ref = _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "guardrun",
            "--target-ref",
            "refs/heads/nonexistent_branch",
        )
        self.assertEqual(1, code_bad_ref)
        self.assertIn("nonexistent_branch", err_bad_ref)

        _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "guardrun",
            "--force",
            "--delete-branches",
        )


    def test_cleanup_guards_recorded_branch_when_slot_head_switched(self) -> None:
        code_c, out_c, err_c = _run_hub(
            "worktree", "create", "--workspace", str(self.ws), "--run-id", "sw", "--slot", "s1"
        )
        self.assertEqual(0, code_c, err_c)
        created = json.loads(out_c)
        wt = Path(created["worktree_path"])
        branch = created["branch"]
        (wt / "src" / "feature.py").write_text("FEATURE = 1\n", encoding="utf-8")
        _git(wt, "add", ".")
        _git(wt, "commit", "-m", "worker unique commit")
        slot_tip = _git(wt, "rev-parse", "HEAD").strip()
        # Worker switches its slot worktree to another branch, leaving the unique commit only on the slot branch
        _git(wt, "checkout", "-b", "scratch-other", "main")

        code_i, out_i, _ = _run_hub(
            "worktree", "inspect", "--workspace", str(self.ws), "--run-id", "sw", "--slot", "s1"
        )
        self.assertEqual(1, code_i)
        slot_info = json.loads(out_i)["slots"][0]
        self.assertFalse(slot_info["head_on_slot_branch"])
        self.assertEqual("scratch-other", slot_info["head_branch"])
        self.assertEqual(slot_tip, slot_info["branch_sha"])
        self.assertFalse(slot_info["ready_for_merge"])
        self.assertFalse(slot_info["no_op"])

        code_d, _, err_d = _run_hub(
            "worktree", "cleanup", "--workspace", str(self.ws), "--run-id", "sw", "--delete-branches"
        )
        self.assertEqual(1, code_d)
        self.assertIn("Refusing to delete unmerged branch", err_d)
        self.assertEqual(slot_tip, _git(self.ws, "rev-parse", f"refs/heads/{branch}").strip())
        self.assertTrue(wt.is_dir())

        # Detached HEAD carrying its own unique commit is refused as well
        _git(wt, "checkout", "--detach", slot_tip)
        (wt / "src" / "detached.py").write_text("D = 1\n", encoding="utf-8")
        _git(wt, "add", ".")
        _git(wt, "commit", "-m", "detached unique commit")
        code_det, _, err_det = _run_hub(
            "worktree", "cleanup", "--workspace", str(self.ws), "--run-id", "sw"
        )
        self.assertEqual(1, code_det)
        self.assertIn("detached HEAD", err_det)

        # Once both the slot branch and the detached work are integrated, cleanup succeeds and deletes the branch
        detached_tip = _git(wt, "rev-parse", "HEAD").strip()
        _git(self.ws, "merge", "--no-ff", "-m", "merge slot work", detached_tip)
        code_ok, out_ok, err_ok = _run_hub(
            "worktree", "cleanup", "--workspace", str(self.ws), "--run-id", "sw", "--delete-branches"
        )
        self.assertEqual(0, code_ok, err_ok)
        self.assertTrue(json.loads(out_ok)["removed"][0]["branch_deleted"])
        self.assertFalse(wt.exists())
        self.assertIsNone(
            subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                cwd=str(self.ws),
                capture_output=True,
                check=False,
            ).stdout.strip()
            or None
        )

    def test_read_only_commands_write_nothing_to_cache_or_git_index(self) -> None:
        cache = self.ws.parent / f"{self.ws.name}_cache_probe"
        manifest = self.ws.parent / f"{self.ws.name}_tasks.json"
        manifest.write_text(
            json.dumps({"tasks": [{"id": "T001", "title": "a", "write": ["src/mod_a/**"]}]}),
            encoding="utf-8",
        )
        try:
            common = ("--workspace", str(self.ws), "--cache-dir", str(cache))
            # Make the index stat info stale so any plain `git status` would rewrite .git/index
            tracked = self.ws / "src" / "shared.py"
            st = tracked.stat()
            os.utime(tracked, (st.st_atime + 60, st.st_mtime + 60))
            index_path = self.ws / ".git" / "index"
            index_before = index_path.read_bytes()

            for args, expected in (
                (("plan", *common), 0),
                (("plan", *common, "--format", "md"), 0),
                (("plan", *common, "--manifest", str(manifest)), 0),
                (("profile", "show", *common), 0),
                (("profile", "clear", *common), 0),
                (("session", "list", *common), 0),
                (("session", "pace", *common), 0),
                (("session", "pace", *common, "--dry-run"), 0),
                (("session", "show", *common, "--task-id", "T001"), 1),
                (("session", "unbind", *common, "--task-id", "T001"), 1),
                (("session", "clear", *common), 0),
                (("worktree", "inspect", *common, "--run-id", "nope"), 1),
                (("worktree", "cleanup", *common, "--run-id", "nope"), 1),
            ):
                code, _, err = _run_hub(*args)
                self.assertEqual(expected, code, f"{args}: {err}")
                self.assertFalse(cache.exists(), f"{args[:2]} created {cache}")
            self.assertEqual(index_before, index_path.read_bytes())

            # Control: a plain `git status` does refresh the stale index, so the check above is meaningful
            _git(self.ws, "status", "--porcelain")
            self.assertNotEqual(index_before, index_path.read_bytes())

            # Writing commands still provision the self-ignoring state directory on demand
            code_s, _, err_s = _run_hub(
                "profile", "set", *common,
                "--model", "m", "--thinking-depth", "d", "--confirmation", "用户确认",
            )
            self.assertEqual(0, code_s, err_s)
            self.assertEqual("*\n", (cache / "dispatch_hub" / ".gitignore").read_text(encoding="utf-8"))
            self.assertTrue((cache / "dispatch_hub" / "profiles" / "default.json").is_file())
            self.assertFalse((cache / "dispatch_worktrees").exists())
        finally:
            shutil.rmtree(cache, ignore_errors=True)
            manifest.unlink(missing_ok=True)

    def test_cleanup_refuses_manifest_slot_path_outside_run_directory(self) -> None:
        code_c, out_c, err_c = _run_hub(
            "worktree", "create", "--workspace", str(self.ws), "--run-id", "tamper", "--slot", "s1"
        )
        self.assertEqual(0, code_c, err_c)
        slot_path = Path(json.loads(out_c)["worktree_path"])
        run_manifest = slot_path.parents[1] / "manifest.json"
        outside = Path(tempfile.mkdtemp(prefix="hub_outside_")).resolve()
        try:
            (outside / "keep.txt").write_text("must survive\n", encoding="utf-8")
            data = json.loads(run_manifest.read_text(encoding="utf-8"))
            data["slots"]["s1"]["worktree_path"] = outside.as_posix()
            run_manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

            code_f, _, err_f = _run_hub(
                "worktree", "cleanup", "--workspace", str(self.ws), "--run-id", "tamper", "--force"
            )
            self.assertEqual(1, code_f)
            self.assertIn("outside the managed slots directory", err_f)
            self.assertTrue((outside / "keep.txt").is_file())
            self.assertTrue(slot_path.is_dir())
        finally:
            shutil.rmtree(outside, ignore_errors=True)


class WorkerProfileAndGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="hub_profile_")).resolve()
        _git(self.ws, "init", "-b", "main")
        (self.ws / "README.md").write_text("# Profile Repo\n", encoding="utf-8")
        _git(self.ws, "add", "README.md")
        _git(self.ws, "commit", "-m", "initial")

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_worker_profile_lifecycle_tier_resolution_and_fail_closed_guards(
        self,
    ) -> None:
        manifest = self.ws / "tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "T1",
                            "title": "Routine UI layout fix",
                            "depth": "Medium",
                            "write": ["ui/splash/**"],
                        },
                        {
                            "id": "T2",
                            "title": "Cross-layer contract extraction",
                            "depth": "High",
                            "write": ["sdk/controls/**"],
                        },
                        {
                            "id": "T3",
                            "title": "Startup log root-cause probe",
                            "tier": "investigation",
                            "write": [],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        _git(self.ws, "add", "tasks.json")
        _git(self.ws, "commit", "-m", "add manifest")

        # 1. Initially unconfigured: show reports configured=False, plan sets requires_worker_profile_confirmation=True
        code_sh, out_sh, err_sh = _run_hub(
            "profile", "show", "--workspace", str(self.ws)
        )
        self.assertEqual(0, code_sh, err_sh)
        self.assertFalse(json.loads(out_sh)["configured"])

        code_p0, out_p0, err_p0 = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        self.assertEqual(0, code_p0, err_p0)
        plan0 = json.loads(out_p0)
        self.assertEqual("orchestrate_only", plan0["hub_role_guard"])
        self.assertEqual("top_level_session", plan0["default_worker_carrier"])
        self.assertEqual("top_level_session", plan0["worker_carrier"])
        self.assertFalse(plan0["subagent_downgrade_allowed"])
        self.assertTrue(plan0["requires_worker_profile_confirmation"])
        self.assertFalse(plan0["worker_profile"]["configured"])
        self.assertEqual("top_level_session", plan0["worker_profile"]["carrier"])
        self.assertTrue(all(t["effective_worker"] is None for t in plan0["tasks"]))

        # 2. --require-worker-profile fails closed on plan AND worktree create when unconfirmed!
        code_req_p, _, err_req_p = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--require-worker-profile",
        )
        self.assertEqual(1, code_req_p)
        self.assertIn("profile set", err_req_p)

        code_req_wt, _, err_req_wt = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "profrun",
            "--slot",
            "s1",
            "--require-worker-profile",
        )
        self.assertEqual(1, code_req_wt)
        self.assertIn("profile set", err_req_wt)

        # 3. Invalid inputs (blank model/depth/confirmation, malformed --tier, unsafe session, invalid/unconfirmed carrier) fail closed with exit 2
        for bad_args in (
            ["--model", "   ", "--thinking-depth", "high", "--confirmation", "ok"],
            ["--model", "any-model", "--thinking-depth", "", "--confirmation", "ok"],
            ["--model", "any-model", "--thinking-depth", "high", "--confirmation", " "],
            [
                "--model",
                "any-model",
                "--thinking-depth",
                "high",
                "--confirmation",
                "ok",
                "--carrier",
                "bogus_carrier",
            ],
            [
                "--model",
                "any-model",
                "--thinking-depth",
                "high",
                "--confirmation",
                "ok",
                "--carrier",
                "subagent",
            ],
            [
                "--model",
                "any-model",
                "--thinking-depth",
                "high",
                "--confirmation",
                "ok",
                "--carrier",
                "top_level_session",
                "--carrier-downgrade-confirmation",
                "should not be accepted without subagent",
            ],
            [
                "--model",
                "any-model",
                "--thinking-depth",
                "high",
                "--confirmation",
                "ok",
                "--tier",
                "missing_at_delimiter=model_only",
            ],
            [
                "--session",
                "../escape",
                "--model",
                "any-model",
                "--thinking-depth",
                "high",
                "--confirmation",
                "ok",
            ],
        ):
            c_bad, _, _ = _run_hub(
                "profile", "set", "--workspace", str(self.ws), *bad_args
            )
            self.assertEqual(2, c_bad, f"Expected exit 2 for {bad_args}")

        # 4. Arbitrary harness model strings succeed and omitting --carrier defaults to top_level_session!
        code_set, out_set, err_set = _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--model",
            "local-harness/coder-v2:32b",
            "--thinking-depth",
            "standard-effort",
            "--carrier-backend",
            "desktop_thread_ipc",
            "--tier",
            "High=local-harness/architect-v2:70b@max-effort",
            "--tiers-json",
            json.dumps(
                {
                    "investigation": {
                        "model": "fast-diag@rev2",
                        "thinking_depth": "medium-effort",
                    }
                }
            ),
            "--confirmation",
            "确认使用上述模型与思考深度执行并行主对话任务",
        )
        self.assertEqual(0, code_set, err_set)
        saved = json.loads(out_set)
        self.assertTrue(saved["configured"])
        self.assertEqual("top_level_session", saved["carrier"])
        self.assertEqual("desktop_thread_ipc", saved["carrier_backend"])
        self.assertIsNone(saved["carrier_downgrade_confirmation"])
        self.assertEqual("local-harness/coder-v2:32b", saved["model"])

        # Cache dir stays gitignored so git status in workspace remains 100% clean
        self.assertEqual("", _git(self.ws, "status", "--porcelain=v1").strip())

        # 5. Re-run plan with --require-worker-profile -> passes and resolves per-slot effective_worker!
        code_p1, out_p1, err_p1 = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--require-worker-profile",
        )
        self.assertEqual(0, code_p1, err_p1)
        plan1 = json.loads(out_p1)
        self.assertFalse(plan1["requires_worker_profile_confirmation"])
        by_tid = {t["id"]: t["effective_worker"] for t in plan1["tasks"]}
        self.assertEqual(
            {
                "model": "local-harness/coder-v2:32b",
                "thinking_depth": "standard-effort",
                "matched_tier": None,
            },
            by_tid["T1"],
        )
        self.assertEqual(
            {
                "model": "local-harness/architect-v2:70b",
                "thinking_depth": "max-effort",
                "matched_tier": "High",
            },
            by_tid["T2"],
        )
        self.assertEqual(
            {
                "model": "fast-diag@rev2",
                "thinking_depth": "medium-effort",
                "matched_tier": "investigation",
            },
            by_tid["T3"],
        )

        # Worktree create with --require-worker-profile now succeeds cleanly too
        code_wt_ok, _, err_wt_ok = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "profrun",
            "--slot",
            "s1",
            "--require-worker-profile",
        )
        self.assertEqual(0, code_wt_ok, err_wt_ok)
        _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "profrun",
            "--delete-branches",
        )

        # 6. Independent --session stays isolated; clearing default session resets confirmation state
        code_other, out_other, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--session",
            "other_window",
        )
        self.assertEqual(0, code_other)
        self.assertTrue(json.loads(out_other)["requires_worker_profile_confirmation"])

        code_clr, out_clr, err_clr = _run_hub(
            "profile", "clear", "--workspace", str(self.ws)
        )
        self.assertEqual(0, code_clr, err_clr)
        self.assertTrue(json.loads(out_clr)["cleared"])
        _, out_after_clr, _ = _run_hub("profile", "show", "--workspace", str(self.ws))
        self.assertFalse(json.loads(out_after_clr)["configured"])

    def test_top_level_carrier_guard_and_session_registry_lifecycle(self) -> None:
        manifest = self.ws / "sessions_tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "T1",
                            "title": "Module A feature",
                            "status": "active",
                            "write": ["src/a/**"],
                        },
                        {
                            "id": "T2",
                            "title": "Module B feature",
                            "status": "ready",
                            "write": ["src/b/**"],
                        },
                        {
                            "id": "T3",
                            "title": "Already finished module",
                            "status": "done",
                            "write": ["src/c/**"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        _git(self.ws, "add", "sessions_tasks.json")
        _git(self.ws, "commit", "-m", "add session tasks manifest")

        # 1. session bind --require-worker-profile fails closed before profile confirmation
        code_unconf, _, err_unconf = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "thread-001",
            "--require-worker-profile",
        )
        self.assertEqual(1, code_unconf)
        self.assertIn("profile set", err_unconf)

        # 2. manual_window is accepted without downgrade confirmation; subagent requires explicit downgrade quote
        code_mw, out_mw, err_mw = _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--carrier",
            "manual_window",
            "--model",
            "user-model",
            "--thinking-depth",
            "high",
            "--confirmation",
            "手动开主对话窗口",
        )
        self.assertEqual(0, code_mw, err_mw)
        self.assertEqual("manual_window", json.loads(out_mw)["carrier"])

        # Switch to top_level_session (explicitly default) with backend label
        code_tl, out_tl, err_tl = _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--carrier",
            "top_level_session",
            "--carrier-backend",
            "local_conversation_api",
            "--model",
            "harness-pro",
            "--thinking-depth",
            "channel_default",
            "--confirmation",
            "确认开独立顶层主对话并行协调",
        )
        self.assertEqual(0, code_tl, err_tl)
        tl_prof = json.loads(out_tl)
        self.assertEqual("top_level_session", tl_prof["carrier"])
        self.assertEqual("local_conversation_api", tl_prof["carrier_backend"])

        # 3. Binding a subagent while profile is top_level_session fails closed without explicit downgrade quote
        code_sub_refuse, _, err_sub_refuse = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "sub-001",
            "--carrier",
            "subagent",
        )
        self.assertEqual(1, code_sub_refuse)
        self.assertIn("Refusing to bind a 'subagent'", err_sub_refuse)

        # 4. Bind T1 to a real top-level conversation; inherits carrier/backend/model/depth from profile
        code_b1, out_b1, err_b1 = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-aaa-111",
            "--title",
            "[T1] Module A feature",
            "--cwd",
            str(self.ws),
            "--require-worker-profile",
        )
        self.assertEqual(0, code_b1, err_b1)
        b1 = json.loads(out_b1)
        self.assertEqual("bound", b1["action"])
        self.assertEqual("top_level_session", b1["binding"]["carrier"])
        self.assertEqual("local_conversation_api", b1["binding"]["backend"])
        self.assertEqual("harness-pro", b1["binding"]["model"])
        self.assertEqual("running", b1["binding"]["status"])

        # Idempotent re-bind with same (task_id, worker_session_id) updates metadata cleanly
        code_b1_upd, out_b1_upd, err_b1_upd = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-aaa-111",
            "--notes",
            "dispatched wave 1",
        )
        self.assertEqual(0, code_b1_upd, err_b1_upd)
        self.assertEqual("updated", json.loads(out_b1_upd)["action"])

        # Duplicate dispatch guard: binding a different conversation to T1 without --replace fails closed
        code_dup, _, err_dup = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-dup-999",
        )
        self.assertEqual(1, code_dup)
        self.assertIn("already has an active bound session", err_dup)

        # Active worker-session-ID reuse guard: binding conv-aaa-111 to T2 fails closed
        code_reuse, _, err_reuse = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T2",
            "--worker-session-id",
            "conv-aaa-111",
        )
        self.assertEqual(1, code_reuse)
        self.assertIn("already actively bound to task", err_reuse)

        # --replace supersedes conv-aaa-111 into history and binds conv-bbb-222
        code_rep, out_rep, err_rep = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-bbb-222",
            "--replace",
        )
        self.assertEqual(0, code_rep, err_rep)
        self.assertEqual("replaced", json.loads(out_rep)["action"])

        # Plan JSON and Markdown both reflect bound_session, active_sessions, and zero unbound in-flight
        code_p, out_p, err_p = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        self.assertEqual(0, code_p, err_p)
        plan_j = json.loads(out_p)
        self.assertEqual("top_level_session", plan_j["worker_carrier"])
        self.assertFalse(plan_j["subagent_downgrade_allowed"])
        self.assertEqual(1, len(plan_j["live_sync"]["active_sessions"]))
        self.assertEqual("conv-bbb-222", plan_j["live_sync"]["active_sessions"][0]["worker_session_id"])
        self.assertEqual([], plan_j["live_sync"]["unbound_in_flight_task_ids"])
        t1_obj = next(t for t in plan_j["tasks"] if t["id"] == "T1")
        self.assertEqual("conv-bbb-222", t1_obj["bound_session"]["worker_session_id"])

        code_md, out_md, err_md = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest), "--format", "md"
        )
        self.assertEqual(0, code_md, err_md)
        self.assertIn("Worker Carrier", out_md)
        self.assertIn("top_level_session", out_md)
        self.assertIn("session=conv-bbb-222(running)", out_md)

        # 5. Consistency warnings in plan:
        #    (a) binding on non-active task T2, (b) stale binding on completed task T3
        self.assertEqual(
            0,
            _run_hub(
                "session", "bind", "--workspace", str(self.ws),
                "--task-id", "T2", "--worker-session-id", "conv-t2-ready",
            )[0],
        )
        self.assertEqual(
            0,
            _run_hub(
                "session", "bind", "--workspace", str(self.ws),
                "--task-id", "T3", "--worker-session-id", "conv-t3-stale",
            )[0],
        )
        _, out_warn, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        warns = json.loads(out_warn)["live_sync"]["in_flight_warnings"]
        self.assertTrue(
            any("T2" in w and "conv-t2-ready" in w and "duplicate dispatch" in w for w in warns),
            warns,
        )
        self.assertTrue(
            any("T3" in w and "conv-t3-stale" in w and "completed task" in w for w in warns),
            warns,
        )

        # 6. session update (non-terminal -> terminal) and session show / list / unbind
        code_u1, out_u1, err_u1 = _run_hub(
            "session",
            "update",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--status",
            "idle",
            "--notes",
            "turn finished, auditing diff",
        )
        self.assertEqual(0, code_u1, err_u1)
        self.assertEqual("updated", json.loads(out_u1)["action"])
        self.assertEqual("idle", json.loads(out_u1)["binding"]["status"])

        code_u2, out_u2, err_u2 = _run_hub(
            "session",
            "update",
            "--workspace",
            str(self.ws),
            "--worker-session-id",
            "conv-bbb-222",
            "--status",
            "completed",
            "--commit-sha",
            "abc1234",
            "--result-summary",
            "verified tests pass",
        )
        self.assertEqual(0, code_u2, err_u2)
        self.assertEqual("retired", json.loads(out_u2)["action"])
        self.assertEqual("abc1234", json.loads(out_u2)["binding"]["commit_sha"])

        # session show resolves retired history binding with active=False
        code_sh, out_sh, err_sh = _run_hub(
            "session", "show", "--workspace", str(self.ws), "--task-id", "T1"
        )
        self.assertEqual(0, code_sh, err_sh)
        sh_data = json.loads(out_sh)
        self.assertFalse(sh_data["active"])
        self.assertEqual("completed", sh_data["binding"]["status"])

        # session unbind moves T2 to history and --purge drops T3 without history
        code_ub2, out_ub2, err_ub2 = _run_hub(
            "session", "unbind", "--workspace", str(self.ws), "--task-id", "T2", "--reason", "not started yet"
        )
        self.assertEqual(0, code_ub2, err_ub2)
        self.assertEqual("unbound", json.loads(out_ub2)["action"])

        code_ub3, out_ub3, err_ub3 = _run_hub(
            "session", "unbind", "--workspace", str(self.ws), "--task-id", "T3", "--purge"
        )
        self.assertEqual(0, code_ub3, err_ub3)
        self.assertEqual("purged", json.loads(out_ub3)["action"])

        code_ls, out_ls, err_ls = _run_hub(
            "session", "list", "--workspace", str(self.ws), "--include-history"
        )
        self.assertEqual(0, code_ls, err_ls)
        ls_data = json.loads(out_ls)
        self.assertEqual(0, ls_data["active_count"])
        # history contains: conv-aaa-111 (superseded), conv-bbb-222 (completed), conv-t2-ready (unbound); T3 was purged
        self.assertEqual(3, ls_data["history_count"])
        self.assertEqual(
            ["superseded", "completed", "unbound"],
            [h["status"] for h in ls_data["history"]],
        )

        # 7. Authorized subagent downgrade works, and switching back to top_level_session flags lingering subagent bindings
        code_sub_ok, out_sub_ok, err_sub_ok = _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--carrier",
            "subagent",
            "--carrier-downgrade-confirmation",
            "用户明确授权本次降级使用子代理",
            "--model",
            "harness-fast",
            "--thinking-depth",
            "medium",
            "--confirmation",
            "确认降级配置",
        )
        self.assertEqual(0, code_sub_ok, err_sub_ok)
        self.assertEqual("subagent", json.loads(out_sub_ok)["carrier"])

        _, out_sub_plan, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        self.assertTrue(json.loads(out_sub_plan)["subagent_downgrade_allowed"])

        self.assertEqual(
            0,
            _run_hub(
                "session", "bind", "--workspace", str(self.ws),
                "--task-id", "T1", "--worker-session-id", "sub-worker-7",
            )[0],
        )

        # Restore default top_level_session -> plan warns on active subagent binding
        self.assertEqual(
            0,
            _run_hub(
                "profile", "set", "--workspace", str(self.ws),
                "--model", "harness-pro", "--thinking-depth", "high",
                "--confirmation", "恢复默认顶层主对话载体",
            )[0],
        )
        _, out_sub_warn, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        sub_warns = json.loads(out_sub_warn)["live_sync"]["in_flight_warnings"]
        self.assertTrue(
            any("sub-worker-7" in w and "carrier='subagent'" in w for w in sub_warns),
            sub_warns,
        )

        # 8. Tampered on-disk profile with carrier='subagent' and missing downgrade quote fails closed
        pfile = self.ws / "out" / "dispatch_hub" / "profiles" / "default.json"
        tampered = json.loads(pfile.read_text(encoding="utf-8"))
        tampered["carrier"] = "subagent"
        tampered["carrier_downgrade_confirmation"] = None
        pfile.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
        code_tamp, _, err_tamp = _run_hub("profile", "show", "--workspace", str(self.ws))
        self.assertEqual(1, code_tamp)
        self.assertIn("carrier_downgrade_confirmation", err_tamp)

        # 9. session clear cleans up registry
        code_sc, out_sc, err_sc = _run_hub(
            "session", "clear", "--workspace", str(self.ws)
        )
        self.assertEqual(0, code_sc, err_sc)
        self.assertTrue(json.loads(out_sc)["cleared"])

    def test_sequential_dispatch_pacing_plan_and_session_pace(self) -> None:
        manifest = self.ws / "pacing_tasks.json"
        manifest.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "T1",
                            "title": "Module A",
                            "status": "ready",
                            "write": ["src/a/**"],
                        },
                        {
                            "id": "T2",
                            "title": "Module B",
                            "status": "ready",
                            "write": ["src/b/**"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        _git(self.ws, "add", "pacing_tasks.json")
        _git(self.ws, "commit", "-m", "add pacing manifest")

        # 1. Plan JSON & Markdown surface sequential 1.0-2.0s randomized dispatch_pacing contract
        code_p, out_p, err_p = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(manifest)
        )
        self.assertEqual(0, code_p, err_p)
        plan_j = json.loads(out_p)
        pacing = plan_j["dispatch_pacing"]
        self.assertEqual("sequential_staggered", pacing["mode"])
        self.assertEqual(1.0, pacing["min_interval_seconds"])
        self.assertEqual(2.0, pacing["max_interval_seconds"])
        self.assertTrue(pacing["randomized"])
        self.assertEqual(["top_level_session"], pacing["applies_to_carriers"])
        self.assertIn("session pace", pacing["pace_command"])
        self.assertIn("session pace", plan_j["confirmation_note"])

        code_md, out_md, err_md = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--format",
            "md",
        )
        self.assertEqual(0, code_md, err_md)
        self.assertIn("Dispatch Pacing", out_md)
        self.assertIn("1.0–2.0s", out_md)

        # 2. First dispatch (no prior top-level session) does not sleep unnecessarily
        code_p0, out_p0, err_p0 = _run_hub(
            "session", "pace", "--workspace", str(self.ws)
        )
        self.assertEqual(0, code_p0, err_p0)
        p0 = json.loads(out_p0)
        self.assertEqual("first_dispatch_no_prior_session", p0["reason"])
        self.assertEqual(0.0, p0["slept_seconds"])
        self.assertEqual(0.0, p0["required_wait_seconds"])
        self.assertIsNone(p0["last_dispatch_timestamp"])
        self.assertGreaterEqual(p0["target_interval_seconds"], 1.0)
        self.assertLessEqual(p0["target_interval_seconds"], 2.0)

        # Confirm worker profile
        code_prof, _, err_prof = _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--carrier",
            "top_level_session",
            "--model",
            "harness-pro",
            "--thinking-depth",
            "high",
            "--confirmation",
            "确认独立主对话逐个派发",
        )
        self.assertEqual(0, code_prof, err_prof)

        # 3. Binding a manual_window session does not trigger top-level programmatic dispatch pacing
        code_mw, out_mw, err_mw = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T_MANUAL",
            "--worker-session-id",
            "manual-win-1",
            "--carrier",
            "manual_window",
        )
        self.assertEqual(0, code_mw, err_mw)
        self.assertIsNotNone(json.loads(out_mw)["binding"]["bound_timestamp"])
        code_pmw, out_pmw, err_pmw = _run_hub(
            "session", "pace", "--workspace", str(self.ws), "--dry-run"
        )
        self.assertEqual(0, code_pmw, err_pmw)
        self.assertEqual("first_dispatch_no_prior_session", json.loads(out_pmw)["reason"])

        # 4. Binding a top_level_session records bound_timestamp & activates staggered pacing
        code_b1, out_b1, err_b1 = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-pace-1",
            "--require-worker-profile",
        )
        self.assertEqual(0, code_b1, err_b1)
        b1_ts = json.loads(out_b1)["binding"]["bound_timestamp"]
        self.assertIsInstance(b1_ts, float)

        # Dry-run immediately after binding reports required wait inside [1.0, 2.0] without sleeping
        code_dry, out_dry, err_dry = _run_hub(
            "session", "pace", "--workspace", str(self.ws), "--dry-run"
        )
        self.assertEqual(0, code_dry, err_dry)
        dry_j = json.loads(out_dry)
        self.assertEqual("dry_run", dry_j["action"])
        self.assertEqual("staggered_from_last_dispatch", dry_j["reason"])
        self.assertEqual(0.0, dry_j["slept_seconds"])
        self.assertGreater(dry_j["required_wait_seconds"], 0.0)
        self.assertAlmostEqual(b1_ts, dry_j["last_dispatch_timestamp"], places=3)

        # Multiple dry-run samples across [1.0, 2.0] are randomized (not constant)
        samples = set()
        for _ in range(8):
            c_s, o_s, e_s = _run_hub(
                "session", "pace", "--workspace", str(self.ws), "--dry-run"
            )
            self.assertEqual(0, c_s, e_s)
            val = json.loads(o_s)["target_interval_seconds"]
            self.assertGreaterEqual(val, 1.0)
            self.assertLessEqual(val, 2.0)
            samples.add(val)
        self.assertGreater(len(samples), 1, f"Expected randomized intervals, got {samples}")

        # 5. Real short sleep with custom bounds waits at least the reported slept_seconds
        #    and idempotent metadata re-bind does not overwrite bound_timestamp
        time.sleep(0.05)
        code_upd, out_upd, err_upd = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-pace-1",
            "--notes",
            "metadata update only",
        )
        self.assertEqual(0, code_upd, err_upd)
        upd_j = json.loads(out_upd)
        self.assertEqual("updated", upd_j["action"])
        self.assertEqual(b1_ts, upd_j["binding"]["bound_timestamp"])

        # Re-bind with --replace advances last_dispatch_timestamp
        code_rep, out_rep, err_rep = _run_hub(
            "session",
            "bind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--worker-session-id",
            "conv-pace-2",
            "--replace",
        )
        self.assertEqual(0, code_rep, err_rep)
        rep_ts = json.loads(out_rep)["binding"]["bound_timestamp"]
        self.assertGreater(rep_ts, b1_ts)

        # Retiring or purging the binding preserves last_dispatch_timestamp on the session doc
        code_ret, _, err_ret = _run_hub(
            "session",
            "unbind",
            "--workspace",
            str(self.ws),
            "--task-id",
            "T1",
            "--purge",
        )
        self.assertEqual(0, code_ret, err_ret)

        t0 = time.monotonic()
        code_wait, out_wait, err_wait = _run_hub(
            "session",
            "pace",
            "--workspace",
            str(self.ws),
            "--min-seconds",
            "0.25",
            "--max-seconds",
            "0.35",
        )
        wall_elapsed = time.monotonic() - t0
        self.assertEqual(0, code_wait, err_wait)
        wait_j = json.loads(out_wait)
        self.assertEqual("paced", wait_j["action"])
        self.assertAlmostEqual(rep_ts, wait_j["last_dispatch_timestamp"], places=3)
        self.assertGreaterEqual(wait_j["target_interval_seconds"], 0.25)
        self.assertLessEqual(wait_j["target_interval_seconds"], 0.35)
        if wait_j["slept_seconds"] > 0:
            self.assertEqual("staggered_from_last_dispatch", wait_j["reason"])
            self.assertGreaterEqual(wall_elapsed + 0.02, wait_j["slept_seconds"])

        # Once interval already elapsed, subsequent pace sleeps 0s unless --force
        code_el, out_el, err_el = _run_hub(
            "session",
            "pace",
            "--workspace",
            str(self.ws),
            "--min-seconds",
            "0.01",
            "--max-seconds",
            "0.02",
        )
        self.assertEqual(0, code_el, err_el)
        el_j = json.loads(out_el)
        self.assertEqual("interval_already_elapsed", el_j["reason"])
        self.assertEqual(0.0, el_j["slept_seconds"])

        t1 = time.monotonic()
        code_f, out_f, err_f = _run_hub(
            "session",
            "pace",
            "--workspace",
            str(self.ws),
            "--min-seconds",
            "0.06",
            "--max-seconds",
            "0.12",
            "--force",
        )
        force_elapsed = time.monotonic() - t1
        self.assertEqual(0, code_f, err_f)
        f_j = json.loads(out_f)
        self.assertEqual("forced_stagger_interval", f_j["reason"])
        self.assertTrue(f_j["forced"])
        self.assertGreaterEqual(f_j["slept_seconds"], 0.06)
        self.assertLessEqual(f_j["slept_seconds"], 0.12)
        self.assertGreaterEqual(force_elapsed + 0.02, f_j["slept_seconds"])

        # 6. Invalid bounds fail closed with usage error (exit 2)
        for bad_args in (
            ("--min-seconds", "-0.5", "--max-seconds", "1.0"),
            ("--min-seconds", "2.5", "--max-seconds", "1.0"),
            ("--min-seconds", "nan", "--max-seconds", "2.0"),
            ("--min-seconds", "1.0", "--max-seconds", "inf"),
        ):
            code_bad, _, err_bad = _run_hub(
                "session", "pace", "--workspace", str(self.ws), *bad_args
            )
            self.assertEqual(2, code_bad, f"{bad_args}: {err_bad}")


class LiveAppendAndMidFlightSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Path(tempfile.mkdtemp(prefix="hub_append_")).resolve()
        _git(self.ws, "init", "-b", "main")
        (self.ws / ".gitignore").write_text("/out/\n", encoding="utf-8")
        (self.ws / "README.md").write_text("# Live Append Repo\n", encoding="utf-8")
        _git(self.ws, "add", ".")
        _git(self.ws, "commit", "-m", "seed")

    def tearDown(self) -> None:
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_four_round_live_append_streaming_and_differential_sync_actions(
        self,
    ) -> None:
        manifest = self.ws / "out" / "live_queue.json"
        _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--model",
            "inherit_host",
            "--thinking-depth",
            "high",
            "--confirmation",
            "确认沿用当前宿主模型并采用高思考深度",
        )

        # Round 1: Create new manifest with 4 items omitting 'id' -> auto-generates T001..T004
        round1 = self.ws / "out" / "r1.json"
        round1.parent.mkdir(parents=True, exist_ok=True)
        round1.write_text(
            json.dumps(
                [
                    {"title": "Restore startup splash view", "write": ["ui/splash/**"]},
                    {"title": "Restore toolbox layout", "write": ["ui/toolbox/**"]},
                    {
                        "title": "Inspect persisted startup error logs",
                        "kind": "investigation",
                        "write": [],
                    },
                    {
                        "title": "Fix flow create button action",
                        "deps": ["T003"],
                        "write": ["ui/flow_create/**"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        code_r1, out_r1, err_r1 = _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--from-json",
            str(round1),
            "--origin-round",
            "round-1",
            "--replan",
            "--require-worker-profile",
        )
        self.assertEqual(0, code_r1, err_r1)
        res_r1 = json.loads(out_r1)
        self.assertEqual(["T001", "T002", "T003", "T004"], res_r1["appended_ids"])
        self.assertEqual(
            ["T001", "T002", "T003"],
            res_r1["plan"]["live_sync"]["dispatch_now_task_ids"],
        )
        self.assertEqual(["T004"], res_r1["plan"]["live_sync"]["wait_wave_task_ids"])

        # Dispatch Wave 1 -> mark T001, T002, T003 active
        code_act, _, err_act = _run_hub(
            "manifest",
            "update",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--id",
            "T001",
            "--id",
            "T002",
            "--id",
            "T003",
            "--status",
            "active",
        )
        self.assertEqual(0, code_act, err_act)

        # Round 2 (Mid-flight!): Append item #5 (remove obsolete comparison plugin across build + docs)
        # while T001..T003 are still active!
        code_r2, out_r2, err_r2 = _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--title",
            "Remove obsolete comparison plugin from build and docs",
            "--write",
            "build/plugins.cmake",
            "--write",
            "docs/plugins.md",
            "--public-layer-justified",
            "--public-layer-confirmation",
            "授权移除旧对比插件，包括编译链和文档",
            "--origin-round",
            "round-2-auth",
            "--replan",
        )
        self.assertEqual(0, code_r2, err_r2)
        res_r2 = json.loads(out_r2)
        self.assertEqual(["T005"], res_r2["appended_ids"])
        sync_r2 = res_r2["plan"]["live_sync"]
        # T001..T003 stay keep_running; disjoint T005 is immediately hot-dispatchable!
        self.assertEqual(["T001", "T002", "T003"], sync_r2["in_flight_task_ids"])
        self.assertEqual(["T005"], sync_r2["dispatch_now_task_ids"])

        # Round 3 (Mid-flight with restarted user numbering -> auto-IDs continue T006..T009!):
        # - T006 overlaps active T001 (ui/splash/**) -> MUST be held as wait_in_flight!
        # - T007 extracts shared path control (sdk/path_ctrl/**) -> disjoint, hot-dispatchable (until max_parallel cap)!
        # - T008 fixes image source node coordinates (deps: ["T007"]) -> wait_wave!
        # - T009 updates canvas context menu & fit-view -> disjoint!
        round3 = self.ws / "out" / "r3.json"
        round3.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "title": "Refine splash shockwave transition",
                            "write": ["ui/splash/shockwave.py"],
                        },
                        {
                            "title": "Standardize shared path picker control",
                            "write": ["sdk/path_ctrl/**"],
                        },
                        {
                            "title": "Offset newly added image-source coordinates",
                            "deps": ["T007"],
                            "write": ["plugins/image_source/**"],
                        },
                        {
                            "title": "Canvas context menu auto-layout fit & paste state",
                            "write": ["ui/canvas_menu/**"],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        # Cap --max-parallel 4 while 3 tasks (T001..T003) are already active -> only 1 slot can dispatch_now!
        code_r3, out_r3, err_r3 = _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--from-json",
            str(round3),
            "--origin-round",
            "round-3",
            "--replan",
            "--max-parallel",
            "4",
        )
        self.assertEqual(0, code_r3, err_r3)
        res_r3 = json.loads(out_r3)
        self.assertEqual(["T006", "T007", "T008", "T009"], res_r3["appended_ids"])
        sync_r3 = res_r3["plan"]["live_sync"]
        self.assertEqual(["T001", "T002", "T003"], sync_r3["in_flight_task_ids"])
        # Exactly 1 slot (T005) fills remaining capacity (3 active + 1 = 4); T006 (conflicts T001), T007, T009 wait_in_flight!
        self.assertEqual(["T005"], sync_r3["dispatch_now_task_ids"])
        self.assertEqual(
            {"T006", "T007", "T009"}, set(sync_r3["wait_in_flight_task_ids"])
        )
        self.assertEqual(["T004", "T008"], sync_r3["wait_wave_task_ids"])

        # Complete T001, T002, T003 -> T004 (unblocked by T003) and T006 (no longer conflicting with T001) promote to dispatch_now!
        code_done1, out_done1, err_done1 = _run_hub(
            "manifest",
            "update",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--id",
            "T001",
            "--id",
            "T002",
            "--id",
            "T003",
            "--status",
            "done",
            "--replan",
        )
        self.assertEqual(0, code_done1, err_done1)
        sync_after = json.loads(out_done1)["plan"]["live_sync"]
        self.assertEqual(["T001", "T002", "T003"], sync_after["completed_task_ids"])
        self.assertEqual([], sync_after["in_flight_task_ids"])
        self.assertEqual(
            {"T005", "T006", "T007", "T009", "T004"},
            set(sync_after["dispatch_now_task_ids"]),
        )
        self.assertEqual(["T008"], sync_after["wait_wave_task_ids"])

        # Markdown plan renders Live Sync Status cleanly
        code_md, out_md, err_md = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(manifest),
            "--format",
            "md",
        )
        self.assertEqual(0, code_md, err_md)
        self.assertIn("## Live Sync Status", out_md)
        self.assertIn("worker=inherit_host@high", out_md)

    def test_manifest_append_update_atomic_error_guards_list_wrapper_and_in_flight_warnings(
        self,
    ) -> None:
        # Bare JSON list wrapper is preserved across append & update
        list_manifest = self.ws / "bare_list.json"
        list_manifest.write_text(
            '[{"id": "A01", "title": "First", "write": ["a/**"]}]\n',
            encoding="utf-8",
        )
        code_ap, out_ap, err_ap = _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(list_manifest),
            "--task",
            '{"title": "Second", "write": ["b/**"]}',
        )
        self.assertEqual(0, code_ap, err_ap)
        self.assertEqual(["A02"], json.loads(out_ap)["appended_ids"])
        raw_after = json.loads(list_manifest.read_text(encoding="utf-8"))
        self.assertIsInstance(raw_after, list)
        self.assertEqual(["A01", "A02"], [x["id"] for x in raw_after])

        # Atomic fail-closed checks: cycle, duplicate ID, bad glob, empty append, missing update ID, multi-ID title
        before_bytes = list_manifest.read_bytes()
        for bad_cmd, expected_code in (
            (
                [
                    "manifest",
                    "append",
                    "--workspace",
                    str(self.ws),
                    "--manifest",
                    str(list_manifest),
                ],
                2,
            ),
            (
                [
                    "manifest",
                    "append",
                    "--workspace",
                    str(self.ws),
                    "--manifest",
                    str(list_manifest),
                    "--id",
                    "A01",
                    "--title",
                    "Dup",
                ],
                2,
            ),
            (
                [
                    "manifest",
                    "append",
                    "--workspace",
                    str(self.ws),
                    "--manifest",
                    str(list_manifest),
                    "--title",
                    "Escape",
                    "--write",
                    "../outside/**",
                ],
                2,
            ),
            (
                [
                    "manifest",
                    "append",
                    "--workspace",
                    str(self.ws),
                    "--manifest",
                    str(list_manifest),
                    "--task",
                    '{"id": "C1", "deps": ["C2"], "write": ["c1/**"]}',
                    "--task",
                    '{"id": "C2", "deps": ["C1"], "write": ["c2/**"]}',
                ],
                1,
            ),
            (
                [
                    "manifest",
                    "update",
                    "--workspace",
                    str(self.ws),
                    "--manifest",
                    str(list_manifest),
                    "--id",
                    "NONEXISTENT",
                    "--status",
                    "done",
                ],
                1,
            ),
            (
                [
                    "manifest",
                    "update",
                    "--workspace",
                    str(self.ws),
                    "--manifest",
                    str(list_manifest),
                    "--id",
                    "A01",
                    "--id",
                    "A02",
                    "--title",
                    "Ambiguous",
                ],
                2,
            ),
        ):
            rc, _, _ = _run_hub(*bad_cmd)
            self.assertEqual(expected_code, rc, f"Unexpected exit code for {bad_cmd}")
        self.assertEqual(
            before_bytes,
            list_manifest.read_bytes(),
            "Failed mutations must never alter manifest on disk",
        )

        # Out-of-wave in_flight task warning & conflict protection against Wave 1 hot-dispatch!
        # Mark A02 active AND make A02 depend on unstarted A01 while A03 overlaps A02 (b/**)!
        _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(list_manifest),
            "--id",
            "A03",
            "--title",
            "Overlaps A02",
            "--write",
            "b/sub.py",
        )
        _run_hub(
            "manifest",
            "update",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(list_manifest),
            "--id",
            "A02",
            "--status",
            "active",
            "--add-dep",
            "A01",
        )
        code_warn, out_warn, err_warn = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(list_manifest)
        )
        self.assertEqual(0, code_warn, err_warn)
        ls_warn = json.loads(out_warn)["live_sync"]
        self.assertTrue(
            any("A02" in w and "dag_wave=2" in w for w in ls_warn["in_flight_warnings"])
        )
        # A03 overlaps out-of-wave active A02 -> MUST NOT be dispatch_now!
        self.assertEqual(["A01"], ls_warn["dispatch_now_task_ids"])
        self.assertIn("A03", ls_warn["wait_in_flight_task_ids"])

    def test_dlm_mid_flight_live_append_hot_join_interleaved_reorder_and_closed_epic_resume(
        self,
    ) -> None:
        # Bootstrap DLM workspace
        (self.ws / "dlm.config.json").write_text(
            json.dumps(
                {
                    "knowledge_dir": "docs-llm",
                    "tasks_dir": "docs-llm/Tasks",
                    "cache_dir": "out",
                    "locale": "zh-CN",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (self.ws / "docs-llm").mkdir(parents=True, exist_ok=True)
        for mod in ("mod_a", "mod_b", "mod_c", "mod_d"):
            (self.ws / mod).mkdir(parents=True, exist_ok=True)
            (self.ws / mod / "app.py").write_text("v = 1\n", encoding="utf-8")
        _git(self.ws, "add", ".")
        _git(self.ws, "commit", "-m", "init dlm modules")

        _run_dlm(
            self.ws,
            "epic",
            "create",
            "远端流式追加调度验证",
            "--slug",
            "live_append_epic",
            "--outcome",
            "并行推进期间支持随时追加并统一收口",
            "--acceptance",
            "全部模块落盘并通过收口校验",
            "--write",
            "mod_a/**",
            "--write",
            "mod_b/**",
            "--write",
            "mod_c/**",
            "--principle",
            "保持核心调度中枢职责，不干扰在途无冲突槽位",
            "--confirmation",
            "确认创建流式追加调度Epic",
        )
        for title, glob in (
            ("模块A主界面修复", "mod_a/**"),
            ("模块A动效细化", "mod_a/**"),
            ("模块B状态栏耗时", "mod_b/**"),
        ):
            _run_dlm(
                self.ws,
                "task",
                "create",
                "E001",
                title,
                "--depth",
                "Medium",
                "--depth-reason",
                "常规改动",
                "--oblige",
                f"{title}达标",
                "--derives",
                "O1",
                "--write",
                glob,
            )

        # Start Wave 1.1: S001 (mod_a) and S003 (mod_b) concurrently; S002 (mod_a) waits unstarted!
        _run_dlm(self.ws, "task", "start", "E001", "S001", "--json")
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S003",
            "--allow-parallel",
            "Hub Wave 1.1 disjoint mod_b vs mod_a",
            "--allow-out-of-order",
            "Hub Wave 1.1 zero dependency on S002",
            "--json",
        )
        (self.ws / "mod_a" / "app.py").write_text("v = 2\n", encoding="utf-8")
        (self.ws / "mod_b" / "app.py").write_text("v = 2\n", encoding="utf-8")

        # Mid-flight Live Append: user grants mod_d/** boundary + appends disjoint S004 (mod_c/**) AND S005 (--before S002)!
        _run_dlm(
            self.ws,
            "decide",
            "E001",
            "--source",
            "user",
            "--kind",
            "scope",
            "--quote",
            "授权扩展mod_d并追加mod_c与S002前置探针任务",
            "--summary",
            "运行中追加新任务与边界授权",
        )
        _run_dlm(
            self.ws,
            "epic",
            "boundary",
            "E001",
            "--add-write",
            "mod_d/**",
            "--decision",
            "D2",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "中途追加模块C独立任务",
            "--depth",
            "Lite",
            "--depth-reason",
            "独立热加入",
            "--oblige",
            "模块C热加入完成",
            "--origin",
            "D2",
            "--write",
            "mod_c/**",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "中途追加S002前置检查",
            "--depth",
            "Lite",
            "--depth-reason",
            "先检查再改S002",
            "--oblige",
            "S002前置检查完成",
            "--origin",
            "D2",
            "--before",
            "S002",
            "--write",
            "mod_a/**",
        )

        # Replan mid-flight: S001 & S003 stay keep_running; disjoint mod_c task (now S005) is dispatch_now!
        code_mid, out_mid, err_mid = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(0, code_mid, err_mid)
        plan_mid = json.loads(out_mid)
        ls_mid = plan_mid["live_sync"]
        self.assertEqual(["E001/S001", "E001/S003"], ls_mid["in_flight_task_ids"])
        self.assertEqual(["E001/S005"], ls_mid["dispatch_now_task_ids"])
        self.assertIn("E001/S002", ls_mid["wait_in_flight_task_ids"])

        # Hot-start S005 alongside in-flight S001 & S003 using emitted dlm_start_flags!
        w11_slots = {s["id"]: s for s in plan_mid["waves"][0]["slots"]}
        self.assertIn("--allow-parallel", w11_slots["E001/S005"]["dlm_start_flags"])
        self.assertIn("--allow-out-of-order", w11_slots["E001/S005"]["dlm_start_flags"])
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S005",
            "--allow-parallel",
            "Hot-joined Wave 1.1 disjoint mod_c",
            "--allow-out-of-order",
            "Zero dependency on S002/S004",
            "--json",
        )
        (self.ws / "mod_c" / "app.py").write_text("v = 2\n", encoding="utf-8")

        # Refresh plan -> sibling_foreign_globs on S001 now automatically includes BOTH mod_b/** AND mod_c/**!
        _, out_ref, _ = _run_hub("plan", "--workspace", str(self.ws), "--epic", "E001")
        ref_slots = {s["id"]: s for s in json.loads(out_ref)["waves"][0]["slots"]}
        self.assertEqual(
            ["mod_b/**", "mod_c/**"], ref_slots["E001/S001"]["sibling_foreign_globs"]
        )

        # Close all three concurrent Wave 1.1 peers cleanly using refreshed sibling_foreign_globs!
        for sid, oid, fglobs in (
            ("S001", "O2", ["mod_b/**", "mod_c/**"]),
            ("S003", "O4", ["mod_a/**", "mod_c/**"]),
            ("S005", "O5", ["mod_a/**", "mod_b/**"]),
        ):
            _run_dlm(
                self.ws,
                "evidence",
                "E001",
                "--task",
                sid,
                "--obligations",
                oid,
                "--scope",
                "full",
                "--locator",
                f"note:{sid} verified",
            )
            ff = [arg for g in fglobs for arg in ("--foreign", g)]
            _run_dlm(self.ws, "checkpoint", "E001", sid, "--verdict", "aligned", *ff)
            _run_dlm(
                self.ws,
                "close",
                "E001",
                sid,
                *ff,
                "--line",
                "P1=中枢统一收口",
                "--line",
                f"{oid}=验真通过",
            )

        # Complete remaining S002 -> S004 (honoring K4 auto_preserved_obligations on mod_a/**) and close E001,
        # then verify closed-Epic reactivation + follow-up append!
        for sid, oid, preserved in (
            ("S002", "O6", ["O2"]),
            ("S004", "O3", ["O2", "O6"]),
        ):
            _run_dlm(self.ws, "task", "start", "E001", sid, "--json")
            (self.ws / "mod_a" / "app.py").write_text(
                f"v = '{sid}'\n", encoding="utf-8"
            )
            _run_dlm(
                self.ws,
                "evidence",
                "E001",
                "--task",
                sid,
                "--obligations",
                oid,
                "--scope",
                "full",
                "--locator",
                f"note:{sid} ok",
            )
            _run_dlm(self.ws, "checkpoint", "E001", sid, "--verdict", "aligned")
            pres_lines = [
                arg for pid in preserved for arg in ("--line", f"{pid}=防退化复核通过")
            ]
            _run_dlm(
                self.ws,
                "close",
                "E001",
                sid,
                "--line",
                "P1=顺序收敛",
                "--line",
                f"{oid}=本项实现与回归验证通过",
                *pres_lines,
            )
        _run_dlm(
            self.ws,
            "evidence",
            "E001",
            "--obligations",
            "O1",
            "--scope",
            "full",
            "--locator",
            "note:epic acceptance verified",
        )
        _run_dlm(self.ws, "epic", "close", "E001")

        # Now simulate user appending a follow-up batch to already-closed E001: reactivate -> append S006 -> plan!
        _run_dlm(
            self.ws, "epic", "status", "E001", "--set", "active", "--note", "追加新批次"
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "收口后再追加模块D任务",
            "--depth",
            "Lite",
            "--depth-reason",
            "追加收尾",
            "--oblige",
            "模块D完成",
            "--origin",
            "D2",
            "--write",
            "mod_d/**",
        )
        code_res, out_res, err_res = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(0, code_res, err_res)
        ls_res = json.loads(out_res)["live_sync"]
        self.assertEqual(5, len(ls_res["completed_task_ids"]))
        self.assertEqual(["E001/S006"], ls_res["dispatch_now_task_ids"])

    def test_read_only_investigation_parallelism_explicit_block_rename_and_hybrid_aggressive_replan(
        self,
    ) -> None:
        # Bootstrap DLM workspace + nested submodule sub_a
        (self.ws / "dlm.config.json").write_text(
            json.dumps(
                {
                    "knowledge_dir": "docs-llm",
                    "tasks_dir": "docs-llm/Tasks",
                    "cache_dir": "out",
                    "locale": "zh-CN",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (self.ws / "docs-llm").mkdir(parents=True, exist_ok=True)
        for mod in ("mod_a", "mod_b", "mod_c", "sub_a"):
            (self.ws / mod).mkdir(parents=True, exist_ok=True)
            (self.ws / mod / "app.py").write_text("v = 1\n", encoding="utf-8")
        _git(self.ws / "sub_a", "init", "-b", "main")
        _git(self.ws / "sub_a", "add", ".")
        _git(self.ws / "sub_a", "commit", "-m", "seed sub_a")
        _git(self.ws, "add", ".")
        _git(self.ws, "commit", "-m", "seed hybrid workspace")

        _run_hub(
            "profile",
            "set",
            "--workspace",
            str(self.ws),
            "--model",
            "default-worker",
            "--thinking-depth",
            "medium",
            "--tier",
            "investigation=diag-worker@fast",
            "--confirmation",
            "确认使用默认与探针分层模型",
        )

        # 1. Explicit `dlm task block` status survives live-append auto-reorder ID shifts (S002 -> S003)!
        _run_dlm(
            self.ws,
            "epic",
            "create",
            "混合追加与隔离复验",
            "--slug",
            "hybrid_live",
            "--outcome",
            "探针无锁并行、显式阻塞保真与混合激进重排",
            "--acceptance",
            "全部断言通过",
            "--write",
            "mod_a/**",
            "--write",
            "mod_b/**",
            "--write",
            "mod_c/**",
            "--principle",
            "严守核心调度中枢与边界契约",
            "--confirmation",
            "确认创建混合追加Epic",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "模块A主实现",
            "--depth",
            "Medium",
            "--depth-reason",
            "常规实现",
            "--oblige",
            "模块A完成",
            "--derives",
            "O1",
            "--write",
            "mod_a/**",
        )
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "待用户拍板阻塞任务",
            "--depth",
            "Medium",
            "--depth-reason",
            "待确认布局位置",
            "--oblige",
            "布局落定",
            "--derives",
            "O1",
            "--write",
            "mod_b/**",
        )
        _run_dlm(self.ws, "task", "start", "E001", "S001", "--json")
        _run_dlm(
            self.ws,
            "task",
            "block",
            "E001",
            "S002",
            "--on",
            "等待用户确认页码切换承载区域方案",
        )
        # Insert PrepTask --before S002 -> PrepTask becomes S002, parked task shifts to S003!
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "前置独立模块C修复",
            "--depth",
            "Lite",
            "--depth-reason",
            "独立前置",
            "--oblige",
            "C修复完成",
            "--derives",
            "O1",
            "--before",
            "S002",
            "--write",
            "mod_c/**",
        )
        # Also append a DLM read-only investigation subtask (write=[]) -> becomes S004!
        _run_dlm(
            self.ws,
            "task",
            "create",
            "E001",
            "排查启动报错落盘日志与核心停机支持",
            "--kind",
            "investigation",
            "--depth",
            "Lite",
            "--depth-reason",
            "只读探针",
            "--question",
            "日志落盘路径与核心运行中停机接口是否存在",
            "--stop",
            "确认真实路径与接口签名",
        )

        # Verify read-only DLM investigation S004 has read_only=True, matches --tier investigation,
        # and hot-dispatches in parallel alongside S002 while S001 is keep_running!
        code_p1, out_p1, err_p1 = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(0, code_p1, err_p1)
        plan_p1 = json.loads(out_p1)
        t_by_id = {t["id"]: t for t in plan_p1["tasks"]}
        self.assertTrue(t_by_id["E001/S004"]["read_only"])
        self.assertFalse(t_by_id["E001/S004"]["unbounded_write_scope"])
        self.assertEqual(
            "investigation",
            t_by_id["E001/S004"]["effective_worker"]["matched_tier"],
        )
        self.assertEqual(
            {"E001/S002", "E001/S004"},
            set(plan_p1["live_sync"]["dispatch_now_task_ids"]),
        )
        self.assertEqual(
            ["E001/S003"], plan_p1["live_sync"]["pre_start_blocked_task_ids"]
        )
        _, md_p1, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001", "--format", "md"
        )
        self.assertIn("_read-only_", md_p1)

        # Finish S002 -> shifted S003 MUST STILL remain in pre_start_blocked_task_ids!
        _run_dlm(
            self.ws,
            "task",
            "start",
            "E001",
            "S002",
            "--allow-parallel",
            "disjoint mod_c",
            "--json",
        )
        _run_dlm(
            self.ws,
            "evidence",
            "E001",
            "--task",
            "S002",
            "--obligations",
            "O4",
            "--scope",
            "full",
            "--locator",
            "note:S002 ok",
        )
        _run_dlm(self.ws, "checkpoint", "E001", "S002", "--verdict", "aligned")
        _run_dlm(
            self.ws,
            "close",
            "E001",
            "S002",
            "--line",
            "P1=边界清晰合规",
            "--line",
            "O4=C修复验证通过",
        )
        _, out_after_s2, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--epic", "E001"
        )
        self.assertEqual(
            ["E001/S003"],
            json.loads(out_after_s2)["live_sync"]["pre_start_blocked_task_ids"],
        )

        # 2. Hybrid mode (--epic E001 --manifest) + aggressive replan:
        # - Manifest task T001 overlaps active E001/S001 (mod_a/**);
        # - Manifest task T002 depends on DLM E001/S004 and done E001/S002!
        hybrid_man = self.ws / "out" / "hybrid_tasks.json"
        code_ha, out_ha, err_ha = _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(hybrid_man),
            "--task",
            json.dumps(
                {"title": "Overlaps active E001/S001", "write": ["mod_a/sub.py"]}
            ),
            "--task",
            json.dumps(
                {
                    "title": "Consumes DLM probe E001/S004",
                    "deps": ["E001/S004", "E001/S002"],
                    "write": ["mod_c/next.py"],
                }
            ),
            "--replan",
            "--strategy",
            "aggressive",
            "--epic",
            "E001",
        )
        self.assertEqual(0, code_ha, err_ha)
        hyb_plan1 = json.loads(out_ha)["plan"]
        self.assertEqual("hybrid", hyb_plan1["mode"])
        # Because E001/S001 is active in the SHARED worktree (no worktree created yet!), overlapping T001
        # MUST wait_in_flight with an explicit warning rather than racing on uncommitted primary files;
        # T002 cleanly resolves E001/S004 as Wave 2 wait_wave (NOT missing prerequisite!).
        self.assertIn("T001", hyb_plan1["live_sync"]["wait_in_flight_task_ids"])
        self.assertIn("T002", hyb_plan1["live_sync"]["wait_wave_task_ids"])
        self.assertTrue(
            any(
                "E001/S001 has no isolated worktree slot" in w
                for w in hyb_plan1["live_sync"]["in_flight_warnings"]
            )
        )

        # Provision isolated worktree slot E001_S001 -> T001 now promotes to dispatch_now in aggressive mode,
        # and --max-parallel 2 caps additional slots cleanly!
        _git(self.ws, "add", "docs-llm")
        _git(self.ws, "commit", "-m", "commit ledger state")
        code_wt, _, err_wt = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "hyb_agg",
            "--slot",
            "E001_S001",
        )
        self.assertEqual(0, code_wt, err_wt)
        _, out_hyb_iso, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--epic",
            "E001",
            "--manifest",
            str(hybrid_man),
            "--strategy",
            "aggressive",
        )
        ls_iso = json.loads(out_hyb_iso)["live_sync"]
        self.assertIn("T001", ls_iso["dispatch_now_task_ids"])
        self.assertIn("E001/S004", ls_iso["dispatch_now_task_ids"])

        _, out_hyb_cap, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--epic",
            "E001",
            "--manifest",
            str(hybrid_man),
            "--strategy",
            "aggressive",
            "--max-parallel",
            "2",
        )
        ls_cap = json.loads(out_hyb_cap)["live_sync"]
        self.assertEqual(1, len(ls_cap["dispatch_now_task_ids"]))
        self.assertEqual(1, len(ls_cap["wait_in_flight_task_ids"]))
        _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "hyb_agg",
            "--delete-branches",
        )

    def test_subwave_non_starvation_active_foreign_globs_and_manifest_flag_guards(
        self,
    ) -> None:
        (self.ws / "sub_a").mkdir(parents=True, exist_ok=True)
        (self.ws / "sub_a" / "f.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.ws / "sub_a", "init", "-b", "main")
        _git(self.ws / "sub_a", "add", ".")
        _git(self.ws / "sub_a", "commit", "-m", "sub_a")

        # 1. Sub-wave non-starvation: T3 conflicts with in-flight T2 on b/**, so conflict-free T4 (c/**)
        # MUST get dispatch_now instead of being starved behind T3!
        m_starve = self.ws / "out" / "starve.json"
        m_starve.parent.mkdir(parents=True, exist_ok=True)
        m_starve.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "T1", "write": ["a/**"], "status": "active"},
                        {"id": "T2", "write": ["a/**", "b/**"], "status": "active"},
                        {"id": "T3", "write": ["b/**", "c/**"], "status": "ready"},
                        {"id": "T4", "write": ["c/**"], "status": "ready"},
                    ]
                }
            ),
            encoding="utf-8-sig",  # UTF-8 BOM manifest support
        )
        _, out_st, err_st = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(m_starve)
        )
        self.assertEqual("", err_st)
        ls_st = json.loads(out_st)["live_sync"]
        self.assertEqual(["T4"], ls_st["dispatch_now_task_ids"])
        self.assertEqual(["T3"], ls_st["wait_in_flight_task_ids"])

        # 2. Lowering --max-parallel below active count keeps all active tasks' sibling_foreign_globs intact
        m_act = self.ws / "out" / "three_active.json"
        m_act.write_text(
            json.dumps(
                [
                    {"id": "T1", "write": ["a/**"], "status": "active"},
                    {"id": "T2", "write": ["b/**"], "status": "active"},
                    {"id": "T3", "write": ["c/**"], "status": "active"},
                ]
            ),
            encoding="utf-8",
        )
        _, out_act, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_act),
            "--max-parallel",
            "2",
        )
        s_fglobs = {
            s["id"]: s["sibling_foreign_globs"]
            for s in json.loads(out_act)["waves"][0]["slots"]
        }
        self.assertEqual(
            {
                "T1": ["b/**", "c/**"],
                "T2": ["a/**", "c/**"],
                "T3": ["a/**", "b/**"],
            },
            s_fglobs,
        )

        # 3. Auto-ID skips explicit ID in same batch; repo-qualified --remove-write + --add-write normalizes cleanly
        m_mix = self.ws / "out" / "mix.json"
        m_mix.write_text(
            json.dumps(
                [
                    {
                        "id": "T001",
                        "repo": "sub_a",
                        "write": ["./src/**", "docs/**"],
                    }
                ]
            ),
            encoding="utf-8-sig",
        )
        code_mx, out_mx, err_mx = _run_hub(
            "manifest",
            "append",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_mix),
            "--task",
            '{"title": "AutoAssigned", "write": ["x/**"]}',
            "--task",
            '{"id": "T002", "title": "ExplicitClaimed", "write": ["y/**"]}',
        )
        self.assertEqual(0, code_mx, err_mx)
        self.assertEqual(["T003", "T002"], json.loads(out_mx)["appended_ids"])

        code_up, out_up, err_up = _run_hub(
            "manifest",
            "update",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_mix),
            "--id",
            "T001",
            "--remove-write",
            "sub_a/src/**",
            "--add-write",
            "tests/**",
            "--replan",
        )
        self.assertEqual(0, code_up, err_up)
        t001_after = next(
            t for t in json.loads(out_up)["plan"]["tasks"] if t["id"] == "T001"
        )
        self.assertEqual(["sub_a/docs/**", "sub_a/tests/**"], t001_after["write_globs"])

        # 4. Fail-closed validation on terminal status="../escape/**", read_only+write, and contradictory update flags
        for bad_args in (
            [
                "manifest",
                "append",
                "--workspace",
                str(self.ws),
                "--manifest",
                str(m_mix),
                "--title",
                "DoneEscape",
                "--status",
                "done",
                "--write",
                "../escape/**",
            ],
            [
                "manifest",
                "append",
                "--workspace",
                str(self.ws),
                "--manifest",
                str(m_mix),
                "--title",
                "ReadOnlyWithWrite",
                "--read-only",
                "--write",
                "a/**",
            ],
            [
                "manifest",
                "update",
                "--workspace",
                str(self.ws),
                "--manifest",
                str(m_mix),
                "--id",
                "T001",
                "--clear-blocked",
                "--status",
                "blocked",
            ],
            [
                "manifest",
                "update",
                "--workspace",
                str(self.ws),
                "--manifest",
                str(m_mix),
                "--id",
                "T001",
                "--clear-blocked",
                "--blocked-reason",
                "contradiction",
            ],
            [
                "manifest",
                "append",
                "--workspace",
                str(self.ws),
                "--manifest",
                str(m_mix),
                "--task",
                '{"title": "BatchOnly", "write": ["z/**"]}',
                "--status",
                "active",
            ],
        ):
            rc, _, _ = _run_hub(*bad_args)
            self.assertEqual(2, rc, f"Expected exit 2 for {bad_args}")

    def test_cross_wave_in_flight_isolation_blocked_active_retention_wait_subwave_and_submodule_slot_guard(
        self,
    ) -> None:
        # Seed nested git submodule sub_mod
        sub_mod = self.ws / "sub_mod"
        sub_mod.mkdir(parents=True, exist_ok=True)
        (sub_mod / "lib.py").write_text("v = 1\n", encoding="utf-8")
        _git(sub_mod, "init", "-b", "main")
        _git(sub_mod, "add", ".")
        _git(sub_mod, "commit", "-m", "init sub_mod")

        # 1. Aggressive mode: out-of-wave isolated in-flight T1 (dag_wave=2) + overlapping dispatch_now T0 (dag_wave=1)
        #    MUST isolate T0 in parallel_isolated_worktree and surface T1 in overlapping_peers!
        code_wt1, _, err_wt1 = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "cw_agg",
            "--slot",
            "T1",
            "--allow-dirty-base",
        )
        self.assertEqual(0, code_wt1, err_wt1)

        m_cw = self.ws / "out" / "cross_wave_agg.json"
        m_cw.parent.mkdir(parents=True, exist_ok=True)
        m_cw.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "T0",
                            "write": ["src/shared.py"],
                            "status": "ready",
                        },
                        {
                            "id": "T1",
                            "write": ["src/shared.py"],
                            "deps": ["T0"],
                            "status": "active",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        code_p_cw, out_p_cw, err_p_cw = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_cw),
            "--strategy",
            "aggressive",
        )
        self.assertEqual(0, code_p_cw, err_p_cw)
        plan_cw = json.loads(out_p_cw)
        self.assertIn("profile set", plan_cw["confirmation_note"])
        self.assertEqual("parallel_isolated_worktree", plan_cw["waves"][0]["mode"])
        self.assertEqual(["T0"], plan_cw["waves"][0]["suggested_merge_order"])
        t0_slot = plan_cw["waves"][0]["slots"][0]
        self.assertEqual("parallel_isolated_worktree", t0_slot["execution_mode"])
        self.assertEqual("medium_code_overlap", t0_slot["overlap_risk"])
        self.assertEqual(["T1"], [p["peer"] for p in t0_slot["overlapping_peers"]])

        # 2. Submodule isolation guard: root worktree (--repo .) does NOT falsely mark nested git repo sub_mod as isolated!
        code_wt_root, _, _ = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "cw_agg",
            "--slot",
            "SUB_ACT",
            "--repo",
            ".",
            "--allow-dirty-base",
        )
        self.assertEqual(0, code_wt_root)
        m_sub = self.ws / "out" / "sub_iso.json"
        m_sub.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "SUB_ACT",
                            "repo": "sub_mod",
                            "write": ["lib.py"],
                            "status": "active",
                        },
                        {
                            "id": "SUB_NEW",
                            "repo": "sub_mod",
                            "write": ["lib.py"],
                            "status": "ready",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        _, out_sub_not_iso, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_sub),
            "--strategy",
            "aggressive",
        )
        ls_sub_not_iso = json.loads(out_sub_not_iso)["live_sync"]
        self.assertIn("SUB_NEW", ls_sub_not_iso["wait_in_flight_task_ids"])

        # Creating a worktree scoped to --repo sub_mod DOES isolate SUB_ACT!
        code_wt_sub, _, err_wt_sub = _run_hub(
            "worktree",
            "create",
            "--workspace",
            str(self.ws),
            "--run-id",
            "cw_agg",
            "--slot",
            "SUB_ACT_REAL",
            "--task-id",
            "SUB_ACT",
            "--repo",
            "sub_mod",
        )
        self.assertEqual(0, code_wt_sub, err_wt_sub)
        _, out_sub_iso, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_sub),
            "--strategy",
            "aggressive",
        )
        self.assertIn(
            "SUB_NEW", json.loads(out_sub_iso)["live_sync"]["dispatch_now_task_ids"]
        )
        _run_hub(
            "worktree",
            "cleanup",
            "--workspace",
            str(self.ws),
            "--run-id",
            "cw_agg",
            "--delete-branches",
        )

        # 3. Active task with mid-flight upstream blocked dep stays keep_running in waves (never duplicated into
        #    pre_start_blocked_task_ids), holds downstream unstarted T_down, and syncs symmetric sibling_foreign_globs!
        m_blk_act = self.ws / "out" / "blk_act.json"
        m_blk_act.write_text(
            json.dumps(
                {
                    "tasks": [
                        {
                            "id": "B0",
                            "write": ["src/x.py"],
                            "status": "blocked",
                            "blocked_reason": "need user auth",
                        },
                        {
                            "id": "T_act",
                            "write": ["src/a.py"],
                            "deps": ["B0"],
                            "status": "active",
                        },
                        {
                            "id": "T_down",
                            "write": ["src/d.py"],
                            "deps": ["T_act"],
                            "status": "ready",
                        },
                        {
                            "id": "T_new",
                            "write": ["src/b.py"],
                            "status": "ready",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        _, out_ba, err_ba = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(m_blk_act)
        )
        self.assertEqual("", err_ba)
        plan_ba = json.loads(out_ba)
        ls_ba = plan_ba["live_sync"]
        self.assertEqual(["T_act"], ls_ba["in_flight_task_ids"])
        self.assertEqual(["B0", "T_down"], ls_ba["pre_start_blocked_task_ids"])
        self.assertTrue(any("T_act" in w for w in ls_ba["in_flight_warnings"]))
        slots_ba = {s["id"]: s for w in plan_ba["waves"] for s in w["slots"]}
        self.assertEqual("parallel_shared_worktree", plan_ba["waves"][0]["mode"])
        self.assertEqual(["src/a.py"], slots_ba["T_new"]["sibling_foreign_globs"])
        self.assertEqual("keep_running", slots_ba["T_act"]["dispatch_action"])
        self.assertEqual(["src/b.py"], slots_ba["T_act"]["sibling_foreign_globs"])

        # 4. wait_subwave vs wait_in_flight: T_sub conflicts ONLY with newly dispatch_now T_hot (not in-flight T_inf)!
        m_subwave = self.ws / "out" / "subwave_exact.json"
        m_subwave.write_text(
            json.dumps(
                {
                    "tasks": [
                        {"id": "T_inf", "write": ["a/**"], "status": "active"},
                        {"id": "T_hot", "write": ["b/**"], "status": "ready"},
                        {"id": "T_sub", "write": ["b/**"], "status": "ready"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        _, out_sw, _ = _run_hub(
            "plan", "--workspace", str(self.ws), "--manifest", str(m_subwave)
        )
        ls_sw = json.loads(out_sw)["live_sync"]
        self.assertEqual(["T_hot"], ls_sw["dispatch_now_task_ids"])
        self.assertEqual([], ls_sw["wait_in_flight_task_ids"])
        self.assertEqual(["T_sub"], ls_sw["wait_subwave_task_ids"])

        # 5. Malformed tier entry on disk fails closed with HubError (exit 1) instead of KeyError,
        #    and mixed case tier keys in JSON resolve case-insensitively!
        prof_file = self.ws / "out" / "dispatch_hub" / "profiles" / "custom_s.json"
        prof_file.parent.mkdir(parents=True, exist_ok=True)
        prof_file.write_text(
            json.dumps(
                {
                    "schema": "dlm.dispatch_profile/1",
                    "session": "custom_s",
                    "model": "base-m",
                    "thinking_depth": "base-d",
                    "confirmation_quote": "user ok",
                    "tiers": {"High": {"model": "only-model-no-depth"}},
                }
            ),
            encoding="utf-8",
        )
        rc_bad_prof, _, err_bad_prof = _run_hub(
            "profile", "show", "--workspace", str(self.ws), "--session", "custom_s"
        )
        self.assertEqual(1, rc_bad_prof)
        self.assertIn("Incomplete tier entry", err_bad_prof)

        prof_file.write_text(
            json.dumps(
                {
                    "schema": "dlm.dispatch_profile/1",
                    "session": "custom_s",
                    "model": "base-m",
                    "thinking_depth": "base-d",
                    "confirmation_quote": "user ok",
                    "tiers": {"High": {"model": "hi-m", "thinking_depth": "hi-d"}},
                }
            ),
            encoding="utf-8",
        )
        m_tier = self.ws / "out" / "tier_case.json"
        m_tier.write_text(
            json.dumps([{"id": "TH1", "depth": "High", "write": ["x/**"]}]),
            encoding="utf-8",
        )
        rc_ok_prof, out_ok_prof, err_ok_prof = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_tier),
            "--session",
            "custom_s",
        )
        self.assertEqual(0, rc_ok_prof, err_ok_prof)
        ew_th1 = json.loads(out_ok_prof)["tasks"][0]["effective_worker"]
        self.assertEqual("hi-m", ew_th1["model"])
        self.assertEqual("hi-d", ew_th1["thinking_depth"])

        # 6. Mixed shared in-flight + aggressive isolated dispatch_now: shared T_inf stays serial_shared_worktree
        #    while T_hot gets parallel_isolated_worktree!
        _, out_mix_agg, _ = _run_hub(
            "plan",
            "--workspace",
            str(self.ws),
            "--manifest",
            str(m_subwave),
            "--strategy",
            "aggressive",
        )
        slots_mix_agg = {
            s["id"]: s for s in json.loads(out_mix_agg)["waves"][0]["slots"]
        }
        self.assertEqual(
            "serial_shared_worktree", slots_mix_agg["T_inf"]["execution_mode"]
        )
        self.assertEqual(
            "parallel_isolated_worktree", slots_mix_agg["T_hot"]["execution_mode"]
        )


if __name__ == "__main__":
    unittest.main()
