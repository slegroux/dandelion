"""Tests for the review-batch kernel additions: audio carrier (play), the
kernel rich-repr audio branch, and the Host-header defense. Kept dependency-light
(no torchaudio, no real HTTP bind) — the pure helpers are exercised directly.
"""
from __future__ import annotations

import base64
import io
import sys
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import kernel_server


@pytest.fixture
def np():
    """numpy lives only in the `kernel` extra: on a base install skip the tests that
    use it, not the whole file."""
    return pytest.importorskip("numpy")


@pytest.fixture
def play(np):
    from dandelion.audio import play      # imports numpy itself
    return play


def _decode_wav(carrier):
    b64 = carrier._repr_audio_wav_()
    raw = base64.b64decode(b64)
    return b64, raw


def test_play_roundtrip(np, play):
    carrier = play(np.zeros(1000, dtype=np.float32), 16000)
    _b64, raw = _decode_wav(carrier)
    assert raw.startswith(b"RIFF")
    assert b"WAVE" in raw
    with wave.open(io.BytesIO(raw), "rb") as w:
        assert w.getframerate() == 16000
        assert w.getnframes() == 1000
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2


def test_play_accepts_int16(np, play):
    data = np.array([-32768, 0, 32767, 1000], dtype=np.int16)
    carrier = play(data, 8000)
    _b64, raw = _decode_wav(carrier)
    with wave.open(io.BytesIO(raw), "rb") as w:
        assert w.getframerate() == 8000
        assert w.getnframes() == 4
        assert w.getnchannels() == 1
        frames = np.frombuffer(w.readframes(4), dtype="<i2")
    assert frames.tolist() == data.tolist()


def test_play_stereo(np, play):
    # channels-first (2, N): left ramps up, right is silent.
    left = np.linspace(-1.0, 1.0, 500, dtype=np.float32)
    right = np.zeros(500, dtype=np.float32)
    stereo = np.stack([left, right])  # shape (2, 500)
    carrier = play(stereo, 44100)
    _b64, raw = _decode_wav(carrier)
    with wave.open(io.BytesIO(raw), "rb") as w:
        assert w.getnchannels() == 2
        assert w.getnframes() == 500
        assert w.getframerate() == 44100
        frames = np.frombuffer(w.readframes(500), dtype="<i2").reshape(-1, 2)
    # Right channel is silent throughout; frames are interleaved L,R.
    assert np.all(frames[:, 1] == 0)


def test_play_stereo_samples_first_autodetected(np, play):
    # (N, 2) samples-first is auto-transposed to 2 channels.
    stereo = np.zeros((500, 2), dtype=np.float32)
    carrier = play(stereo, 22050)
    _b64, raw = _decode_wav(carrier)
    with wave.open(io.BytesIO(raw), "rb") as w:
        assert w.getnchannels() == 2
        assert w.getnframes() == 500


class _FakeHeaders:
    def __init__(self, host):
        self._host = host

    def get(self, key, default=""):
        if key == "Host":
            return self._host
        return default


def _host_ok(host):
    # Exercise the exact Handler._host_ok logic against a fake headers object,
    # without binding a socket.
    handler = kernel_server.Handler.__new__(kernel_server.Handler)
    handler.headers = _FakeHeaders(host)
    return kernel_server.Handler._host_ok(handler)


def test_host_ok():
    assert _host_ok("127.0.0.1") is True
    assert _host_ok("localhost") is True
    # port stripping (rsplit on the last colon)
    assert _host_ok("127.0.0.1:5001") is True
    assert _host_ok("localhost:5001") is True
    # IPv6 loopback arrives bracketed with a port in real Host headers;
    # rsplit strips the port, strip("[]") removes the brackets -> "::1".
    assert _host_ok("[::1]:5001") is True
    # rejected
    assert _host_ok("evil.com") is False
    assert _host_ok("evil.com:5001") is False
    assert _host_ok("") is False


def test_rich_audio_branch():
    class Dummy:
        def _repr_audio_wav_(self):
            return "AAA="

    out = kernel_server._rich_repr(Dummy())
    assert out == {"type": "audio/wav", "data": "AAA="}


def test_rich_audio_branch_precedes_others():
    # An object offering both audio and html should render as audio (audio first).
    class DummyBoth:
        def _repr_audio_wav_(self):
            return "QkJC"

        def _repr_html_(self):
            return "<b>hi</b>"

    out = kernel_server._rich_repr(DummyBoth())
    assert out == {"type": "audio/wav", "data": "QkJC"}


