"""Pause a self-hosted runner host for a bounded window, and put it back by
itself. See the README.

The interface is the command (cli.py) and the names this module exports, the
library a Python caller binds to its own fleet; the README's "Or from Python"
section says what each is for. `pause` holds the commands and their decisions,
`lease` the issue-body record, and `labels` the runner label calls.
"""

import sys

# Checked here, before any other module of the package is imported, so an older
# interpreter gets this message rather than an import error from a newer name.
if sys.version_info < (3, 12):  # noqa: UP036 - the point is to run on older ones
    sys.exit("runner-pause-lease needs Python 3.12 or newer")

# Below the version check, which has to run first.
from ._gh import GhTimeout
from .labels import Fleet, Runner, routing_labels
from .lease import LEASE_LABEL, Lease, format_time
from .pause import (
    PAUSED_STATUS,
    command_pause,
    command_reconcile,
    command_resume,
    command_status,
    lease_for,
    needs_restore,
    tracked_leases,
    window_expiry,
)

__all__ = [
    "LEASE_LABEL",
    "PAUSED_STATUS",
    "Fleet",
    "GhTimeout",
    "Lease",
    "Runner",
    "command_pause",
    "command_reconcile",
    "command_resume",
    "command_status",
    "format_time",
    "lease_for",
    "needs_restore",
    "routing_labels",
    "tracked_leases",
    "window_expiry",
]
