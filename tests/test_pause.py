"""The decisions that strand a host when they are wrong.

Every one fails silently: a runner whose labels did not come back does not go
red, it simply stops being scheduled. The clock is passed in at every seam, so
nothing here reads the wall clock.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

import runner_pause_lease as library
from runner_pause_lease import labels, pause
from runner_pause_lease.labels import Fleet, Runner
from runner_pause_lease.lease import LEASE_LABEL, Lease, lease_from_body

# A UTC evening that is the NEXT day in +13:00 and the PREVIOUS day in -11:00,
# so accidental local-date arithmetic shows up as an off-by-one day.
NOW = datetime(2026, 8, 25, 23, 30, tzinfo=UTC)

FLEET = Fleet(
    repo="owner/name", host_label_prefix="host:", keep_label_prefixes=("vm:",)
)


def a_lease(**fields: Any) -> Lease:
    base: dict[str, Any] = {
        "host": "h",
        "opened_at": NOW,
        "expires_at": NOW + timedelta(hours=1),
        "runners": (),
        "strip_confirmed": False,
    }
    base.update(fields)
    return Lease(**base)


class TestWindowExpiry(unittest.TestCase):
    """How long a pause buys, and why re-pausing cannot buy forever."""

    def test_a_fresh_pause_gets_the_whole_window(self) -> None:
        self.assertEqual(pause.window_expiry(NOW, NOW), NOW + pause.WINDOW)

    def test_the_cap_is_measured_from_when_the_window_opened(self) -> None:
        # Measured from `now`, a host re-paused every few hours could be kept
        # out of the pool indefinitely, with every single pause looking
        # reasonable.
        opened = NOW - timedelta(hours=10)
        self.assertEqual(pause.window_expiry(NOW, opened), opened + pause.CAP)

    def test_an_extension_inside_the_cap_gets_the_full_window(self) -> None:
        opened = NOW - timedelta(hours=1)
        self.assertEqual(pause.window_expiry(NOW, opened), NOW + pause.WINDOW)

    def test_past_the_cap_returns_no_later_than_now(self) -> None:
        # The pause reads this as "resume instead of extending"; a future
        # instant here would re-arm a window the cap already ended.
        opened = NOW - (pause.CAP + timedelta(hours=3))
        self.assertLessEqual(pause.window_expiry(NOW, opened), NOW)


class TestWhenToRestore(unittest.TestCase):
    def test_the_instant_of_expiry_restores(self) -> None:
        # A reconcile landing exactly on the boundary must not wait another
        # whole interval.
        self.assertTrue(pause.needs_restore(a_lease(expires_at=NOW), NOW))

    def test_a_live_window_is_left_alone(self) -> None:
        self.assertFalse(pause.needs_restore(a_lease(), NOW))

    def test_a_closed_lease_restores_before_its_expiry(self) -> None:
        # Closing the issue is the resume that needs no tooling, so it has to
        # reach the same restore the expiry does.
        self.assertTrue(pause.needs_restore(a_lease(closed=True), NOW))

    def test_the_answer_does_not_depend_on_the_callers_zone(self) -> None:
        local = NOW.astimezone(timezone(timedelta(hours=13)))
        self.assertNotEqual(NOW.date(), local.date())
        self.assertTrue(pause.needs_restore(a_lease(expires_at=NOW), local))
        self.assertFalse(pause.needs_restore(a_lease(), local))


class TestLiveWindow(unittest.TestCase):
    def test_an_open_unexpired_window_is_live(self) -> None:
        lease = a_lease(host="build-1")
        self.assertIs(pause.live_window([lease], "build-1", NOW), lease)

    def test_another_hosts_window_is_not_this_ones(self) -> None:
        self.assertIsNone(pause.live_window([a_lease(host="build-1")], "x", NOW))

    def test_closed_and_expired_windows_are_not_live(self) -> None:
        leases = [a_lease(closed=True), a_lease(expires_at=NOW)]
        self.assertIsNone(pause.live_window(leases, "h", NOW))


class TestNeedsStripReconcile(unittest.TestCase):
    """A clean observation retires active enforcement without blocking restore."""

    def test_an_unconfirmed_active_lease_is_reconciled(self) -> None:
        self.assertTrue(pause.needs_strip_reconcile(a_lease(), NOW))

    def test_a_confirmed_active_lease_stops_reconciling(self) -> None:
        lease = a_lease(strip_confirmed=True)
        self.assertFalse(pause.needs_strip_reconcile(lease, NOW))

    def test_an_ended_unconfirmed_lease_restores_instead(self) -> None:
        self.assertFalse(pause.needs_strip_reconcile(a_lease(expires_at=NOW), NOW))
        self.assertFalse(pause.needs_strip_reconcile(a_lease(closed=True), NOW))


class TestResumeTargets(unittest.TestCase):
    """No lease for a named host may fall through into active enforcement."""

    def test_named_hosts_stay_out_of_the_reconcile_that_follows(self) -> None:
        # Reconciling after a partial resume must not re-strip a named host
        # whose restore failed.
        first, other = a_lease(host="first"), a_lease(host="first-other")
        second, second_again = a_lease(host="second"), a_lease(host="second")
        targets, remaining = pause.partition_resume_targets(
            [first, other, second, second_again], ["first", "second", "missing"]
        )
        self.assertEqual(targets, [first, second, second_again])
        self.assertEqual(remaining, [other])


class TestMergeRestoreCapture(unittest.TestCase):
    """A retry must not remove routing state the eventual restore forgets."""

    def test_a_stripped_snapshot_does_not_erase_the_capture(self) -> None:
        captured = (Runner(1, "r", ("pool-a", "host:h")),)
        observed = (Runner(1, "r", ("host:h",)),)
        self.assertEqual(pause.merge_restore_capture(captured, observed), captured)

    def test_a_new_label_is_captured_before_the_retry_removes_it(self) -> None:
        captured = (Runner(1, "r", ("pool-a", "host:h")),)
        observed = (Runner(1, "r", ("pool-b", "host:h")),)
        merged = pause.merge_restore_capture(captured, observed)
        self.assertEqual(merged[0].custom_labels, ("pool-a", "host:h", "pool-b"))
        self.assertEqual(pause.merge_restore_capture(merged, observed), merged)

    def test_a_re_registered_name_with_a_new_id_is_a_new_debt(self) -> None:
        # Keyed by name, a replacement would merge into the dead runner and be
        # left stripped at restore.
        captured = (Runner(1, "r", ("pool-a", "host:h")),)
        observed = (Runner(2, "r", ("pool-b", "host:h")),)
        self.assertEqual(
            pause.merge_restore_capture(captured, observed), captured + observed
        )


class TestPartitionByRegistry(unittest.TestCase):
    """A capture that outlives its runners must not hold the lease open forever."""

    def test_a_runner_the_registry_no_longer_has_is_gone(self) -> None:
        captured = (
            Runner(1, "kept", ("pool-a",)),
            Runner(2, "torn-down", ("pool-a",)),
            Runner(3, "also-kept", ("pool-b",)),
        )
        present, gone = pause.partition_by_registry(captured, {1, 3, 99})
        self.assertEqual(present, (captured[0], captured[2]))
        self.assertEqual(gone, (captured[1],))

    def test_an_empty_registry_read_is_not_evidence_anything_is_gone(self) -> None:
        # Otherwise a read that came back empty would close the lease having
        # restored nothing, taking the only record of what to put back with it.
        captured = (Runner(1, "kept", ("pool-a",)),)
        self.assertEqual(pause.partition_by_registry(captured, set()), (captured, ()))


class FakeGitHub:
    """The runner and issue endpoints the commands call, held in memory.

    `events` records each mutation in order, which is what the ordering
    guarantees below are about.
    """

    def __init__(self, runners: dict[int, tuple[str, list[str]]]) -> None:
        self.runners = runners
        self.issues: dict[int, dict[str, Any]] = {}
        self.events: list[str] = []
        # Mutations to refuse, named as `events` names them: "lease", "update",
        # "update <issue>", "comment <issue>", "strip <id> <label>",
        # "restore <id>".
        self.failing: set[str] = set()
        # How many issues one page of the listing holds, as `per_page` would.
        self.page_size = 100
        # A credential without push access: GitHub creates the issue and
        # drops its labels without an error.
        self.drop_labels = False

    def refuse(self, event: str) -> None:
        if event in self.failing:
            raise RuntimeError(f"gh api: refused {event}")

    def gh_api(self, arguments: list[str], token: str | None = None) -> str:
        if arguments[0].startswith("repos/owner/name/actions/runners?"):
            page = [
                {
                    "id": rid,
                    "name": name,
                    "labels": [{"name": n, "type": "custom"} for n in labels],
                }
                for rid, (name, labels) in self.runners.items()
            ]
            return json.dumps([{"total_count": len(page), "runners": page}])
        method, path = arguments[1], arguments[2]
        rid = int(path.split("/")[5])
        if method == "DELETE":
            label = path.split("/")[-1].replace("%3A", ":")
            self.refuse(f"strip {rid} {label}")
            self.runners[rid][1].remove(label)
            self.events.append(f"strip {rid} {label}")
            return ""
        self.refuse(f"restore {rid}")
        added = [a.split("=", 1)[1] for a in arguments[3:] if a != "-f"]
        for label in added:
            if label not in self.runners[rid][1]:
                self.runners[rid][1].append(label)
        self.events.append(f"restore {rid}")
        return "{}"

    def issue_api(
        self, arguments: list[str], method: str | None = None, absent_ok: bool = False
    ) -> str:
        path = arguments[0]
        fields = dict(a.split("=", 1) for a in arguments[1:] if "=" in a)
        if method == "GET" and "--paginate" in arguments:
            assert "--slurp" in arguments
            listed = [i for i in self.issues.values() if LEASE_LABEL in i["labels"]]
            size = self.page_size
            return json.dumps(
                [listed[n : n + size] for n in range(0, len(listed), size)] or [[]]
            )
        if method == "POST" and path.endswith("/issues"):
            self.refuse("lease")
            number = len(self.issues) + 1
            labels = [] if self.drop_labels else [LEASE_LABEL]
            self.issues[number] = {
                "number": number,
                "body": fields["body"],
                "state": "open",
                "labels": labels,
            }
            self.events.append(f"lease {number}")
            return json.dumps(
                {"number": number, "labels": [{"name": n} for n in labels]}
            )
        number = int(path.split("/")[4])
        issue = self.issues[number]
        if method == "POST" and path.endswith("/comments"):
            self.refuse(f"comment {number}")
            self.events.append(f"comment {number}")
            return "{}"
        if method == "GET":
            return json.dumps(issue)
        if method == "PATCH":
            self.refuse("update")
            self.refuse(f"update {number}")
            issue.update(fields)
            self.events.append(f"update {number} {sorted(fields)}")
        elif method == "DELETE":
            issue["labels"].remove(LEASE_LABEL)
            self.events.append(f"unlabel {number}")
        return "{}"

    def lease(self, number: int) -> Lease:
        parsed = lease_from_body(self.issues[number]["body"], issue=number)
        assert parsed is not None
        return parsed


class AgainstFakeGitHub(unittest.TestCase):
    """Every gh call answered by a FakeGitHub holding three runners."""

    def setUp(self) -> None:
        self.github = FakeGitHub(
            {
                1: ("laptop-a", ["pool-a", "self-hosted", "host:laptop"]),
                2: ("laptop-b", ["pool-b", "host:laptop", "vm:laptop-1"]),
                3: ("other", ["pool-a", "host:other"]),
            }
        )
        for target, fake in (
            ("runner_pause_lease.labels.gh_api", self.github.gh_api),
            ("runner_pause_lease.labels.gh_read", self.github.gh_api),
            ("runner_pause_lease.pause.issue_api", self.github.issue_api),
        ):
            patcher = mock.patch(target, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        printer = mock.patch("builtins.print")
        printer.start()
        self.addCleanup(printer.stop)

    def labels(self, rid: int) -> list[str]:
        return self.github.runners[rid][1]


class TestCommands(AgainstFakeGitHub):
    """The orderings the README promises, through the commands themselves."""

    def test_the_lease_is_written_before_any_label_comes_off(self) -> None:
        self.assertEqual(pause.command_pause(FLEET, ["laptop"], NOW), 0)
        first_strip = next(
            i for i, e in enumerate(self.github.events) if e.startswith("strip")
        )
        self.assertEqual(self.github.events[0], "lease 1")
        self.assertLess(0, first_strip)
        self.assertEqual(self.labels(1), ["host:laptop"])
        self.assertEqual(self.labels(2), ["host:laptop", "vm:laptop-1"])
        self.assertEqual(self.labels(3), ["pool-a", "host:other"])
        self.assertTrue(self.github.lease(1).strip_confirmed)

    def test_a_second_pause_extends_and_never_recaptures(self) -> None:
        # A capture taken now would record the stripped set and the restore
        # would put nothing back.
        pause.command_pause(FLEET, ["laptop"], NOW)
        captured = self.github.lease(1).runners
        later = NOW + timedelta(hours=1)
        self.assertEqual(pause.command_pause(FLEET, ["laptop"], later), 0)
        self.assertEqual(len(self.github.issues), 1)
        self.assertEqual(self.github.lease(1).runners, captured)
        self.assertEqual(self.github.lease(1).expires_at, later + pause.WINDOW)

    def test_expiry_restores_and_releases_the_lease(self) -> None:
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.assertEqual(pause.command_reconcile(FLEET, NOW + pause.WINDOW), 0)
        self.assertEqual(self.labels(1), ["host:laptop", "pool-a", "self-hosted"])
        self.assertEqual(self.labels(2), ["host:laptop", "vm:laptop-1", "pool-b"])
        self.assertEqual(self.github.issues[1]["labels"], [])
        self.assertEqual(self.github.issues[1]["state"], "closed")

    def test_closing_the_issue_by_hand_is_a_resume(self) -> None:
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.issues[1]["state"] = "closed"
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 0)
        self.assertIn("pool-a", self.labels(1))
        self.assertEqual(self.github.issues[1]["labels"], [])

    def test_a_partial_strip_converges_and_captures_what_appeared(self) -> None:
        pause.command_pause(FLEET, ["laptop"], NOW)
        # A label added to the host while it is paused, before confirmation.
        self.github.issues[1]["body"] = self.github.issues[1]["body"].replace(
            '"strip_confirmed":true', '"strip_confirmed":false'
        )
        self.labels(1).append("pool-new")
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 0)
        self.assertEqual(self.labels(1), ["host:laptop"])
        self.assertIn("pool-new", self.github.lease(1).runners[0].custom_labels)
        pause.command_resume(FLEET, ["laptop"], NOW)
        self.assertIn("pool-new", self.labels(1))

    def test_a_lease_that_cannot_be_written_strips_nothing(self) -> None:
        self.github.failing.add("lease")
        with self.assertRaises(RuntimeError):
            pause.command_pause(FLEET, ["laptop"], NOW)
        self.assertEqual(self.labels(1), ["pool-a", "self-hosted", "host:laptop"])
        self.assertFalse(any(e.startswith("strip") for e in self.github.events))

    def test_a_capture_that_cannot_grow_strips_nothing_new(self) -> None:
        # The label a retry found is removed only once the lease records it,
        # or the restore would never put it back.
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.issues[1]["body"] = self.github.issues[1]["body"].replace(
            '"strip_confirmed":true', '"strip_confirmed":false'
        )
        self.labels(1).append("pool-new")
        self.github.failing.add("update")
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 1)
        self.assertIn("pool-new", self.labels(1))

    def test_a_failed_removal_does_not_stop_the_others(self) -> None:
        self.github.failing.add("strip 1 pool-a")
        self.assertEqual(pause.command_pause(FLEET, ["laptop"], NOW), 1)
        self.assertEqual(self.labels(1), ["pool-a", "host:laptop"])
        self.assertEqual(self.labels(2), ["host:laptop", "vm:laptop-1"])
        # The next reconcile finishes the strip; only a pass that starts out
        # clean confirms it.
        self.github.failing.clear()
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 0)
        self.assertEqual(self.labels(1), ["host:laptop"])
        self.assertFalse(self.github.lease(1).strip_confirmed)
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 0)
        self.assertTrue(self.github.lease(1).strip_confirmed)

    def test_a_failed_restore_keeps_the_lease_and_restores_the_rest(self) -> None:
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.failing.add("restore 1")
        self.assertEqual(pause.command_reconcile(FLEET, NOW + pause.WINDOW), 1)
        self.assertEqual(self.labels(1), ["host:laptop"])
        self.assertIn("pool-b", self.labels(2))
        self.assertEqual(self.github.issues[1]["labels"], [LEASE_LABEL])
        # A later reconcile retries the whole set and then releases the lease.
        self.github.failing.clear()
        self.assertEqual(pause.command_reconcile(FLEET, NOW + pause.WINDOW), 0)
        self.assertIn("pool-a", self.labels(1))
        self.assertEqual(self.github.issues[1]["labels"], [])

    def test_the_lease_offers_closing_it_and_no_command(self) -> None:
        # A command pasted from the issue would run outside the lock the
        # README asks callers to hold; closing it is acted on by a reconcile.
        pause.command_pause(FLEET, ["laptop"], NOW)
        body = self.github.issues[1]["body"]
        self.assertIn("close this issue", body)
        self.assertNotIn("runner-pause-lease ", body)

    def test_a_lease_created_without_its_label_strips_nothing(self) -> None:
        # No reconcile would ever read an unlabelled lease, so a strip under it
        # would strand the host.
        self.github.drop_labels = True
        with self.assertRaises(RuntimeError):
            pause.command_pause(FLEET, ["laptop"], NOW)
        self.assertFalse(any(e.startswith("strip") for e in self.github.events))
        self.assertIn("pool-a", self.labels(1))

    def test_a_partly_failed_resume_is_retried_by_the_next_reconcile(self) -> None:
        # Before the window's expiry, and without stripping what the resume
        # already put back.
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.failing.add("restore 1")
        self.assertEqual(pause.command_resume(FLEET, ["laptop"], NOW), 1)
        self.assertEqual(self.github.issues[1]["state"], "closed")
        self.assertEqual(self.github.issues[1]["labels"], [LEASE_LABEL])
        self.assertIn("pool-b", self.labels(2))
        self.github.failing.clear()
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 0)
        self.assertIn("pool-a", self.labels(1))
        self.assertIn("pool-b", self.labels(2))
        self.assertEqual(self.github.issues[1]["labels"], [])

    def test_a_pause_refuses_a_host_whose_restore_failed(self) -> None:
        # A new capture would record the partly restored runners, and the old
        # lease's restore would route the host in the middle of the new window.
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.failing.add("restore 1")
        later = NOW + pause.WINDOW
        self.assertEqual(pause.command_pause(FLEET, ["laptop"], later), 2)
        self.assertEqual(len(self.github.issues), 1)
        self.assertEqual(self.github.lease(1).expires_at, NOW + pause.WINDOW)

    def test_a_pause_refuses_a_closed_lease_awaiting_its_restore(self) -> None:
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.issues[1]["state"] = "closed"
        self.github.failing.add("restore 1")
        self.assertEqual(pause.command_pause(FLEET, ["laptop"], NOW), 2)
        self.assertEqual(len(self.github.issues), 1)

    def test_a_pause_refuses_while_any_lease_is_unreadable(self) -> None:
        # The broken lease could be this host's, already stripped; a capture
        # now would record nothing to put back.
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.issues[1]["body"] = "<!-- runner-pause-lease:{broken -->"
        self.assertEqual(pause.command_pause(FLEET, ["laptop"], NOW), 2)
        self.assertEqual(len(self.github.issues), 1)

    def test_leases_past_the_first_page_are_reconciled(self) -> None:
        pause.command_pause(FLEET, ["laptop", "other"], NOW)
        self.github.page_size = 1
        self.assertEqual(pause.command_reconcile(FLEET, NOW + pause.WINDOW), 0)
        self.assertIn("pool-a", self.labels(3))
        self.assertEqual([i["labels"] for i in self.github.issues.values()], [[], []])

    def test_one_failing_lease_does_not_hold_back_the_rest(self) -> None:
        pause.command_pause(FLEET, ["laptop", "other"], NOW)
        self.github.failing.add("comment 1")
        self.assertEqual(pause.command_reconcile(FLEET, NOW + pause.WINDOW), 1)
        self.assertEqual(self.github.issues[1]["labels"], [LEASE_LABEL])
        self.assertIn("pool-a", self.labels(3))
        self.assertEqual(self.github.issues[2]["labels"], [])

    def stalled_registry(self) -> list[str]:
        """Make every registry read stall, returning the reads attempted."""
        reads: list[str] = []

        def stall(arguments: list[str], token: str | None = None) -> str:
            reads.append(arguments[0])
            raise library.GhTimeout(f"gh api {arguments[0]}: no answer")

        patcher = mock.patch("runner_pause_lease.labels.gh_read", side_effect=stall)
        patcher.start()
        self.addCleanup(patcher.stop)
        return reads

    def test_a_stalled_read_ends_a_reconcile_before_the_next_lease(self) -> None:
        # Counted as one lease's failure, each stall would spend a whole read
        # bound on the next lease too, and a caller holding a lock across the
        # command with its own deadline could be killed before releasing it.
        pause.command_pause(FLEET, ["laptop", "other"], NOW)
        reads = self.stalled_registry()
        with self.assertRaises(library.GhTimeout):
            pause.command_reconcile(FLEET, NOW + pause.WINDOW)
        self.assertEqual(len(reads), 1)
        self.assertNotIn("pool-a", self.labels(3))

    def test_a_stalled_read_ends_a_resume_before_the_next_lease(self) -> None:
        pause.command_pause(FLEET, ["laptop", "other"], NOW)
        reads = self.stalled_registry()
        with self.assertRaises(library.GhTimeout):
            pause.command_resume(FLEET, ["laptop", "other"], NOW)
        self.assertEqual(len(reads), 1)

    def test_a_listing_in_an_unexpected_shape_raises(self) -> None:
        # Read as no leases, it would let every check after it pass.
        with (
            mock.patch("runner_pause_lease.pause.issue_api", return_value="{}"),
            self.assertRaises(TypeError),
        ):
            pause.tracked_leases(FLEET)

    def test_entries_that_are_not_readable_issues_are_counted_not_skipped(self) -> None:
        # An entry that cannot be read is a lease that may exist, so it must
        # surface as unreadable rather than as no lease.
        listing = [[3, {"number": "x", "body": "b"}, {"number": 4, "body": None}]]
        with mock.patch(
            "runner_pause_lease.pause.issue_api", return_value=json.dumps(listing)
        ):
            self.assertEqual(pause.tracked_leases(FLEET), ([], 3))

    def test_a_listing_whose_pages_are_not_lists_raises(self) -> None:
        listings: list[object] = [[{"number": 1}], "x", [[], 3]]
        for listing in listings:
            with (
                self.subTest(listing=listing),
                mock.patch(
                    "runner_pause_lease.pause.issue_api",
                    return_value=json.dumps(listing),
                ),
                self.assertRaises(TypeError),
            ):
                pause.tracked_leases(FLEET)

    def test_a_create_answer_without_a_number_strips_nothing(self) -> None:
        for answer in ("[]", "{}", '{"number": "1"}'):
            with (
                self.subTest(answer=answer),
                mock.patch("runner_pause_lease.pause.issue_api", return_value=answer),
                self.assertRaises(TypeError),
            ):
                pause.command_pause(FLEET, ["laptop"], NOW)
        self.assertFalse(any(e.startswith("strip") for e in self.github.events))

    def test_an_extension_moves_the_deadline_the_issue_shows(self) -> None:
        pause.command_pause(FLEET, ["laptop"], NOW)
        later = NOW + timedelta(hours=1)
        pause.command_pause(FLEET, ["laptop"], later)
        body = self.github.issues[1]["body"]
        self.assertIn("is paused until 2026-08-26T04:30:00Z.", body)
        self.assertNotIn("2026-08-26T03:30:00Z", body)

    def test_a_host_no_runner_names_is_an_error_and_writes_nothing(self) -> None:
        self.assertEqual(pause.command_pause(FLEET, ["nobody"], NOW), 1)
        self.assertEqual(self.github.issues, {})

    def test_status_reports_a_live_window_with_its_own_exit_code(self) -> None:
        self.assertEqual(pause.command_status(FLEET, "laptop", NOW), 0)
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.assertEqual(
            pause.command_status(FLEET, "laptop", NOW), pause.PAUSED_STATUS
        )
        self.assertEqual(pause.command_status(FLEET, "other", NOW), 0)

    def test_an_unreadable_lease_fails_the_reconcile(self) -> None:
        # It may name a host stripped with nothing able to restore it.
        pause.command_pause(FLEET, ["laptop"], NOW)
        self.github.issues[1]["body"] = "<!-- runner-pause-lease:{broken -->"
        self.assertEqual(pause.command_reconcile(FLEET, NOW), 1)
        self.assertEqual(pause.command_status(FLEET, "other", NOW), 1)


class TestFromPython(AgainstFakeGitHub):
    """A caller that binds the package to its fleet imports only the root.

    Every name the README's "Or from Python" section offers is reached through
    the package root here, so a name the root stops exporting fails this
    rather than the caller's first run.
    """

    def test_a_pause_read_back_and_resumed_through_the_root(self) -> None:
        fleet = library.Fleet(
            repo="owner/name", host_label_prefix="host:", keep_label_prefixes=("vm:",)
        )
        # What a caller checks of its binding: which labels a pause takes off.
        runner = library.Runner(2, "laptop-b", ("pool-b", "host:laptop", "vm:laptop-1"))
        self.assertEqual(library.routing_labels(fleet, runner), ("pool-b",))

        local = NOW.astimezone(timezone(timedelta(hours=13)))
        self.assertNotEqual(local.date(), NOW.date())
        self.assertEqual(library.command_pause(fleet, ["laptop"], local), 0)
        self.assertEqual(
            library.command_status(fleet, "laptop", NOW), library.PAUSED_STATUS
        )
        self.assertIn(library.LEASE_LABEL, self.github.issues[1]["labels"])
        leases, unreadable = library.tracked_leases(fleet)
        lease = library.lease_for(fleet, "laptop")
        self.assertIsInstance(lease, library.Lease)
        assert lease is not None
        self.assertEqual((leases, unreadable), ([lease], 0))
        self.assertEqual(lease.expires_at, library.window_expiry(NOW, lease.opened_at))
        self.assertEqual(library.format_time(lease.expires_at), "2026-08-26T03:30:00Z")
        self.assertFalse(library.needs_restore(lease, NOW))

        # Closing the issue ends the window, but the capture still owns the
        # restore until reconciliation removes its label.
        self.github.issues[1]["state"] = "closed"
        self.assertIsNone(library.lease_for(fleet, "laptop"))
        self.assertEqual(
            library.tracked_leases(fleet), ([replace(lease, closed=True)], 0)
        )

        self.assertEqual(library.command_resume(fleet, ["laptop"], NOW), 0)
        self.assertEqual(self.labels(2), ["host:laptop", "vm:laptop-1", "pool-b"])
        self.assertEqual(library.command_reconcile(fleet, NOW), 0)
        self.assertEqual(library.command_status(fleet, "laptop", NOW), 0)

    def test_a_clock_change_does_not_extend_the_pause(self) -> None:
        # Adding the window to local wall time would include the repeated hour.
        local = datetime(2026, 11, 1, 0, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        expected = datetime(2026, 11, 1, 11, 30, tzinfo=UTC)
        self.assertEqual(library.window_expiry(local, local), expected)
        self.assertEqual(library.command_pause(FLEET, ["laptop"], local), 0)
        self.assertEqual(self.github.lease(1).expires_at, expected)

    def test_a_lease_expires_during_the_repeated_hour(self) -> None:
        # The second 01:15 comes after the first 01:45 in elapsed time.
        local_zone = ZoneInfo("America/Los_Angeles")
        opened_at = datetime(2026, 11, 1, 0, 30, tzinfo=local_zone)
        expires_at = opened_at.replace(hour=1, minute=45)
        now = opened_at.replace(hour=1, minute=15, fold=1)
        lease = library.Lease("laptop", opened_at, expires_at, (), True)

        self.assertTrue(library.needs_restore(lease, now))


def bound_of(call: dict[str, Any]) -> float | None:
    """The timeout a `subprocess.run` call passed, refusing one that is not a
    finite positive number of seconds: that is no bound at all."""
    timeout = call.get("timeout")
    if timeout is not None:
        assert isinstance(timeout, int | float) and 0 < timeout < float("inf")
    return timeout


class TestStalledGh(unittest.TestCase):
    """A `gh` call that never answers. A caller may hold a fleet-wide lock while
    it reads, and would hold it for as long as an unbounded read stalls. A
    write is the opposite case: killing gh does not cancel a mutation GitHub
    already received, so a write given up on could land after a later one."""

    @staticmethod
    def stall(command: list[str], **call: Any) -> Any:
        """Stall a call that set a bound until that bound; hang one that did not."""
        timeout = bound_of(call)
        if timeout is None:
            raise AssertionError(f"unbounded call would hang: {command}")
        raise subprocess.TimeoutExpired(command, timeout)

    def test_a_stalled_lease_read_fails_status_and_names_the_read(self) -> None:
        with (
            mock.patch("subprocess.run", side_effect=self.stall),
            self.assertRaisesRegex(library.GhTimeout, r"issues.*no answer within"),
        ):
            library.command_status(FLEET, "h", NOW)

    def test_a_stalled_issue_read_fails_and_names_the_read(self) -> None:
        with (
            mock.patch("subprocess.run", side_effect=self.stall),
            self.assertRaisesRegex(library.GhTimeout, r"issues/7.*no answer within"),
        ):
            pause.issue_api(["repos/owner/name/issues/7", "--jq", "."], "GET")

    def test_a_stalled_registry_read_fails_and_names_the_read(self) -> None:
        with (
            mock.patch("subprocess.run", side_effect=self.stall),
            self.assertRaisesRegex(library.GhTimeout, r"runners.*no answer within"),
        ):
            labels.fetch_runner_payloads(FLEET)

    def test_writes_are_never_given_a_timeout(self) -> None:
        # Every kind of write this package sends: a label POST and DELETE, an
        # issue created by `-f` fields with no method or by an explicit POST,
        # an outcome comment, a PATCH, and the lease label's DELETE. Any of
        # them given up on could still land after a later operation.
        calls: list[float | None] = []

        def run(command: list[str], **call: Any) -> Any:
            calls.append(bound_of(call))
            return subprocess.CompletedProcess(command, 0, "{}", "")

        runner = Runner(1, "a", ("pool",))
        with mock.patch("subprocess.run", side_effect=run):
            labels.restore_labels(FLEET, [runner])
            labels.strip_routing(FLEET, [runner])
            pause.issue_api(["repos/owner/name/issues", "-f", "title=t"])
            pause.issue_api(["repos/owner/name/issues", "-f", "title=t"], "POST")
            pause.issue_api(["repos/owner/name/issues/7/comments", "-f", "b=c"], "POST")
            pause.issue_api(["repos/owner/name/issues/7", "-f", "a=b"], "PATCH")
            pause.issue_api(
                ["repos/owner/name/issues/7/labels/runner-pause"], "DELETE", True
            )
        self.assertEqual(calls, [None] * 7)


class TestPythonValidation(unittest.TestCase):
    def test_fleet_rejects_an_empty_repository_or_prefix(self) -> None:
        # Every label matches an empty prefix, which could confirm an
        # ineffective pause with the runner still routing.
        with self.assertRaises(ValueError):
            library.Fleet(repo="", host_label_prefix="host:")
        with self.assertRaises(ValueError):
            library.Fleet(repo="owner/name", host_label_prefix="")
        with self.assertRaises(ValueError):
            library.Fleet(
                repo="owner/name", host_label_prefix="host:", keep_label_prefixes=("",)
            )

    def test_fleet_repr_keeps_the_admin_token_out_of_logs(self) -> None:
        fleet = library.Fleet(
            repo="owner/name", host_label_prefix="host:", admin_token="sample-secret"
        )
        self.assertNotIn("sample-secret", repr(fleet))

    def test_pause_and_resume_reject_invalid_hosts_before_calling_github(self) -> None:
        # A string can select individual letters or another host by substring.
        # An empty sequence would reconcile other hosts without touching a target.
        with mock.patch("subprocess.run", side_effect=AssertionError("called GitHub")):
            for command in (library.command_pause, library.command_resume):
                with self.subTest(command=command.__name__):
                    with self.assertRaises(TypeError):
                        command(FLEET, "build-1", NOW)
                    with self.assertRaises(ValueError):
                        command(FLEET, [], NOW)

    def test_commands_reject_naive_time_before_calling_github(self) -> None:
        # A naive time cannot be compared with the UTC expiry read from a lease.
        naive = NOW.replace(tzinfo=None)
        with mock.patch("subprocess.run", side_effect=AssertionError("called GitHub")):
            with self.assertRaises(ValueError):
                library.command_pause(FLEET, ["laptop"], naive)
            with self.assertRaises(ValueError):
                library.command_resume(FLEET, ["laptop"], naive)
            with self.assertRaises(ValueError):
                library.command_reconcile(FLEET, naive)
            with self.assertRaises(ValueError):
                library.command_status(FLEET, "laptop", naive)


if __name__ == "__main__":
    unittest.main()
