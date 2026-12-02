#!/usr/bin/env python3
"""Behavioural tests for the DLM v2 core: every rule has a must-reject and a
must-accept case, plus replays of historical failure patterns."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import dlm  # noqa: E402
from dlm_config import load_host  # noqa: E402
from dlm_model import Ledger  # noqa: E402
from dlm_status import obligation_status  # noqa: E402


class Host(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="dlm_test_")).resolve()
        (self.root / "doc_llm").mkdir()
        (self.root / "src").mkdir()
        (self.root / "src" / "a.txt").write_text("x", encoding="utf-8")
        (self.root / "out").mkdir()
        for name in ("x", "f.log", "compile.log", "core.log", "all-tests-pass.log", "sample-run.log"):
            (self.root / "out" / name).write_text("evidence", encoding="utf-8")
        self._env = os.environ.get("DLM_PROJECT_ROOT")
        os.environ["DLM_PROJECT_ROOT"] = str(self.root)

    def tearDown(self) -> None:
        if self._env is None:
            os.environ.pop("DLM_PROJECT_ROOT", None)
        else:
            os.environ["DLM_PROJECT_ROOT"] = self._env
        shutil.rmtree(self.root, ignore_errors=True)

    def run_dlm(self, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = dlm.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def ok(self, *argv: str) -> str:
        code, text = self.run_dlm(*argv)
        self.assertEqual(code, 0, text)
        return text

    def fails(self, *argv: str, needle: str | None = None) -> str:
        code, text = self.run_dlm(*argv)
        self.assertNotEqual(code, 0, text)
        if needle:
            self.assertIn(needle, text)
        return text

    def epic(self, *extra: str) -> None:
        self.ok("epic", "create", "Demo", "--outcome", "demo works for users", "--acceptance", "demo accepted",
                "--principle", "real behaviour over proxies", "--confirmation", "用户：确认这组原则并创建",
                "--write", "src/**", *extra)

    def ledger(self) -> Ledger:
        return Ledger.load(load_host(), "E001")

    def task(self, title: str = "T", *extra: str) -> None:
        source = [] if ("--origin" in extra or "--derives" in extra or "--oblige" not in extra) else ["--derives", "O1"]
        self.ok("task", "create", "E001", title, "--depth", "High", "--depth-reason", "reason", "--write", "src/**",
                *source, *extra)


class EpicCreation(Host):
    def test_requires_confirmation_principles_outcome_acceptance(self) -> None:
        base = ["epic", "create", "X", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                "--confirmation", "yes"]
        for drop in ("--confirmation", "--principle", "--acceptance"):
            argv = list(base)
            index = argv.index(drop)
            del argv[index:index + 2]
            self.fails(*argv)
        self.assertFalse((self.root / "doc_llm" / "Tasks").exists() and any((self.root / "doc_llm" / "Tasks").iterdir()))
        self.ok(*base)

    def test_placeholder_confirmation_rejected(self) -> None:
        self.fails("epic", "create", "X", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                   "--confirmation", "{原则确认依据}")

    def test_dry_run_writes_nothing(self) -> None:
        self.ok("--dry-run", "epic", "create", "X", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                "--confirmation", "yes")
        self.assertFalse((self.root / "doc_llm" / "Tasks").exists())

    def test_explicit_id_skips_reserved_numbers(self) -> None:
        base = ["epic", "create", "X", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                "--confirmation", "yes"]
        self.ok(*base)
        self.ok(*base, "--id", "E070")
        tasks = self.root / "doc_llm" / "Tasks"
        self.assertTrue(any(p.name.startswith("E070_") for p in tasks.iterdir()))
        self.fails(*base, "--id", "E070", needle="已被")
        self.fails(*base, "--id", "E70", needle="位编号宽度")
        self.fails(*base, "--id", "70", needle="--id")
        self.ok(*base)
        self.assertTrue(any(p.name.startswith("E071_") for p in tasks.iterdir()))


class ArtifactProducer(Host):
    def test_set_names_producer_after_registration(self) -> None:
        self.epic()
        self.task("T", "--oblige", "x", "--origin", "D1")
        self.ok("artifact", "E001", "--text", "shared output")
        self.ok("artifact", "E001", "--set", "A1", "--producer", "S001")
        self.assertEqual(self.ledger().get("A1", "A")["producer"], "S001")
        self.fails("artifact", "E001", "--set", "A1", "--producer", "S009", needle="不存在")


class CompletionReplay(Host):
    """E024/S017: 167 items, 18 usable; completion must not be claimable."""

    def setUp(self) -> None:
        super().setUp()
        self.epic()
        items = ",".join(f"cmd{i}" for i in range(167))
        self.ok("inv", "new", "commands", "--epic", "E001", "--reference", "command registry", "--items", items)
        self.task("UI", "--oblige", "all 167 commands really send", "--coverage", "full", "--population", "N1")
        self.task("Follow-up", "--oblige", "follow-up result")
        self.ok("inv", "mark", "commands", "--epic", "E001", "--ids", ",".join(str(i) for i in range(1, 19)),
                "--status", "pass", "--evidence", "out/compile.log")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed", "src/a.txt")

    def test_partial_population_blocks_close_even_with_claimed_review(self) -> None:
        self.fails("close", "E001", "S001", "--line", "P1=全部完成", "--line", "O2=主目标完成，剩余为无",
                   "--changed", "src/a.txt", needle="I3")

    def test_generic_evidence_does_not_flip_items(self) -> None:
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/all-tests-pass.log")
        ledger = self.ledger()
        self.assertNotEqual(obligation_status(ledger, ledger.get("O2")), "verified")

    def test_transfer_to_named_task_allows_task_close_not_epic_close(self) -> None:
        self.ok("transfer", "E001", "O2", "--to", "S002", "--entry", "live sending available")
        self.ok("close", "E001", "S001", "--line", "P1=compile-only stage kept within scope",
                "--line", "O2=transferred to S002, 18/167", "--changed", "src/a.txt")
        self.fails("epic", "close", "E001", needle="I5")

    def test_transfer_to_done_task_rejected(self) -> None:
        self.ok("checkpoint", "E001", "S002", "--verdict", "aligned", "--changed")
        self.ok("evidence", "E001", "--obligations", "O3", "--scope", "full", "--locator", "out/f.log")
        self.ok("close", "E001", "S002", "--line", "P1=kept principle", "--line", "O3=done with evidence",
                "--changed", "src/a.txt")
        self.fails("transfer", "E001", "O2", "--to", "S002", "--entry", "x", needle="I3")

    def test_waive_requires_user_decision(self) -> None:
        self.ok("decide", "E001", "--source", "executor", "--kind", "waive", "--summary", "I think optional")
        self.fails("waive", "E001", "O2", "--decision", "D2")
        self.ok("decide", "E001", "--source", "user", "--kind", "waive", "--quote", "用户：这项可以不做")
        self.ok("waive", "E001", "O2", "--decision", "D3")


class ParityReplay(Host):
    """macOS 1:1 parity: sampling must not pass as full alignment."""

    def test_diff_and_gate(self) -> None:
        ref = ",".join(f"f{i}" for i in range(312))
        target = ",".join(f"f{i}" for i in range(280))
        self.ok("inv", "new", "parity", "--reference", "Windows features", "--target", "macOS")
        self.ok("inv", "source", "parity", "--side", "ref", "--kind", "list", "--spec", ref)
        self.ok("inv", "source", "parity", "--side", "target", "--kind", "list", "--spec", target)
        text = self.ok("inv", "diff", "parity")
        self.assertIn("目标缺失 32", text)
        self.ok("inv", "mark", "parity", "--ids", ",".join(str(i) for i in range(1, 41)), "--status", "pass",
                "--evidence", "out/sample-run.log")
        code, text = self.run_dlm("inv", "report", "parity", "--gate")
        self.assertEqual(code, 1, text)
        self.assertIn("gap 32", text)
        self.assertIn("未闭合", text)

    def test_pass_requires_evidence_and_na_requires_reason(self) -> None:
        self.ok("inv", "new", "small", "--reference", "r", "--items", "a,b")
        self.fails("inv", "mark", "small", "--ids", "1", "--status", "pass")
        self.fails("inv", "mark", "small", "--ids", "1", "--status", "na")
        self.ok("inv", "mark", "small", "--ids", "1", "--status", "pass", "--evidence", "out/x")
        self.ok("inv", "mark", "small", "--ids", "2", "--status", "na", "--reason", "not applicable on platform")
        self.ok("inv", "report", "small", "--gate")

    def test_empty_inventory_is_unknown(self) -> None:
        self.ok("inv", "new", "empty", "--reference", "r")
        code, text = self.run_dlm("inv", "report", "empty", "--gate")
        self.assertEqual(code, 1)
        self.assertIn("未知", text)

    def test_glob_and_grep_sources(self) -> None:
        (self.root / "src" / "b.txt").write_text("command: alpha\ncommand: beta\n", encoding="utf-8")
        self.ok("inv", "new", "files", "--reference", "src files")
        self.assertIn("2 项", self.ok("inv", "source", "files", "--kind", "glob", "--spec", "src/*.txt"))
        self.ok("inv", "new", "cmds", "--reference", "commands")
        self.assertIn("2 项", self.ok("inv", "source", "cmds", "--kind", "grep", "--spec", r"command: (\w+)",
                                      "--in", "src/*.txt"))


class Rules(Host):
    def setUp(self) -> None:
        super().setUp()
        self.epic()

    def test_task_without_obligation_rejected(self) -> None:
        self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", needle="E3")
        self.ok("task", "create", "E001", "Q", "--depth", "Lite", "--depth-reason", "r", "--kind", "investigation",
                "--question", "does X exist?", "--stop", "answer with evidence")

    def test_hypothesis_cannot_be_prerequisite(self) -> None:
        self.ok("hypo", "E001", "--claim", "plugin lacks paired ports")
        self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", "--oblige", "x",
                   "--needs", "H1", needle="I6")
        self.ok("artifact", "E001", "--text", "paired port contract", "--state", "contract")
        self.task("T", "--oblige", "x", "--needs", "A1:contract")

    def test_budget_limit_cannot_reject(self) -> None:
        self.fails("limit", "E001", "1 GiB per volume", "--kind", "budget", "--on-exceed", "reject", needle="I10")
        self.ok("limit", "E001", "1 GiB per volume", "--kind", "budget", "--on-exceed", "chunk")
        self.fails("limit", "E001", "max 8 GiB", "--kind", "product", "--on-exceed", "reject", needle="I10")

    def test_gate_requires_user_decision(self) -> None:
        self.ok("decide", "E001", "--source", "executor", "--kind", "gate", "--summary", "batch admission 8-16")
        self.fails("epic", "gate", "E001", "--name", "batch", "--decision", "D2")

    def test_scope_decision_on_unverified_hypothesis_rejected(self) -> None:
        self.ok("hypo", "E001", "--claim", "lower layer bug")
        self.fails("decide", "E001", "--source", "user", "--kind", "scope", "--quote", "ok", "--basis", "H1",
                   needle="I6")

    def test_boundary_subset_and_specific_rule(self) -> None:
        self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", "--oblige", "x",
                   "--write", "other/**", needle="I9")
        self.ok("decide", "E001", "--source", "user", "--kind", "scope", "--quote", "允许只读 src/core")
        self.ok("epic", "boundary", "E001", "--add-read-only", "src/core/**")
        self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", "--oblige", "x",
                   "--write", "src/core/**", needle="I9")
        self.fails("epic", "boundary", "E001", "--add-write", "lib/**")
        self.ok("epic", "boundary", "E001", "--add-write", "lib/**", "--decision", "D2")

    def test_unknown_scope_blocks_close(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", needle="I14")

    def test_checkpoint_deviation_needs_note_and_blocks_close(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.fails("checkpoint", "E001", "S001", "--verdict", "deviated")
        self.ok("checkpoint", "E001", "S001", "--verdict", "deviated", "--note", "used proxy test", "--changed")
        self.assertIn("deviated", self.ok("brief", "E001", "S001").splitlines()[1])
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed", needle="K3")

    def test_review_must_cover_every_principle_and_obligation(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.fails("close", "E001", "S001", "--line", "O2=done", "--changed", needle="K4")
        self.ok("close", "E001", "S001", "--line", "P1=kept real behaviour", "--line", "O2=done", "--changed")

    def test_reopen_omission_reactivates_owner(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed")
        self.ok("reopen", "E001", "O2", "--cause", "omission", "--note", "checkbox never clicked")
        ledger = self.ledger()
        self.assertEqual(ledger.task("S001")["status"], "active")
        self.assertEqual(obligation_status(ledger, ledger.get("O2")), "open")

    def test_reopen_evidence_lost_does_not_reopen(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed")
        self.ok("reopen", "E001", "O2", "--cause", "evidence-lost")
        ledger = self.ledger()
        self.assertEqual(ledger.task("S001")["status"], "done")
        self.assertEqual(obligation_status(ledger, ledger.get("O2")), "stale")

    def test_historical_source_rejected(self) -> None:
        (self.root / "old.md").write_text("<!-- dlm:historical -->\n# Old\n", encoding="utf-8")
        (self.root / "cur.md").write_text("# Current\n## Contract\n", encoding="utf-8")
        self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", "--oblige", "x",
                   "--source", "old.md::history", needle="I13")
        self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", "--oblige", "x",
                   "--source", "cur.md#Missing::contract", needle="I1")
        self.task("T", "--oblige", "x", "--source", "cur.md#Contract::contract")

    def test_readme_hand_edit_detected(self) -> None:
        self.task("纯中文标题任务", "--oblige", "x")
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        readme = epic_dir / "README.md"
        task_md = epic_dir / "tasks" / "S001.md"
        self.assertTrue(task_md.is_file())
        readme.write_text(readme.read_text(encoding="utf-8") + "\nmanual note\n", encoding="utf-8")
        self.fails("check", needle="I13")
        self.ok("render", "E001")
        self.ok("check")
        task_md.write_text(task_md.read_text(encoding="utf-8") + "\nmanual subtask edit\n", encoding="utf-8")
        self.fails("check", needle="I13")
        self.ok("render", "E001")
        self.ok("check")

    def test_coverage_word_without_population_warns(self) -> None:
        text = self.ok("oblige", "E001", "所有插件配置页对齐", "--owner", "epic", "--derives", "O1")
        self.assertIn("D7", text)

    def test_journal_timestamp_has_utc_offset(self) -> None:
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        self.assertFalse((epic_dir / "journal.md").exists())
        self.assertFalse((epic_dir / "epic.md").exists())
        events = self.ledger().data.get("events", [])
        self.assertTrue(events)
        self.assertRegex(events[-1]["ts"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{4}$")
        readme_text = (epic_dir / "README.md").read_text(encoding="utf-8")
        self.assertIn("操作审计流水", readme_text)
        audit_lines = [ln for ln in readme_text.splitlines() if ln.startswith("- 20")]
        self.assertRegex(audit_lines[-1], r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2} [+-]\d{4} `")

    def test_ownership_compound_is_not_coverage_word(self) -> None:
        text = self.ok("oblige", "E001", "帧释放后图像所有权归还，深度图保活", "--owner", "epic", "--derives", "O1")
        self.assertNotIn("D7", text)

    def test_epic_relations(self) -> None:
        self.ok("epic", "create", "Verify", "--outcome", "verified", "--acceptance", "a", "--principle", "p",
                "--confirmation", "yes", "--relation", "verifies:E001")
        self.fails("epic", "create", "Wait", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                   "--confirmation", "yes", "--relation", "depends:E001", needle="E2")
        self.fails("epic", "create", "Art", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                   "--confirmation", "yes", "--relation", "artifact:E001/A9", needle="E2")


class DeviceUnavailableSubmodules(Host):
    """Optional workspace profiles leave registered submodules unchecked-out on some devices."""

    def setUp(self) -> None:
        super().setUp()
        (self.root / ".git").mkdir()
        (self.root / ".gitmodules").write_text(
            '[submodule "opt"]\n\tpath = vendor/opt\n\turl = https://example.invalid/opt.git\n'
            '[submodule "live"]\n\tpath = vendor/live\n\turl = https://example.invalid/live.git\n',
            encoding="utf-8")
        (self.root / "vendor" / "opt").mkdir(parents=True)
        live = self.root / "vendor" / "live"
        (live / "deep").mkdir(parents=True)
        (live / ".git").write_text("gitdir: ../../.git/modules/live\n", encoding="utf-8")
        (live / ".gitmodules").write_text('[submodule "deep"]\n\tpath = deep\n', encoding="utf-8")
        (live / "doc.md").write_text("# Live\n", encoding="utf-8")
        (live / "notes.txt").write_text("n", encoding="utf-8")
        self.epic()

    def test_source_in_absent_submodule_warns_instead_of_blocking(self) -> None:
        self.task("T", "--oblige", "x", "--source", "vendor/opt/src/a.cpp::legacy reference",
                  "--source", "vendor/live/deep/b.h#Api::nested reference")
        report = self.ok("check", "E001")
        self.assertIn("AVAIL", report)
        self.assertIn("vendor/opt", report)
        self.assertIn("vendor/live/deep", report)
        self.assertIn("本机未初始化子模块 vendor/opt", self.ok("brief", "E001", "S001"))

    def test_missing_file_outside_absent_submodules_still_blocks(self) -> None:
        for source in ("vendor/live/missing.md::x", "vendor/nope.md::x", "src/missing.txt::x"):
            with self.subTest(source=source):
                self.fails("task", "create", "E001", "T", "--depth", "High", "--depth-reason", "r", "--oblige", "x",
                           "--source", source, needle="I1")

    def test_inventory_source_inside_absent_submodule_refused_partial_recorded(self) -> None:
        self.ok("inv", "new", "files", "--epic", "E001", "--reference", "vendor files")
        self.fails("inv", "source", "files", "--epic", "E001", "--side", "ref", "--kind", "glob",
                   "--spec", "vendor/opt/**/*.cpp", needle="本机无法枚举")
        out = self.ok("inv", "source", "files", "--epic", "E001", "--side", "ref", "--kind", "glob",
                      "--spec", "vendor/**/*.txt")
        self.assertIn("AVAIL", out)
        source = self.ledger().get("N1")["sources"][-1]
        self.assertEqual(source["unavailable"], ["vendor/live/deep", "vendor/opt"])
        self.assertIn("AVAIL", self.ok("check", "E001"))

    def test_evidence_in_absent_submodule(self) -> None:
        self.task("T", "--oblige", "x")
        self.fails("evidence", "E001", "--obligations", "O2", "--scope", "full",
                   "--locator", "vendor/opt/out/run.log", needle="本机看不到")
        log = self.root / "vendor" / "live" / "run.log"
        log.write_text("ok", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "vendor/live/run.log")
        # The evidence was recorded where the repository exists; this device later deinitializes it.
        shutil.rmtree(self.root / "vendor" / "live")
        (self.root / "vendor" / "live").mkdir()
        report = self.ok("check", "E001")
        self.assertIn("AVAIL", report)
        self.assertNotIn("I14", report)
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.assertIn("AVAIL", self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed"))

    def test_first_population_binding_is_strengthening_swap_needs_decision(self) -> None:
        self.task("T", "--oblige", "every row has a verdict")
        self.ok("inv", "new", "rows", "--epic", "E001", "--reference", "spec table", "--items", "a,b")
        self.ok("inv", "new", "other", "--epic", "E001", "--reference", "other table", "--items", "c")
        self.ok("obligation", "E001", "O2", "--coverage", "full", "--population", "N1")
        o2 = self.ledger().get("O2")
        self.assertEqual((o2["coverage"], o2["population"]), ("full", "N1"))
        self.fails("obligation", "E001", "O2", "--population", "N2", needle="用户决议")

    def test_inv_new_ignores_pre_existing_blocking_findings(self) -> None:
        (self.root / "src" / "spec.md").write_text("# Spec\n", encoding="utf-8")
        self.task("T", "--oblige", "x", "--source", "src/spec.md::contract")
        (self.root / "src" / "spec.md").unlink()
        self.fails("check", "E001", needle="I1")
        self.ok("inv", "new", "later", "--epic", "E001", "--reference", "registry", "--items", "a,b")
        self.assertEqual(self.ledger().get("N1")["name"], "later")


ROUTE_ARGS = ["--route", "Q1=交付到 SDK 公开接口，验证到无头端到端", "--route", "Q2=SDK 消费者，默认经公开入口",
              "--route", "Q3=底座已在独立宿主验收", "--route", "Q4=上游无同类能力（已查索引）",
              "--route", "Q5=分母取自当前命令注册表", "--route", "Q6=替代旧入口，旧入口本 Epic 内退役",
              "--route", "Q7=第二次用户纠偏即停"]


class RouteCard(Host):
    BASE = ["epic", "create", "X", "--outcome", "o", "--acceptance", "a", "--principle", "p", "--confirmation", "yes"]

    def require(self) -> None:
        (self.root / "doc_llm" / "dlm.policy.json").write_text(
            json.dumps({"route_card": {"required": True}}), encoding="utf-8")

    def test_required_route_card_rejects_incomplete_and_accepts_complete(self) -> None:
        self.require()
        self.fails(*self.BASE, needle="路线卡")
        self.fails(*self.BASE, *ROUTE_ARGS[:6], needle="Q4")
        self.assertFalse((self.root / "doc_llm" / "Tasks").exists() and any((self.root / "doc_llm" / "Tasks").iterdir()))
        self.ok(*self.BASE, *ROUTE_ARGS)
        card = self.ledger().epic["route_card"]
        self.assertEqual(sorted(card), ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6", "Q7"])
        readme = next((self.root / "doc_llm" / "Tasks").glob("E001_*/README.md")).read_text(encoding="utf-8")
        self.assertIn("路线卡", readme)
        self.assertIn("第二次用户纠偏即停", readme)

    def test_malformed_or_blank_answers_rejected(self) -> None:
        self.fails(*self.BASE, "--route", "Q8=x", needle="Q1..Q7")
        self.fails(*self.BASE, "--route", "Q1", needle="Q1..Q7")
        self.fails(*self.BASE, "--route", "Q1=  ", needle="回答为空")

    def test_not_required_by_default_but_signalled(self) -> None:
        text = self.ok(*self.BASE)
        self.assertIn("ROUTE", text)
        self.assertIn("ROUTE", self.ok("check", "E001"))

    def test_epic_route_fills_and_updates_answers(self) -> None:
        self.ok(*self.BASE)
        self.fails("epic", "route", "E001", "--route", "Q6=x", "--decision", "D9", needle="用户决议")
        self.ok("epic", "route", "E001", *ROUTE_ARGS)
        self.assertNotIn("ROUTE", self.ok("check", "E001"))
        self.ok("epic", "route", "E001", "--route", "Q6=插入新子任务前退役旧子任务", "--decision", "D1")
        self.assertEqual(self.ledger().epic["route_card"]["Q6"], "插入新子任务前退役旧子任务")
        self.assertIn("epic route", json.dumps(self.ledger().data, ensure_ascii=False))


class ColdStartRequiredGate(Host):
    def enable_cold_start_policy(self) -> None:
        (self.root / "doc_llm" / "dlm.policy.json").write_text(
            json.dumps({"cold_start": {"required": True}}), encoding="utf-8"
        )

    def test_epic_and_subtask_creation_reject_incomplete_cold_start_and_accept_complete(self) -> None:
        self.enable_cold_start_policy()
        base = [
            "epic", "create", "统一契约迁移",
            "--outcome", "完成统一契约迁移并通过端到端验证",
            "--acceptance", "全部接口契约与单测通过",
            "--principle", "严守单一事实源且零双轨兼容",
            "--confirmation", "确认原则并创建",
        ]
        # 1. Missing --background / --design / --scope / boundary -> refused with I16 and zero files written!
        self.fails(*base, needle="I16")
        self.assertFalse(
            (self.root / "doc_llm" / "Tasks").exists()
            and any((self.root / "doc_llm" / "Tasks").iterdir())
        )
        # Stubbed background merely repeating title -> refused!
        self.fails(
            *base,
            "--background", "统一契约迁移",
            "--design", "采用单一 DTO 结构体承载参数，删除旧映射分支并由引擎统一校验。",
            "--scope", "仅限 src/** 内契约迁移，不含外部导入器。",
            "--write", "src/**",
            needle="I16",
        )
        # Missing boundary (--write / --generated / --read-only) -> refused!
        self.fails(
            *base,
            "--background", "当前参数散落在两套旧字典中，跨层调用存在默认值静默漂移。",
            "--design", "采用单一 DTO 结构体承载参数，删除旧映射分支并由引擎统一校验。",
            "--scope", "仅限 src/** 内契约迁移，不含外部导入器。",
            needle="I16",
        )
        # Complete cold-start Epic -> succeeds!
        self.ok(
            *base,
            "--background", "当前参数散落在两套旧字典中，跨层调用存在默认值静默漂移。",
            "--design", "采用单一 DTO 结构体承载参数，删除旧映射分支并由引擎统一校验。",
            "--scope", "仅限 src/** 内契约迁移，不含外部导入器。",
            "--write", "src/**",
        )

        # 2. Deliverable subtasks across ALL depths (including Lite and Medium!) must carry --write, --entrypoint, and substantive --design
        for depth_label in ("Lite", "Medium", "High"):
            # Missing --entrypoint and --design -> refused!
            self.fails(
                "task", "create", "E001", f"子任务-{depth_label}",
                "--depth", depth_label, "--depth-reason", "局部迁移",
                "--oblige", "完成 DTO 迁移", "--derives", "O1",
                "--write", "src/**",
                needle="I16",
            )
            # Missing --write -> refused!
            self.fails(
                "task", "create", "E001", f"子任务-{depth_label}",
                "--depth", depth_label, "--depth-reason", "局部迁移",
                "--oblige", "完成 DTO 迁移", "--derives", "O1",
                "--entrypoint", "src/a.txt",
                "--design", "将 parse_config 签名切换为 ConfigDto 并运行 pytest tests/test_cfg.py 验真。",
                needle="I16",
            )

        # Boilerplate path-echoing --notes -> refused!
        self.fails(
            "task", "create", "E001", "带废话备注的子任务",
            "--depth", "Medium", "--depth-reason", "迁移实现",
            "--oblige", "完成 DTO 迁移", "--derives", "O1",
            "--write", "src/**",
            "--entrypoint", "src/a.txt",
            "--design", "将 parse_config 签名切换为 ConfigDto 并运行 pytest tests/test_cfg.py 验真。",
            "--notes", "交付 src/a.txt 并登记单元测试通过回执证据。",
            needle="I16",
        )

        # Investigation subtask missing both --entrypoint and --source -> refused; accepted once --entrypoint given!
        self.fails(
            "task", "create", "E001", "排查启动告警来源",
            "--kind", "investigation", "--depth", "Lite", "--depth-reason", "只读排查",
            "--question", "哪一层输出了旧字段告警？", "--stop", "定位到确切源码文件与行号即停",
            needle="I16",
        )
        self.ok(
            "task", "create", "E001", "排查启动告警来源",
            "--kind", "investigation", "--depth", "Lite", "--depth-reason", "只读排查",
            "--question", "哪一层输出了旧字段告警？", "--stop", "定位到确切源码文件与行号即停",
            "--entrypoint", "src/a.txt",
        )

        # Full-coverage >= 10 items without <Epic>/references/*.md spec and short design -> refused until spec bound!
        items_10 = ",".join(f"k_{i:02d}" for i in range(1, 11))
        self.ok("inv", "new", "N1", "--epic", "E001", "--reference", "10项字段全集", "--items", items_10)
        self.fails(
            "task", "create", "E001", "十项字段迁移",
            "--depth", "Medium", "--depth-reason", "批量字段迁移",
            "--oblige", "迁移全部10项字段", "--coverage", "full", "--population", "N1", "--derives", "O1",
            "--write", "src/**", "--entrypoint", "src/a.txt",
            "--design", "迁移全部十项配置字段并通过单测验真（此处故意不足三百字且未绑规格文档）。",
            needle="I16",
        )
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        spec_file = epic_dir / "references" / "field_matrix.md"
        spec_file.parent.mkdir(parents=True, exist_ok=True)
        spec_file.write_text("# 字段矩阵\n\n## 十项映射契约\n\n逐项签名与默认值表。\n", encoding="utf-8")
        self.ok(
            "task", "create", "E001", "十项字段迁移",
            "--depth", "Medium", "--depth-reason", "批量字段迁移",
            "--oblige", "迁移全部10项字段", "--coverage", "full", "--population", "N1", "--derives", "O1",
            "--write", "src/**", "--entrypoint", "src/a.txt",
            "--source", "references/field_matrix.md#十项映射契约::逐项对齐字段类型与默认值",
            "--design", "依据 references/field_matrix.md 将 parse_config 切换为强类型 ConfigDto 并跑通单测。",
            "--notes", "编译前置：先生成 schema 头再跑 pytest；严禁保留字典兜底分支。",
        )
        self.ok("plan-check", "E001")
        self.ok("check", "E001")

    def test_preexisting_incomplete_task_blocked_on_task_start_until_enriched_and_handoff_tail_passes(self) -> None:
        # Create a bare Epic/Subtask BEFORE enabling cold_start.required
        self.epic()
        self.task("旧存量草稿子任务", "--oblige", "完成旧任务", "--derives", "O1")
        self.enable_cold_start_policy()

        # Starting the incomplete task is deterministically refused by I16!
        self.fails("task", "start", "E001", "S001", needle="I16")

        # Incremental enrichment via epic edit + task edit is permitted and unblocks task start!
        self.ok(
            "epic", "edit", "E001",
            "--background", "存量模块缺少统一错误码返回契约，导致调用方无法区分超时与参数错误。",
            "--design", "统一返回 Result<T, ErrCode> 值语义结构，禁止抛未捕获异常跨边界传播。",
            "--scope", "限定在 src/** 核心执行入口内，不改动外部 CLI 包装。",
        )
        self.ok(
            "task", "edit", "E001", "S001",
            "--add-entrypoint", "src/a.txt",
            "--design", "修改 src/a.txt 主入口返回 Result<int, ErrCode> 并补充错误码断言单测。",
        )
        self.ok("task", "start", "E001", "S001")

        # Handoff tail creation under cold_start.required=true also passes I16 cleanly
        rep = self.root / "review_note.md"
        rep.write_text("# 复检报告\n\n## 边界漏检\n\n需补齐空输入断言。\n", encoding="utf-8")
        self.ok("handoff", "create", "独立复检", "--report-file", str(rep))
        self.ok(
            "handoff", "add", "X001", "补齐空输入返回码校验",
            "--severity", "P1", "--path", "src/a.txt",
            "--report-heading", "边界漏检",
            "--summary", "空输入未返回 InvalidArg",
            "--target-epic", "E001",
        )
        self.ok("handoff", "accept", "X001", "F1", "--into", "E001", "--new-task")
        self.ok("check", "E001")


class DirBudget(Host):
    def test_dir_budget_is_a_product_limit_with_user_basis(self) -> None:
        self.epic()
        self.fails("limit", "E001", "截图归档体积", "--kind", "budget", "--on-exceed", "unmet",
                   "--dir-budget-mib", "5", needle="product")
        self.fails("limit", "E001", "截图归档体积", "--kind", "product", "--on-exceed", "unmet",
                   "--dir-budget-mib", "5", needle="I10")
        self.ok("limit", "E001", "截图归档体积", "--kind", "product", "--basis", "D1", "--on-exceed", "unmet",
                "--dir-budget-mib", "5")
        limit = [x for x in self.ledger().collection("L")][-1]
        self.assertEqual(limit["dir_budget_bytes"], 5 * 1024 * 1024)


class PublicLayer(Host):
    def test_public_layer_needs_justification_and_gate_evidence(self) -> None:
        policy = {"public_layers": ["src/core/**"], "public_layer_justification": ["why", "risk"],
                  "gates": [{"name": "core-suite", "paths": ["src/core/**"], "command": "run core suite"}]}
        (self.root / "doc_llm" / "dlm.policy.json").write_text(json.dumps(policy), encoding="utf-8")
        self.epic()
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed", "src/core/c.txt")
        text = self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done",
                          "--changed", "src/core/c.txt")
        self.assertIn("I12", text)
        self.assertIn("I9", text)
        self.ok("decide", "E001", "--source", "user", "--kind", "scope", "--quote", "同意改公共层")
        self.fails("justify", "E001", "S001", "--layer", "src/core/**", "--field", "why=x", "--decision", "D2")
        self.ok("justify", "E001", "S001", "--layer", "src/core/**", "--field", "why=existing adapter insufficient",
                "--field", "risk=abi stable", "--decision", "D2")
        self.ok("evidence", "E001", "--gate", "core-suite", "--scope", "full", "--locator", "out/core.log",
                "--task", "S001")
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed", "src/core/c.txt")


class Granularity(Host):
    def test_roadmap_draft_raises_signals(self) -> None:
        tasks = []
        for i in range(25):
            tasks.append({"id": f"T{i}", "title": f"Phase {i // 6}: step {i}", "group": f"G{i // 6}",
                          "obligations": [f"o{i}"], "needs": [f"T{i - 1}"] if i else []})
        draft = {"epics": [{"title": "V2 implementation and delivery", "outcome": "V2 delivered",
                            "acceptance": ["V2 works"], "tasks": tasks}]}
        path = self.root / "draft.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        text = self.ok("plan-check", "--draft", str(path))
        for needle in ("个子任务 >", "依赖链深度", "阶段/分组"):
            self.assertIn(needle, text)

    def test_independent_epics_and_disallowed_dependency(self) -> None:
        draft = {"epics": [
            {"title": "Slicing via SDK", "outcome": "slices reach the validation app", "acceptance": ["a"],
             "tasks": [{"id": "S1", "obligations": ["grid"], "produces": ["grid"]},
                       {"id": "S2", "obligations": ["resample"], "needs": ["grid"]},
                       {"id": "S3", "obligations": ["sdk"], "needs": ["S2"]}]},
            {"title": "Release regression", "outcome": "release verified", "acceptance": ["b"],
             "relations": [{"kind": "verifies", "target": "Slicing via SDK"}],
             "tasks": [{"id": "R1", "obligations": ["regression"]}, {"id": "R2", "obligations": ["package"], "needs": ["R1"]}]},
        ]}
        path = self.root / "good.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        text = self.ok("plan-check", "--draft", str(path))
        self.assertNotIn("SIGNAL", text)
        draft["epics"][1]["depends_on"] = ["Slicing via SDK"]
        path.write_text(json.dumps(draft), encoding="utf-8")
        self.fails("plan-check", "--draft", str(path), needle="E2")

    def test_disconnected_work_signal(self) -> None:
        draft = {"epics": [{"title": "Mixed", "outcome": "o", "acceptance": ["a"], "tasks": [
            {"id": "A1", "obligations": ["x"]}, {"id": "A2", "obligations": ["y"], "needs": ["A1"]},
            {"id": "B1", "obligations": ["z"]}, {"id": "B2", "obligations": ["w"], "needs": ["B1"]}]}]}
        path = self.root / "mixed.json"
        path.write_text(json.dumps(draft), encoding="utf-8")
        self.assertIn("互不相连", self.ok("plan-check", "--draft", str(path)))


class ReviewFixes(Host):
    """Loopholes found when re-checking the 15 historical failure patterns."""

    def setUp(self) -> None:
        super().setUp()
        self.epic()

    def test_new_obligation_needs_origin_or_derives(self) -> None:
        self.fails("oblige", "E001", "整条链路性能全部达标", "--owner", "epic", needle="I12")
        self.ok("oblige", "E001", "step result", "--owner", "epic", "--derives", "O1")
        self.ok("decide", "E001", "--source", "user", "--kind", "requirement", "--quote", "用户：加上这个结果")
        self.ok("oblige", "E001", "user added result", "--owner", "epic", "--origin", "D2")

    def test_na_on_full_population_requires_user_decision(self) -> None:
        self.ok("inv", "new", "cmds", "--epic", "E001", "--reference", "registry", "--items", "a,b,c")
        self.task("UI", "--oblige", "all commands send", "--coverage", "full", "--population", "N1")
        self.fails("inv", "mark", "cmds", "--epic", "E001", "--ids", "2,3", "--status", "na",
                   "--reason", "out of scope", needle="I8")
        self.ok("decide", "E001", "--source", "user", "--kind", "waive", "--quote", "用户：b、c 不适用")
        self.ok("inv", "mark", "cmds", "--epic", "E001", "--ids", "2,3", "--status", "na", "--reason",
                "platform n/a", "--decision", "D2")

    def test_population_swap_requires_user_decision(self) -> None:
        self.ok("inv", "new", "all", "--epic", "E001", "--reference", "registry", "--items", "a,b,c")
        self.ok("inv", "new", "easy", "--epic", "E001", "--reference", "easy subset", "--items", "a")
        self.task("UI", "--oblige", "all commands send", "--coverage", "full", "--population", "N1")
        self.fails("obligation", "E001", "O2", "--population", "N2")

    def test_transferred_in_obligation_blocks_target_close(self) -> None:
        self.task("A", "--oblige", "a")
        self.task("B", "--oblige", "b")
        self.ok("transfer", "E001", "O2", "--to", "S002", "--entry", "after A stage")
        self.ok("evidence", "E001", "--obligations", "O3", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S002", "--verdict", "aligned", "--changed")
        self.fails("close", "E001", "S002", "--line", "P1=kept", "--line", "O3=done", "--changed", needle="未接手")

    def test_missing_evidence_file_blocks_close(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/never-written.log")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed", needle="I14")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "note:用户已人工复验")

    def test_population_item_superseded_missing_and_invalidated_v_evidence(self) -> None:
        """Population items are append-only: superseded missing locators & invalidated V# refs
        must not brick close once valid live proof exists, while items with zero valid proof
        or hard policy violations still fail I14."""
        self.ok("inv", "new", "items", "--epic", "E001", "--reference", "spec", "--items", "a,b")
        self.task("A", "--oblige", "all items verified", "--coverage", "full", "--population", "N1")
        # Mark N1.1 with a missing composite locator, N1.2 via an evidence record whose file does not exist
        self.ok("inv", "mark", "items", "--epic", "E001", "--ids", "1", "--status", "pass",
                "--evidence", "docs/missing.md;bad_suffix")
        self.ok("evidence", "E001", "--obligations", "O2", "--items", "N1.2", "--item-status", "pass",
                "--scope", "full", "--locator", "docs/missing_v.md")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        # Both items lack live proof -> MUST fail I14
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed", needle="I14")

        # Invalidate V1 on O2 via reopen --cause evidence-lost -> N1.2 now has ZERO valid V# refs -> MUST STILL fail I14
        self.ok("reopen", "E001", "O2", "--cause", "evidence-lost", "--evidence", "V1")
        (self.root / "docs").mkdir(parents=True, exist_ok=True)
        (self.root / "docs" / "real_proof.md").write_text("verified\n", encoding="utf-8")
        # Append valid proof to N1.1 ONLY; N1.2 still has only invalidated V1 -> MUST STILL fail I14
        self.ok("inv", "mark", "items", "--epic", "E001", "--ids", "1", "--status", "pass",
                "--evidence", "docs/real_proof.md")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "docs/real_proof.md")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed", needle="I14")

        # Now append valid proof V3 to N1.2 -> both N1.1 (superseded missing + real_proof.md)
        # and N1.2 (invalidated V1 + valid V3) have live proof -> close succeeds with WARN!
        self.ok("evidence", "E001", "--obligations", "O2", "--items", "N1.2", "--item-status", "pass",
                "--scope", "full", "--locator", "docs/real_proof.md")
        out = self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", "--changed")
        self.assertIn("[WARN] I14", out)
        self.assertIn("docs/missing.md;bad_suffix", out)

    def test_epic_inventory_mark_obeys_invariants(self) -> None:
        self.ok("inv", "new", "cmds", "--epic", "E001", "--reference", "registry", "--items", "a,b")
        self.task("UI", "--oblige", "all", "--coverage", "full", "--population", "N1")
        self.fails("inv", "mark", "cmds", "--epic", "E001", "--ids", "1", "--status", "na", "--reason", "skip")
        self.assertEqual(self.ledger().find("N1.1")["status"], "pending")

    def test_task_obligation_count_signal(self) -> None:
        extra = []
        for i in range(6):
            extra += ["--oblige", f"result {i}"]
        text = self.ok("task", "create", "E001", "Big", "--depth", "Ultra", "--depth-reason", "r", "--write",
                       "src/**", "--derives", "O1", *extra)
        self.assertIn("项义务 >", text)


class GitScope(Host):
    def setUp(self) -> None:
        super().setUp()
        import subprocess
        for args in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "i"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        self.epic()

    def _commit_all(self, msg: str = "work") -> None:
        import subprocess
        for args in (["add", "-A"], ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", msg]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def _policy(self, policy: dict) -> None:
        (self.root / "doc_llm" / "dlm.policy.json").write_text(json.dumps(policy), encoding="utf-8")
        self._commit_all("policy")

    def test_committing_before_close_does_not_bypass_gates(self) -> None:
        self._policy({"gates": [{"name": "core-suite", "paths": ["src/core/**"], "command": "run core suite"}]})
        self.task("T", "--oblige", "x")
        self.ok("task", "start", "E001", "S001")
        (self.root / "src" / "core").mkdir()
        (self.root / "src" / "core" / "c.txt").write_text("task work", encoding="utf-8")
        self._commit_all()
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", needle="I12")
        self.ok("evidence", "E001", "--gate", "core-suite", "--scope", "full", "--locator", "out/x")
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done")
        review = self.ledger().task("S001")["review"]
        self.assertIn("src/core/c.txt", review.get("attributed_paths", []))
        self.assertNotIn("uncommitted_paths", review)

    def test_require_committed_refuses_uncommitted_then_allows_with_reason(self) -> None:
        self._policy({"close": {"require_committed": True}})
        self.task("T", "--oblige", "x")
        self.ok("task", "start", "E001", "S001")
        (self.root / "src" / "impl.txt").write_text("task work", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", needle="I15")
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done",
                "--allow-uncommitted", "人工复检前不提交")
        review = self.ledger().task("S001")["review"]
        self.assertEqual(review["uncommitted_paths"], ["src/impl.txt"])
        self.assertEqual(review["uncommitted_reason"], "人工复检前不提交")

    def test_require_committed_passes_after_commit(self) -> None:
        self._policy({"close": {"require_committed": True}})
        self.task("T", "--oblige", "x")
        self.ok("task", "start", "E001", "S001")
        (self.root / "src" / "impl.txt").write_text("task work", encoding="utf-8")
        self._commit_all()
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done")
        self.assertIn("src/impl.txt", self.ledger().task("S001")["review"]["attributed_paths"])

    def test_uncommitted_only_warns_when_not_required(self) -> None:
        self.task("T", "--oblige", "x")
        self.ok("task", "start", "E001", "S001")
        (self.root / "src" / "impl.txt").write_text("task work", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        text = self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done")
        self.assertIn("COMMIT", text)

    def test_explicit_changed_cannot_hide_git_changes(self) -> None:
        self.task("T", "--oblige", "x")
        (self.root / "src" / "a.txt").write_text("changed", encoding="utf-8")
        text = self.ok("scope", "E001", "S001", "--changed")
        self.assertIn("src/a.txt", text)

    def test_baseline_excludes_untouched_preexisting_changes(self) -> None:
        (self.root / "src" / "a.txt").write_text("someone else", encoding="utf-8")
        self.task("T", "--oblige", "x")
        self.ok("task", "start", "E001", "S001")
        self.assertNotIn("+ src/a.txt", self.ok("scope", "E001", "S001"))
        (self.root / "src" / "a.txt").write_text("this task", encoding="utf-8")
        self.assertIn("+ src/a.txt", self.ok("scope", "E001", "S001"))

    def test_unattributed_forbidden_git_changes_do_not_block_close_while_real_violations_do(self) -> None:
        self.ok("epic", "boundary", "E001", "--add-forbidden", "core/**", "--add-forbidden", "src/secret/**",
                "--add-read-only", "ro/**")
        self.task("T", "--oblige", "x")
        (self.root / "core").mkdir(exist_ok=True)
        (self.root / "ro").mkdir(exist_ok=True)
        # Unrelated worktree edits in Epic forbidden / read_only paths outside task write scope (src/**).
        (self.root / "core" / "api.h").write_text("unrelated task edit", encoding="utf-8")
        (self.root / "ro" / "sdk.h").write_text("unrelated ro edit", encoding="utf-8")
        (self.root / "src" / "impl.txt").write_text("task work", encoding="utf-8")
        scope_out = self.ok("scope", "E001", "S001")
        self.assertIn("边界冲突 0", scope_out)
        self.assertIn("+ src/impl.txt", scope_out)
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        # Negative 1a: explicitly claiming a forbidden path via --changed is rejected.
        self.fails("scope", "E001", "S001", "--changed", "core/api.h", needle="Epic forbidden")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done",
                   "--changed", "core/api.h", needle="I9")
        # Negative 1b: explicitly claiming an out-of-task-scope path via --changed is rejected.
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done",
                   "--changed", "other/outside.txt", needle="I9")
        # Negative 2: a git change inside task write scope (src/**) that hits Epic forbidden (src/secret/**) is rejected.
        (self.root / "src" / "secret").mkdir(exist_ok=True)
        secret_file = self.root / "src" / "secret" / "hack.txt"
        secret_file.write_text("in-scope forbidden", encoding="utf-8")
        self.fails("scope", "E001", "S001", needle="Epic forbidden")
        self.fails("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done", needle="I9")
        secret_file.unlink()
        # Positive: once only unrelated worktree edits remain in core/** and ro/**, close succeeds.
        self.ok("close", "E001", "S001", "--line", "P1=kept", "--line", "O2=done")


class AdoptHistory(Host):
    def test_completed_epic_requires_explicit_resume_and_keeps_finished_tasks(self) -> None:
        epic = self.root / "doc_llm" / "Tasks" / "E001_old"
        (epic / "subtasks").mkdir(parents=True)
        original = "# E001: Old\n\n| 状态 | ✅ 完成 |\n| 原则确认 | 用户：确认 |\n\n## Epic 核心原则\n\n1. keep owners\n2. preserve results\n\n## 核心目标\n\nusers can do X\n"
        (epic / "README.md").write_text(original, encoding="utf-8")
        task = epic / "subtasks" / "S001_x.md"
        task.write_text("# S001: X\n\n| 状态 | ✅ 完成 |\n", encoding="utf-8")
        task_bytes = task.read_bytes()
        self.fails("adopt", "E001", needle="--resume-quote")
        self.fails("adopt", "E001", "--resume-quote", " ", needle="--resume-quote")
        self.assertEqual((epic / "README.md").read_text(encoding="utf-8"), original)
        self.assertFalse((epic / "ledger.json").exists())
        self.ok("--dry-run", "adopt", "E001", "--resume-quote", "继续在 E001 实施新要求")
        self.assertFalse((epic / "ledger.json").exists())
        self.ok("adopt", "E001", "--resume-quote", "继续在 E001 实施新要求")
        ledger = self.ledger()
        self.assertEqual(ledger.task("S001")["status"], "done")
        self.assertEqual(task.read_bytes(), task_bytes)
        self.assertIn(original, (epic / "epic.md").read_text(encoding="utf-8"))
        self.assertTrue(any(d.get("quote") == "继续在 E001 实施新要求" for d in ledger.collection("D")))
        self.ok("check", "E001")

    def test_adopted_brief_hides_v1_state_sections(self) -> None:
        epic = self.root / "doc_llm" / "Tasks" / "E001_old"
        (epic / "subtasks").mkdir(parents=True)
        (epic / "README.md").write_text(
            "# E001: Old\n\n## Meta\n\n| 字段 | 值 |\n|---|---|\n| 状态 | 🔄 进行中 |\n| 原则确认 | 用户：确认 |\n\n"
            "## Epic 核心原则\n\n1. real behaviour\n2. keep owners\n\n## 核心目标\n\nusers can do X\n", encoding="utf-8")
        (epic / "subtasks" / "S001_x.md").write_text(
            "# S001: X\n\n## Meta\n\n| 状态 | 🔄 进行中 |\n\n## 方案承接与实施设计\n\nreuse the owner\n\n"
            "## 执行日志\n\nold queue: resume S005\n", encoding="utf-8")
        self.ok("adopt", "E001")
        brief = self.ok("brief", "E001", "S001")
        self.assertIn("reuse the owner", brief)
        self.assertNotIn("resume S005", brief)
        self.assertNotIn("🔄 进行中", brief)
        self.assertTrue((epic / "epic.md").read_text(encoding="utf-8").startswith("<!-- dlm: adopted"))


class LayerSplitReplay(Host):
    """Epics cut by algorithm stage / technical layer that depend on each other."""

    def test_dependency_web_draft(self) -> None:
        layers = ["common", "partition", "localization", "planning", "resampling", "pipeline", "sdk", "workbench"]
        epics = []
        for i, layer in enumerate(layers):
            needs = [f"{layers[j]}-out" for j in range(len(layers)) if j != i and abs(j - i) <= 2]
            epics.append({"id": layer, "title": f"{layer} layer", "outcome": f"{layer} delivered",
                          "acceptance": ["ok"], "tasks": [
                              {"id": "S1", "obligations": [f"{layer} contract"], "needs": needs, "produces": [f"{layer}-out"]},
                              {"id": "S2", "obligations": [f"{layer} impl"], "needs": [f"{layer}-out"]},
                              {"id": "S3", "obligations": [f"{layer} tests"], "needs": [f"{layer}-out"]}]})
        path = self.root / "layers.json"
        path.write_text(json.dumps({"epics": epics}), encoding="utf-8")
        text = self.ok("plan-check", "--draft", str(path))
        self.assertIn("依赖成网", text.replace("连成依赖网", "依赖成网"))
        self.assertIn("个其他 Epic 的产物", text)

    def test_cross_epic_needs_signal_on_create(self) -> None:
        for i in range(3):
            self.ok("epic", "create", f"P{i}", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                    "--confirmation", "yes", "--write", "src/**")
            self.ok("artifact", f"E00{i + 1}", "--text", f"artifact {i}", "--state", "implemented")
        self.ok("epic", "create", "Consumer", "--outcome", "o", "--acceptance", "a", "--principle", "p",
                "--confirmation", "yes", "--write", "src/**")
        text = self.ok("task", "create", "E004", "T", "--depth", "High", "--depth-reason", "r", "--derives", "O1",
                       "--oblige", "x", "--write", "src/**", "--needs", "E001/A1", "--needs", "E002/A1",
                       "--needs", "E003/A1")
        self.assertIn("依赖 3 个其他 Epic", text)


class NarrativeAndRuns(Host):
    def setUp(self) -> None:
        super().setUp()
        self.epic()

    def test_pasted_paragraph_and_log_accumulation(self) -> None:
        paragraph = "当前执行基线：只保留旧版能力，后续路线全部归档；性能和鲁棒性均不得退化，旧的放宽许可撤销，下文旧方案仅供历史查阅。" * 2
        log = "\n".join(f"- 2026-10-{d:02d} 又跑了一轮全量对照" for d in range(1, 20))
        self.ok("epic", "edit", "E001", "--design", paragraph)
        self.task("A", "--oblige", "a", "--design", paragraph, "--notes", log)
        self.task("B", "--oblige", "b", "--design", paragraph)
        text = self.ok("check")
        self.assertIn("同一段落出现在 3 个对象", text)
        self.assertIn("行带日期", text)

    def test_repeated_full_validation_signal(self) -> None:
        self.task("T", "--oblige", "x")
        for _ in range(3):
            self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x",
                    "--task", "S001", "--duration", "114m")
        self.assertIn("次全量验证", self.ok("check"))

    def test_drop_task_requires_user_decision_and_resolved_obligations(self) -> None:
        self.task("Enhanced route", "--oblige", "beat the old version")
        self.ok("decide", "E001", "--source", "executor", "--kind", "direction", "--summary", "stop it")
        self.fails("task", "drop", "E001", "S001", "--decision", "D2")
        self.ok("decide", "E001", "--source", "user", "--kind", "supersede", "--quote", "用户：只保留旧版能力，增强路线归档")
        self.fails("task", "drop", "E001", "S001", "--decision", "D3", needle="I3")
        self.ok("supersede", "E001", "O2", "--decision", "D3")
        self.ok("task", "drop", "E001", "S001", "--decision", "D3")


class TwoDigitIds(Host):
    def test_host_with_two_digit_ids(self) -> None:
        old = self.root / "doc_llm" / "Tasks" / "E01_old"
        (old / "subtasks").mkdir(parents=True)
        (old / "README.md").write_text("# E01: Old\n\n## 核心目标\n\nusers can do X\n", encoding="utf-8")
        (old / "subtasks" / "S01_a.md").write_text("# S01: A\n\n| 状态 | 🔄 进行中 |\n", encoding="utf-8")
        (old / "subtasks" / "S02_b.md").write_text("# S02: B\n\n| 状态 | 已停止 |\n", encoding="utf-8")
        self.ok("adopt", "E01")
        ledger = Ledger.load(load_host(), "E01")
        self.assertEqual([t["id"] for t in ledger.collection("S")], ["S01", "S02"])
        self.assertEqual(ledger.task("S02")["status"], "dropped")
        self.assertEqual(ledger.next_id("S"), "S03")
        self.ok("epic", "create", "New", "--outcome", "o", "--acceptance", "a", "--principle", "p", "--confirmation", "yes")
        self.assertTrue(any(p.name.startswith("E02_") for p in (self.root / "doc_llm" / "Tasks").iterdir()))


class KnowledgeCliForwarding(Host):
    def test_kb_route_preview_and_custom_knowledge_dir(self) -> None:
        (self.root / "dlm.config.json").write_text(
            json.dumps({"knowledge_dir": "kb_docs", "tasks_dir": "kb_docs/Tasks", "cache_dir": "out"}),
            encoding="utf-8",
        )
        # Global --dry-run (or trailing --dry-run) on kb scaffold writes nothing
        self.ok("--dry-run", "kb", "scaffold", "init-project", "Demo")
        self.assertFalse((self.root / "kb_docs" / "BRIEF.md").exists())
        self.ok("kb", "scaffold", "init-project", "Demo", "--dry-run")
        self.assertFalse((self.root / "kb_docs" / "BRIEF.md").exists())
        # Actual scaffold in custom knowledge_dir
        self.ok("kb", "scaffold", "init-project", "Demo")
        self.ok("kb", "scaffold", "init-domain", "1_core", "--domain-title", "Core", "--root-path", "src")
        self.ok("kb", "scaffold", "create-l2", "1_core", "engine",
                "--module-title", "Engine", "--match-glob", "src/*.py")
        l1_path = self.root / "kb_docs" / "Domains" / "1_core" / "L1_core_router.md"
        before_l1 = l1_path.read_text(encoding="utf-8")
        # kb route with --preview must not modify L1 on disk
        preview_out = self.ok("kb", "route", "kb_docs/Domains/1_core", "--preview")
        self.assertIn("[PREVIEW]", preview_out)
        self.assertEqual(l1_path.read_text(encoding="utf-8"), before_l1)
        # Global --dry-run on kb route also acts as --preview
        self.ok("--dry-run", "kb", "route", "--all")
        self.assertEqual(l1_path.read_text(encoding="utf-8"), before_l1)
        # Real kb route updates L1
        self.ok("kb", "route", "kb_docs/Domains/1_core")
        self.assertIn("L2_Modules/engine.md", l1_path.read_text(encoding="utf-8"))
        # kb map with default target uses custom knowledge_dir
        map_out = json.loads(self.ok("kb", "map", "--json"))
        self.assertEqual(map_out["summary"]["l2_files"], 1)

    def test_default_docs_llm_and_non_default_doc_llm_compatibility(self) -> None:
        # 1. Fresh repository without doc_llm/ defaults to docs-llm/
        shutil.rmtree(self.root / "doc_llm")
        fresh_host = load_host(self.root)
        self.assertEqual(fresh_host.knowledge_dir, self.root / "docs-llm")
        self.assertEqual(fresh_host.tasks_dir, self.root / "docs-llm" / "Tasks")
        self.ok("kb", "scaffold", "init-project", "Fresh Default Repo")
        self.assertTrue((self.root / "docs-llm" / "BRIEF.md").exists())
        self.assertFalse((self.root / "doc_llm").exists())
        self.ok(
            "epic", "create", "默认目录验证",
            "--outcome", "在默认 docs-llm 下正常建单",
            "--acceptance", "通过检查",
            "--principle", "使用默认目录",
            "--confirmation", "确认原则并建单",
        )
        self.assertTrue(any((self.root / "docs-llm" / "Tasks").glob("E001_*/ledger.json")))
        self.ok("check", "E001")

        # 2. Non-default repository with existing doc_llm/ (and no dlm.config.json) auto-detects doc_llm/
        shutil.rmtree(self.root / "docs-llm")
        (self.root / "doc_llm").mkdir()
        compat_host = load_host(self.root)
        self.assertEqual(compat_host.knowledge_dir, self.root / "doc_llm")
        self.assertEqual(compat_host.tasks_dir, self.root / "doc_llm" / "Tasks")
        self.ok("kb", "scaffold", "init-project", "Non-Default Compat Repo")
        self.assertTrue((self.root / "doc_llm" / "BRIEF.md").exists())
        self.assertFalse((self.root / "docs-llm").exists())
        self.ok(
            "epic", "create", "兼容目录验证",
            "--outcome", "在非默认 doc_llm 下正常建单",
            "--acceptance", "通过检查",
            "--principle", "兼容既有目录",
            "--confirmation", "确认原则并建单",
        )
        self.assertTrue(any((self.root / "doc_llm" / "Tasks").glob("E001_*/ledger.json")))
        self.ok("check", "E001")
        self.ok("kb", "check", "doc_llm/00_Global")

    def test_inv_export_and_sync_lease_bridge(self) -> None:
        import subprocess
        self.epic("--write", "doc_llm/Tasks/**")
        self.ok("inv", "new", "modules", "--epic", "E001", "--reference", "目标模块全集", "--items", "ModB1,ModA1,ModA2")
        self.ok("task", "create", "E001", "多模块并行收敛与收口", "--depth", "Medium", "--depth-reason", "多模块 SOP 执行",
                "--oblige", "全部模块按统一 SOP 完成", "--coverage", "full", "--population", "N1", "--origin", "D1",
                "--write", "doc_llm/Tasks/**")
        self.ok("task", "start", "E001", "S001")

        # 1. One-click export from N1 -> work_items.md + work_item_runtime.json with priority rules & remarks
        out = self.ok(
            "inv", "export-lease", "N1", "--epic", "E001", "--task", "S001",
            "--sop-ref", "doc_llm/SOPs/mod/README.md",
            "--priority-rule", "A=^ModA", "--priority-rule", "B=^ModB",
            "--remark", "ModA1=核心模块注意边界",
        )
        self.assertIn("导出 3 项", out)
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        wi_path = epic_dir / "references" / "work_items.md"
        rt_path = epic_dir / "references" / "work_item_runtime.json"
        self.assertTrue(wi_path.is_file())
        self.assertTrue(rt_path.is_file())
        wi_text = wi_path.read_text(encoding="utf-8")
        # Sorted by priority A then B; ModA1 has remark, ModA2 has empty remark cell
        self.assertIn("| W002 | ModA1 | A | 核心模块注意边界 | ⬜ | — | — | — | — |", wi_text)
        self.assertIn("| W003 | ModA2 | A |  | ⬜ | — | — | — | — |", wi_text)
        self.assertIn("| W001 | ModB1 | B |  | ⬜ | — | — | — | — |", wi_text)

        # 2. Simulate real dlm-multi-llm-lease worker claiming and completing items
        lease_scripts = SCRIPT_DIR.parent.parent / "dlm-multi-llm-lease" / "scripts"
        env = os.environ.copy()
        env["CODEX_THREAD_ID"] = "worker-1"
        env["CODEX_SESSION_ID"] = "worker-1"

        claim1 = subprocess.run(
            [sys.executable, "-X", "utf8", str(lease_scripts / "claim_next_work_item.py"), "--config", str(rt_path)],
            cwd=str(self.root), env=env, text=True, encoding="utf-8", capture_output=True, check=False,
        )
        self.assertEqual(0, claim1.returncode, claim1.stderr)
        c1_data = json.loads(claim1.stdout)
        self.assertEqual(("W002", "ModA1", "核心模块注意边界"), (
            c1_data["work_item_id"], c1_data["work_item_module"], c1_data["work_item_remark"],
        ))

        # Sync with --require-zero-active must fail while worker-1 holds an active claim
        self.fails("inv", "sync-lease", "N1", "--epic", "E001", "--require-zero-active")

        # Complete all 3 items via lease CLI
        for idx, note in enumerate(("ModA1 done", "ModA2 done", "ModB1 done")):
            comp = subprocess.run(
                [sys.executable, "-X", "utf8", str(lease_scripts / "complete_work_item.py"),
                 "--config", str(rt_path), "--status", "done", "--note", note],
                cwd=str(self.root), env=env, text=True, encoding="utf-8", capture_output=True, check=False,
            )
            self.assertEqual(0, comp.returncode, comp.stderr)
            nxt = subprocess.run(
                [sys.executable, "-X", "utf8", str(lease_scripts / "claim_next_work_item.py"), "--config", str(rt_path)],
                cwd=str(self.root), env=env, text=True, encoding="utf-8", capture_output=True, check=False,
            )
            if idx < 2:
                self.assertEqual(0, nxt.returncode, nxt.stderr)
            else:
                self.assertNotEqual(0, nxt.returncode)
                self.assertIn("No available work items.", nxt.stderr)

        # 3. One-click sync-lease back to N1 + V# evidence, then close S001
        sync_out = self.ok("inv", "sync-lease", "N1", "--epic", "E001", "--task", "S001", "--require-zero-active", "--gate")
        self.assertIn("pass=3", sync_out)
        self.assertIn("结论：已逐项闭合", sync_out)
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.ok("close", "E001", "S001", "--line", "P1=遵守原则完成", "--line", "O2=3项模块均由lease同步闭合", "--changed")
        self.ok("check", "E001")

    def test_submodule_docs_task_and_relocated_cache_dir_end_to_end(self) -> None:
        import subprocess
        shutil.rmtree(self.root / "doc_llm")
        ext_cache = Path(tempfile.mkdtemp(prefix="dlm_ext_cache_")).resolve()
        self.addCleanup(lambda: shutil.rmtree(ext_cache, ignore_errors=True))

        # Host root has .git/ directory; docs_task/ is a Git submodule with a .git file.
        (self.root / ".git").mkdir(exist_ok=True)
        docs_task = self.root / "docs_task"
        docs_task.mkdir()
        (docs_task / ".git").write_text("gitdir: ../.git/modules/docs_task\n", encoding="utf-8")
        (docs_task / "dlm.policy.json").write_text(
            json.dumps({"forbid_cache_evidence": True}, ensure_ascii=False),
            encoding="utf-8",
        )

        # 0. Tracked dlm.config.json sets shared contract paths; default cache_dir is out/.
        (self.root / "dlm.config.json").write_text(
            json.dumps(
                {
                    "knowledge_dir": "docs_task",
                    "tasks_dir": "docs_task/Tasks",
                    "cache_dir": "out",
                    "locale": "zh-CN",
                    "policy": "docs_task/dlm.policy.json",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        base_cfg_paths = json.loads(self.ok("paths", "--json"))
        self.assertEqual(base_cfg_paths["knowledge_dir"], docs_task.resolve().as_posix())
        self.assertEqual(base_cfg_paths["tasks_dir"], (docs_task / "Tasks").resolve().as_posix())
        self.assertEqual(base_cfg_paths["cache_dir"], (self.root / "out").resolve().as_posix())
        self.assertEqual(base_cfg_paths["policy_path"], (docs_task / "dlm.policy.json").resolve().as_posix())

        # 1. Invalid dlm.config.local.json keys or shared-contract overrides must fail deterministically.
        (self.root / "dlm.config.local.json").write_text('{"cacheDir": "bad"}', encoding="utf-8")
        self.fails("paths", "--json", needle="未知配置字段")
        (self.root / "dlm.config.local.json").write_text('{"knowledge_dir": "other"}', encoding="utf-8")
        self.fails("paths", "--json", needle="不允许在本机覆盖共享契约字段")

        # 2. Valid per-device gitignored dlm.config.local.json relocates cache_dir outside self.root.
        (self.root / "dlm.config.local.json").write_text(
            json.dumps({"cache_dir": ext_cache.as_posix()}, ensure_ascii=False),
            encoding="utf-8",
        )
        paths_info = json.loads(self.ok("paths", "--json"))
        self.assertEqual(paths_info["knowledge_dir"], docs_task.resolve().as_posix())
        self.assertEqual(paths_info["cache_dir"], ext_cache.as_posix())

        # Standalone inventory lands in relocated cache_dir, not self.root / "out".
        shutil.rmtree(self.root / "out")
        self.ok("inv", "new", "standalone_check", "--reference", "check external cache", "--items", "x1,x2")
        self.assertTrue((ext_cache / "dlm" / "inventory" / "standalone_check.json").is_file())
        self.assertFalse((self.root / "out").exists())

        # 3. Scaffold KB + L2 audit map does not get trapped by docs_task/.git submodule file.
        self.ok("kb", "scaffold", "init-project", "Submodule KB Host")
        self.ok("kb", "scaffold", "init-domain", "1_core", "--domain-title", "核心域", "--root-path", "src")
        self.ok("kb", "scaffold", "create-l2", "1_core", "mod_a", "--module-title", "模块A", "--match-glob", "src/**")
        map_json = json.loads(self.ok("kb", "map", "--json"))
        self.assertEqual(map_json["summary"]["l2_files"], 1)

        # 4. Epic + Lease export/claim/complete/sync with protected namespace registry.
        self.epic("--write", "docs_task/Tasks/**")
        self.ok("inv", "new", "mods", "--epic", "E001", "--reference", "模块全集", "--items", "M1,M2")
        self.ok(
            "task", "create", "E001", "模块并行执行", "--depth", "Medium", "--depth-reason", "lease bridge",
            "--oblige", "M1与M2全部完成", "--coverage", "full", "--population", "N1", "--origin", "D1",
            "--write", "docs_task/Tasks/**",
        )
        self.ok("task", "start", "E001", "S001")
        # Reject machine-local absolute --claims-dir on Epic export-lease.
        self.fails("inv", "export-lease", "N1", "--epic", "E001", "--task", "S001", "--claims-dir", ext_cache.as_posix())
        self.ok("inv", "export-lease", "N1", "--epic", "E001", "--task", "S001", "--sop-ref", "docs_task/BRIEF.md")

        epic_dir = next((docs_task / "Tasks").glob("E001_*"))
        rt_path = epic_dir / "references" / "work_item_runtime.json"
        wi_path = epic_dir / "references" / "work_items.md"
        rt_json = json.loads(rt_path.read_text(encoding="utf-8"))
        self.assertEqual(rt_json["claims_dir"], "<cache_dir>/work_item_claims/E001_S001")
        self.assertNotIn(ext_cache.as_posix(), rt_path.read_text(encoding="utf-8"))

        # Register protected lease namespace using portable <cache_dir>/... token.
        ns_dir = self.root / ".agents"
        ns_dir.mkdir(parents=True, exist_ok=True)
        (ns_dir / "work_item_lease_namespaces.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "namespaces": [
                        {
                            "task": "E001/S001",
                            "canonical_config": rt_path.relative_to(self.root).as_posix(),
                            "work_items": wi_path.relative_to(self.root).as_posix(),
                            "claims_dir": "<cache_dir>/work_item_claims/E001_S001",
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        # Unset DLM_PROJECT_ROOT for subprocess to prove find_git_root resolves self.root above docs_task/.git!
        lease_scripts = SCRIPT_DIR.parent.parent / "dlm-multi-llm-lease" / "scripts"
        env = {k: v for k, v in os.environ.items() if k != "DLM_PROJECT_ROOT"}
        env["CODEX_THREAD_ID"] = "worker-ext-1"
        env["CODEX_SESSION_ID"] = "worker-ext-1"

        claim = subprocess.run(
            [sys.executable, "-X", "utf8", str(lease_scripts / "claim_next_work_item.py"), "--config", str(rt_path)],
            cwd=str(docs_task), env=env, text=True, encoding="utf-8", capture_output=True, check=False,
        )
        self.assertEqual(0, claim.returncode, claim.stderr)
        claim_payload = json.loads(claim.stdout)
        self.assertTrue(Path(claim_payload["claim_file"]).resolve().is_relative_to(ext_cache))
        self.assertFalse((self.root / "out").exists())
        self.assertFalse((docs_task / "out").exists())

        # Complete M1 & M2
        for idx in range(2):
            if idx == 1:
                c2 = subprocess.run(
                    [sys.executable, "-X", "utf8", str(lease_scripts / "claim_next_work_item.py"), "--config", str(rt_path)],
                    cwd=str(docs_task), env=env, text=True, encoding="utf-8", capture_output=True, check=False,
                )
                self.assertEqual(0, c2.returncode, c2.stderr)
            comp = subprocess.run(
                [sys.executable, "-X", "utf8", str(lease_scripts / "complete_work_item.py"),
                 "--config", str(rt_path), "--status", "done", "--note", "ok"],
                cwd=str(docs_task), env=env, text=True, encoding="utf-8", capture_output=True, check=False,
            )
            self.assertEqual(0, comp.returncode, comp.stderr)

        self.ok("inv", "sync-lease", "N1", "--epic", "E001", "--task", "S001", "--require-zero-active", "--gate")

        # 5. Evidence boundary enforcement (machine-local & forbid_cache_evidence=true).
        cached_log = ext_cache / "run.log"
        cached_log.write_text("raw log", encoding="utf-8")
        self.fails("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", cached_log.as_posix())
        self.fails("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "<cache_dir>/run.log")
        durable_receipt = epic_dir / "evidence" / "summary.json"
        durable_receipt.parent.mkdir(parents=True, exist_ok=True)
        durable_receipt.write_text('{"ok": true}\n', encoding="utf-8")
        rel_receipt = durable_receipt.relative_to(self.root).as_posix()
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", rel_receipt)
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--changed")
        self.ok("close", "E001", "S001", "--line", "P1=遵守原则", "--line", "O2=两项完成且归档回执", "--changed")
        self.ok("check", "E001")

    def test_panoramic_readme_per_task_md_events_and_llm_json_views(self) -> None:
        import subprocess
        for args in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "i"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        # Pre-existing dirty file to trigger baseline capture
        (self.root / "src" / "a.txt").write_text("preexisting dirty", encoding="utf-8")

        policy = {
            "public_layers": ["src/**"],
            "public_layer_justification": ["why", "risk"],
        }
        (self.root / "doc_llm" / "dlm.policy.json").write_text(json.dumps(policy), encoding="utf-8")

        self.ok(
            "epic", "create", "三维几何图元与位姿轴迁回",
            "--outcome", "完成三维几何与瞬态交互收敛",
            "--acceptance", "全部单测与架构审计通过",
            "--principle", "严禁引入跨进程轮询或冗余拷贝",
            "--confirmation", "确认原则并立即建单",
            "--background", "旧实现存在双源状态分裂",
            "--design", "统一以 JSON 为唯一事实源并自动转译人类视图",
            "--scope", "仅限渲染内核，不含上层壳",
            "--write", "src/**",
        )
        self.ok("decide", "E001", "--source", "user", "--kind", "direction", "--quote", "初版先做草案", "--summary", "初版方向")
        self.ok("decide", "E001", "--source", "user", "--kind", "scope", "--quote", "正式采用单页全景加子任务视图并授权改公共层",
                "--summary", "正式方向与公共层授权", "--supersedes", "D2")

        self.ok("inv", "new", "primitives", "--epic", "E001", "--reference", "图元清单", "--items", "box,sphere")
        self.ok(
            "task", "create", "E001", "三维几何图元迁回实现",
            "--depth", "Max", "--depth-reason", "涉及渲染核心状态与显存生命周期",
            "--oblige", "图元全集逐项闭环", "--coverage", "full", "--population", "N1", "--origin", "D3",
            "--write", "src/**",
            "--design", "按身份特化精简着色器并复用常驻网格",
            "--entrypoint", "src/a.txt",
            "--notes", "已完成初版对接",
        )
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        # Pure JSON SSOT: no epic.md, no journal.md, clean tasks/S001.md (no S001_epic.md slug regression)
        self.assertFalse((epic_dir / "epic.md").exists())
        self.assertFalse((epic_dir / "journal.md").exists())
        self.assertTrue((epic_dir / "tasks" / "S001.md").is_file())
        self.assertFalse(any((epic_dir / "tasks").glob("*_epic.md")))

        # Baseline lives in <cache_dir>/dlm/baselines/, NOT inside ledger.json!
        raw_ledger = (epic_dir / "ledger.json").read_text(encoding="utf-8")
        self.assertNotIn('"baseline"', raw_ledger)
        baseline_file = self.root / "out" / "dlm" / "baselines" / "E001_S001.json"
        self.assertTrue(baseline_file.is_file())

        # Pre-start public-layer gate blocks task start before dlm justify exists!
        self.fails("task", "start", "E001", "S001", needle="I9")
        self.ok("justify", "E001", "S001", "--layer", "src/**", "--field", "why=统一接口", "--field", "risk=无ABI破坏", "--decision", "D3")

        # Start task with --json for LLM consumption
        start_brief = json.loads(self.ok("task", "start", "E001", "S001", "--json"))
        self.assertEqual(start_brief["task"]["id"], "S001")
        self.assertEqual(start_brief["task"]["design"], "按身份特化精简着色器并复用常驻网格")
        self.assertEqual(start_brief["task"]["entrypoints"], ["src/a.txt"])
        self.assertIn(".", start_brief["task"]["started_git_heads"])

        # Mark N1.1 pass, N1.2 na with user decision D3, add evidence V1
        self.ok("inv", "mark", "primitives", "--epic", "E001", "--ids", "1", "--status", "pass", "--evidence", "out/x")
        self.ok("inv", "mark", "primitives", "--epic", "E001", "--ids", "2", "--status", "na",
                "--reason", "旧球体延后", "--decision", "D3")
        (self.root / "src" / "impl.cpp").write_text("int ok = 1;\n", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O1,O2", "--scope", "full", "--locator", "out/all-tests-pass.log",
                "--method", "CTest", "--answers", "验证全部图元渲染", "--task", "S001", "--duration", "2m")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--note", "全部用例通过")

        # Verify LLM JSON views (brief --json, status --json, scope --json)
        brief_json = json.loads(self.ok("brief", "E001", "S001", "--json"))
        self.assertEqual(brief_json["epic"]["background"], "旧实现存在双源状态分裂")
        status_json = json.loads(self.ok("status", "--json"))
        self.assertEqual(status_json["epics"][0]["id"], "E001")
        scope_json = json.loads(self.ok("scope", "E001", "S001", "--json"))
        self.assertIn("src/impl.cpp", scope_json["attributed"])
        self.assertNotIn("src/a.txt", scope_json["attributed"])  # excluded by cached baseline!

        # Close S001 & E001: baseline cache is cleaned up, and human views contain full details!
        self.ok("close", "E001", "S001", "--line", "P1=严格零跨进程轮询与零冗余拷贝", "--line", "O2=图元闭环与豁免决议完备")
        self.assertFalse(baseline_file.exists())
        self.ok("epic", "close", "E001")
        self.ok("check", "E001")

        readme_md = (epic_dir / "README.md").read_text(encoding="utf-8")
        task_md = (epic_dir / "tasks" / "S001.md").read_text(encoding="utf-8")
        for expected_in_readme in (
            "## 背景与预期效果",
            "统一以 JSON 为唯一事实源并自动转译人类视图",
            "正式采用单页全景加子任务视图并授权改公共层",
            "已替代的历史决议（1 条）",
            "## 公共层修改职责说明",
            "## 验证证据台账",
            "### 盘点未闭合与豁免明细",
            "旧球体延后",
            "### S001: 三维几何图元迁回实现",
            "严格零跨进程轮询与零冗余拷贝",
            "操作审计流水",
        ):
            self.assertIn(expected_in_readme, readme_md)
        for expected_in_task_md in (
            "[← 返回 Epic 总览",
            "涉及渲染核心状态与显存生命周期",
            "## 方案承接与实施设计",
            "按身份特化精简着色器并复用常驻网格",
            "## 关键路径与入口",
            "`src/a.txt`",
            "## 执行补充与交付说明",
            "## 最新收尾核对",
            "## 验证证据台账",
            "## 完成前逐条复盘",
            "严格零跨进程轮询与零冗余拷贝",
        ):
            self.assertIn(expected_in_task_md, task_md)


class ExecutionHardening(Host):
    def setUp(self) -> None:
        super().setUp()
        import subprocess
        for d in ("mod_a", "mod_b", "mod_c", "core", "plugins/foo", "shared/sdk"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
            (self.root / d / "seed.txt").write_text("seed\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "init"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def test_post_start_out_of_scope_uncommitted_sequence_and_checkpoint_conflict_gate(self) -> None:
        self.ok(
            "epic", "create", "多子任务连续不提交执行防越界验证",
            "--outcome", "完成模块A与模块B联动且不触碰核心禁区",
            "--acceptance", "A与B验收通过",
            "--principle", "严禁越界修改未授权目录",
            "--confirmation", "确认原则并执行",
            "--write", "mod_a/**", "--write", "mod_b/**",
            "--forbidden", "core/**",
        )
        # S001 modifies mod_a/a.cpp and closes WITHOUT git commit
        self.ok("task", "create", "E001", "实现模块A", "--depth", "Medium", "--depth-reason", "单模块改造",
                "--oblige", "模块A完成", "--derives", "O1", "--write", "mod_a/**")
        self.ok("task", "start", "E001", "S001")
        (self.root / "mod_a" / "a.cpp").write_text("int a = 1;\n", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=严格守在mod_a内", "--line", "O2=模块A验证通过")

        # S002 starts while mod_a/a.cpp is STILL dirty/uncommitted in git worktree!
        self.ok("task", "create", "E001", "实现模块B", "--depth", "Medium", "--depth-reason", "单模块改造",
                "--oblige", "模块B完成", "--derives", "O1", "--write", "mod_b/**")
        self.ok("task", "start", "E001", "S002")
        (self.root / "mod_b" / "b.cpp").write_text("int b = 2;\n", encoding="utf-8")
        s2_clean = json.loads(self.ok("scope", "E001", "S002", "--json"))
        self.assertEqual(s2_clean["conflicts"], [])
        self.assertIn("mod_b/b.cpp", s2_clean["attributed"])
        self.assertIn("mod_a/a.cpp", s2_clean["unattributed"])

        # Now S002 sneaks unauthorized edits to core/forbidden.h and mod_c/sneak.cpp AFTER task start!
        (self.root / "core" / "forbidden.h").write_text("// illegal\n", encoding="utf-8")
        (self.root / "mod_c" / "sneak.cpp").write_text("// out of scope\n", encoding="utf-8")
        self.fails("scope", "E001", "S002", needle="forbidden")
        # checkpoint --verdict aligned MUST be blocked by hard conflict gate!
        self.fails("checkpoint", "E001", "S002", "--verdict", "aligned", needle="I9")
        # checkpoint --verdict deviated is allowed so deviation is recorded in history
        self.ok("checkpoint", "E001", "S002", "--verdict", "deviated", "--note", "误改core与mod_c，回退core并核实外源改动")

        # Revert core/forbidden.h; declare mod_c/** as concurrent external user edit via --foreign
        (self.root / "core" / "forbidden.h").unlink()
        self.ok("evidence", "E001", "--obligations", "O1,O3", "--scope", "full", "--locator", "out/x", "--task", "S002")
        self.ok("checkpoint", "E001", "S002", "--verdict", "aligned", "--foreign", "mod_c/**")
        self.ok("close", "E001", "S002", "--foreign", "mod_c/**", "--line", "P1=已清理误改", "--line", "O3=模块B验证通过")

    def test_layer_coupling_rules_and_ownership_contract(self) -> None:
        policy = {
            "public_layers": ["shared/sdk/**"],
            "public_layer_justification": ["why", "boundary"],
            "layer_coupling_rules": [
                {
                    "name": "plugin-with-sdk",
                    "sides": [["plugins/**"], ["shared/sdk/**"]],
                    "message": "插件子任务禁止默认顺带修改公共SDK",
                }
            ],
        }
        (self.root / "doc_llm" / "dlm.policy.json").write_text(json.dumps(policy), encoding="utf-8")
        self.ok(
            "epic", "create", "跨层职责耦合拦截测试",
            "--outcome", "验证跨层耦合规则",
            "--acceptance", "规则生效",
            "--principle", "插件语义不下沉公共SDK",
            "--confirmation", "确认原则",
            "--write", "plugins/**", "--write", "shared/sdk/**",
        )
        # Coupled subtask without user --coupling-decision is rejected by I9
        self.fails(
            "task", "create", "E001", "混写插件与SDK",
            "--depth", "High", "--depth-reason", "跨层",
            "--oblige", "完成联动", "--derives", "O1",
            "--write", "plugins/foo/**", "--write", "shared/sdk/**",
            needle="plugin-with-sdk",
        )
        # User explicitly authorizes coupled task via D2 + ownership contract
        self.ok("decide", "E001", "--source", "user", "--kind", "scope",
                "--quote", "本次允许同一子任务补齐SDK纯几何值结构并接入foo插件", "--summary", "授权同单联调")
        self.ok(
            "task", "create", "E001", "获批联动子任务",
            "--depth", "High", "--depth-reason", "跨层契约对齐",
            "--oblige", "完成联动", "--derives", "O1",
            "--write", "plugins/foo/**", "--write", "shared/sdk/**",
            "--coupling-decision", "D2",
            "--owner-role", "shared/sdk 仅定义通用纯值几何头，foo 插件持有全部业务状态",
            "--forbidden-sink", "严禁把 foo 插件参数枚举写入 shared/sdk",
        )
        self.ok("justify", "E001", "S001", "--layer", "shared/sdk/**",
                "--field", "why=通用纯值几何头", "--field", "boundary=零插件枚举泄漏", "--decision", "D2")
        brief_json = json.loads(self.ok("task", "start", "E001", "S001", "--json"))
        self.assertIn("纯值几何头", brief_json["task"]["owner_role"])
        self.assertIn("严禁把 foo", brief_json["task"]["forbidden_sink"])
        task_md = (next((self.root / "doc_llm" / "Tasks").glob("E001_*")) / "tasks" / "S001.md").read_text(encoding="utf-8")
        self.assertIn("数据/状态归属 (owner_role)", task_md)
        self.assertIn("禁止下沉/复制边界 (forbidden_sink)", task_md)

    def test_auto_guardrails_and_derived_origin_quote_in_brief(self) -> None:
        (self.root / "plugins" / "AGENTS.md").write_text("# 插件模块边界\n严禁直接读写宿主全局单例。\n", encoding="utf-8")
        dom_dir = self.root / "doc_llm" / "Domains" / "01_plugins"
        l2_dir = dom_dir / "L2_Modules"
        l2_dir.mkdir(parents=True, exist_ok=True)
        (dom_dir / "L0_plugins.md").write_text("# L0 插件域红线\n保持无状态纯算子契约。\n", encoding="utf-8")
        (l2_dir / "L2_foo.md").write_text(
            "---\ndomain: \"01_plugins\"\nmodule: \"foo\"\nmatch_globs:\n  - \"plugins/foo/**\"\nstatus: \"已实现\"\nlast_updated: \"2026-11-18\"\n---\n# Foo 算子实现规范\n",
            encoding="utf-8",
        )
        self.ok(
            "epic", "create", "自动挂载模块红线与原话直出",
            "--outcome", "简报自动注入红线与原话",
            "--acceptance", "简报字段完整",
            "--principle", "严禁偏离用户原话",
            "--confirmation", "只做无状态纯算子，绝不加缓存开关",
            "--write", "plugins/**",
        )
        self.ok("oblige", "E001", "交付foo顶层能力", "--owner", "epic", "--origin", "D1")
        self.ok(
            "task", "create", "E001", "实现foo算子",
            "--depth", "Medium", "--depth-reason", "单算子实现",
            "--oblige", "完成foo核心计算与单测", "--derives", "O2",
            "--write", "plugins/foo/**",
        )
        b_json = json.loads(self.ok("brief", "E001", "S001", "--json"))
        guard_paths = [g["path"] for g in b_json["auto_guardrails"]]
        self.assertIn("plugins/AGENTS.md", guard_paths)
        self.assertIn("doc_llm/Domains/01_plugins/L0_plugins.md", guard_paths)
        self.assertIn("doc_llm/Domains/01_plugins/L2_Modules/L2_foo.md", guard_paths)
        # O3 derives from O2 which originates from D1 -> verbatim user quote must be traced automatically!
        o3_entry = [o for o in b_json["obligations"]["owns"] if o["id"] == "O3"][0]
        self.assertEqual(o3_entry["origin_decision"], "D1")
        self.assertIn("绝不加缓存开关", o3_entry["origin_quote"])
        b_text = self.ok("brief", "E001", "S001")
        self.assertIn("[自动挂载 module-agents] plugins/AGENTS.md", b_text)
        self.assertIn("[自动挂载 domain-L0] doc_llm/Domains/01_plugins/L0_plugins.md", b_text)
        self.assertIn("溯源 D1 原话", b_text)

    def test_zero_overwrite_history_chains_and_git_commit_provenance(self) -> None:
        self.ok(
            "epic", "create", "全追加式历史账本与Git锚点回溯",
            "--outcome", "保留完整核对与重开演进链",
            "--acceptance", "全链路可回溯",
            "--principle", "历史记录零覆盖丢失",
            "--confirmation", "确认执行全追加式账本验证",
            "--write", "mod_a/**",
        )
        self.ok("task", "create", "E001", "实现并经历返工的子任务",
                "--depth", "Medium", "--depth-reason", "验证返工链",
                "--oblige", "完整处理正常与空输入", "--derives", "O1", "--write", "mod_a/**")
        self.ok("task", "start", "E001", "S001")
        (self.root / "mod_a" / "work.cpp").write_text("int round1 = 1;\n", encoding="utf-8")
        self.ok("checkpoint", "E001", "S001", "--verdict", "deviated", "--note", "首轮编译缺头文件，已补齐")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--note", "首轮常规输入通过")
        self.ok("close", "E001", "S001", "--line", "P1=首轮自检认为通过", "--line", "O2=常规输入已测")

        # User review catches omission on empty input -> reopen --cause omission!
        self.ok("reopen", "E001", "O2", "--cause", "omission", "--note", "复检发现空输入未防呆")
        (self.root / "mod_a" / "work.cpp").write_text("int round2_fixed = 2;\n", encoding="utf-8")
        self.ok("checkpoint", "E001", "S001", "--verdict", "pending", "--note", "已补空输入保护，待复检确认")
        self.ok("evidence", "E001", "--obligations", "O1,O2", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned", "--note", "正常与空输入均验证通过")
        self.ok("close", "E001", "S001", "--line", "P1=全程保留两轮演进记录", "--line", "O2=正常与空输入完整闭环")
        self.ok("epic", "close", "E001")
        self.ok("check", "E001")

        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        ledger_data = json.loads((epic_dir / "ledger.json").read_text(encoding="utf-8"))
        s1 = ledger_data["tasks"][0]
        self.assertEqual(len(s1["checkpoints"]), 4)
        self.assertEqual([c["verdict"] for c in s1["checkpoints"]], ["deviated", "aligned", "pending", "aligned"])
        self.assertEqual(len(s1["reviews"]), 2)
        self.assertEqual(s1["reviews"][0]["superseded_by_reopen"]["cause"], "omission")
        self.assertNotIn("superseded_by_reopen", s1["reviews"][1])
        o2 = [o for o in ledger_data["obligations"] if o["id"] == "O2"][0]
        self.assertEqual(len(o2["reopens"]), 1)
        self.assertEqual(o2["reopens"][0]["note"], "复检发现空输入未防呆")
        # Git commit SHA provenance recorded across start, evidence, close, and epic close
        self.assertTrue(s1["started_git_heads"].get("."))
        self.assertTrue(ledger_data["evidence"][0]["git_heads"].get("."))
        self.assertTrue(s1["reviews"][1]["git_heads"].get("."))
        self.assertTrue(ledger_data["epic"]["closed_git_heads"].get("."))

        readme_md = (epic_dir / "README.md").read_text(encoding="utf-8")
        task_md = (epic_dir / "tasks" / "S001.md").read_text(encoding="utf-8")
        for view_text in (readme_md, task_md):
            self.assertIn("历史核对与返工演进记录", view_text)
            self.assertIn("首轮编译缺头文件，已补齐", view_text)
            self.assertIn("复检发现空输入未防呆", view_text)
            self.assertIn("首轮自检认为通过", view_text)
            self.assertIn("全程保留两轮演进记录", view_text)
            self.assertIn("~~V1[overclaimed]~~", view_text)

    def test_completed_task_deleted_legacy_source_warns_without_breaking_check(self) -> None:
        (self.root / "mod_a" / "legacy_ipc.cpp").write_text("// old ipc\n", encoding="utf-8")
        self.ok(
            "epic", "create", "清理历史代码不腐化已完成账本",
            "--outcome", "旧源码删除后历史已完成任务不报错",
            "--acceptance", "dlm check 保持通过",
            "--principle", "不因后续清理破坏历史账本",
            "--confirmation", "确认原则",
            "--write", "mod_a/**",
        )
        # Missing source on active/draft task still fails I1!
        self.fails("task", "create", "E001", "引用不存在文件", "--depth", "Lite", "--depth-reason", "x",
                   "--oblige", "x", "--derives", "O1", "--write", "mod_a/**",
                   "--source", "mod_a/nonexistent.cpp::阅读", needle="I1")
        # Valid source at execution time -> S001 completes -> S002 later deletes legacy_ipc.cpp -> dlm check stays 0!
        self.ok("task", "create", "E001", "先迁移接口", "--depth", "Lite", "--depth-reason", "迁移",
                "--oblige", "接口迁完", "--derives", "O1", "--write", "mod_a/**",
                "--source", "mod_a/legacy_ipc.cpp::核对旧接口")
        self.ok("task", "start", "E001", "S001")
        self.ok("evidence", "E001", "--obligations", "O1,O2", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=满足原则", "--line", "O2=接口已迁完")
        (self.root / "mod_a" / "legacy_ipc.cpp").unlink()
        chk_out = self.ok("check", "E001")
        self.assertIn("[WARN] I1", chk_out)

    def test_kb_check_json_merges_multiple_dirs_and_render_rebases_links_and_investigation_tables(self) -> None:
        # 1. dlm kb scaffold + dlm kb check --json with no explicit path merges 00_Global + Domains + SOPs into one valid JSON object
        self.ok("kb", "scaffold", "init-project", "测试知识库")
        kb_json_raw = self.ok("kb", "check", "--json")
        kb_json = json.loads(kb_json_raw)
        self.assertEqual(kb_json["summary"]["error"], 0)
        self.assertIn("messages", kb_json)

        # 2. Investigation task that also owns an obligation + relative links across README.md vs tasks/S001.md
        self.ok(
            "epic", "create", "调研表格分隔与跨层级相对链接重定位",
            "--outcome", "验证GFM表格空行与链接重定位",
            "--acceptance", "格式零缺陷",
            "--principle", "生成的Markdown必须严格合法",
            "--confirmation", "确认原则",
            "--write", "mod_a/**",
        )
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        (epic_dir / "references").mkdir(exist_ok=True)
        (epic_dir / "references" / "audit.md").write_text("# 审计记录\n", encoding="utf-8")
        self.ok(
            "task", "create", "E001", "带义务的调研任务",
            "--kind", "investigation",
            "--question", "边界如何划分？",
            "--stop", "产出审计报告",
            "--depth", "Medium", "--depth-reason", "全模块调用链盘查",
            "--oblige", "交付完整盘查结论", "--derives", "O1",
            "--design", "详见 [审计记录](../references/audit.md) 与 [同报告](references/audit.md)",
            "--entrypoint", "交付物：[审计记录](../references/audit.md)",
        )
        readme_md = (epic_dir / "README.md").read_text(encoding="utf-8")
        task_md = (epic_dir / "tasks" / "S001.md").read_text(encoding="utf-8")
        # In README.md (at epic_dir), ../references/audit.md is rebased to references/audit.md!
        self.assertIn("](references/audit.md)", readme_md)
        self.assertNotIn("](../references/audit.md)", readme_md)
        # In tasks/S001.md (at epic_dir/tasks), references/audit.md is rebased to ../references/audit.md!
        self.assertIn("](../references/audit.md)", task_md)
        self.assertNotIn("](references/audit.md)", task_md)
        # Blank line exists between `- **停止条件**` and `| 角色 | ID |` GFM table!
        self.assertIn("- **停止条件**：产出审计报告\n\n| 角色 |", task_md)

    def test_default_pre_start_forward_shift_reorder_mid_epic_before_insertion_and_next(self) -> None:
        self.ok(
            "epic", "create", "未开工默认前置顺移重排与单调拓扑推进",
            "--outcome", "子任务编号与拓扑执行序严格一致",
            "--acceptance", "全链路按S001至S004自然推进",
            "--principle", "严禁跳号倒挂与循环依赖",
            "--confirmation", "确认默认启用未开工前置顺移重排",
            "--write", "mod_a/**", "--write", "mod_b/**",
        )
        self.ok("artifact", "E001", "--text", "底层核心契约", "--state", "planned")
        self.ok("artifact", "E001", "--text", "反向环路测试产物", "--state", "planned")

        # Create consumer FIRST (needs A1), independent task SECOND, and A1 producer THIRD!
        self.ok("task", "create", "E001", "上层消费任务", "--depth", "Medium", "--depth-reason", "消费A1",
                "--oblige", "完成消费端接入", "--derives", "O1", "--needs", "A1:contract", "--write", "mod_b/**")
        self.ok("task", "create", "E001", "独立外围任务", "--depth", "Lite", "--depth-reason", "独立模块",
                "--oblige", "完成独立模块", "--derives", "O1", "--write", "mod_b/**")
        reord_out = self.ok(
            "task", "create", "E001", "底层底座生产任务", "--depth", "High", "--depth-reason", "产出A1契约",
            "--oblige", "交付A1底座", "--derives", "O1", "--produces", "A1", "--write", "mod_a/**",
        )
        self.assertIn("[AUTO-ORDER]", reord_out)

        # Verify automatic forward-shift renumbering: Producer->S001, Consumer->S002, Independent->S003!
        ledger = self.ledger()
        titles = [(t["id"], t["title"]) for t in ledger.collection("S")]
        self.assertEqual(titles, [
            ("S001", "底层底座生产任务"),
            ("S002", "上层消费任务"),
            ("S003", "独立外围任务"),
        ])
        self.assertEqual(ledger.get("A1", "A")["producer"], "S001")
        self.assertEqual(ledger.get("O4", "O")["owner"], "S001")
        self.assertEqual(ledger.get("O2", "O")["owner"], "S002")

        # Dependency cycle S001 -> S002 -> S001 is deterministically rejected with I6!
        self.ok("task", "edit", "E001", "S002", "--produces", "A2")
        self.fails("task", "edit", "E001", "S001", "--add-need", "A2:contract", needle="I6")

        # dlm next recommends S001 [W1]; skipping ahead to ready S003 without --allow-out-of-order is rejected!
        nxt = json.loads(self.ok("next", "E001", "--json"))
        self.assertEqual(nxt["recommended"]["id"], "S001")
        self.fails("task", "start", "E001", "S003", needle="I6")

        # Complete S001 (S001 is now locked!) and advance A1 -> contract
        self.ok("task", "start", "E001", "S001")
        self.ok("artifact", "E001", "--set", "A1", "--state", "contract")
        self.ok("evidence", "E001", "--obligations", "O4", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=按序推进", "--line", "O4=底座A1已发布")

        # Cannot insert --before locked S001, CAN insert --before unstarted S002!
        self.fails(
            "task", "create", "E001", "试图插在已完成任务前", "--depth", "Lite", "--depth-reason", "x",
            "--oblige", "x", "--derives", "O1", "--before", "S001", "--write", "mod_a/**",
            needle="I6",
        )
        self.ok(
            "task", "create", "E001", "中途补齐S002前置适配", "--depth", "Medium", "--depth-reason", "补前置",
            "--oblige", "完成适配层", "--derives", "O1", "--before", "S002", "--write", "mod_a/**",
        )
        titles_after = [(t["id"], t["title"]) for t in self.ledger().collection("S")]
        self.assertEqual(titles_after, [
            ("S001", "底层底座生产任务"),
            ("S002", "中途补齐S002前置适配"),
            ("S003", "上层消费任务"),
            ("S004", "独立外围任务"),
        ])
        self.ok("check", "E001")

    def test_interleaved_out_of_order_active_wave_live_append_reorder(self) -> None:
        self.ok(
            "epic", "create", "并行波次中途追加重排验证",
            "--outcome", "无冲突波次双开期间支持未开工子任务前置插入与后移",
            "--acceptance", "锁定任务编号不变且拓扑无倒置",
            "--principle", "仅重排未开工任务，严禁改动已开工任务编号",
            "--confirmation", "确认启用并行波次中途追加重排",
            "--write", "mod_a/**", "--write", "mod_b/**",
        )
        self.ok("task", "create", "E001", "模块A首轮实现", "--depth", "Medium", "--depth-reason", "基础",
                "--oblige", "模块A基础通过", "--derives", "O1", "--write", "mod_a/**")
        self.ok("task", "create", "E001", "模块A次轮扩展", "--depth", "Medium", "--depth-reason", "冲突后置",
                "--oblige", "模块A扩展通过", "--derives", "O1", "--write", "mod_a/**")
        self.ok("task", "create", "E001", "模块B并行推进", "--depth", "Medium", "--depth-reason", "无冲突并行",
                "--oblige", "模块B独立通过", "--derives", "O1", "--write", "mod_b/**")

        # Start S001 and S003 in parallel (leaving S002 draft in the middle -> interleaved locked/unlocked!)
        self.ok("task", "start", "E001", "S001")
        self.ok(
            "task", "start", "E001", "S003",
            "--allow-parallel", "mod_b与mod_a写集完全隔离",
            "--allow-out-of-order", "无前置依赖提前并行",
        )

        # Cannot insert --before locked active S003, CAN insert --before unlocked draft S002!
        self.fails(
            "task", "create", "E001", "试图插在活跃S003之前", "--depth", "Lite", "--depth-reason", "x",
            "--oblige", "x", "--derives", "O1", "--before", "S003", "--write", "mod_b/**",
            needle="I6",
        )
        self.ok(
            "task", "create", "E001", "中途追加S002前置探针", "--depth", "Lite", "--depth-reason", "先排查",
            "--oblige", "排查契约完成", "--derives", "O1", "--before", "S002", "--write", "mod_a/**",
        )
        interleaved_1 = [(t["id"], t["status"], t["title"]) for t in self.ledger().collection("S")]
        self.assertEqual(interleaved_1, [
            ("S001", "active", "模块A首轮实现"),
            ("S002", "draft", "中途追加S002前置探针"),
            ("S003", "active", "模块B并行推进"),
            ("S004", "draft", "模块A次轮扩展"),
        ])
        self.ok("check", "E001")

        # Now amend unstarted S002 to ALSO depend on active S003 -> S002 shifts cleanly past locked S003!
        self.ok("task", "edit", "E001", "S002", "--add-after", "S003")
        interleaved_2 = [(t["id"], t["status"], t["title"]) for t in self.ledger().collection("S")]
        self.assertEqual(interleaved_2, [
            ("S001", "active", "模块A首轮实现"),
            ("S003", "active", "模块B并行推进"),
            ("S004", "draft", "中途追加S002前置探针"),
            ("S005", "draft", "模块A次轮扩展"),
        ])
        self.assertFalse((self.ledger().dir / "tasks" / "S002.md").exists())
        self.assertTrue((self.ledger().dir / "tasks" / "S004.md").is_file())
        self.assertTrue((self.ledger().dir / "tasks" / "S005.md").is_file())
        self.ok("check", "E001")

        # Illegal backward edge on already-active S001 pointing to later unstarted S004 MUST fail with I6!
        self.fails("task", "edit", "E001", "S001", "--add-after", "S004", needle="I6")

    def test_unstarted_justified_locked_reorder_transitive_bridge_and_exec_history_guard(self) -> None:
        (self.root / "doc_llm" / "dlm.policy.json").write_text(
            json.dumps({
                "public_layers": ["pub/**"],
                "public_layer_justification": ["why"],
            }),
            encoding="utf-8",
        )
        self.ok(
            "epic", "create", "已论证未开工锁定任务后移与传递桥接验证",
            "--outcome", "未开工J绑定任务可排在活跃任务后且严禁已执行任务逆向后移",
            "--acceptance", "全部I6与拓扑断言通过",
            "--principle", "保留J绑定编号不变且严守已执行顺序不可篡改",
            "--confirmation", "确认创建J绑定重排验证Epic",
            "--write", "pub/**", "--write", "mod_a/**", "--write", "mod_b/**",
        )
        self.ok("decide", "E001", "--source", "user", "--kind", "scope", "--quote", "授权修改公共层pub", "--summary", "授权")
        self.ok("task", "create", "E001", "首项模块A活跃", "--depth", "Lite", "--depth-reason", "基础",
                "--oblige", "A通过", "--derives", "O1", "--write", "mod_a/**")
        self.ok("task", "create", "E001", "公共层未开工已论证S002", "--depth", "Medium", "--depth-reason", "公共层",
                "--oblige", "公共层通过", "--derives", "O1", "--write", "pub/**")
        self.ok("justify", "E001", "S002", "--layer", "pub/**", "--field", "why=上游契约提取", "--decision", "D2")
        self.ok("task", "create", "E001", "模块B并行活跃S003", "--depth", "Lite", "--depth-reason", "并行",
                "--oblige", "B通过", "--derives", "O1", "--write", "mod_b/**")

        self.ok("task", "start", "E001", "S001")
        self.ok("task", "start", "E001", "S003", "--allow-parallel", "隔离写集", "--allow-out-of-order", "跳序并行")

        # 1. Even with unlocked==[], editing unstarted J-locked S002 to depend on active S003 MUST place S002 after S003!
        self.ok("task", "edit", "E001", "S002", "--add-after", "S003")
        self.assertEqual(
            [("S001", "active"), ("S003", "active"), ("S002", "draft")],
            [(t["id"], t["status"]) for t in self.ledger().collection("S")],
        )
        self.ok("check", "E001")

        # 2. Illegal backward edge between two executed/active tasks (even when an unlocked draft task exists!) MUST fail I6!
        self.ok("task", "create", "E001", "未开工下游消费S004", "--depth", "Lite", "--depth-reason", "下游",
                "--oblige", "下游通过", "--derives", "O1", "--after", "S002", "--write", "mod_a/**")
        self.fails("task", "edit", "E001", "S001", "--add-after", "S003", needle="I6")

        # 3. Transitive unlocked -> unstarted J-locked S002 -> unlocked S004 bridge maintains monotonic unlocked IDs!
        self.ok("task", "create", "E001", "S002的新增未锁定前置", "--depth", "Lite", "--depth-reason", "前置",
                "--oblige", "前置完成", "--derives", "O1", "--write", "mod_b/**")
        self.ok("task", "edit", "E001", "S002", "--add-after", "S005")
        ordered_bridge = [(t["id"], t["title"]) for t in self.ledger().collection("S")]
        self.assertEqual(ordered_bridge, [
            ("S001", "首项模块A活跃"),
            ("S003", "模块B并行活跃S003"),
            ("S004", "S002的新增未锁定前置"),
            ("S002", "公共层未开工已论证S002"),
            ("S005", "未开工下游消费S004"),
        ])
        self.ok("check", "E001")

    def test_handoff_tail_contiguous_locked_prefix_adopted_tasks_and_baseline_swap(self) -> None:
        from dlm_scope import baseline_cache_file
        self.ok(
            "epic", "create", "尾部收口与历史导入重排验证",
            "--outcome", "锁定尾部任务可排在新增任务之后且已完成任务禁止逆向依赖",
            "--acceptance", "全部拓扑与基线缓存一致",
            "--principle", "仅未开工任务重排，历史与复检绑定编号严禁漂移",
            "--confirmation", "确认创建尾部收口重排验证Epic",
            "--write", "mod_a/**", "--write", "mod_b/**",
        )
        self.ok("task", "create", "E001", "首项已完成实现", "--depth", "Lite", "--depth-reason", "基础",
                "--oblige", "首项完成", "--derives", "O1", "--write", "mod_a/**")
        self.ok("task", "start", "E001", "S001")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=按序收口", "--line", "O2=首项验真通过")

        # Accept a handoff finding into E001 -> creates S002 (handoff_tail=True, contiguous locked prefix [S001, S002])
        self.ok("handoff", "create", "独立复审交接单", "--slug", "tail_rev")
        self.ok("handoff", "add", "X001", "补齐边界检查", "--severity", "P1", "--path", "mod_a/a.py", "--target-epic", "E001")
        self.ok("handoff", "accept", "X001", "F1", "--into", "E001", "--new-task")

        # Live-append S003 (draft) and chain unstarted handoff_tail S002 --add-after S003:
        # S002 keeps its locked ID 'S002' while sitting after S003 in execution order without I6!
        self.ok("task", "create", "E001", "中途追加主线任务", "--depth", "Lite", "--depth-reason", "追加",
                "--oblige", "主线追加完成", "--derives", "O1", "--write", "mod_b/**")
        self.ok("task", "edit", "E001", "S002", "--add-after", "S003")
        ordered_after_tail = [(t["id"], t.get("handoff_tail", False), t["title"]) for t in self.ledger().collection("S")]
        self.assertEqual(ordered_after_tail, [
            ("S001", False, "首项已完成实现"),
            ("S003", False, "中途追加主线任务"),
            ("S002", True, "复检交接尾部收口：X001/F1"),
        ])
        self.ok("check", "E001")

        # Making completed S001 depend on unstarted S003 is still rejected with I6!
        self.fails("task", "edit", "E001", "S001", "--add-after", "S003", needle="I6")

        # Verify two-way baseline cache swap & adopted legacy S01/S01_b preservation on reorder
        lg = self.ledger()
        host = lg.host
        (lg.dir / "subtasks").mkdir(parents=True, exist_ok=True)
        for fn in ("S01_old.md", "S01_ext.md"):
            (lg.dir / "subtasks" / fn).write_text("# Legacy\n", encoding="utf-8")
        lg.collection("S").insert(0, {
            "id": "S01_ext", "title": "Legacy Ext", "file": "subtasks/S01_ext.md",
            "status": "done", "kind": "deliver", "priority": "P2", "depth": "", "depth_reason": "",
            "needs": [], "boundary": {"write": ["mod_a/**"], "generated": []}, "sources": [], "adopted": True,
        })
        lg.collection("S").insert(0, {
            "id": "S01", "title": "Legacy Base", "file": "subtasks/S01_old.md",
            "status": "done", "kind": "deliver", "priority": "P2", "depth": "", "depth_reason": "",
            "needs": [], "boundary": {"write": ["mod_a/**"], "generated": []}, "sources": [], "adopted": True,
        })
        lg.save()
        b_s3 = baseline_cache_file(host, "E001", "S003")
        b_s3.parent.mkdir(parents=True, exist_ok=True)
        b_s3.write_text('{"tag": "orig_S003"}\n', encoding="utf-8")

        self.ok("task", "create", "E001", "插入在S003前的前置任务", "--depth", "Lite", "--depth-reason", "前置",
                "--oblige", "前置通过", "--derives", "O1", "--before", "S003", "--write", "mod_b/**")
        # Legacy S01, S01_ext stay in exact leading order, width stays 3 ('S003'/'S004'), S002 stays tail,
        # and cached baseline for old S003 moved to S004!
        final_order = [(t["id"], t["title"]) for t in self.ledger().collection("S")]
        self.assertEqual(final_order, [
            ("S01", "Legacy Base"),
            ("S01_ext", "Legacy Ext"),
            ("S001", "首项已完成实现"),
            ("S003", "插入在S003前的前置任务"),
            ("S004", "中途追加主线任务"),
            ("S002", "复检交接尾部收口：X001/F1"),
        ])
        self.assertIn("orig_S003", baseline_cache_file(host, "E001", "S004").read_text(encoding="utf-8"))
        self.ok("check", "E001")

    def test_single_active_guard_auto_preserver_contract_downgrade_and_oscillation_breaker(self) -> None:
        self.ok(
            "epic", "create", "防退化自动守卫与防乒乓震荡熔断验证",
            "--outcome", "共享写集强制防退化核验且二次重开硬熔断",
            "--acceptance", "全链路收敛不震荡",
            "--principle", "修改共享模块必须守住前序不变量，禁止无限重开拉锯",
            "--confirmation", "确认启用单活跃锁、防退化守卫与震荡熔断",
            "--write", "mod_a/**", "--write", "mod_b/**",
        )
        self.ok("artifact", "E001", "--text", "模块A内部契约", "--state", "implemented")
        self.ok("task", "create", "E001", "模块A基础实现", "--depth", "Medium", "--depth-reason", "基础状态机",
                "--oblige", "基础读取状态机正常", "--derives", "O1", "--produces", "A1", "--write", "mod_a/**")
        self.ok("task", "create", "E001", "模块A扩展写入", "--depth", "Medium", "--depth-reason", "同目录扩展",
                "--oblige", "扩展写入分支正常", "--derives", "O1", "--needs", "A1:contract", "--write", "mod_a/**")
        self.ok("task", "create", "E001", "模块B下游接入", "--depth", "Medium", "--depth-reason", "消费A1",
                "--oblige", "模块B联调通过", "--derives", "O1", "--needs", "A1:implemented", "--write", "mod_b/**")

        # 1. Complete S001 on mod_a/**
        self.ok("task", "start", "E001", "S001")
        (self.root / "mod_a" / "state.cpp").write_text("int s1 = 1;\n", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", "out/x", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=基础状态机干净", "--line", "O2=基础读取通过")

        # 2. Start S002 -> Single-Active Guard blocks starting S003 concurrently!
        b_s2 = json.loads(self.ok("task", "start", "E001", "S002", "--json"))
        self.fails("task", "start", "E001", "S003", needle="I9")

        # Auto-Preserver: S002 shares mod_a/** with completed S001, so O2 is surfaced in brief & required on close!
        auto_ids = [x["id"] for x in b_s2["obligations"]["auto_preserves"]]
        self.assertIn("O2", auto_ids)
        (self.root / "mod_a" / "writer.cpp").write_text("int s2 = 2;\n", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O3", "--scope", "full", "--locator", "out/x", "--task", "S002")
        self.ok("checkpoint", "E001", "S002", "--verdict", "aligned")
        checklist_s2 = json.loads(self.ok("close", "E001", "S002", "--print-checklist"))
        self.assertIn("O2", checklist_s2)
        # Closing S002 without reviewing auto-preserved O2 fails K4!
        self.fails("close", "E001", "S002", "--line", "P1=满足原则", "--line", "O3=扩展写入通过", needle="防退化守卫")
        self.ok("close", "E001", "S002", "--line", "P1=满足原则", "--line", "O3=扩展写入通过",
                "--line", "O2=已联跑读取状态机回归无退化")

        # 3. Start S003; test Single-Active Guard on `reopen --cause omission` AND Contract Downgrade Auto-Block!
        self.ok("task", "start", "E001", "S003")
        # 1st substantive reopen of O3 while S003 is active -> S002 becomes `blocked` (never 2nd active!)
        reopen1_out = self.ok("reopen", "E001", "O3", "--cause", "omission", "--note", "漏测只读文件句柄")
        self.assertIn("blocked", reopen1_out)
        self.assertEqual(self.ledger().task("S002")["status"], "blocked")
        self.assertEqual(self.ledger().task("S003")["status"], "active")

        # Downgrading A1 from implemented -> planned automatically blocks active consumer S003!
        art_out = self.ok("artifact", "E001", "--set", "A1", "--state", "planned")
        self.assertIn("[BLOCK]", art_out)
        self.assertEqual(self.ledger().task("S003")["status"], "blocked")

        # Restore A1 -> implemented, finish S002 rework (round 2), then trigger 2nd reopen on O3 -> Circuit Breaker I8!
        self.ok("artifact", "E001", "--set", "A1", "--state", "implemented")
        self.ok("task", "start", "E001", "S002")
        self.ok("evidence", "E001", "--obligations", "O3", "--scope", "full", "--locator", "out/x", "--task", "S002")
        self.ok("checkpoint", "E001", "S002", "--verdict", "aligned")
        self.ok("close", "E001", "S002", "--line", "P1=修复完成", "--line", "O3=只读句柄已测",
                "--line", "O2=基础读取回归保持通过")

        # 2nd substantive reopen of O3 WITHOUT user decision is blocked by Oscillation Circuit Breaker!
        self.fails("reopen", "E001", "O3", "--cause", "regression", "--by", "S003",
                   "--note", "S003接入时又撞坏写入分支", needle="防乒乓震荡硬熔断")
        # With explicit user decision D2, S003 consolidates O3 + O4 in one task without reopening S002!
        self.ok("decide", "E001", "--source", "user", "--kind", "scope",
                "--quote", "批准将O3并入S003统一收敛并建立联合回归", "--summary", "合并O3至S003收敛")
        self.ok("reopen", "E001", "O3", "--cause", "regression", "--by", "S003", "--decision", "D2",
                "--note", "并入S003统一联调收敛")
        self.assertEqual(self.ledger().task("S002")["status"], "done")
        self.assertEqual(self.ledger().get("O3", "O")["owner"], "S003")

        self.ok("task", "start", "E001", "S003")
        self.ok("evidence", "E001", "--obligations", "O1,O3,O4", "--scope", "full", "--locator", "out/x", "--task", "S003")
        self.ok("checkpoint", "E001", "S003", "--verdict", "aligned")
        self.ok("close", "E001", "S003", "--line", "P1=就地合并收敛零拉锯", "--line", "O3=写入分支联合回归通过",
                "--line", "O4=模块B联调通过")
        self.ok("epic", "close", "E001")
        self.ok("check", "E001")

    def test_epic_local_references_and_cold_start_drift_guards(self) -> None:
        (self.root / "docs").mkdir()
        (self.root / "docs" / "E001_bad_spec.md").write_text("# Misplaced Spec\n## Contract\n", encoding="utf-8")
        (self.root / "docs" / "architecture_roadmap.md").write_text("# Shared Roadmap\n## Overview\n", encoding="utf-8")
        (self.root / "src" / "e001_runner.py").write_text("print('ok')\n", encoding="utf-8")

        self.epic()
        epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))

        # 1. Misplaced Epic-specific doc outside <tasks>/E001_*/ (e.g. docs/E001_*.md) & ephemeral brain paths fail I13!
        self.fails(
            "task", "create", "E001", "T1", "--depth", "High", "--depth-reason", "r",
            "--oblige", "x", "--derives", "O1", "--write", "src/**",
            "--source", "docs/E001_bad_spec.md#Contract::spec",
            needle="I13",
        )
        self.fails(
            "epic", "edit", "E001",
            "--background", "详见 docs/E001_bad_spec.md 中的细则",
            needle="I13",
        )
        self.fails(
            "task", "create", "E001", "T1", "--depth", "High", "--depth-reason", "r",
            "--oblige", "x", "--derives", "O1", "--write", "src/**",
            "--notes", "详见 file:///C:/Users/demo/.gemini/antigravity/brain/123/plan.md",
            needle="I13",
        )
        # Out-of-scope repository pull / clone / cross-device sync prose fails I13 in both ledger fields & references/*.md!
        self.fails(
            "epic", "edit", "E001",
            "--background", "在另一台设备拉取聚合根仓后，运行初始化脚本再开始开发。",
            needle="I13",
        )
        self.fails(
            "task", "create", "E001", "T1", "--depth", "High", "--depth-reason", "r",
            "--oblige", "x", "--derives", "O1", "--write", "src/**",
            "--design", "先执行\ngit pull origin main\n再修改源码。",
            needle="I13",
        )

        # Shared cross-Epic roadmap doc & code scripts named e001_*.py remain allowed
        items_12 = ",".join(f"item_{i:02d}" for i in range(1, 13))
        self.ok("inv", "new", "N1", "--epic", "E001", "--reference", "12项全集", "--items", items_12)
        self.ok("artifact", "E001", "--text", "基础契约产物")
        self.ok(
            "task", "create", "E001", "批量契约落地", "--depth", "Max", "--depth-reason", "多消费者契约",
            "--oblige", "完成全部 12 项契约", "--coverage", "full", "--population", "N1", "--derives", "O1",
            "--produces", "A1", "--write", "src/**",
            "--entrypoint", "src/a.txt", "--entrypoint", "src/e001_runner.py",
            "--notes", "交付 src/a.txt, src/e001_runner.py 并登记实测回执证据。",
        )

        # 2. Cold-start signals fire on path-echoing boilerplate notes, unanchored Max task, & 12-item full inventory without spec
        pc_warn = self.ok("plan-check", "E001")
        self.assertIn("仅重复罗列交付路径", pc_warn)
        self.assertIn("缺少方案承接 design 与必读来源", pc_warn)
        self.assertIn("未在", pc_warn)

        # Placing out-of-scope sync prose inside <EpicDir>/references/*.md is also caught by I13
        bad_ref = epic_dir / "references" / "E001_execution_spec.md"
        bad_ref.parent.mkdir(parents=True, exist_ok=True)
        bad_ref.write_text("# E001 规范\n\n在另一台设备拉取聚合根仓后，运行测试。\n", encoding="utf-8")
        self.fails("check", "E001", needle="I13")

        # 3. Placing companion spec inside <EpicDir>/references/ resolves shorthand, projects links, and clears signals
        ref_spec = epic_dir / "references" / "E001_execution_spec.md"
        ref_spec.parent.mkdir(parents=True, exist_ok=True)
        ref_spec.write_text("# E001 权威实施规范\n\n## 逐项契约与防坑红线\n\n详细规格。\n", encoding="utf-8")

        self.ok(
            "task", "edit", "E001", "S001",
            "--design", "按逐项契约矩阵与稳定键投影实现 12 项能力，统一走单候选原子回滚。",
            "--notes", "【防漂移红线】1) 严禁越权整表覆盖绕过命令写守卫；2) 构造期必须立即执行初态投影；3) 端口缺值严禁回退旧值。",
            "--add-source", "references/E001_execution_spec.md#逐项契约与防坑红线::逐项对齐契约与防坑断言",
            "--add-source", "docs/architecture_roadmap.md#Overview::对齐全局路线边界",
            "--add-source", "src/e001_runner.py::复用执行脚本入口",
        )
        self.ok(
            "task", "create", "E001", "下游收口验真", "--depth", "High", "--depth-reason", "双形态核验",
            "--oblige", "收口验证通过", "--derives", "O1", "--needs", "A1:contract", "--write", "src/**",
            "--design", "验证全部产物装载与逆序释放。",
        )

        pc_clean = self.ok("plan-check", "E001")
        self.assertNotIn("SIGNAL", pc_clean)
        self.assertIn("阻断 0，粒度信号 0", pc_clean)

        readme_text = (epic_dir / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Epic 内部参考规格", readme_text)
        self.assertIn("[references/E001_execution_spec.md](references/E001_execution_spec.md)", readme_text)
        s1_text = (epic_dir / "tasks" / "S001.md").read_text(encoding="utf-8")
        self.assertIn("[references/E001_execution_spec.md](../references/E001_execution_spec.md)", s1_text)

        # Even S002 (which didn't explicitly add references/E001_execution_spec.md to --source) gets it auto-mounted in brief!
        b2_text = self.ok("brief", "E001", "S002")
        self.assertIn("[Epic 内部规格]", b2_text)
        self.assertIn("E001_execution_spec.md", b2_text)
        b2_json = json.loads(self.ok("brief", "E001", "S002", "--json"))
        self.assertEqual(len(b2_json["epic_references"]), 1)
        self.ok("check", "E001")


class HandoffAndConcurrency(Host):
    def setUp(self) -> None:
        import subprocess
        super().setUp()
        for d in ("mod_a/sub", "mod_b", "plugins/loc", "shared/sdk"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
            (self.root / d / "seed.cpp").write_text("int seed = 0;\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "init"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def test_patterns_overlap_suffix_wildcards_and_cas_lock_safety(self) -> None:
        import dlm_paths
        from dlm_config import DlmError, load_host
        from dlm_model import Ledger, dlm_lock

        self.assertTrue(dlm_paths.patterns_overlap("src/**/*.cpp", "src/core/**"))
        self.assertTrue(dlm_paths.patterns_overlap("plugins/*/node/*.cpp", "plugins/loc/node/plugin.cpp"))
        self.assertFalse(dlm_paths.patterns_overlap("src/**/*.cpp", "src/**/*.hpp"))
        self.assertFalse(dlm_paths.patterns_overlap("mod_a/**", "mod_b/**"))

        self.epic("--write", "mod_a/**")
        host = load_host(self.root)
        # Re-entrant lock must not deadlock and must clean up its lock file on outermost exit
        with dlm_lock(host, "epic_E001"):
            with dlm_lock(host, "epic_E001"):
                lock_file = host.cache_dir / "dlm" / "locks" / "epic_E001.lock"
                self.assertTrue(lock_file.is_file())
        self.assertFalse((host.cache_dir / "dlm" / "locks" / "epic_E001.lock").exists())

        # SHA-256 CAS detects concurrent disk modification and refuses lost updates
        stale_ledger = Ledger.load(host, "E001")
        self.ok("epic", "edit", "E001", "--background", "另一并发会话写入的背景")
        stale_ledger.epic["background"] = "过期副本覆盖尝试"
        with self.assertRaises(DlmError) as ctx:
            stale_ledger.save()
        self.assertIn("并发写入冲突", str(ctx.exception))

    def test_zero_midstream_preemption_epic_tail_gate_and_anti_freeriding_closure(self) -> None:
        # E001 has S001, S002 and exit artifact A1 produced by S002
        self.ok(
            "epic", "create", "运行时热切槽",
            "--outcome", "完成生产槽与内存克隆热切换",
            "--acceptance", "全部切槽与封帧回归通过",
            "--principle", "严禁持锁调用外部视口虚接口",
            "--confirmation", "确认原则并开始",
            "--write", "mod_a/**",
            "--forbidden", "shared/sdk/**",
        )
        self.ok("artifact", "E001", "--text", "热切槽完整交付物", "--state", "planned")
        self.ok(
            "task", "create", "E001", "生产槽基础守门", "--depth", "High", "--depth-reason", "状态机",
            "--oblige", "S001守门通过", "--derives", "O1", "--write", "mod_a/**",
            "--design", "实现基础槽位互斥守门。",
        )
        self.ok(
            "task", "create", "E001", "切槽原子交换", "--depth", "High", "--depth-reason", "并发排空",
            "--oblige", "S002切槽通过", "--derives", "O1", "--write", "mod_a/**", "--produces", "A1",
            "--after", "S001", "--design", "实现排空与原子交换。",
        )
        self.ok("task", "start", "E001", "S001")
        (self.root / "mod_a" / "slot.cpp").write_text("int slot = 1;\n", encoding="utf-8")

        # Snapshot ledger.json and backlog.md mtimes/bytes BEFORE delivering X001
        epic_dir = self.root / "doc_llm" / "Tasks" / "E001_epic"
        if not epic_dir.is_dir():
            epic_dir = next((self.root / "doc_llm" / "Tasks").glob("E001_*"))
        ledger_bytes_before = (epic_dir / "ledger.json").read_bytes()
        backlog_bytes_before = (self.root / "doc_llm" / "Tasks" / "backlog.md").read_bytes()

        # Negative: report containing machine-local session scratch path is rejected by I13
        bad_rep = self.root / "out" / "bad_report.md"
        bad_rep.parent.mkdir(parents=True, exist_ok=True)
        bad_rep.write_text("# Bad\nSee C:\\Users\\alice\\.gemini\\antigravity\\brain\\abc\\scratch.md\n", encoding="utf-8")
        self.fails("handoff", "create", "脏报告测试", "--report-file", str(bad_rep), needle="I13")

        # Deliver clean X001 with host-root file:/// URI auto-rewriting + inventory.json
        raw_rep = self.root / "out" / "arch_review.md"
        root_uri = (self.root / "mod_a" / "slot.cpp").resolve().as_uri()
        raw_rep.write_text(
            "# 全仓架构复检报告\n\n## [P0-1] 封帧强引用泄漏与持锁调视口\n\n"
            f"详见 [slot.cpp]({root_uri}#L1) 强引用堆积。\n\n"
            "## [P2-1] 静态边界脚本补强\n\n建议补充扫描规则。\n",
            encoding="utf-8",
        )
        inv_src = self.root / "out" / "arch_inv.json"
        inv_src.write_text(
            json.dumps({
                "name": "arch_objects",
                "reference": "架构图谱",
                "counts": {"total": 3, "pass": 1, "fail": 1, "gap": 1, "na": 0, "blocked": 0, "pending": 0},
                "items": [
                    {"id": "OBJ-01", "key": "base", "status": "pass"},
                    {"id": "OBJ-02", "key": "leak", "status": "fail"},
                    {"id": "OBJ-03", "key": "script", "status": "gap"},
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.ok(
            "handoff", "create", "架构深度复检交接包",
            "--slug", "arch_review",
            "--report-file", str(raw_rep),
            "--inventory-file", str(inv_src),
            "--reviewer-context", "独立只读架构复检",
        )
        self.ok(
            "handoff", "add", "X001", "封帧强引用每帧堆积导致连续运行内存泄漏",
            "--severity", "P0", "--code", "P0-1",
            "--path", "mod_a/slot.cpp",
            "--report-heading", "[P0-1] 封帧强引用泄漏与持锁调视口",
            "--summary", "移除永久强引用列表，解锁后再回调视口",
            "--fix-hint", "改用轻量在途计数并在锁外调用视口接口",
            "--source-epic", "E001", "--target-epic", "E001",
        )
        self.ok(
            "handoff", "add", "X001", "静态边界扫描规则补强",
            "--severity", "P2", "--code", "P2-1",
            "--path", "mod_a/slot.cpp",
            "--report-heading", "[P2-1] 静态边界脚本补强",
            "--target-epic", "E001",
        )

        # Verify ZERO bytes changed in E001/ledger.json and backlog.md!
        self.assertEqual(ledger_bytes_before, (epic_dir / "ledger.json").read_bytes())
        self.assertEqual(backlog_bytes_before, (self.root / "doc_llm" / "Tasks" / "backlog.md").read_bytes())
        sanitized_md = (self.root / "doc_llm" / "Tasks" / "_handoffs" / "X001_arch_review" / "report.md").read_text(encoding="utf-8")
        self.assertNotIn("file:///", sanitized_md)
        self.assertIn("mod_a/slot.cpp#L1", sanitized_md)

        # S001 completes WITHOUT any preemption or [HANDOFF-SWEEP] noise while S002 is still draft!
        (self.root / "doc_llm" / "Tasks" / epic_dir.name / "evidence").mkdir(parents=True, exist_ok=True)
        ev1 = f"doc_llm/Tasks/{epic_dir.name}/evidence/s1.txt"
        (self.root / ev1).write_text("ok\n", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O2", "--scope", "full", "--locator", ev1, "--task", "S001")
        cp1_out = self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.assertNotIn("[HANDOFF-SWEEP]", cp1_out)
        cl1_out = self.ok("close", "E001", "S001", "--line", "P1=锁外无外部回调", "--line", "O2=S001守门通过")
        self.assertNotIn("[HANDOFF-SWEEP]", cl1_out)

        # S002 finishes mainline obligations -> tail [HANDOFF-SWEEP] fires non-blockingly!
        self.ok("task", "start", "E001", "S002")
        (self.root / "mod_a" / "swap.cpp").write_text("int swap = 1;\n", encoding="utf-8")
        self.ok("artifact", "E001", "--set", "A1", "--state", "implemented")
        self.ok("evidence", "E001", "--obligations", "O1,O3", "--scope", "full", "--locator", ev1, "--task", "S002")
        cp2_out = self.ok("checkpoint", "E001", "S002", "--verdict", "aligned")
        self.assertIn("[HANDOFF-SWEEP]", cp2_out)
        cl2_out = self.ok("close", "E001", "S002", "--line", "P1=无持锁视口回调", "--line", "O2=S001守门保持无退化", "--line", "O3=S002切槽通过")
        self.assertIn("[HANDOFF-SWEEP]", cl2_out)

        # Attempting to close E001 (and --dry-run) is HARD REFUSED by H1 because X001/F1 is still open!
        self.fails("--dry-run", "epic", "close", "E001", needle="H1")
        self.fails("epic", "close", "E001", needle="X001/F1")

        # Accept X001/F1 into E001 via --new-task -> appends S003, shifts exit artifact A1 producer S002->S003!
        self.ok("handoff", "accept", "X001", "F1", "--into", "E001", "--new-task")
        lg_after = self.ledger()
        self.assertEqual(lg_after.task("S001")["status"], "done")
        self.assertEqual(lg_after.task("S002")["status"], "done")
        self.assertEqual(lg_after.task("S003")["status"], "draft")
        self.assertEqual(lg_after.get("A1")["producer"], "S003")
        self.assertEqual(lg_after.get("A1")["state"], "contract")  # downgraded from implemented until S003 finishes!
        chk_out = self.ok("check")
        self.assertNotIn("SIGNAL", chk_out)

        # Start S003; test anti-free-riding H2: evidence without --handoffs X001/F1 cannot close S003 or verify F1!
        self.ok("task", "start", "E001", "S003")
        (self.root / "mod_a" / "slot.cpp").write_text("int slot = 2; // fixed leak\n", encoding="utf-8")
        self.ok("evidence", "E001", "--obligations", "O4", "--scope", "full", "--locator", ev1, "--task", "S003")
        self.ok("checkpoint", "E001", "S003", "--verdict", "aligned")
        self.fails(
            "close", "E001", "S003",
            "--line", "P1=锁外回调已核验", "--line", "O1=顶层验收守卫无退化",
            "--line", "O2=S001无退化", "--line", "O3=S002无退化",
            "--line", "O4=闭环复检项", "--line", "X001/F1=强引用泄漏已消除",
            needle="H2",
        )

        # Register explicit --handoffs X001/F1 full evidence and close S003
        ho_json_before_close = (self.root / "doc_llm" / "Tasks" / "_handoffs" / "X001_arch_review" / "handoff.json").read_bytes()
        self.ok(
            "evidence", "E001", "--obligations", "O1,O4", "--handoffs", "X001/F1",
            "--scope", "full", "--locator", ev1, "--task", "S003",
        )
        checklist_s3 = json.loads(self.ok("close", "E001", "S003", "--print-checklist"))
        self.assertIn("X001/F1", checklist_s3)
        self.assertIn("O1", checklist_s3)  # Epic-level already-verified O1 auto-guarded on tail task!
        self.ok(
            "close", "E001", "S003",
            "--line", "P1=锁外回调已核验",
            "--line", "O1=顶层验收维持通过",
            "--line", "O2=S001守门保持无退化",
            "--line", "O3=S002切槽保持无退化",
            "--line", "O4=复检交接项完成回归",
            "--line", "X001/F1=移除永久强引用并通过回归",
        )
        # handoff.json was NOT mutated on close, yet X001/F1 dynamically derives 'verified'!
        self.assertEqual(
            ho_json_before_close,
            (self.root / "doc_llm" / "Tasks" / "_handoffs" / "X001_arch_review" / "handoff.json").read_bytes(),
        )
        ho_list = json.loads(self.ok("handoff", "list", "--json"))
        f1_row = next(r for r in ho_list["items"] if r["ref"] == "X001/F1")
        self.assertEqual(f1_row["status"], "verified")

        # Now dlm epic close E001 succeeds (emitting informational reminder for non-blocking P2-1)!
        close_epic_out = self.ok("epic", "close", "E001")
        self.assertIn("[HANDOFF-INFO]", close_epic_out)

    def test_split_route_auth_attributed_collision_verifies_and_blocked_tail_start(self) -> None:
        import subprocess
        policy = {
            "public_layers": ["shared/sdk/**"],
            "public_layer_justification": ["why", "boundary"],
            "layer_coupling_rules": [
                {
                    "name": "plugin-with-sdk",
                    "sides": [["plugins/**"], ["shared/sdk/**"]],
                    "message": "插件与公共SDK禁止单子任务混写",
                }
            ],
        }
        (self.root / "doc_llm" / "dlm.policy.json").write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")

        # E001 modifies mod_a/sub/impl.cpp, closes S001, and commits to git so worktree is clean!
        self.ok(
            "epic", "create", "模块A与插件消费",
            "--outcome", "完成模块A与插件",
            "--acceptance", "验收通过",
            "--principle", "严守分层边界",
            "--confirmation", "同意创建E001",
            "--write", "mod_a/**", "--write", "plugins/**",
            "--forbidden", "shared/sdk/**",
        )
        self.ok(
            "task", "create", "E001", "实现模块A", "--depth", "Medium", "--depth-reason", "局部实现",
            "--oblige", "模块A完成", "--derives", "O1", "--write", "mod_a/**",
        )
        self.ok("task", "start", "E001", "S001")
        (self.root / "mod_a" / "sub" / "impl.cpp").write_text("int impl = 42;\n", encoding="utf-8")
        ev = "mod_a/sub/seed.cpp"
        self.ok("evidence", "E001", "--obligations", "O1,O2", "--scope", "full", "--locator", ev, "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=遵守分层", "--line", "O2=模块A已验真")
        # Commit git changes so git status is clean — persisted review.attributed_paths must still remember impl.cpp!
        for g_args in (["add", "mod_a/sub/impl.cpp"], ["-c", "user.email=a@b", "-c", "user.name=n", "commit", "-qm", "s1"]):
            subprocess.run(["git", *g_args], cwd=self.root, check=True, capture_output=True)

        # Create X001 with:
        # F1: cross-layer P1 spanning shared/sdk/** + plugins/**
        # F2: untriaged P0 (no source_epic, no target_epic) hitting mod_a/sub/impl.cpp!
        self.ok("handoff", "create", "跨层与未分诊碰撞复检", "--slug", "cross_layer")
        self.ok(
            "handoff", "add", "X001", "SDK命令暂存回调与插件侧接入",
            "--severity", "P1", "--code", "P1-1",
            "--path", "shared/sdk/seed.cpp", "--path", "plugins/loc/seed.cpp",
        )
        self.ok(
            "handoff", "add", "X001", "未分诊但命中E001已提交改动的阻断缺陷",
            "--severity", "P0", "--code", "P0-UNTRIAGED",
            "--path", "mod_a/sub/impl.cpp",
        )

        # Untriaged F2 hits E001's persisted attributed_paths -> blocks E001 epic close (Condition 3)!
        self.fails("epic", "close", "E001", needle="X001/F2")

        # Anti-buck-passing: routing unsplit F1 (contains shared/sdk/**) to E001 (forbidden shared/sdk/**) fails!
        self.fails("handoff", "route", "X001", "F1", "--target", "E001", needle="I9")

        # Splitting F1 where a part still crosses coupled layers fails!
        self.fails(
            "handoff", "split", "X001", "F1",
            "--part", json.dumps({"title": "仍混写", "paths": ["shared/sdk/seed.cpp", "plugins/loc/seed.cpp"]}),
            "--part", json.dumps({"title": "第二项", "paths": ["plugins/loc/seed.cpp"]}),
            needle="I9",
        )

        # Proper split into F1.1 (shared/sdk) and F1.2 (plugins, wait_for X001/F1.1 + worktree:plugins/**)
        self.ok(
            "handoff", "split", "X001", "F1",
            "--part", json.dumps({"title": "SDK补暂存回调", "paths": ["shared/sdk/seed.cpp"]}),
            "--part", json.dumps({
                "title": "插件接入暂存回调",
                "paths": ["plugins/loc/seed.cpp"],
                "target_epic": "E001",
                "wait_for": ["X001/F1.1", "worktree:plugins/**"],
            }),
        )

        # Dual-track I8: defer/dismiss/clear-target on blocking item without user quote/decision is refused!
        self.fails("handoff", "defer", "X001", "F1.2", "--reason", "执行者自行延后", needle="I8")
        self.fails("handoff", "dismiss", "X001", "F2", "--reason", "执行者自行忽略", needle="I8")
        self.fails("handoff", "route", "X001", "F1.2", "--clear-target", needle="I8")

        # Defer F1.2 and dismiss F2 with verbatim user quotes -> E001 can now close!
        self.ok("handoff", "defer", "X001", "F1.2", "--reason", "待SDK完成后下一批次接入", "--user-quote", "同意F1.2延后到SDK合入后处理")
        self.ok("handoff", "dismiss", "X001", "F2", "--reason", "经核实为只读快照无竞态", "--user-quote", "确认F2无需修改")
        self.ok("epic", "close", "E001")

        # Routing a new item to already-done E001 is refused!
        self.ok("handoff", "add", "X001", "E001源头遗留阻断项", "--severity", "P1", "--path", "mod_a/sub/seed.cpp", "--source-epic", "E001")
        self.fails("handoff", "route", "X001", "F3", "--target", "E001", needle="done")

        # Condition 4: Verification Epic E002 (verifies:E001) is blocked from closing while E001 has open F3!
        # Also test blocked pre-final-suite tail start + cross-Epic active write-scope overlap guard!
        self.ok(
            "epic", "create", "整体验证与模块B",
            "--outcome", "验证E001并交付模块B",
            "--acceptance", "验证通过",
            "--principle", "真实端到端核验",
            "--confirmation", "同意创建E002",
            "--relation", "verifies:E001",
            "--write", "mod_b/**",
        )
        self.ok(
            "task", "create", "E002", "模块B主线实现", "--depth", "Medium", "--depth-reason", "常规",
            "--oblige", "模块B完成", "--derives", "O1", "--write", "mod_b/**",
        )
        self.ok("task", "start", "E002", "S001")

        # Cross-Epic active write-scope overlap guard: E003 trying to start active task on mod_b/** is refused!
        self.ok(
            "epic", "create", "并发冲突探测Epic",
            "--outcome", "测试跨Epic写集锁",
            "--acceptance", "无冲突",
            "--principle", "隔离工作树",
            "--confirmation", "同意创建E003",
            "--write", "mod_b/**",
        )
        self.ok(
            "task", "create", "E003", "争抢mod_b工作树", "--depth", "Lite", "--depth-reason", "测试",
            "--oblige", "完成", "--derives", "O1", "--write", "mod_b/**",
        )
        self.fails("task", "start", "E003", "S001", needle="与其他活跃 Epic 子任务写集重叠")

        # Park E002/S001 in blocked state (simulating waiting for final full-CLI confirmation after partial/implemented evidence)
        self.ok("evidence", "E002", "--obligations", "O2", "--scope", "partial", "--locator", "mod_b/seed.cpp", "--task", "S002" if False else "S001")
        self.ok("task", "block", "E002", "S001", "--on", "待用户最终全量验收确认")
        self.ok("handoff", "add", "X001", "模块B尾部小修", "--severity", "P1", "--path", "mod_b/seed.cpp", "--target-epic", "E002")
        # Accept with --new-task --start succeeds even though S001 is blocked on final confirmation!
        self.ok("handoff", "accept", "X001", "F4", "--into", "E002", "--new-task", "--start")
        self.assertEqual(Ledger.load(self._host(), "E002").task("S002")["status"], "active")

        # Finish E002 S002 and S001, then verify E002 epic close is STILL blocked by verifies:E001's open F3!
        self.ok(
            "evidence", "E002", "--obligations", "O1,O2,O3", "--handoffs", "X001/F4",
            "--scope", "full", "--locator", "mod_b/seed.cpp", "--task", "S002",
        )
        self.ok("checkpoint", "E002", "S002", "--verdict", "aligned")
        self.ok("close", "E002", "S002", "--line", "P1=真实核验", "--line", "O3=尾部修复通过", "--line", "X001/F4=尾部小修已回归通过")
        self.ok("task", "start", "E002", "S001")
        self.ok("checkpoint", "E002", "S001", "--verdict", "aligned")
        self.ok("close", "E002", "S001", "--line", "P1=真实核验", "--line", "O2=全量通过")
        self.fails("epic", "close", "E002", needle="X001/F3")

        # Hand-editing _handoffs/X001/README.md is caught as I13 by dlm check!
        ho_readme = self.root / "doc_llm" / "Tasks" / "_handoffs" / "X001_cross_layer" / "README.md"
        ho_readme.write_text(ho_readme.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
        self.fails("check", needle="I13")
        self.ok("handoff", "render", "X001")
        self.ok("check")

    def test_auto_coupling_split_on_accept_and_done_epic_reopen(self) -> None:
        policy = {
            "public_layers": [],
            "layer_coupling_rules": [
                {
                    "name": "plugin-with-sdk",
                    "sides": [["plugins/**"], ["shared/sdk/**"]],
                    "message": "禁止混写插件与公共SDK",
                }
            ],
        }
        (self.root / "doc_llm" / "dlm.policy.json").write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")

        self.ok(
            "epic", "create", "跨模块交付测试",
            "--outcome", "完成SDK与插件",
            "--acceptance", "全部验收通过",
            "--principle", "严禁单子任务跨层混写",
            "--confirmation", "确认创建E001",
            "--write", "shared/sdk/**", "--write", "plugins/**",
        )
        self.ok(
            "task", "create", "E001", "交付SDK", "--depth", "Medium", "--depth-reason", "基础",
            "--oblige", "SDK完成", "--derives", "O1", "--write", "shared/sdk/**",
        )
        self.ok("task", "start", "E001", "S001")
        self.ok("evidence", "E001", "--obligations", "O1,O2", "--scope", "full", "--locator", "shared/sdk/seed.cpp", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=单层交付", "--line", "O2=SDK验收通过")

        self.ok("handoff", "create", "双层复检包", "--slug", "dual_layer")
        self.ok("handoff", "add", "X001", "SDK边界补强", "--severity", "P1", "--path", "shared/sdk/seed.cpp", "--target-epic", "E001")
        self.ok("handoff", "add", "X001", "插件调用修正", "--severity", "P1", "--path", "plugins/loc/seed.cpp", "--target-epic", "E001")

        # Accepting both F1 and F2 into E001 --new-task automatically partitions into S002 and S003 without violating I9!
        self.ok("handoff", "accept", "X001", "F1,F2", "--into", "E001", "--new-task")
        lg = self.ledger()
        self.assertEqual([t["id"] for t in lg.collection("S")], ["S001", "S002", "S003"])
        self.assertEqual(lg.task("S002")["boundary"]["write"], ["shared/sdk/**"])
        self.assertEqual(lg.task("S003")["boundary"]["write"], ["plugins/**"])
        self.assertEqual(lg.task("S003")["after"], ["S002"])
        self.ok("check", "E001")

        # Close S002, S003, and E001, then test reopening an obligation on a done Epic clears closed_at!
        for sid, oid, fref, loc in (
            ("S002", "O3", "X001/F1", "shared/sdk/seed.cpp"),
            ("S003", "O4", "X001/F2", "plugins/loc/seed.cpp"),
        ):
            self.ok("task", "start", "E001", sid)
            self.ok("evidence", "E001", "--obligations", oid, "--handoffs", fref, "--scope", "full", "--locator", loc, "--task", sid)
            self.ok("checkpoint", "E001", sid, "--verdict", "aligned")
            self.ok("close", "E001", sid, "--line", "P1=单层闭环", "--line", f"{oid}=验证通过", "--line", f"{fref}=复检项已闭环")
        self.ok("epic", "close", "E001")
        self.assertEqual(self.ledger().epic["status"], "done")
        self.assertIn("closed_at", self.ledger().epic)

        # Reopening O2 on done Epic E001 atomically restores status=active and removes closed_at!
        self.ok("reopen", "E001", "O2", "--cause", "omission", "--note", "发现遗漏分支")
        lg_reopened = self.ledger()
        self.assertEqual(lg_reopened.epic["status"], "active")
        self.assertNotIn("closed_at", lg_reopened.epic)
        self.assertEqual(lg_reopened.task("S001")["status"], "active")
        self.ok("check", "E001")

    def test_multiprocess_lock_contention_and_crash_reclamation(self) -> None:
        import concurrent.futures
        import subprocess
        import time
        from dlm_model import dlm_lock

        self.ok(
            "epic", "create", "多进程并发压测",
            "--outcome", "零丢更新零WinError32",
            "--acceptance", "全部写入成功",
            "--principle", "锁内读写一致",
            "--confirmation", "确认并发测试",
            "--write", "mod_a/**",
        )
        self.ok("handoff", "create", "并发交接盒", "--slug", "conc")
        dlm_py = SCRIPT_DIR / "dlm.py"

        def spawn(*cli_args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-X", "utf8", str(dlm_py), *cli_args],
                cwd=self.root,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs_e = [
                pool.submit(spawn, "decide", "E001", "--source", "executor", "--kind", "direction", "--summary", f"并发决议{i}")
                for i in range(6)
            ]
            refs = ["X001" if i % 2 == 0 else "doc_llm/Tasks/_handoffs/X001_conc" for i in range(6)]
            futs_h = [
                pool.submit(spawn, "handoff", "add", refs[i], f"并发复检项{i}", "--severity", "P2")
                for i in range(6)
            ]
            futs_c = [
                pool.submit(spawn, "handoff", "create", f"并行新建包{i}", "--slug", f"pkg_{i}")
                for i in range(3)
            ]
            for fut in futs_e + futs_h + futs_c:
                proc = fut.result()
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

        lg = self.ledger()
        exec_decs = [d for d in lg.collection("D") if d.get("source") == "executor"]
        self.assertEqual(len(exec_decs), 6)
        ho_show = json.loads(self.ok("handoff", "show", "X001", "--json"))
        self.assertEqual(len(ho_show["findings"]), 6)
        created_ho_dirs = sorted((self.root / "doc_llm" / "Tasks" / "_handoffs").glob("X*"))
        self.assertEqual([d.name.split("_", 1)[0] for d in created_ho_dirs], ["X001", "X002", "X003", "X004"])

        # Force-killing a holder process releases the kernel file lock immediately without 120s stall
        holder_code = (
            "import sys, time; from pathlib import Path; "
            f"sys.path.insert(0, {str(SCRIPT_DIR)!r}); "
            "from dlm_config import load_host; from dlm_model import dlm_lock; "
            f"h = load_host(Path({str(self.root)!r})); "
            "ctx = dlm_lock(h, 'epic_E001'); ctx.__enter__(); "
            "print('LOCKED', flush=True); time.sleep(30)"
        )
        child = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c", holder_code],
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = child.stdout.readline().strip() if child.stdout else ""
            self.assertEqual(line, "LOCKED")
            child.kill()
            child.wait(timeout=5)
        finally:
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()

        t0 = time.monotonic()
        host = self._host()
        with dlm_lock(host, "epic_E001", timeout=2.0):
            pass
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertFalse((host.cache_dir / "dlm" / "locks" / "epic_E001.lock").exists())

    def test_multi_handoff_verified_artifact_demotion_transfer_regression_supersede_and_nested_split(self) -> None:
        self.ok(
            "epic", "create", "生命周期完备测试",
            "--outcome", "完成所有状态转移闭环",
            "--acceptance", "出口契约达标",
            "--principle", "不早产不漏验",
            "--confirmation", "同意创建E001",
            "--write", "mod_a/**",
            "--generated", "gen_out/**",
        )
        (self.root / "gen_out").mkdir(parents=True, exist_ok=True)
        (self.root / "gen_out" / "schema.json").write_text("{}\n", encoding="utf-8")
        self.ok(
            "task", "create", "E001", "主线交付", "--depth", "Medium", "--depth-reason", "基础",
            "--oblige", "主线完成", "--derives", "O1", "--write", "mod_a/**",
        )
        self.ok("artifact", "E001", "--text", "E001出口产物", "--producer", "S001", "--state", "verified", "--locator", "mod_a/sub/seed.cpp")
        self.ok("task", "start", "E001", "S001")
        self.ok("evidence", "E001", "--obligations", "O1,O2", "--scope", "full", "--locator", "mod_a/sub/seed.cpp", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=遵守原则", "--line", "O2=主线完成")

        # Nested split F1 -> F1.1, F1.2 -> F1.1.1, F1.1.2 + generated path F2 in X001, plus X002
        self.ok("handoff", "create", "首轮复检", "--slug", "h1")
        self.ok("handoff", "add", "X001", "复合缺陷", "--severity", "P0", "--path", "mod_a/sub/seed.cpp", "--target-epic", "E001")
        self.ok(
            "handoff", "split", "X001", "F1",
            "--part", json.dumps({"title": "子项A", "paths": ["mod_a/sub/seed.cpp"]}),
            "--part", json.dumps({"title": "子项B", "paths": ["mod_a/sub/seed.cpp"]}),
        )
        self.ok(
            "handoff", "split", "X001", "F1.1",
            "--part", json.dumps({"title": "深层子项A1", "paths": ["mod_a/sub/seed.cpp"], "target_epic": "E001"}),
            "--part", json.dumps({"title": "深层子项A2", "paths": ["mod_a/sub/seed.cpp"], "target_epic": "E001"}),
        )
        self.ok("handoff", "add", "X001", "生成物修正", "--severity", "P1", "--path", "gen_out/schema.json", "--target-epic", "E001")

        self.ok("handoff", "create", "次轮复检", "--slug", "h2")
        self.ok("handoff", "add", "X002", "追加缺陷", "--severity", "P1", "--path", "mod_a/sub/seed.cpp", "--target-epic", "E001")

        # Accepting blocking X001/F1.1.1,F2 shifts already-verified A1 -> S002 AND demotes state verified -> contract,
        # while placing gen_out/schema.json into task.boundary.generated without I9 error!
        self.ok("handoff", "accept", "X001", "F1.1.1,F2", "--into", "E001", "--new-task")
        lg = self.ledger()
        self.assertEqual(lg.get("A1")["producer"], "S002")
        self.assertEqual(lg.get("A1")["state"], "contract")
        self.assertEqual(lg.task("S002")["boundary"]["generated"], ["gen_out/**"])

        # Chained --new-task from X002 forwards A1 S002 -> S003, and accepting X001/F1.1.2 into draft S003 locks S003 from renumbering!
        self.ok("handoff", "accept", "X002", "F1", "--into", "E001", "--new-task")
        self.ok("handoff", "accept", "X001", "F1.1.2", "--into", "E001", "--task", "S003")
        self.assertEqual(self.ledger().get("A1")["producer"], "S003")
        self.fails(
            "task", "create", "E001", "试图插队重排已绑定交接包的S003", "--depth", "Lite", "--depth-reason", "测试",
            "--oblige", "插队", "--derives", "O1", "--write", "mod_a/**", "--before", "S003",
            needle="I6",
        )

        # Transfer O3 (owning X001/F1.1.1 & X001/F2) from S002 -> S003: S002 closes cleanly, S003 inherits H2 & checklist!
        self.ok("task", "start", "E001", "S002")
        self.ok("transfer", "E001", "O3", "--to", "S003", "--entry", "与S003合并修复")
        self.ok("checkpoint", "E001", "S002", "--verdict", "aligned")
        self.ok("close", "E001", "S002", "--line", "P1=已合法转交O3至S003", "--line", "O3=已转交至S003承接")

        self.ok("task", "start", "E001", "S003")
        self.ok("accept", "E001", "O3")
        chk_s3 = json.loads(self.ok("close", "E001", "S003", "--print-checklist"))
        for expected_ref in ("X001/F1.1.1", "X001/F1.1.2", "X001/F2", "X002/F1"):
            self.assertIn(expected_ref, chk_s3)

        # Supersede O5 (X001/F1.1.2) WITH replacement text -> X001/F1.1.2 must remain in_progress until replacement O6 is verified!
        self.ok("decide", "E001", "--source", "user", "--kind", "supersede", "--quote", "同意将O5升级为更严格契约")
        self.ok("supersede", "E001", "O5", "--decision", "D2", "--text", "按升级契约闭环F1.1.2", "--owner", "S003")
        f112_mid = json.loads(self.ok("handoff", "show", "X001", "F1.1.2", "--json"))
        self.assertEqual(f112_mid["derived_status"], "in_progress")

        self.ok(
            "evidence", "E001", "--obligations", "O1,O2,O3,O4,O6",
            "--handoffs", "X001/F1.1.1,X001/F1.1.2,X001/F2,X002/F1",
            "--scope", "full", "--locator", "mod_a/sub/seed.cpp", "--task", "S003",
        )
        self.ok("checkpoint", "E001", "S003", "--verdict", "aligned")
        self.ok(
            "close", "E001", "S003",
            "--line", "P1=不早产不漏验",
            "--line", "O1=顶层守卫通过",
            "--line", "O2=S001守卫无退化",
            "--line", "O3=合并闭环通过",
            "--line", "O4=次轮复检通过",
            "--line", "O5=已由D2升级替代",
            "--line", "O6=升级契约验证通过",
            "--line", "X001/F1.1.1=深层子项A1验证通过",
            "--line", "X001/F1.1.2=深层子项A2验证通过",
            "--line", "X001/F2=生成物验证通过",
            "--line", "X002/F1=次轮缺陷验证通过",
        )
        self.assertEqual(json.loads(self.ok("handoff", "show", "X001", "F1.1", "--json"))["derived_status"], "verified")

        # Reopen O4 (X002/F1) via regression onto S004 -> isolates invalidation to O4/X002/F1 (leaving O3/O6/X001/* verified!) and shifts H2 gate to S004!
        self.ok(
            "task", "create", "E001", "收尾回归子任务", "--depth", "Medium", "--depth-reason", "收尾",
            "--oblige", "收尾验证", "--derives", "O1", "--write", "mod_a/**",
        )
        self.ok("task", "start", "E001", "S004")
        self.ok("reopen", "E001", "O4", "--cause", "regression", "--by", "S004", "--note", "S004改动引发回归")
        self.assertEqual(json.loads(self.ok("handoff", "show", "X002", "F1", "--json"))["derived_status"], "in_progress")
        self.assertEqual(json.loads(self.ok("handoff", "show", "X001", "F1.1", "--json"))["derived_status"], "verified")
        self.ok(
            "evidence", "E001", "--obligations", "O4,O7",
            "--handoffs", "X002/F1",
            "--scope", "full", "--locator", "mod_a/sub/seed.cpp", "--task", "S004",
        )
        self.ok("checkpoint", "E001", "S004", "--verdict", "aligned")
        self.ok(
            "close", "E001", "S004",
            "--line", "P1=全部验证通过",
            "--line", "O1=顶层通过", "--line", "O2=无退化", "--line", "O3=无退化",
            "--line", "O4=回归已修复", "--line", "O6=无退化", "--line", "O7=收尾完成",
            "--line", "X002/F1=回归修复并重新通过全量验证",
        )
        self.assertEqual(json.loads(self.ok("handoff", "show", "X002", "F1", "--json"))["derived_status"], "verified")

    def test_full_coverage_epic_obligation_auto_guard_and_multi_wildcard_within(self) -> None:
        import dlm_paths

        self.assertTrue(dlm_paths.within("a/foo/b/bar_1.cpp", "a/*/b/*.cpp"))
        self.assertTrue(dlm_paths.within("plugins/find_circle/node/**", "plugins/*/node/**"))
        self.assertTrue(dlm_paths.within("src/core/**/*.cpp", "src/**/*.cpp"))
        self.assertFalse(dlm_paths.within("src/core/**/*.hpp", "src/**/*.cpp"))
        self.assertFalse(dlm_paths.within("a/**", "a/*/**"))

        self.ok(
            "epic", "create", "全集盘点顶层义务守卫",
            "--outcome", "完成全集交付",
            "--acceptance", "全集零缺口",
            "--principle", "严守盘点真值",
            "--confirmation", "确认创建E001",
            "--write", "mod_a/**",
        )
        self.ok("inv", "new", "N1_items", "--reference", "测试全集规格", "--epic", "E001", "--items", "item_alpha,item_beta")
        self.ok("oblige", "E001", "全集N1闭合", "--owner", "epic", "--origin", "D1", "--coverage", "full", "--population", "N1")
        self.ok(
            "task", "create", "E001", "实现盘点项", "--depth", "Medium", "--depth-reason", "实现",
            "--oblige", "子任务全集闭合", "--origin", "D1", "--coverage", "full", "--population", "N1", "--write", "mod_a/**",
        )
        self.ok("task", "start", "E001", "S001")
        self.ok("evidence", "E001", "--items", "N1.1,N1.2", "--item-status", "pass", "--scope", "full", "--locator", "mod_a/sub/seed.cpp", "--task", "S001")
        self.ok("evidence", "E001", "--obligations", "O1", "--scope", "full", "--locator", "mod_a/sub/seed.cpp", "--task", "S001")
        self.ok("checkpoint", "E001", "S001", "--verdict", "aligned")
        self.ok("close", "E001", "S001", "--line", "P1=盘点核销", "--line", "O3=全集通过")

        # O2 (owner='epic', coverage='full', population='N1') is now verified purely via population_closed(N1);
        # accepting a tail handoff into S002 must auto-guard BOTH O1 and O2 in S002's close checklist!
        self.ok("handoff", "create", "全集尾部补丁", "--slug", "pop_tail")
        self.ok("handoff", "add", "X001", "局部修补", "--severity", "P1", "--path", "mod_a/sub/seed.cpp", "--target-epic", "E001")
        self.ok("handoff", "accept", "X001", "F1", "--into", "E001", "--new-task", "--start")
        (self.root / "mod_a" / "sub" / "seed.cpp").write_text("int patched = 1;\n", encoding="utf-8")
        chk_tail = json.loads(self.ok("close", "E001", "S002", "--print-checklist"))
        self.assertIn("O1", chk_tail)
        self.assertIn("O2", chk_tail)
        self.assertIn("X001/F1", chk_tail)

    def _host(self):
        from dlm_config import load_host
        return load_host(self.root)


class Portability(unittest.TestCase):
    """The pack must not carry host-specific content (paths, project names)."""

    FORBIDDEN = ("ss-group", "ss_com", "ss_core", "Snapshot", "Gitee", "csharp/", "cpp/", "E024", "E041",
                 "E058", "D:\\", "D:/")

    def test_pack_has_no_host_tokens(self) -> None:
        pack = SCRIPT_DIR.parent.parent
        offenders = []
        roots = [pack / "_shared", pack / "scripts"] + sorted(pack.glob("dlm-*"))
        extra_files = [p for p in (pack / "README.md",) if p.is_file()]
        for root in roots:
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if path.is_dir() or "__pycache__" in path.parts or path.suffix in {".pyc"}:
                    continue
                if path.name.startswith("test_dlm_v2"):
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                for token in self.FORBIDDEN:
                    if token in text:
                        offenders.append(f"{path.relative_to(pack)}: {token}")
        for path in extra_files:
            text = path.read_text(encoding="utf-8", errors="replace")
            for token in self.FORBIDDEN:
                if token in text:
                    offenders.append(f"{path.relative_to(pack)}: {token}")
        self.assertEqual(offenders, [], "\n".join(offenders[:50]))

    def test_skill_prompts_are_english_and_doc_llm_templates_are_chinese(self) -> None:
        import re
        pack = SCRIPT_DIR.parent.parent
        cjk = re.compile(r"[\u4e00-\u9fff]")
        prompt_files = (
            list(pack.glob("dlm-*/SKILL.md"))
            + list(pack.glob("dlm-*/SELF-DESCRIPTION.md"))
            + list(pack.glob("dlm-*/agents/openai.yaml"))
            + list(pack.glob("dlm-*/references/*.md"))
            + [pack / "_shared" / "README.md"]
            + list((pack / "_shared" / "references").glob("*.md"))
        )
        self.assertGreaterEqual(len(prompt_files), 24)
        heading_offenders = []
        for path in prompt_files:
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.startswith("#") and cjk.search(line):
                    heading_offenders.append(f"{path.relative_to(pack)}:{lineno}: {line}")
        self.assertEqual(heading_offenders, [], "\n".join(heading_offenders))

        # Verify all doc_llm generation templates and default zh-CN locale remain Chinese.
        zh_locale = json.loads((pack / "_shared" / "locales" / "zh-CN.json").read_text(encoding="utf-8"))
        for key in ("principles", "obligations", "tasks", "task_design", "epic_background", "backlog_title"):
            self.assertRegex(zh_locale[key], cjk)
        templates = list((pack / "dlm-knowledge" / "templates").glob("*.md")) + list(
            (pack / "_shared" / "scripts" / "legacy" / "templates").glob("*.md")
        )
        self.assertEqual(len(templates), 11)
        for path in templates:
            self.assertRegex(path.read_text(encoding="utf-8-sig"), cjk, f"Template must stay Chinese: {path.name}")

        # Verify cross-language anchors in English prompts match exact Chinese headings/enums/reasons.
        task_skill = (pack / "dlm-task" / "SKILL.md").read_text(encoding="utf-8")
        for anchor in ("## 背景与预期效果", "## 共享设计与取舍", "## 范围与非目标", "## 方案承接与实施设计", "## 关键路径与入口", "总数 (total)"):
            self.assertIn(anchor, task_skill)
        inv_ref = (pack / "dlm-task" / "references" / "inventory.md").read_text(encoding="utf-8")
        for anchor in ("目标侧缺失", "仅目标侧存在（多出项，记录）"):
            self.assertIn(anchor, inv_ref)
        kb_skill = (pack / "dlm-knowledge" / "SKILL.md").read_text(encoding="utf-8")
        for anchor in ("## 根路由表", "## 二、L2 路由表", "## 三、参考资料路由", "## SOP 路由表", "已实现", "已归档"):
            self.assertIn(anchor, kb_skill)


if __name__ == "__main__":
    unittest.main()
