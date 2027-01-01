#!/usr/bin/env python3
"""Pre-merge gate: a read-only branch-protection verifier for GitHub repos.

Read-only. It never merges, approves, re-runs, or writes anything. It prints one
``PASS``/``FAIL`` line and exits 0 only when every condition holds:

* the PR head equals ``--expect-head`` (full SHA, or a prefix of 7+ hex chars);
* if ``--expect-tree`` is supplied, the head commit's Git tree SHA matches that
  prefix (and any local receipt must bind to the exact full tree SHA);
* the PR is open, targets the base branch, is not draft (unless
  ``--allow-draft``), and GitHub reports it mergeable (not ``dirty``);
* every gate-relevant Actions run for the head SHA concluded ``success``, and
  each such run had at least one job that really ran on a runner with steps
  (jobs with no runner or 0 steps are FAIL, never pass);
* commit statuses for the head SHA are all ``success`` (contexts can be ignored
  explicitly with ``--ignore-status-context``);
* the latest base-branch commit passes the same Actions and status checks;
* the PR is not behind base in a conflicting way (``--require-up-to-date``
  additionally fails any PR that is behind at all).

With ``--local-ci`` (for repos where hosted Actions do not run or where local
verification gates merges) the Actions checks for the head and base commits are
replaced by local CI receipts for those exact commits:

* either a ``pre_merge_gate.local_ci.v1`` ``receipt.json`` under
  ``<receipts>/<sha>/`` (full, clean-worktree, ``passed`` run with tests) plus
  any required ``<job>-receipt.json`` files named by ``--local-ci-job``, or
* a ``pre_merge_gate.local_verify.v1`` receipt at ``<receipts>/<sha>.json``
  where ``result`` is ``PASS`` and every recorded step passed.

Pass ``--verify-tree`` with ``--local-ci`` to require both head and base local
receipts to carry a ``tree_sha`` matching GitHub's exact 40-character Git tree
SHA for each commit.

Uses the GitHub Actions runs/jobs, commit, and commit-status REST endpoints
through the existing ``gh`` CLI auth, never the Checks API (fine-grained PATs
cannot read check runs). Pure Python 3.10+ standard library; zero dependencies.

Exit codes: 0 PASS, 1 FAIL, 2 usage or GitHub API error.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import stat
import subprocess  # nosec B404
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

Api = Callable[[str], Any]

DEFAULT_EVENTS = ("push", "pull_request", "pull_request_target")
LOCAL_CI_SCHEMA = "pre_merge_gate.local_ci.v1"
LOCAL_CI_JOB_SCHEMA = "pre_merge_gate.local_ci_job.v1"
LOCAL_VERIFY_SCHEMA = "pre_merge_gate.local_verify.v1"
MAX_RECEIPT_BYTES = 2 * 1024 * 1024
MAX_API_WORKERS = 8

SHA_PREFIX = re.compile(r"^[0-9a-f]{7,40}$")
_SYNTHETIC_CHECK_URL = re.compile(r"/runs/\d+$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_JOB_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

STATE_ROOT = Path(
    os.environ.get("PRE_MERGE_GATE_STATE_DIR")
    or os.environ.get("XDG_STATE_HOME")
    or Path.home() / ".local" / "state"
)


class GateError(Exception):
    """GitHub could not be read or input was invalid; the gate cannot decide."""


def _validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        raise GateError(f"invalid --repo slug: {repo!r}")
    owner, name = repo.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise GateError(f"invalid --repo slug: {repo!r}")
    return repo


def _repo_name(repo: str) -> str:
    return repo.rsplit("/", 1)[-1].strip()


def default_receipts_dirs(repo: str) -> list[Path]:
    """Ordered default local receipt folders for ``owner/name``."""
    _validate_repo(repo)
    name = _repo_name(repo)
    return [
        STATE_ROOT / name / "local-ci",
        STATE_ROOT / name / "local-verify",
    ]


def default_receipts_dir(repo: str) -> Path:
    """Resolve the primary default local CI receipt directory for ``owner/name``."""
    dirs = default_receipts_dirs(repo)
    for folder in dirs:
        if folder.is_dir():
            return folder
    return dirs[0]


def _normalize_local_jobs(raw_jobs: list[str] | None) -> list[str]:
    if not raw_jobs:
        return []
    jobs: list[str] = []
    for item in raw_jobs:
        cleaned = item.strip()
        if not cleaned or cleaned.lower() == "none":
            continue
        if not _JOB_RE.fullmatch(cleaned) or cleaned in {".", ".."}:
            raise GateError(f"invalid --local-ci-job name: {cleaned!r}")
        if cleaned not in jobs:
            jobs.append(cleaned)
    return jobs


def gh_api(path: str) -> Any:
    """GET ``path`` with ``gh api``; paginated endpoints are slurped to a list."""
    if (
        not isinstance(path, str)
        or not path.startswith("repos/")
        or path.startswith("-")
        or any(ch in path for ch in ("\r", "\n", "\x00"))
    ):
        raise GateError(f"invalid GitHub API path: {path!r}")
    path_parts = urllib.parse.urlsplit(path).path.split("/")
    if any(part in {".", ".."} for part in path_parts):
        raise GateError(f"invalid GitHub API path: {path!r}")
    argv = ["gh", "api", "-H", "Accept: application/vnd.github+json"]
    paginate = "per_page=" in path
    if paginate:
        argv += ["--paginate", "--slurp"]
    argv += ["--", path]
    try:
        proc = subprocess.run(  # nosec B603
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GateError(f"gh api {path} could not run: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise GateError(f"gh api {path} failed: {detail[-1] if detail else 'error'}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GateError(f"gh api {path} returned invalid JSON: {exc}") from exc


def _pages(data: Any, key: str) -> list[dict[str, Any]]:
    pages = data if isinstance(data, list) else [data]
    items: list[dict[str, Any]] = []
    for page in pages:
        if isinstance(page, dict):
            items.extend(page.get(key) or [])
        elif isinstance(page, list):
            items.extend(page)
    return items


def _short(sha: str) -> str:
    return sha[:8]


def _is_synthetic_check_run(job: dict[str, Any]) -> bool:
    """Return True for a passing third-party Check Run surfaced in workflow jobs."""
    html_url = str(job.get("html_url") or "")
    return (
        job.get("conclusion") == "success"
        and not job.get("runner_name")
        and not job.get("runner_id")
        and not job.get("runner_group_id")
        and not (job.get("steps") or [])
        and not (job.get("labels") or [])
        and "/actions/runs/" not in html_url
        and bool(_SYNTHETIC_CHECK_URL.search(html_url))
    )


def check_job_reality(api: Api, repo: str, run: dict[str, Any]) -> list[str]:
    """A ``success`` run must contain real work: no runner-less or step-less jobs."""
    label = f"{run.get('name')}#{run.get('id')}"
    jobs = _pages(
        api(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100"), "jobs"
    )
    problems: list[str] = []
    ran = 0
    for job in jobs:
        conclusion = job.get("conclusion")
        if conclusion == "skipped":
            continue
        if conclusion != "success":
            problems.append(f"{label} job '{job.get('name')}' {conclusion}")
            continue
        if _is_synthetic_check_run(job):
            continue
        has_runner = bool(job.get("runner_name"))
        steps = len(job.get("steps") or [])
        if not has_runner or steps == 0:
            problems.append(f"{label} job '{job.get('name')}' had no runner or 0 steps")
        else:
            ran += 1
    if not problems and ran == 0:
        problems.append(f"{label} has no job that ran on a runner")
    return problems


def _check_skipped_run(api: Api, repo: str, run: dict[str, Any]) -> list[str]:
    """Verify a skipped workflow run only skipped its jobs (no failures or empties)."""
    label = f"{run.get('name')}#{run.get('id')} ({run.get('event')})"
    jobs = _pages(
        api(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100"), "jobs"
    )
    if not jobs:
        return [f"{label} skipped with no jobs"]
    return [
        f"{label} job '{job.get('name')}' {job.get('conclusion')}"
        for job in jobs
        if job.get("conclusion") != "skipped"
    ]


def check_actions(
    api: Api, repo: str, sha: str, events: Iterable[str]
) -> tuple[list[str], int]:
    """Return (problems, gate_relevant_run_count) for Actions runs on ``sha``."""
    wanted = set(events)
    runs = _pages(
        api(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100"), "workflow_runs"
    )
    latest: dict[tuple[Any, str], dict[str, Any]] = {}
    for run in runs:
        if run.get("head_sha") != sha or run.get("event") not in wanted:
            continue
        key = (run.get("workflow_id"), run.get("event"))
        current = latest.get(key)
        if current is None or (run.get("run_number") or 0) > (
            current.get("run_number") or 0
        ):
            latest[key] = run
    if not latest:
        return [f"no gate-relevant workflow runs for {_short(sha)}"], 0

    sorted_runs = sorted(
        latest.values(),
        key=lambda r: (str(r.get("name")), str(r.get("event")), int(r.get("id") or 0)),
    )
    job_checks: list[tuple[int, str, dict[str, Any]]] = []
    per_run_problems: dict[int, list[str]] = {}
    for idx, run in enumerate(sorted_runs):
        label = f"{run.get('name')}#{run.get('id')} ({run.get('event')})"
        if run.get("status") != "completed":
            per_run_problems[idx] = [f"{label} still {run.get('status')}"]
        elif run.get("conclusion") == "skipped" and run.get("event") == "push":
            job_checks.append((idx, "skipped", run))
        elif run.get("conclusion") != "success":
            per_run_problems[idx] = [f"{label} concluded {run.get('conclusion')}"]
        else:
            job_checks.append((idx, "success", run))

    def _run_job_check(kind: str, run: dict[str, Any]) -> list[str]:
        if kind == "skipped":
            return _check_skipped_run(api, repo, run)
        return check_job_reality(api, repo, run)

    if len(job_checks) > 1:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(len(job_checks), MAX_API_WORKERS)
        ) as pool:
            futures = [
                (idx, pool.submit(_run_job_check, kind, run))
                for idx, kind, run in job_checks
            ]
            for idx, fut in futures:
                per_run_problems[idx] = fut.result()
    else:
        for idx, kind, run in job_checks:
            per_run_problems[idx] = _run_job_check(kind, run)

    problems: list[str] = []
    passed_runs = 0
    success_indices = {idx for idx, kind, _ in job_checks if kind == "success"}
    for idx in range(len(sorted_runs)):
        run_problems = per_run_problems[idx]
        problems.extend(run_problems)
        if idx in success_indices and not run_problems:
            passed_runs += 1
    if not problems and passed_runs == 0:
        problems.append(
            f"all gate-relevant workflow runs for {_short(sha)} were skipped"
        )
    return problems, passed_runs


def _normalize_temp_prefix(path: Path) -> Path:
    """Resolve only the OS tempdir prefix (e.g. macOS /var -> /private/var) without following target symlinks."""
    raw = Path(os.path.abspath(os.fspath(path)))
    try:
        raw_tmp = Path(os.path.abspath(tempfile.gettempdir()))
        if raw.is_relative_to(raw_tmp):
            return raw_tmp.resolve() / raw.relative_to(raw_tmp)
    except OSError:
        pass
    return raw


def _has_symlink_component(path: Path) -> bool:
    """Return True if ``path`` or any existing ancestor is a symlink or Windows reparse point."""
    norm = _normalize_temp_prefix(path)
    for part in [*reversed(norm.parents), norm]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & 0x400
        ):
            return True
    return False


def _is_safe_receipt_path(path: Path, root: Path) -> bool:
    if _has_symlink_component(root) or _has_symlink_component(path):
        return False
    norm_root = _normalize_temp_prefix(root)
    norm_path = _normalize_temp_prefix(path)
    try:
        norm_path.relative_to(norm_root)
    except ValueError:
        return False
    try:
        resolved_root = norm_root.resolve()
        resolved_path = norm_path.resolve()
    except OSError:
        return False
    return resolved_path.is_relative_to(resolved_root)


def _read_json(path: Path, *, root: Path | None = None) -> dict[str, Any] | None:
    if root is not None:
        if not _is_safe_receipt_path(path, root):
            return None
    elif _has_symlink_component(path):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if getattr(st, "st_file_attributes", 0) & 0x400:
            return None
        if st.st_size > MAX_RECEIPT_BYTES:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_RECEIPT_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_RECEIPT_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _check_tree_sha_field(
    receipt: dict[str, Any],
    *,
    label: str,
    expected_tree_sha: str | None,
) -> tuple[list[str], str | None]:
    """Validate optional/required ``tree_sha`` binding on a receipt."""
    problems: list[str] = []
    raw_tree = receipt.get("tree_sha")
    recorded_tree: str | None = None
    if "tree_sha" in receipt and raw_tree is not None:
        if not isinstance(raw_tree, str) or not _SHA40_RE.fullmatch(raw_tree):
            problems.append(f"{label} has invalid tree_sha={raw_tree!r}")
        else:
            recorded_tree = raw_tree
    if expected_tree_sha is not None:
        if recorded_tree != expected_tree_sha:
            got = _short(recorded_tree) if recorded_tree else repr(raw_tree)
            problems.append(
                f"{label} tree_sha={got}, needs {_short(expected_tree_sha)}"
            )
    return problems, recorded_tree


def _check_verify_receipt(
    receipt: dict[str, Any],
    sha: str,
    *,
    expected_tree_sha: str | None = None,
) -> tuple[list[str], str | None]:
    problems: list[str] = []
    expected = {
        "schema": LOCAL_VERIFY_SCHEMA,
        "commit": sha,
        "result": "PASS",
    }
    for key, value in expected.items():
        if receipt.get(key) != value:
            problems.append(
                f"local verify receipt {key}={receipt.get(key)!r}, needs {value!r}"
            )
    steps = receipt.get("steps")
    if not isinstance(steps, list) or not steps:
        problems.append("local verify receipt has no recorded steps")
    else:
        failed = [
            (str(step.get("name") or "unnamed") if isinstance(step, dict) else "malformed step")
            for step in steps
            if not isinstance(step, dict) or step.get("passed") is not True
        ]
        if failed:
            problems.append(
                "local verify receipt had failed step(s): " + ", ".join(failed)
            )
    tree_problems, recorded_tree = _check_tree_sha_field(
        receipt,
        label="local verify receipt",
        expected_tree_sha=expected_tree_sha,
    )
    problems.extend(tree_problems)
    return problems, recorded_tree


def check_local_receipts(
    root: Path,
    sha: str,
    jobs: Iterable[str],
    *,
    expected_tree_sha: str | None = None,
) -> tuple[list[str], int]:
    """Return (problems, receipts_checked) for local CI receipts of exactly ``sha``."""
    if not isinstance(sha, str) or not _SHA40_RE.fullmatch(sha):
        raise GateError(f"invalid commit SHA for local receipt check: {sha!r}")
    if expected_tree_sha is not None and (
        not isinstance(expected_tree_sha, str)
        or not _SHA40_RE.fullmatch(expected_tree_sha)
    ):
        raise GateError(
            f"invalid tree SHA for local receipt check: {expected_tree_sha!r}"
        )
    if _has_symlink_component(root):
        return [f"unsafe symlinked receipts root {root}"], 0
    folder = root / sha
    gate_receipt = _read_json(folder / "receipt.json", root=root)
    problems: list[str] = []
    primary_tree_sha: str | None = expected_tree_sha
    if gate_receipt is not None:
        expected = {
            "schema": LOCAL_CI_SCHEMA,
            "commit": sha,
            "status": "passed",
            "full": True,
            "skip_tests": False,
            "worktree_clean": True,
        }
        for key, value in expected.items():
            got = gate_receipt.get(key)
            if isinstance(value, bool):
                matches = type(got) is bool and got is value
            else:
                matches = got == value
            if not matches:
                problems.append(
                    f"local receipt {key}={got!r}, needs {value!r}"
                )
        tree_problems, recorded_tree = _check_tree_sha_field(
            gate_receipt,
            label="local receipt",
            expected_tree_sha=expected_tree_sha,
        )
        problems.extend(tree_problems)
        if primary_tree_sha is None and recorded_tree is not None:
            primary_tree_sha = recorded_tree
    else:
        verify_receipt = _read_json(root / f"{sha}.json", root=root)
        if verify_receipt is None:
            return [f"no local CI receipt for {_short(sha)} in {folder}"], 0
        verify_problems, recorded_tree = _check_verify_receipt(
            verify_receipt, sha, expected_tree_sha=expected_tree_sha
        )
        problems.extend(verify_problems)
        if primary_tree_sha is None and recorded_tree is not None:
            primary_tree_sha = recorded_tree
    checked = 1
    for job in jobs:
        if not isinstance(job, str) or not _JOB_RE.fullmatch(job) or job in {".", ".."}:
            raise GateError(f"invalid --local-ci-job name: {job!r}")
        receipt = _read_json(folder / f"{job}-receipt.json", root=root)
        if receipt is None:
            problems.append(f"no local '{job}' job receipt for {_short(sha)}")
            continue
        checked += 1
        if (
            receipt.get("schema") != LOCAL_CI_JOB_SCHEMA
            or receipt.get("job") != job
            or receipt.get("commit") != sha
            or receipt.get("status") != "passed"
            or receipt.get("worktree_clean") is not True
        ):
            problems.append(
                f"local '{job}' receipt is {receipt.get('status')!r} "
                f"for {_short(str(receipt.get('commit')))}"
            )
            continue
        job_expected_tree = (
            expected_tree_sha
            if expected_tree_sha is not None
            else (primary_tree_sha if "tree_sha" in receipt else None)
        )
        job_tree_problems, _ = _check_tree_sha_field(
            receipt,
            label=f"local '{job}' receipt",
            expected_tree_sha=job_expected_tree,
        )
        problems.extend(job_tree_problems)
    return problems, checked


def check_statuses(api: Api, repo: str, sha: str, ignored: Iterable[str]) -> list[str]:
    """Every non-ignored commit-status context must be ``success``."""
    prefixes = tuple(ignored)
    data = api(f"repos/{repo}/commits/{sha}/status?per_page=100")
    problems = []
    for status in _pages(data, "statuses"):
        context = str(status.get("context", ""))
        if prefixes and context.startswith(prefixes):
            continue
        if status.get("state") != "success":
            problems.append(f"status '{context}' is {status.get('state')}")
    return problems


def _check_local_receipts_in_roots(
    roots: Iterable[Path],
    sha: str,
    jobs: Iterable[str],
    *,
    expected_tree_sha: str | None = None,
) -> tuple[list[str], int]:
    root_list = list(roots)
    for root in root_list:
        r_file = root / sha / "receipt.json"
        v_file = root / f"{sha}.json"
        if (
            (_is_safe_receipt_path(r_file, root) and r_file.is_file())
            or (_is_safe_receipt_path(v_file, root) and v_file.is_file())
        ):
            return check_local_receipts(
                root, sha, jobs, expected_tree_sha=expected_tree_sha
            )
    return check_local_receipts(
        root_list[0], sha, jobs, expected_tree_sha=expected_tree_sha
    )


def _fetch_commit_tree_sha(api: Api, repo: str, sha: str) -> str:
    commit = api(f"repos/{repo}/commits/{sha}")
    tree_sha = str(commit["commit"]["tree"]["sha"]).lower()
    if not _SHA40_RE.fullmatch(tree_sha):
        raise GateError(f"invalid commit tree SHA for {_short(sha)}: {tree_sha!r}")
    return tree_sha


def evaluate(api: Api, args: argparse.Namespace) -> tuple[bool, str]:
    repo = _validate_repo(args.repo)
    number = args.pr
    expect = args.expect_head.lower()
    if not SHA_PREFIX.match(expect):
        raise GateError("--expect-head must be 7-40 lowercase hex characters")

    raw_expect_tree = getattr(args, "expect_tree", None)
    expect_tree: str | None = None
    if raw_expect_tree is not None:
        expect_tree = raw_expect_tree.lower()
        if not SHA_PREFIX.match(expect_tree):
            raise GateError("--expect-tree must be 7-40 lowercase hex characters")

    local_ci = bool(getattr(args, "local_ci", False))
    verify_tree = bool(getattr(args, "verify_tree", False))
    local_jobs = _normalize_local_jobs(getattr(args, "local_ci_job", None))

    pr = api(f"repos/{repo}/pulls/{number}")
    head = str(pr["head"]["sha"]).lower()
    if not _SHA40_RE.fullmatch(head):
        raise GateError(f"invalid PR head SHA: {head!r}")
    reasons: list[str] = []

    if not head.startswith(expect):
        # Nothing else matters if we would gate a different commit.
        return False, f"head is {_short(head)}, expected {expect[:8]}"

    head_tree_sha: str | None = None
    if expect_tree is not None:
        head_tree_sha = _fetch_commit_tree_sha(api, repo, head)
        if not head_tree_sha.startswith(expect_tree):
            return (
                False,
                f"head tree is {_short(head_tree_sha)}, expected {expect_tree[:8]}",
            )

    if pr.get("state") != "open" or pr.get("merged"):
        reasons.append(f"PR is {'merged' if pr.get('merged') else pr.get('state')}")
    base = pr["base"]["ref"]
    if base != args.base:
        reasons.append(f"base is {base}, expected {args.base}")
    if pr.get("draft") and not args.allow_draft:
        reasons.append("PR is draft (pass --allow-draft to permit)")

    mergeable = pr.get("mergeable")
    state = pr.get("mergeable_state")
    if mergeable is None:
        reasons.append("GitHub has not computed mergeability yet; retry")
    elif not mergeable or state == "dirty":
        reasons.append(f"PR is not mergeable (mergeable_state={state})")

    encoded_base = urllib.parse.quote(args.base, safe="")
    branch = api(f"repos/{repo}/branches/{encoded_base}")
    base_sha = str(branch["commit"]["sha"]).lower()
    if not _SHA40_RE.fullmatch(base_sha):
        raise GateError(f"invalid base branch SHA: {base_sha!r}")

    base_tree_sha: str | None = None
    need_base_tree_fetch = False
    if local_ci and verify_tree:
        nested_tree = (
            branch.get("commit", {})
            .get("commit", {})
            .get("tree", {})
            .get("sha")
        )
        if isinstance(nested_tree, str) and _SHA40_RE.fullmatch(nested_tree.lower()):
            base_tree_sha = nested_tree.lower()
        else:
            need_base_tree_fetch = True

    explicit_receipts = getattr(args, "local_ci_receipts", None)
    receipts_roots = (
        [explicit_receipts]
        if explicit_receipts is not None
        else default_receipts_dirs(repo)
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_API_WORKERS) as pool:
        f_compare = pool.submit(api, f"repos/{repo}/compare/{base_sha}...{head}")
        f_head_tree = (
            pool.submit(_fetch_commit_tree_sha, api, repo, head)
            if (local_ci and verify_tree and head_tree_sha is None)
            else None
        )
        f_base_tree = (
            pool.submit(_fetch_commit_tree_sha, api, repo, base_sha)
            if need_base_tree_fetch
            else None
        )
        f_head_actions = (
            None
            if local_ci
            else pool.submit(check_actions, api, repo, head, args.event)
        )
        f_head_statuses = pool.submit(
            check_statuses, api, repo, head, args.ignore_status_context
        )
        f_base_actions = (
            None
            if local_ci
            else pool.submit(check_actions, api, repo, base_sha, args.base_event)
        )
        f_base_statuses = pool.submit(
            check_statuses, api, repo, base_sha, args.ignore_status_context
        )

        compare = f_compare.result()
        if f_head_tree is not None:
            head_tree_sha = f_head_tree.result()
        if f_base_tree is not None:
            base_tree_sha = f_base_tree.result()
        head_status_problems = f_head_statuses.result()
        base_status_problems = f_base_statuses.result()
        if local_ci:
            head_problems, head_runs = _check_local_receipts_in_roots(
                receipts_roots,
                head,
                local_jobs,
                expected_tree_sha=head_tree_sha,
            )
            base_problems, _ = _check_local_receipts_in_roots(
                receipts_roots,
                base_sha,
                local_jobs,
                expected_tree_sha=base_tree_sha,
            )
        else:
            assert f_head_actions is not None and f_base_actions is not None
            head_problems, head_runs = f_head_actions.result()
            base_problems, _ = f_base_actions.result()

    behind = int(compare.get("behind_by") or 0)
    if behind and state == "dirty":
        reasons.append(f"behind {args.base} by {behind} with conflicts")
    elif behind and args.require_up_to_date:
        reasons.append(f"behind {args.base} by {behind} (--require-up-to-date)")

    reasons += [f"head: {p}" for p in head_problems]
    reasons += [f"head: {p}" for p in head_status_problems]
    reasons += [f"{args.base}@{_short(base_sha)}: {p}" for p in base_problems]
    reasons += [f"{args.base}@{_short(base_sha)}: {p}" for p in base_status_problems]

    if reasons:
        return False, "; ".join(reasons)
    extra = f", behind {args.base} by {behind} but mergeable" if behind else ""
    source = "local receipt(s)" if local_ci else "run(s)"
    return True, (
        f"head {_short(head)} matches, {head_runs} {source} green, "
        f"{args.base}@{_short(base_sha)} green{extra}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pre-merge-gate",
        description="Read-only pre-merge gate (never merges). Exit 0 only on PASS.",
    )
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int, help="pull request number")
    parser.add_argument(
        "--expect-head", required=True, help="SHA the merger reviewed (7-40 hex)"
    )
    parser.add_argument(
        "--expect-tree",
        default=None,
        help="optional Git tree SHA prefix (7-40 hex) that head commit and local receipt must match",
    )
    parser.add_argument("--base", default="main", help="base branch (default main)")
    parser.add_argument("--allow-draft", action="store_true")
    parser.add_argument(
        "--require-up-to-date",
        action="store_true",
        help="fail when the PR is behind base at all",
    )
    parser.add_argument(
        "--event",
        action="append",
        help="head run events to gate on (repeatable; default push, "
        "pull_request, pull_request_target)",
    )
    parser.add_argument(
        "--base-event",
        action="append",
        help="base-branch run events to gate on (repeatable; default push)",
    )
    parser.add_argument(
        "--ignore-status-context",
        action="append",
        default=[],
        metavar="PREFIX",
        help="commit-status context prefix to ignore (repeatable)",
    )
    parser.add_argument(
        "--local-ci",
        action="store_true",
        help="gate on local CI receipts for the head and base commits instead of "
        "hosted Actions runs",
    )
    parser.add_argument(
        "--verify-tree",
        action="store_true",
        help="with --local-ci, require head and base receipts to bind to GitHub's exact commit tree_sha",
    )
    parser.add_argument(
        "--local-ci-receipts",
        type=Path,
        default=None,
        help="receipt folder (default ~/.local/state/<repo>/local-ci and local-verify)",
    )
    parser.add_argument(
        "--local-ci-job",
        action="append",
        help="extra job that needs its own passed <job>-receipt.json (repeatable; "
        "pass 'none' to require no extra jobs)",
    )
    return parser


def main(argv: list[str] | None = None, api: Api = gh_api) -> int:
    args = build_parser().parse_args(argv)
    args.event = args.event or list(DEFAULT_EVENTS)
    args.base_event = args.base_event or ["push"]
    target = f"{args.repo}#{args.pr}"
    try:
        _validate_repo(args.repo)
        args.local_ci_job = _normalize_local_jobs(args.local_ci_job)
        ok, reason = evaluate(api, args)
    except (GateError, KeyError, TypeError, ValueError) as exc:
        print(f"FAIL {target}: gate error: {exc}")
        return 2
    print(f"{'PASS' if ok else 'FAIL'} {target}: {reason}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
