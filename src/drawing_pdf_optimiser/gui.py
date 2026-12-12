"""Tkinter GUI for Drawing PDF Optimiser (Windows desktop v1)."""
from __future__ import annotations

import atexit
from dataclasses import dataclass
from typing import Literal
import os
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk, scrolledtext

from . import __version__
from .errors import (
    KEPT_ORIGINAL_STATUS_LABEL,
    format_kept_original_result,
    kept_original_reason,
    user_message,
)
from .run_log import log_failure, redact_path, redact_user_paths
from .eta import EtaEstimator, format_eta
from .io_util import cleanup_stale_temp_files
from .outputs import ClashChoice, default_output_dir, resolve_output, validate_output_dir
from .pipeline import (
    OptimiseResult,
    linework_skip_user_line,
    optimise,
    result_fallback_reason_lines,
    result_fallback_reason_summary,
)
from .presets import PRESETS, PresetName
from .settings import Settings, format_total_saved, load_settings, save_settings
from .cadcomp import kill_active_cadcomp_pool, terminate_active_cadcomp_pool
from .visual_verify import (
    kill_active_worker_processes,
    terminate_active_frozen_worker,
    terminate_active_visual_helpers,
)

try:  # Drag and drop is optional: the app works without it.
    from tkinterdnd2 import DND_FILES, TkinterDnD
except Exception:  # pragma: no cover - depends on the install
    DND_FILES = None
    TkinterDnD = None

ABOUT_URL = "https://specrunner.co.nz"
SKIP_CHECKS_REMINDER = (
    "  Checks were skipped. Please look over the optimised PDF before you use it."
)
_MAIN_UI: "OptimiserFrame | None" = None
_EncryptPromptChoice = Literal["skip", "continue"]
_PENDING_ENCRYPT_PROMPT: queue.Queue[_EncryptPromptChoice] | None = None

# Light theme (Linear / Rams inspired)
C_WINDOW = "#f8fafc"
C_CARD = "#ffffff"
C_TEXT = "#0f172a"
C_MUTED = "#475569"
C_FOOTER_MUTED = "#64748b"
C_BORDER = "#e2e8f0"
C_ACCENT = "#0369a1"
C_ACCENT_HOVER = "#075985"
C_PROGRESS_TRACK = "#e0f2fe"
C_AMBER = "#b45309"
C_AMBER_BG = "#fffbeb"

PRESET_DISPLAY_LABEL: dict[PresetName, str] = {
    "good": "High Quality",
    "better": "Balanced",
    "best": "Smallest Size",
}
PRESET_DISPLAY_ID: dict[str, PresetName] = {
    v: k for k, v in PRESET_DISPLAY_LABEL.items()
}
# Wording checked against presets.py (all presets run cadcomp linework tidying).
PRESET_HELPER: dict[PresetName, str] = {
    "good": "Images left as they are. Linework tidied and compressed.",
    "better": "Downsamples photos and scans to print quality. Linework tidied with a fine grid snap.",
    "best": "Strongest image compression for email. Linework tidied with a stronger grid snap.",
}

FONT_FAMILY = "Segoe UI" if sys.platform == "win32" else "TkDefaultFont"
LOG_EXPORT_MAX_BYTES = 1_000_000
LOG_WIDGET_MAX_CHARS = 200_000
LOG_TRUNCATED_PREFIX = "[Older log lines omitted. Showing the last 1 MB only.]\n\n"


def prepare_log_for_export(raw: str) -> str:
    """Redact profile paths and cap exported log text to the last 1 MB."""
    text = raw.replace("\r\n", "\n")
    encoded = text.encode("utf-8")
    if len(encoded) > LOG_EXPORT_MAX_BYTES:
        chunk = encoded[-LOG_EXPORT_MAX_BYTES:].decode("utf-8", errors="ignore")
        cut = chunk.find("\n")
        if cut != -1:
            chunk = chunk[cut + 1 :]
        text = LOG_TRUNCATED_PREFIX + chunk
    return redact_user_paths(text).strip()


def _first_valid_dropped_pdf(dropped: list[str]) -> tuple[str | None, bool]:
    """First readable .pdf path in drop order, and whether to show the multi-file note."""
    pdf_entries = [p for p in dropped if str(p).lower().endswith(".pdf")]
    if not pdf_entries:
        return None, False
    show_note = len(dropped) > 1 or len(pdf_entries) > 1
    for path in pdf_entries:
        try:
            if os.path.isfile(path):
                return path, show_note
        except OSError:
            continue
    return None, show_note


def _resolve_pending_encrypt_prompt(*, skip: bool = True) -> None:
    """Answer an in-flight encrypted-file prompt (default Skip) so workers can exit."""
    global _PENDING_ENCRYPT_PROMPT
    pending = _PENDING_ENCRYPT_PROMPT
    if pending is not None and not pending.full():
        pending.put("skip" if skip else "continue")
    dismiss = getattr(_MAIN_UI, "_dismiss_inline_prompt", None)
    if callable(dismiss):
        try:
            dismiss()
        except Exception:
            pass


PIKEPDF_SOURCE = (
    "pikepdf 10.18.2 (MPL-2.0)\n"
    "Source: https://github.com/pikepdf/pikepdf/tree/v10.18.2\n"
    "https://pypi.org/project/pikepdf/10.18.2/"
)


def _bundle_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parents[2]


def _notices_text() -> str:
    """Licence notices shown under Licences.... Developer provenance files are not included."""
    root = _bundle_root()
    for candidate in (
        root / "THIRD-PARTY-NOTICES.md",
        root / "licenses" / "THIRD-PARTY-NOTICES.md",
    ):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace")
    return "Third-party notices file was not found in this install."


def _truncate_middle(text: str, max_len: int = 52) -> str:
    if len(text) <= max_len:
        return text
    head = (max_len - 1) // 2
    tail = max_len - head - 1
    return f"{text[:head]}…{text[-tail:]}"


def _fmt_size_mb(n: int) -> str:
    return f"{n / 1_000_000:.2f} MB"


def _fmt_size_log(n: int) -> str:
    if n >= 1_048_576:
        return f"{n / 1_048_576:.2f} MiB"
    return f"{n / 1024:.1f} KiB"


