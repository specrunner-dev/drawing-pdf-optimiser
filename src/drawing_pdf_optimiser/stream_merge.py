"""Losslessly merge byte-identical indirect stream objects (e.g. duplicate font files)."""
from __future__ import annotations

import hashlib
import zlib
from collections.abc import Callable
from typing import Any

import pikepdf

from .errors import OptimiseCancelled

_STREAM_DICT_OMIT: frozenset[str] = frozenset({"/Length", "/DL"})
_MAX_DECODED_BYTES = 64 * 1024 * 1024


def _dict_key(name: pikepdf.Name | str) -> str:
    return str(name)


def _scalar_token(value: Any) -> tuple:
    if isinstance(value, pikepdf.Object) and value.is_indirect:
        return ("ref", value.objgen)
    if isinstance(value, pikepdf.Name):
        return ("name", str(value))
    if isinstance(value, pikepdf.String):
        return ("str", bytes(value))
    if isinstance(value, pikepdf.Array):
        return ("array", tuple(_scalar_token(v) for v in value))
    if isinstance(value, pikepdf.Dictionary):
        items = tuple(
            (_dict_key(k), _scalar_token(value[k]))
            for k in sorted(value.keys(), key=_dict_key)
        )
        return ("dict", items)
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("real", value)
    if isinstance(value, (bytes, bytearray)):
        return ("str", bytes(value))
    if isinstance(value, pikepdf.Object):
        return ("pdfobj", repr(value))
    return ("repr", repr(value))


def stream_metadata_token(stream: pikepdf.Stream) -> tuple:
    items = tuple(
        (_dict_key(k), _scalar_token(stream[k]))
        for k in sorted(stream.keys(), key=_dict_key)
        if _dict_key(k) not in _STREAM_DICT_OMIT
    )
    return items


def _stream_filters(stream: pikepdf.Stream) -> list[pikepdf.Name]:
    raw = stream.get("/Filter", None)
    if raw is None:
        return []
    if isinstance(raw, pikepdf.Array):
        return list(raw)
    return [raw]


def _decode_stream_bounded(stream: pikepdf.Stream) -> bytes | None:
    """Decode with a hard size cap; None if unsupported, oversize, or corrupt."""
    try:
        filters = _stream_filters(stream)
        raw = stream.read_raw_bytes()
    except Exception:
        return None
    if not filters:
        if len(raw) > _MAX_DECODED_BYTES:
            return None
        return raw
    if len(filters) != 1 or filters[0] != pikepdf.Name.FlateDecode:
        return None
    try:
        dec = zlib.decompressobj()
        out = dec.decompress(raw, _MAX_DECODED_BYTES + 1)
        if dec.unconsumed_tail or len(out) > _MAX_DECODED_BYTES:
            return None
        return out
    except Exception:
        return None


def _stream_raw_key(
    stream: pikepdf.Stream,
) -> tuple[tuple[bytes, tuple], pikepdf.Stream] | None:
    if not stream.is_indirect:
        return None
    try:
        raw = stream.read_raw_bytes()
    except Exception:
        return None
    digest = hashlib.sha256(raw).digest()
    return (digest, stream_metadata_token(stream)), stream


def _raw_streams_equal(a: pikepdf.Stream, b: pikepdf.Stream) -> bool:
    try:
        return a.read_raw_bytes() == b.read_raw_bytes()
    except Exception:
        return False


def _decoded_streams_equal(a: pikepdf.Stream, b: pikepdf.Stream) -> bool:
    left = _decode_stream_bounded(a)
    right = _decode_stream_bounded(b)
    return left is not None and left == right


def _iter_indirect_streams(pdf: pikepdf.Pdf) -> list[pikepdf.Stream]:
    seen: set[tuple[int, int]] = set()
    out: list[pikepdf.Stream] = []
    for obj in pdf.objects:
        if not isinstance(obj, pikepdf.Stream) or not obj.is_indirect:
            continue
        if obj.objgen in seen:
            continue
        seen.add(obj.objgen)
        out.append(obj)
    return out


