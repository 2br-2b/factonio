"""Verification Panel entries: normalization, aux-slot reads, validation and advisories."""

from __future__ import annotations

from typing import Any, Mapping, Optional

from ...foundation.store_kanban import get_root_hermes_home_path, normalize_reasoning_effort
from ...foundation.validators import single_line
from ...foundation.vocabulary import REASONING_EFFORT_LEVELS
from .models import EFFORT_KEY, effort_is_invalid, infer_model_vendor
from .policies import VERIFY_PANEL_AUX_KEY
from .settings import load_yaml_text


def normalize_panel_entry(raw: Any, *, source: str, index: int) -> Optional[dict[str, Any]]:
    """Normalize one panel member: ``{"provider", "model", "label", "reasoning_effort"}``, ``"provider/model"`` or
    ``"model"`` (string members carry ``reasoning_effort: None``).

    ``"openrouter/anthropic/claude-opus-4-6"`` splits at the first ``/`` into provider
    ``openrouter`` and model ``anthropic/claude-opus-4-6``; the vendor family is inferred from the
    model id first, so router-backed models resolve to their real vendor. Returns ``None`` for
    entries without a model or with an invalid ``reasoning_effort``.
    """
    provider: Optional[str] = None
    label: Optional[str] = None
    effort: Optional[str] = None
    if isinstance(raw, Mapping):
        model = str(raw.get("model") or "").strip()
        provider = str(raw.get("provider") or "").strip() or None
        label = single_line(raw.get("label")) or None
        try:
            effort = normalize_reasoning_effort(raw.get(EFFORT_KEY))
        except ValueError:
            return None
    elif isinstance(raw, str):
        text = raw.strip()
        head, sep, tail = text.partition("/")
        if sep and head.strip() and tail.strip():
            provider, model = head.strip(), tail.strip()
        else:
            model = text.strip("/").strip()
    else:
        return None
    if not model:
        return None
    if provider and provider.lower() == "auto":
        provider = None
    return {
        "provider": provider,
        "model": model,
        "label": label or (f"{provider}/{model}" if provider else model),
        "vendor": infer_model_vendor(provider, model),
        "source": source,
        "index": int(index),
        "reasoning_effort": effort,
    }


def coerce_panel_list(raw: Any) -> Optional[list[Any]]:
    """Accept a list, a ``{"models": [...]}`` mapping, or a comma-separated string; ``None`` when empty."""
    if isinstance(raw, Mapping):
        raw = raw.get("models") if raw.get("models") is not None else raw.get("panel")
    if isinstance(raw, str):
        raw = [part for part in (p.strip() for p in raw.split(",")) if part]
    if isinstance(raw, (list, tuple)) and len(raw) > 0:
        return list(raw)
    return None


def read_aux_panel() -> Optional[list[Any]]:
    """Read ``auxiliary.factonio_verify_panel`` raw (Hermes's aux-slot reader drops list values)."""
    candidates: list[Any] = []
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        if isinstance(cfg, dict):
            candidates.append((cfg.get("auxiliary") or {}).get(VERIFY_PANEL_AUX_KEY))
    except Exception:
        pass
    cfg_path = get_root_hermes_home_path() / "config.yaml"
    if cfg_path.is_file():
        try:
            data = load_yaml_text(cfg_path, cfg_path.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                candidates.append((data.get("auxiliary") or {}).get(VERIFY_PANEL_AUX_KEY))
        except Exception:
            pass
    for candidate in candidates:
        coerced = coerce_panel_list(candidate)
        if coerced:
            return coerced
    return None


def _normalize_panel_entries(raw_list: list[Any], source: str) -> tuple[list[dict[str, Any]], list[Any]]:
    entries: list[dict[str, Any]] = []
    invalid: list[Any] = []
    for idx, raw in enumerate(raw_list):
        entry = normalize_panel_entry(raw, source=source, index=idx)
        if entry is None:
            invalid.append(raw)
        else:
            entries.append(entry)
    return entries, invalid


def _panel_invalid_warning(
    entries: list[dict[str, Any]], vendors: list[str], unknown: list[str], source: str
) -> str:
    if not entries:
        return (
            "rigor=high requires a Verification Panel of at least 2 models from distinct vendor families, "
            "but no verify_panel is configured (set repos.<slug>.models.verify_panel, "
            f"auxiliary.{VERIFY_PANEL_AUX_KEY}, or settings.verify_panel)."
        )
    if len(entries) < 2:
        return (
            f"rigor=high requires at least 2 panel models from distinct vendor families; only "
            f"{entries[0]['label']} is configured ({source})."
        )
    if unknown:
        known = f"only {vendors[0]} is known and " if vendors else ""
        return (
            f"rigor=high requires at least 2 distinct known vendor families; {known}the vendor of "
            f"{', '.join(unknown)} could not be inferred ({source}). Use vendor-prefixed model ids "
            "(e.g. `nous/anthropic/...`, `nous/openai/...`, or `openrouter/google/...`)."
        )
    return (
        f"rigor=high Verification Panel collapses to a single vendor family ({vendors[0]}): "
        f"{', '.join(e['label'] for e in entries)}. Add a model from a different vendor ({source})."
    )


def _panel_advisories(valid: bool, duplicate_vendors: list[str], unknown: list[str], invalid: list[Any]) -> list[str]:
    advisories: list[str] = []
    if valid and duplicate_vendors:
        advisories.append(f"Panel repeats vendor family: {', '.join(duplicate_vendors)}.")
    if valid and unknown:
        advisories.append(f"Vendor could not be inferred for: {', '.join(unknown)} (not counted toward diversity).")
    bad_effort = sum(1 for raw in invalid if isinstance(raw, Mapping) and effort_is_invalid(raw.get(EFFORT_KEY)))
    malformed = len(invalid) - bad_effort
    if malformed:
        advisories.append(f"Ignored {malformed} malformed panel entr{'y' if malformed == 1 else 'ies'}.")
    if bad_effort:
        advisories.append(
            f"Ignored {bad_effort} panel entr{'y' if bad_effort == 1 else 'ies'} with an invalid reasoning_effort "
            f"(accepted levels: {', '.join(REASONING_EFFORT_LEVELS)})."
        )
    return advisories


def validate_verify_panel(raw_entries: Any, *, source: str = "override") -> dict[str, Any]:
    """Normalize panel members and check vendor-family diversity.

    ``valid`` requires at least two members spanning at least two distinct *known* vendor
    families; members whose vendor cannot be inferred never count toward diversity.
    """
    entries, invalid = _normalize_panel_entries(coerce_panel_list(raw_entries) or [], source)
    vendor_counts: dict[str, int] = {}
    for entry in entries:
        if entry["vendor"]:
            vendor_counts[entry["vendor"]] = vendor_counts.get(entry["vendor"], 0) + 1
    vendors = list(vendor_counts)
    duplicate_vendors = [v for v, n in vendor_counts.items() if n > 1]
    unknown = [e["label"] for e in entries if not e["vendor"]]
    valid = len(entries) >= 2 and len(vendors) >= 2
    warning = None if valid else _panel_invalid_warning(entries, vendors, unknown, source)
    advisories = _panel_advisories(valid, duplicate_vendors, unknown, invalid)
    return {
        "entries": entries,
        "vendors": vendors,
        "distinct_vendor_count": len(vendors),
        "duplicate_vendors": duplicate_vendors,
        "unknown_vendor_models": unknown,
        "valid": valid,
        "warning": warning,
        "source": source,
        "advisories": advisories,
    }
