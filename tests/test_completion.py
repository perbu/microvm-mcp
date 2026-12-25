import http.server
import json
import threading
import time

import pytest
from starlette.testclient import TestClient
from test_service import Backend

from microvm_mcp import completion
from microvm_mcp.completion import Completions, verdict
from microvm_mcp.errors import ServiceError
from microvm_mcp.server import create_app
from microvm_mcp.service import Service
from microvm_mcp.store import Store

BASE = "https://router.example.com"


def event(event_id="e1", **changes):
    now = int(time.time() * 1000)
    return json.dumps(
        {
            "version": 1,
            "url": f"{BASE}/v1/sessions/s1/deliver",
            "event_id": event_id,
            "source": "tool",
            "capability": f"v1.secret-{event_id}",
            "commit_by_unix_ms": now + 60_000,
            "expires_at_unix_ms": now + 3_600_000,
            **changes,
        }
    )


class Client:
    """The client's side: records deliveries and gives scripted answers."""

    def __init__(self):
        self.answers = []
        self.posts = []

    def __call__(self, url, headers, body):
        self.posts.append((url, headers, json.loads(body)))
        answer = self.answers.pop(0) if self.answers else (200, None)
        if isinstance(answer, Exception):
            raise answer
        return answer


class World:
    def __init__(self, tmp_path):
        self.config = {"url": BASE}
        self.store = Store(tmp_path / "state")
        self.token = self.store.issue("alice")
        self.backend, self.client = Backend(), Client()
        self.start()
        self.vm = self.call("vm_create", request_id="create")["id"]

    def start(self):
        self.service = Service(self.store, self.backend, completion=self.config)
        self.service.completions.post = self.client

    def call(self, name, events=(), **args):
        return self.service.call(self.token, name, args, events)

    def exec(self, *events, request_id="r1"):
        result = self.call("vm_exec", events, vm_id=self.vm, request_id=request_id, command="make")
        return result["job_id"]

    def end(self, job, exit_code=0, timed_out=False):
        self.backend.jobs[job] = {
            "state": "completed",
            "exit_code": exit_code,
            "truncated": False,
            "timed_out": timed_out,
        }

    def sweep(self):
        self.service.sweep()
        deadline = time.monotonic() + 5
        while self.service.completions.active:
            assert time.monotonic() < deadline
            time.sleep(0.001)

    def outcomes(self):
        return [body["input"]["outcome"] for _, _, body in self.client.posts]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_a_finished_job_is_reported_once(world):
    job = world.exec(event())
    world.sweep()
    assert world.client.posts == []
    world.end(job)
    world.sweep()
    world.sweep()
    [(url, headers, body)] = world.client.posts
    assert url == f"{BASE}/v1/sessions/s1/deliver"
    assert "Authorization" not in headers
    assert body == {
        "event_id": "e1",
        "source": "tool",
        "capability": "v1.secret-e1",
        "input": {
            "vm_id": world.vm,
            "job_id": job,
            "outcome": "succeeded",
            "exit_code": 0,
            "output_truncated": False,
        },
    }
    assert world.store.waits() == []


def test_failure_timeout_and_cancellation_are_told_apart(world):
    jobs = [world.exec(event(f"e{i}"), request_id=f"r{i}") for i in range(3)]
    world.end(jobs[0], exit_code=2)
    world.end(jobs[1], exit_code=-9, timed_out=True)
    guest = world.backend.guest

    def cancel(vm, op, args):
        if op == "job_cancel":
            return {"job_id": args["job_id"], "state": "running"}
        return guest(vm, op, args)

    world.backend.guest = cancel
    world.call("vm_job_cancel", vm_id=world.vm, job_id=jobs[2])
    world.end(jobs[2], exit_code=-9)
    world.sweep()
    assert sorted(world.outcomes()) == ["cancelled", "failed", "timed_out"]


def test_cancelling_a_job_that_has_ended_changes_nothing(world):
    job = world.exec(event())
    world.end(job)
    guest = world.backend.guest
    world.backend.guest = lambda vm, op, args: (
        {"state": "completed"} if op == "job_cancel" else guest(vm, op, args)
    )
    world.call("vm_job_cancel", vm_id=world.vm, job_id=job)
    world.sweep()
    assert world.outcomes() == ["succeeded"]


