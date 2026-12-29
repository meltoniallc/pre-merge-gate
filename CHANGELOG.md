# Changelog

All notable changes to `pre-merge-gate` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-29

Initial public MIT release of `pre-merge-gate`.

### Added

- **Strictly read-only pre-merge gate (`pre-merge-gate` / `pre_merge_gate`)**:
  - Single-line `PASS` / `FAIL` verification with deterministic exit codes (`0` = pass, `1` = gate failure, `2` = usage/validation/API error); never merges, approves, re-runs workflows, or mutates local or remote state.
- **Exact commit & Git tree SHA verification**:
  - Enforces `--expect-head` (`7–40` hex prefix) to fail closed on post-review force-pushes, with optional `--expect-tree` and `--verify-tree` Git `tree_sha` binding.
  - Verifies PR open/unmerged state, target `--base`, non-draft status (unless `--allow-draft`), mergeability, and base-branch drift (`--require-up-to-date`).
- **Fine-grained PAT compatible GitHub Actions & status checks**:
  - Queries GitHub Actions runs/jobs, commits, and commit-status REST endpoints via `gh api` (avoiding the Checks API).
  - Requires real runner execution with `> 0` steps on head and base workflows (failing closed on runner-less or 0-step jobs) and checks non-ignored commit-status contexts.
- **Commit/tree-SHA verified local CI receipts (`--local-ci`)**:
  - Validates exact-SHA clean-worktree receipts (`pre_merge_gate.local_ci.v1`, `pre_merge_gate.local_ci_job.v1`, and `pre_merge_gate.local_verify.v1`) outside the repository, rejecting symlinks, path traversal, dirty runs, skipped tests, and missing sub-jobs.
- **Zero runtime dependencies**: Pure Python 3.10+ standard library implementation (`dependencies = []`).
- **Cross-OS verification**: 37 unit tests passing across Ubuntu, macOS, and Windows (Python 3.10 and 3.12).

[0.1.0]: https://github.com/meltoniallc/pre-merge-gate/releases/tag/v0.1.0
