"""API keys for the AI providers, saved by the GUI in ``~/.autograder/credentials.json`` (mode 0600).

One key per provider (``anthropic``, ``openai``, ``gemini``, ``muse``). A provider's environment
variable (ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY / GOOGLE_API_KEY, MUSE_API_KEY /
MODEL_API_KEY) always wins over the saved key. Functions default to Anthropic so older callers keep
working."""

from __future__ import annotations

import json
import os
from pathlib import Path

from autograder.providers import PROVIDERS

CRED_FILE = Path.home() / ".autograder" / "credentials.json"


def _field(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError(f"unknown AI provider {provider!r}")
    return f"{provider}_api_key"


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def env_api_key(provider: str = "anthropic") -> tuple[str | None, str | None]:
    """(key, name of the environment variable it came from)."""
    for name in PROVIDERS[provider]["env"]:
        if os.environ.get(name):
            return os.environ[name], name
    return None, None


def saved_api_key(path: Path | None = None, provider: str = "anthropic") -> str | None:
    return _read(path or CRED_FILE).get(_field(provider)) or None


def save_api_key(key: str, path: Path | None = None, provider: str = "anthropic") -> None:
    path = path or CRED_FILE
    key = key.strip()
    if not key:
        raise ValueError("empty API key")
    data = _read(path)
    data[_field(provider)] = key
    _write(path, data)


def forget_api_key(path: Path | None = None, provider: str = "anthropic") -> None:
    path = path or CRED_FILE
    data = _read(path)
    if data.pop(_field(provider), None) is not None:
        _write(path, data)


def api_key_status(path: Path | None = None, provider: str = "anthropic") -> dict:
    """Where the key comes from, without revealing it."""
    env, _ = env_api_key(provider)
    saved = saved_api_key(path, provider)
    key, source = (env, "environment") if env else (saved, "saved") if saved else (None, None)
    return {"set": bool(key), "source": source, "hint": f"...{key[-4:]}" if key and len(key) > 8 else None}


def all_key_status(path: Path | None = None) -> dict[str, dict]:
    out = {}
    for pid in PROVIDERS:
        st = api_key_status(path, pid)
        st["env"] = env_api_key(pid)[1] or PROVIDERS[pid]["env"][0]
        out[pid] = st
    return out


def resolve_api_key(path: Path | None = None, provider: str = "anthropic") -> str | None:
    return env_api_key(provider)[0] or saved_api_key(path, provider)
