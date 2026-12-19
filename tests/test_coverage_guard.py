"""Unit and E2E tests for coverage-guard skill and PreToolUse hook."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_SCRIPTS_DIR = os.path.join(ROOT, ".apm", "hooks", "scripts")
SKILL_SCRIPTS_DIR = os.path.join(ROOT, ".apm", "skills", "coverage-guard", "scripts")
GATE_SCRIPT = os.path.join(HOOK_SCRIPTS_DIR, "coverage_gate.py")
CHECK_SCRIPT = os.path.join(SKILL_SCRIPTS_DIR, "check_coverage.py")

sys.dont_write_bytecode = True
sys.path.insert(0, HOOK_SCRIPTS_DIR)
sys.path.insert(0, SKILL_SCRIPTS_DIR)

import check_coverage  # noqa: E402
import coverage_gate  # noqa: E402


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


def _git(repo, *args):
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", "-C", repo] + list(args),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def _run_gate(payload):
    proc = subprocess.run(
        [sys.executable, GATE_SCRIPT],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode, proc.stdout, proc.stderr


class TomlFallbackTest(unittest.TestCase):
    def test_parse_pyproject_and_multiline_array(self):
        sample = """
        # Top comment
        [tool.coverage.report]
        fail_under = 82.5 # inline comment

        [tool.pytest.ini_options]
        addopts = [
            "--cov=src",
            "--cov-fail-under=75",
        ]

        [tool.coverage-guard]
        enabled = false
        maxRounds = 4
        command = "pytest --cov"
        """
        parsed = check_coverage.parse_toml_fallback(sample)
        gate_parsed = coverage_gate.parse_toml_fallback(sample)
        self.assertEqual(parsed, gate_parsed)
        self.assertEqual(parsed["tool"]["coverage"]["report"]["fail_under"], 82.5)
        self.assertEqual(parsed["tool"]["pytest"]["ini_options"]["addopts"], ["--cov=src", "--cov-fail-under=75"])
        self.assertIs(parsed["tool"]["coverage-guard"]["enabled"], False)
        self.assertEqual(parsed["tool"]["coverage-guard"]["maxRounds"], 4)
        self.assertEqual(parsed["tool"]["coverage-guard"]["command"], "pytest --cov")


class ConfigDetectionTest(unittest.TestCase):
    def _assert_same_enabled_target(self, tmpdir, enabled, target):
        skill_cfg = check_coverage.detect_config(tmpdir)
        gate_cfg = coverage_gate.detect_config(tmpdir)
        self.assertEqual(skill_cfg["enabled"], enabled)
        self.assertEqual(gate_cfg["enabled"], enabled)
        self.assertEqual(skill_cfg["target"], target)
        self.assertEqual(gate_cfg["target"], target)
        return skill_cfg

    def test_unconfigured_repo_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, "README.md"), "# hello\n")
            self._assert_same_enabled_target(tmp, False, None)

    def test_pyproject_fail_under(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, "pyproject.toml"), "[tool.coverage.report]\nfail_under = 80\n")
            cfg = self._assert_same_enabled_target(tmp, True, 80.0)
            self.assertEqual(cfg["language"], "python")

    def test_pyproject_addopts_string_and_disable_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                os.path.join(tmp, "pyproject.toml"),
                '[tool.pytest.ini_options]\naddopts = "--cov=src --cov-fail-under=85"\n',
            )
            self._assert_same_enabled_target(tmp, True, 85.0)
            _write(
                os.path.join(tmp, "pyproject.toml"),
                '[tool.pytest.ini_options]\naddopts = ["--cov=src", "--cov-fail-under=85"]\n'
                "[tool.coverage-guard]\nenabled = false\n",
            )
            self._assert_same_enabled_target(tmp, False, 85.0)

    def test_coveragerc_and_setup_cfg(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, ".coveragerc"), "[report]\nfail_under = 72\n")
            self._assert_same_enabled_target(tmp, True, 72.0)
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, "setup.cfg"), "[coverage:report]\nfail_under = 78.5\n")
            self._assert_same_enabled_target(tmp, True, 78.5)

    def test_vitest_config_ts_with_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                os.path.join(tmp, "vitest.config.ts"),
                """
                import { defineConfig } from 'vitest/config';
                export default defineConfig({
                  test: {
                    coverage: {
                      // lines: 10,
                      /* branches: 5, */
                      thresholds: {
                        lines: 80,
                        branches: 75,
                      },
                    },
                  },
                });
                """,
            )
            cfg = self._assert_same_enabled_target(tmp, True, 80.0)
            self.assertEqual(cfg["thresholds"], {"lines": 80.0, "branches": 75.0})
            self.assertEqual(cfg["language"], "typescript")

    def test_package_json_jest_and_coverage_guard_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                os.path.join(tmp, "package.json"),
                json.dumps({"jest": {"coverageThreshold": {"global": {"lines": 90, "functions": 85}}}}),
            )
            cfg = self._assert_same_enabled_target(tmp, True, 90.0)
            self.assertEqual(cfg["thresholds"], {"lines": 90.0, "functions": 85.0})

            _write(
                os.path.join(tmp, "package.json"),
                json.dumps(
                    {
                        "jest": {"coverageThreshold": {"global": {"lines": 90}}},
                        "coverageGuard": {"enabled": False},
                    }
                ),
            )
            self._assert_same_enabled_target(tmp, False, 90.0)

    def test_jest_config_js_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                os.path.join(tmp, "jest.config.js"),
                "module.exports = { coverageThreshold: { global: { lines: 88, branches: 70 } } };",
            )
            cfg = self._assert_same_enabled_target(tmp, True, 88.0)
            self.assertEqual(cfg["thresholds"]["branches"], 70.0)
        with tempfile.TemporaryDirectory() as tmp:
            _write(
                os.path.join(tmp, "jest.config.json"),
                json.dumps({"coverageThreshold": {"global": {"lines": 84}}}),
            )
            self._assert_same_enabled_target(tmp, True, 84.0)

    def test_rust_tarpaulin_and_cargo_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, "tarpaulin.toml"), "[all]\nfail-under = 76\n")
            cfg = self._assert_same_enabled_target(tmp, True, 76.0)
            self.assertEqual(cfg["language"], "rust")

        with tempfile.TemporaryDirectory() as tmp:
            _write(
                os.path.join(tmp, "Cargo.toml"),
                '[package]\nname = "demo"\n\n[package.metadata.coverage-guard]\ntarget = 82\ncommand = "cargo llvm-cov --json"\n',
            )
            cfg = self._assert_same_enabled_target(tmp, True, 82.0)
            self.assertEqual(cfg["command"], "cargo llvm-cov --json")

    def test_markdown_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(os.path.join(tmp, "AGENTS.md"), "# Guide\n<!-- coverage-guard: target=81 maxRounds=2 -->\n")
            cfg = self._assert_same_enabled_target(tmp, True, 81.0)
            self.assertEqual(cfg["maxRounds"], 2)

            _write(os.path.join(tmp, "AGENTS.md"), "<!-- coverage-guard: target=81 disabled -->\n")
            self._assert_same_enabled_target(tmp, False, 81.0)


class ReportParserTest(unittest.TestCase):
    def test_coverage_py_json(self):
        sample = {
            "totals": {"percent_covered": 83.456},
            "files": {
                "/repo/src/app.py": {
                    "summary": {"percent_covered": 75.0},
                    "missing_lines": [10, 11],
                }
            },
        }
        parsed = check_coverage.parse_coverage_py_json(sample, "/repo")
        self.assertEqual(parsed["totals"]["lines"], 83.46)
        self.assertEqual(parsed["files"]["src/app.py"]["lines"], 75.0)
        self.assertEqual(parsed["files"]["src/app.py"]["missingLines"], [10, 11])

    def test_istanbul_summary_and_final(self):
        summary = {
            "total": {
                "lines": {"pct": 88.1},
                "branches": {"pct": 76.5},
                "statements": {"pct": 87.0},
                "functions": {"pct": 90.0},
            },
            "/repo/src/calc.ts": {
                "lines": {"pct": 60.0},
                "branches": {"pct": 50.0},
            },
        }
        final = {
            "/repo/src/calc.ts": {
                "statementMap": {"0": {"start": {"line": 4}}, "1": {"start": {"line": 9}}},
                "s": {"0": 1, "1": 0},
            }
        }
        parsed = check_coverage.parse_istanbul_summary(summary, "/repo", final)
        self.assertEqual(parsed["totals"]["lines"], 88.1)
        self.assertEqual(parsed["totals"]["branches"], 76.5)
        self.assertEqual(parsed["files"]["src/calc.ts"]["missingLines"], [9])

    def test_llvm_cov_and_tarpaulin_json(self):
        llvm = {
            "data": [
                {
                    "totals": {"lines": {"percent": 81.25}, "functions": {"percent": 90.0}},
                    "files": [
                        {
                            "filename": "/repo/src/lib.rs",
                            "summary": {"lines": {"percent": 81.25}},
                            "segments": [[12, 1, 0, True, True], [13, 1, 3, True, True]],
                        }
                    ],
                }
            ]
        }
        parsed = check_coverage.parse_llvm_cov_json(llvm, "/repo")
        self.assertEqual(parsed["totals"]["lines"], 81.25)
        self.assertEqual(parsed["files"]["src/lib.rs"]["missingLines"], [12])

        tarp = {
            "files": [
                {
                    "path": ["repo", "src", "main.rs"],
                    "covered": 4,
                    "coverable": 5,
                    "traces": [{"line": 7, "stats": {"Line": 0}}, {"line": 8, "stats": {"Line": 2}}],
                }
            ]
        }
        parsed_t = check_coverage.parse_llvm_cov_json(tarp, "/repo")
        self.assertEqual(parsed_t["totals"]["lines"], 80.0)
        self.assertEqual(parsed_t["files"]["repo/src/main.rs"]["missingLines"], [7])

    def test_lcov_text(self):
        lcov = "\n".join(
            [
                "SF:/repo/src/a.py",
                "DA:1,2",
                "DA:2,0",
                "DA:3,1",
                "LF:3",
                "LH:2",
                "BRF:2",
                "BRH:1",
                "end_of_record",
            ]
        )
        parsed = check_coverage.parse_lcov_text(lcov, "/repo")
        self.assertEqual(parsed["totals"]["lines"], 66.67)
        self.assertEqual(parsed["totals"]["branches"], 50.0)
        self.assertEqual(parsed["files"]["src/a.py"]["missingLines"], [2])


class EvaluationLogicTest(unittest.TestCase):
    def _cfg(self, target=80.0, extra=None):
        th = {"lines": target}
        if extra:
            th.update(extra)
        return {"target": target, "thresholds": th}

    def test_main_above_target_requires_max(self):
        report = {"totals": {"lines": 84.0}, "files": {"src/a.py": {"lines": 84.0, "missingLines": [5]}}}
        # main=85 >= target=80 -> 84 fails because it regressed below main
        res = check_coverage.evaluate_coverage(report, self._cfg(80.0), {"lines": 85.0}, ["src/a.py"])
        self.assertFalse(res["passed"])
        self.assertIn("85.00%", res["summary"])

        # 85.0 passes
        report["totals"]["lines"] = 85.0
        res2 = check_coverage.evaluate_coverage(report, self._cfg(80.0), {"lines": 85.0}, ["src/a.py"])
        self.assertTrue(res2["passed"])

    def test_main_below_target_option_alpha(self):
        # target=80, main=50
        # Case 1: total=52 (>=50) AND changed file=85 (>=80) -> PASS
        report = {
            "totals": {"lines": 52.0},
            "files": {"src/new.py": {"lines": 85.0, "missingLines": []}},
        }
        res = check_coverage.evaluate_coverage(report, self._cfg(80.0), {"lines": 50.0}, ["src/new.py"])
        self.assertTrue(res["passed"])

        # Case 2: total=52 (>=50) BUT changed file=60 (<80) -> FAIL
        report["files"]["src/new.py"]["lines"] = 60.0
        res2 = check_coverage.evaluate_coverage(report, self._cfg(80.0), {"lines": 50.0}, ["src/new.py"])
        self.assertFalse(res2["passed"])
        self.assertEqual(len(res2["failedFiles"]), 1)
        self.assertEqual(res2["failedFiles"][0]["path"], "src/new.py")

        # Case 3: changed file=90 (>=80) BUT total=49 (<50) -> FAIL (regressed main)
        report["totals"]["lines"] = 49.0
        report["files"]["src/new.py"]["lines"] = 90.0
        res3 = check_coverage.evaluate_coverage(report, self._cfg(80.0), {"lines": 50.0}, ["src/new.py"])
        self.assertFalse(res3["passed"])

    def test_no_base_branch_uses_target_only(self):
        report = {"totals": {"lines": 79.9}, "files": {}}
        self.assertFalse(check_coverage.evaluate_coverage(report, self._cfg(80.0), None, [])["passed"])
        report["totals"]["lines"] = 80.0
        self.assertTrue(check_coverage.evaluate_coverage(report, self._cfg(80.0), None, [])["passed"])

    def test_multi_metric_threshold(self):
        report = {"totals": {"lines": 90.0, "branches": 65.0}, "files": {}}
        res = check_coverage.evaluate_coverage(
            report, self._cfg(80.0, {"branches": 70.0}), None, []
        )
        self.assertFalse(res["passed"])
        self.assertIn("branches", res["summary"])


class GateParsingTest(unittest.TestCase):
    def test_parse_input_all_three_harnesses(self):
        cmd, harness, cwd = coverage_gate.parse_input(
            {"tool_name": "Bash", "tool_input": {"command": "git commit -m hi"}, "cwd": "/r"}
        )
        self.assertEqual((cmd, harness, cwd), ("git commit -m hi", "claude", "/r"))

        cmd, harness, cwd = coverage_gate.parse_input(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m hi"}},
                "cwd": "/ag",
            }
        )
        self.assertEqual((cmd, harness, cwd), ("git commit -m hi", "antigravity", "/ag"))

        cmd, harness, cwd = coverage_gate.parse_input(
            {"toolName": "bash", "toolArgs": json.dumps({"command": "git commit -m hi"}), "cwd": "/cp"}
        )
        self.assertEqual((cmd, harness, cwd), ("git commit -m hi", "copilot", "/cp"))

    def test_format_output_all_three_harnesses(self):
        self.assertEqual(
            coverage_gate.format_output("nope", "antigravity"),
            {"decision": "deny", "reason": "nope"},
        )
        self.assertEqual(
            coverage_gate.format_output("nope", "copilot"),
            {"permissionDecision": "deny", "permissionDecisionReason": "nope"},
        )
        self.assertEqual(
            coverage_gate.format_output("nope", "claude")["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )

    def test_find_git_commits_variants(self):
        c1 = coverage_gate.find_git_commits('cd /repo && git add src/a.py && git commit -m "feat: a"', "/base")
        self.assertEqual(len(c1), 1)
        self.assertEqual(c1[0]["cwd"], "/repo")
        self.assertTrue(c1[0]["sawGitAdd"])

        c2 = coverage_gate.find_git_commits('git -C /other commit -am "fix"', "/base")
        self.assertEqual(len(c2), 1)
        self.assertEqual(c2[0]["cwd"], "/other")
        self.assertTrue(c2[0]["hasAll"])

        c3 = coverage_gate.find_git_commits("bash -c 'git commit -m x'", "/base")
        self.assertEqual(len(c3), 1)

        self.assertEqual(coverage_gate.find_git_commits("git commit --help", "/base"), [])
        self.assertEqual(coverage_gate.find_git_commits("git status", "/base"), [])

    def test_main_invalid_json_fail_open(self):
        stdout = io.StringIO()
        self.assertEqual(coverage_gate.main(io.StringIO("not-json"), stdout), 0)
        self.assertEqual(stdout.getvalue(), "")


class EndToEndWorkflowTest(unittest.TestCase):
    def _setup_repo_with_fake_runner(self, repo, main_pct=85.0, target=80.0):
        """Create a real git repo on `main` with a tiny stdlib coverage emitter."""
        _git(repo, "init", "-b", "main")
        # Fake runner reads percentage from src/app.py marker `# PCT=<num>` and writes coverage.json
        _write(
            os.path.join(repo, "run_cov.py"),
            """import json, re, sys
