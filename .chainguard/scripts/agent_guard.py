#!/usr/bin/env python3
"""Agent Guard: Chainguard Check for catching AI coding-agent mistakes in PR diffs."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

DEFAULT_CONFIG = {
    "max_changed_files": 25,
    "protected_paths": [
        ".chainguard/**",
        ".github/workflows/**",
        "CODEOWNERS",
        "**/auth/**",
        "**/payments/**",
    ],
    "todo_ignore_paths": [
        "**/*.md",
        "tests/**",
        "test/**",
        "**/__tests__/**",
    ],
    "flag_todos": True,
    "flag_deleted_tests": True,
    "flag_skipped_tests": True,
    "package_timeout_seconds": 8,
}

TEST_FILE_PATTERNS = (
    re.compile(r"(^|/)test_[^/]+\.py$"),
    re.compile(r"(^|/)[^/]+_test\.py$"),
    re.compile(r"(^|/)[^/]+\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs)$"),
    re.compile(r"(^|/)[^/]+_test\.go$"),
    re.compile(r"(^|/)(tests|__tests__)/"),
)

TEST_DEF_PATTERNS = (
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"^\s*(?:it|test)\s*\(\s*['\"`]([^'\"`]+)['\"`]"),
    re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\("),
)

SKIP_PATTERNS = (
    (re.compile(r"@pytest\.mark\.skip(?:if)?\b"), "pytest skip decorator"),
    (re.compile(r"@unittest\.skip(?:If|Unless)?\b"), "unittest skip decorator"),
    (re.compile(r"\bpytest\.skip\s*\("), "pytest.skip() call"),
    (re.compile(r"\b(?:it|test|describe)\.skip\s*\("), "JS/TS .skip() test"),
    (re.compile(r"\b(?:xit|xtest|xdescribe)\s*\("), "JS/TS x-prefixed skipped test"),
    (re.compile(r"\bt\.Skip(?:f|Now)?\s*\("), "Go t.Skip() call"),
)

LEFTOVER_PATTERNS = (
    (re.compile(r"(?:#|//|/\*|\*)\s*(TODO|FIXME|XXX|HACK)\b"), "Leftover {match} marker"),
    (re.compile(r"\braise\s+NotImplementedError\b"), "Unimplemented stub (NotImplementedError)"),
    (re.compile(r"\bthrow\s+new\s+Error\s*\(\s*['\"]not implemented['\"]", re.I), "Unimplemented stub error"),
    (re.compile(r"\b(?:todo|unimplemented)!\s*\("), "Unimplemented Rust macro"),
)

MAX_ANNOTATIONS = 50


@dataclass(frozen=True)
class Finding:
    level: str  # "error" | "warning"
    file: str
    line: int | None
    rule: str
    message: str

    def to_annotation(self) -> str:
        loc = f"file={self.file}"
        if self.line is not None and self.line > 0:
            loc += f",line={self.line}"
        safe_msg = self.message.replace("\r", " ").replace("\n", " ")
        return f"::{self.level} {loc},title={self.rule}::{safe_msg}"


def load_config(repo_root: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = repo_root / ".agentguard.json"
    if cfg_path.is_file():
        try:
            user_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid .agentguard.json: {exc}") from exc
    return cfg


def run_git(repo_root: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def resolve_base_revision(repo_root: Path, explicit_base: str | None) -> str | None:
    candidate = (explicit_base or os.environ.get("CHAINGUARD_BASE_REVISION", "")).strip()
    if candidate:
        run_git(repo_root, ["rev-parse", "--verify", f"{candidate}^{{commit}}"])
        return candidate

    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD~1^{commit}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return "HEAD~1"
    return None


def matches_any_glob(path: str, patterns: Iterable[str]) -> bool:
    norm = path.replace("\\", "/").removeprefix("./")
    for raw in patterns:
        pat = raw.replace("\\", "/").removeprefix("./")
        if fnmatch.fnmatch(norm, pat):
            return True
        if pat.startswith("**/") and fnmatch.fnmatch(norm, pat[3:]):
            return True
        if pat.endswith("/**") and (norm == pat[:-3] or norm.startswith(pat[:-2])):
            return True
    return False


def is_test_file(path: str) -> bool:
    norm = path.replace("\\", "/").removeprefix("./")
    return any(p.search(norm) for p in TEST_FILE_PATTERNS)


def get_changed_files(repo_root: Path, base_rev: str) -> list[tuple[str, str]]:
    out = run_git(repo_root, ["diff", "--name-status", "--no-renames", base_rev, "HEAD"])
    changed: list[tuple[str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 1)
        if len(parts) == 2:
            changed.append((parts[0].strip(), parts[1].strip()))
    return changed


def parse_unified_diff(diff_text: str) -> tuple[dict[str, list[tuple[int, str]]], dict[str, list[tuple[int, str]]]]:
    """Return (added_lines_by_file, deleted_lines_by_file) from `git diff --unified=0`."""
    added: dict[str, list[tuple[int, str]]] = {}
    deleted: dict[str, list[tuple[int, str]]] = {}
    current_file: str | None = None
    old_line = 0
    new_line = 0
    hunk_re = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current_file = None
        elif line.startswith("+++ "):
            target = line[4:].strip()
            current_file = None if target == "/dev/null" else target.removeprefix("b/")
        elif line.startswith("--- "):
            target = line[4:].strip()
            if current_file is None and target != "/dev/null":
                current_file = target.removeprefix("a/")
        elif line.startswith("@@ ") and current_file is not None:
            m = hunk_re.match(line)
            if m:
                old_line = int(m.group(1))
                new_line = int(m.group(2))
        elif current_file is not None:
            if line.startswith("+") and not line.startswith("+++"):
                added.setdefault(current_file, []).append((new_line, line[1:]))
                new_line += 1
            elif line.startswith("-") and not line.startswith("---"):
                deleted.setdefault(current_file, []).append((old_line, line[1:]))
                old_line += 1

    return added, deleted


def extract_test_names(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for lineno, text in lines:
        for pat in TEST_DEF_PATTERNS:
            m = pat.match(text)
            if m:
                found.append((lineno, m.group(1)))
                break
    return found


def run_diff_guard(repo_root: Path, base_rev: str, cfg: dict) -> list[Finding]:
    findings: list[Finding] = []
    changed = get_changed_files(repo_root, base_rev)
    if not changed:
        return findings

    protected = cfg.get("protected_paths", [])
    todo_ignore = cfg.get("todo_ignore_paths", [])
    max_files = int(cfg.get("max_changed_files", 25))

    for status, path in changed:
        norm_path = path.replace("\\", "/").removeprefix("./")
        is_self_install = status == "A" and norm_path in {
            ".chainguard/ci/agent-guard.yaml",
            ".chainguard/agent-guard.yaml",
            ".chainguard/scripts/agent_guard.py",
        }
        if not is_self_install and matches_any_glob(path, protected):
            findings.append(
                Finding(
                    level="error",
                    file=path,
                    line=1,
                    rule="protected-path",
                    message=(
                        f"Protected path '{path}' was modified ({status}). "
                        "Revert changes to this file unless explicitly approved by a maintainer."
                    ),
                )
            )
        if cfg.get("flag_deleted_tests", True) and status == "D" and is_test_file(path):
            findings.append(
                Finding(
                    level="error",
                    file=path,
                    line=1,
                    rule="deleted-test-file",
                    message=(
                        f"Test file '{path}' was deleted. Restore the test file and fix the "
                        "underlying code instead of removing test coverage."
                    ),
                )
            )

    if len(changed) > max_files:
        findings.append(
            Finding(
                level="warning",
                file=changed[0][1],
                line=1,
                rule="oversized-pr",
                message=(
                    f"Pull request touches {len(changed)} files (threshold: {max_files}). "
                    "Split large agent-generated changes into smaller, reviewable PRs."
                ),
            )
        )

    diff_text = run_git(repo_root, ["diff", "--unified=0", "--no-color", base_rev, "HEAD"])
    added_by_file, deleted_by_file = parse_unified_diff(diff_text)

    if cfg.get("flag_deleted_tests", True):
        for path, del_lines in deleted_by_file.items():
            if not is_test_file(path):
                continue
            # Skip if whole file was deleted (already reported by deleted-test-file).
            if any(st == "D" and p == path for st, p in changed):
                continue
            removed_tests = extract_test_names(del_lines)
            added_tests = extract_test_names(added_by_file.get(path, []))
            if len(removed_tests) > len(added_tests):
                names = ", ".join(name for _, name in removed_tests[:5])
                first_line = added_by_file.get(path, [(1, "")])[0][0]
                findings.append(
                    Finding(
                        level="error",
                        file=path,
                        line=first_line,
                        rule="deleted-test-case",
                        message=(
                            f"Removed {len(removed_tests)} test(s) ({names}) while adding "
                            f"{len(added_tests)}. Restore removed tests instead of deleting failing cases."
                        ),
                    )
                )

    for path, add_lines in added_by_file.items():
        if cfg.get("flag_skipped_tests", True) and is_test_file(path):
            for lineno, text in add_lines:
                for pat, label in SKIP_PATTERNS:
                    if pat.search(text):
                        findings.append(
                            Finding(
                                level="error",
                                file=path,
                                line=lineno,
                                rule="skipped-test",
                                message=(
                                    f"Added {label}. Fix the failing test or code instead of skipping it."
                                ),
                            )
                        )
                        break

        if cfg.get("flag_todos", True) and not matches_any_glob(path, todo_ignore):
            for lineno, text in add_lines:
                for pat, label in LEFTOVER_PATTERNS:
                    m = pat.search(text)
                    if m:
                        detail = label.format(match=m.group(1)) if "{match}" in label else label
                        findings.append(
                            Finding(
                                level="warning",
                                file=path,
                                line=lineno,
                                rule="agent-leftover",
                                message=f"{detail}. Complete the implementation before merging.",
                            )
                        )
                        break

    return findings


def parse_added_pypi_packages(lines: list[tuple[int, str]], filename: str) -> list[tuple[int, str]]:
    pkgs: list[tuple[int, str]] = []
    if filename.endswith(".txt"):
        req_re = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
        for lineno, text in lines:
            stripped = text.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("-"):
                continue
            m = req_re.match(stripped)
            if m:
                pkgs.append((lineno, m.group(1)))
    elif filename.endswith("pyproject.toml"):
        dep_re = re.compile(r"""^\s*['"]([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]+\])?(?:[<>=!~;,\s'"]|$)""")
        for lineno, text in lines:
            m = dep_re.match(text)
            if m:
                pkgs.append((lineno, m.group(1)))
    return pkgs


