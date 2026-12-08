"""Optional ``dpo_rust`` dispatch; Python remains the fallback."""
from __future__ import annotations

import collections
import logging
import os
from typing import Any, Callable

_LOG = logging.getLogger(__name__)

try:  # pragma: no cover - depends on the build
    import dpo_rust as ext
except Exception:  # ImportError, or a broken/mismatched binary
    ext = None

FALLBACKS: collections.Counter[str] = collections.Counter()
_DISABLED: set[str] = set()
_OFF = {"0", "off", "false", "no"}
_PASSTHROUGH = (KeyboardInterrupt, SystemExit, GeneratorExit)


def provided_pieces() -> frozenset[str]:
    return frozenset(getattr(ext, "PIECES", ()) if ext is not None else ())


def enabled(piece: str) -> bool:
    if ext is None or piece in _DISABLED or piece not in provided_pieces():
        return False
    if os.environ.get("DPO_RUST", "1").strip().lower() in _OFF:
        return False
    raw = os.environ.get("DPO_RUST_PIECES")
    if raw is None or raw.strip().lower() in ("", "all"):
        return True
    return piece in {p.strip() for p in raw.split(",")}


def _is_panic(e: BaseException) -> bool:
    return type(e).__name__ == "PanicException"


def call(
    piece: str,
    fast: Callable[..., Any],
    slow: Callable[..., Any],
    *args: Any,
    passthrough: tuple[type[BaseException], ...] = (),
    **kwargs: Any,
) -> Any:
    """Run ``fast`` (Rust-backed) when ``piece`` is enabled, else ``slow`` (Python).

    ``passthrough`` lists app exceptions that the Python code would raise too (they are
    re-raised as-is rather than re-running Python)."""
    if not enabled(piece):
        return slow(*args, **kwargs)
    try:
        return fast(*args, **kwargs)
    except _PASSTHROUGH:
        raise
    except BaseException as e:  # noqa: BLE001 - deliberate catch-all, Python is the fallback
        if passthrough and isinstance(e, passthrough):
            raise
        if ext is not None and isinstance(e, ext.UsePython):
            FALLBACKS[f"{piece}:use_python"] += 1
        elif _is_panic(e):
            FALLBACKS[f"{piece}:panic"] += 1
            _DISABLED.add(piece)
            _LOG.warning("Rust %s step panicked; using Python for the rest of this run", piece)
        else:
            FALLBACKS[f"{piece}:error"] += 1
            _LOG.debug("Rust %s step failed (%s); using Python", piece, type(e).__name__)
        return slow(*args, **kwargs)


def _reset_for_tests() -> None:
    FALLBACKS.clear()
    _DISABLED.clear()
