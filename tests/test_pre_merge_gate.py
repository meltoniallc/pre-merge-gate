"""Offline tests for pre-merge-gate (stdlib unittest; pytest runs it)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import pre_merge_gate
from pre_merge_gate import cli as gate

REPO = "acme/widgets"
HEAD = "a" * 40
MAIN = "b" * 40
HEAD_TREE = "1" * 40
MAIN_TREE = "2" * 40


def _job(name="test", conclusion="success", runner="GitHub Actions 1", steps=5):
    return {
        "name": name,
        "conclusion": conclusion,
        "runner_name": runner,
        "steps": [{"n": i} for i in range(steps)],
    }


def _run(rid, sha, name="CI", event="push", conclusion="success", number=1, wf=1):
    return {
        "id": rid,
        "name": name,
        "head_sha": sha,
        "event": event,
        "status": "completed",
        "conclusion": conclusion,
        "run_number": number,
        "workflow_id": wf,
    }


def green_world():
    return {
        f"repos/{REPO}/pulls/7": {
            "head": {"sha": HEAD},
            "base": {"ref": "main"},
            "state": "open",
            "merged": False,
            "draft": False,
            "mergeable": True,
            "mergeable_state": "clean",
        },
        f"repos/{REPO}/branches/main": {
            "commit": {"sha": MAIN, "commit": {"tree": {"sha": MAIN_TREE}}}
        },
        f"repos/{REPO}/commits/{HEAD}": {
            "sha": HEAD,
            "commit": {"tree": {"sha": HEAD_TREE}},
        },
        f"repos/{REPO}/commits/{MAIN}": {
            "sha": MAIN,
            "commit": {"tree": {"sha": MAIN_TREE}},
        },
        f"repos/{REPO}/compare/{MAIN}...{HEAD}": {"behind_by": 0, "ahead_by": 1},
        f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100": [
            {
                "workflow_runs": [
                    _run(10, HEAD, event="pull_request"),
                    _run(
                        11,
                        HEAD,
                        name="Nightly",
                        event="schedule",
                        conclusion="failure",
                        wf=2,
                    ),
                ]
            }
        ],
        f"repos/{REPO}/actions/runs?head_sha={MAIN}&per_page=100": [
            {
                "workflow_runs": [
                    _run(20, MAIN),
                    _run(
                        21,
                        MAIN,
                        name="Deploy",
                        event="workflow_run",
                        conclusion="skipped",
                        wf=3,
                    ),
                ]
            }
        ],
        f"repos/{REPO}/actions/runs/10/jobs?per_page=100": [
            {"jobs": [_job(), _job("notify", "skipped", None, 0)]}
        ],
        f"repos/{REPO}/actions/runs/20/jobs?per_page=100": [{"jobs": [_job()]}],
        f"repos/{REPO}/commits/{HEAD}/status?per_page=100": {"statuses": []},
        f"repos/{REPO}/commits/{MAIN}/status?per_page=100": {"statuses": []},
    }


def run_gate(world, *extra):
    def api(path):
        if path not in world:
            raise gate.GateError(f"unexpected path {path}")
        return copy.deepcopy(world[path])

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = gate.main(
            ["--repo", REPO, "--pr", "7", "--expect-head", HEAD[:12], *extra], api=api
        )
    line = out.getvalue().strip()
    assert "\n" not in line, "gate must print exactly one line"
    return code, line


class PreMergeGateTest(unittest.TestCase):
    def test_public_package_exports(self):
        self.assertEqual(pre_merge_gate.__version__, "0.1.0")
        self.assertIs(pre_merge_gate.main, gate.main)
        self.assertIs(pre_merge_gate.evaluate, gate.evaluate)

    def test_all_green_passes(self):
        code, line = run_gate(green_world())
        self.assertEqual(code, 0, line)
        self.assertTrue(line.startswith("PASS acme/widgets#7:"))

    def test_head_mismatch_fails(self):
        world = green_world()
        world[f"repos/{REPO}/pulls/7"]["head"]["sha"] = "c" * 40
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("expected aaaaaaaa", line)

    def test_expect_tree_passes_and_mismatch_fails(self):
        code, line = run_gate(green_world(), "--expect-tree", HEAD_TREE[:10])
        self.assertEqual(code, 0, line)
        code2, line2 = run_gate(green_world(), "--expect-tree", "9" * 10)
        self.assertEqual(code2, 1)
        self.assertIn("head tree is 11111111, expected 99999999", line2)
        code3, line3 = run_gate(green_world(), "--expect-tree", "not-hex")
        self.assertEqual(code3, 2)
        self.assertIn("--expect-tree", line3)

    def test_expect_head_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            gate.main(["--repo", REPO, "--pr", "7"], api=lambda p: {})

    def test_bad_sha_is_gate_error(self):
        code, line = run_gate(green_world(), "--expect-head", "xyz")
        self.assertEqual(code, 2)
        self.assertIn("gate error", line)

    def test_draft_fails_unless_allowed(self):
        world = green_world()
        world[f"repos/{REPO}/pulls/7"]["draft"] = True
        self.assertEqual(run_gate(world)[0], 1)
        self.assertEqual(run_gate(world, "--allow-draft")[0], 0)

    def test_unknown_mergeability_fails(self):
        world = green_world()
        world[f"repos/{REPO}/pulls/7"]["mergeable"] = None
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("not computed", line)

    def test_conflicting_and_behind_fails(self):
        world = green_world()
        world[f"repos/{REPO}/pulls/7"].update(mergeable=False, mergeable_state="dirty")
        world[f"repos/{REPO}/compare/{MAIN}...{HEAD}"]["behind_by"] = 3
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("with conflicts", line)

    def test_behind_but_mergeable_passes_unless_strict(self):
        world = green_world()
        world[f"repos/{REPO}/pulls/7"]["mergeable_state"] = "behind"
        world[f"repos/{REPO}/compare/{MAIN}...{HEAD}"]["behind_by"] = 2
        code, line = run_gate(world)
        self.assertEqual(code, 0, line)
        self.assertIn("behind main by 2", line)
        self.assertEqual(run_gate(world, "--require-up-to-date")[0], 1)

    def test_no_runner_zero_step_job_is_fail_not_pass(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"][0][
            "workflow_runs"
        ][0]["conclusion"] = "failure"
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [_job(conclusion="failure", runner=None, steps=0)]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("concluded failure", line)

    def test_success_run_with_runnerless_job_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [_job(runner="", steps=0)]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("no runner or 0 steps", line)

    def test_success_run_with_only_skipped_jobs_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [_job(conclusion="skipped", runner=None, steps=0)]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("no job that ran", line)

    @staticmethod
    def _synthetic_check_run(conclusion="success"):
        return {
            "name": "External Check Report",
            "conclusion": conclusion,
            "html_url": f"https://github.com/{REPO}/runs/156435570558",
            "labels": [],
            "runner_name": None,
            "runner_id": None,
            "runner_group_id": None,
            "steps": [],
        }

    def test_synthetic_check_run_alongside_real_job_passes(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [_job(), self._synthetic_check_run()]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 0, line)

    def test_synthetic_check_run_alone_without_real_job_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [self._synthetic_check_run()]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("no job that ran", line)

    def test_failing_synthetic_check_run_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [_job(), self._synthetic_check_run("failure")]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("External Check Report", line)

    def test_real_actions_url_runnerless_job_alongside_real_job_fails(self):
        world = green_world()
        broken_job = {
            "name": "Lint Check",
            "conclusion": "success",
            "html_url": f"https://github.com/{REPO}/actions/runs/10/job/99",
            "labels": ["ubuntu-latest"],
            "runner_name": None,
            "steps": [],
        }
        world[f"repos/{REPO}/actions/runs/10/jobs?per_page=100"] = [
            {"jobs": [_job(), broken_job]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("no runner or 0 steps", line)

    def test_no_runs_for_head_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"] = [
            {"workflow_runs": []}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("no gate-relevant workflow runs", line)

    def test_in_progress_run_fails(self):
        world = green_world()
        run = world[f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"][0][
            "workflow_runs"
        ][0]
        run.update(status="in_progress", conclusion=None)
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("still in_progress", line)

    def test_latest_run_per_workflow_event_wins(self):
        world = green_world()
        runs = world[f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"][0][
            "workflow_runs"
        ]
        runs.append(_run(9, HEAD, event="pull_request", conclusion="failure", number=0))
        self.assertEqual(run_gate(world)[0], 0)

    def test_red_main_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={MAIN}&per_page=100"][0][
            "workflow_runs"
        ][0]["conclusion"] = "failure"
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn(f"main@{MAIN[:8]}", line)

    def test_commit_status_failure_and_ignore(self):
        world = green_world()
        world[f"repos/{REPO}/commits/{HEAD}/status?per_page=100"] = {
            "statuses": [{"context": "example/legacy-ci", "state": "error"}]
        }
        self.assertEqual(run_gate(world)[0], 1)
        self.assertEqual(run_gate(world, "--ignore-status-context", "example/")[0], 0)

    def test_commit_statuses_pagination_reads_beyond_first_page(self):
        world = green_world()
        page1 = {
            "statuses": [
                {"context": f"check-{i}", "state": "success"} for i in range(30)
            ]
        }
        page2_fail = {
            "statuses": [
                {"context": "check-31", "state": "success"},
                {"context": "late/security", "state": "failure"},
            ]
        }
        world[f"repos/{REPO}/commits/{HEAD}/status?per_page=100"] = [page1, page2_fail]
        code, line = run_gate(world)
        self.assertEqual(code, 1, line)
        self.assertIn("status 'late/security' is failure", line)

        code_ign, line_ign = run_gate(world, "--ignore-status-context", "late/")
        self.assertEqual(code_ign, 0, line_ign)

        # Verify gh_api passes --paginate --slurp for the paginated status endpoint
        with mock.patch.object(gate.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(
                returncode=0, stdout='[{"statuses":[]}]', stderr=""
            )
            gate.gh_api(f"repos/{REPO}/commits/{HEAD}/status?per_page=100")
            argv = mock_run.call_args.args[0]
            self.assertIn("--paginate", argv)
            self.assertIn("--slurp", argv)

    def test_parallel_actions_and_evaluate_preserve_deterministic_order(self):
        world = green_world()
        # Add 3 concurrent workflows on head with reverse arrival order
        world[f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"] = [
            {
                "workflow_runs": [
                    _run(103, HEAD, name="Zeta", event="pull_request", wf=3),
                    _run(101, HEAD, name="Alpha", event="pull_request", wf=1),
                    _run(102, HEAD, name="Middle", event="pull_request", wf=2),
                ]
            }
        ]
        world[f"repos/{REPO}/actions/runs/101/jobs?per_page=100"] = [
            {"jobs": [_job("alpha-job", conclusion="failure")]}
        ]
        world[f"repos/{REPO}/actions/runs/102/jobs?per_page=100"] = [
            {"jobs": [_job("middle-job", conclusion="success")]}
        ]
        world[f"repos/{REPO}/actions/runs/103/jobs?per_page=100"] = [
            {"jobs": [_job("zeta-job", conclusion="failure")]}
        ]
        world[f"repos/{REPO}/commits/{HEAD}/status?per_page=100"] = {
            "statuses": [{"context": "head/lint", "state": "error"}]
        }
        world[f"repos/{REPO}/commits/{MAIN}/status?per_page=100"] = {
            "statuses": [{"context": "main/deploy", "state": "failure"}]
        }

        head_base_barrier = threading.Barrier(2)
        run_jobs_barrier = threading.Barrier(3)
        lock = threading.Lock()
        active = 0
        max_active = 0

        def api(path):
            nonlocal active, max_active
            with lock:
                active += 1
                if active > max_active:
                    max_active = active
            try:
                if path in (
                    f"repos/{REPO}/commits/{HEAD}/status?per_page=100",
                    f"repos/{REPO}/commits/{MAIN}/status?per_page=100",
                ):
                    head_base_barrier.wait(timeout=5.0)
                if path in (
                    f"repos/{REPO}/actions/runs/101/jobs?per_page=100",
                    f"repos/{REPO}/actions/runs/102/jobs?per_page=100",
                    f"repos/{REPO}/actions/runs/103/jobs?per_page=100",
                ):
                    run_jobs_barrier.wait(timeout=5.0)
                    if path.endswith("/101/jobs?per_page=100"):
                        time.sleep(0.03)
                if path not in world:
                    raise gate.GateError(f"unexpected path {path}")
                return copy.deepcopy(world[path])
            finally:
                with lock:
                    active -= 1

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gate.main(
                ["--repo", REPO, "--pr", "7", "--expect-head", HEAD[:12]], api=api
            )
        line = out.getvalue().strip()
        self.assertEqual(code, 1, line)
        self.assertGreaterEqual(max_active, 2)
        # Verify exact deterministic ordering: Alpha before Zeta, head before main
        idx_alpha = line.index("head: Alpha#101 job 'alpha-job' failure")
        idx_zeta = line.index("head: Zeta#103 job 'zeta-job' failure")
        idx_head_status = line.index("head: status 'head/lint' is error")
        idx_main_status = line.index(
            f"main@{MAIN[:8]}: status 'main/deploy' is failure"
        )
        self.assertLess(idx_alpha, idx_zeta)
        self.assertLess(idx_zeta, idx_head_status)
        self.assertLess(idx_head_status, idx_main_status)

    def test_api_error_is_exit_2(self):
        world = green_world()
        del world[f"repos/{REPO}/branches/main"]
        code, line = run_gate(world)
        self.assertEqual(code, 2)
        self.assertTrue(line.startswith("FAIL"))

    def test_never_calls_write_paths(self):
        seen = []
        world = green_world()

        def api(path):
            seen.append(path)
            return copy.deepcopy(world[path])

        with contextlib.redirect_stdout(io.StringIO()):
            gate.main(["--repo", REPO, "--pr", "7", "--expect-head", HEAD], api=api)
        self.assertFalse(
            [p for p in seen if "merge" in p.split("?")[0].split("/")[-1]]
        )

    def test_skipped_push_workflow_alongside_real_run_passes(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={MAIN}&per_page=100"][0][
            "workflow_runs"
        ].append(
            _run(
                22,
                MAIN,
                name="Release Sync Alert",
                event="push",
                conclusion="skipped",
                wf=4,
            )
        )
        world[f"repos/{REPO}/actions/runs/22/jobs?per_page=100"] = [
            {"jobs": [_job("check", "skipped", None, 0)]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 0, line)
        self.assertIn(f"main@{MAIN[:8]} green", line)

    def test_all_push_workflows_skipped_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={MAIN}&per_page=100"] = [
            {
                "workflow_runs": [
                    _run(
                        22,
                        MAIN,
                        name="Release Sync Alert",
                        event="push",
                        conclusion="skipped",
                        wf=4,
                    )
                ]
            }
        ]
        world[f"repos/{REPO}/actions/runs/22/jobs?per_page=100"] = [
            {"jobs": [_job("check", "skipped", None, 0)]}
        ]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("all gate-relevant workflow runs", line)

    def test_skipped_pull_request_workflow_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={HEAD}&per_page=100"][0][
            "workflow_runs"
        ][0]["conclusion"] = "skipped"
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("concluded skipped", line)

    def test_skipped_push_workflow_with_empty_or_non_skipped_job_fails(self):
        world = green_world()
        world[f"repos/{REPO}/actions/runs?head_sha={MAIN}&per_page=100"][0][
            "workflow_runs"
        ].append(
            _run(
                22,
                MAIN,
                name="Release Sync Alert",
                event="push",
                conclusion="skipped",
                wf=4,
            )
        )
        world[f"repos/{REPO}/actions/runs/22/jobs?per_page=100"] = [{"jobs": []}]
        code, line = run_gate(world)
        self.assertEqual(code, 1)
        self.assertIn("skipped with no jobs", line)

        world[f"repos/{REPO}/actions/runs/22/jobs?per_page=100"] = [
            {"jobs": [_job("check", "failure", None, 0)]}
        ]
        code2, line2 = run_gate(world)
        self.assertEqual(code2, 1)
        self.assertIn("job 'check' failure", line2)


class LocalCiPreMergeGateTest(unittest.TestCase):
    def _local_world(self, repo: str = REPO):
        return {
            f"repos/{repo}/pulls/7": {
                "head": {"sha": HEAD},
                "base": {"ref": "main"},
                "state": "open",
                "merged": False,
                "draft": False,
                "mergeable": True,
                "mergeable_state": "clean",
            },
            f"repos/{repo}/branches/main": {
                "commit": {"sha": MAIN, "commit": {"tree": {"sha": MAIN_TREE}}}
            },
            f"repos/{repo}/commits/{HEAD}": {
                "sha": HEAD,
                "commit": {"tree": {"sha": HEAD_TREE}},
            },
            f"repos/{repo}/commits/{MAIN}": {
                "sha": MAIN,
                "commit": {"tree": {"sha": MAIN_TREE}},
            },
            f"repos/{repo}/compare/{MAIN}...{HEAD}": {"behind_by": 0, "ahead_by": 1},
            f"repos/{repo}/commits/{HEAD}/status?per_page=100": {"statuses": []},
            f"repos/{repo}/commits/{MAIN}/status?per_page=100": {"statuses": []},
        }

    def _run(self, world, repo: str, *extra):
        def api(path):
            if path not in world:
                raise gate.GateError(f"unexpected path {path}")
            return copy.deepcopy(world[path])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gate.main(
                ["--repo", repo, "--pr", "7", "--expect-head", HEAD[:12], *extra],
                api=api,
            )
        line = out.getvalue().strip()
        assert "\n" not in line, "gate must print exactly one line"
        return code, line

    def _write_local_ci(self, root: Path, sha: str, jobs=(), **overrides):
        folder = root / sha
        folder.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": gate.LOCAL_CI_SCHEMA,
            "commit": sha,
            "status": "passed",
            "full": True,
            "skip_tests": False,
            "worktree_clean": True,
            **overrides,
        }
        (folder / "receipt.json").write_text(json.dumps(payload), encoding="utf-8")
        for job in jobs:
            job_payload = {
                "schema": gate.LOCAL_CI_JOB_SCHEMA,
                "job": job,
                "commit": sha,
                "status": "passed",
                "worktree_clean": True,
            }
            if "tree_sha" in overrides:
                job_payload["tree_sha"] = overrides["tree_sha"]
            (folder / f"{job}-receipt.json").write_text(
                json.dumps(job_payload), encoding="utf-8"
            )

    def _write_local_verify(self, root: Path, sha: str, **overrides):
        root.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": gate.LOCAL_VERIFY_SCHEMA,
            "commit": sha,
            "result": "PASS",
            "steps": [{"name": "Validate source", "passed": True}],
            **overrides,
        }
        (root / f"{sha}.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_repo_passes_with_receipt_json_and_skips_actions_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            self._write_local_ci(receipts, HEAD)
            self._write_local_ci(receipts, MAIN)
            code, line = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
            )
        self.assertEqual(code, 0, line)
        self.assertIn("1 local receipt(s) green", line)

    def test_malformed_local_verify_steps_report_failure(self):
        for malformed in (None, "invalid", 3, [], True):
            with self.subTest(step=malformed):
                problems, _ = gate._check_verify_receipt(
                    {
                        "schema": gate.LOCAL_VERIFY_SCHEMA,
                        "commit": HEAD,
                        "result": "PASS",
                        "steps": [malformed],
                    },
                    HEAD,
                )
                self.assertEqual(
                    problems,
                    ["local verify receipt had failed step(s): malformed step"],
                )

    def test_local_verify_receipt_passes_and_failed_step_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            self._write_local_verify(receipts, HEAD)
            self._write_local_verify(receipts, MAIN)
            code, line = self._run(
                self._local_world("acme/toolkit"),
                "acme/toolkit",
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
            )
            self.assertEqual(code, 0, line)

            self._write_local_verify(
                receipts,
                HEAD,
                steps=[{"name": "Isolated acceptance", "passed": False}],
            )
            code, line = self._run(
                self._local_world("acme/toolkit"),
                "acme/toolkit",
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
            )
            self.assertEqual(code, 1, line)
            self.assertIn("failed step(s): Isolated acceptance", line)

    def test_explicit_local_ci_jobs_and_none_opt_out(self):
        repo = "acme/service"
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            self._write_local_ci(receipts, HEAD)
            self._write_local_ci(receipts, MAIN)
            code, line = self._run(
                self._local_world(repo),
                repo,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "postgres",
                "--local-ci-job",
                "container",
            )
            self.assertEqual(code, 1, line)
            self.assertIn("no local 'postgres' job receipt", line)
            self.assertIn("no local 'container' job receipt", line)

            code, line = self._run(
                self._local_world(repo),
                repo,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "none",
            )
            self.assertEqual(code, 0, line)

            self._write_local_ci(receipts, HEAD, jobs=("postgres", "container"))
            self._write_local_ci(receipts, MAIN, jobs=("postgres", "container"))
            code, line = self._run(
                self._local_world(repo),
                repo,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "postgres",
                "--local-ci-job",
                "container",
            )
            self.assertEqual(code, 0, line)
            self.assertIn("3 local receipt(s) green", line)

    def test_tree_sha_binding_with_verify_tree_and_expect_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            self._write_local_ci(receipts, HEAD, jobs=("unit",), tree_sha=HEAD_TREE)
            self._write_local_ci(receipts, MAIN, jobs=("unit",), tree_sha=MAIN_TREE)

            code, line = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--verify-tree",
                "--expect-tree",
                HEAD_TREE[:10],
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "unit",
            )
            self.assertEqual(code, 0, line)

            # Mismatched tree_sha in head receipt fails closed.
            self._write_local_ci(receipts, HEAD, jobs=("unit",), tree_sha="f" * 40)
            code2, line2 = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--verify-tree",
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "unit",
            )
            self.assertEqual(code2, 1, line2)
            self.assertIn("tree_sha=ffffffff, needs 11111111", line2)

            # Missing tree_sha fails when --verify-tree is active.
            self._write_local_ci(receipts, HEAD, jobs=("unit",))
            code3, line3 = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--verify-tree",
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "unit",
            )
            self.assertEqual(code3, 1, line3)
            self.assertIn("tree_sha=None, needs 11111111", line3)

    def test_dirty_or_skipped_local_receipt_and_bad_job_receipt_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            self._write_local_ci(
                receipts, HEAD, jobs=("unit",), worktree_clean=False, skip_tests=True
            )
            self._write_local_ci(receipts, MAIN, jobs=("unit",))
            (receipts / MAIN / "unit-receipt.json").write_text(
                json.dumps(
                    {
                        "schema": gate.LOCAL_CI_JOB_SCHEMA,
                        "job": "unit",
                        "commit": MAIN,
                        "status": "failed",
                        "worktree_clean": True,
                    }
                ),
                encoding="utf-8",
            )
            code, line = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
                "--local-ci-job",
                "unit",
            )
            self.assertEqual(code, 1, line)
            self.assertIn("worktree_clean=False", line)
            self.assertIn("skip_tests=True", line)
            self.assertIn("local 'unit' receipt is 'failed'", line)

    def test_missing_local_receipt_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, line = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--local-ci-receipts",
                tmp,
            )
        self.assertEqual(code, 1, line)
        self.assertIn("no local CI receipt", line)

    def test_default_receipts_dir_resolves_per_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch.object(gate, "STATE_ROOT", state):
                self.assertEqual(
                    gate.default_receipts_dir("acme/widgets"),
                    state / "widgets" / "local-ci",
                )
                verify_dir = state / "toolkit" / "local-verify"
                verify_dir.mkdir(parents=True)
                self.assertEqual(
                    gate.default_receipts_dir("acme/toolkit"),
                    verify_dir,
                )

    def test_default_receipts_finds_local_verify_even_when_local_ci_dir_exists(self):
        repo = "acme/toolkit"
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / "toolkit" / "local-ci").mkdir(parents=True)
            verify_dir = state / "toolkit" / "local-verify"
            self._write_local_verify(verify_dir, HEAD)
            self._write_local_verify(verify_dir, MAIN)
            with mock.patch.object(gate, "STATE_ROOT", state):
                code, line = self._run(self._local_world(repo), repo, "--local-ci")
                self.assertEqual(code, 0, line)
                (verify_dir / f"{HEAD}.json").unlink()
                self._write_local_ci(state / "toolkit" / "local-ci", HEAD)
                code2, line2 = self._run(self._local_world(repo), repo, "--local-ci")
                self.assertEqual(code2, 0, line2)

    def test_repo_base_job_sha_symlink_and_gh_api_guards(self):
        code, line = run_gate(green_world(), "--repo", "../evil")
        self.assertEqual(code, 2)
        self.assertIn("invalid --repo", line)

        code, line = self._run(
            self._local_world(), REPO, "--local-ci", "--local-ci-job", "../evil"
        )
        self.assertEqual(code, 2)
        self.assertIn("invalid --local-ci-job", line)

        # --base with '/' is URL-encoded when querying branches API
        world = green_world()
        world[f"repos/{REPO}/pulls/7"]["base"]["ref"] = "release/v1"
        world[f"repos/{REPO}/branches/release%2Fv1"] = world.pop(
            f"repos/{REPO}/branches/main"
        )
        code, line = run_gate(world, "--base", "release/v1")
        self.assertEqual(code, 0, line)

        # Non-40-hex head or base SHA is rejected
        bad_head_world = green_world()
        bad_head_world[f"repos/{REPO}/pulls/7"]["head"]["sha"] = "a" * 10
        code, line = run_gate(bad_head_world)
        self.assertEqual(code, 2)

        # Symlinked receipt fails closed (when symlinks are permitted on the OS)
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            outside = receipts / "outside.json"
            outside.write_text(
                json.dumps(
                    {
                        "schema": gate.LOCAL_CI_SCHEMA,
                        "commit": HEAD,
                        "status": "passed",
                        "full": True,
                        "skip_tests": False,
                        "worktree_clean": True,
                    }
                ),
                encoding="utf-8",
            )
            (receipts / HEAD).mkdir()
            if os.name == "posix":
                (receipts / HEAD / "receipt.json").symlink_to(outside)
            else:
                try:
                    (receipts / HEAD / "receipt.json").symlink_to(outside)
                except OSError:
                    self.skipTest("symlink creation unavailable on this platform")
            self._write_local_ci(receipts, MAIN)
            code, line = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
            )
            self.assertEqual(code, 1, line)

        # gh_api path validation + '--' separator
        for bad_path in ("users/me", "repos/a/b/../../users", "-Hevil"):
            with self.assertRaises(gate.GateError):
                gate.gh_api(bad_path)
        with mock.patch.object(gate.subprocess, "run") as mock_run:
            mock_run.return_value = mock.MagicMock(
                returncode=0, stdout='{"ok":true}', stderr=""
            )
            gate.gh_api("repos/acme/widgets/pulls/7")
            argv = mock_run.call_args.args[0]
            self.assertEqual(argv[-2:], ["--", "repos/acme/widgets/pulls/7"])

    def test_strict_boolean_receipt_fields_reject_integers(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipts = Path(tmp)
            self._write_local_ci(
                receipts,
                HEAD,
                full=1,
                skip_tests=0,
                worktree_clean=1,
            )
            self._write_local_ci(receipts, MAIN)
            code, line = self._run(
                self._local_world(),
                REPO,
                "--local-ci",
                "--local-ci-receipts",
                str(receipts),
            )
            self.assertEqual(code, 1, line)
            self.assertIn("local receipt full=1, needs True", line)
            self.assertIn("local receipt skip_tests=0, needs False", line)
            self.assertIn("local receipt worktree_clean=1, needs True", line)

    def test_read_json_rejects_ancestor_symlink_fifo_and_oversized_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # Oversized receipt rejected fail-closed
            big_root = base / "big-root"
            big_folder = big_root / HEAD
            big_folder.mkdir(parents=True)
            big_file = big_folder / "receipt.json"
            big_file.write_bytes(b'{"schema":"x","pad":"' + (b"a" * 64) + b'"}')
            with mock.patch.object(gate, "MAX_RECEIPT_BYTES", 32):
                self.assertIsNone(gate._read_json(big_file, root=big_root))

            # FIFO (named pipe) rejected immediately without hanging on POSIX
            if hasattr(os, "mkfifo"):
                fifo_root = base / "fifo-root"
                fifo_folder = fifo_root / HEAD
                fifo_folder.mkdir(parents=True)
                fifo_path = fifo_folder / "receipt.json"
                os.mkfifo(fifo_path)
                self.assertIsNone(gate._read_json(fifo_path, root=fifo_root))
                self.assertIsNone(gate._read_json(fifo_path))

            # Ancestor symlink rejected even when leaf receipt.json is a regular file
            real_parent = base / "real-parent"
            real_root = real_parent / "local-ci"
            self._write_local_ci(real_root, HEAD)
            self._write_local_ci(real_root, MAIN)
            sym_parent = base / "sym-parent"
            symlink_created = False
            if os.name == "posix":
                os.symlink(real_parent, sym_parent)
                symlink_created = True
            else:
                try:
                    os.symlink(real_parent, sym_parent, target_is_directory=True)
                    symlink_created = True
                except OSError:
                    symlink_created = False
            if symlink_created:
                aliased_root = sym_parent / "local-ci"
                aliased_file = aliased_root / HEAD / "receipt.json"
                self.assertIsNone(gate._read_json(aliased_file, root=aliased_root))
                self.assertIsNone(gate._read_json(aliased_file))
                code, line = self._run(
                    self._local_world(),
                    REPO,
                    "--local-ci",
                    "--local-ci-receipts",
                    str(aliased_root),
                )
                self.assertEqual(code, 1, line)
                self.assertIn("unsafe symlinked receipts root", line)


if __name__ == "__main__":
    unittest.main()
