"""Tell a client's callback URL that a job has ended.

A client that starts a job can send a one-time event with the request: a URL under
the operator's configured base, an event id and a capability. When the job ends,
this module posts the event back with the outcome, and tries again until the
client's side has accepted or refused it.

The capability is a credential for one delivery. It is stored in the service's
private database and never in a VM record, a receipt, a result or the log.
"""

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ServiceError

LOG = logging.getLogger(__name__)
DEFAULT_HEADER = "X-Completion-Event"
MAX_EVENT_BYTES = 4096
MAX_WAITS_PER_WORKSPACE = 256
MAX_DELIVERIES = 8
# A delivery is answered when the client's whole turn has ended.
DELIVERY_TIMEOUT_SECONDS = 360
RETRY_BASE_SECONDS = 1
RETRY_MAX_SECONDS = 300
# Tries of a delivery that the client's side ran and failed.
MAX_FAILED_RUNS = 10
FIELDS = {"url": 2048, "event_id": 128, "source": 32, "capability": 512}
TIMES = ("commit_by_unix_ms", "expires_at_unix_ms")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer token to a host nobody configured."""

    def redirect_request(self, *args):
        return None


def post(url, headers, body):
    """POST and return (status, error code of the answer)."""
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=DELIVERY_TIMEOUT_SECONDS) as response:
            return response.status, None
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                answer = json.loads(exc.read(65536))
            except (ValueError, OSError):
                answer = None
        code = answer.get("error") if isinstance(answer, dict) else None
        if isinstance(code, dict):
            code = code.get("code")
        return exc.code, code if isinstance(code, str) else None


def verdict(status, code, now_ms, commit_by_ms):
    """What an answer means: "done", "stop", "failed" (the turn ran and failed) or "retry"."""
    if 200 <= status < 300:
        return "done"
    if (status, code) in (
        (401, "invalid_capability"),
        (403, "session_quarantined"),
        (422, "turn_cancelled"),
    ):
        return "stop"
    if (status, code) == (404, "no_such_subscription"):
        # Until then the turn that started the job may still be running.
        return "retry" if now_ms < commit_by_ms else "stop"
    # Any other 401, 403 or 404 comes from a proxy or a misconfigured client.
    return "failed" if status in (400, 413, 422) else "retry"


def outcome(vm, job_id, cancelled):
    """The payload for a job that has ended, or None while it may still run."""
    job = vm["jobs"].get(job_id, {}) if vm is not None else {}
    if job.get("state") == "completed":
        if job.get("timed_out"):
            result = "timed_out"
        elif cancelled:
            result = "cancelled"
        else:
            result = "succeeded" if job.get("exit_code") == 0 else "failed"
    elif vm is None or vm["state"] in ("failed", "destroyed"):
        result = "lost"
    else:
        return None
    return {
        "vm_id": vm["id"] if vm is not None else None,
        "job_id": job_id,
        "outcome": result,
        "exit_code": job.get("exit_code"),
        "output_truncated": bool(job.get("truncated")),
    }


class Completions:
    def __init__(self, store, config=None, *, post=post):
        config = {} if config is None else config
        if not isinstance(config, dict) or set(config) - {"url", "token_file", "header"}:
            raise ValueError("[completion] takes url, token_file and header")
        self.store, self.post = store, post
        self.header = config.get("header", DEFAULT_HEADER)
        if not isinstance(self.header, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", self.header):
            raise ValueError("completion.header must be an HTTP header name")
        self.base = None
        if config:
            self.base = self.base_url(config.get("url"))
        self.token_file = Path(config["token_file"]) if "token_file" in config else None
        if self.token_file is not None:
            self.token()  # fail at startup, not at the first delivery
        self.lock = threading.Lock()
        self.active = set()
        self.retries = {}  # event_id -> (failures, failed runs, not before)

    @staticmethod
    def base_url(value):
        parts = urlsplit(value) if isinstance(value, str) else None
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or "@" in parts.netloc
            or parts.query
            or parts.fragment
        ):
            raise ValueError("completion.url must be an http(s) URL without credentials or query")
        return value.rstrip("/") + "/"

    def token(self):
        token = self.token_file.read_text().strip()
        if not re.fullmatch(r"[\x21-\x7e]+", token):
            raise ValueError("completion.token_file must hold one token")
        return token

    def parse(self, values):
        """The event of a request's header values, or None without one."""
        if not values:
            return None
        if self.base is None:
            # Refuse: a client that is not told would wait until its deadline.
            raise ServiceError(
                "completion_unavailable", "This service reports no job completions", 409
            )
        invalid = ServiceError("invalid_completion_event", "Malformed completion event")
        if len(values) != 1 or len(values[0]) > MAX_EVENT_BYTES:
            raise invalid
        try:
            event = json.loads(values[0])
        except ValueError:
            raise invalid from None
        if not isinstance(event, dict) or event.get("version") != 1:
            raise invalid
        for name, limit in FIELDS.items():
            value = event.get(name)
            if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]+", value):
                raise invalid
            if len(value) > limit:
                raise invalid
        if any(type(event.get(name)) is not int for name in TIMES):
            raise invalid
        path = event["url"].removeprefix(self.base)
        if path == event["url"] or not re.fullmatch(r"[A-Za-z0-9._~%:@!$&'()*+,;=/-]+", path):
            raise ServiceError("forbidden", "Completion URL is not allowed", 403)
        if any(part in ("", ".", "..") for part in re.sub("%2[eE]", ".", path).split("/")):
            raise ServiceError("forbidden", "Completion URL is not allowed", 403)
        return {name: event[name] for name in (*FIELDS, *TIMES)}

    def admit(self, owner):
        if self.store.count_waits(owner) >= MAX_WAITS_PER_WORKSPACE:
            raise ServiceError("quota_exceeded", "Too many unreported job completions", 409)

    def settle(self, vm_id, vm):
        """Record the outcome of the VM's jobs that have ended. Called under the VM lock."""
        for wait in self.store.waits(vm_id=vm_id):
            if wait["payload"] is None:
                payload = outcome(vm, wait["job_id"], wait["cancelled"])
                if payload is not None:
                    self.store.settle_wait(wait["event_id"], payload)

    def deliver_due(self):
        """Start the deliveries that are due, each on a thread of its own."""
        now = time.time()
        for wait in self.store.waits():
            event_id = wait["event_id"]
            if now * 1000 >= wait["event"]["expires_at_unix_ms"]:
                self.forget(wait, "expired")
                continue
            if wait["payload"] is None:
                continue
            with self.lock:
                if event_id in self.active or len(self.active) >= MAX_DELIVERIES:
                    continue
                if now < self.retries.get(event_id, (0, 0, 0))[2]:
                    continue
                self.active.add(event_id)
            threading.Thread(target=self.deliver, args=(wait,), daemon=True).start()

    def deliver(self, wait):
        event = wait["event"]
        try:
            headers = {"Content-Type": "application/json"}
            body = {name: event[name] for name in ("event_id", "source", "capability")}
            try:
                if self.token_file is not None:
                    headers["Authorization"] = f"Bearer {self.token()}"
                status, code = self.post(
                    event["url"], headers, json.dumps({**body, "input": wait["payload"]}).encode()
                )
                answer = verdict(status, code, time.time() * 1000, event["commit_by_unix_ms"])
                detail = f"{status} {code or ''}".strip()
            except Exception as exc:
                # Not the message: it may name the URL.
                answer, detail = "retry", type(exc).__name__
            failures, runs, _ = self.retries.get(event["event_id"], (0, 0, 0))
            runs += answer == "failed"
            if answer in ("done", "stop") or runs >= MAX_FAILED_RUNS:
                self.forget(wait, "delivered" if answer == "done" else f"refused ({detail})")
                return
            pause = min(RETRY_BASE_SECONDS * 2 ** min(failures, 16), RETRY_MAX_SECONDS)
            self.retries[event["event_id"]] = (failures + 1, runs, time.time() + pause)
            LOG.info(
                "completion=retry vm=%s job=%s answer=%s seconds=%d",
                wait["vm_id"],
                wait["job_id"],
                detail,
                pause,
            )
        except Exception:
            LOG.exception("completion bookkeeping failed for job=%s", wait["job_id"])
        finally:
            with self.lock:
                self.active.discard(event["event_id"])

    def forget(self, wait, why):
        self.store.drop_wait(wait["event_id"])
        self.retries.pop(wait["event_id"], None)
        LOG.info("completion=%s vm=%s job=%s", why, wait["vm_id"], wait["job_id"])
