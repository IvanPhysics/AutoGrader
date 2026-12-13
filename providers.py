"""The AI providers AutoGrader can use, without importing any client code (the GUI, the settings and
the credentials store read this). The clients themselves are in ``autograder/llm.py``.

``CATALOG`` lists each provider's current models from the most capable tier to the cheapest, as the
providers describe them (December 2026). The app's model pickers show it; any other model id the
provider accepts can still be typed. Prices are approximate, in USD per million tokens, as (input,
output, cache write, cache read). Check each provider's pricing page for current numbers.
"""

from __future__ import annotations

# tier: top > high > mid > low (cost and capability, as each provider positions its models)
CATALOG: dict[str, list[dict]] = {
    "anthropic": [
        {"id": "claude-fable-5-2", "name": "Claude Fable 5.2", "tier": "top",
         "blurb": "Anthropic's most capable model; slowest and costliest"},
        {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "tier": "high",
         "blurb": "high capability for hard reasoning (the default)"},
        {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5", "tier": "mid",
         "blurb": "balance of speed and capability"},
        {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5", "tier": "low",
         "blurb": "fastest and cheapest"},
    ],
    "openai": [
        {"id": "gpt-6.3-astra", "name": "GPT-6.3 Astra", "tier": "top",
         "blurb": "OpenAI's flagship for the hardest work (the default)"},
        {"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol", "tier": "mid",
         "blurb": "balances intelligence and cost"},
        {"id": "gpt-6.1-terra", "name": "GPT-6.1 Terra", "tier": "mid",
         "blurb": "fast and efficient, good at visual reasoning"},
        {"id": "gpt-6-luna", "name": "GPT-6 Luna", "tier": "low",
         "blurb": "cheapest, for focused high-volume tasks"},
    ],
    "gemini": [
        {"id": "gemini-4-carbon", "name": "Gemini 4 Carbon", "tier": "top",
         "blurb": "Google's strongest reasoning model (the default)"},
        {"id": "gemini-4-neon", "name": "Gemini 4 Neon", "tier": "high",
         "blurb": "high capability, faster than Carbon"},
        {"id": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen", "tier": "mid",
         "blurb": "fast and efficient"},
        {"id": "gemini-3.8-flash", "name": "Gemini 3.8 Flash", "tier": "low",
         "blurb": "previous generation; cheapest until Jan 1 2027, then priced like Hydrogen"},
    ],
    "muse": [
        {"id": "muse-wonder-1.0", "name": "Muse Wonder 1.0", "tier": "top",
         "blurb": "Meta's most capable model (preview)"},
        {"id": "muse-spark-1.3", "name": "Muse Spark 1.3", "tier": "mid",
         "blurb": "Meta's recommended model (the default)"},
        {"id": "muse-ember-1.1", "name": "Muse Ember 1.1", "tier": "low",
         "blurb": "efficient and cheapest"},
    ],
}
TIER_LABELS = {"top": "Top tier", "high": "High tier", "mid": "Mid tier", "low": "Low-cost tier"}

PROVIDERS: dict[str, dict] = {
    "anthropic": {
        "label": "Claude (Anthropic)",
        "short": "Claude",
        "default_model": "claude-opus-5-5",

        "env": ["ANTHROPIC_API_KEY"],
        "keys_url": "https://platform.claude.com/settings/keys",
        "key_placeholder": "sk-ant-…",
        "prefixes": ("claude",),
    },
    "openai": {
        "label": "OpenAI",
        "short": "OpenAI",
        "default_model": "gpt-6.3-astra",

        "env": ["OPENAI_API_KEY"],
        "keys_url": "https://platform.openai.com/api-keys",
        "key_placeholder": "sk-…",
        "prefixes": ("gpt", "o1", "o3", "o4"),
    },
    "gemini": {
        "label": "Google Gemini",
        "short": "Gemini",
        "default_model": "gemini-4-carbon",

        "env": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "keys_url": "https://aistudio.google.com/apikey",
        "key_placeholder": "AIza…",
        "prefixes": ("gemini",),
    },
    "muse": {
        "label": "Meta Muse",
        "short": "Muse",
        "default_model": "muse-spark-1.3",
        # The "-contributor" variants are left out of the catalog on purpose: Meta may train on their
        # inputs, and the inputs here are student work.
        "env": ["MUSE_API_KEY", "MODEL_API_KEY"],
        "keys_url": "https://dev.meta.ai/",
        "key_placeholder": "API key from dev.meta.ai",
        "prefixes": ("muse",),
    },
}

