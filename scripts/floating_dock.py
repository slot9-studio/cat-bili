#!/usr/bin/env python3
"""Cat Bili Floating Dock — crisp High-DPI always-on-top desktop companion panel.

Zero extra Python dependencies (pure tkinter + Windows Per-Monitor DPI awareness).
Clicks write tasks to `$CAT_BILI_HOME/dock/queue.json`; typing any message in
Antigravity (or any MCP host supporting PreInvocation hooks) triggers
`scripts/hook_queue.py` to dispatch them, and Agent results written via
`bili_dock_report` appear live in the Results tab.
"""
from __future__ import annotations

import ctypes
import io
import math
import os
import re
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth
import dock_store
import vision

# Enable sharp Per-Monitor DPI Awareness on Windows BEFORE creating Tk root
def _enable_windows_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _apply_windows_rounded_corners(root: tk.Tk) -> None:
    """Apply native Windows 11 DWM rounded corners + dark frame when available."""
    if os.name != "nt":
        return
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        pref = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


# Sleek refined twilight-indigo palette (rich depth, never flat dead black)
BG = "#141626"
SURFACE = "#1C1F34"
SURFACE_HOVER = "#262A45"
SURFACE_ALT = "#232740"
INPUT_BG = "#121423"
BORDER = "#33385A"
BORDER_GLOW = "#6D5CAE"
ACCENT = "#A78BFA"
ACCENT_HOVER = "#B79CFF"
ACCENT_DARK = "#120E24"
MINT = "#5EEAD4"
WARN = "#FBBF24"
DANGER = "#FB7185"
FG = "#F4F2FF"
FG_SOFT = "#DDD8F2"
MUTED = "#9490B5"

FONT_FAMILY = "Microsoft YaHei UI" if os.name == "nt" else ("PingFang SC" if sys.platform == "darwin" else "Noto Sans CJK SC")

_PRESET_META: dict[str, tuple[str, str]] = {
    "discover": ("✦", "默 10 条 · 48h 时效"),
    "digest": ("⚡", "一键情报 + Markdown 笔记"),
    "keyframes": ("▤", "跳静态废帧 · 抓 PPT/代码"),
    "fav_audit": ("◈", "失效检测 + 快照查新"),
    "up_report": ("▲", "均播 / 节奏 / 爆款 Top5"),
    "series_search": ("◎", "多 P 课程跨集搜词"),
}

_BILI_URL_RE = re.compile(r"bilibili\.com/video/(?:BV1|av)|b23\.tv/", re.IGNORECASE)


def _open_local_path(path_str: str) -> None:
    p = Path(path_str)
    if not p.exists():
        messagebox.showwarning("文件不存在", f"找不到文件：\n{p}")
        return
    try:
        if os.name == "nt":
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
    except Exception as exc:
        messagebox.showerror("打开失败", str(exc))


def _lerp_hex(c1: str, c2: str, t: float) -> str:
    t = max(0.0, min(1.0, float(t)))
    r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
    r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
    r = int(round(r1 + (r2 - r1) * t))
    g = int(round(g1 + (g2 - g1) * t))
    b = int(round(b1 + (b2 - b1) * t))
    return f"#{r:02x}{g:02x}{b:02x}"


def _bind_hover(widget: tk.Widget, normal_bg: str, hover_bg: str, children: list[tk.Widget] | None = None) -> None:
    targets = [widget] + list(children or [])

    def on_enter(_e: tk.Event) -> None:
        for w in targets:
            try:
                w.configure(bg=hover_bg)
            except Exception:
                pass

    def on_leave(_e: tk.Event) -> None:
        for w in targets:
            try:
                w.configure(bg=normal_bg)
            except Exception:
                pass

    for w in targets:
        w.bind("<Enter>", on_enter, add="+")
        w.bind("<Leave>", on_leave, add="+")


