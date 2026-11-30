"""The `gh api` transport the label and lease-issue calls share.

One subprocess per call, given up after READ_TIMEOUT_SECONDS when the caller
declares it a read. A caller may hold a lock that serializes routing changes
across a fleet while it reads, and gh has not been shown to give up on a
stalled connection itself, so without a bound one stalled read holds that lock
for as long as it stalls. A write gets no bound: killing gh does not cancel a
mutation GitHub already received, so one given up on could still land after
a later operation, restoring labels a newer pause stripped or stripping
labels a reconcile restored. Nothing here re-sends a call; retrying is the
caller's. Credentials are each caller's to choose.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence

# Ends a stall; it does not pace a read. Every page of a paginated read counts
# against it, and `--slurp` prints nothing until the last page is in, so it
# is sized well above a healthy many-page read rather than near a typical one.
READ_TIMEOUT_SECONDS = 300


class GhTimeout(RuntimeError):
    """A read that did not answer within READ_TIMEOUT_SECONDS.

    A RuntimeError, as every failed call is, so a handler for failures takes
    it too; its own class lets a caller tell a stall from a refusal.
    """


def run_gh_api(
    arguments: Sequence[str], *, read: bool, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """`gh api <arguments>`; a read past READ_TIMEOUT_SECONDS raises GhTimeout
    naming it."""
    timeout = READ_TIMEOUT_SECONDS if read else None
    try:
        return subprocess.run(
            ["gh", "api", *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise GhTimeout(
            f"gh api {' '.join(arguments)}: no answer within {timeout}s"
        ) from error
