"""Load and resolve SolveIt target profiles from targets.yaml."""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass
class SSHConfig:
    host: str
    remote_port: int = 5001
    local_port: int = 5101
    start_cmd: str | None = None


@dataclass
class Target:
    name: str
    url: str
    token: str
    ssh: SSHConfig | None = None
    backend: str = "solveit"      # 'solveit' (real client) | 'kernel' (bundled server)

    @property
    def is_remote(self) -> bool:
        return self.ssh is not None


def _config_path(explicit: str | os.PathLike | None = None) -> Path:
    """Find targets.yaml: explicit arg > $DANDELION_CONFIG > package-adjacent default."""
    if explicit:
        return Path(explicit)
    env = os.environ.get("DANDELION_CONFIG")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "targets.yaml"


def _resolve_token(raw: dict) -> str:
    """A target may give `token` directly or name an env var via `token_env`.

    We never raise here: a missing token is a normal runtime state (you haven't
    exported it yet). We return "" so the UI can still load and the doctor/
    connection layer can report it clearly instead of crashing on switch.
    """
    if raw.get("token"):
        return str(raw["token"])
    env_name = raw.get("token_env")
    if env_name:
        return os.environ.get(env_name, "")
    # Fall back to solveit_client's own convention.
    return os.environ.get("SOLVEIT_TOKEN", "dummy")


_CONFIG: dict = {}                           # the last config read, by path and time


def load_config(path: str | os.PathLike | None = None) -> dict:
    cfg_path = _config_path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(f"No target config at {cfg_path}")
    st = cfg_path.stat()
    key = (str(cfg_path), st.st_mtime_ns, st.st_size)
    if _CONFIG.get("key") != key:            # rendering asks for it once per AI answer
        with open(cfg_path, encoding="utf-8") as f:
            _CONFIG.update(cfg=yaml.safe_load(f), key=key)
    return copy.deepcopy(_CONFIG["cfg"])


def list_targets(path: str | os.PathLike | None = None) -> list[str]:
    return list(load_config(path).get("targets", {}).keys())


def target_label(name: str, path: str | os.PathLike | None = None) -> str:
    """What the switcher calls a target: its `label`, or its name."""
    return str((load_config(path).get("targets", {}).get(name) or {}).get("label") or name)


def list_models(path: str | os.PathLike | None = None) -> list[dict]:
    """Return [{'id','label'}, ...] of selectable AI models for prompts."""
    cfg = load_config(path)
    models = cfg.get("models") or [{"id": "claude", "label": "Claude"}]
    return models


def settings_path() -> Path:
    """Your own choices on this computer: $DANDELION_SETTINGS or ~/.config/dandelion/settings.json."""
    env = os.environ.get("DANDELION_SETTINGS")
    if env:
        return Path(env).expanduser()
    from .datadir import config_dir
    return config_dir() / "settings.json"


def _settings() -> dict:
    try:
        v = json.loads(settings_path().read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def save_default_model(mid: str) -> None:
    """Keep the default chosen in Settings, over the one in targets.yaml."""
    p = settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp")
    tmp.write_text(json.dumps({**_settings(), "default_model": mid}, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def default_model(path: str | os.PathLike | None = None) -> str:
    """The one chosen in Settings, else targets.yaml's (always that for an explicit `path`)."""
    mine = None if path else _settings().get("default_model")
    if isinstance(mine, str) and mine:
        return mine
    cfg = load_config(path)
    return cfg.get("default_model") or list_models(path)[0]["id"]


# Where a Codex default falls back to when the `codex` binary is missing.
_CODEX_MISSING_FALLBACK = "claude-opus-high"


def effective_default_model(path: str | os.PathLike | None = None) -> str:
    """The configured `default_model`, made resilient to a missing Codex CLI.

    Codex stays the committed default (it works on machines that have it), but if
    the default routes to the Codex CLI and the `codex` binary isn't installed on
    THIS machine, fall back to Claude Opus high — so a fresh session lands on a
    model that actually runs here instead of erroring on every prompt. The probe
    is best-effort and only substitutes when the fallback is itself a known model."""
    mid = default_model(path)
    if isinstance(mid, str) and mid.startswith("codex-"):
        try:
            from .codex_cli import codex_bin
            if codex_bin() is None and any(
                    m["id"] == _CODEX_MISSING_FALLBACK for m in list_models(path)):
                return _CODEX_MISSING_FALLBACK
        except Exception:  # noqa: BLE001 — availability probe never blocks resolution
            pass
    return mid


def get_target(name: str | None = None, path: str | os.PathLike | None = None) -> Target:
    cfg = load_config(path)
    targets = cfg.get("targets", {})
    name = name or os.environ.get("DANDELION_TARGET") or cfg.get("default")
    if name not in targets:
        raise KeyError(f"Unknown target '{name}'. Known: {', '.join(targets)}")
    raw = targets[name]
    ssh_raw = raw.get("ssh")
    ssh = (
        SSHConfig(
            host=ssh_raw["host"],
            remote_port=int(ssh_raw.get("remote_port", 5001)),
            local_port=int(ssh_raw.get("local_port", 5101)),
            start_cmd=ssh_raw.get("start_cmd"),
        )
        if ssh_raw
        else None
    )
    return Target(name=name, url=raw["url"], token=_resolve_token(raw), ssh=ssh,
                  backend=raw.get("backend", "solveit"))
