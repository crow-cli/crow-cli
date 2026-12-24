"""
Configuration management for crow-cli.

Default config files are Python string constants imported from defaults.
On first access to ~/.agents/crow, defaults are written to disk if nothing exists.
The user's config.yaml is read from disk for actual runtime config.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from crow_cli.memory import normalize_db_uri
from dotenv import load_dotenv
from pydantic import BaseModel, ValidationError

from crow_cli.config.default import (
    COMPOSE_YAML,
    CONFIG_YAML,
    SYSTEM_PROMPT,
)
from crow_cli.agent.logger import setup_logger
from crow_cli.ext import ExtensionConfig

ENV_PATTERN = re.compile(r"\$\{([^}]+)\}")

AGENTS_DIR = Path.home() / ".agents"
# Config lives under ~/.agents/crow; the shared workspaces (skills, notes,
# global AGENTS.md) are SIBLINGS of the config dir, directly under ~/.agents.
DEFAULT_CONFIG_DIR = AGENTS_DIR / "crow"
SKILLS_DIR = AGENTS_DIR / "skills"
NOTES_DIR = AGENTS_DIR / "notes"
GLOBAL_AGENTS_MD = AGENTS_DIR / "AGENTS.md"


def get_default_config_dir(config_dir: Path | str | None = None) -> Path:
    """Return the config directory. If config_dir is given, use it. Otherwise ~/.agents/crow."""
    if config_dir is None:
        return DEFAULT_CONFIG_DIR
    return Path(config_dir).resolve()


# All default files as (destination_relative_path, content_string)
_DEFAULT_FILES: dict[str, str] = {
    "config.yaml": CONFIG_YAML,
    "compose.yaml": COMPOSE_YAML,
    "prompts/system_prompt.jinja2": SYSTEM_PROMPT,
}


def _write_defaults_if_missing(config_dir: Path) -> None:
    """Write default config files to disk only if they don't already exist.

    A first launch that died mid-write leaves a 0-byte file (write_text
    truncates before encoding), so treat those as missing and heal them.
    """
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "logs").mkdir(exist_ok=True)

    for rel_path, content in _DEFAULT_FILES.items():
        target = config_dir / rel_path
        if not target.exists() or target.stat().st_size == 0:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def resolve_env_vars(value: Any, missing: set[str] | None = None) -> Any:
    """Recursively replace ${VAR} with environment variable values.

    Unset variables expand to "" (parity with the Rust CLI), but their names
    are collected in `missing` so the caller can warn instead of failing later
    with an opaque provider error.
    """
    if isinstance(value, str):

        def _sub(m: re.Match) -> str:
            name = m.group(1)
            val = os.getenv(name)
            if val is None:
                if missing is not None:
                    missing.add(name)
                return ""
            return val

        return ENV_PATTERN.sub(_sub, value)
    elif isinstance(value, dict):
        return {k: resolve_env_vars(v, missing) for k, v in value.items()}
    elif isinstance(value, list):
        return [resolve_env_vars(v, missing) for v in value]
    return value


# OpenAI reasoning models (gpt-5, o3, ...) accept `reasoning_effort` instead
# of `temperature`. These are the enumerable values from the OpenAI API
# reference (developers.openai.com): none, minimal, low, medium, high, xhigh,
# max. We validate config.yaml against this set so a typo fails fast at load
# time instead of as an opaque provider 400 mid-turn.
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
REASONING_EFFORT_VALUES = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# Per-model modality LIST — what the model can take as input. Default
# ["text", "image"] = assume vision-capable until proven otherwise; a
# text-only model gets ["text"]. audio/video are filled in by hand (or by a
# probe) for models that natively take them (qwen3.x-max takes video).
Modality = Literal["text", "image", "audio", "video"]
MODALITY_VALUES = ("text", "image", "audio", "video")




class ReasoningEffortModel(BaseModel):
    """Validate a reasoning_effort value against OpenAI's enumerable set."""

    reasoning_effort: ReasoningEffort


