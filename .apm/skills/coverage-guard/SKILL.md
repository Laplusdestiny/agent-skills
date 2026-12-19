---
name: coverage-guard
description: >-
  Checks test coverage against the project's configured target and main-branch
  baseline, and adds meaningful tests to recover coverage when it drops. Use
  whenever the user asks to check or recover test coverage ("カバレッジ確認",
  "カバレッジ回復", "テストを増やして目標を満たして"), when a coverage check
  fails, or when the pre-commit coverage-guard hook blocks `git commit`.
---

# Coverage Guard

Keeps a project's test coverage at or above both its configured target and its
`main` branch baseline, without adding extra dot-config files or writing
low-value "gaming" tests.

## When to use

- The pre-commit `coverage-guard` hook blocked `git commit` (missing/stale stamp
  or coverage below threshold).
- The user asks to check or recover test coverage before committing or opening a
  PR.
- After implementing a feature or refactor in a project that defines a coverage
  target.

If the project has no coverage target configured (or has explicitly set
`enabled = false` / `<!-- coverage-guard: disabled -->`), do nothing unless the
user explicitly passed a one-off target in chat.

## Bundled script

Run the verification script bundled with this skill from the target repository
root:

```bash
python3 <skill-dir>/scripts/check_coverage.py
```

Useful flags:

- `--repo <path>`: target Git repository root (default: current directory).
- `--target <percent>`: one-off target override when the user explicitly
  specifies a target in chat on an unconfigured repo.
- `--no-stamp`: inspect coverage without writing `<git-dir>/coverage-guard/stamp.json`.
- `--json`: emit machine-readable JSON summary in addition to writing the stamp.

> **Important**: Never invent or pass flags to skip baseline checks or fake a
> stamp. If `main` baseline measurement fails (e.g., dependency mismatch in
> worktree), stop and report the exact error to the user.

## Recovery workflow

Follow this loop in order:

1. **Measure & inspect**: Run `check_coverage.py`.
   - If the repo is unconfigured / disabled:
     - When invoked by the user explicitly, explain that no coverage target was
       found and show how to configure one in existing project files (see
       Configuration below), then stop.
   - If the result is `PASS`: the script has written a fresh verification stamp
     for the current working tree. Proceed with `git add` / `git commit` as
     needed.
2. **Analyze uncovered code**: Read the script's report of uncovered lines and
   files.
   - Prioritize **changed and newly added source files / functions** first.
   - Inspect the actual production code around uncovered lines to understand
     intended behavior, edge cases, and error paths.
3. **Add meaningful tests**: Write or extend unit/integration tests that verify
   real behavior (inputs, outputs, state transitions, error handling) for the
   uncovered paths.
   - Follow the project's existing test framework, layout, fixtures, and naming
     conventions.
4. **Re-measure**: Run `check_coverage.py` again.
   - Ensure all tests pass **and** coverage passes.
   - Repeat steps 2–4 up to `maxRounds` (default `3`).
5. **Stop & escalate when needed**: Stop the loop and report to the user if any
   stop condition below is met.

## Passing criteria

- When **`main` baseline >= target**:
  - `total >= max(target, main_baseline)`
- When **`main` baseline < target** (ratchet + changed-files rule):
  - `total >= main_baseline` (never regress `main`) **and**
  - every changed/added non-test source file meets `>= target`
- When **no base branch (`main`/`master`) exists yet**:
  - `total >= target`
- If the project also configures `branches`, `statements`, or `functions`
  thresholds (e.g., in Vitest/Jest), those metrics must pass too.

## Quality guardrails (strictly forbidden)

Never use shortcuts to make the number go green:

- **Do not tamper with configuration**: Never lower coverage thresholds, set
  `enabled = false`, add `<!-- coverage-guard: disabled -->`, or expand
  `omit`/`exclude` lists without explicit user approval.
- **Do not sprinkle ignore pragmas**: Never add `# pragma: no cover`,
  `/* v8 ignore */`, `/* istanbul ignore */`, or `#[cfg(not(tarpaulin_include))]`
  without explicit user approval.
- **Do not write gaming tests**: Never write assertion-free "execute-only" tests
  or tests that mock away the unit under test so heavily that real behavior is
  never verified.
- **Do not distort production code**: Never weaken error handling or alter
  intended behavior just to make coverage easier.
- **Keep scope focused**: Prioritize files touched by the current task; do not
  bloat the diff by adding tests for unrelated legacy files unless required and
  appropriate.
- **Do not bypass the gate**: Never use `--no-verify` or edit
  `<git-dir>/coverage-guard/stamp.json` by hand.

## Stop conditions (anti-infinite-loop)

Stop iterating and report to the user if **any** of the following happens:

1. **Round limit reached**: `maxRounds` (default `3`) test-addition rounds have
   been completed and coverage is still below the required threshold.
2. **Stalled progress**: A round improved total coverage by less than `+0.1%`
   (and did not resolve remaining failing changed files).
3. **Uncoverable code**: Remaining uncovered lines are unreachable defensive
   branches, OS/platform-specific guards, or external I/O paths that cannot be
   meaningfully tested without invasive mocking.

When stopping, report clearly:
- Current total coverage, target, and `main` baseline
- Remaining uncovered files and line ranges
- Why those paths are hard to test (and concrete options for the user: e.g.,
  refactor for testability, approve an explicit ignore pragma, or accept a
  manual commit)

## Supported project configurations (no extra files required)

| Stack | Target detection | Optional override / disable (same file) |
|---|---|---|
| **Python** | `pyproject.toml` (`[tool.coverage.report] fail_under` or `[tool.pytest.ini_options] addopts` `--cov-fail-under`), `.coveragerc`, `setup.cfg` | `pyproject.toml` `[tool.coverage-guard]` |
| **TypeScript / JS** | `vitest.config.*` (`thresholds`), `jest.config.*`, `package.json` (`jest.coverageThreshold`) | `package.json` `"coverageGuard"` |
| **Rust** | `tarpaulin.toml` (`fail-under`), `Cargo.toml` | `Cargo.toml` `[package.metadata.coverage-guard]` / `[workspace.metadata.coverage-guard]` |
| **Generic / Markdown** | `AGENTS.md` / `CLAUDE.md` marker: `<!-- coverage-guard: target=80 -->` | `<!-- coverage-guard: disabled -->` |

Supported override keys: `enabled`, `target`, `command`, `reportPath`,
`reportFormat` (`coverage-py` | `istanbul` | `llvm-cov` | `lcov`),
`baseBranch`, `maxRounds`.

## Antigravity hook setup (optional)

APM deploys this skill to `.agents/skills/coverage-guard/` automatically, while
`.apm/hooks/` is currently deployed only for Claude Code and Copilot. To also
enable the pre-commit gate in Antigravity, add the following to
`.agents/hooks.json` in the target repository:

```json
{
  "coverage-guard": {
    "PreToolUse": [
      {
        "matcher": "run_command",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ./.claude/hooks/agent-skills/scripts/coverage_gate.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```
