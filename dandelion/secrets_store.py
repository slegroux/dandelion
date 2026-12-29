"""API-key storage for the LLM providers behind each model.

Keys are saved to a JSON file outside the repo (so they're never committed):
    $DANDELION_SECRETS  (if set)  else  ~/.config/dandelion/secrets.json
The file is written with 0600 perms. An environment variable always wins over
the stored file, so CI / shell exports keep working.

Both the web app and the kernel server import this module, so a key you save in
Settings is immediately usable by the server that answers prompts.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

# model id -> (provider label, env var the SDKs read)
PROVIDERS: dict[str, tuple[str, str]] = {
    "claude": ("Anthropic", "ANTHROPIC_API_KEY"),
    "claude-api-opus": ("Anthropic", "ANTHROPIC_API_KEY"),
    "claude-api-fable": ("Anthropic", "ANTHROPIC_API_KEY"),
    "glm": ("Zhipu", "ZHIPU_API_KEY"),
    "codex": ("OpenAI", "OPENAI_API_KEY"),
}

# Providers shown in Settings. The OpenAI SDK route remains internally supported
# as `codex` for explicit calls/tests, but the UI keeps only Codex CLI to avoid
# presenting two "Codex" choices.
SETTINGS_PROVIDERS = {k: PROVIDERS[k] for k in ("claude", "glm")}


def secrets_path(write: bool = False) -> Path:
    """Where keys are saved. For reading (`write` False), a copy left under an old
    data root (~/.config/pappus, …) stands in until the first save writes here."""
    env = os.environ.get("DANDELION_SECRETS")
    if env:
        return Path(env).expanduser()
    from .datadir import config_dir, legacy_file
    p = config_dir() / "secrets.json"
    if write or p.exists():
        return p
    return legacy_file("secrets.json") or p


def load() -> dict:
    p = secrets_path()
    if p.exists():
        try:
            v = json.loads(p.read_text())
            return v if isinstance(v, dict) else {}
        except (ValueError, OSError):
            return {}
    return {}


def _keep_unreadable(p: Path) -> None:
    """Set a keys file that doesn't parse (a hand edit gone wrong) aside, rather than
    write over it: the other keys are still in it."""
    try:
        if not p.exists() or isinstance(json.loads(p.read_text()), dict):
            return
    except ValueError:
        pass
    aside = p.with_name(f"{p.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    os.replace(p, aside)
    os.chmod(aside, 0o600)
    print(f"[dandelion] WARNING: {p} could not be read; kept as {aside.name}", file=sys.stderr)


def save(provider_env: str, key: str) -> None:
    """Persist one key by its env-var name (e.g. ANTHROPIC_API_KEY)."""
    p = secrets_path(write=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = load()
    if not data:
        _keep_unreadable(p)
    key = (key or "").strip()
    if key:
        data[provider_env] = key
    else:
        data.pop(provider_env, None)        # empty value clears it
    # Write via a 0600 temp file + atomic rename so the key material is never
    # readable in a world-readable window (mkstemp creates the file 0600 from the
    # start, unlike write_text()+chmod which is briefly 0644).
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".secrets-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, indent=2))
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get_key(provider_env: str) -> str | None:
    """Env var wins, then the stored file."""
    return os.environ.get(provider_env) or load().get(provider_env)


def key_for_model(model_id: str) -> str | None:
    if str(model_id).startswith("claude-api-"):      # any model the Anthropic key can use
        model_id = "claude"
    label_env = PROVIDERS.get(model_id)
    return get_key(label_env[1]) if label_env else None


def status() -> list[dict]:
    """For the Settings UI: one row per provider with whether a key is set."""
    out = []
    for model_id, (label, env) in SETTINGS_PROVIDERS.items():
        key = get_key(env)
        out.append({
            "model": model_id,
            "label": label,
            "env": env,
            "set": bool(key),
            "masked": (key[:3] + "…" + key[-4:]) if key and len(key) > 8 else ("set" if key else ""),
            "from_env": bool(os.environ.get(env)),
        })
    return out
