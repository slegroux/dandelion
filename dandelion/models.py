"""Which AI models this computer's sign-ins and keys can use, for the picker.

`targets.yaml` lists the models Dandelion knows by name. What an account may use
changes without it (a new Opus, another plan), so each provider is asked:

- Claude subscription: the `claude` CLI's initialize reply (the Agent SDK's
  `supportedModels()`). No prompt is sent, so it uses none of the plan.
- ChatGPT subscription: `model/list` on `codex app-server`.
- Anthropic API key: the Models API.

The answers live in memory and are fetched in the background: a page never waits for
them. Until one arrives, or when a provider can't be asked, the names in `targets.yaml`
stand as they are.
"""
from __future__ import annotations

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import claude_cli, codex_cli, secrets_store

# The models the "Claude API" entries of targets.yaml name. Any other model a key can use
# is offered as `claude-api-<the rest of its id>`.
API_MODELS = {
    "claude": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-6"),
    "claude-api-opus": "claude-opus-5-6",
    "claude-api-fable": "claude-fable-5-2",
}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAIN, EFFORT, OLDER = "main", "effort", "older"       # the picker's groups

_TTL = 6 * 3600
_RETRY = 300                                          # after a provider could not be asked
_LOCK = threading.Lock()
_KNOWN: dict[str, list[dict] | None] = {}             # provider -> its models; None = not known
_RUN: dict = {"at": None, "thread": None, "again": False}


def api_model(mid: str | None) -> str | None:
    """The Anthropic model id behind a "Claude API" entry, or None for any other entry."""
    if mid in API_MODELS:
        return API_MODELS[mid]
    if isinstance(mid, str) and mid.startswith("claude-api-"):
        return "claude-" + mid.removeprefix("claude-api-")
    return None


def _api_list(timeout: float = 10.0) -> list[dict] | None:
    """The models the Anthropic key can use, newest first. [] = no key, or a refused one."""
    key = secrets_store.get_key("ANTHROPIC_API_KEY")
    if not key:
        return []
    try:
        import anthropic
    except ImportError:
        return None
    try:
        client = anthropic.Anthropic(api_key=key, timeout=timeout, max_retries=1)
        return [{"value": m.id} for m in client.models.list(limit=100)]
    except anthropic.AuthenticationError:
        return []
    except Exception:  # noqa: BLE001 — offline, or a key that may not list: not known
        return None


def _fetch() -> None:
    asks = {"claude": claude_cli.list_models, "codex": codex_cli.list_models, "api": _api_list}
    while True:
        with ThreadPoolExecutor(max_workers=len(asks)) as pool:
            jobs = {k: pool.submit(f) for k, f in asks.items()}
        missed = False
        for k, job in jobs.items():
            got = None if job.exception() else job.result()
            if got is not None:                       # a failed ask keeps the last answer
                _KNOWN[k] = got
            missed = missed or got is None
        with _LOCK:
            _RUN["at"] = time.monotonic() - (_TTL - _RETRY if missed else 0)
            if not _RUN["again"]:
                _RUN["thread"] = None
                return
            _RUN["again"] = False                     # a key changed meanwhile: ask again


def refresh(max_age: float = _TTL) -> None:
    """Ask the providers in the background, unless the answers are younger than `max_age`."""
    with _LOCK:
        if _RUN["thread"] is not None:
            _RUN["again"] = _RUN["again"] or max_age <= 0
            return
        if _RUN["at"] is not None and time.monotonic() - _RUN["at"] < max_age:
            return
        _RUN["thread"] = threading.Thread(target=_fetch, daemon=True)
        _RUN["thread"].start()


def pending() -> bool:
    return _RUN["thread"] is not None


def wait(timeout: float) -> None:
    t = _RUN["thread"]
    if t is not None:
        t.join(timeout)


def forget() -> None:
    """Drop every answer (tests)."""
    with _LOCK:
        _KNOWN.clear()
        _RUN.update(at=None, thread=None, again=False)


