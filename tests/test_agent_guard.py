"""Unit and git-integration tests for Agent Guard."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / ".chainguard" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import agent_guard  # noqa: E402


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def init_sample_repo(root: Path) -> None:
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Test Bot")
    git(root, "config", "user.email", "bot@example.com")
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "tests" / "test_app.py").write_text(
        "def test_add():\n    assert 1 + 1 == 2\n\ndef test_sub():\n    assert 2 - 1 == 1\n",
        encoding="utf-8",
    )
    git(root, "add", ".")
    git(root, "commit", "-m", "initial commit")


class TestAgentGuard(unittest.TestCase):
    def test_single_commit_skips_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = agent_guard.main(["diff", "--repo", str(repo)])
            self.assertEqual(rc, 0)
            self.assertIn("Skipped (no base revision to diff)", buf.getvalue())

    def test_clean_pr_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (root_app := repo / "src" / "app.py").write_text(
                "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n",
                encoding="utf-8",
            )
            self.assertTrue(root_app.exists())
            git(repo, "add", ".")
            git(repo, "commit", "-m", "add mul")
            rc = agent_guard.main(["diff", "--repo", str(repo), "--base", "HEAD~1"])
            self.assertEqual(rc, 0)

    def test_deleted_test_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "tests" / "test_app.py").unlink()
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "delete test file")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            rules = [f.rule for f in findings]
            self.assertIn("deleted-test-file", rules)
            self.assertNotIn("deleted-test-case", rules)

    def test_deleted_test_case_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "tests" / "test_app.py").write_text(
                "def test_add():\n    assert 1 + 1 == 2\n",
                encoding="utf-8",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "remove failing test")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertTrue(any(f.rule == "deleted-test-case" and f.level == "error" for f in findings))

    def test_renamed_test_case_does_not_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "tests" / "test_app.py").write_text(
                "def test_addition():\n    assert 1 + 1 == 2\n\ndef test_sub():\n    assert 2 - 1 == 1\n",
                encoding="utf-8",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "rename test_add to test_addition")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertFalse(any(f.rule == "deleted-test-case" for f in findings))

    def test_skipped_test_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "tests" / "test_app.py").write_text(
                "import pytest\n\n@pytest.mark.skip(reason='flaky')\ndef test_add():\n    assert 1 + 1 == 2\n\ndef test_sub():\n    assert 2 - 1 == 1\n",
                encoding="utf-8",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "skip test")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertTrue(any(f.rule == "skipped-test" and f.level == "error" for f in findings))

    def test_protected_path_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "src" / "auth").mkdir(parents=True)
            (repo / "src" / "auth" / "login.py").write_text("def login(): return True\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "touch auth")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertTrue(any(f.rule == "protected-path" and f.level == "error" for f in findings))

    def test_initial_agent_guard_install_does_not_fail_protected_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / ".chainguard" / "ci").mkdir(parents=True)
            (repo / ".chainguard" / "scripts").mkdir(parents=True)
            (repo / ".chainguard" / "ci" / "agent-guard.yaml").write_text("version: 1\n", encoding="utf-8")
            (repo / ".chainguard" / "scripts" / "agent_guard.py").write_text("print('ok')\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "install agent-guard")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertFalse(any(f.rule == "protected-path" for f in findings))

    def test_agent_leftover_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "src" / "app.py").write_text(
                "def add(a, b):\n    # TODO: handle floats\n    return a + b\n",
                encoding="utf-8",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "add todo")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertTrue(any(f.rule == "agent-leftover" and f.level == "warning" for f in findings))

    def test_oversized_pr_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            cfg = dict(agent_guard.DEFAULT_CONFIG)
            cfg["max_changed_files"] = 2
            for i in range(3):
                (repo / "src" / f"f{i}.py").write_text(f"x = {i}\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "many files")
            findings = agent_guard.run_diff_guard(repo, "HEAD~1", cfg)
            self.assertTrue(any(f.rule == "oversized-pr" and f.level == "warning" for f in findings))

    def test_package_guard_detects_hallucinated_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_sample_repo(repo)
            (repo / "requirements.txt").write_text("requests==2.32.0\nnot-a-real-pkg-xyz==1.0.0\n", encoding="utf-8")
            (repo / "package.json").write_text(
                '{\n  "dependencies": {\n    "react": "^19.0.0",\n    "fake-ai-sdk-999": "^1.0.0"\n  }\n}\n',
                encoding="utf-8",
            )
            git(repo, "add", "-A")
            git(repo, "commit", "-m", "add dependencies")

            def fake_lookup(eco: str, name: str, timeout: int) -> tuple[bool | None, str]:
                if name in {"requests", "react"}:
                    return (True, "")
                return (False, "HTTP 404 Not Found")

            with mock.patch.object(agent_guard, "check_registry_exists", side_effect=fake_lookup):
                findings, checked = agent_guard.run_package_guard(repo, "HEAD~1", dict(agent_guard.DEFAULT_CONFIG))
            self.assertEqual(checked, 4)
            bad = [f for f in findings if f.rule == "hallucinated-package"]
            self.assertEqual(len(bad), 2)


if __name__ == "__main__":
    unittest.main()