def _apply_theme(root: tk.Misc) -> ttk.Style:
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    root.configure(bg=C_WINDOW)
    style.configure(".", background=C_WINDOW, foreground=C_TEXT, font=(FONT_FAMILY, 10))
    style.configure("TFrame", background=C_WINDOW)
    style.configure("Card.TFrame", background=C_CARD)
    style.configure(
        "CardHeader.TFrame",
        background=C_CARD,
    )
    style.configure("Muted.TLabel", background=C_WINDOW, foreground=C_MUTED, font=(FONT_FAMILY, 9))
    style.configure(
        "CardMuted.TLabel", background=C_CARD, foreground=C_MUTED, font=(FONT_FAMILY, 9)
    )
    style.configure(
        "FooterMuted.TLabel",
        background=C_WINDOW,
        foreground=C_FOOTER_MUTED,
        font=(FONT_FAMILY, 9),
    )
    style.configure("Title.TLabel", background=C_WINDOW, foreground=C_TEXT, font=(FONT_FAMILY, 14, "bold"))
    style.configure("Helper.TLabel", background=C_WINDOW, foreground=C_MUTED, font=(FONT_FAMILY, 9))
    style.configure("TLabel", background=C_WINDOW, foreground=C_TEXT)
    style.configure("Card.TLabel", background=C_CARD, foreground=C_TEXT)
    style.configure(
        "TButton",
        padding=(12, 6),
        font=(FONT_FAMILY, 10),
    )
    style.configure(
        "Primary.TButton",
        background=C_ACCENT,
        foreground="#ffffff",
        borderwidth=0,
        focuscolor=C_ACCENT,
        padding=(14, 7),
    )
    style.map(
        "Primary.TButton",
        background=[("active", C_ACCENT_HOVER), ("pressed", C_ACCENT_HOVER), ("disabled", C_BORDER)],
        foreground=[("disabled", C_MUTED)],
    )
    style.configure(
        "Text.TButton",
        padding=(4, 2),
        borderwidth=0,
        relief=tk.FLAT,
        background=C_WINDOW,
        foreground=C_MUTED,
    )
    style.map(
        "Text.TButton",
        foreground=[("active", C_TEXT), ("pressed", C_TEXT)],
        background=[("active", C_WINDOW), ("pressed", C_WINDOW)],
    )
    style.configure(
        "Segment.TButton",
        padding=(14, 6),
        borderwidth=1,
        relief=tk.FLAT,
        background=C_CARD,
        foreground=C_MUTED,
    )
    style.configure(
        "SegmentActive.TButton",
        padding=(14, 6),
        borderwidth=1,
        relief=tk.FLAT,
        background=C_ACCENT,
        foreground="#ffffff",
    )
    style.map(
        "Segment.TButton",
        background=[("active", C_PROGRESS_TRACK)],
        foreground=[("active", C_TEXT)],
    )
    style.map(
        "SegmentActive.TButton",
        background=[("active", C_ACCENT_HOVER), ("pressed", C_ACCENT_HOVER)],
    )
    style.configure(
        "Treeview",
        background=C_CARD,
        fieldbackground=C_CARD,
        foreground=C_TEXT,
        borderwidth=0,
        rowheight=28,
        font=(FONT_FAMILY, 10),
    )
    style.configure(
        "Treeview.Heading",
        background=C_WINDOW,
        foreground=C_MUTED,
        relief=tk.FLAT,
        font=(FONT_FAMILY, 9),
    )
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.configure("TCheckbutton", background=C_WINDOW, foreground=C_TEXT)
    return style


class _SaveFolderError(Exception):
    """The save folder could not be created or used."""


@dataclass
class _HistoryRow:
    iid: str
    in_path: str
    out_path: str | None = None
    status: str = "Ready"
    status_detail: str = ""
    original_mb: str = ""
    optimised_mb: str = ""
    saved_pct: str = ""
    time_s: str = ""
    skipped_checks: bool = False