def parse_added_npm_packages(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    pkgs: list[tuple[int, str]] = []
    pkg_re = re.compile(r"""^\s*"((?:@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*)"\s*:\s*"([^"]+)"\s*,?\s*$""")
    ignored_keys = {"name", "version", "description", "main", "module", "types", "license", "author", "private"}
    for lineno, text in lines:
        m = pkg_re.match(text)
        if not m:
            continue
        name, ver = m.group(1), m.group(2)
        if name in ignored_keys:
            continue
        if any(ch in ver for ch in ("^", "~", ">", "<", "=", "*")) or re.match(r"^\d+\.\d+", ver) or ver == "latest":
            pkgs.append((lineno, name))
    return pkgs


def check_registry_exists(ecosystem: str, name: str, timeout: int) -> tuple[bool | None, str]:
    if ecosystem == "pypi":
        url = f"https://pypi.org/pypi/{name}/json"
    else:
        url = f"https://registry.npmjs.org/{name}"
    req = urllib.request.Request(url, headers={"User-Agent": "agent-guard/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (resp.status == 200, "")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return (False, "HTTP 404 Not Found")
        return (None, f"HTTP {exc.code}")
    except Exception as exc:
        return (None, str(exc))


def run_package_guard(repo_root: Path, base_rev: str, cfg: dict) -> tuple[list[Finding], int]:
    diff_text = run_git(repo_root, ["diff", "--unified=0", "--no-color", base_rev, "HEAD"])
    added_by_file, _ = parse_unified_diff(diff_text)
    timeout = int(cfg.get("package_timeout_seconds", 8))

    candidates: list[tuple[str, int, str, str]] = []
    for path, lines in added_by_file.items():
        base_name = Path(path).name
        if re.match(r"^requirements.*\.txt$", base_name) or base_name == "pyproject.toml":
            for lineno, pkg in parse_added_pypi_packages(lines, base_name):
                candidates.append((path, lineno, "pypi", pkg))
        elif base_name == "package.json":
            for lineno, pkg in parse_added_npm_packages(lines):
                candidates.append((path, lineno, "npm", pkg))

    findings: list[Finding] = []
    for path, lineno, eco, pkg in candidates:
        exists, reason = check_registry_exists(eco, pkg, timeout)
        if exists is False:
            findings.append(
                Finding(
                    level="error",
                    file=path,
                    line=lineno,
                    rule="hallucinated-package",
                    message=(
                        f"Package '{pkg}' was not found on {eco} ({reason}). "
                        "Verify the exact package name or remove the dependency."
                    ),
                )
            )
        elif exists is None:
            findings.append(
                Finding(
                    level="warning",
                    file=path,
                    line=lineno,
                    rule="registry-unreachable",
                    message=f"Could not verify '{pkg}' on {eco} ({reason}).",
                )
            )
    return findings, len(candidates)


def emit_report(title: str, findings: list[Finding], extra_note: str | None = None) -> int:
    ordered = sorted(findings, key=lambda f: (0 if f.level == "error" else 1, f.file, f.line or 0))
    if len(ordered) > MAX_ANNOTATIONS:
        print("All findings:")
        for item in ordered:
            print(f"{item.level} {item.file}:{item.line or 1} [{item.rule}] {item.message}")

    for item in ordered[:MAX_ANNOTATIONS]:
        print(item.to_annotation())

    errors = sum(1 for f in ordered if f.level == "error")
    warnings = sum(1 for f in ordered if f.level == "warning")
    counts: dict[str, int] = {}
    for f in ordered:
        counts[f.rule] = counts.get(f.rule, 0) + 1

    print("::sandbox-summary::")
    if extra_note:
        print(f"### {title}: {extra_note}")
    else:
        print(f"### {title}: {errors} error(s), {warnings} warning(s)")
    for rule, count in sorted(counts.items()):
        print(f"- {count} × `{rule}`")
    if len(ordered) > MAX_ANNOTATIONS:
        print(f"Showing first {MAX_ANNOTATIONS} annotations. Full list printed above in log.")
    print("::end-sandbox-summary::")
    return 1 if errors > 0 else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Guard for Chainguard Checks")
    parser.add_argument("mode", choices=["diff", "packages"], help="Guard check mode")
    parser.add_argument("--base", default=None, help="Base git revision (defaults to CHAINGUARD_BASE_REVISION or HEAD~1)")
    parser.add_argument("--repo", default=".", help="Path to git repository root")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo).resolve()
    cfg = load_config(repo_root)
    base_rev = resolve_base_revision(repo_root, args.base)

    if base_rev is None:
        title = "Agent Diff Guard" if args.mode == "diff" else "Agent Package Guard"
        return emit_report(title, [], extra_note="Skipped (no base revision to diff)")

    if args.mode == "diff":
        findings = run_diff_guard(repo_root, base_rev, cfg)
        return emit_report("Agent Diff Guard", findings)

    findings, checked = run_package_guard(repo_root, base_rev, cfg)
    if checked == 0:
        return emit_report("Agent Package Guard", [], extra_note="Skipped (no new dependencies in PR)")
    return emit_report("Agent Package Guard", findings)


if __name__ == "__main__":
    sys.exit(main())