for _pid, _info in PROVIDERS.items():
    _info["models"] = [m["id"] for m in CATALOG[_pid]]

PROVIDER_IDS = tuple(PROVIDERS)

PRICES: dict[str, tuple[float, float, float, float]] = {
    # Anthropic
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "claude-fable-5-2": (8.00, 40.00, 10.00, 0.20),
    # OpenAI (standard tier, prompts under 272K tokens; automatic caching bills writes as input)
    "gpt-6.3-astra": (8.00, 40.00, 8.00, 0.40),
    "gpt-6.2-astra": (8.00, 40.00, 8.00, 0.40),
    "gpt-6-astra": (10.00, 50.00, 10.00, 1.00),
    "gpt-6.2-sol": (2.00, 10.00, 2.00, 0.10),
    "gpt-6.1-sol": (2.00, 10.00, 2.00, 0.10),
    "gpt-6-sol": (2.00, 10.00, 2.00, 0.20),
    "gpt-6.1-terra": (1.00, 5.00, 1.00, 0.05),
    "gpt-6-luna": (0.10, 0.50, 0.10, 0.01),
    # Google Gemini (standard paid tier; output includes thinking)
    "gemini-4-carbon": (4.00, 20.00, 4.00, 0.20),
    "gemini-4-neon": (3.00, 15.00, 3.00, 0.15),
    "gemini-4-hydrogen": (1.50, 7.50, 1.50, 0.075),
    "gemini-3.8-flash": (0.75, 3.75, 0.75, 0.075),  # doubles on 2027-01-01
    # Meta Muse (standard mode)
    "muse-spark-1.3": (1.25, 4.25, 1.25, 0.15),
    "muse-spark-1.2": (1.25, 4.25, 1.25, 0.15),
    "muse-spark-1.1": (1.25, 4.25, 1.25, 0.15),
    "muse-wonder-1.0": (4.00, 20.00, 4.00, 0.20),
    "muse-ember-1.1": (0.07, 0.35, 0.07, 0.002),
}


def provider_of_model(model: str) -> str | None:
    m = (model or "").strip().lower()
    for pid, info in PROVIDERS.items():
        if any(m.startswith(p) for p in info["prefixes"]):
            return pid
    return None


def default_model(provider: str) -> str:
    return PROVIDERS.get(provider, PROVIDERS["anthropic"])["default_model"]


def short_name(provider: str) -> str:
    return PROVIDERS.get(provider, {}).get("short", provider)


def model_info(model: str) -> dict | None:
    """The catalog entry of a model id (None for ids not in the catalog)."""
    for pid, models in CATALOG.items():
        for m in models:
            if m["id"] == model:
                return {**m, "provider": pid}
    return None


def model_name(model: str) -> str:
    info = model_info(model)
    return info["name"] if info else model


def resolve_model(name: str) -> tuple[str, str]:
    """(provider, model id) for an id or a short name such as "sonnet", "astra" or "haiku 5.5".

    Raises ValueError when the name matches nothing, or more than one catalog model."""
    raw = (name or "").strip()
    if not raw:
        raise ValueError("no model given")
    pid, sep, rest = raw.partition(":")
    if sep and pid.lower() in PROVIDERS and rest.strip():
        return pid.lower(), rest.strip()  # "openai:my-gateway-model": any id, for that provider
    key = raw.lower()
    owner = provider_of_model(key)
    if owner and (model_info(key) or "-" in key):
        return owner, key if model_info(key) else raw
    words = key.replace("claude", "").replace("gemini 4", "gemini-4").split()
    hits = [
        (pid, m["id"]) for pid, models in CATALOG.items() for m in models
        if all(w in m["id"] or w in m["name"].lower() for w in words)
    ]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"unknown model {raw!r}. Run `autograder model` to see the choices "
                         "(or give provider:model-id, e.g. openai:gpt-6.1-terra).")
    raise ValueError(f"{raw!r} could mean {', '.join(h[1] for h in hits)}; give the full id.")


def public_info() -> list[dict]:
    """What the GUI needs to show the providers and their model tiers (no secrets)."""
    return [
        {"id": pid, **{k: v for k, v in info.items() if k != "prefixes"},
         "prices": {m: PRICES.get(m) for m in info["models"]},
         "catalog": [{**m, "tier_label": TIER_LABELS[m["tier"]], "price": PRICES.get(m["id"])} for m in CATALOG[pid]]}
        for pid, info in PROVIDERS.items()
    ]
