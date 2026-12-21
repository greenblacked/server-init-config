#!/usr/bin/env python3
import fcntl
import json
import os
from pathlib import Path
import runpy
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
update = runpy.run_path(str(ROOT / "runner/scripts/h2ci-maintenance"))["update"]
daily = update.__globals__["daily"]
notify = runpy.run_path(str(ROOT / "runner/scripts/h2ci-telegram-notify"))
render = notify["daily_maintenance"]
G = update.__globals__


class MaintenanceTests(unittest.TestCase):
    def test_update_outcomes(self):
        package = "Updated kernel-core.aarch64 6.12-2"
        inventory = [b"old rpm"]
        cases = [(0, None, [], inventory, inventory, "unchanged"),
                 (0, None, [], inventory, [b"new rpm"], "unverified"),
                 (0, None, [], None, None, "unverified"),
                 (0, True, [package], inventory, [b"new rpm"], "applied"),
                 (1, False, [package], inventory, [b"new rpm"], "partial"),
                 (1, None, [], inventory, inventory, "failed"),
                 (0, False, [], inventory, inventory, "unverified")]
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result"
            locks = tuple(str(Path(directory) / name) for name in ("engine", "server"))
            state = Path(directory) / "state"
            for rc, complete, packages, before, after, outcome in cases:
                with self.subTest(outcome=outcome), patch.dict(update.__globals__, {
                    "UPDATE_RESULT": result, "HEALTH_STATE": state, "LOCKS": locks, "run": lambda *_: rc,
                    "rpm_inventory": iter((before, after)).__next__,
                    "transaction": lambda _: (complete, packages), "reboot_status": lambda: "unknown",
                }):
                    self.assertEqual(update(), int(outcome not in {"unchanged", "applied"}))
                    recorded = json.loads(result.read_text())
                    self.assertEqual((recorded["update"], recorded["packages"]), (outcome, packages))
                    self.assertIn(f"outcome={outcome} reboot=unknown", state.read_text())
                    self.assertEqual(state.stat().st_mode & 0o777, 0o644)
            with open(locks[0], "a") as lock, patch.dict(update.__globals__, {
                "UPDATE_RESULT": result, "HEALTH_STATE": state, "LOCKS": locks,
                "run": lambda *_: self.fail("busy updater executed DNF"),
            }):
                fcntl.flock(lock, fcntl.LOCK_EX)
                state.write_text("time=1 outcome=applied reboot=required changes=3\n")
                self.assertEqual(update(), 75)
                self.assertEqual(json.loads(result.read_text())["update"], "busy")
                self.assertEqual(state.read_text(), "time=1 outcome=applied reboot=required changes=3\n",
                                 "a run that never reached DNF must not overwrite the outcome that gates the night reboot")
                with patch.dict(update.__globals__, {"HEALTH_STATE": state}):
                    self.assertIs(update.__globals__["last_update_ok"](), True)

    def test_sequence_and_stale_results(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            result, report, freshness, receipt = (
                path / name for name in ("result", "report", "freshness", "delivery"))
            for stale in (False, True):
                calls = []

                def run(*args):
                    calls.append(args[-1])
                    if len(calls) == 1:
                        result.write_text(json.dumps({"update": "unchanged", "packages": [],
                                                      "reboot": "not needed", "finished_ns": 9 if stale else 11}))
                    if len(calls) == 2:
                        if stale:
                            return 1
                        freshness.write_text("{}")
                    if len(calls) == 3:
                        receipt.write_text(json.dumps({"run_id": json.loads(report.read_text())["run_id"],
                                                       "message_id": 19}))
                    return 0

                with patch.dict(daily.__globals__, {"UPDATE_RESULT": result, "DAILY_REPORT": report,
                                                   "FRESH_REPORT": freshness, "DELIVERY_RECEIPT": receipt,
                                                   "run": run}):
                    with patch.object(daily.__globals__["time"], "monotonic_ns", return_value=10):
                        self.assertEqual(daily(), int(stale))
                self.assertEqual(calls, ["h2ci-server-update.service", "server-freshness.service",
                                         "h2ci-telegram-notify@daily.service"])
                recorded = json.loads(report.read_text())
                self.assertEqual(recorded["update"], "failed" if stale else "unchanged")
                self.assertEqual(recorded["freshness"], "failed" if stale else "refreshed")

    def test_start_success_without_current_receipt_is_not_delivery(self):
        deliver = update.__globals__["deliver"]
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report"
            receipt = Path(directory) / "delivery"
            with patch.dict(deliver.__globals__, {
                "DAILY_REPORT": report, "DELIVERY_RECEIPT": receipt, "run": lambda *_: 0,
            }):
                self.assertFalse(deliver({}))
                old_id = json.loads(report.read_text())["run_id"]
                receipt.write_text(json.dumps({"run_id": old_id, "message_id": 19}))
                self.assertFalse(deliver({}))

    def test_health_uses_managed_status_and_marks_stale_reboot_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            legacy = Path(directory) / "legacy"
            legacy.mkdir()
            (legacy / "state").write_text("time=1 updates=999 reboot=1 updated=1 uresult=ok\n")
            for age, expected in ((10, "unchanged (0 package changes recorded); reboot: not needed"),
                                  (140000, "stale (last managed update")):
                state.write_text(f"time={int(time.time()) - age} outcome=unchanged reboot=not-needed changes=0\n")
                output = subprocess.check_output(
                    ["bash", str(ROOT / "common/health"), "--brief", "--no-color"], text=True,
                    env={**os.environ, "HEALTH_REEXEC": "1", "H2CI_UPDATE_STATUS_FILE": str(state),
                         "SERVER_UPDATE_STATE": str(legacy)},
                    timeout=10,
                )
                self.assertIn(expected, output)
                self.assertNotIn("999 update(s) pending", output)
                if age > 129600:
                    self.assertIn("reboot: unknown", output)

    def test_dnf_history_uses_only_tagged_completed_items(self):
        query = update.__globals__["transaction"]
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "history.sqlite"
            with sqlite3.connect(db) as connection:
                connection.executescript("""
                    CREATE TABLE trans(id, state, comment);
                    CREATE TABLE trans_item(trans_id, item_id, action, state);
                    CREATE TABLE rpm(item_id, name, epoch, version, release, arch);
                    INSERT INTO trans VALUES (1, 1, 'wanted'), (2, 1, 'unrelated');
                    INSERT INTO trans_item VALUES (1, 1, 6, 1), (1, 2, 7, 1),
                        (1, 3, 1, 2), (2, 3, 1, 1);
                    INSERT INTO rpm VALUES (1, 'example', 2, '3', '4', 'aarch64'),
                        (2, 'example', 2, '2', '4', 'aarch64'), (3, 'other', 0, '1', '1', 'noarch');
                """)
            try:
                import libdnf
            except ImportError:
                enums = SimpleNamespace(
                    TransactionItemAction_INSTALL=1, TransactionItemAction_DOWNGRADE=2,
                    TransactionItemAction_OBSOLETE=4, TransactionItemAction_OBSOLETED=5,
                    TransactionItemAction_UPGRADE=6, TransactionItemAction_REMOVE=8,
                    TransactionItemAction_REINSTALL=9, TransactionItemState_DONE=1,
                    TransactionState_DONE=1,
                )
                libdnf = SimpleNamespace(transaction=enums)
            with patch.dict(sys.modules, {"libdnf": libdnf}):
                self.assertEqual(query("wanted", db), (True, ["Updated example.aarch64 2:3-4"]))
                self.assertEqual(query("missing", db), (None, []))

    def test_reboot_probe_distinguishes_generic_failure(self):
        probe = update.__globals__["reboot_status"]
        for rc, output, expected in ((1, "Reboot is required", "required"),
                                     (0, "Reboot should not be necessary.", "not needed"),
                                     (1, "", "unknown"), (0, "", "unknown")):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], rc, output, "")):
                self.assertEqual(probe(), expected)

    def test_missing_runtime_directory_is_a_message_not_a_traceback(self):
        main = update.__globals__["main"]
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "run" / "x"
            for command, name, unit in (("update", "UPDATE_RESULT", "h2ci-server-update.service"),
                                        ("daily", "DAILY_REPORT", "h2ci-daily-maintenance.service"),
                                        ("test", "DAILY_REPORT", "h2ci-daily-maintenance.service")):
                calls = []
                with self.subTest(command=command), patch.object(os, "geteuid", return_value=0), \
                     patch.object(sys, "argv", ["h2ci-maintenance", command]), \
                     patch.dict(main.__globals__, {name: missing / "file.json", "update": lambda: calls.append("update"),
                                                   "daily": lambda test=False: calls.append("daily")}), \
                     patch("sys.stderr") as stderr:
                    self.assertEqual(main(), 2)
                text = "".join(call.args[0] for call in stderr.write.call_args_list)
                self.assertIn(f"systemctl start {unit}", text)
                self.assertEqual(calls, [])
            (Path(directory) / "run" / "x").mkdir(parents=True)
            with patch.object(os, "geteuid", return_value=0), patch.object(sys, "argv", ["h2ci-maintenance", "update"]), \
                 patch.dict(main.__globals__, {"UPDATE_RESULT": missing / "file.json", "update": lambda: 0}):
                self.assertEqual(main(), 0)

    def test_telegram_summary(self):
        lines, actions = render({"update": "unchanged", "reboot": "not needed", "freshness": "refreshed"})
        self.assertEqual(actions, [])
        self.assertIn("Updates: none · Reboot: not needed · Freshness: refreshed", lines)
        lines, actions = render({"update": "partial", "packages": ["example"] * 9, "reboot": "unknown"})
        self.assertIn("- +3 more (see DNF history)", lines)
        self.assertIn("Reboot: unknown", lines)
        self.assertEqual(len(actions), 3)


