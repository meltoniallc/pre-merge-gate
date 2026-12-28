"""Read-only pre-merge gate with commit/tree-SHA verified local CI receipts."""

from __future__ import annotations

from .cli import (
    DEFAULT_EVENTS,
    LOCAL_CI_JOB_SCHEMA,
    LOCAL_CI_SCHEMA,
    LOCAL_VERIFY_SCHEMA,
    STATE_ROOT,
    Api,
    GateError,
    build_parser,
    check_actions,
    check_job_reality,
    check_local_receipts,
    check_statuses,
    default_receipts_dir,
    default_receipts_dirs,
    evaluate,
    gh_api,
    main,
)

__version__ = "0.1.0"

__all__ = [
    "Api",
    "DEFAULT_EVENTS",
    "GateError",
    "LOCAL_CI_JOB_SCHEMA",
    "LOCAL_CI_SCHEMA",
    "LOCAL_VERIFY_SCHEMA",
    "STATE_ROOT",
    "__version__",
    "build_parser",
    "check_actions",
    "check_job_reality",
    "check_local_receipts",
    "check_statuses",
    "default_receipts_dir",
    "default_receipts_dirs",
    "evaluate",
    "gh_api",
    "main",
]
