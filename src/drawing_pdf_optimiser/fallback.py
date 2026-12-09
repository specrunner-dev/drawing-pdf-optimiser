"""Restore original pages into an optimised PDF when per-page checks fail."""
from __future__ import annotations

import pikepdf


def _copy_foreign_from_ref(
    dst: pikepdf.Pdf, ref: pikepdf.Pdf, obj: pikepdf.Object
) -> pikepdf.Object:
    """Copy one object from ``ref`` into ``dst``; direct objects are made indirect first."""
    if obj.is_indirect:
        return dst.copy_foreign(obj)
    return dst.copy_foreign(ref.make_indirect(obj))


def _copy_contents_raw(
    dst: pikepdf.Pdf, ref: pikepdf.Pdf, contents: pikepdf.Object
) -> pikepdf.Object:
    """Copy encoded page /Contents streams verbatim (filter chain preserved)."""
    if isinstance(contents, pikepdf.Array):
        return pikepdf.Array(
            [_copy_foreign_from_ref(dst, ref, stream) for stream in contents]
        )
    return _copy_foreign_from_ref(dst, ref, contents)


def _copy_page_content(
    dst: pikepdf.Pdf,
    ref: pikepdf.Pdf,
    ref_page: pikepdf.Page,
    dst_page: pikepdf.Page,
) -> None:
    """Restore original page content streams and resources on one sheet."""
    if "/Contents" in ref_page.obj:
        dst_page.obj.Contents = _copy_contents_raw(dst, ref, ref_page.obj.Contents)
    if "/Resources" in ref_page.obj:
        res = ref_page.obj.Resources
        if isinstance(res, pikepdf.Dictionary) and len(res.keys()) > 0:
            dst_page.obj.Resources = _copy_foreign_from_ref(dst, ref, res)
        else:
            dst_page.obj.Resources = pikepdf.Dictionary({})
    elif "/Resources" in dst_page.obj:
        dst_page.obj.Resources = pikepdf.Dictionary({})


def restore_original_pages(
    ref_path: str,
    cand_path: str,
    dest_path: str,
    page_numbers: list[int],
) -> int:
    """
    Copy paintable page content from ``ref_path`` into ``cand_path``; write ``dest_path``.

    ``page_numbers`` are **1-based** sheet numbers. Returns count of pages restored.
    """
    if not page_numbers:
        with pikepdf.open(cand_path) as cand:
            cand.save(dest_path, fix_metadata_version=False)
        return 0

    unique = sorted({p for p in page_numbers if p >= 1})
    with pikepdf.open(ref_path) as ref, pikepdf.open(cand_path) as cand:
        n = len(cand.pages)
        for p1 in unique:
            if p1 > n:
                continue
            _copy_page_content(cand, ref, ref.pages[p1 - 1], cand.pages[p1 - 1])
        cand.save(dest_path, fix_metadata_version=False)
    return len(unique)