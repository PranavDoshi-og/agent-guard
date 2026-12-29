# Agent Guard — Chainguard Check (Track 02: The Rook)

A drop-in, zero-dependency **Chainguard Check** that catches common AI coding-agent mistakes on every pull request before they reach `main` — and emits exact `file`, `line`, and fix instructions so your agent can self-heal.

## Check Names on Pull Requests
- `presubmit / agent-guard / diff-guard` (required by default, **zero network egress**)
- `presubmit / agent-guard / package-guard` (`advisory: true` by default; skips with exit `0` when no dependency manifests change)

## What It Catches
| Check | Rule | Level | What it catches |
|---|---|---|---|
| `diff-guard` | `deleted-test-file` | `error` | Deleting a test file instead of fixing a failing test |
| `diff-guard` | `deleted-test-case` | `error` | Removing test functions (`def test_…`, `it(`, `test(`, `func Test…`) without replacing them |
| `diff-guard` | `skipped-test` | `error` | Adding `@pytest.mark.skip`, `@unittest.skip`, `pytest.skip(`, `it.skip(`, `xit(`, `t.Skip(` |
| `diff-guard` | `protected-path` | `error` | Modifying sensitive files (`.chainguard/**`, `.github/workflows/**`, `CODEOWNERS`, `**/auth/**`, `**/payments/**`) |
| `diff-guard` | `agent-leftover` | `warning` | Adding `TODO`/`FIXME`/`XXX`/`HACK` comments or `NotImplementedError` / `todo!()` stubs in source files |
| `diff-guard` | `oversized-pr` | `warning` | Touching more than `max_changed_files` (default `25`) in a single PR |
| `package-guard` | `hallucinated-package` | `error` | Adding a dependency to `requirements*.txt`, `pyproject.toml`, or `package.json` that returns HTTP 404 on PyPI or npm |

## Add to Any Repository (30 seconds)
1. Copy `.chainguard/` into your repository root:
   ```bash
   cp -r .chainguard /path/to/your-repo/
   ```
   *(If your repo uses a single `.chainguard/ci.yaml` instead of `.chainguard/ci/*.yaml`, copy `.chainguard/ci/agent-guard.yaml` to `.chainguard/agent-guard.yaml` alongside `.chainguard/scripts/agent_guard.py`.)*
2. Optionally copy `.agentguard.json` to customize `protected_paths`, `max_changed_files`, or `todo_ignore_paths`.
3. Validate with `chainctl`:
   ```bash
   chainctl checks validate .
   ```

## Network Egress
- **`diff-guard`**: No network access required (`network.egress` omitted).
- **`package-guard`**: Allows only `pypi.org` (PyPI JSON API) and `registry.npmjs.org` (npm registry) to verify newly added package names exist.

## Configuration (`.agentguard.json`)
```json
{
  "max_changed_files": 25,
  "protected_paths": [
    ".chainguard/**",
    ".github/workflows/**",
    "CODEOWNERS",
    "**/auth/**",
    "**/payments/**"
  ],
  "todo_ignore_paths": [
    "**/*.md",
    "tests/**",
    "test/**",
    "**/__tests__/**"
  ],
  "flag_todos": true,
  "flag_deleted_tests": true,
  "flag_skipped_tests": true,
  "package_timeout_seconds": 8
}
```

## Run Locally & Test
Run the full unit and git-integration test suite (uses Python 3 stdlib only, zero `pip install`):
```bash
python -m unittest discover -s tests -v
```

Run directly against any git repo:
```bash
python .chainguard/scripts/agent_guard.py diff --base HEAD~1
python .chainguard/scripts/agent_guard.py packages --base HEAD~1
```

## Demo / "Best Save" PR Flow
1. Create a branch, delete a test function or add `@pytest.mark.skip` + a fake package in `requirements.txt`, and open a PR.
2. `presubmit / agent-guard / diff-guard` fails with exact file/line annotations telling the agent what to restore.
3. Restore the test (or fix the underlying bug) and push again — all checks pass.

## License
MIT