def parse_reasoning_effort(raw: Any) -> str:
    """Validate and normalize a config.yaml reasoning_effort value.

    Raises ValueError naming the valid set when the value is not enumerable.
    """
    value = str(raw).strip().lower()
    try:
        return ReasoningEffortModel(reasoning_effort=value).reasoning_effort
    except ValidationError:
        raise ValueError(
            f"reasoning_effort must be one of {', '.join(REASONING_EFFORT_VALUES)}, "
            f"got {raw!r}"
        ) from None


# Optional per-model sampling pass-through keys and their types. Absent key
# = None = omitted from the request; explicit 0 / 0.0 values ARE sent.
OPTIONAL_SAMPLING_PARAMS = (
    ("top_p", float),
    ("top_k", int),
    ("min_p", float),
    ("presence_penalty", float),
    ("repetition_penalty", float),
)


def parse_model_number(
    model_name: str, key: str, raw: Any, cast: type
) -> float | int:
    """Coerce a per-model config.yaml number, failing fast with a message
    naming the model and key instead of a bare cast error."""
    if isinstance(raw, bool):  # YAML true/false would sneak through int()/float()
        raise ValueError(f"model {model_name!r}: {key} must be a number, got {raw!r}")
    try:
        return cast(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"model {model_name!r}: {key} must be a number, got {raw!r}"
        ) from None


def build_sampling_params(
    reasoning_effort: str | None,
    temperature: float,
    top_p: float | None = None,
    top_k: int | None = None,
    min_p: float | None = None,
    presence_penalty: float | None = None,
    repetition_penalty: float | None = None,
    parallel_tool_calls: bool | None = False,
) -> dict[str, Any]:
    """The one sampling rule for every LLM call (react loop AND compaction):
    reasoning_effort when set — ALL other sampling params omitted, reasoning
    models reject them — else temperature plus any optional params the model
    config set (None = omit, so explicit 0 / 0.0 values ARE sent). top_k,
    min_p and repetition_penalty are non-standard OpenAI fields and are
    packed into extra_body for pass-through to compatible servers.

    parallel_tool_calls is the exception: it is not a sampling param, so it is
    sent on BOTH branches and always as a literal bool. Omitting it is not the
    same as false — the provider default is true."""
    params: dict[str, Any] = {"parallel_tool_calls": bool(parallel_tool_calls)}
    if reasoning_effort:
        params["reasoning_effort"] = reasoning_effort
        return params
    params["temperature"] = temperature
    if top_p is not None:
        params["top_p"] = top_p
    if presence_penalty is not None:
        params["presence_penalty"] = presence_penalty
    extra_body = {
        name: value
        for name, value in (
            ("top_k", top_k),
            ("min_p", min_p),
            ("repetition_penalty", repetition_penalty),
        )
        if value is not None
    }
    if extra_body:
        params["extra_body"] = extra_body
    return params


def is_openrouter_provider(config: "Config", model_id: str) -> bool:
    """True when the model's provider is OpenRouter.

    Matched on the provider's ``type`` ("openrouter") or an openrouter.ai
    ``base_url``. OpenRouter's own dialect wants the unified ``reasoning``
    object in the body; the OpenAI-style top-level ``reasoning_effort`` alone
    is not enough to turn reasoning on for every model it routes."""
    model = next(
        (m for m in config.llm.models.values() if m.model_id == model_id), None
    )
    if model is None:
        return False
    provider = config.llm.providers.get(model.provider_name)
    if provider is None:
        return False
    if (provider.type or "").lower() == "openrouter":
        return True
    return "openrouter.ai" in (provider.base_url or "")


def sampling_params_for(config: "Config", model_id: str) -> dict[str, Any]:
    """Per-model sampling rule for every LLM call (react loop AND compaction):
    the configured model's reasoning_effort XOR temperature (+ optional
    top_p / top_k / min_p / presence_penalty / repetition_penalty). Models
    not in config get the defaults (temperature 0.6, no effort).

    On OpenRouter a configured reasoning_effort also sends
    ``reasoning: {"enabled": true}`` via extra_body — the unified field that
    actually switches reasoning on there."""
    model = next(
        (m for m in config.llm.models.values() if m.model_id == model_id), None
    )
    if model is None:
        return {"temperature": 0.6}
    params = build_sampling_params(
        model.reasoning_effort,
        model.temperature,
        top_p=model.top_p,
        top_k=model.top_k,
        min_p=model.min_p,
        presence_penalty=model.presence_penalty,
        repetition_penalty=model.repetition_penalty,
        parallel_tool_calls=config.parallel_tool_calls,
    )
    if model.reasoning_effort and is_openrouter_provider(config, model_id):
        params["extra_body"] = {
            **(params.get("extra_body") or {}),
            "reasoning": {"enabled": True},
        }
    return params


