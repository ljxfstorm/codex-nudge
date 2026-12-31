"""Offline, allowlisted observations for shareable bug reports."""

from importlib.metadata import PackageNotFoundError, version
import json
import math
import os
import platform
from pathlib import Path
import re
import stat
import tempfile
import time

from . import __version__
from .resets import DEFAULT_MIN_WEEKLY_USED
from .inference import InferenceError, safe_content_type, usage_counts
from .storage import StorageError, read_snapshot


AUTH_PHASES = {"ready", "verification_pending", "refresh_pending"}
LOGIN_PHASES = {"waiting", "exchange_pending", "complete", "denied"}
WINDOW_PHASES = {"discovering", "armed", "await_refresh", "ready"}
ATTEMPT_PHASES = {"sending", "completed", "verified", "blocked"}
RUNTIME_PHASES = {"starting", "querying", "observing", "renewing", "retrying", "waiting", "requesting", "stopped"}
ERROR_KINDS = {"http", "network", "protocol", "authentication", "identity", "quota", "schedule",
               "inference", "storage", "interrupted", "unexpected", "reset"}


def _number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def _phase(value, allowed):
    return value if isinstance(value, str) and value in allowed else "invalid"


def _record(directory, name):
    try:
        value = read_snapshot(directory, name)
    except (StorageError, OSError):
        return "unreadable_or_invalid", None
    if value is None:
        return "missing", None
    if type(value.get("schema")) is not int or value["schema"] != 1:
        return "unsupported_or_invalid", None
    return "present", value


def _runtime(directory):
    status, value = _record(directory, "health.json")
    result = {"record": status}
    if not value:
        return result
    result["phase"] = _phase(value.get("phase"), RUNTIME_PHASES)
    if type(value.get("automatic_requests_enabled")) is bool:
        result["automatic_requests_enabled"] = value["automatic_requests_enabled"]
    if type(value.get("automatic_resets_enabled")) is bool:
        result["automatic_resets_enabled"] = value["automatic_resets_enabled"]
    version = value.get("version")
    if isinstance(version, str) and re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:[-+][A-Za-z0-9.-]{1,40})?", version):
        result["version"] = version
    for key in ("started_at", "updated_at", "stopped_at", "last_successful_query_at", "next_action_at", "last_error_at", "reset_redeem_at"):
        if _number(value.get(key)) and value[key] >= 0:
            result[key] = value[key]
    if (_number(value.get("weekly_reset_at")) and value["weekly_reset_at"] > 0
            and _number(value.get("weekly_remaining_percent")) and 0 <= value["weekly_remaining_percent"] <= 100):
        result["weekly_reset_at"] = value["weekly_reset_at"]
        result["weekly_remaining_percent"] = value["weekly_remaining_percent"]
    action = value.get("next_action")
    if action is None:
        result["next_action"] = None
    else:
        result["next_action"] = _phase(action, {"quota", "credential_verification", "credential_renewal",
                                               "wake_request", "observation"})
    retries = value.get("read_retries")
    if type(retries) is int and 0 <= retries <= 3:
        result["read_retries"] = retries
    if "stop_reason" in value:
        result["stop_reason"] = _phase(value["stop_reason"], ERROR_KINDS | {"completed", "terminated"})
    failure = value.get("last_error")
    if isinstance(failure, dict):
        status = failure.get("http_status")
        result["last_error"] = {"kind": _phase(failure.get("kind"), ERROR_KINDS),
                                "http_status": status if type(status) is int and 100 <= status <= 599 else None}
    if "updated_at" in result:
        now = time.time()
        result["age_seconds"] = max(0, now - result["updated_at"])
        # A stale record is an observation, not proof of process liveness.
        due = max(result["updated_at"], result.get("next_action_at", 0))
        result["overdue"] = result["phase"] != "stopped" and now > due + 60
    return result


def _health(report):
    """Classify the snapshot using only the sanitized diagnostic fields."""
    auth = report["authentication"]
    watcher = report["watcher"]
    runtime = watcher["runtime"]
    phase = runtime.get("phase")
    reason = runtime.get("stop_reason")
    error = runtime.get("last_error", {})

    # Rotation and inference both save an intent before their network call.
    if auth.get("phase") == "refresh_pending" and phase != "renewing":
        return "blocked", "reauthorization_required", "reauthorize"
    if watcher.get("attempt_phase") == "blocked" or (
            watcher.get("attempt_phase") == "sending" and phase != "requesting"):
        return "blocked", "inference_uncertain", "inspect"
    records = (auth, watcher, runtime, report["reset_redemption"])
    if any(item["record"] not in {"present", "missing"} or item.get("phase") == "invalid"
           for item in records):
        return "blocked", "invalid_state", "inspect"
    if phase == "stopped":
        if reason in {"completed", "terminated", "interrupted"}:
            return "stopped", reason, None
        status = error.get("http_status")
        if reason == "network" or (reason == "http" and (status == 429 or (status or 0) >= 500)):
            return "degraded", reason + "_error", None
        return "blocked", reason or "unknown", "inspect"
    if runtime["record"] == "missing":
        return "stopped", "no_observation", None
    if runtime.get("overdue"):
        return "degraded", "overdue", None
    if phase == "retrying" or (phase == "querying" and runtime.get("read_retries")):
        return "degraded", error.get("kind", "read") + "_error", None
    if auth.get("phase") == "verification_pending":
        return "degraded", "verification_pending", None
    if auth["record"] == "missing":
        return "blocked", "credentials_missing", "inspect"
    return "healthy", None, None


