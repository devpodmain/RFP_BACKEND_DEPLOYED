# app/core/brand.py
from importlib.resources import files

_CACHE_BYTES: bytes | None = None

def load_propease_logo_bytes() -> bytes:
    """
    Loads PropEase logo from package data and caches it in memory.
    Ensure app/static/brand/__init__.py exists so it's a package.
    """
    global _CACHE_BYTES
    if _CACHE_BYTES is None:
        logo_path = files("app.static.brand") / "propease_logo.png"
        _CACHE_BYTES = logo_path.read_bytes()
    return _CACHE_BYTES
