import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
import tempfile
import unittest
from unittest.mock import patch

from quota_window import auth, inference, watch
from quota_window.diagnostics import collect
from quota_window.schedule import ScheduleError
from quota_window.storage import StateStore, StorageError
from quota_window.transport import TransportError


USAGE = {"input_tokens": 13, "output_tokens": 5, "total_tokens": 18, "cached_tokens": 3, "reasoning_tokens": 0}


class WatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "account"
        self.now = 100
        self.sent = 0
        self.refreshes = 0
        self.gets = 0
        self.query_errors = []
        self.anchor = None
        self.allowed = True
        self.fail_send = False
        self.fail_refresh = False
        self.preflight_used = 0
        self.events = []
        with StateStore(self.directory) as store:
            store.write("credentials.json", {"schema": 1, "phase": "ready", "client_id": "synthetic-client",
                "subject": "synthetic-subject", "account_id": "synthetic-account", "id_token": "SYNTHETIC_ID",
                "access_token": "SYNTHETIC_ACCESS", "refresh_token": "SYNTHETIC_REFRESH", "expires_at": 10000})
        for patcher in (patch.object(auth.time, "time", side_effect=lambda: self.now),
                        patch.object(auth, "request_json", side_effect=self.request),
                        patch.object(inference, "post_once", side_effect=self.post)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, url, **kwargs):
        if url == auth.TOKEN_URL:
            self.refreshes += 1
            self.assertEqual(json.loads((self.directory / "credentials.json").read_text())["phase"], "refresh_pending")
            self.assertEqual(collect(self.directory)["health"]["state"], "healthy")
            if self.fail_refresh:
                raise TransportError("uncertain refresh")
            return {"access_token": "NEW_SYNTHETIC_ACCESS", "refresh_token": "NEW_SYNTHETIC_REFRESH", "expires_in": 3600}
        self.assertEqual(url, auth.USAGE_URL)
        self.assertEqual(kwargs["account_id"], "synthetic-account")
        self.gets += 1
        if self.query_errors:
            error = self.query_errors.pop(0)
            if error:
                raise error
        return {"account_id": "synthetic-account", "rate_limit": {"allowed": self.allowed,
            "primary_window": {"limit_window_seconds": 18000, "used_percent": self.preflight_used,
                               "reset_at": (self.anchor if self.anchor is not None else self.now) + 18000}}}

    def post(self, access, account):
        self.assertEqual(account, "synthetic-account")
        self.assertIn(access, ("SYNTHETIC_ACCESS", "NEW_SYNTHETIC_ACCESS"))
        self.assertEqual(self.saved()["attempt"]["phase"], "sending")
        self.sent += 1
        self.anchor = self.now
        self.now += 1
        if self.fail_send:
            raise TransportError("uncertain inference")
        return USAGE.copy()

    def test_status_file_is_redacted_and_group_readable_after_replacement(self):
        path = self.directory.parent / "status.json"
        old = os.umask(0o077)
        try:
            watch.run(self.directory, once=True, status_file=path)
            with path.open() as previous:
                self.now += 30
                watch.run(self.directory, once=True, status_file=path)
                self.assertNotEqual(os.fstat(previous.fileno()).st_ino, path.stat().st_ino)
        finally:
            os.umask(old)
        report = json.loads(path.read_text())
        self.assertEqual(report.pop("generated_at"), self.now)
        self.assertEqual(report, collect(self.directory))
        self.assertNotIn("synthetic", path.read_text().lower())
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.directory / "credentials.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.gets, self.sent), (2, 0))

    def test_status_distinguishes_http_failures_from_reauthorization(self):
        path = self.directory.parent / "status.json"
        for status, state, action in ((401, "blocked", "inspect"), (429, "degraded", None),
                                      (503, "degraded", None)):
            with self.subTest(status=status):
                self.query_errors = [TransportError("PRIVATE", status=status)]
                with self.assertRaises(TransportError):
                    watch.run(self.directory, once=True, status_file=path)
                report = json.loads(path.read_text())
                self.assertEqual(report["health"]["state"], state)
                self.assertEqual(report["health"]["action"], action)
                self.assertNotIn("PRIVATE", path.read_text())

    def test_status_recovers_after_retry_even_when_usage_is_denied(self):
        path = self.directory.parent / "status.json"
        self.allowed = False
        self.query_errors = [TransportError("temporary")]
        samples = []

        def sleep(delay):
            samples.append(json.loads(path.read_text())["health"])
            if len(samples) == 2:
                raise watch._Terminated()
            self.now += delay

        with patch.object(watch, "sleep_for", side_effect=sleep):
            watch.run(self.directory, send=True, status_file=path)
        self.assertEqual(samples, [
            {"state": "degraded", "reason": "network_error", "action": None},
            {"state": "healthy", "reason": None, "action": None}])
        self.assertEqual(json.loads(path.read_text())["health"],
                         {"state": "stopped", "reason": "terminated", "action": None})

    def test_status_export_failure_preserves_previous_report_and_polling(self):
        path = self.directory.parent / "status.json"
        watch.run(self.directory, once=True, status_file=path)
        previous = path.read_bytes()
        with patch("quota_window.diagnostics.json.dump", side_effect=OSError("private error")):
            watch.run(self.directory, once=True, status_file=path, emit=self.events.append)
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual(set(path.parent.iterdir()), {path, self.directory})
        self.assertEqual([e for e in self.events if e["event"] == "status_export_failed"],
                         [{"event": "status_export_failed"}])
        self.assertEqual(self.gets, 2)

    def test_status_export_refuses_private_state_and_symlinks(self):
        link = self.directory.parent / "link"
        credentials = self.directory / "credentials.json"
        link.symlink_to(credentials)
        original = credentials.read_bytes()
        other = self.directory.parent / "other.json"
        other.write_text("{}")
        other.chmod(0o640)
        for target in (link, credentials, other, self.directory / "unrelated.json"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                watch.publish_status(target, self.directory)
        self.assertTrue(link.is_symlink())
        self.assertEqual(credentials.read_bytes(), original)

    def saved(self):
        return json.loads((self.directory / "watch/schedule.json").read_text())

    def health(self):
        return json.loads((self.directory / "watch/health.json").read_text())

    def credentials(self):
        with StateStore(self.directory) as store:
            return store.read("credentials.json")

    def run_once(self, send=True):
        watch.run(self.directory, send=send, once=True, emit=self.events.append)

    def test_send_once_then_restart_only_verifies_and_retains_usage(self):
        self.run_once()
        self.assertEqual(self.sent, 0)
        self.now = 102
        self.run_once()
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.saved()["attempt"]["phase"], "completed")
        self.now = 108
        self.run_once()
        self.now = 138
        self.run_once()
        self.assertEqual(self.saved()["attempt"]["phase"], "verified")
        self.assertEqual(self.saved()["attempt"]["usage"]["cached_tokens"], 3)
        self.now = 400
        self.run_once()
        self.assertEqual(self.sent, 1)
        for secret in ("SYNTHETIC_ACCESS", "SYNTHETIC_REFRESH", "synthetic-account", "synthetic-subject"):
            self.assertNotIn(secret, json.dumps(self.events))

    def test_readonly_watch_never_infers_or_renews(self):
        self.run_once(send=False)
        self.now = 102
        self.run_once(send=False)
        self.assertEqual(self.saved()["window"]["phase"], "ready")
        self.assertEqual((self.sent, self.refreshes), (0, 0))
        self.now = 10001
        with self.assertRaises(auth.AuthError):
            self.run_once(send=False)
        self.assertEqual(self.refreshes, 0)

    def test_failed_send_is_not_replayed_on_restart(self):
        self.run_once()
        self.now = 102
        self.fail_send = True
        with self.assertRaises(TransportError):
            self.run_once()
        self.assertEqual(self.saved()["attempt"]["phase"], "sending")
        with self.assertRaises(ScheduleError):
            self.run_once()
        self.assertEqual(self.sent, 1)

    def test_unexpected_response_persists_safe_metadata_and_blocks_restart(self):
        self.run_once()
        self.now = 102
        error = inference.InferenceError("PRIVATE_RESPONSE_MESSAGE", http_status=200,
                                         content_type="application/json; private=PRIVATE_PARAMETER")
        with patch.object(inference, "post_once", side_effect=error) as post, \
                self.assertRaises(inference.InferenceError):
            self.run_once()
        post.assert_called_once()
        saved = self.saved()
        self.assertEqual(saved["attempt"]["phase"], "blocked")
        self.assertEqual(saved["attempt"]["failure"], {"kind": "inference_response", "http_status": 200,
                                                       "content_type": "application/json"})
        self.assertNotIn("usage", saved["attempt"])
        self.assertNotIn("PRIVATE_", json.dumps(saved))
        with patch.object(inference, "post_once") as post, self.assertRaises(ScheduleError):
            self.run_once()
        post.assert_not_called()

    def test_intent_write_failure_prevents_inference(self):
        self.run_once()
        self.now = 102
        original = StateStore.write

        def write(store, name, value):
            attempt = value.get("attempt")
            if name == "schedule.json" and attempt and attempt["phase"] == "sending":
                raise StorageError("intent not saved")
            return original(store, name, value)

        with patch.object(StateStore, "write", new=write), self.assertRaises(StorageError):
            self.run_once()
        self.assertEqual(self.sent, 0)

    def test_result_write_failure_preserves_uncertain_marker(self):
        self.run_once()
        self.now = 102
        original = StateStore.write

        def write(store, name, value):
            attempt = value.get("attempt")
            if name == "schedule.json" and attempt and attempt["phase"] == "completed":
                raise StorageError("result not saved")
            return original(store, name, value)

        with patch.object(StateStore, "write", new=write), self.assertRaises(StorageError):
            self.run_once()
        with self.assertRaises(ScheduleError):
            self.run_once()
        self.assertEqual(self.sent, 1)

    def test_final_preflight_cancels_after_another_client_uses_quota(self):
        self.run_once()
        self.now = 102
        original = auth.AuthSession.wake_once

        def final_check(session, reserve):
            self.preflight_used = 1
            return original(session, reserve)

        with patch.object(auth.AuthSession, "wake_once", new=final_check):
            self.run_once()
        self.assertEqual(self.sent, 0)
        self.assertIsNone(self.saved()["attempt"])
        self.assertEqual(self.events[-1]["event"], "preflight_cancelled")

    def test_permission_denied_waits_at_normal_interval_without_inference(self):
        class Finished(Exception):
            pass

        self.run_once()
        self.now = 102
        self.allowed = False

        def sleep(delay):
            self.assertEqual(delay, 300)
            # The watcher lease never prevents status from opening credentials.
            self.assertEqual(auth.AuthSession(self.directory).local_status()["state"], "ready")
            raise Finished()

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(Finished):
            watch.run(self.directory, send=True)
        self.assertEqual(self.sent, 0)

    def test_only_enabled_watch_renews_and_unknown_refresh_stays_blocked(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["expires_at"] = 110
            store.write("credentials.json", value)
        self.run_once()
        self.assertEqual(self.refreshes, 1)
        self.assertEqual(self.credentials()["access_token"], "NEW_SYNTHETIC_ACCESS")
        self.now = 3650
        self.fail_refresh = True
        with self.assertRaises(TransportError):
            self.run_once()
        with self.assertRaises(auth.AuthError):
            self.run_once()
        self.assertEqual(self.refreshes, 2)

    def test_two_watchers_cannot_share_an_account(self):
        with StateStore(self.directory / "watch"), self.assertRaises(StorageError):
            self.run_once()
        self.assertEqual(self.sent, 0)

    def test_weekly_early_reset_wakes_once_and_verifies_across_restarts(self):
        def query(*args, **kwargs):
            used = 44 if self.now == 100 else 0
            reset = 5000 if used else (self.anchor or self.now) + 604800
            return {"account_id": "synthetic-account", "rate_limit": {"allowed": True,
                "primary_window": {"limit_window_seconds": 604800, "used_percent": used, "reset_at": reset}}}

        with patch.object(auth, "request_json", side_effect=query):
            for self.now in (100, 400, 402, 408, 438, 740):
                self.run_once()
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.saved()["attempt"]["phase"], "verified")
        self.assertEqual(self.saved()["duration_seconds"], 604800)
        self.assertEqual(self.health()["weekly_reset_at"], 605202)
        self.assertFalse(self.health()["automatic_resets_enabled"])

    def test_continuous_weekly_poll_detects_early_reset_without_credits(self):
        def query(url, **kwargs):
            if url == auth.RESET_CREDITS_URL:
                return {"available_count": 0, "credits": []}
            self.assertEqual(url, auth.USAGE_URL)
            active = self.now < 400
            reset = 5000 if active else (self.anchor or self.now) + 604800
            return {"account_id": "synthetic-account", "rate_limit": {"allowed": True,
                "primary_window": {"limit_window_seconds": 604800, "used_percent": 44 if active else 0,
                                   "reset_at": reset}}}

        delays = []
        def sleep(delay):
            delays.append(delay)
            if len(delays) == 5:
                raise watch._Terminated()
            self.now += delay

        with patch.object(auth, "request_json", side_effect=query), patch.object(watch, "sleep_for", side_effect=sleep):
            watch.run(self.directory, send=True, reset_before_expiry_seconds=900, emit=self.events.append)
        self.assertTrue(self.health()["automatic_resets_enabled"])
        self.assertEqual(delays, [300, 2, 5, 30, 300])
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.saved()["attempt"]["phase"], "verified")
        change = next(e for e in self.events if e["event"] == "confirming_reset")
        self.assertEqual(change["previous"]["remaining_percent"], 56)
        self.assertEqual(change["remaining_percent"], 100)

    def test_read_only_weekly_snapshot_does_not_need_a_five_hour_window(self):
        data = {"account_id": "synthetic-account", "rate_limit": {"primary_window": {
            "limit_window_seconds": 604800, "used_percent": 44, "reset_at": 5000}}}
        with patch.object(auth, "request_json", return_value=data) as query:
            watch.run(self.directory, once=True, emit=self.events.append)
        query.assert_called_once()
        self.assertEqual(self.events[-1]["remaining_percent"], 56)
        self.assertEqual(self.health()["weekly_reset_at"], 5000)
        self.assertEqual(self.sent, 0)

    def test_weekly_only_requires_valid_unambiguous_account_window(self):
        valid = {"limit_window_seconds": 604800, "used_percent": 44, "reset_at": 5000}
        for account, window, other in [("wrong", valid, None), ("synthetic-account", valid, valid),
                ("synthetic-account", dict(valid, reset_at=None), None),
                ("synthetic-account", dict(valid, used_percent=101), None)]:
            data = {"account_id": account, "rate_limit": {"primary_window": window, "secondary_window": other}}
            with patch.object(auth, "request_json", return_value=data), self.assertRaises((ScheduleError, auth.AuthError)):
                watch.run(self.directory, once=True)

    def test_wait_logs_are_hourly_but_health_and_queries_still_update(self):
        class Finished(Exception):
            pass

        self.anchor = 0
        polls = 0

        def sleep(delay):
            nonlocal polls
            polls += 1
            self.assertEqual(self.health()["last_successful_query_at"], self.now)
            if polls == 14:
                raise Finished()
            self.now += delay

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(Finished):
            watch.run(self.directory, send=False, emit=self.events.append)
        observations = [e for e in self.events if e["event"] != "watcher_started"]
        self.assertEqual([e["at"] for e in observations], [100, 3700])
        self.assertEqual(self.gets, 14)
        self.assertEqual(self.sent, 0)

    def test_continuous_watch_finishes_a_cycle_without_repeating_inference(self):
        class Finished(Exception):
            pass

        def sleep(delay):
            self.now += delay

        def emit(event):
            self.events.append(event)
            if event["event"] == "fixed_reset_observed":
                raise Finished()

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(Finished):
            watch.run(self.directory, send=True, emit=emit)
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.now, 138)
        self.assertEqual(self.saved()["attempt"]["phase"], "verified")

    def test_interrupted_inference_preserves_marker_and_cannot_replay(self):
        self.run_once()
        self.now = 102
        with patch.object(inference, "post_once", side_effect=KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.run_once()
        self.assertEqual(self.saved()["attempt"]["phase"], "sending")
        with self.assertRaises(ScheduleError):
            self.run_once()

    def test_failed_anchor_verification_is_persisted_and_blocks_restart(self):
        self.run_once()
        self.now = 102
        self.run_once()
        self.now = 108
        self.run_once()
        self.anchor = None
        self.now = 138
        with self.assertRaises(ScheduleError):
            self.run_once()
        self.assertEqual(self.saved()["attempt"]["phase"], "blocked")
        with self.assertRaises(ScheduleError):
            self.run_once()
        self.assertEqual(self.sent, 1)

    def test_readonly_failure_before_intent_can_be_retried(self):
        with patch.object(auth.AuthSession, "query_quota", side_effect=TransportError("quota unavailable")), \
                self.assertRaises(TransportError):
            self.run_once()
        self.run_once()
        self.assertEqual(self.sent, 0)

    def test_interval_is_bounded_and_validated_before_io(self):
        for interval in (0, 1, True, float("nan"), 3601):
            with self.subTest(interval=interval), self.assertRaises(ScheduleError):
                watch.run(self.directory, interval=interval)

    def test_one_shot_health_records_actual_mode_and_completion(self):
        self.run_once(send=False)
        health = self.health()
        self.assertEqual((health["phase"], health["stop_reason"]), ("stopped", "completed"))
        self.assertFalse(health["automatic_requests_enabled"])
        self.assertEqual(health["last_successful_query_at"], 100)
        self.assertIsNone(health["next_action_at"])

    def test_damaged_health_snapshot_can_be_rebuilt_without_resetting_schedule(self):
        self.run_once(send=False)
        (self.directory / "watch/health.json").write_text('{"incomplete":')
        self.now = 102
        self.run_once(send=False)
        self.assertEqual(self.health()["stop_reason"], "completed")
        self.assertEqual(self.saved()["window"]["phase"], "ready")
        self.assertEqual(self.sent, 0)

    def test_waiting_health_can_be_read_during_watch_and_interrupt_records_reason(self):
        def sleep(delay):
            runtime = collect(self.directory)["watcher"]["runtime"]
            self.assertEqual(runtime["phase"], "waiting")
            self.assertTrue(runtime["automatic_requests_enabled"])
            self.assertEqual(runtime["next_action_at"], self.now + delay)
            self.assertFalse(runtime["overdue"])
            raise KeyboardInterrupt()

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(KeyboardInterrupt):
            watch.run(self.directory, send=True)
        self.assertEqual(self.health()["stop_reason"], "interrupted")
        self.assertEqual(self.sent, 0)

    def test_sigterm_stops_waiting_and_releases_the_watcher_lease(self):
        previous = signal.getsignal(signal.SIGTERM)

        def sleep(delay):
            signal.raise_signal(signal.SIGTERM)

        with patch.object(watch, "sleep_for", side_effect=sleep):
            watch.run(self.directory, send=True)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        runtime = collect(self.directory)["watcher"]["runtime"]
        self.assertEqual((runtime["phase"], runtime["stop_reason"]), ("stopped", "terminated"))
        self.assertEqual(runtime["stopped_at"], self.now)
        self.assertNotIn("last_error", runtime)
        self.assertIsNone(runtime["next_action"])
        self.assertFalse(runtime["overdue"])
        self.assertEqual((self.sent, self.refreshes), (0, 0))
        self.run_once(send=False)  # The lifecycle lease was released.

    def test_sigterm_during_inference_preserves_the_unknown_attempt(self):
        self.run_once()
        self.now = 102

        def post(access, account):
            self.assertEqual(self.saved()["attempt"]["phase"], "sending")
            self.sent += 1
            signal.raise_signal(signal.SIGTERM)

        with patch.object(inference, "post_once", side_effect=post):
            self.run_once()
        self.assertEqual(self.health()["stop_reason"], "terminated")
        self.assertEqual(self.saved()["attempt"]["phase"], "sending")
        with self.assertRaises(ScheduleError):
            self.run_once()
        self.assertEqual(self.sent, 1)

    def test_repeated_sigterm_does_not_interrupt_the_stop_record(self):
        original = StateStore.write

        def write(store, name, value):
            if name == "health.json" and value["phase"] == "stopped":
                signal.raise_signal(signal.SIGTERM)
            return original(store, name, value)

        with patch.object(StateStore, "write", new=write), \
                patch.object(watch, "sleep_for", side_effect=lambda delay: signal.raise_signal(signal.SIGTERM)):
            watch.run(self.directory)
        self.assertEqual(self.health()["stop_reason"], "terminated")

    def test_sigterm_during_refresh_preserves_the_unknown_rotation(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["expires_at"] = 110
            store.write("credentials.json", value)

        def request(url, **kwargs):
            self.assertEqual(url, auth.TOKEN_URL)
            marker = json.loads((self.directory / "credentials.json").read_text())
            self.assertEqual(marker["phase"], "refresh_pending")
            signal.raise_signal(signal.SIGTERM)

        with patch.object(auth, "request_json", side_effect=request):
            self.run_once()
        self.assertEqual(self.credentials()["phase"], "refresh_pending")
        self.assertEqual(self.health()["stop_reason"], "terminated")
        with self.assertRaises(auth.AuthError):
            self.run_once()

    def test_real_sigterm_exits_the_cli_cleanly_during_sleep_or_backoff(self):
        for retry in (False, True):
            with self.subTest(retry=retry):
                script = '''
import sys, time
from quota_window import auth
from quota_window.cli import main
from quota_window.transport import TransportError
def query(*args, **kwargs):
    if sys.argv[2] == "True":
        raise TransportError("synthetic busy", status=429, retry_after=600)
    return {"account_id": "synthetic-account", "rate_limit": {"allowed": True,
        "primary_window": {"limit_window_seconds": 18000, "used_percent": 1, "reset_at": int(time.time()) + 1000}}}
auth.request_json = query
sys.exit(main(["--state-dir", sys.argv[1], "watch", "--no-send"]))
'''
                # Use real expiry here; the fixture's frozen clock is process-local.
                with StateStore(self.directory) as store:
                    value = store.read("credentials.json")
                    value["expires_at"] = 4000000000
                    store.write("credentials.json", value)
                environment = dict(os.environ, PYTHONPATH=str(Path(watch.__file__).resolve().parents[1]))
                child = subprocess.Popen([sys.executable, "-u", "-c", script, str(self.directory), str(retry)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
                try:
                    pending, events = b"", []
                    deadline = time.monotonic() + 10
                    while ("read_retry" if retry else "active_window") not in events:
                        remaining = max(0, deadline - time.monotonic())
                        self.assertTrue(select.select([child.stdout], [], [], remaining)[0], "Watcher did not reach a wait.")
                        chunk = os.read(child.stdout.fileno(), 4096)
                        self.assertTrue(chunk, "Watcher exited before waiting.")
                        pending += chunk
                        while b"\n" in pending:
                            line, pending = pending.split(b"\n", 1)
                            events.append(json.loads(line)["event"])
                    child.terminate()
                    out, err = child.communicate(timeout=10)
                    self.assertEqual(child.returncode, 0, out + err)
                    self.assertEqual(err, "")
                    self.assertEqual(self.health()["stop_reason"], "terminated")
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.communicate(timeout=10)

    def test_health_retains_last_success_across_a_failed_restart_without_error_text(self):
        self.run_once(send=False)
        self.now = 200
        self.query_errors = [TransportError("PRIVATE_NETWORK_DETAIL")]
        with self.assertRaises(TransportError):
            self.run_once(send=False)
        health = self.health()
        self.assertEqual(health["last_successful_query_at"], 100)
        self.assertEqual(health["last_error_at"], 200)
        self.assertEqual(health["stop_reason"], "network")
        self.assertNotIn("PRIVATE_NETWORK_DETAIL", json.dumps(health))
        self.assertNotIn("synthetic-account", json.dumps(health))

    def test_transient_reads_recover_using_only_the_successful_query_timing(self):
        self.query_errors = [TransportError("PRIVATE_ERROR"), TransportError("busy", status=503)]

        def emit(event):
            self.events.append(event)
            if event["event"] == "confirming_reset":
                raise KeyboardInterrupt()

        def sleep(delay):
            self.now += delay

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(KeyboardInterrupt):
            watch.run(self.directory, send=False, emit=emit)
        self.assertEqual(self.gets, 3)
        self.assertEqual(self.saved()["window"]["candidate"]["query_started"], 120)
        self.assertEqual([e["delay_seconds"] for e in self.events if e["event"] == "read_retry"], [5, 15])
        self.assertNotIn("PRIVATE_ERROR", json.dumps(self.events))
        self.assertEqual((self.sent, self.refreshes), (0, 0))

    def test_read_retry_budget_is_bounded_and_rate_limits_wait_longer(self):
        for status, delays in ((503, [5, 15, 45]), (429, [300, 300, 300])):
            with self.subTest(status=status):
                self.query_errors = [TransportError("unavailable", status=status)] * 4
                before = self.gets
                with patch.object(watch, "sleep_for") as sleep, self.assertRaisesRegex(TransportError, "budget exhausted"):
                    watch.run(self.directory)
                self.assertEqual(self.gets - before, 4)
                self.assertEqual([call.args[0] for call in sleep.call_args_list], delays)
                self.assertEqual(self.health()["phase"], "stopped")
                self.assertEqual(self.health()["read_retries"], 3)
                self.assertEqual(self.health()["last_error"]["http_status"], status)

    def test_permanent_read_errors_never_retry(self):
        for error in (TransportError("unauthorized", status=401),
                      TransportError("invalid JSON", retryable=False)):
            with self.subTest(error=error):
                self.query_errors = [error]
                with patch.object(watch, "sleep_for") as sleep, self.assertRaises(TransportError):
                    watch.run(self.directory)
                sleep.assert_not_called()

    def test_read_retry_honors_server_delay_and_existing_backoff(self):
        for status, server, expected in ((429, 600, 600), (429, 10, 300),
                                         (503, 90, 90), (503, 0, 5)):
            with self.subTest(status=status, server=server):
                self.query_errors = [TransportError("busy", status=status, retry_after=server)]

                def emit(event):
                    if event["event"] == "read_retry":
                        self.assertEqual(event["delay_seconds"], expected)
                        self.assertEqual(self.health()["next_action_at"], self.now + expected)

                with patch.object(watch, "sleep_for", side_effect=KeyboardInterrupt) as sleep, \
                        self.assertRaises(KeyboardInterrupt):
                    watch.run(self.directory, emit=emit)
                sleep.assert_called_once_with(expected)

    def test_exhausted_reads_wait_for_last_server_delay_before_supervisor_restart(self):
        self.query_errors = [TransportError("busy", status=503)] * 3 + [
            TransportError("busy", status=503, retry_after=900)]
        with patch.object(watch, "sleep_for") as sleep, self.assertRaisesRegex(TransportError, "budget exhausted"):
            watch.run(self.directory, emit=self.events.append)
        self.assertEqual(self.gets, 4)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15, 45, 900])
        self.assertEqual(self.events[-1]["event"], "read_cooldown")
        self.assertEqual(self.health()["read_retries"], 3)

    def test_one_shot_does_not_wait_for_retry_after(self):
        self.query_errors = [TransportError("busy", status=429, retry_after=600)]
        with patch.object(watch, "sleep_for") as sleep, self.assertRaises(TransportError):
            self.run_once()
        sleep.assert_not_called()
        self.assertEqual((self.gets, self.refreshes, self.sent), (1, 0, 0))

    def test_enabled_watch_recovers_saved_credentials_without_refreshing_again(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["phase"] = "verification_pending"
            store.write("credentials.json", value)
        self.query_errors = [TransportError("temporary verification error")]

        def emit(event):
            self.events.append(event)
            if event["event"] == "confirming_reset":
                raise KeyboardInterrupt()

        with patch.object(watch, "sleep_for"), self.assertRaises(KeyboardInterrupt):
            watch.run(self.directory, send=True, emit=emit)
        self.assertEqual(self.credentials()["phase"], "ready")
        self.assertEqual((self.gets, self.refreshes, self.sent), (3, 0, 0))
        self.assertIn("credentials_verified", [e["event"] for e in self.events])

    def test_readonly_watch_does_not_activate_pending_credentials(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["phase"] = "verification_pending"
            store.write("credentials.json", value)
        with self.assertRaises(auth.AuthError):
            watch.run(self.directory, send=False)
        self.assertEqual((self.gets, self.refreshes, self.sent), (0, 0, 0))

    def test_failed_get_after_refresh_retries_only_verification(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["expires_at"] = 110
            store.write("credentials.json", value)
        self.query_errors = [TransportError("verification disconnected")]

        def emit(event):
            if event["event"] == "confirming_reset":
                raise KeyboardInterrupt()

        with patch.object(watch, "sleep_for"), self.assertRaises(KeyboardInterrupt):
            watch.run(self.directory, send=True, emit=emit)
        self.assertEqual(self.credentials()["phase"], "ready")
        self.assertEqual((self.gets, self.refreshes, self.sent), (3, 1, 0))

    def test_unknown_refresh_is_not_retried_in_continuous_watch(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["expires_at"] = 110
            store.write("credentials.json", value)
        self.fail_refresh = True
        path = self.directory.parent / "status.json"
        with patch.object(watch, "sleep_for") as sleep, self.assertRaises(TransportError):
            watch.run(self.directory, send=True, status_file=path)
        sleep.assert_not_called()
        self.assertEqual(self.refreshes, 1)
        self.assertEqual(self.credentials()["phase"], "refresh_pending")
        self.assertEqual(json.loads(path.read_text())["health"],
                         {"state": "blocked", "reason": "reauthorization_required", "action": "reauthorize"})

    def test_failed_preflight_is_not_replayed_by_the_read_retry_loop(self):
        self.run_once()
        self.now = 102
        self.query_errors = [None, TransportError("preflight disconnected")]
        before = self.gets
        with patch.object(watch, "sleep_for") as sleep, self.assertRaises(TransportError):
            watch.run(self.directory, send=True)
        sleep.assert_not_called()
        self.assertEqual(self.gets - before, 2)
        self.assertEqual(self.sent, 0)
        self.assertIsNone(self.saved()["attempt"])

    def test_post_verification_get_recovers_without_repeating_successful_inference(self):
        def post(access, account):
            result = self.post(access, account)
            self.query_errors = [TransportError("verification read disconnected")]
            return result

        def sleep(delay):
            self.now += delay

        def emit(event):
            if event["event"] == "fixed_reset_observed":
                raise KeyboardInterrupt()

        with patch.object(inference, "post_once", side_effect=post), \
                patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(KeyboardInterrupt):
            watch.run(self.directory, send=True, emit=emit)
        self.assertEqual((self.sent, self.refreshes), (1, 0))
        self.assertEqual(self.saved()["attempt"]["phase"], "verified")
        self.assertEqual(self.saved()["attempt"]["usage"]["total_tokens"], 18)

    def test_continuous_watch_does_not_retry_unknown_inference(self):
        self.run_once()
        self.now = 102
        self.fail_send = True
        with patch.object(watch, "sleep_for") as sleep, self.assertRaises(TransportError):
            watch.run(self.directory, send=True)
        sleep.assert_not_called()
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.saved()["attempt"]["phase"], "sending")
        self.assertEqual(self.health()["stop_reason"], "network")
        self.assertEqual(collect(self.directory)["health"],
                         {"state": "blocked", "reason": "inference_uncertain", "action": "inspect"})

    def test_token_expiry_during_read_backoff_returns_to_explicit_renewal(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["expires_at"] = 225
            store.write("credentials.json", value)
        self.query_errors = [TransportError("rate limited", status=429)]

        def sleep(delay):
            self.now += delay

        def emit(event):
            if event["event"] == "confirming_reset":
                raise KeyboardInterrupt()

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(KeyboardInterrupt):
            watch.run(self.directory, send=True, emit=emit)
        self.assertEqual((self.now, self.refreshes, self.sent), (400, 1, 0))
        self.assertEqual(self.credentials()["phase"], "ready")

    def test_readonly_backoff_does_not_renew_an_expired_token(self):
        with StateStore(self.directory) as store:
            value = store.read("credentials.json")
            value["expires_at"] = 225
            store.write("credentials.json", value)
        self.query_errors = [TransportError("rate limited", status=429)]

        def sleep(delay):
            self.now += delay

        with patch.object(watch, "sleep_for", side_effect=sleep), self.assertRaises(auth.AccessTokenExpired):
            watch.run(self.directory, send=False)
        self.assertEqual((self.refreshes, self.sent), (0, 0))


class ObservationLogTests(unittest.TestCase):
    def sample(self, reset=19000, used=0, allowed=True):
        from quota_window.quota import Snapshot, Window
        return Snapshot(True, allowed, (Window("codex", "primary", 18000, reset, used),))

    def test_changes_and_key_events_are_kept_without_percentage_noise(self):
        events = []
        log = watch._ObservationLog(events.append, False)
        log.observe(self.sample(), "active_window", 1000, True)
        log.observe(self.sample(reset=19001, used=10), "await_boundary", 1300, True)
        self.assertEqual(len(events), 1)
        log.observe(self.sample(reset=20000, used=10), "await_boundary", 1600, True)
        log.observe(self.sample(reset=20000, used=100, allowed=False), "await_boundary", 1900, True)
        log.observe(self.sample(reset=20000, used=90, allowed=True), "await_boundary", 2200, True)
        log.observe(self.sample(), "verification_sample", 2205, True)
        log.observe(self.sample(), "fixed_reset_observed", 2235, True)
        self.assertEqual(len(events), 6)

    def test_floating_deadlines_do_not_emit_every_poll_and_once_always_emits(self):
        for once, expected in ((False, 1), (True, 2)):
            events = []
            log = watch._ObservationLog(events.append, once)
            log.observe(self.sample(reset=19000), "idle_window", 1000, False)
            log.observe(self.sample(reset=19300), "idle_window", 1300, False)
            self.assertEqual(len(events), expected)
