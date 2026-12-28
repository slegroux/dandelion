"""A web page on another site must not be able to drive the kernel: /exec runs
arbitrary code, and a text/plain POST to localhost needs no CORS preflight.
Real HTTP on an ephemeral loopback port; needs no `kernel` extra, so CI runs it."""
from __future__ import annotations

import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dandelion.client import HttpKernelBackend
from dandelion.targets import Target
from server import kernel_server

DIALOG = "cross-site-test"


@pytest.fixture
def port(monkeypatch):
    monkeypatch.setattr(kernel_server, "_AUTH_TOKEN", None)    # the default: no token
    srv = ThreadingHTTPServer(("127.0.0.1", 0), kernel_server.Handler)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    yield srv.server_port
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)
    kernel_server.KERNELS.pop(DIALOG, None)
    sys.modules.pop(kernel_server._modname(DIALOG), None)


def _request(port, method, path, headers, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        c.request(method, path, body, headers)
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    {"Origin": "https://evil.example"},              # a browser without Sec-Fetch-*
    {"Origin": "null"},                              # sandboxed iframe, file://
    {"Origin": "http://["},                          # malformed
    {"Origin": "http://localhost:3000"},             # another local port is another origin
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_cross_site_requests_are_refused_and_run_nothing(port, headers):
    body = json.dumps({"dialog": DIALOG, "code": "pwned = 1"})
    status, _ = _request(port, "POST", "/exec", {"Content-Type": "text/plain", **headers}, body)
    assert status == 403
    assert DIALOG not in kernel_server.KERNELS       # the code never ran
    assert _request(port, "GET", "/health", headers)[0] == 403


def test_same_origin_and_direct_visits_pass(port):
    assert _request(port, "GET", "/health", {"Sec-Fetch-Site": "none"})[0] == 200
    same = {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"}
    assert _request(port, "GET", "/health", same)[0] == 200


def test_the_apps_own_client_still_runs_code(port):
    be = HttpKernelBackend(Target(name="t", url=f"http://127.0.0.1:{port}", token="", backend="kernel"))
    m = be.add(DIALOG, "print(6*7)", "code")
    assert be.exec(DIALOG, m.id).output == "42"