# ---- run_prompt provider routing (patched SDKs, no network) -----------------
import types as _types


def _install_fake_sdk(monkeypatch, modname, ctor, kind, captured):
    """Inject a fake provider SDK into sys.modules. The fake records the client's
    api_key and the create(**kw) call into `captured` so a test can assert shape
    without any network. `kind` picks the response object each SDK returns."""
    mod = _types.ModuleType(modname)

    class _Create:
        def create(self, **kw):
            captured.update(kw)
            if kind == "anthropic":                    # a thinking block may come first
                return _types.SimpleNamespace(stop_reason="end_turn", content=[
                    _types.SimpleNamespace(type="thinking", thinking=""),
                    _types.SimpleNamespace(type="text", text="ok")])
            return _types.SimpleNamespace(              # .choices[0].message.content
                choices=[_types.SimpleNamespace(message=_types.SimpleNamespace(content="ok"))])

    if kind == "anthropic":
        class _Client:
            def __init__(self, api_key=None): captured["api_key"] = api_key
            messages = _Create()
    else:
        class _Client:
            def __init__(self, api_key=None): captured["api_key"] = api_key
            chat = _types.SimpleNamespace(completions=_Create())

    setattr(mod, ctor, _Client)
    monkeypatch.setitem(sys.modules, modname, mod)


def test_run_prompt_routes_to_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-a")
    cap = {}
    _install_fake_sdk(monkeypatch, "anthropic", "Anthropic", "anthropic", cap)
    out = kernel_server.run_prompt("d", "hello", "claude", context="ctx")
    assert out == "ok"
    assert cap["api_key"] == "sk-a"
    assert cap["model"] == kernel_server.MODEL_NAMES["claude"]
    assert cap["messages"] == [{"role": "user", "content": "hello"}]
    assert cap.get("system")                           # non-empty context → preamble