def _name(value: str) -> str:
    """"claude-opus-5-5" -> "Opus 5.5", "gpt-5.6-luna" -> "GPT-5.6 Luna"."""
    if value.startswith("gpt-"):
        ver, _, rest = value[4:].partition("-")
        return f"GPT-{ver} {rest.replace('-', ' ').title()}".strip()
    family, *ver = re.sub(r"-\d{8}$", "", value.removeprefix("claude-")).split("-")
    return f"{family.title()} {'.'.join(ver)}".strip()


def label(mid: str) -> str | None:
    """A readable name for an id that targets.yaml doesn't list."""
    if api := api_model(mid):
        return f"Claude API · {_name(api)}"
    for cli, who in ((claude_cli, "Claude"), (codex_cli, "Codex")):
        if cli.is_cli_model(mid):
            value, effort = cli._model_config(mid)
            return f"{who} · {_name(value)} {effort or ''}".strip() if value else None
    return None


def _same(a: str, b: str) -> bool:
    """Whether two ids name one model: the API may add a date to the id."""
    strip = lambda s: re.sub(r"-\d{8}$", "", s)
    return strip(a) == strip(b)


def _group(effort: str | None) -> str:
    return MAIN if effort in ("high", None) else EFFORT


def _family(value: str) -> str:
    return value.removeprefix("claude-").split("-")[0]


def offered(configured: list[dict]) -> list[dict]:
    """`configured` (targets.yaml) narrowed to what the accounts can use, plus what they
    can use that it doesn't list: [{"id", "label", "group"}, ...]."""
    out, seen = [], set()

    def add(mid, text, group):
        if mid not in seen:
            seen.add(mid)
            out.append({"id": mid, "label": text, "group": group})

    claude, codex, api = (_KNOWN.get(k) for k in ("claude", "codex", "api"))
    for m in configured:
        mid, text = m["id"], m["label"]
        effort = None
        if claude_cli.is_cli_model(mid):
            value, effort = claude_cli._model_config(mid)
            if claude is not None and value:
                hit = next((x for x in claude if x["value"] == value), None)
                if hit is None or (effort and effort not in hit["efforts"]):
                    continue
                alias = value.title()                 # "Opus": say which one it is today
                if hit["name"].startswith(alias + " ") and hit["name"] not in text:
                    text = text.replace(alias, hit["name"], 1)
        elif codex_cli.is_cli_model(mid):
            value, effort = codex_cli._model_config(mid)
            if codex is not None and (not codex or value and value not in [x["value"] for x in codex]):
                continue
        elif (name := api_model(mid)) and api is not None:
            if not any(_same(x["value"], name) for x in api):
                continue
        add(mid, text, _group(effort))

    for x in claude or []:
        stem = "claude-" + x["value"].removeprefix("claude-")
        for effort in (x["efforts"] or [None]):
            if x["older"] and effort not in ("high", None):
                continue                              # one entry each: the list is long
            mid = f"{stem}-{effort}" if effort else stem
            text = f"Claude · {x['name']} {effort or ''}".strip()
            add(mid, text, OLDER if x["older"] else _group(effort))
    for x in codex or []:
        for effort in x["efforts"]:
            mid = f"codex-{x['value']}-{effort}"
            add(mid, label(mid), _group(effort))
    named = [API_MODELS[m["id"]] for m in out if m["id"] in API_MODELS]
    families = {_family(n) for n in named}
    for x in api or []:                               # newest first
        value = x["value"]
        if not value.startswith("claude-") or any(_same(value, n) for n in named):
            continue
        mid = "claude-api-" + value.removeprefix("claude-")
        add(mid, label(mid), OLDER if _family(value) in families else MAIN)
        families.add(_family(value))
    whose = lambda m: ("claude" if claude_cli.is_cli_model(m["id"]) else
                       "codex" if codex_cli.is_cli_model(m["id"]) else
                       "api" if api_model(m["id"]) else m["id"])
    order = list(dict.fromkeys(map(whose, out)))      # each provider's models together
    return sorted(out, key=lambda m: order.index(whose(m)))
