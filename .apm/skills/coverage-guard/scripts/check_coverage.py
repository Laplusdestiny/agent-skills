#!/usr/bin/env python3
"""Measure test coverage, compare against target & main baseline, and issue stamp.

Supports Python (pytest-cov / coverage.py), TypeScript/JavaScript (Vitest / Jest),
Rust (cargo-llvm-cov / cargo-tarpaulin), and generic LCOV / custom commands.
Reads configuration exclusively from existing project files (no extra dotfiles).
Compatible with Python 3.8+ using only the standard library.
"""

from __future__ import annotations

import argparse
import configparser
import datetime
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

sys.dont_write_bytecode = True

STAMP_VERSION = 1

SOURCE_EXTENSIONS: Set[str] = {
    ".py", ".pyi",
    ".ts", ".tsx", ".mts", ".cts",
    ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".java", ".kt", ".kts",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".scala",
    ".ex", ".exs", ".sh", ".bash", ".zsh",
}

CONFIG_BASENAMES: Set[str] = {
    "setup.py",
    "conftest.py",
    "build.rs",
    "jest.config.js",
    "jest.config.ts",
    "jest.config.mjs",
    "jest.config.cjs",
    "jest.config.mts",
    "jest.config.cts",
    "vitest.config.js",
    "vitest.config.ts",
    "vitest.config.mjs",
    "vitest.config.cjs",
    "vitest.config.mts",
    "vitest.config.cts",
    "vite.config.js",
    "vite.config.ts",
    "vite.config.mjs",
    "vite.config.cjs",
    "vite.config.mts",
    "vite.config.cts",
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    "prettier.config.js",
    "prettier.config.cjs",
    "prettier.config.mjs",
    "tailwind.config.js",
    "tailwind.config.ts",
    "postcss.config.js",
    "postcss.config.cjs",
    "postcss.config.mjs",
    "next.config.js",
    "next.config.mjs",
    "next.config.ts",
}

COVERAGE_ARTIFACT_PREFIXES = (
    ".coverage",
    "coverage.json",
    "coverage-summary.json",
    "coverage-final.json",
    "lcov.info",
    "tarpaulin-report.json",
    "cobertura.xml",
    "coverage/",
    "htmlcov/",
)

METRICS = ("lines", "branches", "statements", "functions")


# ---------------------------------------------------------------------------
# Minimal TOML parser (stdlib tomllib on 3.11+, lightweight fallback on 3.8-3.10)
# ---------------------------------------------------------------------------

def _strip_toml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_toml_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val == "true":
        return True
    if val == "false":
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except ValueError:
                return val[1:-1]
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: List[Any] = []
        buf: List[str] = []
        in_single = False
        in_double = False
        escaped = False
        depth = 0
        for ch in inner:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if ch == "\\" and in_double:
                buf.append(ch)
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
                buf.append(ch)
            elif ch == '"' and not in_single:
                in_double = not in_double
                buf.append(ch)
            elif not in_single and not in_double:
                if ch == "[":
                    depth += 1
                    buf.append(ch)
                elif ch == "]":
                    depth -= 1
                    buf.append(ch)
                elif ch == "," and depth == 0:
                    token = "".join(buf).strip()
                    if token:
                        items.append(_parse_toml_scalar(token))
                    buf = []
                else:
                    buf.append(ch)
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_scalar(tail))
        return items
    cleaned = val.replace("_", "")
    try:
        return int(cleaned)
    except ValueError:
        pass
    try:
        return float(cleaned)
    except ValueError:
        return val


def parse_toml_fallback(text: str) -> Dict[str, Any]:
    """Parse the subset of TOML used by pyproject.toml, Cargo.toml, tarpaulin.toml."""
    root: Dict[str, Any] = {}
    current = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            path_parts = [p.strip().strip('"').strip("'") for p in line[2:-2].split(".")]
            node = root
            for part in path_parts[:-1]:
                nxt = node.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    node[part] = nxt
                node = nxt
            leaf = path_parts[-1]
            arr = node.get(leaf)
            if not isinstance(arr, list):
                arr = []
                node[leaf] = arr
            entry: Dict[str, Any] = {}
            arr.append(entry)
            current = entry
            continue
        if line.startswith("[") and line.endswith("]"):
            path_parts = [p.strip().strip('"').strip("'") for p in line[1:-1].split(".")]
            node = root
            for part in path_parts:
                nxt = node.get(part)
                if not isinstance(nxt, dict):
                    nxt = {}
                    node[part] = nxt
                node = nxt
            current = node
            continue
        if "=" not in line:
            continue
        key_part, val_part = line.split("=", 1)
        key = key_part.strip().strip('"').strip("'")
        val = val_part.strip()
        # Join multiline arrays
        if val.startswith("[") and not val.endswith("]"):
            bracket_depth = val.count("[") - val.count("]")
            chunks = [val]
            while bracket_depth > 0 and idx < len(lines):
                nxt_line = _strip_toml_comment(lines[idx]).strip()
                idx += 1
                if not nxt_line:
                    continue
                chunks.append(nxt_line)
                bracket_depth += nxt_line.count("[") - nxt_line.count("]")
            val = " ".join(chunks)
        current[key] = _parse_toml_scalar(val)
    return root


def load_toml_text(text: str) -> Dict[str, Any]:
    try:
        import tomllib  # type: ignore
        return tomllib.loads(text)
    except Exception:
        return parse_toml_fallback(text)


# ---------------------------------------------------------------------------
# Config detection (existing project files only)
# ---------------------------------------------------------------------------

def _to_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%"))
        except ValueError:
            return None
    return None


def _to_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _strip_js_comments(text: str) -> str:
    # Remove /* ... */ and // ... outside strings
    result: List[str] = []
    i = 0
    n = len(text)
    in_str: Optional[str] = None
    escaped = False
    while i < n:
        ch = text[i]
        if in_str is not None:
            result.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            result.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        result.append(ch)
        i += 1
    return "".join(result)


def _extract_js_block(text: str, key_pattern: str) -> Optional[str]:
    m = re.search(key_pattern + r"\s*:\s*\{", text)
    if not m:
        return None
    start = m.end()
    depth = 1
    i = start
    while i < len(text) and depth > 0:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    if depth != 0:
        return None
    return text[start : i - 1]


