"""The model picker follows what the sign-ins and keys can use (dandelion/models.py)."""
import json
import stat
import sys
import types

import pytest
from fasthtml.common import to_xml

from dandelion import claude_cli, codex_cli, models, secrets_store

ALL = ["low", "medium", "high", "xhigh", "max"]
CLAUDE = [{"value": "opus", "name": "Opus 5.6", "efforts": ALL, "older": False},
          {"value": "haiku", "name": "Haiku 5.5", "efforts": ALL, "older": False},
          {"value": "claude-opus-5-5", "name": "Opus 5.5", "efforts": ALL, "older": True},
          {"value": "claude-haiku-4-5-20251001", "name": "Haiku 4.5", "efforts": [], "older": True}]


def _offered(**known):
    from dandelion.targets import list_models
    models._KNOWN.update(known)
    return {m["id"]: m for m in models.offered(list_models())}


def test_nothing_known_leaves_the_configured_list():
    from dandelion.targets import list_models
    assert [(m["id"], m["label"]) for m in models.offered(list_models())] == \
        [(m["id"], m["label"]) for m in list_models()]


def test_claude_list_names_versions_adds_and_hides():
    got = _offered(claude=CLAUDE)
    assert got["claude-opus-high"]["label"] == "Claude · Opus 5.6 high"
    assert got["claude-haiku-high"] == {"id": "claude-haiku-high", "label": "Claude · Haiku 5.5 high",
                                        "group": "main"}
    assert got["claude-opus-5-5-high"]["group"] == "older" and "claude-opus-5-5-low" not in got
    assert got["claude-haiku-4-5-20251001"]["label"] == "Claude · Haiku 4.5"
    assert "claude-sonnet-high" not in got and "claude-fable-high" not in got   # not on this plan
    assert "claude" in got and "codex-default-high" in got                      # not asked: kept


def test_an_effort_the_model_lacks_is_not_offered():
    got = _offered(claude=[{"value": "opus", "name": "Opus 4.6", "efforts": ["low", "high"], "older": False}])
    assert "claude-opus-high" in got and "claude-opus-max" not in got


def test_signed_out_hides_that_provider_only():
    got = _offered(claude=[], codex=[], api=[])
    assert list(got) == ["glm"]


def test_codex_list():
    got = _offered(codex=[{"value": "gpt-6-luna", "efforts": ["low", "high"]}])
    assert got["codex-gpt-6-luna-high"]["label"] == "Codex · GPT-6 Luna high"
    assert "codex-default-high" in got and "codex-gpt-5.6-luna-low" not in got


def test_api_key_list():
    got = _offered(api=[{"value": v} for v in (
        "claude-opus-5-6", "claude-sonnet-5-6", "claude-opus-5-5", "claude-haiku-4-5-20251001")])
    assert got["claude-api-opus"]["label"] == "Claude API · Opus 5.6"
    assert "claude-api-fable" not in got and "claude-api-opus-5-6" not in got
    assert got["claude-api-opus-5-5"] == {"id": "claude-api-opus-5-5", "label": "Claude API · Opus 5.5",
                                          "group": "older"}
    assert got["claude-api-haiku-4-5-20251001"]["group"] == "main"


@pytest.mark.parametrize("mid, flags", [
    ("claude-opus-high", ("opus", "high")), ("claude-haiku-low", ("haiku", "low")),
    ("claude-opus-5-5-high", ("claude-opus-5-5", "high")),
    ("claude-haiku-4-5-20251001", ("claude-haiku-4-5-20251001", None)),
    ("claude-api-opus-5-5", (None, None)), ("claude", (None, None)), (None, (None, None))])
def test_claude_ids_become_flags(mid, flags):
    assert claude_cli._model_config(mid) == flags


def test_codex_ids_become_flags():
    assert codex_cli._model_config("codex-gpt-5.6-terra-ultra") == ("gpt-5.6-terra", "ultra")
    assert codex_cli._model_config("codex-gpt-5.5-high") == (None, "high")      # retired: the default