def test_run_prompt_routes_to_openai(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-o")
    cap = {}
    _install_fake_sdk(monkeypatch, "openai", "OpenAI", "openai", cap)
    out = kernel_server.run_prompt("d", "hello", "codex", context="ctx")
    assert out == "ok"
    assert cap["api_key"] == "sk-o"
    assert cap["model"] == kernel_server.MODEL_NAMES["codex"]
    # newer param name (reasoning-tier models reject legacy max_tokens)
    assert cap["max_completion_tokens"] == kernel_server.MAX_TOKENS
    assert cap["messages"][-1] == {"role": "user", "content": "hello"}
    assert cap["messages"][0]["role"] == "system"      # context inserted first


def test_run_prompt_routes_to_zhipu(monkeypatch):
    monkeypatch.setenv("ZHIPU_API_KEY", "sk-z")
    cap = {}
    _install_fake_sdk(monkeypatch, "zai", "ZhipuAiClient", "zhipu", cap)
    out = kernel_server.run_prompt("d", "hello", "glm", context="ctx")
    assert out == "ok"
    assert cap["api_key"] == "sk-z"
    assert cap["model"] == kernel_server.MODEL_NAMES["glm"]


def test_claude_answer_without_text_says_why(monkeypatch):
    fake = _types.ModuleType("anthropic")
    reply = _types.SimpleNamespace(stop_reason="max_tokens", content=[
        _types.SimpleNamespace(type="thinking", thinking="")])
    fake.Anthropic = lambda api_key=None: _types.SimpleNamespace(
        messages=_types.SimpleNamespace(create=lambda **kw: reply))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    assert "max_tokens" in kernel_server._call_claude("sk-a", "hello")


def test_zhipu_real_sdk_request(monkeypatch):
    """The installed GLM SDK, against a local transport: endpoint, auth and answer."""
    import json
    httpx = pytest.importorskip("httpx")
    zai = pytest.importorskip("zai")
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"],
                    body=json.loads(request.content))
        return httpx.Response(200, json={
            "id": "1", "created": 1, "model": "glm-4", "choices": [
                {"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    real = zai.ZhipuAiClient
    monkeypatch.setattr(zai, "ZhipuAiClient", lambda api_key: real(
        api_key=api_key, http_client=httpx.Client(transport=httpx.MockTransport(handler))))
    assert kernel_server._call_zhipu("id.secret", "hello") == "ok"
    assert seen["url"] == "https://open.bigmodel.cn/api/paas/v4/chat/completions"
    assert seen["auth"].startswith("Bearer ")
    assert [m["role"] for m in seen["body"]["messages"]] == ["system", "user"]
    assert seen["body"]["messages"][-1]["content"] == "hello"


def test_run_prompt_reports_missing_sdk(monkeypatch):
    import importlib
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-a")     # key present…
    orig = importlib.import_module
    monkeypatch.setattr(importlib, "import_module",     # …but the SDK won't import
                        lambda n, *a, **k: (_ for _ in ()).throw(ImportError())
                        if n == "anthropic" else orig(n, *a, **k))
    out = kernel_server.run_prompt("d", "hello", "claude")
    assert "SDK not installed" in out


def test_run_prompt_without_key_is_offline_stub(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("dandelion.secrets_store.key_for_model", lambda m: None)
    out = kernel_server.run_prompt("d", "hello", "claude")
    assert "no API key" in out


# ---- cell source: what a cell defines can be read back -----------------------
def test_cell_source_survives_for_inspect():
    """Each run's code is kept in linecache under a name of its own, so inspect finds
    a class defined in an earlier cell (Kiln compiles agents from their source)."""
    dialog = "test-cell-source"
    kernel_server.run_code(dialog, "class Dot:\n    def step(self, dt):\n        return dt * 2\n")
    kernel_server.run_code(dialog, "x = 1")            # a later cell must not replace it
    out, _ = kernel_server.run_code(
        dialog,
        "import inspect, linecache\nlinecache.checkcache()\nprint(inspect.getsource(Dot.step))")
    assert "return dt * 2" in out
    kernel_server.run_code(dialog, "s = 'a\u2028b'\ndef g():\n    return 3\n")   # a line separator in a string
    out, _ = kernel_server.run_code(dialog, "print(inspect.getsource(g))")
    assert "return 3" in out
    out, _ = kernel_server.run_code(dialog, "1 / 0")
    assert "ZeroDivisionError" in out
    assert kernel_server.KERNELS.pop(dialog)


def test_an_error_says_which_line_failed():
    def run(code):
        return kernel_server.run_code("test/errors", code)[0]
    try:
        run("def f(x):\n    return 1 / x\n\nclass Boom(Exception):\n    pass")
        out = run("print('hi', end='')\nf(0)")
        assert out.startswith("hi\nTraceback") and out.endswith("\nZeroDivisionError: division by zero")
        assert "  This cell, line 2\n    f(0)\n" in out
        assert "  An earlier cell, line 2, in f\n    return 1 / x\n" in out
        assert "kernel_server" not in out and "dialog-cell" not in out
        # the error behind it too; a class made in a cell goes by its own name
        out = run("import json\ntry:\n    json.loads('{')\nexcept Exception as e:\n    raise Boom('no') from e")
        assert "This cell, line 3" in out and 'File "json/decoder.py"' in out
        assert "direct cause" in out and out.endswith("\nBoom: no")
        out = run("x = 1\ny = = 2")
        assert out.startswith("  This cell, line 2\n    y = = 2\n") and out.endswith("SyntaxError: invalid syntax")
        assert run("  x = 1\n y = 2").splitlines()[-1].startswith("IndentationError: ")
        out = run("!echo a\nx = = 1")                        # a shell line above changes nothing
        assert "This cell, line 2" in out and "__dandelion_sh__" not in out
        assert run("raise SystemExit(3)") == "SystemExit: 3"
        out = run("class B(Exception):\n    def __str__(self): raise ValueError\nraise B()")
        assert "This cell, line 3" in out and out.endswith("B: <exception str() failed>")
        assert len(run("def h(n): return h(n)\nh(0)")) < 1500    # not a thousand times the same line
    finally:
        kernel_server.KERNELS.pop("test/errors", None)


def test_a_long_way_through_a_library_is_shortened(tmp_path, monkeypatch):
    (tmp_path / "deep_lib.py").write_text(
        "def go(n):\n    if n == 0:\n        raise ValueError('deep')\n    return [go, back][n % 2](n - 1)\n"
        "def back(n):\n    return go(n)\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    out, _ = kernel_server.run_code("test/deep", "import deep_lib\ndeep_lib.go(8)")
    kernel_server.KERNELS.pop("test/deep", None)
    assert "  This cell, line 2\n" in out and "more steps inside libraries\n" in out
    assert out.count("deep_lib.py") == 2 and out.endswith("\n    raise ValueError('deep')\nValueError: deep")