def _parse_js_thresholds_body(body: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for metric in METRICS:
        m = re.search(r'(?:["\']?)' + metric + r'(?:["\']?)\s*:\s*([0-9]+(?:\.[0-9]+)?)', body)
        if m:
            out[metric] = float(m.group(1))
    return out


def _extract_cov_fail_under_from_addopts(addopts: Any) -> Optional[float]:
    if isinstance(addopts, list):
        joined = " ".join(str(x) for x in addopts)
    elif isinstance(addopts, str):
        joined = addopts
    else:
        return None
    m = re.search(r"--cov-fail-under(?:=|\s+)([0-9]+(?:\.[0-9]+)?)", joined)
    return float(m.group(1)) if m else None


def _read_override_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        out["enabled"] = raw["enabled"]
    target = _to_float(raw.get("target"))
    if target is not None:
        out["target"] = target
    cmd = raw.get("command")
    if isinstance(cmd, str) and cmd.strip():
        out["command"] = cmd.strip()
    report_path = raw.get("reportPath") or raw.get("report_path")
    if isinstance(report_path, str) and report_path.strip():
        out["reportPath"] = report_path.strip()
    report_format = raw.get("reportFormat") or raw.get("report_format")
    if isinstance(report_format, str) and report_format.strip():
        out["reportFormat"] = report_format.strip().lower()
    base_branch = raw.get("baseBranch") or raw.get("base_branch")
    if isinstance(base_branch, str) and base_branch.strip():
        out["baseBranch"] = base_branch.strip()
    max_rounds = _to_int(raw.get("maxRounds") if "maxRounds" in raw else raw.get("max_rounds"))
    if max_rounds is not None and max_rounds > 0:
        out["maxRounds"] = max_rounds
    return out


def _parse_markdown_markers(text: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for m in re.finditer(r"<!--\s*coverage-guard\s*:\s*([^>]+?)\s*-->", text, flags=re.IGNORECASE):
        body = m.group(1).strip()
        try:
            tokens = shlex.split(body)
        except ValueError:
            tokens = body.split()
        for tok in tokens:
            low = tok.lower()
            if low == "disabled":
                out["enabled"] = False
            elif low == "enabled":
                out["enabled"] = True
            elif "=" in tok:
                k, v = tok.split("=", 1)
                kl = k.strip().lower()
                vs = v.strip()
                if kl == "enabled":
                    if vs.lower() == "false":
                        out["enabled"] = False
                    elif vs.lower() == "true":
                        out["enabled"] = True
                elif kl == "target":
                    num = _to_float(vs)
                    if num is not None:
                        out["target"] = num
                elif kl == "command":
                    out["command"] = vs
                elif kl in ("reportpath", "report_path"):
                    out["reportPath"] = vs
                elif kl in ("reportformat", "report_format"):
                    out["reportFormat"] = vs.lower()
                elif kl in ("basebranch", "base_branch"):
                    out["baseBranch"] = vs
                elif kl in ("maxrounds", "max_rounds"):
                    mr = _to_int(vs)
                    if mr is not None and mr > 0:
                        out["maxRounds"] = mr
    return out


def detect_config(repo_root: str) -> Dict[str, Any]:
    """Detect coverage-guard configuration from existing project files."""
    sources: List[str] = []
    thresholds: Dict[str, float] = {}
    override: Dict[str, Any] = {}
    md_override: Dict[str, Any] = {}
    language: Optional[str] = None

    def read_text(rel: str) -> Optional[str]:
        path = os.path.join(repo_root, rel)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return None

    # 1. Python: pyproject.toml, .coveragerc, setup.cfg
    pyproject_text = read_text("pyproject.toml")
    if pyproject_text is not None:
        data = load_toml_text(pyproject_text)
        tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
        cov = tool.get("coverage") if isinstance(tool.get("coverage"), dict) else {}
        report = cov.get("report") if isinstance(cov.get("report"), dict) else {}
        fail_under = _to_float(report.get("fail_under"))
        if fail_under is not None:
            thresholds["lines"] = fail_under
            language = language or "python"
            sources.append("pyproject.toml:[tool.coverage.report]")
        pytest_cfg = tool.get("pytest") if isinstance(tool.get("pytest"), dict) else {}
        ini_opts = pytest_cfg.get("ini_options") if isinstance(pytest_cfg.get("ini_options"), dict) else {}
        addopts_target = _extract_cov_fail_under_from_addopts(ini_opts.get("addopts"))
        if addopts_target is not None and "lines" not in thresholds:
            thresholds["lines"] = addopts_target
            language = language or "python"
            sources.append("pyproject.toml:[tool.pytest.ini_options]")
        guard_cfg = tool.get("coverage-guard")
        if isinstance(guard_cfg, dict):
            parsed = _read_override_dict(guard_cfg)
            if parsed:
                override.update(parsed)
                language = language or "python"
                sources.append("pyproject.toml:[tool.coverage-guard]")

    for ini_file, cov_section, pytest_section in (
        (".coveragerc", "report", "pytest"),
        ("setup.cfg", "coverage:report", "tool:pytest"),
    ):
        ini_text = read_text(ini_file)
        if ini_text is None:
            continue
        parser = configparser.ConfigParser()
        try:
            parser.read_string(ini_text)
        except configparser.Error:
            continue
        if parser.has_option(cov_section, "fail_under") and "lines" not in thresholds:
            val = _to_float(parser.get(cov_section, "fail_under"))
            if val is not None:
                thresholds["lines"] = val
                language = language or "python"
                sources.append(f"{ini_file}:[{cov_section}]")
        if parser.has_option(pytest_section, "addopts") and "lines" not in thresholds:
            val = _extract_cov_fail_under_from_addopts(parser.get(pytest_section, "addopts"))
            if val is not None:
                thresholds["lines"] = val
                language = language or "python"
                sources.append(f"{ini_file}:[{pytest_section}]")

    # 2. TypeScript / JavaScript: package.json, vitest.config.*, jest.config.*
    pkg_text = read_text("package.json")
    if pkg_text is not None:
        try:
            pkg = json.loads(pkg_text)
        except ValueError:
            pkg = {}
        if isinstance(pkg, dict):
            jest_cfg = pkg.get("jest")
            if isinstance(jest_cfg, dict):
                cov_th = jest_cfg.get("coverageThreshold")
                if isinstance(cov_th, dict) and isinstance(cov_th.get("global"), dict):
                    found = {
                        m: float(cov_th["global"][m])
                        for m in METRICS
                        if _to_float(cov_th["global"].get(m)) is not None
                    }
                    if found:
                        for k, v in found.items():
                            thresholds.setdefault(k, v)
                        language = language or "typescript"
                        sources.append("package.json:jest.coverageThreshold")
            cg = pkg.get("coverageGuard")
            if isinstance(cg, dict):
                parsed = _read_override_dict(cg)
                if parsed:
                    override.update(parsed)
                    language = language or "typescript"
                    sources.append("package.json:coverageGuard")

    for prefix in ("vitest.config", "vite.config"):
        for ext in (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs"):
            fname = prefix + ext
            txt = read_text(fname)
            if txt is None:
                continue
            clean = _strip_js_comments(txt)
            block = _extract_js_block(clean, r"thresholds")
            if block:
                found = _parse_js_thresholds_body(block)
                if found:
                    for k, v in found.items():
                        thresholds.setdefault(k, v)
                    language = language or "typescript"
                    sources.append(f"{fname}:thresholds")
                    break

    for ext in (".json", ".ts", ".mts", ".cts", ".js", ".mjs", ".cjs"):
        fname = "jest.config" + ext
        txt = read_text(fname)
        if txt is None:
            continue
        if ext == ".json":
            try:
                jdata = json.loads(txt)
            except ValueError:
                jdata = {}
            cov_th = jdata.get("coverageThreshold") if isinstance(jdata, dict) else None
            if isinstance(cov_th, dict) and isinstance(cov_th.get("global"), dict):
                found = {
                    m: float(cov_th["global"][m])
                    for m in METRICS
                    if _to_float(cov_th["global"].get(m)) is not None
                }
                if found:
                    for k, v in found.items():
                        thresholds.setdefault(k, v)
                    language = language or "typescript"
                    sources.append(f"{fname}:coverageThreshold")
                    break
        else:
            clean = _strip_js_comments(txt)
            cov_block = _extract_js_block(clean, r"coverageThreshold")
            if cov_block:
                global_block = _extract_js_block(cov_block, r'["\']?global["\']?')
                if global_block:
                    found = _parse_js_thresholds_body(global_block)
                    if found:
                        for k, v in found.items():
                            thresholds.setdefault(k, v)
                        language = language or "typescript"
                        sources.append(f"{fname}:coverageThreshold")
                        break

    # 3. Rust: tarpaulin.toml, Cargo.toml
    tarp_text = read_text("tarpaulin.toml")
    if tarp_text is not None:
        tdata = load_toml_text(tarp_text)
        tval = _to_float(tdata.get("fail-under"))
        if tval is None:
            for sec in ("all", "default"):
                sub = tdata.get(sec)
                if isinstance(sub, dict):
                    tval = _to_float(sub.get("fail-under"))
                    if tval is not None:
                        break
        if tval is not None and "lines" not in thresholds:
            thresholds["lines"] = tval
            language = language or "rust"
            sources.append("tarpaulin.toml:fail-under")

    cargo_text = read_text("Cargo.toml")
    if cargo_text is not None:
        cdata = load_toml_text(cargo_text)
        for root_key in ("package", "workspace"):
            sec = cdata.get(root_key)
            if isinstance(sec, dict):
                meta = sec.get("metadata")
                if isinstance(meta, dict):
                    cg = meta.get("coverage-guard")
                    if isinstance(cg, dict):
                        parsed = _read_override_dict(cg)
                        if parsed:
                            override.update(parsed)
                            language = language or "rust"
                            sources.append(f"Cargo.toml:[{root_key}.metadata.coverage-guard]")

    # 4. Generic / Markdown: AGENTS.md, CLAUDE.md
    for md_file in ("AGENTS.md", "CLAUDE.md"):
        md_text = read_text(md_file)
        if md_text is None:
            continue
        parsed_md = _parse_markdown_markers(md_text)
        if parsed_md:
            for k, v in parsed_md.items():
                md_override.setdefault(k, v)
            sources.append(f"{md_file}:marker")

    # Merge precedence: override > standard thresholds > md_override
    merged_override: Dict[str, Any] = {}
    merged_override.update(md_override)
    merged_override.update(override)

    if "target" in merged_override:
        thresholds["lines"] = float(merged_override["target"])

    primary_target: Optional[float] = thresholds.get("lines")
    if primary_target is None and thresholds:
        primary_target = next(iter(thresholds.values()))

    # Infer language from repo markers if only markdown target was set
    if language is None and primary_target is not None:
        if os.path.isfile(os.path.join(repo_root, "pyproject.toml")) or os.path.isfile(os.path.join(repo_root, "setup.cfg")):
            language = "python"
        elif os.path.isfile(os.path.join(repo_root, "package.json")):
            language = "typescript"
        elif os.path.isfile(os.path.join(repo_root, "Cargo.toml")):
            language = "rust"
        else:
            language = "generic"

    explicit_enabled = merged_override.get("enabled")
    if explicit_enabled is False:
        enabled = False
    else:
        enabled = primary_target is not None

    return {
        "enabled": enabled,
        "explicitDisabled": explicit_enabled is False,
        "target": primary_target,
        "thresholds": thresholds,
        "language": language,
        "command": merged_override.get("command"),
        "reportPath": merged_override.get("reportPath"),
        "reportFormat": merged_override.get("reportFormat"),
        "baseBranch": merged_override.get("baseBranch"),
        "maxRounds": merged_override.get("maxRounds", 3),
        "sources": sources,
    }


# ---------------------------------------------------------------------------
# Git & fingerprint helpers (shared contract with coverage_gate.py)
# ---------------------------------------------------------------------------

def _run_git(repo_root: str, args: Sequence[str]) -> Tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", repo_root] + list(args),
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout, proc.stderr


def resolve_repo_paths(start_dir: str) -> Optional[Tuple[str, str, str]]:
    """Return (repo_root, git_dir, git_common_dir) or None if not in a git repo."""
    rc, out, _ = _run_git(start_dir, ["rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"])
    if rc != 0:
        return None
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if len(lines) < 3:
        return None
    top = os.path.abspath(lines[0])
    git_dir = lines[1] if os.path.isabs(lines[1]) else os.path.abspath(os.path.join(start_dir, lines[1]))
    common_dir = lines[2] if os.path.isabs(lines[2]) else os.path.abspath(os.path.join(start_dir, lines[2]))
    return top, git_dir, common_dir


def _is_coverage_artifact(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    for prefix in COVERAGE_ARTIFACT_PREFIXES:
        if prefix.endswith("/"):
            if norm.startswith(prefix) or ("/" + prefix) in norm:
                return True
        elif norm == prefix or norm.endswith("/" + prefix):
            return True
    return False


def is_source_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    _, ext = os.path.splitext(norm)
    return ext.lower() in SOURCE_EXTENSIONS


def is_test_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = [p.lower() for p in norm.split("/")]
    base = parts[-1]
    if any(p in ("tests", "test", "__tests__", "spec", "specs") for p in parts[:-1]):
        return True
    if base.startswith("test_") or base.endswith("_test.py") or base.endswith("_test.go") or base.endswith("_test.rs"):
        return True
    if re.search(r"\.(test|spec)\.[^.]+$", base):
        return True
    return False


def is_production_source_file(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    base = os.path.basename(norm).lower()
    if base in CONFIG_BASENAMES:
        return False
    return is_source_file(norm) and not is_test_file(norm)


def get_head_sha(repo_root: str) -> str:
    rc, out, _ = _run_git(repo_root, ["rev-parse", "HEAD"])
    return out.strip() if rc == 0 and out.strip() else "UNBORN"


def compute_fingerprint(repo_root: str) -> Tuple[str, str]:
    """Return (head_sha, fingerprint) covering HEAD + modified/untracked files."""
    head = get_head_sha(repo_root)
    proc = subprocess.run(
        ["git", "-C", repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True,
    )
    paths: Set[str] = set()
    if proc.returncode == 0 and proc.stdout:
        tokens = proc.stdout.split(b"\0")
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if not entry or len(entry) < 4:
                continue
            status = entry[:2]
            raw_path = entry[3:].decode("utf-8", errors="replace")
            if status[0:1] in (b"R", b"C") or status[1:2] in (b"R", b"C"):
                # -z format emits new path then old path
                if i < len(tokens):
                    old_path = tokens[i].decode("utf-8", errors="replace")
                    i += 1
                    if old_path and not _is_coverage_artifact(old_path):
                        paths.add(old_path)
            if raw_path and not _is_coverage_artifact(raw_path):
                paths.add(raw_path)

    hasher = hashlib.sha256()
    hasher.update(("HEAD=" + head + "\n").encode("utf-8"))
    for rel in sorted(paths):
        full = os.path.join(repo_root, rel)
        if os.path.isfile(full):
            file_hash = hashlib.sha256()
            try:
                with open(full, "rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        file_hash.update(chunk)
                digest = file_hash.hexdigest()
            except OSError:
                digest = "UNREADABLE"
        elif os.path.isdir(full):
            continue
        else:
            digest = "DELETED"
        hasher.update((rel + "\0" + digest + "\n").encode("utf-8"))
    return head, "sha256:" + hasher.hexdigest()


def resolve_base_branch(repo_root: str, configured: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (branch_name, commit_sha) for baseline comparison, or (None, None)."""
    candidates: List[str] = []
    if configured:
        candidates.append(configured)
    else:
        candidates.extend(["main", "master"])
        rc, out, _ = _run_git(repo_root, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
        if rc == 0 and out.strip():
            candidates.append(out.strip())
    for ref in candidates:
        rc, out, _ = _run_git(repo_root, ["rev-parse", "--verify", ref + "^{commit}"])
        if rc == 0 and out.strip():
            return ref, out.strip()
    return None, None


def get_changed_production_files(repo_root: str, base_sha: Optional[str]) -> List[str]:
    changed: Set[str] = set()
    if base_sha:
        rc, out, _ = _run_git(repo_root, ["diff", "--name-only", base_sha])
        if rc == 0:
            for ln in out.splitlines():
                if ln.strip():
                    changed.add(ln.strip())
    else:
        for args in (["diff", "--name-only"], ["diff", "--cached", "--name-only"]):
            rc, out, _ = _run_git(repo_root, args)
            if rc == 0:
                for ln in out.splitlines():
                    if ln.strip():
                        changed.add(ln.strip())
    rc, out, _ = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
    if rc == 0:
        for ln in out.splitlines():
            if ln.strip():
                changed.add(ln.strip())

    result = []
    for rel in sorted(changed):
        if _is_coverage_artifact(rel):
            continue
        full = os.path.join(repo_root, rel)
        if not os.path.isfile(full):
            continue
        if is_production_source_file(rel):
            result.append(rel.replace("\\", "/"))
    return result


# ---------------------------------------------------------------------------
# Coverage report parsers (normalized to repo-relative POSIX paths)
# ---------------------------------------------------------------------------

def _normalize_report_path(path: str, repo_root: str) -> str:
    norm = path.replace("\\", "/")
    root_norm = os.path.abspath(repo_root).replace("\\", "/").rstrip("/")
    if os.path.isabs(path):
        abs_norm = os.path.abspath(path).replace("\\", "/")
        if abs_norm.startswith(root_norm + "/"):
            return abs_norm[len(root_norm) + 1 :]
    if norm.startswith(root_norm + "/"):
        return norm[len(root_norm) + 1 :]
    return norm.lstrip("./")


def parse_coverage_py_json(data: Dict[str, Any], repo_root: str) -> Dict[str, Any]:
    totals = data.get("totals") or {}
    total_pct = round(float(totals.get("percent_covered", 0.0)), 2)
    files_out: Dict[str, Dict[str, Any]] = {}
    for fpath, finfo in (data.get("files") or {}).items():
        if not isinstance(finfo, dict):
            continue
        summary = finfo.get("summary") or {}
        rel = _normalize_report_path(fpath, repo_root)
        missing = finfo.get("missing_lines") or []
        files_out[rel] = {
            "lines": round(float(summary.get("percent_covered", 0.0)), 2),
            "missingLines": [int(x) for x in missing if isinstance(x, int)],
        }
    return {
        "totals": {"lines": total_pct},
        "files": files_out,
    }


def parse_istanbul_summary(
    summary_data: Dict[str, Any],
    repo_root: str,
    final_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    total_raw = summary_data.get("total") or {}
    totals: Dict[str, float] = {}
    for metric in METRICS:
        entry = total_raw.get(metric)
        if isinstance(entry, dict) and _to_float(entry.get("pct")) is not None:
            totals[metric] = round(float(entry["pct"]), 2)
    if "lines" not in totals:
        totals["lines"] = 0.0

    missing_by_file: Dict[str, List[int]] = {}
    if isinstance(final_data, dict):
        for fpath, finfo in final_data.items():
            if not isinstance(finfo, dict):
                continue
            stmt_map = finfo.get("statementMap") or {}
            counts = finfo.get("s") or {}
            lines_set: Set[int] = set()
            for sid, hit in counts.items():
                if hit == 0 and sid in stmt_map:
                    loc = stmt_map[sid]
                    start = (loc.get("start") or {}).get("line") if isinstance(loc, dict) else None
                    if isinstance(start, int):
                        lines_set.add(start)
            missing_by_file[_normalize_report_path(fpath, repo_root)] = sorted(lines_set)

    files_out: Dict[str, Dict[str, Any]] = {}
    for fpath, finfo in summary_data.items():
        if fpath == "total" or not isinstance(finfo, dict):
            continue
        rel = _normalize_report_path(fpath, repo_root)
        entry_out: Dict[str, Any] = {"missingLines": missing_by_file.get(rel, [])}
        for metric in METRICS:
            mdata = finfo.get(metric)
            if isinstance(mdata, dict) and _to_float(mdata.get("pct")) is not None:
                entry_out[metric] = round(float(mdata["pct"]), 2)
        entry_out.setdefault("lines", 0.0)
        files_out[rel] = entry_out

    return {"totals": totals, "files": files_out}


def parse_llvm_cov_json(data: Dict[str, Any], repo_root: str) -> Dict[str, Any]:
    # Also support cargo-tarpaulin JSON structure ({ "files": [...] })
    if "data" not in data and isinstance(data.get("files"), list):
        return parse_tarpaulin_json(data, repo_root)

    entries = data.get("data") or []
    first = entries[0] if entries and isinstance(entries[0], dict) else {}
    raw_totals = first.get("totals") or {}
    totals: Dict[str, float] = {}
    for llvm_key, metric in (("lines", "lines"), ("branches", "branches"), ("functions", "functions")):
        sec = raw_totals.get(llvm_key)
        if isinstance(sec, dict) and _to_float(sec.get("percent")) is not None:
            totals[metric] = round(float(sec["percent"]), 2)
    totals.setdefault("lines", 0.0)

    files_out: Dict[str, Dict[str, Any]] = {}
    for finfo in first.get("files") or []:
        if not isinstance(finfo, dict):
            continue
        fname = finfo.get("filename")
        if not isinstance(fname, str):
            continue
        rel = _normalize_report_path(fname, repo_root)
        summary = finfo.get("summary") or {}
        line_sec = summary.get("lines") or {}
        missing_lines: Set[int] = set()
        for seg in finfo.get("segments") or []:
            # [line, col, count, hasCount, isRegionEntry, ...]
            if isinstance(seg, list) and len(seg) >= 4:
                line_no, _, count, has_count = seg[0], seg[1], seg[2], seg[3]
                if has_count and count == 0 and isinstance(line_no, int):
                    missing_lines.add(line_no)
        files_out[rel] = {
            "lines": round(float(line_sec.get("percent", 0.0)), 2),
            "missingLines": sorted(missing_lines),
        }
    return {"totals": totals, "files": files_out}


def parse_tarpaulin_json(data: Dict[str, Any], repo_root: str) -> Dict[str, Any]:
    total_covered = 0
    total_coverable = 0
    files_out: Dict[str, Dict[str, Any]] = {}
    for finfo in data.get("files") or []:
        if not isinstance(finfo, dict):
            continue
        raw_path = finfo.get("path")
        if isinstance(raw_path, list):
            joined = os.path.join(*[str(p) for p in raw_path])
        elif isinstance(raw_path, str):
            joined = raw_path
        else:
            continue
        rel = _normalize_report_path(joined, repo_root)
        covered = int(finfo.get("covered", 0))
        coverable = int(finfo.get("coverable", 0))
        total_covered += covered
        total_coverable += coverable
        pct = round((covered / coverable * 100.0) if coverable > 0 else 100.0, 2)
        missing: List[int] = []
        for tr in finfo.get("traces") or []:
            if isinstance(tr, dict):
                stats = tr.get("stats") or {}
                line_no = tr.get("line")
                if isinstance(line_no, int) and isinstance(stats, dict) and stats.get("Line") == 0:
                    missing.append(line_no)
        files_out[rel] = {"lines": pct, "missingLines": sorted(set(missing))}
    total_pct = round((total_covered / total_coverable * 100.0) if total_coverable > 0 else 100.0, 2)
    return {"totals": {"lines": total_pct}, "files": files_out}


def parse_lcov_text(text: str, repo_root: str) -> Dict[str, Any]:
    files_out: Dict[str, Dict[str, Any]] = {}
    tot_lf = tot_lh = 0
    tot_brf = tot_brh = 0
    tot_fnf = tot_fnh = 0

    cur_file: Optional[str] = None
    lf = lh = brf = brh = fnf = fnh = 0
    da_hits: Dict[int, int] = {}

    def flush() -> None:
        nonlocal tot_lf, tot_lh, tot_brf, tot_brh, tot_fnf, tot_fnh
        if cur_file is None:
            return
        eff_lf = lf if lf > 0 else len(da_hits)
        eff_lh = lh if lf > 0 else sum(1 for v in da_hits.values() if v > 0)
        tot_lf += eff_lf
        tot_lh += eff_lh
        tot_brf += brf
        tot_brh += brh
        tot_fnf += fnf
        tot_fnh += fnh
        pct = round((eff_lh / eff_lf * 100.0) if eff_lf > 0 else 100.0, 2)
        missing = sorted(line for line, hits in da_hits.items() if hits == 0)
        entry: Dict[str, Any] = {"lines": pct, "missingLines": missing}
        if brf > 0:
            entry["branches"] = round(brh / brf * 100.0, 2)
        if fnf > 0:
            entry["functions"] = round(fnh / fnf * 100.0, 2)
        files_out[_normalize_report_path(cur_file, repo_root)] = entry

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("SF:"):
            cur_file = line[3:].strip()
            lf = lh = brf = brh = fnf = fnh = 0
            da_hits = {}
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                try:
                    lno = int(parts[0])
                    hits = int(parts[1])
                    da_hits[lno] = da_hits.get(lno, 0) + hits
                except ValueError:
                    pass
        elif line.startswith("LF:"):
            lf = _to_int(line[3:]) or 0
        elif line.startswith("LH:"):
            lh = _to_int(line[3:]) or 0
        elif line.startswith("BRF:"):
            brf = _to_int(line[4:]) or 0
        elif line.startswith("BRH:"):
            brh = _to_int(line[4:]) or 0
        elif line.startswith("FNF:"):
            fnf = _to_int(line[4:]) or 0
        elif line.startswith("FNH:"):
            fnh = _to_int(line[4:]) or 0
        elif line == "end_of_record":
            flush()
            cur_file = None

    totals: Dict[str, float] = {
        "lines": round((tot_lh / tot_lf * 100.0) if tot_lf > 0 else 100.0, 2)
    }
    if tot_brf > 0:
        totals["branches"] = round(tot_brh / tot_brf * 100.0, 2)
    if tot_fnf > 0:
        totals["functions"] = round(tot_fnh / tot_fnf * 100.0, 2)
    return {"totals": totals, "files": files_out}


def parse_report_file(report_path: str, repo_root: str, fmt: Optional[str] = None) -> Dict[str, Any]:
    with open(report_path, "r", encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    inferred = fmt
    if inferred is None:
        if report_path.endswith(".info") or "end_of_record" in raw:
            inferred = "lcov"
        else:
            data = json.loads(raw)
            if isinstance(data, dict):
                if "totals" in data and "files" in data:
                    inferred = "coverage-py"
                elif "total" in data:
                    inferred = "istanbul"
                elif "data" in data or isinstance(data.get("files"), list):
                    inferred = "llvm-cov"
            if inferred is None:
                raise ValueError(f"Unrecognized coverage report format: {report_path}")
    if inferred == "lcov":
        return parse_lcov_text(raw, repo_root)
    data = json.loads(raw)
    if inferred == "coverage-py":
        return parse_coverage_py_json(data, repo_root)
    if inferred == "istanbul":
        final_path = os.path.join(os.path.dirname(report_path), "coverage-final.json")
        final_data = None
        if os.path.isfile(final_path):
            try:
                with open(final_path, "r", encoding="utf-8") as fh:
                    final_data = json.load(fh)
            except (OSError, ValueError):
                final_data = None
        return parse_istanbul_summary(data, repo_root, final_data)
    if inferred == "llvm-cov":
        return parse_llvm_cov_json(data, repo_root)
    raise ValueError(f"Unsupported reportFormat: {inferred}")


# ---------------------------------------------------------------------------
# Coverage runner (Python / TS / Rust / custom)
# ---------------------------------------------------------------------------

def _detect_js_runner(repo_root: str) -> Tuple[str, str]:
    """Return (package_manager_exec_prefix, tool_name 'vitest' | 'jest')."""
    if os.path.isfile(os.path.join(repo_root, "pnpm-lock.yaml")):
        pm = "pnpm exec"
    elif os.path.isfile(os.path.join(repo_root, "yarn.lock")):
        pm = "yarn"
    elif os.path.isfile(os.path.join(repo_root, "bun.lockb")) or os.path.isfile(os.path.join(repo_root, "bun.lock")):
        pm = "bunx"
    else:
        pm = "npx --no-install"

    pkg_path = os.path.join(repo_root, "package.json")
    deps: Dict[str, Any] = {}
    if os.path.isfile(pkg_path):
        try:
            with open(pkg_path, "r", encoding="utf-8") as fh:
                pkg = json.load(fh)
            for k in ("devDependencies", "dependencies"):
                if isinstance(pkg.get(k), dict):
                    deps.update(pkg[k])
        except (OSError, ValueError):
            pass

    for ext in (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs"):
        if os.path.isfile(os.path.join(repo_root, "vitest.config" + ext)):
            return pm, "vitest"
    if "vitest" in deps:
        return pm, "vitest"
    return pm, "jest"


def _detect_python_pytest(repo_root: str, parent_root: Optional[str] = None) -> List[str]:
    roots = [repo_root]
    if parent_root and parent_root != repo_root:
        roots.append(parent_root)
    for root in roots:
        for venv_dir in (".venv", "venv"):
            cand = os.path.join(root, venv_dir, "bin", "pytest")
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return [cand]
    if shutil.which("uv") and os.path.isfile(os.path.join(repo_root, "uv.lock")):
        return ["uv", "run", "pytest"]
    if shutil.which("poetry") and os.path.isfile(os.path.join(repo_root, "poetry.lock")):
        return ["poetry", "run", "pytest"]
    return [sys.executable, "-m", "pytest"]


def _detect_python_cov_source(repo_root: str) -> Optional[str]:
    pyproject = os.path.join(repo_root, "pyproject.toml")
    if os.path.isfile(pyproject):
        try:
            with open(pyproject, "r", encoding="utf-8") as fh:
                data = load_toml_text(fh.read())
            tool = data.get("tool") or {}
            cov_run = (tool.get("coverage") or {}).get("run") or {}
            if cov_run.get("source"):
                return None  # coverage.py already knows source
            ini_opts = ((tool.get("pytest") or {}).get("ini_options") or {}).get("addopts")
            joined = " ".join(ini_opts) if isinstance(ini_opts, list) else str(ini_opts or "")
            if "--cov" in joined:
                return None  # pytest addopts already passes --cov
        except OSError:
            pass
    if os.path.isdir(os.path.join(repo_root, "src")):
        return "src"
    return "."


def run_coverage(
    work_dir: str,
    cfg: Dict[str, Any],
    parent_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Run tests with coverage in work_dir and return parsed coverage dict."""
    env = os.environ.copy()
    with tempfile.TemporaryDirectory(prefix="coverage-guard-") as tmpdir:
        custom_cmd = cfg.get("command")
        if custom_cmd:
            proc = subprocess.run(
                custom_cmd,
                cwd=work_dir,
                shell=True,
                env=env,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Custom coverage command failed (exit {proc.returncode}): {custom_cmd}\n"
                    f"{proc.stdout[-1000:]}\n{proc.stderr[-1000:]}"
                )
            report_path = cfg.get("reportPath")
            if not report_path:
                for cand in (
                    "coverage/coverage-summary.json",
                    "coverage.json",
                    "coverage/lcov.info",
                    "lcov.info",
                    "tarpaulin-report.json",
                ):
                    full = os.path.join(work_dir, cand)
                    if os.path.isfile(full):
                        report_path = full
                        break
            else:
                if not os.path.isabs(report_path):
                    report_path = os.path.join(work_dir, report_path)
            if not report_path or not os.path.isfile(report_path):
                raise RuntimeError(
                    "Custom coverage command succeeded, but no coverage report file was found. "
                    "Set reportPath in your coverage-guard configuration."
                )
            return parse_report_file(report_path, work_dir, cfg.get("reportFormat"))

        lang = cfg.get("language")
        if lang == "python":
            report_file = os.path.join(tmpdir, "coverage.json")
            cov_data_file = os.path.join(tmpdir, ".coverage")
            env["COVERAGE_FILE"] = cov_data_file
            cmd = _detect_python_pytest(work_dir, parent_root)
            cov_src = _detect_python_cov_source(work_dir)
            if cov_src is not None:
                cmd.append(f"--cov={cov_src}")
            cmd.extend([f"--cov-report=json:{report_file}", "--cov-fail-under=0"])
            proc = subprocess.run(cmd, cwd=work_dir, env=env, capture_output=True, text=True)
            if proc.returncode != 0 or not os.path.isfile(report_file):
                raise RuntimeError(
                    f"pytest coverage run failed (exit {proc.returncode}): {' '.join(cmd)}\n"
                    f"{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
                )
            return parse_report_file(report_file, work_dir, "coverage-py")

        if lang == "typescript":
            pm, tool = _detect_js_runner(work_dir)
            out_dir = os.path.join(tmpdir, "cov")
            if tool == "vitest":
                cmd_str = (
                    f"{pm} vitest run --coverage "
                    f"--coverage.reporter=json-summary --coverage.reporter=json "
                    f"--coverage.reportsDirectory={shlex.quote(out_dir)}"
                )
            else:
                cmd_str = (
                    f"{pm} jest --coverage "
                    f"--coverageReporters=json-summary --coverageReporters=json "
                    f"--coverageDirectory={shlex.quote(out_dir)}"
                )
            proc = subprocess.run(cmd_str, cwd=work_dir, shell=True, env=env, capture_output=True, text=True)
            summary_path = os.path.join(out_dir, "coverage-summary.json")
            if not os.path.isfile(summary_path):
                raise RuntimeError(
                    f"{tool} coverage run failed (exit {proc.returncode}): {cmd_str}\n"
                    f"{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
                )
            return parse_report_file(summary_path, work_dir, "istanbul")

        if lang == "rust":
            if parent_root:
                parent_target = os.path.join(parent_root, "target")
                if os.path.isdir(parent_target) and "CARGO_TARGET_DIR" not in env:
                    env["CARGO_TARGET_DIR"] = parent_target
            has_tarp_cfg = os.path.isfile(os.path.join(work_dir, "tarpaulin.toml"))
            has_llvm = shutil.which("cargo-llvm-cov") is not None
            if has_llvm and not has_tarp_cfg:
                report_file = os.path.join(tmpdir, "llvm-cov.json")
                cmd = ["cargo", "llvm-cov", "--json", "--output-path", report_file]
                proc = subprocess.run(cmd, cwd=work_dir, env=env, capture_output=True, text=True)
                if proc.returncode != 0 or not os.path.isfile(report_file):
                    raise RuntimeError(
                        f"cargo llvm-cov failed (exit {proc.returncode}):\n"
                        f"{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
                    )
                return parse_report_file(report_file, work_dir, "llvm-cov")
            cmd = ["cargo", "tarpaulin", "--out", "Json", "--output-dir", tmpdir]
            proc = subprocess.run(cmd, cwd=work_dir, env=env, capture_output=True, text=True)
            report_file = os.path.join(tmpdir, "tarpaulin-report.json")
            if proc.returncode != 0 or not os.path.isfile(report_file):
                raise RuntimeError(
                    f"cargo tarpaulin failed (exit {proc.returncode}):\n"
                    f"{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
                )
            return parse_report_file(report_file, work_dir, "llvm-cov")

        raise RuntimeError(
            "Unable to infer coverage command for this repository. "
            "Configure 'command' in your project config or AGENTS.md marker."
        )


# ---------------------------------------------------------------------------
# Baseline measurement & caching (via temporary git worktree)
# ---------------------------------------------------------------------------

def _same_lockfile(repo_root: str, wt_dir: str) -> bool:
    for lf in ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lockb", "bun.lock"):
        p1 = os.path.join(repo_root, lf)
        p2 = os.path.join(wt_dir, lf)
        if os.path.isfile(p1) and os.path.isfile(p2):
            try:
                with open(p1, "rb") as f1, open(p2, "rb") as f2:
                    return f1.read() == f2.read()
            except OSError:
                return False
    return False


def get_or_measure_baseline(
    repo_root: str,
    common_dir: str,
    base_sha: str,
    cfg: Dict[str, Any],
) -> Dict[str, float]:
    cache_dir = os.path.join(common_dir, "coverage-guard")
    cache_path = os.path.join(cache_dir, f"baseline-{base_sha}.json")
    if os.path.isfile(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            if isinstance(cached, dict) and isinstance(cached.get("totals"), dict):
                return {k: round(float(v), 2) for k, v in cached["totals"].items()}
        except (OSError, ValueError):
            pass

    wt_parent = tempfile.mkdtemp(prefix="coverage-guard-wt-")
    wt_dir = os.path.join(wt_parent, "base")
    try:
        rc, _, err = _run_git(repo_root, ["worktree", "add", "--detach", wt_dir, base_sha])
        if rc != 0:
            raise RuntimeError(f"Failed to create git worktree for baseline {base_sha[:8]}: {err.strip()}")
        # Reuse node_modules when lockfile matches
        parent_nm = os.path.join(repo_root, "node_modules")
        wt_nm = os.path.join(wt_dir, "node_modules")
        if os.path.isdir(parent_nm) and not os.path.exists(wt_nm) and _same_lockfile(repo_root, wt_dir):
            try:
                os.symlink(parent_nm, wt_nm)
            except OSError:
                pass
        base_cfg = detect_config(wt_dir)
        # Keep explicit command / language fallback if base commit didn't have override yet
        if not base_cfg.get("language"):
            base_cfg["language"] = cfg.get("language")
        if not base_cfg.get("command") and cfg.get("command"):
            base_cfg["command"] = cfg.get("command")
            base_cfg["reportPath"] = cfg.get("reportPath")
            base_cfg["reportFormat"] = cfg.get("reportFormat")
        report = run_coverage(wt_dir, base_cfg, parent_root=repo_root)
        totals = {k: round(float(v), 2) for k, v in (report.get("totals") or {}).items()}
        os.makedirs(cache_dir, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "sha": base_sha,
                    "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "totals": totals,
                },
                fh,
                indent=2,
            )
        return totals
    finally:
        _run_git(repo_root, ["worktree", "remove", "--force", wt_dir])
        shutil.rmtree(wt_parent, ignore_errors=True)


# ---------------------------------------------------------------------------
# Evaluation logic
# ---------------------------------------------------------------------------

def evaluate_coverage(
    report: Dict[str, Any],
    cfg: Dict[str, Any],
    baseline_totals: Optional[Dict[str, float]],
    changed_files: Sequence[str],
) -> Dict[str, Any]:
    """Evaluate coverage against target & baseline (Option alpha when main < target)."""
    totals = report.get("totals") or {}
    files = report.get("files") or {}
    thresholds: Dict[str, float] = dict(cfg.get("thresholds") or {})
    primary_target = float(cfg["target"])
    thresholds.setdefault("lines", primary_target)

    current_line = round(float(totals.get("lines", 0.0)), 2)
    baseline_line = (
        round(float(baseline_totals["lines"]), 2)
        if baseline_totals is not None and "lines" in baseline_totals
        else None
    )

    reasons: List[str] = []
    failed_files: List[Dict[str, Any]] = []
    passed = True

    if baseline_line is None:
        # No base branch yet: require total >= target
        for metric, tgt in thresholds.items():
            cur = round(float(totals.get(metric, 0.0)), 2)
            if cur < round(tgt, 2):
                passed = False
                reasons.append(f"total {metric} {cur:.2f}% < target {tgt:.2f}%")
    elif baseline_line >= round(primary_target, 2):
        # main already meets target: total >= max(target, baseline)
        for metric, tgt in thresholds.items():
            cur = round(float(totals.get(metric, 0.0)), 2)
            base_val = round(float(baseline_totals.get(metric, tgt)), 2) if baseline_totals else tgt
            req = max(round(tgt, 2), base_val)
            if cur < req:
                passed = False
                reasons.append(
                    f"total {metric} {cur:.2f}% < required {req:.2f}% "
                    f"(target {tgt:.2f}%, main {base_val:.2f}%)"
                )
    else:
        # Option alpha: main < target -> ratchet total >= main AND changed files >= target
        for metric, tgt in thresholds.items():
            cur = round(float(totals.get(metric, 0.0)), 2)
            base_val = (
                round(float(baseline_totals[metric]), 2)
                if baseline_totals and metric in baseline_totals
                else None
            )
            if base_val is not None and cur < base_val:
                passed = False
                reasons.append(
                    f"total {metric} {cur:.2f}% regressed below main baseline {base_val:.2f}%"
                )
        for rel in changed_files:
            finfo = files.get(rel)
            if finfo is None:
                # Try matching by suffix when report uses relative subdir paths
                for k, v in files.items():
                    if k == rel or k.endswith("/" + rel) or rel.endswith("/" + k):
                        finfo = v
                        break
            if finfo is None:
                pct = 0.0
                missing: List[int] = []
            else:
                pct = round(float(finfo.get("lines", 0.0)), 2)
                missing = list(finfo.get("missingLines") or [])
            if pct < round(primary_target, 2):
                passed = False
                failed_files.append(
                    {
                        "path": rel,
                        "coverage": pct,
                        "required": round(primary_target, 2),
                        "missingLines": missing[:50],
                    }
                )
        if failed_files:
            reasons.append(
                f"{len(failed_files)} changed file(s) below target {primary_target:.2f}%"
            )

    # Also collect uncovered details for changed files (or lowest files) when failed
    if not passed and not failed_files:
        for rel in changed_files:
            finfo = files.get(rel)
            if finfo is not None:
                pct = round(float(finfo.get("lines", 0.0)), 2)
                if pct < 100.0:
                    failed_files.append(
                        {
                            "path": rel,
                            "coverage": pct,
                            "required": round(primary_target, 2),
                            "missingLines": list(finfo.get("missingLines") or [])[:50],
                        }
                    )
        if not failed_files:
            lowest = sorted(files.items(), key=lambda kv: kv[1].get("lines", 100.0))[:5]
            for rel, finfo in lowest:
                pct = round(float(finfo.get("lines", 0.0)), 2)
                if pct < 100.0:
                    failed_files.append(
                        {
                            "path": rel,
                            "coverage": pct,
                            "required": round(primary_target, 2),
                            "missingLines": list(finfo.get("missingLines") or [])[:50],
                        }
                    )

    if passed:
        if baseline_line is None:
            summary = f"PASS: total {current_line:.2f}% >= target {primary_target:.2f}%"
        elif baseline_line >= round(primary_target, 2):
            req = max(round(primary_target, 2), baseline_line)
            summary = (
                f"PASS: total {current_line:.2f}% >= required {req:.2f}% "
                f"(target {primary_target:.2f}%, main {baseline_line:.2f}%)"
            )
        else:
            summary = (
                f"PASS: total {current_line:.2f}% >= main {baseline_line:.2f}% "
                f"and all changed files >= target {primary_target:.2f}%"
            )
    else:
        summary = "FAIL: " + "; ".join(reasons)

    return {
        "passed": passed,
        "target": round(primary_target, 2),
        "baseline": baseline_line,
        "current": current_line,
        "totals": totals,
        "summary": summary,
        "failedFiles": failed_files,
    }


def write_stamp(git_dir: str, payload: Dict[str, Any]) -> str:
    stamp_dir = os.path.join(git_dir, "coverage-guard")
    os.makedirs(stamp_dir, exist_ok=True)
    stamp_path = os.path.join(stamp_dir, "stamp.json")
    with open(stamp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return stamp_path


def _format_human_output(stamp: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    lines = [
        f"[coverage-guard] {stamp['summary']}",
        f"  config sources : {', '.join(cfg.get('sources') or ['cli'])}",
        f"  base branch    : {stamp.get('baseBranch') or '(none)'} ({(stamp.get('baseSha') or '')[:8]})",
        f"  fingerprint    : {stamp['fingerprint']}",
    ]
    failed = stamp.get("failedFiles") or []
    if failed:
        lines.append("  uncovered targets:")
        for item in failed:
            miss = item.get("missingLines") or []
            miss_str = ", ".join(str(x) for x in miss[:20])
            if len(miss) > 20:
                miss_str += ", ..."
            suffix = f" (missing lines: {miss_str})" if miss_str else ""
            lines.append(
                f"    - {item['path']}: {item['coverage']:.2f}% < {item['required']:.2f}%{suffix}"
            )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check coverage and issue verification stamp.")
    parser.add_argument("--repo", default=".", help="Path inside the target git repository.")
    parser.add_argument("--target", type=float, default=None, help="One-off coverage target override (%).")
    parser.add_argument("--no-stamp", action="store_true", help="Do not write stamp.json.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")
    args = parser.parse_args(argv)

    resolved = resolve_repo_paths(os.path.abspath(args.repo))
    if resolved is None:
        sys.stderr.write("[coverage-guard] Not inside a Git repository.\n")
        return 2
    repo_root, git_dir, common_dir = resolved

    cfg = detect_config(repo_root)
    if args.target is not None:
        cfg["enabled"] = True
        cfg["target"] = float(args.target)
        cfg["thresholds"]["lines"] = float(args.target)
        if not cfg.get("language"):
            if os.path.isfile(os.path.join(repo_root, "pyproject.toml")):
                cfg["language"] = "python"
            elif os.path.isfile(os.path.join(repo_root, "package.json")):
                cfg["language"] = "typescript"
            elif os.path.isfile(os.path.join(repo_root, "Cargo.toml")):
                cfg["language"] = "rust"

    if not cfg.get("enabled"):
        reason = (
            "coverage-guard is explicitly disabled in project configuration."
            if cfg.get("explicitDisabled")
            else "No coverage target found in project configuration (pyproject.toml, vitest/jest config, package.json, Cargo.toml, tarpaulin.toml, or AGENTS.md/CLAUDE.md)."
        )
        if args.as_json:
            print(json.dumps({"enabled": False, "reason": reason}, ensure_ascii=False, indent=2))
        else:
            print(f"[coverage-guard] Skipped: {reason}")
        return 0

    try:
        report = run_coverage(repo_root, cfg)
        base_branch, base_sha = resolve_base_branch(repo_root, cfg.get("baseBranch"))
        baseline_totals: Optional[Dict[str, float]] = None
        if base_sha is not None:
            baseline_totals = get_or_measure_baseline(repo_root, common_dir, base_sha, cfg)
        changed_files = get_changed_production_files(repo_root, base_sha)
        result = evaluate_coverage(report, cfg, baseline_totals, changed_files)
    except Exception as exc:
        sys.stderr.write(f"[coverage-guard] Error: {exc}\n")
        return 2

    head_sha, fingerprint = compute_fingerprint(repo_root)
    stamp = {
        "version": STAMP_VERSION,
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "head": head_sha,
        "fingerprint": fingerprint,
        "baseBranch": base_branch,
        "baseSha": base_sha,
        "target": result["target"],
        "baseline": result["baseline"],
        "current": result["current"],
        "passed": result["passed"],
        "summary": result["summary"],
        "failedFiles": result["failedFiles"],
    }
    if not args.no_stamp:
        write_stamp(git_dir, stamp)

    if args.as_json:
        print(json.dumps(stamp, ensure_ascii=False, indent=2))
    else:
        print(_format_human_output(stamp, cfg))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
