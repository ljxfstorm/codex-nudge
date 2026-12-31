"""Foreground watcher with one lease and durable inference intent."""

from contextlib import contextmanager
import math
import signal
import threading
import time

from . import __version__
from .auth import AccessTokenExpired, AuthError, AuthSession
from .diagnostics import publish_status
from .identity import IdentityError
from .inference import MODEL, RECIPE, InferenceError
from .quota import QuotaError
from .resets import DEFAULT_MIN_WEEKLY_USED, ExpiringResets, ResetError, validate_lead, validate_min_weekly
from .schedule import PersistentSchedule, ScheduleError
from .storage import StateStore, StorageError
from .transport import TransportError


READ_RETRY_DELAYS = (5, 15, 45)


class _Terminated(BaseException):
    """Unwind a SIGTERM without treating it as a retryable operation failure."""


@contextmanager
def _termination():
    # Python signal handlers are process-wide and can only be set on the main
    # thread. Library callers on other threads retain their caller's policy.
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    stopping = False

    def terminate(signum, frame):
        nonlocal stopping
        if not stopping:
            stopping = True
            raise _Terminated()

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _failure(error):
    if isinstance(error, TransportError):
        kind = "http" if error.status is not None else "network" if error.retryable else "protocol"
        return {"kind": kind, "http_status": error.status}
    for cls, kind in ((AuthError, "authentication"), (IdentityError, "identity"),
                      (QuotaError, "quota"), (ScheduleError, "schedule"),
                      (InferenceError, "inference"), (StorageError, "storage"),
                      (ResetError, "reset"),
                      (KeyboardInterrupt, "interrupted")):
        if isinstance(error, cls):
            return {"kind": kind}
    return {"kind": "unexpected"}


class _Health:
    """One bounded record of the last runtime state, independent of inference intent."""

    def __init__(self, store, send, publish=None):
        self.publish = publish
        self.store = store
        try:
            previous = store.read("health.json") or {}
        except StorageError:
            # This snapshot can be rebuilt. write() still rejects symlinks,
            # public permissions and files owned by another user.
            previous = {}
        last_query = previous.get("last_successful_query_at")
        try:
            valid = (isinstance(last_query, (int, float)) and not isinstance(last_query, bool)
                     and math.isfinite(last_query) and last_query >= 0)
        except OverflowError:
            valid = False
        if not valid:
            last_query = None
        self.data = {"schema": 1, "version": __version__, "phase": "starting",
                     "automatic_requests_enabled": send, "started_at": time.time(),
                     "last_successful_query_at": last_query, "read_retries": 0,
                     "next_action": None, "next_action_at": None}
        self.update()

    def update(self, **fields):
        self.data.update(fields, updated_at=time.time())
        self.store.write("health.json", self.data)
        if self.publish:
            self.publish()

    def stop(self, error=None):
        reason = _failure(error)["kind"] if error is not None else "completed"
        if isinstance(error, _Terminated):
            reason = "terminated"
        fields = {"phase": "stopped", "next_action": None, "next_action_at": None,
                  "stopped_at": time.time(), "stop_reason": reason}
        if error is not None and not isinstance(error, _Terminated):
            fields.update(last_error=_failure(error), last_error_at=time.time())
        self.update(**fields)


def _read(action, *, operation, once, emit, health, initial_error=None):
    """Retry only an explicit GET; timing describes the successful attempt."""
    error = initial_error
    failures = 0
    while True:
        if error is None:
            health.update(phase="querying", next_action=operation, next_action_at=None)
            started = time.time()
            try:
                result = action()
            except TransportError as caught:
                error = caught
            else:
                finished = time.time()
                health.update(phase="observing", last_successful_query_at=finished,
                              next_action=None, next_action_at=None, read_retries=0)
                return result, started, finished
        if once or not error.retryable:
            raise error
        exhausted = failures == len(READ_RETRY_DELAYS)
        delay = 0 if exhausted else READ_RETRY_DELAYS[failures]
        if not exhausted:
            if error.status == 429:
                delay = max(delay, 300)
            failures += 1
        delay = max(delay, error.retry_after or 0)
        if delay:
            health.update(phase="retrying", read_retries=failures, next_action=operation,
                          next_action_at=time.time() + delay, last_error=_failure(error), last_error_at=time.time())
            emit({"event": "read_cooldown" if exhausted else "read_retry", "operation": operation,
                  "retry": failures, "delay_seconds": delay, "http_status": error.status})
            sleep_for(delay)
        if exhausted:
            # Honor the final response's delay before the supervisor can restart
            # us; the request budget remains four attempts.
            raise TransportError("GET retry budget exhausted after four attempts.", status=error.status,
                                 error_code=error.error_code, error_type=error.error_type) from None
        error = None


def _ready(session, *, send, once, emit, health):
    local = session.local_status()
    if local["state"] == "verification_pending" and send:
        _read(session.verify, operation="credential_verification", once=once, emit=emit, health=health)
        emit({"event": "credentials_verified"})
        local = session.local_status()
    if local["state"] != "ready":
        raise AuthError("Authentication recovery is required before watching.")
    if send and local["expires_at"] <= time.time() + 120:
        health.update(phase="renewing", next_action="credential_renewal", next_action_at=None)
        try:
            session.refresh()
        except TransportError as error:
            # A saved replacement token needs only GET verification. An unknown
            # rotation remains refresh_pending and must never enter this retry.
            if session.local_status()["state"] != "verification_pending":
                raise
            _read(session.verify, operation="credential_verification", once=once,
                  emit=emit, health=health, initial_error=error)
        emit({"event": "credentials_refreshed"})


def sleep_for(seconds):
    wall, monotonic = time.time() + seconds, time.monotonic() + seconds
    while True:
        remaining = min(wall - time.time(), monotonic - time.monotonic())
        if remaining <= 0:
            return
        time.sleep(min(60, remaining))