def collect(directory, *, settings=None):
    report = _collect(directory, settings=settings)
    state, reason, action = _health(report)
    report["health"] = {"state": state, "reason": reason, "action": action}
    return report


def _collect(directory, *, settings):
    """Project known values only; never return raw records or error messages."""
    directory = Path(directory)
    dependencies = {}
    for name in ("PyJWT", "cryptography"):
        try:
            dependencies[name] = version(name)
        except PackageNotFoundError:
            dependencies[name] = None
    report = {"schema": 1, "offline": True,
              "runtime": {"version": __version__, "python": platform.python_version(), "system": platform.system(),
                          "machine": platform.machine(), "dependencies": dependencies},
              "configuration": {"provided": settings is not None,
                                "watch_send": settings.send if settings else False,
                                "interval_seconds": settings.interval if settings else 300,
                                "reset_before_expiry_seconds": settings.reset_before_expiry_seconds if settings else None,
                                "reset_min_weekly_used_percent": settings.reset_min_weekly_used_percent if settings else DEFAULT_MIN_WEEKLY_USED}}
    status, reset = _record(directory / "watch", "resets.json")
    redemption = report["reset_redemption"] = {"record": status}
    if reset and isinstance(reset.get("attempt"), dict):
        attempt = reset["attempt"]
        redemption["phase"] = _phase(attempt.get("phase"), {"sending", "received", "verified", "skipped"})
        for key in ("expires_at", "started_at", "retry_at", "verified_at"):
            if _number(attempt.get(key)) and attempt[key] >= 0:
                redemption[key] = attempt[key]
        if type(attempt.get("post_attempts")) is int and 1 <= attempt["post_attempts"] <= 4:
            redemption["post_attempts"] = attempt["post_attempts"]
        outcome = attempt.get("result")
        if isinstance(outcome, dict):
            redemption["code"] = _phase(outcome.get("code"), {"reset", "already_redeemed", "nothing_to_reset", "no_credit"})
            if type(outcome.get("windows_reset")) is int and outcome["windows_reset"] >= 0:
                redemption["windows_reset"] = outcome["windows_reset"]
    status, credentials = _record(directory, "credentials.json")
    authentication = report["authentication"] = {"record": status}
    if credentials:
        authentication["phase"] = _phase(credentials.get("phase"), AUTH_PHASES)
        expires = credentials.get("expires_at")
        if _number(expires):
            authentication.update(expires_at=expires, expired=expires <= time.time() + 15)
    status, login = _record(directory, "login.json")
    authentication["login_record"] = status
    if login:
        authentication["login_phase"] = _phase(login.get("phase"), LOGIN_PHASES)
    status, schedule = _record(directory / "watch", "schedule.json")
    watcher = report["watcher"] = {"record": status, "runtime": _runtime(directory / "watch")}
    if not schedule:
        return report
    window, attempt = schedule.get("window"), schedule.get("attempt")
    if isinstance(window, dict):
        watcher["window_phase"] = _phase(window.get("phase"), WINDOW_PHASES)
        if _number(window.get("deadline")):
            watcher["reset_at"] = window["deadline"]
    elif window is not None:
        watcher["window_phase"] = "invalid"
    if attempt is None:
        watcher["attempt_phase"] = None
        return report
    if not isinstance(attempt, dict):
        watcher["attempt_phase"] = "invalid"
        return report
    watcher["attempt_phase"] = _phase(attempt.get("phase"), ATTEMPT_PHASES)
    for key in ("started_at", "finished_at"):
        if _number(attempt.get(key)):
            watcher[key] = attempt[key]
    if "usage" in attempt:
        try:
            watcher["usage"] = usage_counts(attempt["usage"])
        except InferenceError:
            watcher["usage"] = None
            watcher["usage_invalid"] = True
    samples = attempt.get("samples")
    if isinstance(samples, list) and len(samples) <= 2:
        watcher["verification_samples"] = len(samples)
    failure = attempt.get("failure")
    if isinstance(failure, dict):
        status = failure.get("http_status")
        watcher["failure"] = {"kind": _phase(failure.get("kind"), {"inference_response"}),
                              "http_status": status if type(status) is int and 100 <= status <= 599 else None,
                              "content_type": safe_content_type(failure.get("content_type"))}
    return report


def publish_status(path, directory, *, settings=None):
    """Publish only the diagnostics projection, never a private record."""
    path = Path(path)
    parent = path.parent.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
            or parent.st_mode & 0o022 or path.parent.resolve().is_relative_to(Path(directory).resolve())):
        raise ValueError("Use a dedicated, owner-controlled status directory outside private state.")
    try:
        target = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if (not stat.S_ISREG(target.st_mode) or target.st_uid != os.getuid()
                or stat.S_IMODE(target.st_mode) != 0o640 or target.st_size > 65536):
            raise ValueError("Refusing to replace an unrelated file.")
        previous = json.loads(path.read_bytes())
        if not isinstance(previous, dict) or "generated_at" not in previous or "watcher" not in previous:
            raise ValueError("Expected a previous status report.")

    report = collect(directory, settings=settings)
    report["generated_at"] = time.time()
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        try:
            json.dump(report, stream, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)