text = open("src/app.py", encoding="utf-8").read()
m = re.search(r"PCT=([0-9.]+)", text)
pct = float(m.group(1)) if m else 0.0
missing = [3, 4] if pct < 100.0 else []
data = {
    "totals": {"percent_covered": pct},
    "files": {"src/app.py": {"summary": {"percent_covered": pct}, "missing_lines": missing}},
}
with open("coverage.json", "w", encoding="utf-8") as fh:
    json.dump(data, fh)
""",
        )
        _write(
            os.path.join(repo, "pyproject.toml"),
            f"""[tool.coverage.report]
fail_under = {target}

[tool.coverage-guard]
command = "{sys.executable} run_cov.py"
reportPath = "coverage.json"
reportFormat = "coverage-py"
""",
        )
        _write(os.path.join(repo, "src", "app.py"), f"# PCT={main_pct}\ndef main():\n    return 1\n")
        _write(os.path.join(repo, "README.md"), "# demo\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "initial")

    def test_full_e2e_lifecycle_all_harnesses(self):
        with tempfile.TemporaryDirectory() as repo:
            self._setup_repo_with_fake_runner(repo, main_pct=85.0, target=80.0)
            _git(repo, "checkout", "-b", "feat/work")

            # Drop coverage below main baseline (85%) -> 70%
            _write(os.path.join(repo, "src", "app.py"), "# PCT=70.0\ndef main():\n    return 2\n")
            _git(repo, "add", "src/app.py")

            # 1. Unstamped commit is denied across Claude, Antigravity, Copilot
            for payload, key_path in (
                (
                    {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "wip"'}, "cwd": repo},
                    ("hookSpecificOutput", "permissionDecision"),
                ),
                (
                    {"toolCall": {"name": "run_command", "args": {"CommandLine": 'git commit -m "wip"'}}, "cwd": repo},
                    ("decision",),
                ),
                (
                    {"toolName": "bash", "toolArgs": json.dumps({"command": 'git commit -m "wip"'}), "cwd": repo},
                    ("permissionDecision",),
                ),
            ):
                code, out, _ = _run_gate(payload)
                self.assertEqual(code, 0)
                parsed = json.loads(out)
                val = parsed
                for k in key_path:
                    val = val[k]
                self.assertEqual(val, "deny")

            # 2. check_coverage.py runs, measures main baseline via git worktree, and fails (70 < 85)
            proc = subprocess.run(
                [sys.executable, CHECK_SCRIPT, "--repo", repo, "--json"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            stamp_fail = json.loads(proc.stdout)
            self.assertFalse(stamp_fail["passed"])
            self.assertEqual(stamp_fail["baseline"], 85.0)
            self.assertEqual(stamp_fail["current"], 70.0)

            # Gate still denies on FAIL stamp
            code, out, _ = _run_gate(
                {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "feat"'}, "cwd": repo}
            )
            self.assertEqual(code, 0)
            self.assertIn("FAIL", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

            # 3. Improve coverage to 90% WITHOUT re-running check_coverage -> stale stamp -> denied
            _write(os.path.join(repo, "src", "app.py"), "# PCT=90.0\ndef main():\n    return 3\n")
            code, out, _ = _run_gate(
                {"tool_name": "Bash", "tool_input": {"command": 'git commit -am "feat"'}, "cwd": repo}
            )
            self.assertEqual(code, 0)
            self.assertIn("期限切れ", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

            # 4. Re-run check_coverage.py -> PASS (90 >= 85)
            proc2 = subprocess.run(
                [sys.executable, CHECK_SCRIPT, "--repo", repo, "--json"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            stamp_pass = json.loads(proc2.stdout)
            self.assertTrue(stamp_pass["passed"])

            # Fingerprints of skill script and hook script must match exactly
            self.assertEqual(
                check_coverage.compute_fingerprint(repo),
                coverage_gate.compute_fingerprint(repo),
            )

            # 5. Stage file AFTER check_coverage -> fingerprint unchanged -> commit allowed!
            _git(repo, "add", "src/app.py")
            for payload in (
                {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "feat"'}, "cwd": repo},
                {"toolCall": {"name": "run_command", "args": {"CommandLine": 'git commit -m "feat"'}}, "cwd": repo},
                {"toolName": "bash", "toolArgs": json.dumps({"command": 'git commit -m "feat"'}), "cwd": repo},
            ):
                code, out, _ = _run_gate(payload)
                self.assertEqual((code, out), (0, ""))

    def test_docs_only_commit_passes_through(self):
        with tempfile.TemporaryDirectory() as repo:
            self._setup_repo_with_fake_runner(repo, main_pct=85.0, target=80.0)
            _write(os.path.join(repo, "README.md"), "# updated docs\n")
            _git(repo, "add", "README.md")
            code, out, _ = _run_gate(
                {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "docs: update"'}, "cwd": repo}
            )
            self.assertEqual((code, out), (0, ""))

    def test_unconfigured_repo_passes_through(self):
        with tempfile.TemporaryDirectory() as repo:
            _git(repo, "init", "-b", "main")
            _write(os.path.join(repo, "app.py"), "x = 1\n")
            _git(repo, "add", "app.py")
            code, out, _ = _run_gate(
                {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "init"'}, "cwd": repo}
            )
            self.assertEqual((code, out), (0, ""))

    def test_disabled_repo_passes_through(self):
        with tempfile.TemporaryDirectory() as repo:
            self._setup_repo_with_fake_runner(repo, main_pct=85.0, target=80.0)
            _write(
                os.path.join(repo, "pyproject.toml"),
                "[tool.coverage.report]\nfail_under = 80\n\n[tool.coverage-guard]\nenabled = false\n",
            )
            _write(os.path.join(repo, "src", "app.py"), "# PCT=10.0\ndef main():\n    return 0\n")
            _git(repo, "add", "pyproject.toml", "src/app.py")
            code, out, _ = _run_gate(
                {"tool_name": "Bash", "tool_input": {"command": 'git commit -m "feat"'}, "cwd": repo}
            )
            self.assertEqual((code, out), (0, ""))

    def test_chained_git_add_and_commit_is_gated(self):
        with tempfile.TemporaryDirectory() as repo:
            self._setup_repo_with_fake_runner(repo, main_pct=85.0, target=80.0)
            _write(os.path.join(repo, "src", "app.py"), "# PCT=70.0\ndef main():\n    return 9\n")
            # Not staged yet, but command chains `git add` before `git commit`
            code, out, _ = _run_gate(
                {
                    "tool_name": "Bash",
                    "tool_input": {"command": 'git add src/app.py && git commit -m "feat"'},
                    "cwd": repo,
                }
            )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_e2e_option_alpha_when_main_below_target(self):
        with tempfile.TemporaryDirectory() as repo:
            self._setup_repo_with_fake_runner(repo, main_pct=50.0, target=80.0)
            _git(repo, "checkout", "-b", "feat/alpha")
            # Total stays >= 50 (55%), but changed file src/app.py is 55% (< target 80%) -> FAIL
            _write(os.path.join(repo, "src", "app.py"), "# PCT=55.0\ndef main():\n    return 2\n")
            proc_fail = subprocess.run(
                [sys.executable, CHECK_SCRIPT, "--repo", repo, "--json"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_fail.returncode, 1, proc_fail.stderr)
            self.assertFalse(json.loads(proc_fail.stdout)["passed"])

            # Raise changed file to 80% -> PASS
            _write(os.path.join(repo, "src", "app.py"), "# PCT=80.0\ndef main():\n    return 2\n")
            proc_pass = subprocess.run(
                [sys.executable, CHECK_SCRIPT, "--repo", repo, "--json"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stderr)
            self.assertTrue(json.loads(proc_pass.stdout)["passed"])

    def test_does_not_write_bytecode(self):
        shutil.rmtree(os.path.join(HOOK_SCRIPTS_DIR, "__pycache__"), ignore_errors=True)
        shutil.rmtree(os.path.join(SKILL_SCRIPTS_DIR, "__pycache__"), ignore_errors=True)
        _run_gate({"tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertFalse(os.path.exists(os.path.join(HOOK_SCRIPTS_DIR, "__pycache__")))
        self.assertFalse(os.path.exists(os.path.join(SKILL_SCRIPTS_DIR, "__pycache__")))


if __name__ == "__main__":
    unittest.main()