def max_compact_tokens_for(config: "Config", model_id: str) -> int:
    """Per-model compaction threshold: the model's own max_compact_tokens
    when set, else the global MAX_COMPACT_TOKENS. Callers must resolve this
    LIVE from the session's current model on every check — the model can be
    switched mid-session (set_config_option), so never cache it at session
    init."""
    model = next(
        (m for m in config.llm.models.values() if m.model_id == model_id), None
    )
    if model is not None and model.max_compact_tokens is not None:
        return model.max_compact_tokens
    return config.MAX_COMPACT_TOKENS


def provider_type_for(config: "Config", model_id: str) -> str | None:
    """The provider TYPE behind a model (e.g. "llamacpp"), or None.

    Resolves the model the same way :func:`sampling_params_for` does - by
    ``model_id``, which is what ``session.model_identifier`` carries - then
    looks up its provider's ``type``. Callers use this to decide whether a
    request may carry server-specific fields; a model or provider not in
    config is a standard OpenAI-compatible endpoint (None)."""
    model = next(
        (m for m in config.llm.models.values() if m.model_id == model_id), None
    )
    if model is None:
        return None
    provider = config.llm.providers.get(model.provider_name)
    return provider.type if provider is not None else None


@dataclass
class LLMProvider:
    name: str
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    # What speaks the OpenAI dialect on the other end. "llamacpp" marks a
    # llama.cpp server, which accepts non-standard request fields (e.g.
    # return_progress) and reports prompt-processing progress mid-stream.
    # None = a standard OpenAI-compatible provider; nothing extra is sent.
    type: str | None = None


@dataclass
class LLModel:
    name: str
    provider_name: str
    model_id: str
    # Per-model sampling, XOR: reasoning_effort wins and ALL other sampling
    # params are omitted entirely (reasoning models reject them); else
    # temperature plus any of the optional knobs below that are set.
    temperature: float = 0.6
    reasoning_effort: ReasoningEffort | None = None
    # Optional sampling pass-through (None = omit). top_p / presence_penalty
    # are standard OpenAI fields; top_k / min_p / repetition_penalty are not
    # and are sent via extra_body to OpenAI-compatible servers.
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    presence_penalty: float | None = None
    repetition_penalty: float | None = None
    # Per-model compaction threshold override (None = the global
    # MAX_COMPACT_TOKENS). Local models typically get a lower ceiling than
    # subscription API models, which keep the global rate.
    max_compact_tokens: int | None = None
    # Input modalities. Assume vision-capable until proven otherwise;
    # ["text"] models get image/audio/video blocks stripped / routed around
    # (see model_routing).
    modality: list[Modality] = field(default_factory=lambda: ["text", "image"])
    # Ordered fallback chain (model NAMES from this config) used when this
    # model cannot handle the modalities present in the conversation.
    fallbacks: list[str] = field(default_factory=list)
    parallel_tool_calls: bool = False

    @property
    def option_value(self) -> str:
        """This model as a ``model`` config-option VALUE: ``provider:model_id``.

        The wire separates the human-facing ``name`` from the value a client
        sends back, and both crow agents publish this shape, so it is the one
        translation a client needs to pick a model. The provider prefix is
        what routes the request — ``model_id`` alone loses it.
        """
        return f"{self.provider_name}:{self.model_id}"