def _build_remap(
    streams: list[pikepdf.Stream],
    *,
    key_fn: Callable[[pikepdf.Stream], tuple[tuple, pikepdf.Stream] | None],
    payloads_equal: Callable[[pikepdf.Stream, pikepdf.Stream], bool],
    cancel: Callable[[], bool] | None = None,
) -> tuple[dict[tuple[int, int], pikepdf.Object], int, int]:
    groups: dict[tuple, list[pikepdf.Stream]] = {}
    peers: dict[tuple, list[pikepdf.Stream]] = {}
    for stream in streams:
        if cancel is not None and cancel():
            raise OptimiseCancelled()
        keyed = key_fn(stream)
        if keyed is None:
            continue
        key, _same = keyed
        bucket_peers = peers.get(key)
        if bucket_peers is not None and not any(
            payloads_equal(peer, stream) for peer in bucket_peers
        ):
            continue
        if bucket_peers is None:
            peers[key] = [stream]
        else:
            bucket_peers.append(stream)
        bucket = groups.setdefault(key, [])
        if not bucket or bucket[-1].objgen != stream.objgen:
            bucket.append(stream)
    remap: dict[tuple[int, int], pikepdf.Object] = {}
    groups_merged = 0
    objects_replaced = 0
    for bucket in groups.values():
        if len(bucket) < 2:
            continue
        bucket.sort(key=lambda s: s.objgen)
        canonical = bucket[0]
        groups_merged += 1
        for dup in bucket[1:]:
            if dup.objgen == canonical.objgen:
                continue
            remap[dup.objgen] = canonical
            objects_replaced += 1
    return remap, groups_merged, objects_replaced


def _apply_remap(
    pdf: pikepdf.Pdf,
    remap: dict[tuple[int, int], pikepdf.Object],
    cancel: Callable[[], bool] | None,
) -> None:
    seen: set[tuple[int, int]] = set()
    pending: list[Any] = [o for o in pdf.objects if o is not None]
    while pending:
        if cancel is not None and cancel():
            raise OptimiseCancelled()
        obj = pending.pop()
        if isinstance(obj, pikepdf.Object) and obj.is_indirect:
            if obj.objgen in seen:
                continue
            seen.add(obj.objgen)
        if isinstance(obj, pikepdf.Array):
            for i in range(len(obj)):
                child = obj[i]
                if (
                    isinstance(child, pikepdf.Object)
                    and child.is_indirect
                    and child.objgen in remap
                ):
                    obj[i] = remap[child.objgen]
                elif child is not None:
                    pending.append(child)
        elif isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            for k in list(obj.keys()):
                child = obj[k]
                if (
                    isinstance(child, pikepdf.Object)
                    and child.is_indirect
                    and child.objgen in remap
                ):
                    obj[k] = remap[child.objgen]
                elif child is not None:
                    pending.append(child)


def merge_identical_streams(
    pdf: pikepdf.Pdf,
    *,
    cancel: Callable[[], bool] | None = None,
) -> dict:
    """Replace duplicate indirect streams with one canonical object each."""
    streams = _iter_indirect_streams(pdf)
    skipped_decode = 0

    raw_remap, raw_groups, raw_replaced = _build_remap(
        streams,
        key_fn=_stream_raw_key,
        payloads_equal=_raw_streams_equal,
        cancel=cancel,
    )

    survivors = [s for s in streams if s.objgen not in raw_remap]

    def decoded_key(
        stream: pikepdf.Stream,
    ) -> tuple[tuple[bytes, tuple], pikepdf.Stream] | None:
        decoded = _decode_stream_bounded(stream)
        if decoded is None:
            return None
        digest = hashlib.sha256(decoded).digest()
        return (digest, stream_metadata_token(stream)), stream

    decoded_remap, decoded_groups, decoded_replaced = _build_remap(
        survivors,
        key_fn=decoded_key,
        payloads_equal=_decoded_streams_equal,
        cancel=cancel,
    )

    for stream in survivors:
        if cancel is not None and cancel():
            raise OptimiseCancelled()
        if stream.objgen in decoded_remap:
            continue
        if decoded_key(stream) is None and _stream_filters(stream):
            skipped_decode += 1

    remap = {**raw_remap, **decoded_remap}
    if remap:
        _apply_remap(pdf, remap, cancel)

    unique_raw_keys: set[tuple] = set()
    for stream in streams:
        if cancel is not None and cancel():
            raise OptimiseCancelled()
        keyed = _stream_raw_key(stream)
        if keyed is not None:
            unique_raw_keys.add(keyed[0])
    unique_raw = len(unique_raw_keys)
    return {
        "stream_groups_merged": raw_groups + decoded_groups,
        "stream_objects_replaced": raw_replaced + decoded_replaced,
        "stream_objects_replaced_raw": raw_replaced,
        "stream_objects_replaced_decoded": decoded_replaced,
        "stream_candidates_skipped": skipped_decode,
        "unique_stream_fingerprints": unique_raw,
    }


def run_stream_merge(
    src: str,
    dst: str,
    *,
    cancel: Callable[[], bool] | None = None,
) -> dict:
    with pikepdf.open(src) as pdf:
        stats = merge_identical_streams(pdf, cancel=cancel)
        pdf.save(
            dst,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
            recompress_flate=False,
            fix_metadata_version=False,
        )
    return stats