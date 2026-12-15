"""Phase model slots: reasoning-effort chains, aux-slot parsing, per-repo overrides and model vendor inference."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ...foundation.store_kanban import get_root_hermes_home_path, normalize_reasoning_effort
from ...foundation.vocabulary import REASONING_EFFORT_LEVELS, ROUTER_PROVIDERS, VENDOR_ALIASES
from .settings import load_yaml_text


EFFORT_KEY = "reasoning_effort"
ConfigReads = dict[tuple[Any, ...], Any]


def read_once(reads: Optional[ConfigReads], key: tuple[Any, ...], read: Callable[[], Any]) -> Any:
    """``read()`` at most once per ``reads`` batch: one caller's own dict (never module state), so a batch of
    phase-model resolutions parses each config file once instead of once per phase and repository."""
    if reads is None:
        return read()
    if key not in reads:
        reads[key] = read()
    return reads[key]


def effort_is_set(raw: Any) -> bool:
    return raw is not None and not (isinstance(raw, str) and not raw.strip())


def effort_is_invalid(raw: Any) -> bool:
    try:
        normalize_reasoning_effort(raw)
    except ValueError:
        return True
    return False


def resolve_effort_chain(layers: list[tuple[str, str, Any]]) -> dict[str, Any]:
    """First layer ``(source, config_path, raw)`` that sets an effort decides; an invalid value stops the chain."""
    for source, path, raw in layers:
        if not effort_is_set(raw):
            continue
        try:
            level = normalize_reasoning_effort(raw)
        except ValueError:
            return {"reasoning_effort": None, "reasoning_effort_source": "invalid",
                    "reasoning_effort_warning": f"Ignoring invalid {path} (accepted levels: "
                                                f"{', '.join(REASONING_EFFORT_LEVELS)}); the Card inherits the "
                                                "worker profile's reasoning effort."}
        return {"reasoning_effort": level, "reasoning_effort_source": source, "reasoning_effort_warning": None}
    return {"reasoning_effort": None, "reasoning_effort_source": "unset", "reasoning_effort_warning": None}


def normalize_aux_slot(cfg: Mapping[str, Any]) -> tuple[str, str, Any]:
    provider = str(cfg.get("provider") or "").strip()
    model = str(cfg.get("model") or "").strip()
    return ("" if provider.lower() == "auto" else provider), model, cfg.get(EFFORT_KEY)


def _parse_aux_slot_yaml(safe_load: Any, cfg_path: Path, task_key: str) -> tuple[str, str, Any]:
    try:
        data = safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        aux = (data.get("auxiliary") or {}).get(task_key) if isinstance(data, dict) else None
        return normalize_aux_slot(aux) if isinstance(aux, dict) else ("", "", None)
    except Exception:
        return "", "", None


def read_aux_slot_from_yaml(task_key: str, reads: Optional[ConfigReads] = None) -> tuple[str, str, Any]:
    """Direct YAML fallback when auxiliary_task_config isn't hydrated (e.g. cold CLI tests); a ``reads`` batch parses
    each distinct file text once."""
    cfg_path = get_root_hermes_home_path() / "config.yaml"
    if not cfg_path.is_file():
        return "", "", None

    def load(text: str) -> Any:
        return read_once(reads, ("yaml", text), lambda: load_yaml_text(cfg_path, text))

    return _parse_aux_slot_yaml(load, cfg_path, task_key)


def _model_override(override: Any) -> Optional[tuple[Optional[str], str]]:
    """``(provider, model)`` from a ``models.<key>`` entry (string or ``{provider, model}``), else ``None``."""
    if isinstance(override, dict) and str(override.get("model") or "").strip():
        return str(override.get("provider") or "").strip() or None, str(override.get("model") or "").strip()
    if isinstance(override, str) and override.strip():
        return None, override.strip()
    return None


def repo_phase_override(
    resolved_slug: str, models_map: Mapping[str, Any], keys: tuple[str, ...], canon_phase: str
) -> Optional[dict[str, Any]]:
    for key in keys:
        found = _model_override(models_map.get(key))
        if found is not None:
            return {"phase": canon_phase, "provider": found[0], "model": found[1],
                    "source": f"repo:{resolved_slug}.models.{key}"}
    return None


def aux_phase_override(canon_phase: str, slots: list[tuple[str, tuple[str, str, Any]]]) -> Optional[dict[str, Any]]:
    for aux_key, (aux_provider, aux_model, _effort) in slots:
        if aux_model:
            return {"phase": canon_phase, "provider": aux_provider or None, "model": aux_model,
                    "source": f"auxiliary.{aux_key}"}
    return None


def detect_claude_design_support() -> dict[str, Any]:
    """Report whether the `claude` CLI is on PATH (never inspects vendor credential stores)."""
    import shutil

    claude_bin = shutil.which("claude")
    return {"claude_bin": claude_bin, "available": bool(claude_bin)}


def model_label(info: Mapping[str, Any]) -> str:
    return f"{info['provider']}/{info['model']}" if info.get("provider") else str(info["model"])


def bare_model_name(model: str) -> str:
    """`openrouter`-style `vendor/model` and Bedrock-style `vendor.model` reduce to the bare model id."""
    tail = model.strip().lower().rsplit("/", 1)[-1]
    head, sep, rest = tail.partition(".")
    if sep and head in VENDOR_ALIASES:
        tail = rest
    return tail


_TOKEN_SPLIT = re.compile(r"[/.:@\s]+")


def _vendor_from_token(token: str) -> Optional[str]:
    token = token.strip().lower()
    if not token:
        return None
    if token in VENDOR_ALIASES:
        return VENDOR_ALIASES[token]
    stem = re.split(r"[-_]", token, maxsplit=1)[0]
    if stem in VENDOR_ALIASES:
        return VENDOR_ALIASES[stem]
    for alias in sorted(VENDOR_ALIASES, key=len, reverse=True):
        if len(alias) >= 4 and token.startswith(alias):
            return VENDOR_ALIASES[alias]
    return None


def infer_model_vendor(provider: Optional[str], model: Optional[str]) -> Optional[str]:
    """Infer the vendor/model family (e.g. ``anthropic``, ``openai``, ``google``) of a model.

    The model id is inspected first so multi-vendor routers (``nous``, ``openrouter``,
    ``vertex``, ``bedrock``, ...) resolve to the underlying family (``anthropic/claude-...``,
    ``us.anthropic.claude-...``, ``gemini-2.5-pro``). The provider is used only when the
    model id is not recognizable and the provider is a first-party vendor. Returns ``None``
    when the family cannot be determined.
    """
    for token in _TOKEN_SPLIT.split(str(model or "")):
        vendor = _vendor_from_token(token)
        if vendor:
            return vendor
    prov = str(provider or "").strip().lower()
    if not prov or prov == "auto" or prov in ROUTER_PROVIDERS:
        return None
    return _vendor_from_token(prov)