def test_api_entries_use_the_key_not_the_subscription(monkeypatch):
    import dandelion.app as app
    import server.kernel_server as ks
    from dandelion.client import MockBackend
    for mid in ("claude-api-opus", "claude-api-opus-5-5"):
        assert not app._can_stream(MockBackend(), mid) and not ks._is_claude_cli_model(mid)
    assert app._can_stream(MockBackend(), "claude-opus-5-5-high")
    seen = {}

    class Client:
        def __init__(self, api_key): seen["key"] = api_key
        @property
        def messages(self): return self
        def create(self, **kw):
            seen.update(kw)
            return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text="ok")])
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=Client))
    monkeypatch.setattr(secrets_store, "get_key", lambda env: "sk" if env == "ANTHROPIC_API_KEY" else None)
    assert ks.run_prompt("d/models", "hi", "claude-api-opus-5-5") == "ok"
    assert (seen["key"], seen["model"]) == ("sk", "claude-opus-5-5")


def test_picker_shows_the_list_and_keeps_the_model_in_use(monkeypatch):
    import dandelion.app as app
    monkeypatch.setattr(app.claude_cli, "claude_bin", lambda: "/bin/claude")
    monkeypatch.setattr(app.codex_cli, "codex_bin", lambda: None)
    monkeypatch.setattr(app.secrets_store, "get_key", lambda env: None)
    monkeypatch.setitem(app.STATE, "model", "claude-sonnet-high")       # not in the list any more
    monkeypatch.setattr(claude_cli, "list_models", lambda: CLAUDE)
    first = to_xml(app.ModelSelect())
    models.wait(5)
    html = to_xml(app.model_picker())
    assert "Claude · Opus 5.6 high" in html and "Earlier versions" in html
    assert 'value="claude-sonnet-high" selected' in html and "/model/picker" not in html
    assert "/model/picker" in first or "Opus 5.6" in first              # asks again if it was early


def test_a_new_key_asks_again_and_a_failure_keeps_the_last_answer(monkeypatch):
    lists = iter([[{"value": "claude-opus-5-6"}], None])
    monkeypatch.setattr(models, "_api_list", lambda: next(lists))
    models.refresh(); models.wait(5)
    models.refresh(max_age=0); models.wait(5)
    assert models._KNOWN["api"] == [{"value": "claude-opus-5-6"}] and next(lists, "used") == "used"


def _script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(f"#!{sys.executable}\nimport json, sys\n{body}")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


@pytest.mark.real_auth_probes
def test_claude_is_asked_without_a_prompt(tmp_path, monkeypatch):
    def fake(account):
        reply = {"type": "control_response", "response": {"response": {"account": account, "models": [
            {"value": "default", "displayName": "Default"}, {"value": "opus[1m]", "displayName": "1M"},
            {"value": "opus", "displayName": "Opus 5.6", "supportedEffortLevels": ALL}]}}}
        return _script(tmp_path, "claude", "assert json.loads(sys.stdin.read())['request'] == "
                       f"{{'subtype': 'initialize'}}\nprint('noise')\nprint({json.dumps(reply)!r})\n")
    monkeypatch.setattr(claude_cli, "claude_bin", lambda: fake({"subscriptionType": "max"}))
    assert claude_cli.list_models() == [{"value": "opus", "name": "Opus 5.6", "efforts": ALL, "older": False}]
    monkeypatch.setattr(claude_cli, "claude_bin",
                        lambda: fake({"tokenSource": "none", "apiProvider": "firstParty"}))
    assert claude_cli.list_models() == []
    monkeypatch.setattr(claude_cli, "claude_bin", lambda: _script(tmp_path, "old", "sys.exit(2)\n"))
    assert claude_cli.list_models() is None


@pytest.mark.real_auth_probes
def test_codex_is_asked_and_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_cli, "codex_bin", lambda: _script(tmp_path, "codex", """
if sys.argv[1] == "login": print("Logged in using ChatGPT"); sys.exit()
for line in sys.stdin:                       # serves until stopped, like the real one
    d = json.loads(line)
    if d.get("method") == "model/list":
        e = [{"reasoningEffort": "high"}]
        print(json.dumps({"id": d["id"], "result": {"data": [
            {"model": "gpt-6-luna", "hidden": False, "supportedReasoningEfforts": e},
            {"model": "secret", "hidden": True, "supportedReasoningEfforts": e}]}}), flush=True)
"""))
    assert codex_cli.list_models() == [{"value": "gpt-6-luna", "efforts": ["high"]}]
    monkeypatch.setattr(codex_cli, "auth_status", lambda: {"logged_in": False})
    assert codex_cli.list_models() == []
