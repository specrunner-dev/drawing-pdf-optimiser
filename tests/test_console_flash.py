"""Every child-process spawn from the shipped app must hide its console on Windows.

The shipped exe is windowless (console=False), so any subprocess.Popen/run
without CREATE_NO_WINDOW opens a black console window while it runs.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from drawing_pdf_optimiser import visual_verify as vv

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "drawing_pdf_optimiser"
_FAKE_CREATE_NO_WINDOW = 0x08000000


def test_no_window_creationflags_on_win32(monkeypatch):
    monkeypatch.setattr(vv.sys, "platform", "win32")
    monkeypatch.setattr(
        subprocess, "CREATE_NO_WINDOW", _FAKE_CREATE_NO_WINDOW, raising=False
    )
    assert vv._no_window_creationflags() == _FAKE_CREATE_NO_WINDOW


def test_no_window_creationflags_zero_off_win32(monkeypatch):
    monkeypatch.setattr(vv.sys, "platform", "linux")
    monkeypatch.setattr(
        subprocess, "CREATE_NO_WINDOW", _FAKE_CREATE_NO_WINDOW, raising=False
    )
    assert vv._no_window_creationflags() == 0


def test_taskkill_tree_passes_create_no_window(monkeypatch, tmp_path):
    monkeypatch.setattr(vv.sys, "platform", "win32")
    monkeypatch.setattr(
        subprocess, "CREATE_NO_WINDOW", _FAKE_CREATE_NO_WINDOW, raising=False
    )
    exe = tmp_path / "taskkill.exe"
    exe.write_bytes(b"fake")
    monkeypatch.setattr(vv, "_windows_taskkill_exe", lambda: exe)
    seen: dict = {}

    class _Done:
        returncode = 0

    def fake_run(*args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return _Done()

    monkeypatch.setattr(vv.subprocess, "run", fake_run)
    assert vv._taskkill_tree(4242) is True
    flags = seen["kwargs"].get("creationflags", 0)
    assert flags & _FAKE_CREATE_NO_WINDOW


def test_every_subprocess_spawn_in_src_passes_creationflags():
    sites: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in ("Popen", "run")
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
            ):
                sites.append(f"{path.relative_to(ROOT)}:{node.lineno}")
                keywords = {kw.arg for kw in node.keywords}
                assert "creationflags" in keywords, (
                    f"{path.relative_to(ROOT)}:{node.lineno} spawns a child "
                    "without creationflags (console flash on Windows)"
                )
    assert len(sites) >= 4, f"expected the known spawn sites, found {sites}"


def test_subprocess_module_used_is_the_stdlib_one():
    assert vv.subprocess is subprocess
    assert sys.platform in ("win32", "linux", "darwin") or True