def test_a_destroyed_vm_loses_its_jobs(world):
    world.exec(event())
    world.call("vm_destroy", vm_id=world.vm)
    world.sweep()
    assert world.outcomes() == ["lost"]


def test_a_crash_loses_the_job_but_not_the_event(world):
    world.exec(event())
    world.start()
    world.sweep()
    assert world.outcomes() == ["lost"]


def test_an_undelivered_event_survives_a_restart(world):
    job = world.exec(event())
    world.end(job)
    world.client.answers = [OSError("no route")]
    world.sweep()
    world.start()
    world.sweep()
    assert world.outcomes() == ["succeeded", "succeeded"]
    assert world.store.waits() == []


def test_a_suspended_job_is_reported_after_it_ends(world):
    job = world.exec(event())
    world.call("vm_suspend", vm_id=world.vm, mode="hibernate", force=True)
    world.sweep()
    assert world.client.posts == []
    assert world.service.vms[world.vm]["state"] == "hibernated"  # waiting does not wake it
    world.call("vm_resume", vm_id=world.vm)
    world.end(job)
    world.sweep()
    assert world.outcomes() == ["succeeded"]


def test_retries_back_off_and_stop_at_the_deadline(world, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(completion.time, "time", lambda: clock[0])
    job = world.exec(event())
    world.end(job)
    world.client.answers = [(409, "event_not_committed"), (503, None), (429, None)]
    world.sweep()
    world.sweep()
    assert len(world.client.posts) == 1
    clock[0] += 1.1
    world.sweep()
    clock[0] += 1.1
    world.sweep()
    assert len(world.client.posts) == 2
    clock[0] += 3600
    world.sweep()
    assert len(world.client.posts) == 2 and world.store.waits() == []


def test_a_turn_that_keeps_failing_is_given_up(world, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(completion.time, "time", lambda: clock[0])
    job = world.exec(event())
    world.end(job)
    world.client.answers = [(422, "agent_error")] * 50
    for _ in range(30):
        world.sweep()
        clock[0] += 60
    assert len(world.client.posts) == completion.MAX_FAILED_RUNS
    assert world.store.waits() == []


@pytest.mark.parametrize(
    "status,code,late,expected",
    [
        (200, None, False, "done"),
        (401, "invalid_capability", False, "stop"),
        (403, "session_quarantined", False, "stop"),
        (422, "turn_cancelled", False, "stop"),
        (404, "no_such_subscription", False, "retry"),
        (404, "no_such_subscription", True, "stop"),
        (404, "event_ingress_disabled", True, "retry"),
        (401, "unauthorized", False, "retry"),
        (302, None, False, "retry"),
        (409, "event_not_committed", False, "retry"),
        (422, "agent_error", False, "failed"),
        (413, "event_payload_too_large", False, "failed"),
    ],
)
def test_verdicts(status, code, late, expected):
    assert verdict(status, code, 2_000 if late else 500, 1_000) == expected


def test_a_repeated_request_reports_to_both_events(world):
    job = world.exec(event("e1"))
    assert world.exec(event("e2")) == job
    assert world.backend.calls.count(("guest", "exec")) == 1
    world.end(job)
    world.sweep()
    assert sorted(b["event_id"] for _, _, b in world.client.posts) == ["e1", "e2"]


def test_a_failed_start_expects_nothing(world):
    world.backend.exec_error = OSError("vsock")
    with pytest.raises(OSError):
        world.exec(event())
    assert world.store.waits() == []


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "https://evil.example.com/v1/sessions/s1/deliver"},
        {"url": f"{BASE}.evil.com/x"},
        {"url": f"{BASE}@evil.com/x"},
        {"url": f"{BASE}/"},
        {"url": f"{BASE}/v1/../admin"},
        {"url": f"{BASE}/v1/%2e%2E/admin"},
        {"url": f"{BASE}/v1/x?y=1"},
        {"url": f"{BASE}/v1//x"},
        {"version": 2},
        {"capability": ""},
        {"capability": "a\nb"},
        {"event_id": "x" * 129},
        {"expires_at_unix_ms": "soon"},
        {"commit_by_unix_ms": True},
    ],
)
def test_a_bad_event_starts_no_job(world, changes):
    with pytest.raises(ServiceError):
        world.exec(event(**changes))
    assert ("guest", "exec") not in world.backend.calls
    assert world.store.waits() == []


