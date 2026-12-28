# pre-merge-gate

[![CI](https://github.com/meltoniallc/pre-merge-gate/actions/workflows/ci.yml/badge.svg)](https://github.com/meltoniallc/pre-merge-gate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)

**Zero-dependency Python 3.10+ pre-merge gate: commit/tree-SHA verified local CI receipts and read-only branch-protection checks for GitHub repositories.**

`pre-merge-gate` is strictly **read-only** — it never merges, approves, re-runs workflows, or mutates files. It prints a single `PASS` or `FAIL` line and exits `0` only when every merge safety invariant holds.

## Why This Exists

1. **GitHub Free private repos lack server-side branch protection** — teams and AI coding agents still need a deterministic gate before merging.
2. **Stale or hollow CI passes slip through naive checks** — a workflow run can report `conclusion=success` with zero executed steps, skipped-only jobs, or an outdated commit after a force-push.
3. **Local verification needs cryptographic commit & tree binding** — when hosted Actions are unavailable or local Docker/integration suites govern merges, receipts must bind to the exact 40-character commit SHA (and optionally Git `tree_sha`) from a clean worktree, failing closed on dirty runs, skipped tests, missing sub-jobs, or symlinked receipt files.
4. **Fine-grained PAT compatibility** — queries GitHub Actions runs/jobs, commits, and commit-status REST endpoints via `gh api` (never the Checks API, which fine-grained PATs cannot read).

## What It Verifies

| Check | Behavior |
| --- | --- |
| **Exact Head Commit** | PR head SHA must match `--expect-head` (7–40 hex prefix) so a force-push after review always fails closed. |
| **Optional Tree SHA Binding** | `--expect-tree` verifies the head commit's Git tree SHA; `--verify-tree` with `--local-ci` requires both head and base receipts to carry matching 40-char `tree_sha` values. |
| **PR Readiness & Mergeability** | PR must be `open`, unmerged, targeting `--base`, non-draft (unless `--allow-draft`), and GitHub-mergeable (not `None` or `dirty`). |
| **Base-Branch Drift** | Fails if behind base with conflicts, or behind base at all when `--require-up-to-date` is set. |
| **Real Runner Execution** | Every gate-relevant Actions workflow run on both head and base must conclude `success` with at least one real job that ran on a runner with `> 0` steps (runner-less or 0-step jobs fail closed). |
| **Commit Statuses** | Every non-ignored commit-status context on head and base must be `success` (opt-out specific prefixes via `--ignore-status-context`). |
| **Local CI Receipts (`--local-ci`)** | Replaces hosted Actions checks with exact-SHA local receipts (`pre_merge_gate.local_ci.v1` or `pre_merge_gate.local_verify.v1`) plus any required `<job>-receipt.json` files, rejecting symlinks and path traversal. |

## Installation

```bash
git clone https://github.com/meltoniallc/pre-merge-gate.git
cd pre-merge-gate
python3 -m pip install -e .
```

Or run directly from the source tree with zero install step:

```bash
PYTHONPATH=src python3 -m pre_merge_gate --help
```

Requires Python 3.10+ (stdlib only) and an authenticated [`gh`](https://cli.github.com/) CLI when querying live GitHub endpoints.

## Quickstart

### 1. Gate a PR against hosted GitHub Actions

```bash
pre-merge-gate \
  --repo owner/repo \
  --pr 42 \
  --expect-head "$(git rev-parse HEAD)"
```

Require the PR branch to be fully up-to-date with `main` and match an exact tree SHA:

```bash
pre-merge-gate \
  --repo owner/repo \
  --pr 42 \
  --expect-head "$(git rev-parse HEAD)" \
  --expect-tree "$(git rev-parse 'HEAD^{tree}')" \
  --require-up-to-date
```

### 2. Gate a PR against local CI receipts (`--local-ci`)

When local test suites produce commit-bound receipts outside the Git repository (default `~/.local/state/<repo>/local-ci/` or override with `--local-ci-receipts` / `PRE_MERGE_GATE_STATE_DIR`):

```bash
pre-merge-gate \
  --repo owner/repo \
  --pr 42 \
  --expect-head "$(git rev-parse HEAD)" \
  --local-ci \
  --verify-tree \
  --local-ci-job postgres \
  --local-ci-job container
```

## Local Receipt Schemas

`pre-merge-gate` reads (never writes) three fail-closed JSON receipt formats:

### Primary suite receipt (`<receipts>/<40-char-sha>/receipt.json`)

```json
{
  "schema": "pre_merge_gate.local_ci.v1",
  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "tree_sha": "1111111111111111111111111111111111111111",
  "status": "passed",
  "full": true,
  "skip_tests": false,
  "worktree_clean": true
}
```

### Extra job receipt (`<receipts>/<40-char-sha>/<job>-receipt.json`)

```json
{
  "schema": "pre_merge_gate.local_ci_job.v1",
  "job": "postgres",
  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "tree_sha": "1111111111111111111111111111111111111111",
  "status": "passed",
  "worktree_clean": true
}
```

### Single-file verification receipt (`<receipts>/<40-char-sha>.json`)

```json
{
  "schema": "pre_merge_gate.local_verify.v1",
  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "tree_sha": "1111111111111111111111111111111111111111",
  "result": "PASS",
  "steps": [
    { "name": "unit-tests", "passed": true },
    { "name": "lint", "passed": true }
  ]
}
```

## CLI Reference

| Flag | Description |
| --- | --- |
| `--repo OWNER/NAME` | Required GitHub repository slug. |
| `--pr NUMBER` | Required pull request number. |
| `--expect-head SHA` | Required commit SHA prefix (`7–40` hex chars) reviewed for merge. |
| `--expect-tree SHA` | Optional Git tree SHA prefix (`7–40` hex chars) that head commit (and local receipt) must match. |
| `--base BRANCH` | Expected base branch (default: `main`). |
| `--allow-draft` | Permit draft pull requests. |
| `--require-up-to-date` | Fail if PR is behind base by any commits. |
| `--event EVENT` | Repeatable head workflow trigger event (default: `push`, `pull_request`, `pull_request_target`). |
| `--base-event EVENT` | Repeatable base-branch workflow trigger event (default: `push`). |
| `--ignore-status-context PREFIX` | Repeatable commit-status context prefix to ignore. |
| `--local-ci` | Gate head and base commits on local CI receipts instead of hosted Actions runs. |
| `--verify-tree` | With `--local-ci`, require head and base receipts to carry a `tree_sha` matching GitHub's commit tree SHA. |
| `--local-ci-receipts PATH` | Explicit receipt directory (default: `~/.local/state/<repo>/local-ci` and `local-verify`). |
| `--local-ci-job JOB` | Repeatable extra `<job>-receipt.json` requirement (`none` for no extra jobs). |

**Exit codes:** `0` = `PASS`, `1` = `FAIL` (gate condition unmet), `2` = usage, validation, or GitHub API error.

## Using in GitHub Actions

```yaml
- name: Verify pre-merge gate
  env:
    GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
  run: |
    python -m pip install git+https://github.com/meltoniallc/pre-merge-gate.git
    pre-merge-gate \
      --repo "${{ github.repository }}" \
      --pr "${{ github.event.pull_request.number }}" \
      --expect-head "${{ github.event.pull_request.head.sha }}" \
      --require-up-to-date
```

## Development & Testing

```bash
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
ruff check src tests
```

## Related Meltonia Open Source & Open Data

Built by [Meltonia](https://www.meltonia.com):

- [`meltoniallc/echo-dag`](https://github.com/meltoniallc/echo-dag) — Zero-dependency Python 3.10+ 4-layer Merkle DAG, static prompt-injection quarantine, and submodular skill fusion for AI coding agents.
- [`meltoniallc/spurs-open-data`](https://github.com/meltoniallc/spurs-open-data) — CC-BY-4.0 San Antonio Spurs basketball card open dataset, Ghost Index dossiers, OpenAPI 3.1 spec, and RSS/JSON feeds.

## License

MIT License — Copyright (c) 2026 Meltonia LLC. See [LICENSE](LICENSE).