def run(directory, *, send=False, once=False, interval=300, reset_before_expiry_seconds=None,
        reset_min_weekly_used_percent=DEFAULT_MIN_WEEKLY_USED, emit=None, status_file=None, settings=None):
    validate_lead(reset_before_expiry_seconds)
    validate_min_weekly(reset_min_weekly_used_percent)
    if (not isinstance(interval, (int, float)) or isinstance(interval, bool)
            or not math.isfinite(interval) or not 2 <= interval <= 3600):
        raise ScheduleError("Watch interval must be between 2 and 3600 seconds.")
    emit = emit or (lambda event: None)
    session = AuthSession(directory)
    binding = session.account_binding()
    # A separate lease leaves the credential lock available to status/login
    # while sleeping. Every watcher for this account uses the same subdirectory.
    with StateStore(session.directory / "watch") as store:
        failed = False

        def publish():
            nonlocal failed
            try:
                publish_status(status_file, session.directory, settings=settings)
            except Exception:
                # Optional reporting must never interrupt a pending operation.
                if not failed:
                    emit({"event": "status_export_failed"})
                failed = True
            else:
                failed = False

        health = _Health(store, send, publish if status_file else None)
        with _termination():
            try:
                engine = PersistentSchedule(store, binding)
                resets = ExpiringResets(store, binding, reset_before_expiry_seconds,
                                        min_weekly_used_percent=reset_min_weekly_used_percent)
                emit({"event": "watcher_started", "version": __version__, "automatic_requests_enabled": send,
                      "reset_before_expiry_seconds": reset_before_expiry_seconds if send else None,
                      "reset_min_weekly_used_percent": reset_min_weekly_used_percent})
                _loop(session, engine, resets, health, send=send, once=once, interval=interval, emit=emit)
            except BaseException as error:
                try:
                    health.stop(error)
                except StorageError:
                    pass  # Keep the original error and durable inference intent.
                if isinstance(error, _Terminated):
                    return
                raise
            health.stop()


class _ObservationLog:
    """Log observation changes and hourly progress, independently of polling."""

    def __init__(self, emit, once):
        self.emit = emit
        self.once = once
        self.previous = None
        self.last_at = None
        self.last_reset = None
        self.sample = None

    def observe(self, snapshot, decision, now, send):
        window = snapshot.wake_window()
        active = decision in {"active_window", "stable_window", "await_boundary"}
        key = (window.duration_seconds, "active" if active else decision, snapshot.ordinary_usage_allowed,
               window.used_percent == 100)
        changed_reset = active and self.last_reset is not None and abs(window.resets_at - self.last_reset) > 1
        important = decision in {"verification_sample", "fixed_reset_observed"}
        current = {"at": now, "reset_at": window.resets_at, "remaining_percent": window.remaining_percent}
        previous = self.sample if self.previous and self.previous[0] == window.duration_seconds else None
        self.sample = current
        restored = previous and current["remaining_percent"] > previous["remaining_percent"]
        if (self.once or important or restored or key != self.previous or changed_reset
                or self.last_at is None or now - self.last_at >= 3600):
            self.emit({"event": decision, **current, "automatic_requests_enabled": send,
                       "duration_seconds": window.duration_seconds, "previous": previous,
                       "ordinary_usage_allowed": snapshot.ordinary_usage_allowed})
            self.previous, self.last_at, self.last_reset = key, now, window.resets_at


def _loop(session, engine, resets, health, *, send, once, interval, emit):
    observations = _ObservationLog(emit, once)
    while True:
        _ready(session, send=send, once=once, emit=emit, health=health)
        try:
            snapshot, started, now = _read(session.query_quota, operation="quota",
                                          once=once, emit=emit, health=health)
        except AccessTokenExpired:
            if not send:
                raise
            # Read backoff can outlast the access token. Return to the explicit
            # renewal path rather than hiding a POST inside the GET retry loop.
            continue
        decision = engine.observe(snapshot, started, now)
        observations.observe(snapshot, decision, now, send)
        window = snapshot.wake_window()
        weekly = window.duration_seconds == 604800
        if weekly or health.data.get("weekly_reset_at") is not None:
            health.update(weekly_reset_at=window.resets_at if weekly else None,
                          weekly_remaining_percent=window.remaining_percent if weekly else None,
                          automatic_resets_enabled=send and resets.lead is not None)
        reset_wait = resets.tick(session, engine, snapshot, send=send, emit=emit)
        if not reset_wait and decision == "idle_window" and send and snapshot.ordinary_usage_allowed is True:
            health.update(phase="requesting", next_action="wake_request", next_action_at=None)
            completed = engine.wake_once(session)
            if completed is not None:
                emit({"event": "inference_completed", "recipe": RECIPE, "model": MODEL, **completed})
            else:
                emit({"event": "preflight_cancelled"})
        # --once means one observation and at most one send; later runs can
        # finish verification without resubmitting the successful request.
        if once:
            return
        delay = engine.delay(time.time(), interval)
        if decision == "idle_window" and (not send or snapshot.ordinary_usage_allowed is not True):
            delay = interval
        if reset_wait:
            delay = min(interval, max(0.1, (resets.next_at or time.time() + 2) - time.time()))
        elif resets.next_at is not None:
            delay = min(delay, max(0.1, resets.next_at - time.time()))
        local = session.local_status()
        if send and local["state"] == "ready":
            delay = min(delay, max(0.1, local["expires_at"] - time.time() - 120))
        health.update(phase="waiting", next_action="observation", next_action_at=time.time() + delay,
                      automatic_resets_enabled=send and resets.lead is not None,
                      reset_redeem_at=resets.next_at)
        sleep_for(delay)
