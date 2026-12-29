# Contributing to `pre-merge-gate`

Thank you for your interest in contributing to `pre-merge-gate`!

## Development Setup

`pre-merge-gate` requires Python 3.10+ and uses only the Python standard library.

```bash
git clone https://github.com/meltoniallc/pre-merge-gate.git
cd pre-merge-gate
python3 -m pip install -e .
```

You can also invoke the CLI directly from the source tree:

```bash
PYTHONPATH=src python3 -m pre_merge_gate --help
```

## Running Tests & Linting

Run the full unit test suite, bytecode compilation check, and Ruff lint checks before opening a pull request:

```bash
python3 -B -m compileall -q src tests
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
ruff check src tests
```

## Zero-Dependency Stdlib-Only Invariant

`pre-merge-gate` strictly enforces **zero runtime dependencies** (`dependencies = []` in `pyproject.toml`). All code under `src/pre_merge_gate/` and tests under `tests/` must use only the Python 3.10+ standard library and remain cross-OS compatible (Linux, macOS, Windows).

## Design & Safety Invariants

Contributions must preserve:

- **Read-only execution:** No mutating GitHub API calls or local file writes during gate evaluation.
- **Fail-closed defaults:** Ambiguous, stale, runner-less, 0-step, dirty-worktree, or symlinked inputs must fail closed (exit `1` or `2`, never `0`).
- **Fine-grained PAT compatibility:** Rely only on REST endpoints supported by `gh api` with read-only fine-grained tokens.

## Pull Request Checklist

- [ ] All unit tests pass (`PYTHONPATH=src python3 -B -m unittest discover -s tests -v`).
- [ ] `ruff check src tests` reports zero errors.
- [ ] Zero third-party runtime dependencies added.
- [ ] Behavioral changes and bug fixes include focused unit tests in `tests/`.
- [ ] Documentation (`README.md`, `CHANGELOG.md`) is updated as needed.
- [ ] No secrets, tokens, or machine-specific local paths are included.
