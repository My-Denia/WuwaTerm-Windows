"""Standalone loader for the shared Rust text kernel ``_wuwaterm_text_kernel``.

The editor's pure modules (segmentation, structure checks, consistency LQA,
structured formats, document anchor) call the compiled PyO3 extension
directly instead of going through the embedded ``wuwaterm`` package. This leaf
module mirrors the small subset of ``wuwaterm.native_kernel`` those callers
need: loading the extension once, aligning its frozen ``str.isdigit()`` table
with the running Python, compressing codepoint ranges and invoking the
``anchor_extract_v1_json`` harvest.

No imports from ``wuwaterm``: the native extension is the only shared
artifact, so the editor does not depend on the Core Python package.
"""

from __future__ import annotations

import importlib
import json
import unicodedata
from collections.abc import Iterable, Sequence
from types import ModuleType

_NATIVE_MODULE_NAME = "_wuwaterm_text_kernel"
# The Rust kernel ships Python 3.12's Unicode 15.0.0 `str.isdigit()` table and
# accepts the running runtime's delta for any other Unicode database.
RUST_DIGIT_UNICODE_VERSION = "15.0.0"

_UNSET = object()
_native_module_cache: ModuleType | None | object = _UNSET


def _runtime_digit_codepoints() -> frozenset[int]:
    return frozenset(cp for cp in range(0x110000) if chr(cp).isdigit())


def compress_ranges(codepoints: Iterable[int]) -> list[tuple[int, int]]:
    """Compress sorted codepoints into inclusive, disjoint ranges."""
    ranges: list[list[int]] = []
    for cp in sorted(codepoints):
        if ranges and cp == ranges[-1][1] + 1:
            ranges[-1][1] = cp
        else:
            ranges.append([cp, cp])
    return [(lo, hi) for lo, hi in ranges]


def _configure_native_digit_table(mod: ModuleType) -> None:
    """Install the running Python's ``str.isdigit()`` delta into the Rust kernel.

    The Rust core freezes Python 3.12's Unicode 15.0.0 table. Python 3.11
    reports Unicode 14.0.0, where Kawi U+11F50..U+11F59 and Nag Mundari
    U+1E4F0..U+1E4F9 are not digits, so the delta is derived from the runtime
    itself and installed once.
    """
    configure = getattr(mod, "set_digit_overrides", None)
    frozen = getattr(mod, "digit_ranges", None)
    if not callable(configure) or not callable(frozen):
        return
    if unicodedata.unidata_version == RUST_DIGIT_UNICODE_VERSION:
        return
    frozen_codepoints = {
        cp for lo, hi in frozen() for cp in range(int(lo), int(hi) + 1)
    }
    runtime_codepoints = _runtime_digit_codepoints()
    configure(
        compress_ranges(runtime_codepoints - frozen_codepoints),
        compress_ranges(frozen_codepoints - runtime_codepoints),
    )


def load_native_module() -> ModuleType | None:
    """Import and cache ``_wuwaterm_text_kernel``, or return None if absent."""
    global _native_module_cache
    if _native_module_cache is _UNSET:
        try:
            mod: ModuleType | None = importlib.import_module(_NATIVE_MODULE_NAME)
        except ImportError:
            mod = None
        if mod is not None:
            _configure_native_digit_table(mod)
        _native_module_cache = mod
    assert _native_module_cache is not _UNSET
    return _native_module_cache  # type: ignore[return-value]


def require_native_module() -> ModuleType:
    """Return the compiled ``_wuwaterm_text_kernel`` extension or raise RuntimeError."""
    mod = load_native_module()
    if mod is None:
        raise RuntimeError(
            "_wuwaterm_text_kernel native extension (wuwaterm-text-kernel) is required; "
            "install the WuwaTerm Core and native kernel wheels together "
            "(wuwaterm-*.whl and wuwaterm_text_kernel-*-cp311-abi3-*.whl) or build "
            "from source with `maturin develop --release -m crates/wuwaterm-text-kernel-py/Cargo.toml`."
        )
    return mod


def harvest_established_renderings(
    source_text: str,
    target_text: str,
    *,
    official_pairs: Sequence[tuple[str, str]] = (),
    already_established: Sequence[tuple[str, str]] = (),
) -> tuple[tuple[str, str], ...] | None:
    """Harvest one finished segment's renderings in the shared Rust kernel.

    ``anchor_extract_v1_json`` is the single implementation of the
    ``established-renderings-v1`` contract, shared with the WASM client and
    Core. The returned pairs are the unbounded harvest; the document anchor's
    own caps are applied by its caller. ``None`` means the kernel rejected the
    request as over its documented limit -- 2000 pairs per side, 65536 bytes of
    segment text, or 8 MiB of encoded JSON -- which the caller treats as
    "nothing established here".
    """
    mod = require_native_module()
    request = {
        "segments": [
            {
                "source_text": source_text,
                "target_text": target_text,
                "official_pairs": [list(pair) for pair in official_pairs],
                "already_established": [list(pair) for pair in already_established],
            }
        ]
    }
    response = json.loads(
        mod.anchor_extract_v1_json(json.dumps(request, ensure_ascii=False))
    )
    if not response.get("ok"):
        code = response.get("error", {}).get("code")
        if code in ("anchor_limit", "request_limit"):
            return None
        raise RuntimeError(f"anchor_extract_v1_json failed: {code}")
    return tuple(
        (str(source), str(target))
        for source, target in response["data"][0]["renderings"]
    )