GITLAB, GITHUB = "gitlab-runner.service", "github-runner-ctl.service"
CLEANUP = "runner-weekly-cleanup.service"


class RebootTests(unittest.TestCase):
    """The night reboot window with everything outside the script replaced: no systemctl, docker, dnf or rpm runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))    # reboot_window() installs a handler
        self.dir = Path(self.tmp.name)
        (self.dir / "window").mkdir()
        self.runs, self.sent, self.clock = [], [], [0]
        self.counts = [(0, 0)]
        self.stopped = set()
        self.reboot_saw_flag = None
        self.reboot_survived = False        # True: the host stays up after the reboot request
        self.reboot_requested = False
        self.stopping = False               # what `systemctl is-system-running` says: True once the host shuts down
        self.lock_held_at_reboot = None
        self.overrides = {
            "REBOOT_STATE": self.dir / "state.json", "WINDOW_DIR": self.dir / "window",
            "GITHUB_DRAIN_FLAG": self.dir / "window" / "github-drain", "WINDOW_REPORT": self.dir / "window" / "report.json",
            "WINDOW_RECEIPT": self.dir / "window" / "delivery.json", "ENGINE_HELD": self.dir / "held",
            "LOCKS": tuple(str(self.dir / name) for name in ("engine.lock", "server.lock")),
            "CLEANUP_LOCK": str(self.dir / "cleanup.lock"), "system_stopping": lambda: self.stopping,
            "auto_reboot_setting": lambda: "on", "boot_id": lambda: "boot-1", "running_kernel": lambda: "6.12.0-1.el10",
            "newest_kernel": lambda: "6.12.0-2.el10", "reboot_status": lambda: "required", "last_update_ok": lambda: True,
            "unit_state": self.unit_state, "ci_job_counts": self.job_counts, "ensure_graceful_stop": lambda: True,
            "run": self.run_stub, "send_report": self.send_stub,
            "sleep": self.sleep, "monotonic": lambda: self.clock[0],
        }

    def unit_state(self, unit):
        return "inactive" if unit in self.stopped or unit == CLEANUP else "active"

    def job_counts(self):
        return self.counts.pop(0) if len(self.counts) > 1 else self.counts[0]

    def sleep(self, seconds):
        if self.reboot_requested and not self.reboot_survived:
            self.stopping = True        # the shutdown ends the unit with SIGTERM, which the window turns into exit 0
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        self.clock[0] += seconds

    def cleanup_lock_is_held(self):
        with open(self.overrides["CLEANUP_LOCK"], "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def run_stub(self, *args):
        self.runs.append(args[2:])      # without the systemctl path and --no-ask-password
        if args[-2:] in (("stop", GITLAB), ("stop", GITHUB)):
            self.stopped.add(args[-1])
        if "reboot" in args:
            self.reboot_saw_flag = G["GITHUB_DRAIN_FLAG"].exists()
            self.lock_held_at_reboot = self.cleanup_lock_is_held()
            self.reboot_requested = True
        return 0

    def send_stub(self, event, report, receipt, payload):
        self.sent.append((event, payload))
        return True

    def window(self, **extra):
        with patch.dict(G, {**self.overrides, **extra}):
            try:
                return G["reboot_window"]()
            except SystemExit as exit:
                return exit.code

    def state(self):
        return json.loads((self.dir / "state.json").read_text())

    def write_state(self, **state):
        (self.dir / "state.json").write_text(json.dumps({"version": 1, **state}))

    def test_drains_ci_then_reboots_in_order(self):
        self.counts = [(1, 0), (1, 0), (0, 0)]
        self.assertEqual(self.window(), 0)
        self.assertEqual(self.runs, [("--no-block", "stop", GITLAB), ("stop", GITHUB), ("--no-block", "reboot")])
        self.assertTrue(self.reboot_saw_flag, "the GitHub drain flag exists when the reboot is requested")
        self.assertTrue(self.lock_held_at_reboot, "the cleanup lock is held until the reboot is requested")
        self.assertFalse(self.cleanup_lock_is_held(), "and released when the run ends")
        self.assertEqual([event for event, _ in self.sent], ["reboot"])
        self.assertEqual(self.sent[0][1], {"kind": "rebooting", "running_kernel": "6.12.0-1.el10",
                                           "expected_kernel": "6.12.0-2.el10"})
        state = self.state()
        self.assertEqual(state["last_outcome"], "rebooting")
        self.assertEqual(state["pending"]["boot_id"], "boot-1")
        self.assertEqual(state["pending"]["expected_kernel"], "6.12.0-2.el10")
        self.assertGreater(state["last_attempt"], 0)

    def test_jobs_still_running_after_30_minutes_skip_and_restore(self):
        self.counts = [(1, 0)]
        self.assertEqual(self.window(), 0)
        self.assertEqual(self.clock[0] >= 1800, True)
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertIn(("--no-block", "start", GITLAB), self.runs)
        self.assertNotIn(("--no-block", "start", GITHUB), self.runs, "the controller was never stopped")
        self.assertFalse((self.dir / "window" / "github-drain").exists())
        self.assertEqual(self.sent, [("reboot", {"kind": "skipped", "reason": "jobs", "gitlab_jobs": 1, "github_jobs": 0})])
        state = self.state()
        self.assertEqual((state["last_outcome"], state.get("pending")), ("skipped-jobs", None))
        self.assertGreater(state["last_attempt"], 0)

    def test_job_that_appears_after_the_controller_stopped_restores_everything(self):
        self.counts = [(0, 0), (0, 0), (0, 1)]
        self.stopped.add(GITLAB)
        self.assertEqual(self.window(), 0)
        self.assertIn(("--no-block", "start", GITHUB), self.runs)
        self.assertEqual(self.sent[0][1]["reason"], "jobs")
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertEqual(self.clock[0], G["DRAIN_POLL"], "the drain waits one poll after stopping the controller")

    def test_runners_that_are_restarting_are_drained_too(self):
        for unit, expected in ((GITLAB, ("--no-block", "stop", GITLAB)), (GITHUB, ("stop", GITHUB))):
            with self.subTest(unit=unit):
                self.runs.clear()
                self.stopped.clear()
                self.reboot_saw_flag = None
                self.reboot_requested = False
                (self.dir / "state.json").unlink(missing_ok=True)       # one attempt per night otherwise
                self.stopped.update({GITLAB, GITHUB} - {unit})
                self.counts = [(0, 0)]
                states = lambda name: "inactive" if name in self.stopped or name == CLEANUP else "activating"
                self.assertEqual(self.window(unit_state=states, ensure_graceful_stop=lambda: True), 0)
                self.assertIn(expected, self.runs)
                self.assertLess(self.runs.index(expected), self.runs.index(("--no-block", "reboot")))
                self.assertTrue(self.reboot_saw_flag, "the drain flag exists although the controller is not active")

    def test_a_runner_that_comes_back_before_the_reboot_blocks_it(self):
        self.assertEqual(self.window(unit_state=lambda name: "activating" if name == GITHUB else "inactive"), 0)
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertEqual(self.sent[0][1], {"kind": "skipped", "reason": "runner-restarted"})
        self.assertEqual(self.state()["last_outcome"], "skipped-runner-restarted")
        self.assertIn(("--no-block", "start", GITHUB), self.runs)

    def test_weekly_cleanup_that_is_running_blocks_the_reboot(self):
        self.assertEqual(self.window(unit_state=lambda name: "activating" if name == CLEANUP else
                                     ("inactive" if name in self.stopped else "active")), 0)
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertEqual(self.sent[0][1], {"kind": "skipped", "reason": "cleanup"})
        self.assertEqual(self.state()["last_outcome"], "skipped-cleanup")
        self.assertIn(("--no-block", "start", GITLAB), self.runs)

    def test_a_reboot_that_does_not_happen_restores_the_runners(self):
        self.reboot_survived = True
        self.assertEqual(self.window(), 1)
        self.assertGreaterEqual(self.clock[0], 600)
        self.assertIn(("--no-block", "reboot"), self.runs)
        self.assertEqual(self.sent[-1], ("reboot", {"kind": "skipped", "reason": "not-rebooted"}))
        self.assertIn(("--no-block", "start", GITLAB), self.runs)
        self.assertIn(("--no-block", "start", GITHUB), self.runs)
        self.assertFalse((self.dir / "window" / "github-drain").exists())
        state = self.state()
        self.assertEqual((state["last_outcome"], state["pending"]), ("not-rebooted", None))

    def test_failed_or_unknown_update_never_reboots(self):
        self.assertEqual(self.drain_must_not_run(last_update_ok=lambda: False), 0)
        self.assertEqual(self.sent[0][1], {"kind": "skipped", "reason": "update"})
        self.assertEqual(self.state()["last_outcome"], "skipped-update")
        health = self.dir / "health"
        for text, expected in (("time=1 outcome=applied reboot=required changes=3\n", True),
                               ("time=1 outcome=unchanged reboot=required changes=0\n", True),
                               ("time=1 outcome=partial reboot=required changes=2\n", False),
                               ("time=1 outcome=unverified reboot=required changes=?\n", False),
                               ("time=1 outcome=failed reboot=unknown changes=?\n", False), ("", False)):
            health.write_text(text)
            with patch.dict(G, {"HEALTH_STATE": health}):
                self.assertIs(G["last_update_ok"](), expected, text)
        with patch.dict(G, {"HEALTH_STATE": self.dir / "absent"}):
            self.assertIs(G["last_update_ok"](), False)

    def sigterm_in_the_drain(self, stopping):
        calls = []

        def counts():
            calls.append(1)
            if len(calls) == 2:         # the first call is the check before anything is touched; this one is inside the drain loop
                self.stopping = stopping
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            return (1, 0)

        return self.window(ci_job_counts=counts)

    def test_sigterm_during_the_drain_restores_the_runners(self):
        self.assertEqual(self.sigterm_in_the_drain(stopping=False), 143, "an operator's SIGTERM is a failure")
        self.assertIn(("--no-block", "stop", GITLAB), self.runs)
        self.assertIn(("--no-block", "start", GITLAB), self.runs, "the runner that the drain stopped is started again")
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertFalse((self.dir / "window" / "github-drain").exists(), "the drain flag is removed")
        self.assertEqual(self.sent, [])
        self.assertFalse(self.cleanup_lock_is_held())

    def test_sigterm_of_the_host_shutdown_leaves_the_runners_alone(self):
        self.assertEqual(self.sigterm_in_the_drain(stopping=True), 0)
        self.assertEqual([call for call in self.runs if "start" in call], [], "nothing is started while the host shuts down")
        self.assertNotIn(("--no-block", "reboot"), self.runs)

    def test_sigterm_after_the_reboot_request_that_is_not_the_shutdown_restores(self):
        def sleep(seconds):
            if self.reboot_requested:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)      # `systemctl stop h2ci-reboot-window.service`
            self.clock[0] += seconds

        self.assertEqual(self.window(sleep=sleep), 143)
        self.assertIn(("--no-block", "reboot"), self.runs)
        self.assertIn(("--no-block", "start", GITLAB), self.runs)
        self.assertIn(("--no-block", "start", GITHUB), self.runs)
        self.assertFalse((self.dir / "window" / "github-drain").exists())

    def test_sigterm_during_the_reboot_request_of_the_shutdown_is_no_failure(self):
        original = self.run_stub

        def run(*args):
            code = original(*args)
            if "reboot" in args:
                self.stopping = True
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)      # the shutdown starts before systemctl returns
            return code

        self.assertEqual(self.window(run=run), 0)
        self.assertEqual([call for call in self.runs if "start" in call], [])

    def test_a_reboot_request_that_cannot_run_restores_and_fails(self):
        def run(*args):
            if "reboot" in args:
                raise OSError("cannot fork")
            return self.run_stub(*args)

        self.assertEqual(self.window(run=run), 1)
        self.assertFalse(self.reboot_requested)
        self.assertIn(("--no-block", "start", GITLAB), self.runs)
        self.assertIn(("--no-block", "start", GITHUB), self.runs)
        self.assertFalse((self.dir / "window" / "github-drain").exists())
        state = self.state()
        self.assertEqual((state["last_outcome"], state["pending"]), ("failed", None))

    def test_cleanup_lock_that_is_taken_blocks_the_reboot(self):
        # the unit looks idle (the cleanup started outside it, or after the unit check): only the lock tells
        with open(self.overrides["CLEANUP_LOCK"], "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.window(), 0)
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertEqual(self.sent, [("reboot", {"kind": "skipped", "reason": "cleanup"})])
        self.assertEqual(self.state()["last_outcome"], "skipped-cleanup")
        self.assertIn(("--no-block", "start", GITLAB), self.runs)

    def test_runner_that_has_not_stopped_is_its_own_reason(self):
        self.assertEqual(self.window(unit_state=lambda name: "deactivating" if name == GITLAB else "inactive"), 0)
        self.assertGreaterEqual(self.clock[0], 1800)
        self.assertNotIn(("--no-block", "reboot"), self.runs)
        self.assertEqual(self.sent, [("reboot", {"kind": "skipped", "reason": "runner-stopping"})])
        self.assertEqual(self.state()["last_outcome"], "skipped-runner-stopping")
        self.assertIn(("--no-block", "start", GITLAB), self.runs)

    def test_pending_recovery_does_not_depend_on_the_setting(self):
        stale = {"boot_id": "boot-1", "expected_kernel": "k", "running_kernel": "k", "time": int(time.time()) - 7200}
        for setting, held, started in (("off", False, [("--no-block", "start", GITHUB), ("--no-block", "start", GITLAB)]),
                                       ("invalid", False, [("--no-block", "start", GITHUB), ("--no-block", "start", GITLAB)]),
                                       ("off", True, [])):     # a hold: the engine updater restarts both after its own gate
            with self.subTest(setting=setting, held=held):
                self.runs.clear()
                self.sent.clear()
                self.write_state(pending=stale, last_outcome="rebooting")
                (self.dir / "window" / "github-drain").write_text("")
                (self.dir / "held").unlink(missing_ok=True)
                if held:
                    (self.dir / "held").write_text("reason=x\n")
                self.assertEqual(self.drain_must_not_run(auto_reboot_setting=lambda: setting), 0)
                self.assertEqual([call for call in self.runs if "start" in call], started)
                self.assertFalse((self.dir / "window" / "github-drain").exists())
                self.assertEqual(self.sent, [("reboot", {"kind": "skipped", "reason": "not-rebooted-held" if held else "not-rebooted"})])
                state = self.state()
                self.assertEqual((state["last_outcome"], state["pending"]), ("not-rebooted", None))

    def test_docker_error_skips_before_touching_anything(self):
        self.counts = [None]
        self.assertEqual(self.window(), 0)
        self.assertEqual([run for run in self.runs if "stop" in run], [])
        self.assertEqual(self.sent[0][1]["reason"], "docker")
        self.assertEqual(self.state()["last_outcome"], "skipped-docker")

    def test_graceful_stop_not_possible_skips_before_touching_anything(self):
        self.assertEqual(self.window(ensure_graceful_stop=lambda: False), 0)
        self.assertEqual([run for run in self.runs if "stop" in run], [])
        self.assertEqual(self.sent[0][1]["reason"], "graceful-stop")

    def test_an_error_while_draining_still_restores_the_runners(self):
        def broken(touched, stack):
            touched["gitlab"] = True
            G["GITHUB_DRAIN_FLAG"].write_text("")
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.window(drain=broken)
        self.assertIn(("--no-block", "start", GITLAB), self.runs)
        self.assertFalse((self.dir / "window" / "github-drain").exists())

    def test_failed_reboot_request_restores_and_fails(self):
        original = self.run_stub
        self.assertEqual(self.window(run=lambda *a: (original(*a), 1 if "reboot" in a else 0)[1]), 1)
        self.assertIn(("--no-block", "start", GITLAB), self.runs)
        state = self.state()
        self.assertEqual((state["last_outcome"], state["pending"]), ("failed", None))

    def drain_must_not_run(self, **extra):
        return self.window(drain=lambda touched, stack: self.fail("drained although a guard applies"), **extra)

    def test_guards_never_drain(self):
        self.assertEqual(self.drain_must_not_run(auto_reboot_setting=lambda: "off"), 0)
        self.assertEqual(self.drain_must_not_run(auto_reboot_setting=lambda: "invalid"), 0)
        self.assertEqual(self.drain_must_not_run(reboot_status=lambda: "not needed"), 0)
        self.assertEqual(self.state()["last_outcome"], "not-needed")
        self.assertEqual(self.drain_must_not_run(reboot_status=lambda: "unknown"), 0)
        self.assertEqual(self.state()["last_outcome"], "unknown")
        self.write_state(last_attempt=int(time.time()) - 3600)
        self.assertEqual(self.drain_must_not_run(), 0)           # one attempt per night
        self.write_state(paused_kernel="6.12.0-2.el10")
        self.assertEqual(self.drain_must_not_run(), 0)
        self.assertEqual(self.state()["last_outcome"], "paused")
        self.write_state()
        (self.dir / "held").write_text("reason=x\n")
        self.assertEqual(self.drain_must_not_run(), 0)
        self.assertEqual(self.sent[-1][1], {"kind": "skipped", "reason": "held"})
        (self.dir / "held").unlink()
        self.write_state(last_outcome="x")
        self.assertEqual(self.drain_must_not_run(), 1)           # an invalid state file refuses the reboot
        self.assertEqual(self.runs, [])

    def test_a_newer_kernel_lifts_the_pause(self):
        self.write_state(paused_kernel="6.12.0-1.el10", last_outcome="paused")
        self.assertEqual(self.window(), 0)
        self.assertIsNone(self.state()["paused_kernel"])
        self.assertIn(("--no-block", "reboot"), self.runs)

    def test_busy_maintenance_lock_skips(self):
        with open(self.overrides["LOCKS"][1], "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.drain_must_not_run(), 0)
        self.assertEqual(self.sent[0][1], {"kind": "skipped", "reason": "busy"})
        self.assertEqual(self.state()["last_outcome"], "skipped-busy")

    def test_host_that_did_not_reboot_is_reported_once(self):
        self.write_state(pending={"boot_id": "boot-1", "expected_kernel": "k", "running_kernel": "k", "time": int(time.time()) - 60})
        self.assertEqual(self.drain_must_not_run(), 0)
        self.assertEqual(self.sent, [])
        self.write_state(pending={"boot_id": "boot-1", "expected_kernel": "k", "running_kernel": "k", "time": int(time.time()) - 7200})
        self.assertEqual(self.drain_must_not_run(), 0)
        self.assertEqual(self.sent[0][1], {"kind": "skipped", "reason": "not-rebooted"})
        self.assertEqual([run for run in self.runs if "start" in run], [("--no-block", "start", GITHUB), ("--no-block", "start", GITLAB)],
                         "the runners that the drain of the first night stopped start again")
        state = self.state()
        self.assertEqual((state["last_outcome"], state["pending"]), ("not-rebooted", None))
        self.write_state(pending={"boot_id": "boot-0", "expected_kernel": "k", "running_kernel": "k", "time": int(time.time()) - 60})
        self.assertEqual(self.drain_must_not_run(), 0)           # booted, the boot report has not run yet

    def test_graceful_stop_dropin(self):
        ensure = G["ensure_graceful_stop"]
        dropin = self.dir / "sub" / "graceful-stop.conf"
        shown = ["KillSignal=3\nTimeoutStopUSec=infinity\n"]
        runs = []
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        with patch.dict(G, {"GRACEFUL_DROPIN": dropin, "run": lambda *a: runs.append(a[2:]) or 0,
                            "capture": lambda *a, **k: shown[0]}):
            self.assertTrue(ensure())
            self.assertEqual(dropin.read_text(), "[Service]\nKillSignal=SIGQUIT\nTimeoutStopSec=infinity\n")
            self.assertEqual(dropin.stat().st_mode & 0o777, 0o644)
            self.assertEqual(dropin.parent.stat().st_mode & 0o777, 0o755, "not cut by the unit's UMask=0077")
            self.assertEqual(runs, [("daemon-reload",)])
            self.assertTrue(ensure())
            self.assertEqual(runs, [("daemon-reload",)], "an existing correct drop-in is not rewritten")
            shown[0] = "KillSignal=15\nTimeoutStopUSec=infinity\n"
            self.assertFalse(ensure())
            shown[0] = None
            self.assertFalse(ensure())

    def test_setting_file(self):
        setting = G["auto_reboot_setting"]
        me = os.getuid()
        path = self.dir / "h2ci-reboot.conf"
        self.assertEqual(setting(path, me), "on")
        for text, expected in (("AUTO_REBOOT=0\n", "off"), ("# comment\n\nAUTO_REBOOT=1\n", "on"), ("AUTO_REBOOT=2\n", "invalid"),
                               ("", "invalid"), ("AUTO_REBOOT=0\nAUTO_REBOOT=1\n", "invalid"), ("junk\n", "invalid"),
                               ("AUTO_REBOOT=0 # no\n", "invalid")):
            path.write_text(text)
            path.chmod(0o644)
            self.assertEqual(setting(path, me), expected, text)
        path.write_text("AUTO_REBOOT=0\n")
        path.chmod(0o666)
        self.assertEqual(setting(path, me), "invalid", "writable by others")
        path.chmod(0o644)
        self.assertEqual(setting(path, me + 1), "invalid", "not owned by root")
        link = self.dir / "link"
        link.symlink_to(path)
        self.assertEqual(setting(link, me), "invalid", "a symlink is not followed")

    def test_state_file_is_validated(self):
        load = G["load_reboot_state"]
        path = self.dir / "state.json"
        self.assertEqual(load(path), {})
        for text, valid in (('{"version": 1, "last_outcome": "paused"}', True), ("{", False), ("[]", False),
                            ('{"last_outcome": "other"}', False), ('{"last_outcome": []}', False), ('{"last_attempt": "x"}', False),
                            ('{"paused_kernel": "a b"}', False), ('{"pending": {"boot_id": "x"}}', False),
                            ('{"pending": {"boot_id": "b-1", "expected_kernel": "", "running_kernel": "k", "time": 1}}', True)):
            path.write_text(text)
            self.assertEqual(load(path) is not None, valid, text)

    def test_plan_for_the_daily_report(self):
        plan = G["reboot_plan"]
        state = {}
        env = {"auto_reboot_setting": lambda: "on", "load_reboot_state": lambda: state,
               "newest_kernel": lambda: "k2", "unit_state": lambda unit: "active", "last_update_ok": lambda: True}
        with patch.dict(G, env):
            self.assertEqual(plan(), ("scheduled", None))
            state["paused_kernel"] = "k2"
            self.assertEqual(plan(), ("paused", "k2"))
            state["paused_kernel"] = "k1"
            self.assertEqual(plan(), ("scheduled", None), "a newer kernel is not paused")
        with patch.dict(G, {**env, "unit_state": lambda unit: "inactive"}):
            self.assertEqual(plan(), ("timer-inactive", None))
        with patch.dict(G, {**env, "last_update_ok": lambda: False}):
            self.assertEqual(plan(), ("update-failed", None))
        with patch.dict(G, {**env, "auto_reboot_setting": lambda: "off"}):
            self.assertEqual(plan(), ("disabled", None))
        with patch.dict(G, {**env, "auto_reboot_setting": lambda: "invalid"}):
            self.assertEqual(plan(), ("config-invalid", None))
        with patch.dict(G, {**env, "load_reboot_state": lambda: None}):
            self.assertEqual(plan(), ("state-invalid", None))

    def test_daily_report_carries_the_plan_only_when_a_reboot_is_required(self):
        for reboot, expected in (("required", "scheduled"), ("not needed", None)):
            report = self.dir / f"report-{reboot}"
            freshness = self.dir / f"freshness-{reboot}"
            receipt = self.dir / "delivery"
            calls = []

            def run(*args):
                calls.append(args[-1])
                if len(calls) == 1:
                    (self.dir / "result").write_text(json.dumps({"update": "applied", "packages": ["Updated x.noarch 1-1"],
                                                                 "reboot": reboot, "finished_ns": 11}))
                if len(calls) == 2:
                    freshness.write_text("{}")
                if len(calls) == 3:
                    receipt.write_text(json.dumps({"run_id": json.loads(report.read_text())["run_id"], "message_id": 3}))
                return 0

            with patch.dict(G, {"UPDATE_RESULT": self.dir / "result", "DAILY_REPORT": report, "DELIVERY_RECEIPT": receipt,
                                "FRESH_REPORT": freshness, "run": run,
                                "reboot_plan": lambda: ("scheduled", None), "next_window": lambda: "Mon 03:30 Europe/Kyiv"}), \
                 patch.object(G["time"], "monotonic_ns", return_value=10):
                self.assertEqual(G["daily"](), 0)
            recorded = json.loads(report.read_text())
            self.assertEqual(recorded.get("reboot_plan"), expected)
            self.assertEqual(recorded.get("reboot_window"), "Mon 03:30 Europe/Kyiv" if expected else None)

    def test_missing_runtime_directories_are_messages(self):
        main = G["main"]
        for command, name, unit in (("reboot", "WINDOW_DIR", "h2ci-reboot-window.service"),
                                    ("boot-report", "BOOT_DIR", "h2ci-reboot-report.service")):
            calls = []
            with self.subTest(command=command), patch.object(os, "geteuid", return_value=0), \
                 patch.object(sys, "argv", ["h2ci-maintenance", command]), \
                 patch.dict(main.__globals__, {name: self.dir / "absent", "reboot_window": lambda: calls.append(1),
                                               "boot_report": lambda: calls.append(1)}), \
                 patch("sys.stderr") as stderr:
                self.assertEqual(main(), 2)
            self.assertIn(f"systemctl start {unit}", "".join(call.args[0] for call in stderr.write.call_args_list))
            self.assertEqual(calls, [])


class ParserTests(unittest.TestCase):
    """The functions that read command output, fed with recorded output through capture(): nothing else is replaced."""

    def with_capture(self, *outputs):
        calls = []
        queue = list(outputs)

        def capture(*args, **kwargs):
            calls.append(args)
            return queue.pop(0)

        return calls, patch.dict(G, {"capture": capture})

    def test_capture_returns_output_only_for_a_successful_command(self):
        capture = G["capture"]
        for done, expected in ((subprocess.CompletedProcess([], 0, "out\n", ""), "out\n"),
                               (subprocess.CompletedProcess([], 1, "partial\n", ""), None)):
            with patch.object(subprocess, "run", return_value=done):
                self.assertEqual(capture("/bin/x"), expected)
        for error in (OSError("missing"), subprocess.TimeoutExpired("x", 1)):
            with patch.object(subprocess, "run", side_effect=error):
                self.assertIsNone(capture("/bin/x"))

    def test_ci_job_counts_asks_for_each_label(self):
        calls, patched = self.with_capture("a1b2c3d4e5f6\nb1b2c3d4e5f6\n", "")
        with patched:
            self.assertEqual(G["ci_job_counts"](), (2, 0))
        self.assertEqual(calls, [("/usr/bin/docker", "ps", "-q", "--filter", "label=com.gitlab.gitlab-runner.managed=true"),
                                 ("/usr/bin/docker", "ps", "-q", "--filter", "label=io.server-init.github-runner=job")])
        calls, patched = self.with_capture("\n", "c1b2c3d4e5f6\n")
        with patched:
            self.assertEqual(G["ci_job_counts"](), (0, 1))
        calls, patched = self.with_capture(None)
        with patched:
            self.assertIsNone(G["ci_job_counts"](), "Docker that does not answer is never read as no jobs")
        self.assertEqual(len(calls), 1)
        calls, patched = self.with_capture("", None)
        with patched:
            self.assertIsNone(G["ci_job_counts"](), "an error for the GitHub label alone counts too")
        self.assertEqual(len(calls), 2)

    def test_job_labels_match_the_ones_the_runners_put_on_their_containers(self):
        controller = (ROOT / "runner/scripts/github-runner-ctl").read_text()
        self.assertIn("LABEL_JOB=io.server-init.github-runner ", controller)
        self.assertIn("io.server-init.github-runner=job", G["JOB_LABELS"])
        self.assertIn("com.gitlab.gitlab-runner.managed=true", G["JOB_LABELS"])

    def test_unit_state_maps_systemctl_show(self):
        for output, expected in (("LoadState=loaded\nActiveState=active\n", "active"),
                                 ("LoadState=loaded\nActiveState=activating\n", "activating"),
                                 ("LoadState=loaded\nActiveState=deactivating\n", "deactivating"),
                                 ("LoadState=loaded\nActiveState=failed\n", "failed"),
                                 ("LoadState=not-found\nActiveState=inactive\n", "not installed"),
                                 ("ActiveState=bogus\n", "unknown"), ("garbage", "unknown"), ("", "unknown"), (None, "unknown")):
            calls, patched = self.with_capture(output)
            with self.subTest(output=output), patched:
                self.assertEqual(G["unit_state"]("gitlab-runner.service"), expected)
            self.assertEqual(calls, [("/usr/bin/systemctl", "--no-ask-password", "show", "-p", "LoadState", "-p", "ActiveState",
                                      "gitlab-runner.service")])

    def test_newest_kernel_is_the_most_recently_installed(self):
        query = ("/usr/bin/rpm", "-q", "kernel-core", "--qf", r"%{INSTALLTIME} %{VERSION}-%{RELEASE}.%{ARCH}\n")
        for output, expected in (("1700000000 6.12.0-1.el10.x86_64\n1700100000 6.12.0-2.el10.x86_64\n", "6.12.0-2.el10.x86_64"),
                                 ("1700100000 6.12.0-2.el10.x86_64\n1700000000 6.12.0-1.el10.x86_64\n", "6.12.0-2.el10.x86_64"),
                                 ("1700000000 6.12.0-1.el10.x86_64\n1700000000 6.12.0-2.el10.x86_64\n", "6.12.0-2.el10.x86_64"),
                                 ("junk\nx 6.12.0-9.el10\n1700000000 bad name\n1700000000 -a b\n", None),
                                 ("junk\n1700000000 6.12.0-1.el10.x86_64\n1800000000 bad name\n", "6.12.0-1.el10.x86_64"),
                                 ("", None), (None, None)):
            calls, patched = self.with_capture(output)
            with self.subTest(output=output), patched:
                self.assertEqual(G["newest_kernel"](), expected)
            self.assertEqual(calls, [query])

    def test_next_window_is_the_next_timer_elapse_in_kyiv_time(self):
        for output, expected in (("@1767663000\n", "Tue 03:30 Europe/Kyiv"), ("@1783384200", "Tue 03:30 Europe/Kyiv"),
                                 ("n/a\n", None), ("", None), (None, None), ("@12345\n", None), ("1767663000\n", None),
                                 ("@1767663000 extra\n", None)):
            calls, patched = self.with_capture(output)
            with self.subTest(output=output), patched:
                self.assertEqual(G["next_window"](), expected)
            self.assertEqual(calls, [("/usr/bin/systemctl", "--no-ask-password", "show", "--timestamp=unix", "-p",
                                      "NextElapseUSecRealtime", "--value", "h2ci-reboot-window.timer")])

    def test_system_stopping_reads_the_output_of_a_failing_command(self):
        for done, expected in ((subprocess.CompletedProcess([], 1, "stopping\n", ""), True),
                               (subprocess.CompletedProcess([], 1, "degraded\n", ""), False),
                               (subprocess.CompletedProcess([], 0, "running\n", ""), False)):
            with patch.object(subprocess, "run", return_value=done):
                self.assertIs(G["system_stopping"](), expected)
        for error in (OSError("missing"), subprocess.TimeoutExpired("x", 5)):
            with patch.object(subprocess, "run", side_effect=error):
                self.assertIs(G["system_stopping"](), False)


class BootReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.sent, self.waits, self.deliver = [], [], True
        self.overrides = {
            "REBOOT_STATE": self.dir / "state.json", "boot_id": lambda: "boot-2", "running_kernel": lambda: "k2",
            "failed_units": lambda: [], "stopped_containers": lambda: [], "unit_state": lambda unit: "active",
            "send_report": self.send_stub, "sleep": self.waits.append,
        }

    def send_stub(self, event, report, receipt, payload):
        self.sent.append((event, payload))
        return self.deliver

    def report(self, **state):
        (self.dir / "state.json").write_text(json.dumps({"version": 1, **state}))
        with patch.dict(G, self.overrides):
            rc = G["boot_report"]()
        return rc, json.loads((self.dir / "state.json").read_text())

    def pending(self, expected="k2"):
        return {"boot_id": "boot-1", "expected_kernel": expected, "running_kernel": "k1", "time": 1}

    def test_expected_kernel_booted(self):
        rc, state = self.report(pending=self.pending(), last_outcome="rebooting")
        self.assertEqual(rc, 0)
        self.assertEqual([event for event, _ in self.sent], ["boot"])
        payload = self.sent[0][1]
        self.assertTrue(payload["kernel_ok"])
        self.assertEqual((payload["running_kernel"], payload["expected_kernel"]), ("k2", "k2"))
        self.assertEqual(payload["services"]["gitlab_runner"], "active")
        self.assertEqual((state["pending"], state["last_outcome"], state["last_seen_boot"]), (None, "rebooted", "boot-2"))
        self.assertIsNone(state["paused_kernel"])

    def test_kernel_that_did_not_boot_pauses_automatic_reboots(self):
        rc, state = self.report(pending=self.pending(expected="k3"))
        self.assertEqual(rc, 0)
        self.assertFalse(self.sent[0][1]["kernel_ok"])
        self.assertEqual((state["paused_kernel"], state["last_outcome"]), ("k3", "kernel-mismatch"))

    def test_manual_reboot_lifts_the_pause_without_a_message(self):
        rc, state = self.report(last_seen_boot="boot-1", paused_kernel="k3")
        self.assertEqual((rc, self.sent), (0, []))
        self.assertEqual((state["paused_kernel"], state["last_seen_boot"]), (None, "boot-2"))

    def test_same_boot_changes_nothing(self):
        rc, state = self.report(last_seen_boot="boot-2", paused_kernel="k3")
        self.assertEqual((rc, self.sent, state["paused_kernel"]), (0, [], "k3"))
        rc, state = self.report(pending={**self.pending(), "boot_id": "boot-2"})
        self.assertEqual((rc, self.sent), (0, []), "a pending reboot of this very boot has not happened")
        self.assertIsNotNone(state["pending"])

    def test_undelivered_report_is_retried_twice_then_fails(self):
        self.deliver = False
        rc, state = self.report(pending=self.pending())
        self.assertEqual((rc, len(self.sent), self.waits), (1, 3, [60, 60]))
        self.assertIsNone(state["pending"], "the state is saved before sending: no second report after a retry elsewhere")

    def test_invalid_state_fails(self):
        rc, _ = self.report(last_outcome="bogus")
        self.assertEqual((rc, self.sent), (1, []))


class RebootMessageTests(unittest.TestCase):
    def test_reboot_messages(self):
        text = notify["reboot_text"]
        self.assertIn("Kernel: 6.12.0-1.el10 -> 6.12.0-2.el10",
                      text({"kind": "rebooting", "running_kernel": "6.12.0-1.el10", "expected_kernel": "6.12.0-2.el10"}))
        self.assertIn("(no kernel change)", text({"kind": "rebooting", "running_kernel": "k", "expected_kernel": ""}))
        message = text({"kind": "skipped", "reason": "jobs", "gitlab_jobs": 2, "github_jobs": 0})
        self.assertIn("GitLab: 2, GitHub: 0", message)
        self.assertIn("Nothing was stopped by force", message)
        for reason in ("docker", "busy", "held", "update", "graceful-stop", "cleanup", "runner-restarted", "runner-stopping",
                       "not-rebooted", "not-rebooted-held"):
            self.assertIn("Automatic reboot", text({"kind": "skipped", "reason": reason}))
        self.assertIn("CI stays stopped", text({"kind": "skipped", "reason": "not-rebooted-held"}))
        self.assertNotIn("Runners restored", text({"kind": "skipped", "reason": "not-rebooted-held"}))
        stopping = text({"kind": "skipped", "reason": "runner-stopping"})
        self.assertIn("systemctl status gitlab-runner", stopping)
        self.assertNotIn("CI jobs were still running", stopping)
        for bad in ({"kind": "other"}, {"kind": "skipped", "reason": "x y"}, {"kind": "skipped", "reason": "jobs"},
                    {"kind": "skipped", "reason": "jobs", "gitlab_jobs": -1, "github_jobs": 0},
                    {"kind": "skipped", "reason": "jobs", "gitlab_jobs": True, "github_jobs": 0},
                    {"kind": "rebooting", "running_kernel": "a b", "expected_kernel": ""}):
            with self.assertRaises((ValueError, KeyError), msg=bad):
                text(bad)

    def test_every_on_failure_alert_is_a_known_event(self):
        events = notify["EVENTS"]
        found = set()
        for unit in (ROOT / "runner/systemd").glob("*.service"):
            for line in unit.read_text().splitlines():
                if line.startswith("OnFailure=h2ci-telegram-notify@"):
                    found.add(line.split("@", 1)[1].removesuffix(".service"))
        self.assertIn("reboot-window", found)
        self.assertIn("boot-report", found, "h2ci-reboot-report.service alerts when the back-online report fails")
        self.assertLessEqual(found, set(events))
        self.assertIn("boot-report", notify["RATE_LIMITED"])
        self.assertIn("h2ci-reboot-report.service", events["boot-report"])

    def test_boot_messages(self):
        text = notify["boot_text"]
        good = {"kernel_ok": True, "running_kernel": "k2", "expected_kernel": "k2", "failed_units": [],
                "stopped_containers": [], "services": {"gitlab_runner": "active", "docker": "active",
                                                       "github_runner": "not installed", "isolation": "active"}}
        message = text(good)
        self.assertNotIn("Action needed", message)
        self.assertIn("Kernel: k2 (as expected)", message)
        self.assertIn("Failed units: none", message)
        bad = {**good, "kernel_ok": False, "running_kernel": "k1", "expected_kernel": "k2", "failed_units": ["a.service"],
               "stopped_containers": ["grafana"], "services": {**good["services"], "gitlab_runner": "failed"}}
        message = text(bad)
        self.assertIn("by hand, crash, power loss", message, "any boot the automation did not start lifts the pause")
        for want in ("Kernel k2 did not boot (running k1)", "Check failed units: a.service", "Check GitLab Runner (failed)",
                     "Check containers that are not running: grafana", "Kernel: k1 (expected k2)"):
            self.assertIn(want, message)
        self.assertIn("Failed units: unknown", text({**good, "failed_units": None}))
        for broken in ({**good, "kernel_ok": 1}, {**good, "failed_units": ["a b"]}, {**good, "stopped_containers": ["-x"]},
                       {**good, "services": {**good["services"], "docker": "weird"}}, {**good, "running_kernel": ""}):
            with self.assertRaises(ValueError):
                text(broken)

    def test_daily_report_says_what_happens_to_the_reboot(self):
        base = {"update": "applied", "packages": ["p"], "reboot": "required", "freshness": "refreshed"}
        lines, actions = render({**base, "reboot_plan": "scheduled", "reboot_window": "Mon 03:30 Europe/Kyiv"})
        self.assertIn("Reboot: required — automatic reboot scheduled Mon 03:30 Europe/Kyiv, after draining CI", lines)
        self.assertEqual(actions, [])
        lines, _ = render({**base, "reboot_plan": "scheduled", "reboot_window": "not a time"})
        self.assertIn("scheduled for the next night window", "\n".join(lines))
        lines, actions = render({**base, "reboot_plan": "disabled"})
        self.assertIn("automatic reboot is off in /etc/h2ci-reboot.conf", "\n".join(lines))
        self.assertEqual(actions, ["Schedule the required reboot"])
        lines, actions = render({**base, "reboot_plan": "update-failed"})
        self.assertIn("the last OS update did not finish cleanly", "\n".join(lines))
        self.assertEqual(actions, ["Check the OS update result, then schedule the required reboot"])
        lines, actions = render({**base, "reboot_plan": "paused", "paused_kernel": "6.12.0-2.el10"})
        self.assertIn("paused: kernel 6.12.0-2.el10 did not boot", "\n".join(lines))
        self.assertEqual(actions, ["Reboot manually after checking why kernel 6.12.0-2.el10 did not boot"])
        lines, actions = render(base)
        self.assertIn("Reboot: required — not performed", lines)
        self.assertEqual(actions, ["Schedule the required reboot"])
        _, actions = render({**base, "reboot": "not needed", "reboot_plan": "scheduled"})
        self.assertEqual(actions, [])

    def test_main_sends_the_payload_and_writes_the_receipt(self):
        main = notify["main"]
        for event, name, payload in (
                ("reboot", "reboot.json", {"kind": "skipped", "reason": "busy"}),
                ("boot", "boot.json", {"kernel_ok": True, "running_kernel": "k", "expected_kernel": "k", "failed_units": [],
                                       "stopped_containers": [], "services": {"gitlab_runner": "active", "docker": "active",
                                                                              "github_runner": "active", "isolation": "active"}})):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                run_id = "a" * 32
                (directory / name).write_text(json.dumps({**payload, "run_id": run_id}))
                receipt = directory / "delivery.json"
                sent = []

                def send(token, chat, text, sleep=None):
                    sent.append(text)
                    return 200, {"ok": True, "result": {"chat": {"id": 42}, "message_id": 7}}

                with patch.dict(main.__globals__, {"load_credentials": lambda: ("123:abc\n42\n", None, None),
                                                   "send_message": send, "PAYLOADS": {**notify["PAYLOADS"], event: (name, receipt)}}), \
                     patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(directory)}), \
                     patch.object(sys, "argv", ["h2ci-telegram-notify", event]):
                    self.assertEqual(main(), 0)
                self.assertTrue(sent[0].startswith("[h2ci] "))
                self.assertEqual(json.loads(receipt.read_text()), {"run_id": run_id, "message_id": 7})
                self.assertFalse((directory / "delivery.json.tmp").exists())
                (directory / name).write_text(json.dumps({"kind": "bogus", "run_id": run_id}))
                receipt.unlink()
                with patch.dict(main.__globals__, {"load_credentials": lambda: ("123:abc\n42\n", None, None),
                                                   "send_message": send, "PAYLOADS": {**notify["PAYLOADS"], event: (name, receipt)}}), \
                     patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(directory)}), \
                     patch.object(sys, "argv", ["h2ci-telegram-notify", event]), patch("sys.stderr"):
                    self.assertEqual(main(), 1, "an invalid payload is never sent")
                self.assertFalse(receipt.exists())


if __name__ == "__main__":
    unittest.main()