class CatBiliFloatingDock:
    def __init__(self, root: tk.Tk, *, start_collapsed: bool = False) -> None:
        self.root = root
        self.home = auth.cat_bili_home()
        self.topmost = True
        self.collapsed = False
        self.active_tab = "actions"
        self._drag_x = 0
        self._drag_y = 0
        self._last_sig: tuple[float, float, float, float, float, int] = (0.0, 0.0, 0.0, 0.0, 0.0, 0)
        self._collapsed_reports: dict[str, bool] = {}
        self._breath_on = True
        self._breath_sec = 0.0
        self._tri_header_edges: list[tuple[int, float]] = []
        self._tri_bg_edges: list[tuple[int, float]] = []
        self._tri_bg_size: tuple[int, int] = (0, 0)
        self._radar_photos: list[object] = []

        # Compute crisp DPI scale factor
        dpi = self.root.winfo_fpixels("1i")
        self.scale = max(1.0, min(2.25, dpi / 96.0))
        self.win_w = int(round(440 * self.scale))
        self.win_h = int(round(690 * self.scale))
        self.wrap_w = int(round(372 * self.scale))
        self._expanded_geom = f"{self.win_w}x{self.win_h}"

        self.root.title("Cat Bili 悬浮窗")
        self.root.configure(bg=BG)
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 1.0)
        except Exception:
            pass

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(20, sw - self.win_w - int(28 * self.scale))
        y = max(36, (sh - self.win_h) // 2)
        self.root.geometry(f"{self.win_w}x{self.win_h}+{x}+{y}")

        self._build_styles()
        self._build_shell()
        _apply_windows_rounded_corners(self.root)
        self._refresh_all(force=True)
        if start_collapsed:
            self._toggle_collapse()
        self._schedule_poll()
        self._tick_breath()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self.scale)))

    def _build_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Cat.Vertical.TScrollbar",
            background=SURFACE_ALT,
            troughcolor=BG,
            bordercolor=BG,
            lightcolor=SURFACE_ALT,
            darkcolor=SURFACE_ALT,
            arrowcolor=MUTED,
            width=self._s(9),
        )

    def _build_shell(self) -> None:
        self.outer = tk.Frame(self.root, bg=BORDER_GLOW, padx=1, pady=1)
        self.outer.pack(fill="both", expand=True)

        self.main = tk.Frame(self.outer, bg=BG)
        self.main.pack(fill="both", expand=True)

        # ---- Compact Floating Capsule ----
        self.capsule = tk.Frame(self.main, bg=SURFACE, padx=self._s(12), pady=self._s(8))
        self.cap_dot = tk.Label(self.capsule, text="●", bg=SURFACE, fg=MINT, font=(FONT_FAMILY, 9, "bold"), cursor="fleur")
        self.cap_dot.pack(side="left", padx=(0, self._s(6)))
        self.cap_title = tk.Label(self.capsule, text="Cat Bili", bg=SURFACE, fg=FG, font=(FONT_FAMILY, 10, "bold"), cursor="fleur")
        self.cap_title.pack(side="left")
        self.cap_badge = tk.Label(
            self.capsule,
            text="0 待办",
            bg=SURFACE_ALT,
            fg=MINT,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(7),
            pady=self._s(2),
        )
        self.cap_badge.pack(side="left", padx=(self._s(8), self._s(6)))
        self.cap_expand = tk.Button(
            self.capsule,
            text="展开",
            command=self._toggle_collapse,
            bg=ACCENT,
            fg=ACCENT_DARK,
            activebackground=ACCENT_HOVER,
            activeforeground=ACCENT_DARK,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(10),
            pady=self._s(3),
            cursor="hand2",
        )
        self.cap_expand.pack(side="right")
        for w in (self.capsule, self.cap_dot, self.cap_title, self.cap_badge):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)
            w.bind("<Double-Button-1>", lambda _e: self._toggle_collapse())

        # ---- Expanded Body ----
        self.body = tk.Frame(self.main, bg=BG)
        self.body.pack(fill="both", expand=True)

        # MMW-style Equilateral Triangle Lattice + Top-Left->Bottom-Right Cyan Neon Wave Canopy
        self.tri_header_cv = tk.Canvas(self.body, height=self._s(26), bg="#101423", highlightthickness=0, bd=0, cursor="fleur")
        self.tri_header_cv.pack(fill="x")
        self.tri_header_cv.bind("<Configure>", lambda _e: self._rebuild_header_triangles())
        self.tri_header_cv.bind("<ButtonPress-1>", self._start_drag)
        self.tri_header_cv.bind("<B1-Motion>", self._on_drag)

        # Header (draggable)
        self.header = tk.Frame(self.body, bg=SURFACE, padx=self._s(14), pady=self._s(11))
        self.header.pack(fill="x")

        title_box = tk.Frame(self.header, bg=SURFACE)
        title_box.pack(side="left", fill="x", expand=True)

        brand_row = tk.Frame(title_box, bg=SURFACE)
        brand_row.pack(anchor="w")
        badge = tk.Label(
            brand_row,
            text="CAT BILI",
            bg=ACCENT,
            fg=ACCENT_DARK,
            font=(FONT_FAMILY, 7, "bold"),
            padx=self._s(6),
            pady=self._s(1),
            cursor="fleur",
        )
        badge.pack(side="left", padx=(0, self._s(7)))
        self.title_lbl = tk.Label(
            brand_row,
            text="B站悬浮控制台",
            bg=SURFACE,
            fg=FG,
            font=(FONT_FAMILY, 10, "bold"),
            cursor="fleur",
        )
        self.title_lbl.pack(side="left")

        self.status_lbl = tk.Label(
            title_box,
            text="● 队列就绪 · 点按钮后聊天框打字即触发",
            bg=SURFACE,
            fg=MUTED,
            font=(FONT_FAMILY, 8),
        )
        self.status_lbl.pack(anchor="w", pady=(self._s(3), 0))

        ctrl_box = tk.Frame(self.header, bg=SURFACE)
        ctrl_box.pack(side="right")

        self.breath_btn = tk.Button(
            ctrl_box,
            text="呼吸",
            command=self._toggle_breath,
            bg=SURFACE_ALT,
            fg=ACCENT,
            activebackground=SURFACE_HOVER,
            activeforeground=ACCENT,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(7),
            pady=self._s(4),
            cursor="hand2",
        )
        self.breath_btn.pack(side="left", padx=self._s(2))

        self.pin_btn = tk.Button(
            ctrl_box,
            text="置顶",
            command=self._toggle_topmost,
            bg=SURFACE_ALT,
            fg=MINT,
            activebackground=SURFACE_HOVER,
            activeforeground=MINT,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(8),
            pady=self._s(4),
            cursor="hand2",
        )
        self.pin_btn.pack(side="left", padx=self._s(2))

        self.min_btn = tk.Button(
            ctrl_box,
            text="—",
            command=self._toggle_collapse,
            bg=SURFACE_ALT,
            fg=FG_SOFT,
            activebackground=SURFACE_HOVER,
            activeforeground=FG,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(8),
            pady=self._s(4),
            cursor="hand2",
        )
        self.min_btn.pack(side="left", padx=self._s(2))

        self.close_btn = tk.Button(
            ctrl_box,
            text="✕",
            command=self.root.destroy,
            bg=SURFACE_ALT,
            fg=DANGER,
            activebackground="#3B1D2E",
            activeforeground=DANGER,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(8),
            pady=self._s(4),
            cursor="hand2",
        )
        self.close_btn.pack(side="left", padx=(self._s(2), 0))

        for w in (self.header, title_box, brand_row, badge, self.title_lbl, self.status_lbl):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._on_drag)

        # Target input bar
        target_frame = tk.Frame(self.body, bg=BG, padx=self._s(14), pady=self._s(10))
        target_frame.pack(fill="x")

        row = tk.Frame(target_frame, bg=BG)
        row.pack(fill="x")
        entry_wrap = tk.Frame(row, bg=BORDER, padx=1, pady=1)
        entry_wrap.pack(side="left", fill="x", expand=True, padx=(0, self._s(8)))

        self.target_var = tk.StringVar()
        self.target_entry = tk.Entry(
            entry_wrap,
            textvariable=self.target_var,
            bg=INPUT_BG,
            fg=FG,
            insertbackground=MINT,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 9),
        )
        self.target_entry.pack(fill="x", padx=self._s(8), pady=self._s(6))

        clip_btn = tk.Button(
            row,
            text="读剪贴板",
            command=self._read_clipboard,
            bg=SURFACE_ALT,
            fg=MINT,
            activebackground=SURFACE_HOVER,
            activeforeground=MINT,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(10),
            pady=self._s(6),
            cursor="hand2",
        )
        clip_btn.pack(side="left")
        _bind_hover(clip_btn, SURFACE_ALT, SURFACE_HOVER)

        target_hint = tk.Label(
            target_frame,
            text="贴入 BV 号 / b23.tv 短链 / UP 主链接 / 收藏夹别名（可选）",
            bg=BG,
            fg=MUTED,
            font=(FONT_FAMILY, 7),
        )
        target_hint.pack(anchor="w", pady=(self._s(4), 0))

        # Tabs bar (sleek compact segmented bar)
        tabs_bar = tk.Frame(self.body, bg=SURFACE, padx=self._s(4), pady=self._s(3))
        tabs_bar.pack(fill="x", padx=self._s(14), pady=(0, self._s(6)))
        self.tab_btns: dict[str, tk.Button] = {}
        for key, label in (("actions", "派活"), ("results", "反馈"), ("notes", "笔记"), ("config", "偏好")):
            btn = tk.Button(
                tabs_bar,
                text=label,
                command=lambda k=key: self._switch_tab(k),
                bg=SURFACE,
                fg=MUTED,
                activebackground=SURFACE_HOVER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                font=(FONT_FAMILY, 8, "bold"),
                padx=self._s(6),
                pady=self._s(6),
                cursor="hand2",
            )
            btn.pack(side="left", fill="x", expand=True, padx=self._s(2))
            self.tab_btns[key] = btn

        # Scrollable content area
        wrap = tk.Frame(self.body, bg=BG)
        wrap.pack(fill="both", expand=True, padx=self._s(14), pady=(0, self._s(6)))

        self.canvas = tk.Canvas(wrap, bg=BG, highlightthickness=0, bd=0)
        self.scrollbar = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview, style="Cat.Vertical.TScrollbar")
        self.content = tk.Frame(self.canvas, bg=BG)
        self.content.bind(
            "<Configure>",
            lambda _e: self.canvas.configure(
                scrollregion=(0, 0, max(1, self.content.winfo_reqwidth()), max(1, self.content.winfo_reqheight()))
            ),
        )
        self.win_id = self.canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y", padx=(self._s(4), 0))
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

        # Clean bottom toast bar
        tk.Frame(self.body, bg=BORDER, height=1).pack(fill="x")
        self.toast_lbl = tk.Label(
            self.body,
            text="就绪 · 已与 Antigravity 控制台实时同步",
            bg=SURFACE,
            fg=MUTED,
            anchor="w",
            padx=self._s(14),
            pady=self._s(7),
            font=(FONT_FAMILY, 8),
        )
        self.toast_lbl.pack(fill="x")

        self._style_tabs()

    def _on_mousewheel(self, event: tk.Event) -> None:
        if self.collapsed:
            return
        delta = -1 * (event.delta // 120) if event.delta else 0
        if delta:
            self.canvas.yview_scroll(delta, "units")

    def _start_drag(self, event: tk.Event) -> None:
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()

    def _on_drag(self, event: tk.Event) -> None:
        nx = event.x_root - self._drag_x
        ny = event.y_root - self._drag_y
        self.root.geometry(f"+{nx}+{ny}")

    def _toggle_topmost(self) -> None:
        self.topmost = not self.topmost
        self.root.attributes("-topmost", self.topmost)
        self.pin_btn.configure(fg=MINT if self.topmost else MUTED)
        self._toast("已开启窗口置顶" if self.topmost else "已取消窗口置顶", MINT if self.topmost else MUTED)

    def _toggle_breath(self) -> None:
        self._breath_on = not self._breath_on
        self.breath_btn.configure(fg=MINT if self._breath_on else MUTED)
        if not self._breath_on:
            self._paint_triangle_wave(0.45, static_dim=True)
        self._toast("已开启正三角形呼吸灯" if self._breath_on else "已暂停正三角形呼吸灯", MINT if self._breath_on else MUTED)

    def _build_tri_lattice(self, cv: tk.Canvas, w: int, h: int, side: float, tag: str) -> list[tuple[int, float]]:
        cv.delete(tag)
        if w < 10 or h < 10:
            return []
        tri_h = side * 0.8660254
        rows = int(math.ceil(h / tri_h)) + 2
        cols = int(math.ceil(w / side)) + 3
        diag_span = max(1.0, float(w + h))
        edges: list[tuple[int, float]] = []
        base_col = "#162630"

        def add_e(x1: float, y1: float, x2: float, y2: float) -> None:
            diag = ((x1 + x2) * 0.5 + (y1 + y2) * 0.5) / diag_span
            lid = cv.create_line(x1, y1, x2, y2, fill=base_col, width=max(1.0, 1.15 * self.scale), tags=(tag,))
            edges.append((lid, diag))

        for r in range(-1, rows + 1):
            y = r * tri_h
            x_off = (side * 0.5) if (r & 1) else 0.0
            for c in range(-1, cols + 1):
                x = c * side + x_off
                add_e(x, y, x + side, y)
                add_e(x, y, x + side * 0.5, y + tri_h)
                add_e(x, y, x - side * 0.5, y + tri_h)
        cv.tag_lower(tag)
        return edges

    def _rebuild_header_triangles(self) -> None:
        w = self.tri_header_cv.winfo_width()
        h = self.tri_header_cv.winfo_height()
        self._tri_header_edges = self._build_tri_lattice(self.tri_header_cv, w, h, float(self._s(26)), "tri_hdr")

    def _on_canvas_resize(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self.win_id, width=event.width)
        size = (int(event.width), int(event.height))
        if abs(size[0] - self._tri_bg_size[0]) >= 6 or abs(size[1] - self._tri_bg_size[1]) >= 6:
            self._tri_bg_size = size
            self._tri_bg_edges = self._build_tri_lattice(self.canvas, size[0], max(size[1], self._s(520)), float(self._s(52)), "tri_bg")

    def _paint_triangle_wave(self, sec: float, *, static_dim: bool = False) -> None:
        # Exact MMW AmbientNeonGlowView wave formula: top-left(-0.22) -> bottom-right(1.30), ~4.4s cycle
        wave_pos = ((sec * 0.34) % 1.52) - 0.22
        inv_2sigma2 = 1.0 / (2.0 * 0.145 * 0.145)
        base_col = "#172731"
        cyan_col = "#5EEAD4"
        peak_col = "#D8FFF8"
        try:
            rim_wave = (math.sin(sec * 1.35) + 1.0) * 0.5
            self.outer.configure(bg=BORDER_GLOW if static_dim else _lerp_hex("#2E2A4A", "#5EEAD4", 0.25 + 0.55 * rim_wave))
            for cv, edges in ((self.tri_header_cv, self._tri_header_edges), (self.canvas, self._tri_bg_edges)):
                if not edges:
                    continue
                for lid, diag in edges:
                    if static_dim:
                        cv.itemconfigure(lid, fill=base_col)
                        continue
                    dist = diag - wave_pos
                    wv = math.exp(-(dist * dist) * inv_2sigma2)
                    if wv < 0.06:
                        col = base_col
                    elif wv <= 0.70:
                        col = _lerp_hex(base_col, cyan_col, wv / 0.70)
                    else:
                        col = _lerp_hex(cyan_col, peak_col, (wv - 0.70) / 0.30)
                    cv.itemconfigure(lid, fill=col)
        except Exception:
            pass

    def _tick_breath(self) -> None:
        if self._breath_on:
            self._breath_sec += 0.055
            self._paint_triangle_wave(self._breath_sec)
        self.root.after(55, self._tick_breath)

    def _toggle_collapse(self) -> None:
        x = self.root.winfo_x()
        y = self.root.winfo_y()
        if not self.collapsed:
            self._expanded_geom = f"{self.root.winfo_width()}x{self.root.winfo_height()}"
            self.body.pack_forget()
            self.capsule.pack(fill="both", expand=True)
            self.root.geometry(f"{self._s(235)}x{self._s(44)}+{x}+{y}")
            self.collapsed = True
        else:
            self.capsule.pack_forget()
            self.body.pack(fill="both", expand=True)
            self.root.geometry(f"{self._expanded_geom}+{x}+{y}")
            self.collapsed = False
            self._render_current_tab()

    def _toast(self, msg: str, color: str = MINT) -> None:
        self.toast_lbl.configure(text=msg, fg=color)

    def _read_clipboard(self) -> None:
        try:
            clip = self.root.clipboard_get().strip()
        except Exception:
            self._toast("剪贴板为空或不是文本", WARN)
            return
        if not clip:
            self._toast("剪贴板为空", WARN)
            return
        b23 = vision.extract_b23_url(clip)
        ref = vision.parse_video_ref(clip)
        if ref.bvid:
            val = clip if "bilibili.com" in clip else ref.bvid
        elif b23:
            val = b23
        else:
            val = clip[:240]
        self.target_var.set(val)
        self._toast(f"已填入剪贴板：{val[:42]}", MINT)

    def _switch_tab(self, key: str) -> None:
        self.active_tab = key
        self._style_tabs()
        self._render_current_tab()

    def _style_tabs(self) -> None:
        for k, btn in self.tab_btns.items():
            if k == self.active_tab:
                btn.configure(bg=ACCENT, fg=ACCENT_DARK)
            else:
                btn.configure(bg=SURFACE, fg=MUTED)

    def _enqueue(self, title: str, prompt: str, *, needs_target: bool = False, override_target: str = "") -> None:
        target = (override_target or self.target_var.get()).strip()
        if needs_target and not target:
            self._read_clipboard()
            target = self.target_var.get().strip()
            if not target:
                self._toast("请先粘贴 BV 号 / b23.tv 链接或 UP 主链接", WARN)
                return
        dock_store.enqueue_task(self.home, title=title, prompt=prompt, target=target, source="floating_dock")
        self._toast(f"已入队「{title}」· 切回聊天框打字即触发", MINT)
        self._refresh_all(force=True)

    def _add_custom_preset(self, prompt_box: tk.Text) -> None:
        prompt = prompt_box.get("1.0", "end").strip()
        if not prompt:
            self._toast("请先在输入框写一条常用指令再存为预设", WARN)
            return
        label = simpledialog.askstring("存为快捷预设", "给这个快捷按钮起个短名字（如：搜 AI 教程）：", parent=self.root)
        if not label or not label.strip():
            return
        dock_store.save_preset(self.home, label=label.strip(), prompt=prompt, icon="★", needs_target=False)
        self._toast(f"已保存快捷预设「{label.strip()}」", MINT)
        self._refresh_all(force=True)

    def _cancel_task(self, tid: str) -> None:
        dock_store.cancel_task(self.home, tid)
        self._toast("已撤销该队列任务", MUTED)
        self._refresh_all(force=True)

    def _clear_finished(self) -> None:
        n = dock_store.clear_finished_tasks(self.home)
        self._toast(f"已清理 {n} 条已结束记录" if n else "没有需要清理的历史记录", MINT if n else MUTED)
        self._refresh_all(force=True)

    def _save_task_note(self, tid: str, note: str) -> None:
        dock_store.update_task(self.home, tid, note=note)
        self._toast("已保存本次任务偏好/关键词", MINT)
        self._refresh_all(force=True)

    def _render_current_tab(self) -> None:
        for child in self.content.winfo_children():
            child.destroy()

        state = self._state
        if self.active_tab == "actions":
            self._render_actions_tab(state)
        elif self.active_tab == "results":
            self._render_results_tab(state)
        elif self.active_tab == "notes":
            self._render_notes_tab(state)
        else:
            self._render_config_tab(state)
        self.canvas.yview_moveto(0)

    def _render_actions_tab(self, state: dict) -> None:
        grid = tk.Frame(self.content, bg=BG)
        grid.pack(fill="x", pady=(0, self._s(10)))
        grid.columnconfigure(0, weight=1, uniform="p")
        grid.columnconfigure(1, weight=1, uniform="p")

        presets = state.get("presets") or []
        for idx, p in enumerate(presets):
            r, c = divmod(idx, 2)
            pid = p.get("id", "")
            glyph, sub = _PRESET_META.get(pid, ("★", "自定义快捷指令"))
            label = p.get("label", "任务")
            prompt = p.get("prompt", "")
            needs = bool(p.get("needsTarget", False))

            card_border = tk.Frame(grid, bg=BORDER, padx=1, pady=1)
            card_border.grid(row=r, column=c, sticky="nsew", padx=self._s(3), pady=self._s(3))
            card = tk.Frame(card_border, bg=SURFACE, padx=self._s(10), pady=self._s(9), cursor="hand2")
            card.pack(fill="both", expand=True)

            top_row = tk.Frame(card, bg=SURFACE, cursor="hand2")
            top_row.pack(fill="x")
            g_lbl = tk.Label(top_row, text=glyph, bg=SURFACE, fg=ACCENT, font=(FONT_FAMILY, 9, "bold"), cursor="hand2")
            g_lbl.pack(side="left", padx=(0, self._s(6)))
            t_lbl = tk.Label(top_row, text=label, bg=SURFACE, fg=FG, font=(FONT_FAMILY, 9, "bold"), anchor="w", cursor="hand2")
            t_lbl.pack(side="left", fill="x", expand=True)
            s_lbl = tk.Label(card, text=sub, bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 7), anchor="w", cursor="hand2")
            s_lbl.pack(fill="x", pady=(self._s(3), 0))

            click_fn = lambda _e, l=label, pr=prompt, nt=needs: self._enqueue(l, pr, needs_target=nt)
            for w in (card, top_row, g_lbl, t_lbl, s_lbl):
                w.bind("<Button-1>", click_fn)
            _bind_hover(card, SURFACE, SURFACE_HOVER, [top_row, g_lbl, t_lbl, s_lbl])

        # Custom instruction composer
        box_b = tk.Frame(self.content, bg=BORDER, padx=1, pady=1)
        box_b.pack(fill="x", pady=(0, self._s(12)))
        box = tk.Frame(box_b, bg=SURFACE, padx=self._s(11), pady=self._s(9))
        box.pack(fill="both", expand=True)

        tk.Label(box, text="自定义指令（入队后切回对话打任意字触发）", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 8)).pack(anchor="w")
        prompt_text = tk.Text(
            box,
            height=3,
            bg=INPUT_BG,
            fg=FG,
            insertbackground=MINT,
            relief="flat",
            bd=0,
            padx=self._s(7),
            pady=self._s(6),
            font=(FONT_FAMILY, 9),
            wrap="word",
        )
        prompt_text.pack(fill="x", pady=(self._s(6), self._s(8)))

        btn_row = tk.Frame(box, bg=SURFACE)
        btn_row.pack(fill="x")
        enq_btn = tk.Button(
            btn_row,
            text="加入待执行队列",
            command=lambda: self._enqueue(
                (prompt_text.get("1.0", "end").strip()[:22] or "自定义任务"),
                prompt_text.get("1.0", "end").strip(),
                needs_target=False,
            ) if prompt_text.get("1.0", "end").strip() else self._toast("请先输入指令内容", WARN),
            bg=ACCENT,
            fg=ACCENT_DARK,
            activebackground=ACCENT_HOVER,
            activeforeground=ACCENT_DARK,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(12),
            pady=self._s(6),
            cursor="hand2",
        )
        enq_btn.pack(side="left")

        save_btn = tk.Button(
            btn_row,
            text="存为按钮",
            command=lambda: self._add_custom_preset(prompt_text),
            bg=SURFACE_ALT,
            fg=MINT,
            activebackground=SURFACE_HOVER,
            activeforeground=MINT,
            relief="flat",
            bd=0,
            font=(FONT_FAMILY, 8, "bold"),
            padx=self._s(10),
            pady=self._s(6),
            cursor="hand2",
        )
        save_btn.pack(side="right")

        # Queue section
        queue = state.get("queue") or []
        q_head = tk.Frame(self.content, bg=BG)
        q_head.pack(fill="x", pady=(0, self._s(5)))
        tk.Label(
            q_head,
            text=f"共享任务队列 · {state.get('pendingCount', 0)} 条待触发",
            bg=BG,
            fg=MUTED,
            font=(FONT_FAMILY, 8, "bold"),
        ).pack(side="left")
        if any(it.get("status") in ("done", "cancelled") for it in queue):
            tk.Button(
                q_head,
                text="清空已结束",
                command=self._clear_finished,
                bg=SURFACE_ALT,
                fg=MUTED,
                activebackground=SURFACE_HOVER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                font=(FONT_FAMILY, 7, "bold"),
                padx=self._s(8),
                pady=self._s(2),
                cursor="hand2",
            ).pack(side="right")

        if not queue:
            tk.Label(self.content, text="队列空闲，点上方卡片即可入队并补充本次关键词", bg=BG, fg=MUTED, font=(FONT_FAMILY, 8)).pack(anchor="w", pady=self._s(4))
            return

        badge_colors = {"pending": WARN, "dispatched": ACCENT, "done": MINT, "cancelled": MUTED}
        badge_labels = {"pending": "待触发", "dispatched": "执行中", "done": "已完成", "cancelled": "已撤销"}
        for item in queue[:10]:
            st = item.get("status", "pending")
            cb = tk.Frame(self.content, bg=BORDER, padx=1, pady=1)
            cb.pack(fill="x", pady=self._s(3))
            card = tk.Frame(cb, bg=SURFACE, padx=self._s(10), pady=self._s(8))
            card.pack(fill="both", expand=True)
            top = tk.Frame(card, bg=SURFACE)
            top.pack(fill="x")
            tk.Label(top, text=item.get("title", ""), bg=SURFACE, fg=FG, font=(FONT_FAMILY, 9, "bold")).pack(side="left")
            tk.Label(top, text=badge_labels.get(st, st), bg=SURFACE_ALT, fg=badge_colors.get(st, FG), font=(FONT_FAMILY, 7, "bold"), padx=self._s(6), pady=self._s(2)).pack(side="right")
            if item.get("target"):
                tk.Label(card, text=f"目标：{item['target'][:60]}", bg=SURFACE, fg=MINT, font=(FONT_FAMILY, 8), anchor="w").pack(fill="x", pady=(self._s(3), 0))
            if st == "pending":
                edit_row = tk.Frame(card, bg=SURFACE)
                edit_row.pack(fill="x", pady=(self._s(6), 0))
                note_var = tk.StringVar(value=item.get("note", ""))
                note_entry = tk.Entry(
                    edit_row,
                    textvariable=note_var,
                    bg=INPUT_BG,
                    fg=FG,
                    insertbackground=MINT,
                    relief="flat",
                    bd=0,
                    font=(FONT_FAMILY, 8),
                )
                note_entry.pack(side="left", fill="x", expand=True, ipady=self._s(4), padx=(0, self._s(6)))
                tk.Button(
                    edit_row,
                    text="存偏好",
                    command=lambda tid=item["id"], nv=note_var: self._save_task_note(tid, nv.get()),
                    bg=SURFACE_ALT,
                    fg=MINT,
                    relief="flat",
                    bd=0,
                    font=(FONT_FAMILY, 8, "bold"),
                    padx=self._s(8),
                    pady=self._s(3),
                    cursor="hand2",
                ).pack(side="left", padx=(0, self._s(4)))
                tk.Button(
                    edit_row,
                    text="撤销",
                    command=lambda tid=item["id"]: self._cancel_task(tid),
                    bg=SURFACE_ALT,
                    fg=DANGER,
                    relief="flat",
                    bd=0,
                    font=(FONT_FAMILY, 8),
                    padx=self._s(8),
                    pady=self._s(3),
                    cursor="hand2",
                ).pack(side="left")
            elif item.get("note"):
                tk.Label(card, text=f"本次偏好：{item['note'][:64]}", bg=SURFACE, fg=ACCENT, font=(FONT_FAMILY, 8), anchor="w").pack(fill="x", pady=(self._s(3), 0))

    def _render_results_tab(self, state: dict) -> None:
        self._radar_photos = []
        results = state.get("results") or []
        if not results:
            tk.Label(
                self.content,
                text="反馈箱还是空的。\nAgent 跑完任务并调用 bili_dock_report 后，精选日报、可点击 B站链接和笔记会自动出现在这里。",
                bg=BG,
                fg=MUTED,
                justify="left",
                wraplength=self.wrap_w,
                font=(FONT_FAMILY, 9),
            ).pack(anchor="w", pady=self._s(16))
            return

        digest_preset = next((p for p in (state.get("presets") or []) if p.get("id") == "digest"), None)
        digest_prompt = digest_preset["prompt"] if digest_preset else "请调用 bili_digest(save_note=True) 一键速读目标视频并回传笔记。"

        for res in results[:18]:
            rid = str(res.get("id") or res.get("createdAt") or res.get("title") or "")
            is_collapsed = bool(self._collapsed_reports.get(rid, False))

            cb = tk.Frame(self.content, bg=BORDER, padx=1, pady=1)
            cb.pack(fill="x", pady=self._s(6))
            card = tk.Frame(cb, bg=SURFACE, padx=self._s(12), pady=self._s(11))
            card.pack(fill="both", expand=True)

            head = tk.Frame(card, bg=SURFACE, cursor="hand2")
            head.pack(fill="x")
            head_left = tk.Frame(head, bg=SURFACE, cursor="hand2")
            head_left.pack(side="left", fill="x", expand=True)

            title_lbl = tk.Label(head_left, text=res.get("title", "反馈"), bg=SURFACE, fg=FG, font=(FONT_FAMILY, 10, "bold"), wraplength=max(self._s(200), self.wrap_w - self._s(46)), justify="left", cursor="hand2")
            title_lbl.pack(anchor="w")
            t_label = str(res.get("createdAt") or "").replace("T", " ")[:16]
            items = res.get("items") or []
            meta_txt = f"{t_label} · {len(items)} 条" if items else t_label
            meta_lbl = tk.Label(head_left, text=meta_txt, bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 7), cursor="hand2")
            meta_lbl.pack(anchor="w", pady=(self._s(2), 0))

            def _toggle_rep(report_id: str = rid) -> None:
                self._collapsed_reports[report_id] = not self._collapsed_reports.get(report_id, False)
                self._render_current_tab()

            tog_btn = tk.Button(
                head,
                text="▸" if is_collapsed else "▾",
                command=_toggle_rep,
                bg=SURFACE_ALT,
                fg=ACCENT,
                activebackground=SURFACE_HOVER,
                activeforeground=MINT,
                relief="flat",
                bd=0,
                font=(FONT_FAMILY, 10, "bold"),
                padx=self._s(8),
                pady=self._s(2),
                cursor="hand2",
            )
            tog_btn.pack(side="right", anchor="n", padx=(self._s(8), 0))
            for w in (head, head_left, title_lbl, meta_lbl):
                w.bind("<Button-1>", lambda _e, fn=_toggle_rep: fn())

            if is_collapsed:
                continue

            tk.Frame(card, bg=BORDER, height=1).pack(fill="x", pady=(self._s(8), self._s(6)))
            if isinstance(res.get("radar"), dict) and len(res["radar"].get("axes") or []) >= 3:
                try:
                    from PIL import Image, ImageTk

                    r_size = max(280, min(380, int(self.wrap_w - self._s(6))))
                    png_raw = vision.render_radar_png(
                        res["radar"],
                        title=res["radar"].get("title") or res.get("title", ""),
                        subtitle=res["radar"].get("subtitle") or "",
                        size=r_size,
                    )
                    pil_im = Image.open(io.BytesIO(png_raw))
                    photo = ImageTk.PhotoImage(pil_im)
                    self._radar_photos.append(photo)
                    rlbl = tk.Label(card, image=photo, bg="#10121f", bd=0, highlightthickness=1, highlightbackground=BORDER)
                    rlbl.pack(anchor="center", pady=(self._s(2), self._s(8)))
                except Exception:
                    pass
            if res.get("summary"):
                tk.Label(
                    card,
                    text=res.get("summary", ""),
                    bg=SURFACE,
                    fg=MUTED if items else FG_SOFT,
                    wraplength=self.wrap_w,
                    justify="left",
                    font=(FONT_FAMILY, 8),
                ).pack(anchor="w", pady=(0, self._s(6)))

            if res.get("notePath") or res.get("imagePath"):
                file_row = tk.Frame(card, bg=SURFACE)
                file_row.pack(fill="x", pady=(self._s(4), self._s(6)))
                if res.get("notePath"):
                    tk.Button(
                        file_row,
                        text="打开 Markdown 笔记",
                        command=lambda p=res["notePath"]: _open_local_path(p),
                        bg=SURFACE_ALT,
                        fg=MINT,
                        relief="flat",
                        bd=0,
                        font=(FONT_FAMILY, 8, "bold"),
                        padx=self._s(9),
                        pady=self._s(4),
                        cursor="hand2",
                    ).pack(side="left", padx=(0, self._s(6)))
                if res.get("imagePath"):
                    tk.Button(
                        file_row,
                        text="查看关键帧图",
                        command=lambda p=res["imagePath"]: _open_local_path(p),
                        bg=SURFACE_ALT,
                        fg=ACCENT,
                        relief="flat",
                        bd=0,
                        font=(FONT_FAMILY, 8, "bold"),
                        padx=self._s(9),
                        pady=self._s(4),
                        cursor="hand2",
                    ).pack(side="left")

            items = res.get("items") or []
            if items:
                inner_wrap = max(self._s(220), self.wrap_w - self._s(24))
                for idx, it in enumerate(items, start=1):
                    vb = tk.Frame(card, bg=BORDER, padx=1, pady=1)
                    vb.pack(fill="x", pady=self._s(4))
                    vc = tk.Frame(vb, bg=SURFACE_ALT, padx=self._s(10), pady=self._s(8))
                    vc.pack(fill="both", expand=True)

                    meta_parts = " · ".join(x for x in (it.get("tag"), it.get("author"), it.get("duration"), it.get("stat")) if x)
                    tk.Label(vc, text=f"#{idx:02d}  {meta_parts}", bg=SURFACE_ALT, fg=ACCENT, font=(FONT_FAMILY, 7, "bold"), wraplength=inner_wrap, justify="left").pack(anchor="w")
                    tk.Label(vc, text=it.get("title", ""), bg=SURFACE_ALT, fg=FG, font=(FONT_FAMILY, 9, "bold"), wraplength=inner_wrap, justify="left").pack(anchor="w", pady=(self._s(3), self._s(3)))
                    if it.get("highlight"):
                        tk.Label(vc, text=it["highlight"], bg=SURFACE_ALT, fg=FG_SOFT, font=(FONT_FAMILY, 8), wraplength=inner_wrap, justify="left").pack(anchor="w")
                    if it.get("extra"):
                        tk.Label(vc, text=it["extra"], bg=SURFACE_ALT, fg=MINT, font=(FONT_FAMILY, 7), wraplength=inner_wrap, justify="left").pack(anchor="w", pady=(self._s(3), 0))

                    act = tk.Frame(vc, bg=SURFACE_ALT)
                    act.pack(fill="x", pady=(self._s(6), 0))
                    u = it.get("url", "")
                    if u:
                        tk.Button(
                            act,
                            text="看原片 ↗",
                            command=lambda url=u: webbrowser.open(url),
                            bg=SURFACE,
                            fg=FG,
                            activebackground=SURFACE_HOVER,
                            activeforeground=MINT,
                            relief="flat",
                            bd=0,
                            font=(FONT_FAMILY, 8),
                            padx=self._s(9),
                            pady=self._s(3),
                            cursor="hand2",
                        ).pack(side="left", padx=(0, self._s(6)))
                        if _BILI_URL_RE.search(u):
                            tk.Button(
                                act,
                                text="深挖出笔记",
                                command=lambda url=u, l=it.get("title", "视频"): self._enqueue(f"深挖笔记：{l[:18]}", digest_prompt, needs_target=True, override_target=url),
                                bg=SURFACE,
                                fg=ACCENT,
                                activebackground=ACCENT,
                                activeforeground=ACCENT_DARK,
                                relief="flat",
                                bd=0,
                                font=(FONT_FAMILY, 8, "bold"),
                                padx=self._s(9),
                                pady=self._s(3),
                                cursor="hand2",
                            ).pack(side="left")
            else:
                links = res.get("links") or []
                if links:
                    tk.Frame(card, bg=BORDER, height=1).pack(fill="x", pady=(self._s(8), self._s(6)))
                    for lk in links:
                        url = lk.get("url", "")
                        lbl = lk.get("label", "打开视频")
                        lrow = tk.Frame(card, bg=SURFACE_ALT, padx=self._s(8), pady=self._s(4))
                        lrow.pack(fill="x", pady=self._s(2))
                        tk.Button(
                            lrow,
                            text=f"↗  {lbl}",
                            command=lambda u=url: webbrowser.open(u),
                            bg=SURFACE_ALT,
                            fg=FG,
                            activebackground=SURFACE_HOVER,
                            activeforeground=MINT,
                            relief="flat",
                            bd=0,
                            anchor="w",
                            font=(FONT_FAMILY, 8),
                            cursor="hand2",
                        ).pack(side="left", fill="x", expand=True)
                        if _BILI_URL_RE.search(url):
                            tk.Button(
                                lrow,
                                text="深挖出笔记",
                                command=lambda u=url, l=lbl: self._enqueue(f"深挖笔记：{l[:18]}", digest_prompt, needs_target=True, override_target=u),
                                bg=SURFACE,
                                fg=ACCENT,
                                activebackground=ACCENT,
                                activeforeground=ACCENT_DARK,
                                relief="flat",
                                bd=0,
                                font=(FONT_FAMILY, 7, "bold"),
                                padx=self._s(7),
                                pady=self._s(2),
                                cursor="hand2",
                            ).pack(side="right", padx=(self._s(6), 0))

    def _render_notes_tab(self, state: dict) -> None:
        notes = state.get("notes") or []
        if not notes:
            tk.Label(
                self.content,
                text="还没有保存过的 Markdown 笔记。\n点「一键速读+笔记」或在反馈箱对某条视频点「⚡ 速读」即可自动沉淀带跳转时间戳的 Obsidian 笔记。",
                bg=BG,
                fg=MUTED,
                justify="left",
                wraplength=self.wrap_w,
                font=(FONT_FAMILY, 9),
            ).pack(anchor="w", pady=self._s(16))
            return

        for n in notes:
            cb = tk.Frame(self.content, bg=BORDER, padx=1, pady=1)
            cb.pack(fill="x", pady=self._s(4))
            card = tk.Frame(cb, bg=SURFACE, padx=self._s(11), pady=self._s(9))
            card.pack(fill="both", expand=True)
            tk.Label(card, text=n.get("title", n.get("name", "")), bg=SURFACE, fg=FG, font=(FONT_FAMILY, 9, "bold"), wraplength=self.wrap_w, justify="left").pack(anchor="w")
            tk.Label(card, text=f"{n.get('kb', 0)} KB · {n.get('mtime', '')}", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 7)).pack(anchor="w", pady=(self._s(2), self._s(6)))
            tk.Button(
                card,
                text="打开 Markdown 笔记",
                command=lambda p=n["path"]: _open_local_path(p),
                bg=SURFACE_ALT,
                fg=MINT,
                relief="flat",
                bd=0,
                font=(FONT_FAMILY, 8, "bold"),
                padx=self._s(10),
                pady=self._s(4),
                cursor="hand2",
            ).pack(anchor="w")

    def _render_config_tab(self, state: dict) -> None:
        cfg = state.get("config") or {}
        cb = tk.Frame(self.content, bg=BORDER, padx=1, pady=1)
        cb.pack(fill="x", pady=(0, self._s(10)))
        card = tk.Frame(cb, bg=SURFACE, padx=self._s(11), pady=self._s(10))
        card.pack(fill="both", expand=True)
        tk.Label(card, text="「去找视频看」默认画像", bg=SURFACE, fg=FG, font=(FONT_FAMILY, 9, "bold")).pack(anchor="w")

        row1 = tk.Frame(card, bg=SURFACE)
        row1.pack(fill="x", pady=(self._s(8), self._s(4)))
        tk.Label(row1, text="默认条数：", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 8)).pack(side="left")
        cnt_var = tk.StringVar(value=str(cfg.get("watchCount", 10)))
        tk.Entry(row1, textvariable=cnt_var, width=5, bg=INPUT_BG, fg=FG, insertbackground=MINT, relief="flat", bd=0, font=(FONT_FAMILY, 9)).pack(side="left", padx=(self._s(4), self._s(12)), ipady=self._s(3))
        tk.Label(row1, text=f"已看去重：{state.get('watchedCount', 0)} 条", bg=SURFACE, fg=MINT, font=(FONT_FAMILY, 8)).pack(side="left")

        tk.Label(card, text="自定义关注关键词（逗号分隔）", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(self._s(6), self._s(3)))
        kws_var = tk.StringVar(value=", ".join(cfg.get("customKeywords") or []))
        tk.Entry(card, textvariable=kws_var, bg=INPUT_BG, fg=FG, insertbackground=MINT, relief="flat", bd=0, font=(FONT_FAMILY, 8)).pack(fill="x", ipady=self._s(5))

        tk.Label(card, text="长期口味备注", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(self._s(6), self._s(3)))
        note_var = tk.StringVar(value=str(cfg.get("extraNote") or ""))
        tk.Entry(card, textvariable=note_var, bg=INPUT_BG, fg=FG, insertbackground=MINT, relief="flat", bd=0, font=(FONT_FAMILY, 8)).pack(fill="x", ipady=self._s(5))

        def _save_profile() -> None:
            try:
                wc = int(cnt_var.get().strip() or "10")
            except ValueError:
                wc = 10
            dock_store.save_config(self.home, {"watchCount": wc, "customKeywords": kws_var.get(), "extraNote": note_var.get()})
            self._toast(f"已保存看片偏好（默认 {wc} 条）", MINT)
            self._refresh_all(force=True)

        def _clear_watched() -> None:
            n = dock_store.clear_watched(self.home)
            self._toast(f"已清空 {n} 条已看去重历史", MINT)
            self._refresh_all(force=True)

        brow = tk.Frame(card, bg=SURFACE)
        brow.pack(fill="x", pady=(self._s(10), 0))
        tk.Button(brow, text="保存偏好", command=_save_profile, bg=ACCENT, fg=ACCENT_DARK, relief="flat", bd=0, font=(FONT_FAMILY, 8, "bold"), padx=self._s(11), pady=self._s(5), cursor="hand2").pack(side="left")
        tk.Button(brow, text="清空已看历史", command=_clear_watched, bg=SURFACE_ALT, fg=MUTED, relief="flat", bd=0, font=(FONT_FAMILY, 8), padx=self._s(9), pady=self._s(5), cursor="hand2").pack(side="right")

        # Favorites binding card
        fb = tk.Frame(self.content, bg=BORDER, padx=1, pady=1)
        fb.pack(fill="x", pady=self._s(4))
        fcard = tk.Frame(fb, bg=SURFACE, padx=self._s(11), pady=self._s(10))
        fcard.pack(fill="both", expand=True)
        tk.Label(fcard, text="常用收藏夹绑定（贴链接起别名）", bg=SURFACE, fg=FG, font=(FONT_FAMILY, 9, "bold")).pack(anchor="w")

        alias_var = tk.StringVar()
        url_var = tk.StringVar()
        tk.Label(fcard, text="别名（如：AI灵感库 / 干货合集）", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(self._s(6), self._s(2)))
        tk.Entry(fcard, textvariable=alias_var, bg=INPUT_BG, fg=FG, insertbackground=MINT, relief="flat", bd=0, font=(FONT_FAMILY, 8)).pack(fill="x", ipady=self._s(5))
        tk.Label(fcard, text="B站收藏夹链接（含 fid=...）或纯数字 ID", bg=SURFACE, fg=MUTED, font=(FONT_FAMILY, 8)).pack(anchor="w", pady=(self._s(6), self._s(2)))
        tk.Entry(fcard, textvariable=url_var, bg=INPUT_BG, fg=FG, insertbackground=MINT, relief="flat", bd=0, font=(FONT_FAMILY, 8)).pack(fill="x", ipady=self._s(5))

        def _add_fav() -> None:
            try:
                entry = dock_store.upsert_favorite(self.home, alias=alias_var.get(), raw_url_or_id=url_var.get())
                self._toast(f"已绑定收藏夹「{entry['alias']}」(fid={entry['mediaId']})", MINT)
                self._refresh_all(force=True)
            except Exception as exc:
                self._toast(str(exc), WARN)

        tk.Button(fcard, text="绑定收藏夹", command=_add_fav, bg=ACCENT, fg=ACCENT_DARK, relief="flat", bd=0, font=(FONT_FAMILY, 8, "bold"), padx=self._s(11), pady=self._s(5), cursor="hand2").pack(anchor="w", pady=(self._s(8), self._s(6)))

        for fav in cfg.get("favorites") or []:
            frow = tk.Frame(fcard, bg=SURFACE_ALT, padx=self._s(9), pady=self._s(6))
            frow.pack(fill="x", pady=self._s(2))
            star = "★ " if fav.get("isDefault") else ""
            tk.Label(frow, text=f"{star}{fav.get('alias')}  (fid={fav.get('mediaId')})", bg=SURFACE_ALT, fg=FG, font=(FONT_FAMILY, 8, "bold")).pack(side="left")
            tk.Button(
                frow,
                text="✕",
                command=lambda k=fav.get("id") or fav.get("mediaId"): (dock_store.delete_favorite(self.home, k), self._refresh_all(force=True)),
                bg=SURFACE,
                fg=DANGER,
                relief="flat",
                bd=0,
                font=(FONT_FAMILY, 8),
                padx=self._s(6),
                cursor="hand2",
            ).pack(side="right")

    def _file_sig(self) -> tuple[float, float, float, float, float, int]:
        dd = dock_store.dock_dir(self.home)
        nd = dock_store.notes_dir(self.home)

        def mt(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        n_cnt = len(list(nd.glob("*.md"))) if nd.exists() else 0
        return (mt(dd / "queue.json"), mt(dd / "results.json"), mt(dd / "presets.json"), mt(dd / "config.json"), mt(dd / "watched.json"), n_cnt)

    def _refresh_all(self, *, force: bool = False) -> None:
        sig = self._file_sig()
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig
        self._state = dock_store.get_full_state(self.home)
        pending = self._state.get("pendingCount", 0)
        res_cnt = len(self._state.get("results") or [])
        fav_cnt = len((self._state.get("config") or {}).get("favorites") or [])
        self.cap_badge.configure(
            text=f"{pending} 待办 · {res_cnt} 反馈",
            fg=WARN if pending > 0 else MINT,
        )
        self.cap_dot.configure(fg=WARN if pending > 0 else MINT)
        self.status_lbl.configure(
            text=f"● {pending} 条待触发 · {res_cnt} 条反馈 · 打字即触发 Hook" if pending else f"● 队列空闲 · {res_cnt} 条历史反馈",
            fg=WARN if pending > 0 else MUTED,
        )
        self.tab_btns["results"].configure(text=f"反馈 ({res_cnt})")
        self.tab_btns["config"].configure(text=f"偏好 ({fav_cnt})")
        if not self.collapsed:
            self._render_current_tab()

    def _schedule_poll(self) -> None:
        self._refresh_all(force=False)
        self.root.after(1200, self._schedule_poll)


def main() -> None:
    _enable_windows_dpi_awareness()
    start_collapsed = "--collapsed" in sys.argv
    root = tk.Tk()
    CatBiliFloatingDock(root, start_collapsed=start_collapsed)
    root.mainloop()


if __name__ == "__main__":
    main()