@dataclass
class LLMConfig:
    providers: dict[str, LLMProvider] = field(default_factory=dict)
    models: dict[str, LLModel] = field(default_factory=dict)

    def option_value(self, name: str) -> str:
        """``-m NAME`` as the wire's ``model`` option wants it.

        Model choice is the CLIENT's job — it travels over
        ``session/set_config_option``, never in an agent's argv — so this is
        where a client turns the name a human typed into the value an agent
        publishes.

        Raises:
            ValueError: NAME is not a configured model. Raised rather than
                defaulted: a typo must fail before anything is spawned, not
                quietly run on the first model in config.yaml.
        """
        try:
            return self.models[name].option_value
        except KeyError:
            known = ", ".join(self.models) or "none configured"
            raise ValueError(f"Unknown model {name!r}. Available: {known}.") from None


#: Keys accepted inside the ``goal:`` block. Rejected rather than ignored:
#: ``goal: {max_turn: 25}`` silently doing nothing is a ceiling the user
#: believes they set, which is worse than no ceiling at all.
GOAL_CONFIG_KEYS = ("max_turns", "max_tokens")


@dataclass
class GoalConfig:
    """The limits on a ``/goal``, and the defaults for one set without them.

    Kept apart from the react loop's own ceilings because they bound different
    axes. ``MAX_TOKENS`` is one model call's completion budget and
    ``Deps.max_turns`` is how many model round trips fit inside ONE turn; these
    bound how many turns a goal may start BY ITSELF, which is a much smaller
    number and the only one whose default is a judgement call about how much
    unattended spending is acceptable.
    """

    #: Continuation turns a goal may start before it goes ``budget_limited``.
    #: The backstop for a goal that keeps finding real work forever: the
    #: no-progress rule in :mod:`crow_cli.agent2.goal` catches one that is
    #: spinning, this catches one that is genuinely grinding, and without it the
    #: only stop is the user noticing.
    max_turns: int = 25
    #: Token ceiling applied to a goal set without one of its own. None means no
    #: ceiling, and that is the default because the honest number depends
    #: entirely on the objective — a guess that is too low stops real work, and
    #: one that is too high is not a limit.
    max_tokens: int | None = None


def parse_goal_config(raw: Any) -> GoalConfig:
    """The ``goal:`` block, from config.yaml or an override file."""
    if raw is None:
        return GoalConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"config.yaml: 'goal' must be a mapping, got {raw!r}")
    unknown = [k for k in raw if k not in GOAL_CONFIG_KEYS]
    if unknown:
        raise ValueError(
            f"config.yaml: unknown key(s) under 'goal': {', '.join(sorted(map(str, unknown)))}. "
            f"Known: {', '.join(GOAL_CONFIG_KEYS)}."
        )
    goal = GoalConfig()
    if raw.get("max_turns") is not None:
        goal.max_turns = int(raw["max_turns"])
    if raw.get("max_tokens") is not None:
        goal.max_tokens = int(raw["max_tokens"])
    return goal


