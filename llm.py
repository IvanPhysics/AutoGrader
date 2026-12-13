"""The AI model clients. One interface, four providers:

* ``ClaudeLLM`` - Anthropic's Claude, through the official ``anthropic`` SDK. Every call streams
  (long thinking + many images can exceed non-streaming timeouts), uses adaptive thinking with an
  explicit effort level, and by default enables the server-side refusal fallback beta.
* ``OpenAILLM`` - OpenAI, through the Responses API (``POST /v1/responses``).
* ``MuseLLM`` - Meta's Muse models, through the Meta Model API's OpenAI-compatible Responses API
  (``POST https://api.meta.ai/v1/responses``).
* ``GeminiLLM`` - Google Gemini, through the Interactions API (``POST /v1beta/interactions``).

The non-Anthropic clients use plain HTTP (``requests``), so they need no extra packages.

Everything above this module builds requests in one format (Anthropic-style content blocks: ``text``,
``image`` and ``document`` with base64 sources); each client converts them for its provider. Every
client exposes ``text()``, ``json()`` (structured output against a JSON schema), ``usage``,
``cost()``, ``model``, ``provider`` and ``max_images``. Responses are logged to
``.autograder/llm_logs`` for auditing.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from autograder.providers import PRICES, PROVIDERS, default_model, provider_of_model  # noqa: F401 (re-export)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Claude models that accept the server-side refusal fallback. Others (Claude Haiku 5.5, older models)
# have none, so the parameter is left out for them.
FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-mythos-5-2", "claude-mythos-5-1",
                   "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class LLMError(RuntimeError):
    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status  # HTTP status, when the provider answered with an error


@dataclass
class Usage:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def add(self, other: "Usage") -> None:
        for k in asdict(self):
            setattr(self, k, getattr(self, k) + getattr(other, k))

    @classmethod
    def from_message(cls, msg: Any) -> "Usage":
        u = getattr(msg, "usage", None)
        g = lambda name: int(getattr(u, name, 0) or 0)  # noqa: E731
        return cls(1, g("input_tokens"), g("output_tokens"), g("cache_creation_input_tokens"), g("cache_read_input_tokens"))

    def cost(self, model: str) -> float | None:
        p = PRICES.get(model)
        if not p:
            return None
        return (
            self.input_tokens * p[0]
            + self.output_tokens * p[1]
            + self.cache_creation_input_tokens * p[2]
            + self.cache_read_input_tokens * p[3]
        ) / 1e6

    def to_dict(self) -> dict:
        return asdict(self)


def image_block(path: str | Path) -> dict:
    data = base64.standard_b64encode(Path(path).read_bytes()).decode()
    suffix = Path(path).suffix.lower()
    media = {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}.get(suffix, "image/jpeg")
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}


def pdf_block(path: str | Path, title: str | None = None) -> dict:
    data = base64.standard_b64encode(Path(path).read_bytes()).decode()
    block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}
    if title:
        block["title"] = title
    return block


def system_text(system: list[dict] | str) -> str:
    if isinstance(system, str):
        return system
    return "\n\n".join(b.get("text", "") for b in system if b.get("type", "text") == "text")


# ===================================================================================== base
class LLMBase:
    """Shared bookkeeping: usage totals, cost, logging and the text/json helpers."""

    provider = "?"
    # Upper bound on output tokens (thinking included) a request may ask for; larger asks are clamped.
    max_output_tokens = 128_000
    # Most images one request may carry.
    max_images = 100

    def __init__(self, model: str, effort: str = "high", log_dir: Path | None = None, max_retries: int = 4):
        self.model = model
        self.effort = effort
        self.log_dir = log_dir
        self._max_retries = max_retries
        self.usage = Usage()
        self._lock = threading.Lock()

    @property
    def label(self) -> str:
        return PROVIDERS.get(self.provider, {}).get("short", self.provider)

    def _request(self, *, system, content, max_tokens: int, schema: dict | None, effort: str | None, tag: str) -> tuple[str, Usage]:
        raise NotImplementedError

    def _record_usage(self, usage: Usage) -> None:
        with self._lock:
            self.usage.add(usage)

    def _write_log(self, tag: str, rec: dict) -> None:
        if not self.log_dir:
            return
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in tag)[:80]
            (self.log_dir / f"{time.strftime('%Y%m%d-%H%M%S')}_{safe}.json").write_text(json.dumps(rec, indent=1))
        except OSError:
            pass

    def _cut_off(self, max_tokens: int, seconds: float) -> LLMError:
        return LLMError(
            f"{self.label}'s answer was cut off: it reached the output limit of {max_tokens:,} tokens (its thinking "
            f"counts toward this) after {seconds / 60:.0f} min. Try a lower effort level in Settings (AI model)."
        )

    # ------------------------------------------------------------------ public helpers
    def text(self, system, content, *, max_tokens: int = 64000, effort: str | None = None, tag: str = "text") -> str:
        out, _ = self._request(system=system, content=content, max_tokens=max_tokens, schema=None, effort=effort, tag=tag)
        return out.strip()

    def json(
        self, system, content, schema: dict, *, max_tokens: int = 32000, effort: str | None = None, tag: str = "json"
    ) -> tuple[dict, Usage]:
        out, usage = self._request(
            system=system, content=content, max_tokens=max_tokens, schema=schema, effort=effort, tag=tag
        )
        try:
            return json.loads(_strip_fences(out)), usage
        except json.JSONDecodeError as e:
            raise LLMError(f"Model did not return valid JSON: {out[:300]!r}") from e

    def cost(self) -> float | None:
        return self.usage.cost(self.model)


def _strip_fences(s: str) -> str:
    """Some models wrap JSON in ```json fences even in structured-output mode."""
    m = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", s, re.S)
    return m.group(1) if m else s


# ================================================================================== Anthropic
class ClaudeLLM(LLMBase):
    provider = "anthropic"

    def __init__(
        self,
        model: str = "claude-opus-5-5",
        effort: str = "high",
        use_fallbacks: bool = True,
        log_dir: Path | None = None,
        client=None,
        max_retries: int = 4,
    ):
        super().__init__(model, effort, log_dir, max_retries)
        self.use_fallbacks = use_fallbacks
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import anthropic

            try:
                from autograder.credentials import resolve_api_key

                self._client = anthropic.Anthropic(
                    api_key=resolve_api_key(provider="anthropic"), max_retries=self._max_retries, timeout=900.0
                )
            except Exception as e:  # missing credentials etc.
                raise LLMError(
                    f"Could not create the Claude API client ({e}). Set ANTHROPIC_API_KEY or save a key in "
                    "the GUI's Settings (keys: https://platform.claude.com/settings/keys)."
                ) from e
        return self._client

    def _request(self, *, system, content, max_tokens, schema, effort, tag) -> tuple[str, Usage]:
        import anthropic

        max_tokens = min(max_tokens, self.max_output_tokens)
        output_config: dict[str, Any] = {"effort": effort or self.effort}
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            thinking={"type": "adaptive"},
            output_config=output_config,
        )
        if self.use_fallbacks and self.model in FALLBACK_MODELS:
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"

        t0 = time.time()
        try:
            with self.client.beta.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
        except anthropic.AuthenticationError as e:
            raise LLMError("Claude API rejected the credentials. Check ANTHROPIC_API_KEY.") from e
        except anthropic.BadRequestError as e:
            raise LLMError(f"Claude API rejected the request: {e.message}") from e
        except anthropic.RateLimitError as e:
            raise LLMError(f"Rate limited by the Claude API even after retries: {e.message}") from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Claude API error {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError(f"Could not reach the Claude API: {e}") from e

        usage = Usage.from_message(msg)
        self._record_usage(usage)
        text = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", "") == "text")
        self._write_log(tag, {
            "tag": tag, "provider": self.provider, "model": getattr(msg, "model", self.model), "id": getattr(msg, "id", None),
            "stop_reason": getattr(msg, "stop_reason", None), "usage": usage.to_dict(),
            "seconds": round(time.time() - t0, 1), "text": text,
        })

        if msg.stop_reason == "refusal":
            details = getattr(msg, "stop_details", None)
            raise LLMError(f"Claude declined this request ({getattr(details, 'category', None)}).")
        if msg.stop_reason == "max_tokens":
            raise self._cut_off(max_tokens, time.time() - t0)
        return text, usage


# ================================================================================ plain HTTP
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}


class HTTPLLM(LLMBase):
    """A client that POSTs JSON with ``requests``, retrying rate limits and server errors."""

    api_name = "API"
    timeout_s = 1800.0

    def __init__(self, model: str, effort: str = "high", log_dir: Path | None = None, max_retries: int = 4,
                 api_key: str | None = None, base_url: str | None = None, session=None):
        super().__init__(model, effort, log_dir, max_retries)
        self._api_key = api_key
        self.base_url = (base_url or self.default_base_url).rstrip("/")
        self._session = session

    default_base_url = ""

    @property
    def session(self):
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    @property
    def api_key(self) -> str:
        if self._api_key is None:
            from autograder.credentials import resolve_api_key

            self._api_key = resolve_api_key(provider=self.provider)
        if not self._api_key:
            info = PROVIDERS[self.provider]
            raise LLMError(
                f"No {info['label']} API key. Set {info['env'][0]} or save a key in the GUI's Settings "
                f"(keys: {info['keys_url']})."
            )
        return self._api_key

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    @staticmethod
    def _error_message(r) -> str:
        try:
            data = r.json()
        except ValueError:
            return (r.text or "")[:300]
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err)[:500]
        if isinstance(err, str):
            return err[:500]
        return json.dumps(data)[:300]

    def _post(self, url: str, body: dict) -> dict:
        import requests

        name = f"{self.label} {self.api_name}"
        for attempt in range(self._max_retries + 1):
            try:
                r = self.session.post(url, json=body, headers=self._headers(), timeout=(30, self.timeout_s))
            except requests.exceptions.ReadTimeout as e:  # the request may have run (and been billed): no retry
                raise LLMError(f"{name} did not answer within {self.timeout_s / 60:.0f} min.") from e
            except requests.exceptions.RequestException as e:
                if attempt >= self._max_retries:
                    raise LLMError(f"Could not reach the {name}: {e}") from e
                time.sleep(min(60.0, 2.0 * 2 ** attempt))
                continue
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError as e:
                    raise LLMError(f"{name} returned something that is not JSON: {r.text[:200]!r}") from e
            msg = self._error_message(r)
            if r.status_code in (401, 403):
                raise LLMError(f"{name} rejected the credentials ({msg}). Check the {self.label} API key in Settings.")
            if r.status_code in RETRY_STATUS and attempt < self._max_retries:
                try:
                    wait = float(r.headers.get("retry-after") or 0)
                except ValueError:
                    wait = 0.0
                time.sleep(min(120.0, max(wait, 2.0 * 2 ** attempt)))
                continue
            if r.status_code == 429:
                raise LLMError(f"Rate limited by the {name} even after retries: {msg}")
            if r.status_code in (400, 404, 422):
                raise LLMError(f"{name} rejected the request: {msg}", status=r.status_code)
            raise LLMError(f"{name} error {r.status_code}: {msg}")
        raise LLMError(f"{name}: giving up after {self._max_retries + 1} attempts")  # not reached

    def _send(self, url: str, body: dict, token_key: tuple[str, ...]) -> tuple[dict, int]:
        """POST, and if the server says the output limit is too high, retry with a smaller one.
        Returns (response, the output limit used). ``token_key`` is the path to the limit in ``body``."""
        for _ in range(3):
            try:
                return self._post(url, body), _get_path(body, token_key)
            except LLMError as e:
                limit = _get_path(body, token_key)
                too_big = (e.status == 400 and limit > 16_000
                           and re.search(r"max[_ ]?(output|completion)?[_ ]?tokens|output.*limit|maximum", str(e), re.I))
                if not too_big:
                    raise
                _set_path(body, token_key, limit // 2)
        return self._post(url, body), _get_path(body, token_key)


def _get_path(d: dict, path: tuple[str, ...]):
    for k in path:
        d = d[k]
    return d


def _set_path(d: dict, path: tuple[str, ...], value) -> None:
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value


# ============================================================================ OpenAI / Muse
class OpenAILLM(HTTPLLM):
    """OpenAI's Responses API. Student data is not stored (``store: false``)."""

    provider = "openai"
    api_name = "API"
    default_base_url = "https://api.openai.com/v1"
    max_output_tokens = 128_000
    image_detail: str | None = "high"  # handwriting: do not let the API shrink the page

    def reasoning_effort(self, effort: str) -> str | None:
        m = self.model.lower()
        if m.startswith(("gpt-4", "gpt-3")):
            return None  # no reasoning controls on these models
        if m.startswith("gpt-5"):
            return {"xhigh": "high", "max": "high"}.get(effort, effort)
        return effort  # GPT-6 models take low, medium, high, xhigh and max

    def convert(self, content: list[dict]) -> list[dict]:
        parts = []
        for b in content:
            t = b.get("type")
            if t == "text":
                parts.append({"type": "input_text", "text": b["text"]})
            elif t == "image":
                src = b["source"]
                part = {"type": "input_image", "image_url": f"data:{src['media_type']};base64,{src['data']}"}
                if self.image_detail:
                    part["detail"] = self.image_detail
                parts.append(part)
            elif t == "document":
                src = b["source"]
                name = b.get("title") or "document.pdf"
                parts.append({"type": "input_file", "filename": name,
                              "file_data": f"data:{src['media_type']};base64,{src['data']}"})
            else:
                raise LLMError(f"unsupported content block {t!r}")
        return parts

    def _request(self, *, system, content, max_tokens, schema, effort, tag) -> tuple[str, Usage]:
        body: dict[str, Any] = {
            "model": self.model,
            "instructions": system_text(system),
            "input": [{"role": "user", "content": self.convert(content)}],
            "max_output_tokens": min(max_tokens, self.max_output_tokens),
            "store": False,
        }
        level = self.reasoning_effort(effort or self.effort)
        if level:
            body["reasoning"] = {"effort": level}
        if schema is not None:
            body["text"] = {"format": {"type": "json_schema", "name": "autograder_result", "schema": schema, "strict": True}}

        t0 = time.time()
        data, limit = self._send(f"{self.base_url}/responses", body, ("max_output_tokens",))
        u = data.get("usage") or {}
        cached = int((u.get("input_tokens_details") or {}).get("cached_tokens") or 0)
        usage = Usage(1, max(0, int(u.get("input_tokens") or 0) - cached), int(u.get("output_tokens") or 0), 0, cached)
        self._record_usage(usage)

        texts, refusal = [], None
        for item in data.get("output") or []:
            if item.get("type") != "message":
                continue
            for c in item.get("content") or []:
                if c.get("type") == "output_text":
                    texts.append(c.get("text") or "")
                elif c.get("type") == "refusal":
                    refusal = c.get("refusal") or "refused"
        text = "".join(texts)
        status = data.get("status")
        reason = (data.get("incomplete_details") or {}).get("reason")
        self._write_log(tag, {
            "tag": tag, "provider": self.provider, "model": data.get("model", self.model), "id": data.get("id"),
            "stop_reason": reason or status, "usage": usage.to_dict(), "seconds": round(time.time() - t0, 1), "text": text,
        })
        if refusal is not None:
            raise LLMError(f"{self.label} declined this request ({refusal[:200]}).")
        if status == "incomplete":
            if reason in ("max_output_tokens", "max_tokens"):
                raise self._cut_off(limit, time.time() - t0)
            raise LLMError(f"{self.label} stopped early ({reason or 'incomplete'}).")
        if status == "failed":
            err = data.get("error") or {}
            raise LLMError(f"{self.label} request failed: {err.get('message') if isinstance(err, dict) else err}")
        if not text.strip():
            raise LLMError(f"{self.label} returned an empty answer (status {status!r}).")
        return text, usage


class MuseLLM(OpenAILLM):
    """Meta's Muse models through the Meta Model API (OpenAI-compatible Responses endpoint)."""

    provider = "muse"
    api_name = "Model API"
    default_base_url = "https://api.meta.ai/v1"
    max_images = 50  # the Meta Model API's per-request image limit
    image_detail = None  # not part of the Meta Model API
    MAX_EFFORT_MODELS = ("muse-spark-1.3", "muse-wonder-1.0", "muse-ember-1.1", "muse-ember-1.0")

    def reasoning_effort(self, effort: str) -> str | None:
        m = self.model.lower()
        if effort == "max" and (m not in self.MAX_EFFORT_MODELS):
            return "xhigh"
        return effort


# ================================================================================== Gemini
class GeminiLLM(HTTPLLM):
    """Google Gemini through the Interactions API. Student data is not stored (``store: false``)."""

    provider = "gemini"
    api_name = "API"
    default_base_url = "https://generativelanguage.googleapis.com/v1beta"
    max_output_tokens = 65_536
    XHIGH_MODELS = ("gemini-4-neon", "gemini-4-hydrogen")

    def _headers(self) -> dict:
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    def thinking_level(self, effort: str) -> str:
        if effort in ("xhigh", "max"):
            return "xhigh" if self.model.lower().startswith(self.XHIGH_MODELS) else "high"
        return effort  # low, medium, high work on every current Gemini model

    @staticmethod
    def convert(content: list[dict]) -> list[dict]:
        parts = []
        for b in content:
            t = b.get("type")
            if t == "text":
                parts.append({"type": "text", "text": b["text"]})
            elif t == "image":
                parts.append({"type": "image", "data": b["source"]["data"], "mime_type": b["source"]["media_type"]})
            elif t == "document":
                parts.append({"type": "document", "data": b["source"]["data"], "mime_type": b["source"]["media_type"]})
            else:
                raise LLMError(f"unsupported content block {t!r}")
        return parts

    def _request(self, *, system, content, max_tokens, schema, effort, tag) -> tuple[str, Usage]:
        body: dict[str, Any] = {
            "model": self.model,
            "system_instruction": system_text(system),
            "input": self.convert(content),
            "generation_config": {
                "max_output_tokens": min(max_tokens, self.max_output_tokens),
                "thinking_level": self.thinking_level(effort or self.effort),
            },
            "store": False,
        }
        if schema is not None:
            body["response_format"] = {"type": "text", "mime_type": "application/json", "schema": schema}

        t0 = time.time()
        data, limit = self._send(f"{self.base_url}/interactions", body, ("generation_config", "max_output_tokens"))
        u = data.get("usage") or {}
        cached = int(u.get("total_cached_tokens") or 0)
        usage = Usage(
            1, max(0, int(u.get("total_input_tokens") or 0) - cached),
            int(u.get("total_output_tokens") or 0) + int(u.get("total_thought_tokens") or 0), 0, cached,
        )
        self._record_usage(usage)
        texts = []
        for step in data.get("steps") or []:
            if step.get("type") == "model_output":
                texts += [c.get("text") or "" for c in step.get("content") or [] if c.get("type", "text") == "text"]
        text = "".join(texts)
        status = data.get("status")
        self._write_log(tag, {
            "tag": tag, "provider": self.provider, "model": data.get("model", self.model), "id": data.get("id"),
            "stop_reason": status, "usage": usage.to_dict(), "seconds": round(time.time() - t0, 1), "text": text,
        })
        if status == "incomplete":
            raise self._cut_off(limit, time.time() - t0)
        if status in ("failed", "cancelled"):
            errs = data.get("errors") or []
            detail = "; ".join(str(e.get("message") if isinstance(e, dict) else e) for e in errs) or status
            raise LLMError(f"{self.label} request {status}: {detail}")
        if status not in (None, "completed"):
            raise LLMError(f"{self.label} did not finish the request (status {status!r}).")
        if not text.strip():
            raise LLMError(f"{self.label} returned an empty answer.")
        return text, usage


# ================================================================================== factory
CLIENTS = {"anthropic": ClaudeLLM, "openai": OpenAILLM, "gemini": GeminiLLM, "muse": MuseLLM}


def check_model(provider: str, model: str) -> None:
    if provider not in CLIENTS:
        raise LLMError(f"Unknown AI provider {provider!r}. Use one of: {', '.join(CLIENTS)}.")
    other = provider_of_model(model)
    if other and other != provider:
        raise LLMError(
            f"The model {model!r} belongs to {PROVIDERS[other]['label']}, but the provider is set to "
            f"{PROVIDERS[provider]['label']}. Pick a {PROVIDERS[provider]['short']} model in Settings "
            f"(for example {default_model(provider)})."
        )


def make_llm(provider: str, model: str | None = None, effort: str = "high", *, use_fallbacks: bool = True,
             log_dir: Path | None = None, base_url: str | None = None) -> LLMBase:
    model = (model or "").strip() or default_model(provider)
    check_model(provider, model)
    if provider == "anthropic":
        return ClaudeLLM(model=model, effort=effort, use_fallbacks=use_fallbacks, log_dir=log_dir)
    return CLIENTS[provider](model=model, effort=effort, log_dir=log_dir, base_url=base_url)


def llm_for_project(project, effort: str | None = None, purpose: str = "grade") -> LLMBase:
    """The AI for grading (``purpose="grade"``) or for writing the materials (``"prepare"``: the
    materials model and effort, which default to the grading model)."""
    g = project.config.grading
    if purpose == "prepare":
        return make_llm(g.provider, g.prepare_model or g.model, effort or g.prepare_effort,
                        use_fallbacks=g.use_fallbacks, log_dir=project.llm_log_dir, base_url=g.base_url)
    return make_llm(g.provider, g.model, effort or g.effort, use_fallbacks=g.use_fallbacks,
                    log_dir=project.llm_log_dir, base_url=g.base_url)