def test_an_event_without_configuration_is_refused(world):
    world.config = None
    world.start()
    world.service.vms[world.vm]["state"] = "running"
    with pytest.raises(ServiceError, match="no job completions"):
        world.exec(event())
    assert ("guest", "exec") not in world.backend.calls
    assert world.exec()  # without an event, nothing changes


def test_unreported_events_are_bounded(world, monkeypatch):
    monkeypatch.setattr(completion, "MAX_WAITS_PER_WORKSPACE", 1)
    world.exec(event("e1"))
    with pytest.raises(ServiceError, match="Too many"):
        world.exec(event("e2"), request_id="r2")


def test_the_capability_stays_out_of_records_and_logs(world, caplog):
    caplog.set_level("DEBUG")
    job = world.exec(event())
    world.end(job)
    world.client.answers = [OSError(f"{BASE} secret-e1")]
    world.sweep()
    assert "secret-e1" not in json.dumps(world.store.vms())
    assert "secret-e1" not in json.dumps(world.call("vm_status", vm_id=world.vm))
    assert "completion=retry" in caplog.text and "secret-e1" not in caplog.text


@pytest.mark.parametrize(
    "config",
    [
        {"token_file": "x"},
        {"url": "ftp://x"},
        {"url": "https://u:p@x"},
        {"url": "https://x/?q"},
        {"url": BASE, "header": "a b"},
        {"url": BASE, "tokenfile": "x"},
        {"url": BASE, "token_file": "/nonexistent"},
    ],
)
def test_bad_configuration_fails_startup(world, config):
    with pytest.raises((ValueError, OSError)):
        Completions(world.store, config)


def test_header_reaches_the_service_over_http_and_mcp(tmp_path):
    store = Store(tmp_path / "state")
    token = store.issue("alice")
    service = Service(store, Backend(), completion={"url": BASE, "header": "X-Test-Event"})
    service.completions.post = Client()
    with TestClient(create_app(service, ["testserver"])) as client:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        create = client.post("/v1/tools/vm_create", headers=headers, json={"request_id": "c"})
        args = {"vm_id": create.json()["id"], "command": "true"}
        http = client.post(
            "/v1/tools/vm_exec",
            headers={**headers, "X-Test-Event": event("over-http")},
            json={**args, "request_id": "1"},
        )
        assert http.status_code == 200, http.text
        mcp = client.post(
            "/mcp",
            headers={**headers, "X-Test-Event": event("over-mcp")},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "vm_exec", "arguments": {**args, "request_id": "2"}},
            },
        )
        assert mcp.json()["result"]["isError"] is False, mcp.text
        twice = client.post(
            "/v1/tools/vm_exec",
            headers=[*headers.items(), ("X-Test-Event", event("a")), ("X-Test-Event", event("b"))],
            json={**args, "request_id": "3"},
        )
        assert twice.status_code == 400
        assert {w["event_id"] for w in store.waits()} == {"over-http", "over-mcp"}


def test_a_real_delivery_sends_the_token_and_follows_no_redirect(world, tmp_path):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers["Authorization"], json.loads(body)["event_id"]))
            if len(seen) == 1:
                self.send_response(307)
                self.send_header("Location", "/elsewhere")
            else:
                self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error": "no_such_subscription"}')

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        (tmp_path / "grant").write_text("grant-token\n")
        world.config = {"url": base, "token_file": str(tmp_path / "grant")}
        world.start()
        world.service.completions.post = completion.post
        world.service.vms[world.vm]["state"] = "running"
        job = world.exec(event(url=f"{base}/v1/sessions/s1/deliver", commit_by_unix_ms=0))
        world.end(job)
        world.sweep()
        assert world.store.waits()  # a redirect is no answer
        world.service.completions.retries.clear()
        world.sweep()
        assert seen == [("/v1/sessions/s1/deliver", "Bearer grant-token", "e1")] * 2
        assert world.store.waits() == []
    finally:
        server.shutdown()
        server.server_close()