@dataclass
class Config:
    config_dir: Path
    llm: LLMConfig = field(default_factory=LLMConfig)
    db_uri: str = ""
    skills_dir: str = str(SKILLS_DIR)
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    # Named agent servers a client can launch by name (Zed-style `agent_servers`):
    # every entry is a command, honored exactly as written; with no -a the
    # top entry is the default. See crow_cli.agents.
    agent_servers: dict[str, Any] = field(default_factory=dict)
    # image_store.s3 block (endpoint/bucket/access_key/secret_key) — when
    # present and reachable, images go to S3; else filesystem. Empty = FS.
    image_store: dict[str, Any] = field(default_factory=dict)
    #: The wake bus — redis pub/sub, db 0. Whoever finishes a task publishes
    #: a poke here; the agent process that owns the session is subscribed and
    #: routes it to that session's driver inbox. db 1 and 2 on the same server
    #: are celery's broker and result backend. Empty string disables the bus
    #: entirely, which degrades wake latency to the driver's backstop poll —
    #: the mailbox rows in sqlite are the truth, never the poke.
    redis_url: str = ""
    #: /goal's ceilings. See :class:`GoalConfig`.
    goal: GoalConfig = field(default_factory=GoalConfig)
    max_retries_per_step: int = 3
    MAX_COMPACT_TOKENS: int = 190000
    MAX_TOKENS: int = 38192
    chunk_log: bool = False  # Write every raw chunk to JSONL for debugging
    system_prompt: str = SYSTEM_PROMPT
    system_prompt_path: Path | None = None
    parallel_tool_calls: bool = False
    #: Do not merge this config's ``mcpServers`` into a session, so the
    #: session's tools are exactly the ones its client sent in ``session/new``.
    #: ``crow-cli acp2 --no-default-tool``: a generic agent by construction
    #: rather than by prompt — a conductor whose only arm is the MCP server its
    #: client handed it cannot reach for ``execute`` and go off script.
    no_default_tool: bool = False
    #: ``extensions:`` entries from config.yaml. Presence enables an extension
    #: unless its own ``enabled: false`` says otherwise.
    extensions: dict[str, ExtensionConfig] = field(default_factory=dict)
    #: Runtime overrides (the flags), never persisted: ``--no-extensions``
    #: clears the whole table for this launch; ``--extension`` / ``--no-extension``
    #: force one entry on/off.
    no_extensions: bool = False
    extensions_on: list[str] = field(default_factory=list)
    extensions_off: list[str] = field(default_factory=list)

    def active_extensions(self) -> dict[str, ExtensionConfig]:
        """The extensions enabled for THIS launch, after flag overrides.

        Precedence: ``no_extensions`` (all off) > ``extensions_off`` >
        ``extensions_on`` > the entry's own ``enabled`` flag. A flag naming an
        extension that is not declared in config is refused rather than
        ignored — a typo that silently loads nothing looks exactly like a
        working extension that does nothing.
        """
        if self.no_extensions:
            return {}
        unknown = [
            n
            for n in (*self.extensions_on, *self.extensions_off)
            if n not in self.extensions
        ]
        if unknown:
            raise ValueError(
                f"unknown extension(s) {sorted(set(unknown))} — declared in "
                f"config.yaml extensions: {sorted(self.extensions)}"
            )
        active: dict[str, ExtensionConfig] = {}
        for name, cfg in self.extensions.items():
            if name in self.extensions_off:
                continue
            enabled = name in self.extensions_on or cfg.enabled
            if enabled:
                active[name] = cfg
        return active

    def extension_payload(self) -> dict[str, dict[str, Any]]:
        """The active extensions as they ride ``_meta`` into the kernel."""
        return {
            name: {"module": cfg.module, "settings": dict(cfg.settings)}
            for name, cfg in self.active_extensions().items()
        }

    @property
    def log_path(self) -> str:
        return str(self.config_dir / "logs" / "crow-cli.log")

    @property
    def is_configured(self) -> bool:
        """Check if the config has at least one LLM provider and model."""
        return bool(self.llm.providers and self.llm.models)

    @classmethod
    def load(cls, config_dir: Path | None = None) -> "Config":
        target_dir = get_default_config_dir(config_dir)
        _logger = setup_logger(target_dir / "logs" / "crow-cli.log")

        # Write defaults if nothing exists yet (an empty config.yaml is a
        # first launch that died mid-write — rewrite it)
        config_file = target_dir / "config.yaml"
        if not config_file.exists() or config_file.stat().st_size == 0:
            _write_defaults_if_missing(target_dir)

        # Load .env
        env_file = target_dir / ".env"
        if env_file.exists():
            load_dotenv(env_file)



        # If no config.yaml, return a bare Config
        if not config_file.exists():
            _logger.info("No config.yaml found, returning bare Config")
            return cls(
                config_dir=target_dir,
                db_uri=f"sqlite:///{DEFAULT_CONFIG_DIR / 'crow.db'}",
            )

        with open(config_file, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        # Sampling is per-model now (see LLModel) — a leftover global would be
        # silently ignored, so reject it with a migration hint instead.
        for stale in ("TEMPERATURE", "reasoning_effort"):
            if stale in raw:
                raise ValueError(
                    f"config.yaml: global {stale!r} was removed; set it per "
                    f"model under models: (temperature / reasoning_effort)."
                )

        _logger.info("RAW config.yaml mcpServers: %s", raw.get("mcpServers", {}))
        missing_vars: set[str] = set()
        parsed = resolve_env_vars(raw, missing_vars)
        _logger.info("PARSED config.yaml mcpServers after resolve_env_vars: %s", parsed.get("mcpServers", {}))
        if missing_vars:
            _logger.warning(
                "config.yaml references unset environment variables (expanded to empty): %s",
                ", ".join(f"${{{v}}}" for v in sorted(missing_vars)),
            )
        # Parse parallel_tool_calls
        if "parallel_tool_calls" in raw:
            parallel_tool_calls: bool = bool(raw["parallel_tool_calls"])
        else:
            parallel_tool_calls: bool = False
        # Parse providers
        llm = LLMConfig()
        for name, data in parsed.get("providers", {}).items():
            llm.providers[name] = LLMProvider(
                name=name,
                api_key=data.get("api_key"),
                base_url=data.get("base_url"),
                type=data.get("type"),
            )

        # Parse models
        for name, data in parsed.get("models", {}).items():
            raw_effort = data.get("reasoning_effort")
            raw_modality = data.get("modality", ["text", "image"])
            if isinstance(raw_modality, str):
                raw_modality = [raw_modality]
            if not isinstance(raw_modality, list):
                raise ValueError(
                    f"model {name!r}: modality must be a list, got {raw_modality!r}"
                )
            modality = [str(m).strip().lower() for m in raw_modality]
            bad = [m for m in modality if m not in MODALITY_VALUES]
            if bad:
                raise ValueError(
                    f"model {name!r}: modality entries must be one of "
                    f"{', '.join(MODALITY_VALUES)}, got {bad}"
                )
            llm.models[name] = LLModel(
                name=name,
                provider_name=data.get("provider", ""),
                model_id=data.get("model", ""),
                temperature=float(data.get("temperature", 0.6)),
                reasoning_effort=(
                    parse_reasoning_effort(raw_effort)
                    if raw_effort is not None
                    else None
                ),
                # Optional sampling pass-through; absent key = None = omit
                # (0 / 0.0 are valid values and must survive).
                **{
                    key: parse_model_number(name, key, data[key], cast)
                    for key, cast in OPTIONAL_SAMPLING_PARAMS
                    if data.get(key) is not None
                },
                max_compact_tokens=(
                    parse_model_number(
                        name, "max_compact_tokens", data["max_compact_tokens"], int
                    )
                    if data.get("max_compact_tokens") is not None
                    else None
                ),
                modality=modality,
                fallbacks=list(data.get("fallbacks") or []),
                parallel_tool_calls=parallel_tool_calls,
            )

        # Parse overrides. db_uri is the canonical key; legacy memory_path
        # (a plain path) still works and becomes a sqlite URI. Default is
        # config_dir-relative so custom config dirs stay self-contained.
        db_uri = normalize_db_uri(
            parsed.get("db_uri") or parsed.get("memory_path") or str(target_dir / "crow.db")
        )
        skills_dir = os.path.expanduser(parsed.get("skills_dir") or str(SKILLS_DIR))
        overrides = {}
        for key, typ in (
            ("max_retries_per_step", int),
            ("MAX_COMPACT_TOKENS", int),
            ("MAX_TOKENS", int),
        ):
            if key in parsed:
                overrides[key] = typ(parsed[key])
        if "chunk_log" in parsed:
            overrides["chunk_log"] = bool(parsed["chunk_log"])
        if "no_default_tool" in parsed:
            overrides["no_default_tool"] = bool(parsed["no_default_tool"])

        mcp_servers = parsed.get("mcpServers", {})
        _logger.info("FINAL mcp_servers stored in Config: %s", mcp_servers)
        agent_servers = parsed.get("agent_servers", {})
        image_store = parsed.get("image_store") or {}
        # REDIS_PORT is the knob compose.yaml publishes the bus on, and .env is
        # loaded above, so one value moves the container and the client.
        #
        # A presence check, not an or-chain. ``redis_url: ""`` means "no wake
        # bus" — that is the documented way to turn it off, and an empty url is
        # what makes WakeWatcher.start a no-op and publish_wake return False. An
        # or-chain cannot express it: the empty string falls through to the
        # localhost default, so the one setting that disables the bus is the one
        # setting the chain ignores. Same reason apply_config_overrides below
        # tests ``"redis_url" in overrides`` rather than truthiness.
        if "redis_url" in parsed:
            redis_url = parsed["redis_url"] or ""
        else:
            redis_url = os.getenv("CROW_REDIS_URL") or (
                f"redis://localhost:{os.getenv('REDIS_PORT', '6379')}/0"
            )
        goal = parse_goal_config(resolve_env_vars(parsed.get("goal"), missing_vars))
        extensions = parse_extensions(resolve_env_vars(parsed.get("extensions"), missing_vars))
        system_prompt_path = None
        if "system_prompt_path" in parsed:
            system_prompt_path = Path(os.path.expanduser(parsed["system_prompt_path"]))

        return cls(
            config_dir=target_dir,
            llm=llm,
            db_uri=db_uri,
            skills_dir=skills_dir,
            mcp_servers=mcp_servers,
            agent_servers=agent_servers,
            image_store=image_store,
            redis_url=redis_url,
            goal=goal,
            extensions=extensions,
            system_prompt_path=system_prompt_path,
            parallel_tool_calls=parallel_tool_calls,
            **overrides,
        )


def parse_extensions(raw: Any) -> dict[str, ExtensionConfig]:
    """The ``extensions:`` block: name -> {module, settings, enabled}.

    Each entry must name an importable module. ``settings`` is free-form and
    handed to the module's factories verbatim; ``enabled: false`` declares an
    extension without switching it on, so ``--extension NAME`` has something to
    turn on.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"config.yaml: 'extensions' must be a mapping, got {raw!r}")
    out: dict[str, ExtensionConfig] = {}
    for name, data in raw.items():
        if not isinstance(data, dict) or not data.get("module"):
            raise ValueError(
                f"config.yaml: extensions.{name} must be a mapping with a "
                f"module: path, got {data!r}"
            )
        out[str(name)] = ExtensionConfig(
            name=str(name),
            module=str(data["module"]),
            settings=dict(data.get("settings") or {}),
            enabled=bool(data.get("enabled", True)),
        )
    return out


def apply_config_overrides(config: "Config", config_file: Path | None) -> "Config":
    """Apply a YAML override file onto a loaded Config (the --config-file
    mechanism). Missing keys leave the loaded config untouched."""
    if not config_file or not config_file.exists():
        return config
    with open(config_file, encoding="utf-8") as f:
        overrides = yaml.safe_load(f) or {}
    if "system_prompt_path" in overrides:
        config.system_prompt_path = Path(os.path.expanduser(overrides["system_prompt_path"]))
    if "skills_dir" in overrides:
        config.skills_dir = os.path.expanduser(overrides["skills_dir"])
    if "db_uri" in overrides or "memory_path" in overrides:
        config.db_uri = normalize_db_uri(
            resolve_env_vars(overrides.get("db_uri") or overrides["memory_path"])
        )
    if "max_retries_per_step" in overrides:
        config.max_retries_per_step = int(overrides["max_retries_per_step"])
    if "MAX_COMPACT_TOKENS" in overrides:
        config.MAX_COMPACT_TOKENS = int(overrides["MAX_COMPACT_TOKENS"])
    if "MAX_TOKENS" in overrides:
        config.MAX_TOKENS = int(overrides["MAX_TOKENS"])
    if "chunk_log" in overrides:
        config.chunk_log = bool(overrides["chunk_log"])
    if "no_default_tool" in overrides:
        config.no_default_tool = bool(overrides["no_default_tool"])
    if "extensions" in overrides:
        config.extensions = parse_extensions(
            resolve_env_vars(overrides["extensions"])
        )
    if "mcpServers" in overrides:
        config.mcp_servers = overrides["mcpServers"]
    if "agent_servers" in overrides:
        config.agent_servers = resolve_env_vars(overrides["agent_servers"]) or {}
    if "image_store" in overrides:
        config.image_store = resolve_env_vars(overrides["image_store"]) or {}
    if "redis_url" in overrides:
        config.redis_url = resolve_env_vars(overrides["redis_url"]) or ""
    if "goal" in overrides:
        config.goal = parse_goal_config(resolve_env_vars(overrides["goal"]))
    return config
