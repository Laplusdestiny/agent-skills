#!/usr/bin/env python3
"""PreToolUse coverage gate hook for Claude Code, Antigravity, and Copilot.

Intercepts `git commit` commands in repositories that declare a coverage target
in existing project config files, and checks the local verification stamp
(<git-dir>/coverage-guard/stamp.json) issued by the coverage-guard skill.

Standalone (no imports from .apm/skills/) so APM can deploy hooks independently.
Compatible with Python 3.8+ using only the standard library. Fails open on error.
"""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, TextIO, Tuple

sys.dont_write_bytecode = True

SEPARATORS = {"&&", "||", ";", "|", "&", "\n", ";;", "|&"}
PREFIX_COMMANDS = {"sudo", "doas", "env", "nohup", "time", "command", "exec", "nice"}
PREFIX_VALUE_OPTIONS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S"},
    "nice": {"-n"},
}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GIT_GLOBAL_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
COMMIT_VALUE_OPTS = {"-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message", "--fixup", "--squash", "--author", "--date", "-t", "--template", "--cleanup", "-u", "--untracked-files", "-S", "--gpg-sign", "--trailer", "--pathspec-from-file"}

SOURCE_EXTENSIONS: Set[str] = {
    ".py", ".pyi",
    ".ts", ".tsx", ".mts", ".cts",
    ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".java", ".kt", ".kts",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".scala",
    ".ex", ".exs", ".sh", ".bash", ".zsh",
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
# Minimal TOML & config detection (mirrors check_coverage.py)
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


def _strip_js_comments(text: str) -> str:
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
    return out


def detect_config(repo_root: str) -> Dict[str, Any]:
    """Detect whether coverage-guard is enabled and its primary target."""
    thresholds: Dict[str, float] = {}
    override: Dict[str, Any] = {}
    md_override: Dict[str, Any] = {}

    def read_text(rel: str) -> Optional[str]:
        path = os.path.join(repo_root, rel)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except OSError:
            return None

    def extract_override(raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        if isinstance(raw.get("enabled"), bool):
            override["enabled"] = raw["enabled"]
        tgt = _to_float(raw.get("target"))
        if tgt is not None:
            override["target"] = tgt

    # Python
    pyproject_text = read_text("pyproject.toml")
    if pyproject_text is not None:
        data = load_toml_text(pyproject_text)
        tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
        cov = tool.get("coverage") if isinstance(tool.get("coverage"), dict) else {}
        report = cov.get("report") if isinstance(cov.get("report"), dict) else {}
        fail_under = _to_float(report.get("fail_under"))
        if fail_under is not None:
            thresholds["lines"] = fail_under
        pytest_cfg = tool.get("pytest") if isinstance(tool.get("pytest"), dict) else {}
        ini_opts = pytest_cfg.get("ini_options") if isinstance(pytest_cfg.get("ini_options"), dict) else {}
        addopts_target = _extract_cov_fail_under_from_addopts(ini_opts.get("addopts"))
        if addopts_target is not None and "lines" not in thresholds:
            thresholds["lines"] = addopts_target
        extract_override(tool.get("coverage-guard"))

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
        if parser.has_option(pytest_section, "addopts") and "lines" not in thresholds:
            val = _extract_cov_fail_under_from_addopts(parser.get(pytest_section, "addopts"))
            if val is not None:
                thresholds["lines"] = val

    # TypeScript / JS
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
                    for m in METRICS:
                        val = _to_float(cov_th["global"].get(m))
                        if val is not None:
                            thresholds.setdefault(m, val)
            extract_override(pkg.get("coverageGuard"))

    for prefix in ("vitest.config", "vite.config"):
        for ext in (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs"):
            txt = read_text(prefix + ext)
            if txt is None:
                continue
            block = _extract_js_block(_strip_js_comments(txt), r"thresholds")
            if block:
                for k, v in _parse_js_thresholds_body(block).items():
                    thresholds.setdefault(k, v)
                break

    for ext in (".json", ".ts", ".mts", ".cts", ".js", ".mjs", ".cjs"):
        txt = read_text("jest.config" + ext)
        if txt is None:
            continue
        if ext == ".json":
            try:
                jdata = json.loads(txt)
            except ValueError:
                jdata = {}
            cov_th = jdata.get("coverageThreshold") if isinstance(jdata, dict) else None
            if isinstance(cov_th, dict) and isinstance(cov_th.get("global"), dict):
                for m in METRICS:
                    val = _to_float(cov_th["global"].get(m))
                    if val is not None:
                        thresholds.setdefault(m, val)
                break
        else:
            cov_block = _extract_js_block(_strip_js_comments(txt), r"coverageThreshold")
            if cov_block:
                global_block = _extract_js_block(cov_block, r'["\']?global["\']?')
                if global_block:
                    for k, v in _parse_js_thresholds_body(global_block).items():
                        thresholds.setdefault(k, v)
                    break

    # Rust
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

    cargo_text = read_text("Cargo.toml")
    if cargo_text is not None:
        cdata = load_toml_text(cargo_text)
        for root_key in ("package", "workspace"):
            sec = cdata.get(root_key)
            if isinstance(sec, dict) and isinstance(sec.get("metadata"), dict):
                extract_override(sec["metadata"].get("coverage-guard"))

    # Markdown markers
    for md_file in ("AGENTS.md", "CLAUDE.md"):
        md_text = read_text(md_file)
        if md_text is None:
            continue
        for k, v in _parse_markdown_markers(md_text).items():
            md_override.setdefault(k, v)

    merged_override: Dict[str, Any] = {}
    merged_override.update(md_override)
    merged_override.update(override)
    if "target" in merged_override:
        thresholds["lines"] = float(merged_override["target"])

    primary_target: Optional[float] = thresholds.get("lines")
    if primary_target is None and thresholds:
        primary_target = next(iter(thresholds.values()))

    explicit_enabled = merged_override.get("enabled")
    enabled = False if explicit_enabled is False else (primary_target is not None)
    return {"enabled": enabled, "target": primary_target, "thresholds": thresholds}


# ---------------------------------------------------------------------------
# Shell command parsing & git commit detection
# ---------------------------------------------------------------------------

def split_segments(command: str) -> List[List[str]]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = [t for t in re.split(r"(&&|\|\||[;|&\n])|[ \t\r]+", command) if t]
    segments: List[List[str]] = []
    current: List[str] = []
    for token in tokens:
        if token in SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def strip_prefixes(tokens: Sequence[str]) -> List[str]:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if ASSIGNMENT.match(tok):
            idx += 1
            continue
        base = os.path.basename(tok)
        if base in PREFIX_COMMANDS:
            idx += 1
            val_opts = PREFIX_VALUE_OPTIONS.get(base, set())
            while idx < n and tokens[idx].startswith("-"):
                opt = tokens[idx]
                idx += 1
                if opt == "--":
                    break
                if opt in val_opts and idx < n:
                    idx += 1
            continue
        break
    return list(tokens[idx:])


def _unwrap_subshell(tokens: Sequence[str]) -> Optional[str]:
    if not tokens:
        return None
    base = os.path.basename(tokens[0])
    if base not in ("sh", "bash", "zsh", "dash", "ksh"):
        return None
    for i in range(1, len(tokens)):
        tok = tokens[i]
        if tok == "--":
            break
        if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
            if i + 1 < len(tokens):
                return tokens[i + 1]
            break
    return None


def _parse_git_segment(tokens: Sequence[str]) -> Optional[Tuple[Optional[str], str, List[str]]]:
    """If tokens run git, return (minus_C_dir, subcommand, subcommand_args)."""
    if not tokens or os.path.basename(tokens[0]) != "git":
        return None
    git_dir_arg: Optional[str] = None
    idx = 1
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok == "-C" and idx + 1 < n:
            git_dir_arg = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            git_dir_arg = tok[2:]
            idx += 1
            continue
        if tok in GIT_GLOBAL_VALUE_OPTS and idx + 1 < n:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return git_dir_arg, tok, list(tokens[idx + 1 :])
    return None


def find_git_commits(command: str, base_cwd: str, _depth: int = 0) -> List[Dict[str, Any]]:
    """Find all `git commit` invocations in a shell command."""
    if _depth > 4:
        return []
    commits: List[Dict[str, Any]] = []
    cur_cwd = base_cwd
    saw_git_add = False
    for raw_seg in split_segments(command):
        seg = strip_prefixes(raw_seg)
        if not seg:
            continue
        nested = _unwrap_subshell(seg)
        if nested is not None:
            commits.extend(find_git_commits(nested, cur_cwd, _depth + 1))
            continue
        if seg[0] == "cd" and len(seg) >= 2 and not seg[1].startswith("-"):
            target_dir = os.path.expanduser(seg[1])
            cur_cwd = target_dir if os.path.isabs(target_dir) else os.path.abspath(os.path.join(cur_cwd, target_dir))
            continue
        parsed = _parse_git_segment(seg)
        if parsed is None:
            continue
        c_dir, subcmd, sub_args = parsed
        if subcmd == "add":
            saw_git_add = True
            continue
        if subcmd != "commit":
            continue
        if any(a in ("-h", "--help", "--dry-run") for a in sub_args):
            continue

        has_all = False
        has_amend = False
        pathspecs: List[str] = []
        idx = 0
        after_dashdash = False
        while idx < len(sub_args):
            arg = sub_args[idx]
            idx += 1
            if after_dashdash:
                pathspecs.append(arg)
                continue
            if arg == "--":
                after_dashdash = True
                continue
            if arg == "--all":
                has_all = True
                continue
            if arg == "--amend":
                has_amend = True
                continue
            if arg in COMMIT_VALUE_OPTS:
                idx += 1
                continue
            if arg.startswith("--"):
                continue
            if arg.startswith("-") and len(arg) > 1:
                flags = arg[1:]
                if "a" in flags:
                    has_all = True
                # Handle -m"msg" or -am "msg"
                if "m" in flags and flags.endswith("m"):
                    idx += 1
                continue
            pathspecs.append(arg)

        target_cwd = cur_cwd
        if c_dir:
            expanded = os.path.expanduser(c_dir)
            target_cwd = expanded if os.path.isabs(expanded) else os.path.abspath(os.path.join(cur_cwd, expanded))
        commits.append(
            {
                "cwd": target_cwd,
                "hasAll": has_all,
                "hasAmend": has_amend,
                "sawGitAdd": saw_git_add,
                "pathspecs": pathspecs,
            }
        )
    return commits


# ---------------------------------------------------------------------------
# Git & fingerprint helpers (identical contract to check_coverage.py)
# ---------------------------------------------------------------------------

def _run_git(repo_root: str, args: Sequence[str]) -> Tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", repo_root] + list(args),
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout, proc.stderr


def resolve_repo_paths(start_dir: str) -> Optional[Tuple[str, str]]:
    if not os.path.isdir(start_dir):
        return None
    rc, out, _ = _run_git(start_dir, ["rev-parse", "--show-toplevel", "--git-dir"])
    if rc != 0:
        return None
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    top = os.path.abspath(lines[0])
    git_dir = lines[1] if os.path.isabs(lines[1]) else os.path.abspath(os.path.join(start_dir, lines[1]))
    return top, git_dir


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


def compute_fingerprint(repo_root: str) -> Tuple[str, str]:
    rc, out, _ = _run_git(repo_root, ["rev-parse", "HEAD"])
    head = out.strip() if rc == 0 and out.strip() else "UNBORN"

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


def _commit_touches_source(repo_root: str, commit_info: Dict[str, Any]) -> bool:
    candidates: Set[str] = set()
    rc, staged_out, _ = _run_git(repo_root, ["diff", "--cached", "--name-only"])
    if rc == 0:
        for ln in staged_out.splitlines():
            if ln.strip():
                candidates.add(ln.strip())

    for p in commit_info.get("pathspecs") or []:
        candidates.add(p)

    if commit_info.get("hasAll") or commit_info.get("sawGitAdd"):
        rc2, wt_out, _ = _run_git(repo_root, ["diff", "--name-only"])
        if rc2 == 0:
            for ln in wt_out.splitlines():
                if ln.strip():
                    candidates.add(ln.strip())
    if commit_info.get("sawGitAdd"):
        rc3, untracked_out, _ = _run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
        if rc3 == 0:
            for ln in untracked_out.splitlines():
                if ln.strip():
                    candidates.add(ln.strip())

    if not candidates:
        # e.g. `git commit --amend --no-edit` (message-only) or nothing staged
        return False

    return any(is_source_file(p) for p in candidates if not _is_coverage_artifact(p))


def evaluate_commit(commit_info: Dict[str, Any]) -> Optional[str]:
    """Return a deny reason string, or None to allow the commit through."""
    resolved = resolve_repo_paths(commit_info["cwd"])
    if resolved is None:
        return None
    repo_root, git_dir = resolved

    cfg = detect_config(repo_root)
    if not cfg.get("enabled"):
        return None

    if not _commit_touches_source(repo_root, commit_info):
        return None

    stamp_path = os.path.join(git_dir, "coverage-guard", "stamp.json")
    if not os.path.isfile(stamp_path):
        return (
            "[coverage-guard] カバレッジ検証スタンプが見つかりません "
            f"(目標: {cfg['target']:.2f}%)。コミット前に coverage-guard スキル "
            "(check_coverage.py) を実行してカバレッジを計測・検証してください。"
        )

    try:
        with open(stamp_path, "r", encoding="utf-8") as fh:
            stamp = json.load(fh)
    except (OSError, ValueError):
        return (
            "[coverage-guard] カバレッジ検証スタンプを読み取れませんでした。"
            "コミット前に coverage-guard スキル (check_coverage.py) を再実行してください。"
        )

    head, fp = compute_fingerprint(repo_root)
    if not isinstance(stamp, dict) or stamp.get("fingerprint") != fp or stamp.get("head") != head:
        return (
            "[coverage-guard] 直近のカバレッジ計測後にファイルが変更されています（スタンプ期限切れ）。"
            "コミット前に coverage-guard スキル (check_coverage.py) を再実行してください。"
        )

    if not stamp.get("passed"):
        summary = stamp.get("summary") or "カバレッジが基準値を満たしていません"
        failed = stamp.get("failedFiles") or []
        detail = ""
        if failed:
            names = ", ".join(
                f"{item.get('path')} ({item.get('coverage')}% < {item.get('required')}%)"
                for item in failed[:5]
                if isinstance(item, dict)
            )
            if names:
                detail = f" 未達ファイル: {names}。"
        return (
            f"[coverage-guard] {summary}。{detail}"
            "coverage-guard スキルに従ってテストケースを追加し、再計測して PASS にしてからコミットしてください。"
        )

    return None


# ---------------------------------------------------------------------------
# Harness I/O normalization (Claude Code / Antigravity / Copilot)
# ---------------------------------------------------------------------------

def parse_input(payload: Dict[str, Any]) -> Tuple[Optional[str], str, str]:
    """Return (shell_command_or_None, harness, cwd)."""
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        ws = payload.get("workspacePaths")
        if isinstance(ws, list) and ws and isinstance(ws[0], str):
            cwd = ws[0]
        else:
            cwd = os.getcwd()

    # Antigravity: {"toolCall": {"name": "run_command", "args": {"CommandLine": "..."}}}
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        args = tool_call.get("args")
        if isinstance(args, dict):
            cmd = args.get("CommandLine") or args.get("command")
            if isinstance(cmd, str):
                return cmd, "antigravity", cwd
        return None, "antigravity", cwd

    # Copilot: {"toolName": "bash", "toolArgs": "{\"command\": \"...\"}"}
    if "toolName" in payload:
        raw = payload.get("toolArgs")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw else {}
            except ValueError:
                args = {}
        else:
            args = raw if isinstance(raw, dict) else {}
        cmd = args.get("command") if isinstance(args, dict) else None
        return (cmd if isinstance(cmd, str) else None), "copilot", cwd

    # Claude Code: {"tool_name": "Bash", "tool_input": {"command": "..."}}
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        cmd = tool_input.get("command")
        if isinstance(cmd, str):
            return cmd, "claude", cwd
    return None, "claude", cwd


def format_output(reason: Optional[str], harness: str) -> Optional[Dict[str, Any]]:
    if reason is None:
        return None
    if harness == "antigravity":
        return {"decision": "deny", "reason": reason}
    if harness == "copilot":
        return {"permissionDecision": "deny", "permissionDecisionReason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    try:
        payload = json.loads(stdin.read() or "{}")
        if not isinstance(payload, dict):
            return 0
        command, harness, cwd = parse_input(payload)
        if not command:
            return 0
        commits = find_git_commits(command, cwd)
        for commit_info in commits:
            reason = evaluate_commit(commit_info)
            if reason is not None:
                out = format_output(reason, harness)
                if out is not None:
                    stdout.write(json.dumps(out, ensure_ascii=False))
                return 0
        return 0
    except Exception as exc:
        sys.stderr.write(f"coverage-guard hook error (fail-open): {exc}\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