def _input_file_size_bytes(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def find_waiting_row_iid(row_meta: dict[str, _HistoryRow]) -> str | None:
    """Row iid for a PDF chosen but not yet optimised (Status Ready)."""
    for iid, meta in row_meta.items():
        if meta.status == "Ready":
            return iid
    return None


def optimise_row_reuse_iid(row_meta: dict[str, _HistoryRow], in_path: str) -> str | None:
    """If a waiting row is for this input path, return its iid so the run updates it in place."""
    waiting = find_waiting_row_iid(row_meta)
    if waiting is None:
        return None
    if row_meta[waiting].in_path == in_path:
        return waiting
    return None


class OptimiserFrame(ttk.Frame):
    def __init__(self, master: tk.Misc, settings: Settings | None = None) -> None:
        super().__init__(master)
        self._queue: list[str] = []
        self._busy = False
        self._cancel = threading.Event()
        self.settings = settings if settings is not None else load_settings()
        self._eta = EtaEstimator()
        self._dnd_ready = False
        self._row_meta: dict[str, _HistoryRow] = {}
        self._active_row_iid: str | None = None
        self._prompt_active = False
        self._prompt_on_answer = None
        self._prompt_default = None
        self._prompt_escape = None
        self._prompt_buttons: dict = {}
        self._prompt_saved_states: list = []
        self._prompt_key_binds: list[str] = []
        self._style = _apply_theme(master)
        self._build()
        cleanup_stale_temp_files(self._output_dir())

    def _build(self) -> None:
        self.configure(style="TFrame")
        outer = ttk.Frame(self, style="TFrame", padding=(20, 16, 20, 12))
        outer.pack(fill=tk.BOTH, expand=True)

        self._build_header(outer)
        self._build_presets(outer)
        self._build_output_bar(outer)
        self._build_options(outer)
        self._build_prompt_panel(outer)
        self._build_card(outer)
        self._build_footer(outer)

        # Raw run log (dialog only; keeps tests and Details working).
        self.log = tk.Text(self, height=4, wrap=tk.WORD, state=tk.DISABLED)
        # Not packed; accessed via get() in tests.

        self._refresh_optimize_button()
        self._refresh_card_mode()
        self._update_open_folder_btn()

    def _build_header(self, parent: ttk.Frame) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=tk.X, pady=(0, 14))
        left = ttk.Frame(row)
        left.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(left, text="Drawing PDF Optimiser", style="Title.TLabel").pack(
            anchor=tk.W
        )
        ttk.Label(
            left, text="by SpecRunner", style="Muted.TLabel"
        ).pack(anchor=tk.W, pady=(2, 0))
        right = ttk.Frame(row)
        right.pack(side=tk.RIGHT)
        ttk.Button(right, text="About", style="Text.TButton", command=self._show_about).pack(
            side=tk.RIGHT, padx=(8, 0)
        )
        ttk.Button(
            right, text="Licences", style="Text.TButton", command=self._show_licences
        ).pack(side=tk.RIGHT)

    def _build_presets(self, parent: ttk.Frame) -> None:
        seg = ttk.Frame(parent)
        seg.pack(fill=tk.X, pady=(0, 6))
        self.preset_var = tk.StringVar(value=self.settings.preset)
        self._segment_buttons: dict[PresetName, ttk.Button] = {}
        keys: tuple[PresetName, ...] = ("good", "better", "best")
        for idx, key in enumerate(keys):
            btn = ttk.Button(
                seg,
                text=PRESET_DISPLAY_LABEL[key],
                style="Segment.TButton",
                command=lambda k=key: self._select_preset(k),
            )
            btn.pack(side=tk.LEFT, padx=(0 if idx == 0 else 4, 0))
            self._segment_buttons[key] = btn
        self._sync_segment_styles()
        self.preset_helper_var = tk.StringVar(
            value=PRESET_HELPER[self.settings.preset]
        )
        ttk.Label(parent, textvariable=self.preset_helper_var, style="Helper.TLabel").pack(
            anchor=tk.W, pady=(0, 12)
        )

    def _select_preset(self, key: PresetName) -> None:
        self.preset_var.set(key)
        self.settings.preset = key
        save_settings(self.settings)
        self.preset_helper_var.set(PRESET_HELPER[key])
        self._sync_segment_styles()

    def _sync_segment_styles(self) -> None:
        active = self.preset_var.get()
        for key, btn in self._segment_buttons.items():
            btn.configure(
                style="SegmentActive.TButton" if key == active else "Segment.TButton"
            )

    def _build_output_bar(self, parent: ttk.Frame) -> None:
        bar = ttk.Frame(parent)
        bar.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(bar, text="Save to").pack(side=tk.LEFT)
        path_frame = ttk.Frame(bar)
        path_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 8))
        full = str(self._output_dir())
        self._out_dir_full = full
        self.out_dir_var = tk.StringVar(value=_truncate_middle(full))
        self._out_dir_label = ttk.Label(
            path_frame, textvariable=self.out_dir_var, style="Muted.TLabel"
        )
        self._out_dir_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._bind_tooltip(self._out_dir_label, full)
        self.btn_change_out = ttk.Button(
            bar, text="Change…", command=self._choose_output_dir
        )
        self.btn_change_out.pack(side=tk.RIGHT, padx=(4, 0))
        self.btn_reset_out = ttk.Button(
            bar, text="Reset", style="Text.TButton", command=self._reset_output_dir
        )
        self.btn_reset_out.pack(side=tk.RIGHT)

    def _set_output_display(self, path: str) -> None:
        self._out_dir_full = path
        self.out_dir_var.set(_truncate_middle(path))
        self._bind_tooltip(self._out_dir_label, path)

    def _build_options(self, parent: ttk.Frame) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=tk.X, pady=(0, 14))
        self.skip_checks_var = tk.BooleanVar(value=False)
        skip_frame = ttk.Frame(row)
        skip_frame.pack(side=tk.LEFT)
        self.skip_checks_box = ttk.Checkbutton(
            skip_frame,
            text="Skip verification checks (faster)",
            variable=self.skip_checks_var,
            command=self._on_skip_checks_toggled,
        )
        self.skip_checks_box.pack(side=tk.LEFT)
        self._hint_btn(
            skip_frame,
            "Checks compare the optimised file with the original. "
            "With checks off, look over the PDF yourself before you use it.",
        )

        self.auto_opt_var = tk.BooleanVar(value=self.settings.auto_optimize_on_drop)
        auto_frame = ttk.Frame(row)
        auto_frame.pack(side=tk.LEFT, padx=(20, 0))
        self.auto_opt_box = ttk.Checkbutton(
            auto_frame,
            text="Auto-optimise on drop",
            variable=self.auto_opt_var,
            command=self._on_auto_opt_toggled,
        )
        self.auto_opt_box.pack(side=tk.LEFT)
        self._hint_btn(
            auto_frame,
            "When on, dropping a PDF starts optimisation straight away. "
            "Does not apply to Add PDF…",
        )

        self.drop_note_var = tk.StringVar(value="")
        self.drop_note = ttk.Label(parent, textvariable=self.drop_note_var, style="Muted.TLabel")
        self.drop_note.pack(anchor=tk.W, pady=(0, 6))

    def _build_prompt_panel(self, parent: ttk.Frame) -> None:
        self._prompt_panel = tk.Frame(
            parent, bg=C_AMBER_BG, highlightbackground=C_AMBER, highlightthickness=1
        )
        inner = tk.Frame(self._prompt_panel, bg=C_AMBER_BG)
        inner.pack(fill=tk.X, padx=12, pady=10)
        self._prompt_var = tk.StringVar(value="")
        tk.Label(
            inner,
            textvariable=self._prompt_var,
            bg=C_AMBER_BG,
            fg=C_TEXT,
            justify=tk.LEFT,
            anchor=tk.W,
            wraplength=640,
        ).pack(fill=tk.X)
        self._prompt_buttons_row = tk.Frame(inner, bg=C_AMBER_BG)
        self._prompt_buttons_row.pack(fill=tk.X, pady=(8, 0))

    def _hint_btn(self, parent: ttk.Frame, text: str) -> None:
        lbl = ttk.Label(parent, text=" (?)", style="Muted.TLabel", cursor="question_arrow")
        lbl.pack(side=tk.LEFT)
        self._bind_tooltip(lbl, text)

    def _bind_tooltip(self, widget: tk.Widget, text: str) -> None:
        tip: list[tk.Toplevel | None] = [None]

        def show(_e=None) -> None:
            if tip[0] is not None:
                return
            tw = tk.Toplevel(widget)
            tip[0] = tw
            tw.wm_overrideredirect(True)
            tw.configure(bg=C_TEXT)
            lbl = tk.Label(
                tw,
                text=text,
                bg=C_TEXT,
                fg="#ffffff",
                font=(FONT_FAMILY, 9),
                padx=8,
                pady=6,
                justify=tk.LEFT,
                wraplength=320,
            )
            lbl.pack()
            tw.update_idletasks()
            x = widget.winfo_rootx() + 8
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            tw.geometry(f"+{x}+{y}")

        def hide(_e=None) -> None:
            if tip[0] is not None:
                tip[0].destroy()
                tip[0] = None

        widget.bind("<Enter>", show, add="+")
        widget.bind("<Leave>", hide, add="+")

    def _build_card(self, parent: ttk.Frame) -> None:
        card = ttk.Frame(parent, style="Card.TFrame", padding=0)
        card.pack(fill=tk.BOTH, expand=True)
        self._card = card

        border = tk.Frame(card, bg=C_BORDER, highlightthickness=0)
        border.pack(fill=tk.BOTH, expand=True)

        inner = tk.Frame(border, bg=C_CARD, highlightthickness=0)
        inner.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        self._progress_canvas = tk.Canvas(
            inner, height=3, highlightthickness=0, bg=C_PROGRESS_TRACK, bd=0
        )
        self._progress_fill = self._progress_canvas.create_rectangle(
            0, 0, 0, 3, fill=C_ACCENT, outline=""
        )
        self._progress_visible = False

        header = ttk.Frame(inner, style="Card.TFrame", padding=(14, 10, 14, 8))
        header.pack(fill=tk.X)
        self.card_status_var = tk.StringVar(value="")
        ttk.Label(
            header,
            textvariable=self.card_status_var,
            style="CardMuted.TLabel",
        ).pack(side=tk.RIGHT)
        btn_row = ttk.Frame(header, style="Card.TFrame")
        btn_row.pack(side=tk.LEFT)
        self.btn_add_pdf = ttk.Button(btn_row, text="Add PDF…", command=self._open_files)
        self.btn_add_pdf.pack(side=tk.LEFT, padx=(0, 8))
        self.btn_optimise = ttk.Button(
            btn_row,
            text="Optimise",
            style="Primary.TButton",
            command=self._run_queue,
        )
        self.btn_optimise.pack(side=tk.LEFT, padx=(0, 8))
        self.btn_cancel = ttk.Button(
            btn_row, text="Cancel", command=self._cancel_run, state=tk.DISABLED
        )
        self.btn_cancel.pack(side=tk.LEFT)

        body = ttk.Frame(inner, style="Card.TFrame", padding=(14, 0, 14, 12))
        body.pack(fill=tk.BOTH, expand=True)

        self._empty_frame = ttk.Frame(body, style="Card.TFrame")
        self._empty_canvas = tk.Canvas(
            self._empty_frame,
            height=120,
            highlightthickness=0,
            bg=C_CARD,
            bd=0,
        )
        self._empty_canvas.pack(fill=tk.BOTH, expand=True)
        self._empty_text_id = self._empty_canvas.create_text(
            0,
            0,
            text="Drag a drawing PDF here, or Add PDF…",
            fill=C_MUTED,
            font=(FONT_FAMILY, 11),
            anchor=tk.CENTER,
        )
        self._empty_hint_id = self._empty_canvas.create_text(
            0,
            0,
            text="Saved as name-optimised.pdf in the folder above",
            fill=C_FOOTER_MUTED,
            font=(FONT_FAMILY, 9),
            anchor=tk.CENTER,
        )
        self._empty_canvas.bind("<Configure>", self._layout_empty_drop)
        self._empty_frame.pack(fill=tk.BOTH, expand=True)

        table_wrap = ttk.Frame(body, style="Card.TFrame")
        cols = ("status", "file", "orig", "opt", "saved", "time", "action")
        self.tree = ttk.Treeview(
            table_wrap,
            columns=cols,
            show="headings",
            selectmode=tk.BROWSE,
            height=6,
        )
        headings = [
            ("status", "Status", tk.W),
            ("file", "Drawing file", tk.W),
            ("orig", "Original", tk.E),
            ("opt", "Optimised", tk.E),
            ("saved", "Saved", tk.E),
            ("time", "Time", tk.E),
            ("action", "Action", tk.CENTER),
        ]
        for cid, title, anchor in headings:
            self.tree.heading(cid, text=title)
            stretch = cid == "file"
            width = 110 if cid == "status" else 90 if cid != "file" else 200
            self.tree.column(cid, anchor=anchor, width=width, stretch=stretch)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll = ttk.Scrollbar(table_wrap, orient=tk.VERTICAL, command=self.tree.yview)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.bind("<Double-1>", self._on_tree_double)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_click)
        self._table_wrap = table_wrap

        details_row = ttk.Frame(body, style="Card.TFrame")
        details_row.pack(fill=tk.X, pady=(4, 0))
        self.btn_clear_list = ttk.Button(
            details_row,
            text="Clear list",
            style="Text.TButton",
            command=self._clear_result_list,
            state=tk.DISABLED,
        )
        self.btn_clear_list.pack(side=tk.LEFT)
        self._details_link = tk.Label(
            details_row,
            text="Details",
            fg=C_ACCENT,
            bg=C_CARD,
            cursor="hand2",
            font=(FONT_FAMILY, 9),
        )
        self._details_link.pack(side=tk.RIGHT)
        self._details_link.bind("<Button-1>", lambda _e: self._show_log_dialog())

        # Hidden progress labels for tests and ETA logic.
        self.progress_var = tk.DoubleVar(value=0.0)
        prog_holder = ttk.Frame(self)
        self.progress_pct = ttk.Label(prog_holder, text="0%")
        self.progress_step = ttk.Label(prog_holder, text="")
        self.progress_eta = ttk.Label(prog_holder, text="")
        self.progress = ttk.Progressbar(
            prog_holder,
            orient=tk.HORIZONTAL,
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
        )

    def _layout_empty_drop(self, event: tk.Event) -> None:
        w = event.width
        h = event.height
        self._empty_canvas.delete("dash")
        pad = 12
        self._empty_canvas.create_rectangle(
            pad,
            pad,
            w - pad,
            h - pad,
            dash=(6, 4),
            outline=C_BORDER,
            tags="dash",
        )
        self._empty_canvas.coords(self._empty_text_id, w / 2, h / 2 - 10)
        self._empty_canvas.coords(self._empty_hint_id, w / 2, h / 2 + 14)
        self._empty_canvas.tag_lower("dash")

    def _refresh_card_mode(self) -> None:
        has_rows = bool(self.tree.get_children())
        if has_rows:
            self._empty_frame.pack_forget()
            self._table_wrap.pack(fill=tk.BOTH, expand=True)
        else:
            self._table_wrap.pack_forget()
            self._empty_frame.pack(fill=tk.BOTH, expand=True)
        self._refresh_clear_list_button()

    def _refresh_clear_list_button(self) -> None:
        has_rows = bool(self.tree.get_children())
        state = tk.NORMAL if has_rows and not self._busy else tk.DISABLED
        self.btn_clear_list.configure(state=state)

    def _refresh_busy_controls(self) -> None:
        state = tk.DISABLED if self._busy else tk.NORMAL
        self.btn_reset_tally.configure(state=state)
        self.skip_checks_box.configure(state=state)

    def _clear_result_list(self) -> None:
        if self._busy:
            return
        for iid in list(self.tree.get_children()):
            self.tree.delete(iid)
        self._row_meta.clear()
        self._queue.clear()
        self._active_row_iid = None
        self._refresh_card_mode()
        self._refresh_optimize_button()

    def _build_footer(self, parent: ttk.Frame) -> None:
        foot = ttk.Frame(parent)
        foot.pack(fill=tk.X, pady=(12, 0))
        self.tally_var = tk.StringVar()
        self._refresh_tally()
        ttk.Label(foot, textvariable=self.tally_var, style="FooterMuted.TLabel").pack(
            side=tk.LEFT
        )
        self.btn_reset_tally = ttk.Button(
            foot,
            text="Reset",
            style="Text.TButton",
            command=self._reset_tally,
        )
        self.btn_reset_tally.pack(side=tk.LEFT, padx=(4, 0))
        self.btn_open_folder = ttk.Button(
            foot, text="Open output folder", command=self._open_output_folder
        )
        self.btn_open_folder.pack(side=tk.LEFT, padx=(12, 0))
        self.btn_open_folder.pack_forget()
        link = tk.Label(
            foot,
            text="Made by SpecRunner",
            fg=C_ACCENT,
            bg=C_WINDOW,
            cursor="hand2",
            font=(FONT_FAMILY, 9),
        )
        link.pack(side=tk.RIGHT)
        link.bind("<Button-1>", self._open_specrunner)
        self.status = ttk.Label(foot, text="", style="FooterMuted.TLabel")

    def _refresh_optimize_button(self) -> None:
        state = tk.NORMAL if self._queue and not self._busy else tk.DISABLED
        self.btn_optimise.configure(state=state)

    def _update_open_folder_btn(self) -> None:
        out = self._output_dir()
        if out.is_dir():
            self.btn_open_folder.pack(side=tk.LEFT, padx=(12, 0))
        else:
            self.btn_open_folder.pack_forget()

    def _open_output_folder(self) -> None:
        folder = self._output_dir()
        if not folder.is_dir():
            return
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
        else:
            __import__("webbrowser").open(folder.as_uri())

    def _open_specrunner(self, _event=None) -> None:
        if sys.platform == "win32":
            os.startfile(ABOUT_URL)  # type: ignore[attr-defined]
        else:
            __import__("webbrowser").open(ABOUT_URL)

    def _show_licences(self) -> None:
        win = tk.Toplevel(self.winfo_toplevel())
        win.title("Licences and third-party notices")
        win.minsize(480, 400)
        win.configure(bg=C_WINDOW)
        frame = ttk.Frame(win, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        text = scrolledtext.ScrolledText(frame, wrap=tk.WORD, state=tk.NORMAL)
        text.pack(fill=tk.BOTH, expand=True)
        body = _notices_text().rstrip() + "\n\n" + PIKEPDF_SOURCE + "\n"
        if (_bundle_root() / "licenses").is_dir():
            body += "\nFull licence texts are in the licenses folder in this install.\n"
        text.insert("1.0", body)
        text.configure(state=tk.DISABLED)
        ttk.Button(frame, text="Close", command=win.destroy).pack(pady=8)

    def _show_about(self) -> None:
        messagebox.showinfo(
            "About Drawing PDF Optimiser",
            "Drawing PDF Optimiser\n"
            f"Version {__version__}\n\n"
            "Shrinks architectural drawing-set PDFs on your PC. "
            "Nothing is uploaded.\n\n"
            "Publisher: SpecRunner Limited\n"
            f"{ABOUT_URL}\n\n"
            "MIT licence. Use Licences for third-party notices.",
        )

    def _prompt_control_widgets(self) -> list:
        widgets = [
            self.btn_add_pdf,
            self.btn_optimise,
            self.skip_checks_box,
            self.auto_opt_box,
            self.btn_change_out,
            self.btn_reset_out,
            self.btn_reset_tally,
            self.btn_clear_list,
        ]
        widgets.extend(self._segment_buttons.values())
        return widgets

    def _begin_inline_prompt(
        self, message, choices, *, default, escape, on_answer
    ) -> bool:
        """Show the inline prompt panel. Only one prompt at a time."""
        if self._prompt_active:
            return False
        self._prompt_active = True
        self._prompt_on_answer = on_answer
        self._prompt_default = default
        self._prompt_escape = escape
        self._prompt_var.set(message)
        for child in self._prompt_buttons_row.winfo_children():
            child.destroy()
        self._prompt_buttons = {}
        for value, label in choices:
            btn = ttk.Button(
                self._prompt_buttons_row,
                text=label,
                command=lambda v=value: self._answer_inline_prompt(v),
            )
            btn.pack(side=tk.LEFT, padx=(0, 8))
            self._prompt_buttons[value] = btn
        root = self.winfo_toplevel()
        self._prompt_key_binds = [
            root.bind(
                "<Escape>",
                lambda _e: self._answer_inline_prompt(self._prompt_escape),
                add="+",
            ),
            root.bind(
                "<Return>",
                lambda _e: self._prompt_return_key(),
                add="+",
            ),
        ]
        self._prompt_saved_states = []
        for widget in self._prompt_control_widgets():
            try:
                self._prompt_saved_states.append((widget, str(widget.cget("state"))))
                widget.configure(state=tk.DISABLED)
            except tk.TclError:
                pass
        self._prompt_panel.pack(fill=tk.X, pady=(0, 10), before=self._card)
        default_btn = self._prompt_buttons.get(default)
        if default_btn is not None:
            default_btn.focus_set()
        return True

    def _hide_inline_prompt(self) -> None:
        root = None
        try:
            root = self.winfo_toplevel()
        except tk.TclError:
            pass
        if root is not None:
            for sequence, funcid in zip(
                ("<Escape>", "<Return>"), self._prompt_key_binds
            ):
                try:
                    root.unbind(sequence, funcid)
                except tk.TclError:
                    pass
        self._prompt_key_binds = []
        for widget, state in self._prompt_saved_states:
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        self._prompt_saved_states = []
        try:
            self._prompt_panel.pack_forget()
        except tk.TclError:
            pass
        self._prompt_on_answer = None
        self._prompt_default = None
        self._prompt_escape = None
        self._prompt_buttons = {}
        if getattr(self, "btn_optimise", None) is not None:
            self._refresh_optimize_button()
            self._refresh_clear_list_button()
            self._refresh_busy_controls()

    def _prompt_return_key(self) -> None:
        """Enter activates the focused prompt button, else the default choice."""
        try:
            focused = self.focus_get()
        except tk.TclError:
            focused = None
        if focused is not None:
            for btn in self._prompt_buttons.values():
                if str(focused) == str(btn):
                    btn.invoke()
                    return
        self._answer_inline_prompt(self._prompt_default)

    def _answer_inline_prompt(self, value) -> None:
        if not self._prompt_active:
            return
        self._prompt_active = False
        on_answer = self._prompt_on_answer
        self._hide_inline_prompt()
        if on_answer is not None:
            on_answer(value)

    def _dismiss_inline_prompt(self) -> None:
        """Hide the prompt without answering (cancel, close, worker gave up)."""
        if not self._prompt_active:
            return
        self._prompt_active = False
        self._hide_inline_prompt()

    def _schedule_dismiss_inline_prompt(self) -> None:
        root = self.winfo_toplevel()
        try:
            root.after(0, self._dismiss_inline_prompt)
        except (tk.TclError, RuntimeError):
            pass

    def _schedule_dismiss_prompt_owned_by(self, on_answer) -> None:
        """Dismiss the panel only if it still shows the prompt owned by on_answer."""

        def _dismiss_if_owner() -> None:
            if self._prompt_active and self._prompt_on_answer is on_answer:
                self._dismiss_inline_prompt()

        try:
            self.winfo_toplevel().after(0, _dismiss_if_owner)
        except (tk.TclError, RuntimeError):
            pass

    def _show_log_dialog(self) -> None:
        win = tk.Toplevel(self.winfo_toplevel())
        win.title("Run log")
        win.minsize(520, 320)
        win.configure(bg=C_WINDOW)
        frame = ttk.Frame(win, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        text = scrolledtext.ScrolledText(frame, wrap=tk.WORD, state=tk.NORMAL)
        text.pack(fill=tk.BOTH, expand=True)
        text.insert("1.0", prepare_log_for_export(self.log.get("1.0", tk.END)))
        text.configure(state=tk.DISABLED)
        row = ttk.Frame(frame)
        row.pack(fill=tk.X, pady=(8, 0))

        def copy_log() -> None:
            content = prepare_log_for_export(self.log.get("1.0", tk.END))
            win.clipboard_clear()
            win.clipboard_append(content)

        ttk.Button(row, text="Copy log", command=copy_log).pack(side=tk.LEFT)
        ttk.Button(row, text="Close", command=win.destroy).pack(side=tk.RIGHT)

    def _log_line(self, text: str) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text + "\n")
        content = self.log.get("1.0", "end-1c")
        excess = len(content) - LOG_WIDGET_MAX_CHARS
        if excess > 0:
            cut = content.find("\n", excess)
            delete_upto = excess if cut < 0 else cut + 1
            if delete_upto > 0:
                self.log.delete("1.0", f"1.0+{delete_upto}c")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _output_dir(self) -> Path:
        saved = self.settings.output_dir
        return Path(saved) if saved else default_output_dir()

    def _choose_output_dir(self) -> None:
        if self._busy or self._prompt_active:
            return
        start = self._output_dir()
        while not start.is_dir() and start.parent != start:
            start = start.parent
        chosen = filedialog.askdirectory(
            title="Choose where to save optimised PDFs",
            initialdir=str(start),
            mustexist=False,
        )
        if not chosen:
            return
        chosen = os.path.normpath(chosen)
        folder_error = validate_output_dir(chosen)
        if folder_error is not None:
            messagebox.showerror("Save folder", folder_error)
            return
        self.settings.output_dir = chosen
        self._set_output_display(chosen)
        cleanup_stale_temp_files(chosen)
        self._update_open_folder_btn()
        if not save_settings(self.settings):
            self._log_line("Could not remember this folder for next time.")

    def _reset_output_dir(self) -> None:
        if self._busy or self._prompt_active:
            return
        self.settings.output_dir = None
        self._set_output_display(str(default_output_dir()))
        cleanup_stale_temp_files(default_output_dir())
        self._update_open_folder_btn()
        if not save_settings(self.settings):
            self._log_line("Could not remember this folder for next time.")

    def _on_skip_checks_toggled(self) -> None:
        if not self.skip_checks_var.get():
            return
        if self._busy:
            self.skip_checks_var.set(False)
            return

        def on_answer(choice: str) -> None:
            if choice != "off":
                self.skip_checks_var.set(False)

        started = self._begin_inline_prompt(
            "Skip verification checks?\n\n"
            "Checks compare the new file with the original and look for "
            "problems. With checks off the file is saved without them, so "
            "look over the optimised PDF yourself before you use it. "
            "Checks stay off until you switch them back on.\n\n"
            "Switch checks off?",
            [("cancel", "Cancel"), ("off", "Switch checks off")],
            default="cancel",
            escape="cancel",
            on_answer=on_answer,
        )
        if not started:
            self.skip_checks_var.set(False)

    def _on_auto_opt_toggled(self) -> None:
        self.settings.auto_optimize_on_drop = bool(self.auto_opt_var.get())
        save_settings(self.settings)

    def _refresh_tally(self) -> None:
        self.tally_var.set(
            f"Measured savings from completed runs: {format_total_saved(self.settings.total_saved_bytes)}"
        )

    def _reset_tally(self) -> None:
        if self._busy:
            return

        def on_answer(choice: str) -> None:
            if choice != "reset":
                return
            self.settings.reset_tally()
            save_settings(self.settings)
            self._refresh_tally()

        self._begin_inline_prompt(
            "Reset total\n\nSet the total saved back to zero?",
            [("cancel", "Cancel"), ("reset", "Reset")],
            default="cancel",
            escape="cancel",
            on_answer=on_answer,
        )

    def enable_drop(self) -> bool:
        """Accept dropped PDFs on the window. Returns False if drop is unavailable."""
        if DND_FILES is None:
            return False
        try:
            widgets = [
                self.winfo_toplevel(),
                self,
                self._empty_canvas,
                self._card,
            ]
            for widget in widgets:
                widget.drop_target_register(DND_FILES)  # type: ignore[attr-defined]
                widget.dnd_bind("<<Drop>>", self._on_drop)  # type: ignore[attr-defined]
        except (AttributeError, tk.TclError):
            return False
        self._dnd_ready = True
        return True

    def _on_drop(self, event) -> str:
        try:
            dropped = list(self.tk.splitlist(event.data))
        except tk.TclError:
            dropped = []
        self.handle_dropped(dropped)
        return "copy"

    def handle_dropped(self, dropped: list[str]) -> None:
        """Take one dropped PDF; with several files, use the first readable PDF."""
        if self._prompt_active:
            self._log_line("Please answer the current prompt first.")
            return
        if self._busy:
            self._log_line("Please wait until the current file is finished.")
            return
        path, show_note = _first_valid_dropped_pdf(dropped)
        if path is None:
            if dropped:
                self._log_line("That is not a PDF file.")
            return
        self.drop_note_var.set(
            "One file at a time. Using the first PDF." if show_note else ""
        )
        self._set_chosen_pdf(path, from_drop=True)

    def _ask_name_clash(self, existing: Path) -> ClashChoice:
        """Ask on the Tk main thread what to do about a name already in use."""
        answer: queue.Queue[ClashChoice] = queue.Queue(maxsize=1)
        root = self.winfo_toplevel()

        def _put(choice: ClashChoice) -> None:
            if not answer.full():
                answer.put(choice)

        def _show() -> None:
            if self._cancel.is_set() or answer.full():
                _put(ClashChoice.CANCEL)
                return
            started = self._begin_inline_prompt(
                "File already exists\n\n"
                f"{existing.name} is already in the save folder. "
                "What would you like to do?",
                [
                    (ClashChoice.CANCEL, "Cancel"),
                    (ClashChoice.KEEP_BOTH, "Keep both"),
                    (ClashChoice.OVERWRITE, "Overwrite"),
                ],
                default=ClashChoice.KEEP_BOTH,
                escape=ClashChoice.CANCEL,
                on_answer=_put,
            )
            if not started:
                try:
                    root.after(100, _show)
                except tk.TclError:
                    pass

        root.after(0, _show)
        while True:
            if self._cancel.is_set():
                self._schedule_dismiss_prompt_owned_by(_put)
                return ClashChoice.CANCEL
            try:
                return answer.get(timeout=0.25)
            except queue.Empty:
                continue

    def _set_chosen_pdf(self, path: str, *, from_drop: bool = False) -> None:
        """Hold one PDF, replacing any file that was already chosen."""
        replaced = bool(self._queue)
        self._queue = [path]
        self._refresh_optimize_button()
        name = Path(path).name
        if replaced:
            self._log_line(f"Replaced waiting file with {name}.")
        else:
            self._log_line(f"Ready: {name}.")
        self._upsert_waiting_row(path)
        if from_drop and self.auto_opt_var.get():
            self._run_queue()

    def _open_files(self) -> None:
        if self._busy or self._prompt_active:
            return
        path = filedialog.askopenfilename(
            title="Choose a PDF drawing set",
            filetypes=[("PDF files", "*.pdf"), ("All files", "*.*")],
        )
        if path:
            self.drop_note_var.set("")
            self._set_chosen_pdf(path, from_drop=False)

    def add_pdf_paths(self, paths: list[str]) -> None:
        if self._busy:
            self._log_line("Please wait until the current file is finished.")
            return
        pdfs = [p for p in paths if str(p).lower().endswith(".pdf") and os.path.isfile(p)]
        if len(pdfs) != 1:
            self._log_line("Please choose one PDF at a time.")
            return
        self._set_chosen_pdf(pdfs[0], from_drop=False)

    def _cancel_run(self) -> None:
        self._cancel.set()

    def _ask_continue_locked(self, name: str) -> bool:
        """Show the encrypted-file prompt on the Tk main thread (worker calls this)."""
        global _PENDING_ENCRYPT_PROMPT
        answer: queue.Queue[_EncryptPromptChoice] = queue.Queue(maxsize=1)
        _PENDING_ENCRYPT_PROMPT = answer
        root = self.winfo_toplevel()

        def _put(choice: _EncryptPromptChoice) -> None:
            if not answer.full():
                answer.put(choice)

        def _show() -> None:
            if self._cancel.is_set() or answer.full():
                _put("skip")
                return
            started = self._begin_inline_prompt(
                "This file is encrypted\n\n"
                f"{name} is encrypted. The original will not be changed. "
                "Only continue if you own this file or have permission to make an "
                "optimised copy.",
                [("skip", "Skip"), ("continue", "Continue")],
                default="skip",
                escape="skip",
                on_answer=_put,
            )
            if not started:
                try:
                    root.after(100, _show)
                except tk.TclError:
                    pass

        root.after(0, _show)
        try:
            while True:
                if self._cancel.is_set():
                    self._schedule_dismiss_prompt_owned_by(_put)
                    return False
                try:
                    choice = answer.get(timeout=0.25)
                except queue.Empty:
                    continue
                if self._cancel.is_set():
                    return False
                return choice == "continue"
        finally:
            if _PENDING_ENCRYPT_PROMPT is answer:
                _PENDING_ENCRYPT_PROMPT = None

    def _show_progress_bar(self, show: bool) -> None:
        if show == self._progress_visible:
            return
        self._progress_visible = show
        if show:
            self._progress_canvas.pack(fill=tk.X)
        else:
            self._progress_canvas.pack_forget()

    def _set_card_progress(self, fraction: float) -> None:
        self._progress_canvas.update_idletasks()
        w = max(1, self._progress_canvas.winfo_width())
        fill_w = max(0, min(1.0, fraction)) * w
        self._progress_canvas.coords(self._progress_fill, 0, 0, fill_w, 3)

    def _reset_progress(self) -> None:
        self.progress_var.set(0.0)
        self.progress_pct.configure(text="0%")
        self.progress_step.configure(text="")
        self.progress_eta.configure(text="")
        self.card_status_var.set("")
        self._set_card_progress(0.0)
        self._show_progress_bar(True)
        self._eta.start()

    def _set_progress(self, fraction: float, step: str) -> None:
        pct = max(0.0, min(1.0, fraction)) * 100.0
        self.progress_var.set(pct)
        self.progress_pct.configure(text=f"{pct:.0f}%")
        self.progress_step.configure(text=step)
        self._set_card_progress(fraction)
        if fraction >= 1.0:
            self.progress_eta.configure(text="")
            self.card_status_var.set(f"{pct:.0f}% · Done")
        else:
            self._eta.update(fraction)
            eta = format_eta(self._eta.seconds_left())
            self.progress_eta.configure(text=eta)
            self.card_status_var.set(f"Optimising {pct:.0f}%")

    def _upsert_waiting_row(self, path: str) -> str:
        """Show or update the single Ready row for a PDF waiting to be optimised."""
        size_b = _input_file_size_bytes(path)
        orig = _fmt_size_mb(size_b) if size_b else ""
        display = _truncate_middle(Path(path).name, 40)
        waiting = find_waiting_row_iid(self._row_meta)
        if waiting is not None:
            meta = self._row_meta[waiting]
            meta.in_path = path
            meta.out_path = None
            meta.status = "Ready"
            meta.status_detail = ""
            meta.original_mb = orig
            meta.optimised_mb = ""
            meta.saved_pct = ""
            meta.time_s = ""
            meta.skipped_checks = False
            self._update_row(waiting)
            iid = waiting
        else:
            iid = self.tree.insert(
                "",
                0,
                values=("Ready", display, orig, "", "", "", "Open"),
            )
            self._row_meta[iid] = _HistoryRow(
                iid=iid,
                in_path=path,
                status="Ready",
                original_mb=orig,
            )
        self.tree.selection_set(iid)
        self.tree.see(iid)
        self._refresh_card_mode()
        return iid

    def _begin_optimise_row(self, path: str) -> str:
        """Start showing progress on the waiting row for this file, or insert a new row."""
        reuse = optimise_row_reuse_iid(self._row_meta, path)
        if reuse is not None:
            meta = self._row_meta[reuse]
            meta.status = "Optimising"
            meta.status_detail = ""
            self._update_row(reuse, status="Optimising 0%")
            iid = reuse
        else:
            iid = self._new_run_row(path)
        self._active_row_iid = iid
        self._refresh_card_mode()
        return iid

    def _new_run_row(self, path: str) -> str:
        name = Path(path).name
        display = _truncate_middle(name, 40)
        iid = self.tree.insert(
            "",
            0,
            values=("Optimising 0%", display, "", "", "", "", "Open"),
        )
        meta = _HistoryRow(iid=iid, in_path=path, status="Optimising")
        self._row_meta[iid] = meta
        self._active_row_iid = iid
        self._refresh_card_mode()
        return iid

    def _update_row(self, iid: str, **kwargs: object) -> None:
        meta = self._row_meta.get(iid)
        if meta is None:
            return
        for k, v in kwargs.items():
            setattr(meta, k, v)
        status = meta.status
        if meta.skipped_checks and status == "Done":
            status = "Checks skipped"
        values = (
            status,
            _truncate_middle(Path(meta.in_path).name, 40),
            meta.original_mb,
            meta.optimised_mb,
            meta.saved_pct,
            meta.time_s,
            "Open",
        )
        self.tree.item(iid, values=values)
        detail = meta.status_detail
        if detail:
            self._bind_tooltip(self.tree, detail)

    def _on_tree_double(self, event: tk.Event) -> None:
        self._open_row_output(event)

    def _on_tree_click(self, event: tk.Event) -> None:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        col = self.tree.identify_column(event.x)
        if col != "#7":
            return
        self._open_row_output(event)

    def _open_row_output(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        meta = self._row_meta.get(iid)
        if meta is None or not meta.out_path:
            return
        out = Path(meta.out_path)
        if not out.is_file():
            return
        if sys.platform == "win32":
            os.startfile(out)  # type: ignore[attr-defined]
        else:
            __import__("webbrowser").open(out.as_uri())

    def _run_queue(self) -> None:
        if self._busy:
            return
        if not self._queue:
            messagebox.showinfo(
                "Drawing PDF Optimiser",
                "Open a PDF file first.",
            )
            return
        self._busy = True
        self._cancel.clear()
        self.btn_cancel.configure(state=tk.NORMAL)
        self.btn_optimise.configure(state=tk.DISABLED)
        self._refresh_clear_list_button()
        self._refresh_busy_controls()
        preset = self.preset_var.get()
        skip_checks = bool(self.skip_checks_var.get())
        out_dir = self._output_dir()
        paths = list(self._queue)
        self._queue.clear()
        self._refresh_optimize_button()
        root = self.winfo_toplevel()

        def worker() -> None:
            total = len(paths)
            for idx, path in enumerate(paths, start=1):
                if self._cancel.is_set():
                    root.after(
                        0,
                        lambda: self._log_line(
                            "Cancelled. The original was not changed, and no output file was written."
                        ),
                    )
                    break
                batch = f"File {idx} of {total}"
                row_iid_queue: queue.Queue[str] = queue.Queue(maxsize=1)

                def start_row(p=path) -> None:
                    iid = self._begin_optimise_row(p)
                    row_iid_queue.put(iid)
                    self._reset_progress()

                root.after(0, start_row)

                try:
                    row_iid = row_iid_queue.get(timeout=30)
                except queue.Empty:
                    row_iid = ""

                def _on_progress(frac: float, step: str, *, batch_label: str = batch) -> None:
                    def ui(f=frac, s=step, rid=row_iid) -> None:
                        self._set_progress(f, f"{batch_label}: {s}")
                        if rid:
                            pct = max(0.0, min(1.0, f)) * 100.0
                            self._update_row(rid, status=f"Optimising {pct:.0f}%")

                    root.after(0, ui)

                try:
                    folder_error = validate_output_dir(out_dir)
                    if folder_error is not None:
                        raise _SaveFolderError(folder_error)
                    picked = resolve_output(path, out_dir, self._ask_name_clash)
                    if picked is None:
                        root.after(
                            0,
                            lambda p=path, rid=row_iid: (
                                self._log_line(
                                    f"{Path(p).name}: skipped. Nothing was saved and "
                                    "the original was not changed."
                                ),
                                self.tree.delete(rid) if rid else None,
                                self._row_meta.pop(rid, None) if rid else None,
                                self._refresh_card_mode(),
                            ),
                        )
                        continue
                    out_path, overwrite = picked
                    result = optimise(
                        path,
                        str(out_path),
                        preset=preset,
                        verify=not skip_checks,
                        progress=_on_progress,
                        cancel=self._cancel.is_set,
                        continue_on_locked=self._ask_continue_locked,
                        overwrite=overwrite,
                    )
                except Exception as exc:
                    if not isinstance(exc, _SaveFolderError):
                        log_failure(
                            "starting the run",
                            exc,
                            file_name=Path(path).name,
                            preset=str(preset),
                        )
                    result = OptimiseResult(
                        success=False,
                        kept_original=True,
                        in_path=path,
                        out_path=None,
                        preset=preset,  # type: ignore[arg-type]
                        bytes_in=0,
                        bytes_out=None,
                        percent_saved=None,
                        seconds=0,
                        message=(
                            str(exc)
                            if isinstance(exc, _SaveFolderError)
                            else user_message(exc)
                        ),
                        verify_ok=False,
                        failure_step=getattr(exc, "dpo_step", None),
                        fallback_pages=[],
                        details={},
                    )
                root.after(
                    0,
                    lambda r=result, b=batch, sk=skip_checks, rid=row_iid: self._finish_file_result(
                        r, b, sk, rid
                    ),
                )
            root.after(0, self._finish_busy)

        threading.Thread(target=worker, daemon=True).start()

    def _finish_file_result(
        self,
        r: OptimiseResult,
        batch_label: str,
        skipped_checks: bool = False,
        row_iid: str | None = None,
    ) -> None:
        if r.details.get("cancelled"):
            self.progress_step.configure(text=f"{batch_label}: Cancelled")
            self.progress_eta.configure(text="")
            self.card_status_var.set("Cancelled")
            if row_iid and row_iid in self.tree.get_children():
                self.tree.delete(row_iid)
                self._row_meta.pop(row_iid, None)
                self._refresh_card_mode()
        else:
            self._set_progress(1.0, "Done")
        if (
            r.success
            and r.bytes_out is not None
            and r.bytes_in
            and r.bytes_out < r.bytes_in
        ):
            self.settings.add_saved(r.bytes_in, r.bytes_out)
            save_settings(self.settings)
            self._refresh_tally()
        self._show_result(r, skipped_checks, row_iid)
        self._show_progress_bar(False)
        self._update_open_folder_btn()

    def _finish_busy(self) -> None:
        self._busy = False
        self.btn_cancel.configure(state=tk.DISABLED)
        self._refresh_optimize_button()
        self._refresh_clear_list_button()
        self._refresh_busy_controls()
        self.card_status_var.set("")
        self._active_row_iid = None

    def _show_result(
        self,
        r: OptimiseResult,
        skipped_checks: bool = False,
        row_iid: str | None = None,
    ) -> None:
        name = Path(r.in_path).name
        if r.details.get("cancelled"):
            self._log_line(
                f"{name}: cancelled. The original was not changed, "
                "and no output file was written."
            )
            return
        fallback_line = (
            "  Left as original on pages: " + ", ".join(str(p) for p in r.fallback_pages)
        )
        fail_line = (
            "  These pages did not match the original closely enough: "
            + ", ".join(str(p) for p in r.fallback_pages)
        )
        reason = kept_original_reason(message=r.message, failure_step=r.failure_step)
        reason_lines = result_fallback_reason_lines(r) if r.fallback_pages else []
        reason_summary = result_fallback_reason_summary(r) if r.fallback_pages else ""

        if r.success and r.bytes_out is not None and r.percent_saved is not None:
            self._log_line(
                f"{name}: {_fmt_size_log(r.bytes_in)} -> {_fmt_size_log(r.bytes_out)} "
                f"({r.percent_saved:.1f}% saved) in {r.seconds:.1f} s"
            )
            self._log_line(f"  Saved to {redact_path(str(r.out_path))}")
            if skipped_checks:
                self._log_line(SKIP_CHECKS_REMINDER)
            skip_line = linework_skip_user_line(r.details.get("cadcomp") or {})
            if skip_line:
                self._log_line(f"  {skip_line}")
            if r.fallback_pages:
                self._log_line(fallback_line)
                for reason_line in reason_lines:
                    self._log_line(reason_line)
            if row_iid:
                saved_badge = f"{r.percent_saved:.0f}%"
                detail_parts = []
                if skipped_checks:
                    detail_parts.append(SKIP_CHECKS_REMINDER.strip())
                if reason_summary:
                    detail_parts.append(
                        f"Left as original on pages: {reason_summary}."
                    )
                self._update_row(
                    row_iid,
                    status="Done",
                    out_path=str(r.out_path) if r.out_path else None,
                    original_mb=_fmt_size_mb(r.bytes_in),
                    optimised_mb=_fmt_size_mb(r.bytes_out),
                    saved_pct=saved_badge,
                    time_s=f"{r.seconds:.1f} s",
                    skipped_checks=skipped_checks,
                    status_detail=" ".join(detail_parts),
                )
        else:
            self._log_line(format_kept_original_result(name, r))
            if r.fallback_pages:
                self._log_line(fail_line)
                for reason_line in reason_lines:
                    self._log_line(reason_line)
            if row_iid:
                fail_detail = reason
                if reason_summary and reason_summary not in fail_detail:
                    fail_detail = f"{fail_detail} Left as original on pages: {reason_summary}."
                self._update_row(
                    row_iid,
                    status=KEPT_ORIGINAL_STATUS_LABEL,
                    original_mb=_fmt_size_mb(r.bytes_in) if r.bytes_in else "",
                    time_s=f"{r.seconds:.1f} s" if r.seconds else "",
                    status_detail=fail_detail,
                    skipped_checks=False,
                )


def _shutdown_pools() -> None:
    """Terminate worker pools; runs off the GUI thread (see _on_app_exit)."""
    try:
        terminate_active_cadcomp_pool()
    except Exception:
        pass
    try:
        terminate_active_frozen_worker()
    except Exception:
        pass
    try:
        terminate_active_visual_helpers()
    except Exception:
        pass


_POOL_SHUTDOWN_THREAD: threading.Thread | None = None
# Atexit budget, worst case per stage: terminate join, then the shared
# SIGKILL join across all pool workers, then a final join of the shutdown
# thread. Total bounded wait at exit is the sum (3 + 2 + 2 = 7 s), never
# the much longer worst case of unbounded termination alone.
_POOL_SHUTDOWN_JOIN_TIMEOUT_S = 3.0
_POOL_SHUTDOWN_KILL_TIMEOUT_S = 2.0
_POOL_SHUTDOWN_KILL_JOIN_TIMEOUT_S = 2.0


def _start_pool_shutdown() -> threading.Thread:
    global _POOL_SHUTDOWN_THREAD
    thread = _POOL_SHUTDOWN_THREAD
    if thread is not None and thread.is_alive():
        return thread
    thread = threading.Thread(
        target=_shutdown_pools, name="dpo-pool-shutdown", daemon=True
    )
    _POOL_SHUTDOWN_THREAD = thread
    thread.start()
    return thread


def _begin_app_exit() -> None:
    if _MAIN_UI is not None:
        _MAIN_UI._cancel.set()
        dismiss = getattr(_MAIN_UI, "_dismiss_inline_prompt", None)
        if callable(dismiss):
            try:
                dismiss()
            except Exception:
                pass
    _resolve_pending_encrypt_prompt(skip=True)


def _on_app_exit() -> None:
    _begin_app_exit()
    # Pool termination can block for many seconds while stuck workers are
    # killed, so it must not run on the GUI thread: the window would
    # freeze on close (and on cancel paths that reach exit). The cancel
    # flag above already stops the worker at its next poll; the bounded
    # termination itself finishes on the background thread. The atexit
    # handler below joins that thread briefly at final teardown.
    _start_pool_shutdown()


def _kill_active_pools() -> None:
    """SIGKILL pool workers that ignored the terminate request.

    Both pool families share the same kill budget constant, so the kill
    stage waits at most _POOL_SHUTDOWN_KILL_TIMEOUT_S in total per family
    (each family's worker joins share that one deadline).
    """
    try:
        kill_active_cadcomp_pool(timeout_s=_POOL_SHUTDOWN_KILL_TIMEOUT_S)
    except Exception:
        pass
    try:
        kill_active_worker_processes(timeout_s=_POOL_SHUTDOWN_KILL_TIMEOUT_S)
    except Exception:
        pass


def _on_app_exit_at_exit() -> None:
    """Atexit handler: start pool shutdown if needed, then join it briefly.

    The join is bounded so a stuck termination cannot hang interpreter
    exit, but normal termination (cadcomp pool, frozen worker, check
    pool) completes before the process exits instead of being abandoned
    when the daemon thread is cut off. If termination is still stuck
    after the bounded wait, escalate to SIGKILL and join briefly again,
    so a worker ignoring SIGTERM cannot outlive the interpreter. The
    stages share one consistent budget (terminate join, shared kill
    join, final thread join; see the _POOL_SHUTDOWN_* constants), so
    the atexit wait always finishes within that total even though
    unbounded termination alone could take far longer.
    """
    _begin_app_exit()
    thread = _start_pool_shutdown()
    if thread is not threading.current_thread():
        thread.join(timeout=_POOL_SHUTDOWN_JOIN_TIMEOUT_S)
        if thread.is_alive():
            _kill_active_pools()
            thread.join(timeout=_POOL_SHUTDOWN_KILL_JOIN_TIMEOUT_S)


def _make_root() -> tk.Tk:
    """A Tk window that can take dropped files, or a plain one if that is not possible."""
    if TkinterDnD is not None:
        try:
            return TkinterDnD.Tk()
        except Exception:
            pass
    return tk.Tk()


def main() -> None:
    global _MAIN_UI
    root = _make_root()
    root.title("Drawing PDF Optimiser")
    root.minsize(640, 520)
    root.configure(bg=C_WINDOW)
    _apply_theme(root)
    _MAIN_UI = OptimiserFrame(root)
    _MAIN_UI.pack(fill=tk.BOTH, expand=True)
    _MAIN_UI.enable_drop()

    def _close_window() -> None:
        _on_app_exit()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _close_window)
    atexit.register(_on_app_exit_at_exit)
    root.mainloop()


if __name__ == "__main__":
    import multiprocessing as mp

    mp.freeze_support()
    from .visual_verify import run_frozen_isolated_worker_if_requested

    run_frozen_isolated_worker_if_requested()
    if getattr(sys, "frozen", False) and mp.parent_process() is None:
        mp.set_executable(sys.executable)
    if mp.parent_process() is None:
        main()