# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.1.x` | Yes |

## Reporting a Vulnerability

Please report security vulnerabilities privately through [GitHub Security Advisories](https://github.com/meltoniallc/pre-merge-gate/security/advisories/new).

**Do not open public GitHub issues for suspected security vulnerabilities.**

When submitting a report, please include:

- The affected `pre-merge-gate` version or commit SHA and Python/OS environment.
- Minimal reproduction steps or fixture payloads demonstrating the bypass or issue.
- The security property affected (for example: false-positive `PASS` on hollow/stale CI, commit/tree SHA mismatch bypass, symlink or path-traversal acceptance in local receipts, or unintended write side effect).

We aim to acknowledge new advisories promptly, reproduce with a regression test, and ship a fix before public disclosure.

## Fail-Closed Security Model

`pre-merge-gate` is built around strict read-only and fail-closed verification invariants:

- **Strictly read-only:** Never merges pull requests, submits approvals, re-runs workflows, or writes/modifies local receipt files.
- **Cryptographic commit & tree binding:** Always verifies exact head commit SHA prefixes (`--expect-head`) and supports exact Git `tree_sha` binding (`--expect-tree`, `--verify-tree`) so force-pushes or content drift fail closed.
- **Real CI execution checks:** Rejects runner-less, skipped-only, or 0-step Actions jobs as well as dirty-worktree or skipped-test local CI receipts.
- **Safe local receipt reads:** Rejects symlinked receipt files and path traversal outside the configured receipt root.
- **Least-privilege GitHub access:** Reads only GitHub REST endpoints via `gh api` compatible with read-only fine-grained PATs and never prints token material.
