"""Agent and tool extension subsystem.

Auto-discovered by ask.py's _load_extension_modules() and on package import
so EXTENSION_REGISTRY is always populated regardless of entry point.
"""
from importlib import import_module
from pathlib import Path as _P
from pkgutil import walk_packages
from assets.core.registry import EXTENSION_REGISTRY

for _m in walk_packages([str(_P(__file__).parent)], prefix=f"{__name__}."):
    _leaf = _m.name.rsplit(".", 1)[-1]
    if not _leaf.startswith("_") and _leaf != "base":
        import_module(_m.name)


def get_extension(name: str, config: dict | None = None):
    """Retrieve and instantiate a registered extension by name."""
    if name not in EXTENSION_REGISTRY:
        return None
    ext_cls = EXTENSION_REGISTRY[name]["extension_class"]
    return ext_cls(name, config or {})
