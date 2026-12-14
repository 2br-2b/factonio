"""One `factonio` package identity and one `schemas` module per checkout for every `dashboard/` module (stdlib only)."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SRC_PKG_ROOT = PLUGIN_ROOT / "src" / "factonio"
CANONICAL_PKG = "factonio"


def is_plugin_root_package(mod: Any) -> bool:
    """True when ``mod`` is a package whose ``__path__`` (or ``__file__``) is this checkout's `src/factonio/`."""
    paths = list(getattr(mod, "__path__", None) or [])
    if not paths and getattr(mod, "__file__", None):
        paths = [str(Path(mod.__file__).parent)]
    for entry in paths:
        try:
            if Path(entry).resolve() == SRC_PKG_ROOT:
                return True
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
    return False


def bind_package(name: str) -> None:
    """Import ``SRC_PKG_ROOT`` as package ``name`` (``register()`` is never called)."""
    spec = importlib.util.spec_from_file_location(
        name, SRC_PKG_ROOT / "__init__.py", submodule_search_locations=[str(SRC_PKG_ROOT)]
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load Factonio package {name!r} from {SRC_PKG_ROOT / '__init__.py'}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        for key in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
            sys.modules.pop(key, None)
        raise


def resolve_package_name() -> str:
    """One package identity per checkout, so `config` / `trail` locks are never split across copies.

    Reuse ``factonio`` when it is this checkout, else any already-loaded package of this checkout
    (Hermes loads it as ``hermes_plugins.<slug>.src.factonio``); bind ``factonio`` when it is free; only when a
    *different* checkout owns ``factonio`` fall back to a deterministic path-keyed name.
    """
    canonical = sys.modules.get(CANONICAL_PKG)
    if canonical is not None and is_plugin_root_package(canonical):
        return CANONICAL_PKG
    loaded = [k for k, m in list(sys.modules.items()) if m is not None and getattr(m, "__path__", None)]
    for name in sorted(loaded, key=lambda k: (k.startswith("_"), k)):
        if is_plugin_root_package(sys.modules[name]):
            return name
    if canonical is None:
        bind_package(CANONICAL_PKG)
        return CANONICAL_PKG
    name = "factonio_checkout_" + hashlib.sha256(str(PLUGIN_ROOT).encode("utf-8")).hexdigest()[:16]
    if name not in sys.modules:
        bind_package(name)
    return name


SCHEMAS_PACKAGE = Path(__file__).with_name("schemas").resolve()
SCHEMAS_PATH = SCHEMAS_PACKAGE / "__init__.py"


def same_file(file: Any, target: Path) -> bool:
    try:
        return isinstance(file, str) and Path(file).name == target.name and Path(file).resolve() == target
    except (OSError, RuntimeError, ValueError):
        return False


def load_schemas() -> Any:
    """The `dashboard/schemas/` package by file path: reuse one already loaded from it, else load it once.

    Path-based so it works however the API module was imported (`dashboard.plugin_api`, a file spec, or Hermes).
    """
    for mod in list(sys.modules.values()):
        if mod is not None and same_file(getattr(mod, "__file__", None), SCHEMAS_PATH):
            return mod
    name = "factonio_dashboard_schemas_" + hashlib.sha256(str(SCHEMAS_PATH).encode("utf-8")).hexdigest()[:16]
    spec = importlib.util.spec_from_file_location(name, SCHEMAS_PATH,
                                                  submodule_search_locations=[str(SCHEMAS_PACKAGE)])
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load dashboard schemas from {SCHEMAS_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        for loaded in [n for n in sys.modules if n == name or n.startswith(name + ".")]:
            sys.modules.pop(loaded, None)
        raise
    return module


PKG_NAME = resolve_package_name()
schemas = load_schemas()
