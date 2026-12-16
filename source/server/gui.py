"""Neon Slither Server Control Panel (Tkinter GUI).

Features:
- Real-time CMD-style server log with interactive console commands.
- Full player management (Add / Edit / Delete / Kick) with PBKDF2 password hashing.
- Complete Database Table Viewer (SQLite & MySQL) replacing external DB clients.
- Live monitor for active rooms, online connections, tick performance, and server control.
"""
from collections import deque
import csv
import json
import logging
import os
from pathlib import Path
import queue
import socket
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from common.config import SKINS, SNAPSHOT_RATE, TICK_RATE
from server.app import GameServer
from server.database import Database

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("slither")

# Neon Slither color palette (matched with client/widgets.py)
BG = "#091019"
PANEL = "#101B27"
CARD = "#142232"
CARD_ALT = "#192A3D"
EDGE = "#273846"
TEXT = "#E9F4F8"
MUTED = "#859EB2"
ACCENT = "#54E8B0"
ACCENT_DARK = "#12382D"
BLUE = "#6CCEFF"
BLUE_DARK = "#153245"
PURPLE = "#B395FF"
GOLD = "#FFC850"
RED = "#FF799D"
RED_DARK = "#3B1826"
CMD_BG = "#060B11"
CMD_FG = "#D6F5E8"
ROW_EVEN = "#0D1722"
ROW_ODD = "#111E2C"
ROW_SELECT = "#1E3A54"

SKIN_LABELS = {
    "#54E8B0": "#54E8B0 (Xanh ngọc Neon)",
    "#6CCEFF": "#6CCEFF (Xanh dương băng)",
    "#B395FF": "#B395FF (Tím thiên hà)",
    "#FFAC67": "#FFAC67 (Cam hoàng hôn)",
    "#FF799D": "#FF799D (Hồng san hô)",
    "#ECE879": "#ECE879 (Vàng chanh Neon)",
}


EVENT_FILTER_PRESETS = (
    ("ALL", "Tất cả sự kiện (Toàn bộ nhật ký)"),
    ("ALL_ERRORS", "Tất cả các lỗi (Critical · Error · Warning)"),
    ("CRITICAL", "[CRITICAL] Lỗi nghiêm trọng"),
    ("ERROR", "[ERROR] Lỗi hệ thống"),
    ("WARNING", "[WARNING] Cảnh báo"),
    ("ERR_DB", "Lỗi Cơ sở dữ liệu (Database / SQL)"),
    ("ERR_NETWORK", "Lỗi Mạng & Cổng (Port / Socket / Protocol)"),
    ("ERR_AUTH_CLIENT", "Lỗi Xác thực & Yêu cầu Client (Auth / Request)"),
    ("ERR_ENGINE", "Lỗi Mô phỏng & Server (Simulation / Runtime)"),
    ("INFO", "[INFO] Thông tin hoạt động"),
)
EVENT_FILTER_LABEL_TO_KEY = {label: key for key, label in EVENT_FILTER_PRESETS}
EVENT_FILTER_KEY_TO_LABEL = {key: label for key, label in EVENT_FILTER_PRESETS}
ERROR_TAGS = frozenset(("CRITICAL", "ERROR", "WARNING"))


def load_env():
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def classify_log_tag(levelno, line):
    upper = line.upper()
    if levelno >= logging.CRITICAL or (
        levelno >= logging.ERROR
        and any(tok in upper for tok in ("SERVER EXITED UNEXPECTEDLY", "EXHAUSTED RETRIES"))
    ):
        return "CRITICAL"
    if levelno >= logging.ERROR:
        return "ERROR"
    if levelno >= logging.WARNING:
        return "WARNING"
    if " STATUS " in upper:
        return "STATUS"
    if " DEATH " in upper:
        return "DEATH"
    if " ADMIN_" in upper or " KICK " in upper:
        return "ADMIN"
    if any(tok in upper for tok in (" LISTEN ", " AUTH ", " ROOM_CREATE ", " ROOM_JOIN ", " ROOM_START ", " CONNECT ")):
        return "HIGHLIGHT"
    if " DISCONNECT " in upper:
        return "MUTED"
    return "INFO"


def event_matches_filter(filter_key, tag, text, hide_status=False):
    if hide_status and tag == "STATUS":
        return False
    if filter_key == "ALL":
        return True
    if filter_key == "ALL_ERRORS":
        return tag in ERROR_TAGS
    if filter_key == "CRITICAL":
        return tag == "CRITICAL"
    if filter_key == "ERROR":
        return tag in ("CRITICAL", "ERROR")
    if filter_key == "WARNING":
        return tag == "WARNING"
    if filter_key == "INFO":
        return tag not in ERROR_TAGS
    if tag not in ERROR_TAGS:
        return False

    lower = text.lower()
    if filter_key == "ERR_DB":
        return any(
            tok in lower
            for tok in (
                "database",
                "cơ sở dữ liệu",
                "csdl",
                "sqlite",
                "mysql",
                "sql",
                "đọc bảng",
                "danh sách bảng",
                "danh sách người chơi",
            )
        )
    if filter_key == "ERR_NETWORK":
        return any(
            tok in lower
            for tok in (
                "port ",
                "cannot listen",
                "already in use",
                "socket",
                "protocol_error",
                "protocol",
                "rate limit",
                "frame",
                "timeout",
                "cổng",
                "mạng",
                "oserror",
            )
        )
    if filter_key == "ERR_AUTH_CLIENT":
        return any(
            tok in lower
            for tok in (
                "client_error",
                "request failed",
                "type=login",
                "type=register",
                "type=resume",
                "đăng nhập",
                "tài khoản",
                "mật khẩu",
                "phòng",
                "phiên",
                "chủ phòng",
                "input không hợp lệ",
            )
        )
    if filter_key == "ERR_ENGINE":
        return any(
            tok in lower
            for tok in (
                "simulation",
                "tick",
                "gameserver",
                "server exited",
                "server đang dừng",
                "lệnh không hợp lệ",
                "cú pháp",
                "không tìm thấy người chơi",
            )
        )
    return True


class QueueLogHandler(logging.Handler):
    """Thread-safe logging handler feeding log lines to the Tkinter UI queue."""

    def __init__(self, log_queue):
        super().__init__()
        self.log_queue = log_queue
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record):
        try:
            text = self.format(record)
            item = (record.levelno, text)
            try:
                self.log_queue.put_nowait(item)
            except queue.Full:
                try:
                    self.log_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.log_queue.put_nowait(item)
                except queue.Full:
                    pass
        except Exception:
            self.handleError(record)


class PlayerDialog(tk.Toplevel):
    """Modal dialog for adding or editing a player account."""

    def __init__(self, parent, title, user=None, on_submit=None):
        super().__init__(parent)
        self.user = user
        self.on_submit = on_submit
        self.result = None

        self.title(title)
        self.configure(bg=PANEL)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        outer = tk.Frame(self, bg=PANEL, padx=22, pady=18)
        outer.pack(fill="both", expand=True)

        header = tk.Label(
            outer,
            text=title,
            bg=PANEL,
            fg=ACCENT,
            font=("Segoe UI", 13, "bold"),
            anchor="w",
        )
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 14))

        row_idx = 1
        if user is not None:
            tk.Label(outer, text="ID người chơi:", bg=PANEL, fg=MUTED, font=("Segoe UI", 10)).grid(
                row=row_idx, column=0, sticky="w", pady=5
            )
            tk.Label(
                outer,
                text=f"#{user['id']}  (tạo lúc {user.get('created_at') or '-'})",
                bg=PANEL,
                fg=BLUE,
                font=("Consolas", 10, "bold"),
            ).grid(row=row_idx, column=1, sticky="w", padx=(12, 0), pady=5)
            row_idx += 1

        self.var_username = tk.StringVar(value=user["username"] if user else "")
        self.var_display = tk.StringVar(value=user["display_name"] if user else "")
        self.var_password = tk.StringVar(value="")
        self.var_show_pw = tk.BooleanVar(value=False)
        initial_skin = user["skin_color"] if (user and user["skin_color"] in SKINS) else SKINS[0]
        self.var_skin = tk.StringVar(value=SKIN_LABELS.get(initial_skin, initial_skin))
        self.var_score = tk.StringVar(value=str(user["highest_score"]) if user else "0")

        self._add_field(outer, row_idx, "Tài khoản (3-24 ký tự):", self.var_username)
        row_idx += 1
        self._add_field(outer, row_idx, "Tên hiển thị (1-20 ký tự):", self.var_display)
        row_idx += 1

        pw_label = "Mật khẩu mới (để trống = giữ nguyên):" if user else "Mật khẩu (8-128 ký tự):"
        tk.Label(outer, text=pw_label, bg=PANEL, fg=TEXT, font=("Segoe UI", 10)).grid(
            row=row_idx, column=0, sticky="w", pady=6
        )
        pw_box = tk.Frame(outer, bg=PANEL)
        pw_box.grid(row=row_idx, column=1, sticky="ew", padx=(12, 0), pady=6)
        self.pw_entry = tk.Entry(
            pw_box,
            textvariable=self.var_password,
            show="•",
            bg=CMD_BG,
            fg=TEXT,
            insertbackground=ACCENT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=EDGE,
            highlightcolor=ACCENT,
            font=("Segoe UI", 10),
            width=26,
        )
        self.pw_entry.pack(side="left", fill="x", expand=True, ipady=5)
        tk.Checkbutton(
            pw_box,
            text="Hiện",
            variable=self.var_show_pw,
            command=self._toggle_pw,
            bg=PANEL,
            fg=MUTED,
            selectcolor=CARD,
            activebackground=PANEL,
            activeforeground=TEXT,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(6, 0))
        row_idx += 1

        # Skin selector with live color swatch
        tk.Label(outer, text="Màu Skin rắn:", bg=PANEL, fg=TEXT, font=("Segoe UI", 10)).grid(
            row=row_idx, column=0, sticky="w", pady=6
        )
        skin_box = tk.Frame(outer, bg=PANEL)
        skin_box.grid(row=row_idx, column=1, sticky="ew", padx=(12, 0), pady=6)
        self.swatch = tk.Canvas(skin_box, width=26, height=26, bg=PANEL, highlightthickness=0)
        self.swatch.pack(side="left", padx=(0, 8))
        skin_values = [SKIN_LABELS.get(s, s) for s in SKINS]
        self.skin_combo = ttk.Combobox(
            skin_box,
            textvariable=self.var_skin,
            values=skin_values,
            state="readonly",
            width=26,
        )
        self.skin_combo.pack(side="left", fill="x", expand=True)
        self.skin_combo.bind("<<ComboboxSelected>>", lambda _e: self._draw_swatch())
        self._draw_swatch()
        row_idx += 1

        self._add_field(outer, row_idx, "Điểm cao nhất:", self.var_score)
        row_idx += 1

        self.error_var = tk.StringVar(value="")
        tk.Label(
            outer,
            textvariable=self.error_var,
            bg=PANEL,
            fg=RED,
            font=("Segoe UI", 9, "bold"),
            wraplength=430,
            justify="left",
        ).grid(row=row_idx, column=0, columnspan=2, sticky="w", pady=(8, 4))
        row_idx += 1

        btn_row = tk.Frame(outer, bg=PANEL)
        btn_row.grid(row=row_idx, column=0, columnspan=2, sticky="e", pady=(10, 0))

        tk.Button(
            btn_row,
            text="Hủy",
            command=self.destroy,
            bg=CARD_ALT,
            fg=TEXT,
            activebackground=EDGE,
            activeforeground=TEXT,
            relief="flat",
            padx=16,
            pady=6,
            font=("Segoe UI", 10),
            cursor="hand2",
        ).pack(side="right", padx=(8, 0))

        tk.Button(
            btn_row,
            text="Lưu thay đổi" if user else "Tạo người chơi",
            command=self._submit,
            bg=ACCENT,
            fg=BG,
            activebackground="#6FF2C1",
            activeforeground=BG,
            relief="flat",
            padx=18,
            pady=6,
            font=("Segoe UI", 10, "bold"),
            cursor="hand2",
        ).pack(side="right")

        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Return>", lambda _e: self._submit())

        self.update_idletasks()
        self._center_over(parent)

    def _add_field(self, parent, row_idx, label, var):
        tk.Label(parent, text=label, bg=PANEL, fg=TEXT, font=("Segoe UI", 10)).grid(
            row=row_idx, column=0, sticky="w", pady=6
        )
        entry = tk.Entry(
            parent,
            textvariable=var,
            bg=CMD_BG,
            fg=TEXT,
            insertbackground=ACCENT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=EDGE,
            highlightcolor=ACCENT,
            font=("Segoe UI", 10),
            width=32,
        )
        entry.grid(row=row_idx, column=1, sticky="ew", padx=(12, 0), pady=6, ipady=5)
        if row_idx == 1 or (self.user is not None and row_idx == 2):
            entry.focus_set()

    def _toggle_pw(self):
        self.pw_entry.configure(show="" if self.var_show_pw.get() else "•")

    def _selected_skin_hex(self):
        raw = self.var_skin.get().strip()
        return raw.split()[0] if raw else SKINS[0]

    def _draw_swatch(self):
        color = self._selected_skin_hex()
        self.swatch.delete("all")
        self.swatch.create_oval(3, 3, 23, 23, fill=color, outline=TEXT, width=1.5)

    def _center_over(self, parent):
        px = parent.winfo_rootx()
        py = parent.winfo_rooty()
        pw = parent.winfo_width()
        ph = parent.winfo_height()
        w = self.winfo_reqwidth()
        h = self.winfo_reqheight()
        x = max(20, px + (pw - w) // 2)
        y = max(20, py + (ph - h) // 2)
        self.geometry(f"+{x}+{y}")

    def _submit(self):
        payload = {
            "username": self.var_username.get().strip(),
            "display_name": self.var_display.get().strip(),
            "password": self.var_password.get(),
            "skin_color": self._selected_skin_hex(),
            "highest_score": self.var_score.get().strip(),
        }
        if self.on_submit:
            try:
                self.result = self.on_submit(payload)
            except Exception as exc:
                self.error_var.set(str(exc))
                return
        self.destroy()


class ServerControlApp:
    """Main Tkinter Server GUI application for Neon Slither."""

    def __init__(self, root, host="0.0.0.0", port=5555, db_mode="sqlite", db_path=None, auto_start=True):
        self.root = root
        self.root.title("NEON SLITHER · Server Control Panel")
        self.root.geometry("1280x820")
        self.root.minsize(1040, 680)
        self.root.configure(bg=BG)

        self.db = None
        self.server = None
        self.server_thread = None
        self.started_at = None
        self.closing = False
        self._after_ids = {}

        # Config variables
        self.var_host = tk.StringVar(value=host)
        self.var_port = tk.StringVar(value=str(port))
        self.var_db_mode = tk.StringVar(value=db_mode)
        self.db_path = str(db_path or (ROOT / "data" / "slither.db"))

        # Log state
        self.log_queue = queue.Queue(maxsize=5000)
        self.log_buffer = deque(maxlen=3000)
        self.log_handler = QueueLogHandler(self.log_queue)
        self.cmd_history = []
        self.cmd_history_idx = -1
        self.var_event_filter = tk.StringVar(value=EVENT_FILTER_PRESETS[0][1])
        self.var_hide_status = tk.BooleanVar(value=False)
        self.var_autoscroll = tk.BooleanVar(value=True)
        self.event_summary_var = tk.StringVar(value="0 lỗi · 0 cảnh báo")
        self._log_showing_empty_hint = False

        # Players state
        self.var_player_search = tk.StringVar(value="")
        self._players_cache = []
        self._player_sort = ("id", False)
        self._metrics_tick = 0

        # DB viewer state
        self.selected_table = None
        self._db_columns = []
        self._db_rows = []
        self._db_sort = (None, False)
        self.var_db_search = tk.StringVar(value="")
        self.var_db_autorefresh = tk.BooleanVar(value=False)
        self.var_db_compact_hash = tk.BooleanVar(value=False)

        # KPI variables
        self.kpi_uptime = tk.StringVar(value="Đã dừng")
        self.kpi_conns = tk.StringVar(value="0 kết nối · 0 online")
        self.kpi_rooms = tk.StringVar(value="0 phòng")
        self.kpi_tick = tk.StringVar(value="0.00 ms")
        self.kpi_db = tk.StringVar(value="Chưa kết nối")
        self.status_badge_text = tk.StringVar(value="● ĐÃ DỪNG")

        self._setup_logging()
        self._setup_styles()
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        # Initial DB connection + optional auto-start
        self._connect_database(silent=True)
        self.refresh_players()
        self.refresh_db_tables(select_default=True)

        if auto_start:
            self.root.after(120, self.start_server)

        self._schedule_polls()

    # ------------------------------------------------------------------
    # Logging & Theme
    # ------------------------------------------------------------------
    def _setup_logging(self):
        (ROOT / "data").mkdir(exist_ok=True)
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)

        # Preserve file logging to data/server.log without duplicating handlers
        log_file = (ROOT / "data" / "server.log").resolve()
        has_file_handler = any(
            isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")).resolve() == log_file
            for h in root_logger.handlers
        )
        if not has_file_handler:
            fh = logging.FileHandler(log_file, encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            root_logger.addHandler(fh)

        root_logger.addHandler(self.log_handler)

    def _setup_styles(self):
        self.root.option_add("*TCombobox*Listbox.background", CARD)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ROW_SELECT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", ACCENT)

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=BG, foreground=TEXT, fieldbackground=CMD_BG, bordercolor=EDGE)
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=CARD)

        style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure(
            "TNotebook.Tab",
            background=PANEL,
            foreground=MUTED,
            padding=(16, 9),
            font=("Segoe UI", 10, "bold"),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", CARD_ALT), ("active", CARD)],
            foreground=[("selected", ACCENT), ("active", TEXT)],
        )

        style.configure(
            "Treeview",
            background=ROW_EVEN,
            foreground=TEXT,
            fieldbackground=ROW_EVEN,
            rowheight=28,
            borderwidth=0,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Treeview.Heading",
            background=CARD_ALT,
            foreground=BLUE,
            relief="flat",
            padding=(8, 6),
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Treeview",
            background=[("selected", ROW_SELECT)],
            foreground=[("selected", TEXT)],
        )
        style.map(
            "Treeview.Heading",
            background=[("active", EDGE)],
            foreground=[("active", ACCENT)],
        )

        style.configure(
            "TCombobox",
            fieldbackground=CMD_BG,
            background=CARD_ALT,
            foreground=TEXT,
            arrowcolor=ACCENT,
            bordercolor=EDGE,
            lightcolor=EDGE,
            darkcolor=EDGE,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", CMD_BG), ("disabled", PANEL)],
            foreground=[("readonly", TEXT), ("disabled", MUTED)],
            selectbackground=[("readonly", ROW_SELECT)],
            selectforeground=[("readonly", TEXT)],
        )

        style.configure(
            "Vertical.TScrollbar",
            background=CARD_ALT,
            troughcolor=CMD_BG,
            arrowcolor=MUTED,
            bordercolor=BG,
            relief="flat",
        )
        style.configure(
            "Horizontal.TScrollbar",
            background=CARD_ALT,
            troughcolor=CMD_BG,
            arrowcolor=MUTED,
            bordercolor=BG,
            relief="flat",
        )
        style.configure("TPanedwindow", background=BG)
        style.configure("Sash", sashthickness=5, gripcount=0)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _make_btn(self, parent, text, command, bg=CARD_ALT, fg=TEXT, active_bg=EDGE, bold=False, padx=12, pady=5):
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=active_bg,
            activeforeground=fg,
            disabledforeground=MUTED,
            relief="flat",
            borderwidth=0,
            padx=padx,
            pady=pady,
            font=("Segoe UI", 9, "bold" if bold else "normal"),
            cursor="hand2",
        )

    def _make_entry(self, parent, textvariable, width=16):
        return tk.Entry(
            parent,
            textvariable=textvariable,
            width=width,
            bg=CMD_BG,
            fg=TEXT,
            disabledbackground=PANEL,
            disabledforeground=MUTED,
            insertbackground=ACCENT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=EDGE,
            highlightcolor=ACCENT,
            font=("Segoe UI", 9),
        )

    def _build_ui(self):
        # 1. Top Header & Server Controls
        top = tk.Frame(self.root, bg=PANEL, highlightthickness=1, highlightbackground=EDGE)
        top.pack(fill="x", padx=12, pady=(10, 8))

        title_row = tk.Frame(top, bg=PANEL)
        title_row.pack(fill="x", padx=14, pady=(10, 6))

        tk.Label(
            title_row,
            text="NEON SLITHER",
            bg=PANEL,
            fg=ACCENT,
            font=("Segoe UI", 14, "bold"),
        ).pack(side="left")
        tk.Label(
            title_row,
            text=" · SERVER CONTROL PANEL",
            bg=PANEL,
            fg=TEXT,
            font=("Segoe UI", 12, "bold"),
        ).pack(side="left")

        self.status_badge = tk.Label(
            title_row,
            textvariable=self.status_badge_text,
            bg=RED_DARK,
            fg=RED,
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=3,
        )
        self.status_badge.pack(side="left", padx=(14, 0))

        # Action buttons right side
        self.btn_stop = self._make_btn(
            title_row, "■ Dừng Server", self.stop_server, bg=RED_DARK, fg=RED, active_bg="#552236", bold=True, padx=14, pady=5
        )
        self.btn_stop.pack(side="right", padx=(6, 0))
        self.btn_stop.configure(state="disabled")

        self.btn_start = self._make_btn(
            title_row, "▶ Khởi động Server", self.start_server, bg=ACCENT, fg=BG, active_bg="#73F2C4", bold=True, padx=14, pady=5
        )
        self.btn_start.pack(side="right", padx=(6, 0))

        # Config strip
        cfg_row = tk.Frame(top, bg=PANEL)
        cfg_row.pack(fill="x", padx=14, pady=(2, 10))

        tk.Label(cfg_row, text="Host:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        self.entry_host = self._make_entry(cfg_row, self.var_host, width=15)
        self.entry_host.pack(side="left", padx=(4, 12), ipady=3)

        tk.Label(cfg_row, text="Port:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        self.entry_port = self._make_entry(cfg_row, self.var_port, width=7)
        self.entry_port.pack(side="left", padx=(4, 12), ipady=3)

        tk.Label(cfg_row, text="CSDL:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        self.combo_db = ttk.Combobox(cfg_row, textvariable=self.var_db_mode, values=["sqlite", "mysql"], state="readonly", width=9)
        self.combo_db.pack(side="left", padx=(4, 14))
        self.combo_db.bind("<<ComboboxSelected>>", lambda _e: self._on_db_mode_changed())

        tk.Label(cfg_row, text="Database tự động kết nối:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        tk.Label(
            cfg_row,
            textvariable=self.kpi_db,
            bg=CARD,
            fg=ACCENT,
            font=("Consolas", 9, "bold"),
            padx=10,
            pady=3,
        ).pack(side="left", padx=(6, 0))

        # 2. KPI Cards Strip
        kpi_frame = tk.Frame(self.root, bg=BG)
        kpi_frame.pack(fill="x", padx=12, pady=(0, 8))
        for i in range(5):
            kpi_frame.columnconfigure(i, weight=1, uniform="kpi")

        self._make_kpi_card(kpi_frame, 0, "THỜI GIAN HOẠT ĐỘNG", self.kpi_uptime, ACCENT)
        self._make_kpi_card(kpi_frame, 1, "KẾT NỐI & ONLINE", self.kpi_conns, BLUE)
        self._make_kpi_card(kpi_frame, 2, "PHÒNG ĐANG MỞ", self.kpi_rooms, PURPLE)
        self._make_kpi_card(kpi_frame, 3, f"TICK ({TICK_RATE}Hz / {SNAPSHOT_RATE}Hz)", self.kpi_tick, GOLD)
        self._make_kpi_card(kpi_frame, 4, "CƠ SỞ DỮ LIỆU", self.kpi_db, TEXT)

        # 3. Main Tabbed Notebook
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=12, pady=(0, 10))

        self.tab_log = tk.Frame(self.notebook, bg=BG)
        self.tab_players = tk.Frame(self.notebook, bg=BG)
        self.tab_db = tk.Frame(self.notebook, bg=BG)
        self.tab_live = tk.Frame(self.notebook, bg=BG)

        self.notebook.add(self.tab_log, text="  >_ Nhật ký Server (CMD)  ")
        self.notebook.add(self.tab_players, text="  Quản lý Người chơi  ")
        self.notebook.add(self.tab_db, text="  Dữ liệu Database (Toàn bộ bảng)  ")
        self.notebook.add(self.tab_live, text="  Phòng & Trực tuyến  ")

        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        self._build_log_tab()
        self._build_players_tab()
        self._build_db_tab()
        self._build_live_tab()

    def _make_kpi_card(self, parent, col, title, var, accent_color):
        card = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=EDGE, padx=12, pady=8)
        padx = (0, 6) if col < 4 else (0, 0)
        card.grid(row=0, column=col, sticky="nsew", padx=padx)
        tk.Label(card, text=title, bg=CARD, fg=MUTED, font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x")
        tk.Label(card, textvariable=var, bg=CARD, fg=accent_color, font=("Segoe UI", 11, "bold"), anchor="w").pack(
            fill="x", pady=(3, 0)
        )

    # ------------------------------------------------------------------
    # Tab 1: CMD Server Log
    # ------------------------------------------------------------------
    def _build_log_tab(self):
        toolbar = tk.Frame(self.tab_log, bg=PANEL, highlightthickness=1, highlightbackground=EDGE, padx=10, pady=8)
        toolbar.pack(fill="x", pady=(8, 6))

        tk.Label(toolbar, text="Lọc lỗi / sự kiện:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        self.combo_event_filter = ttk.Combobox(
            toolbar,
            textvariable=self.var_event_filter,
            values=[label for _key, label in EVENT_FILTER_PRESETS],
            state="readonly",
            width=39,
            font=("Segoe UI", 9),
        )
        self.combo_event_filter.pack(side="left", padx=(6, 12))
        self.combo_event_filter.bind("<<ComboboxSelected>>", lambda _e: self._rerender_log())

        tk.Checkbutton(
            toolbar,
            text="Ẩn log STATUS (5s)",
            variable=self.var_hide_status,
            command=self._rerender_log,
            bg=PANEL,
            fg=TEXT,
            selectcolor=CARD,
            activebackground=PANEL,
            activeforeground=ACCENT,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 10))

        tk.Checkbutton(
            toolbar,
            text="Tự cuộn cuối",
            variable=self.var_autoscroll,
            bg=PANEL,
            fg=TEXT,
            selectcolor=CARD,
            activebackground=PANEL,
            activeforeground=ACCENT,
            font=("Segoe UI", 9),
        ).pack(side="left", padx=(0, 12))

        self.event_summary_badge = tk.Label(
            toolbar,
            textvariable=self.event_summary_var,
            bg=CARD,
            fg=MUTED,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=3,
            cursor="hand2",
        )
        self.event_summary_badge.pack(side="left")
        self.event_summary_badge.bind("<Button-1>", lambda _e: self._toggle_all_errors_filter())

        self._make_btn(toolbar, "Xuất .log", self._export_log, padx=10, pady=4).pack(side="right", padx=(6, 0))
        self._make_btn(toolbar, "Sao chép", self._copy_log, padx=10, pady=4).pack(side="right", padx=(6, 0))
        self._make_btn(toolbar, "Xóa màn hình", self._clear_log, bg=RED_DARK, fg=RED, active_bg="#552236", padx=10, pady=4).pack(
            side="right"
        )

        # Terminal text widget
        term_wrap = tk.Frame(self.tab_log, bg=CMD_BG, highlightthickness=1, highlightbackground=EDGE)
        term_wrap.pack(fill="both", expand=True)

        yscroll = ttk.Scrollbar(term_wrap, orient="vertical")
        yscroll.pack(side="right", fill="y")

        self.log_text = tk.Text(
            term_wrap,
            bg=CMD_BG,
            fg=CMD_FG,
            insertbackground=ACCENT,
            selectbackground=ROW_SELECT,
            selectforeground=TEXT,
            font=("Consolas", 10),
            relief="flat",
            wrap="word",
            padx=12,
            pady=10,
            state="disabled",
            yscrollcommand=yscroll.set,
        )
        self.log_text.pack(fill="both", expand=True)
        yscroll.configure(command=self.log_text.yview)

        self.log_text.tag_configure("INFO", foreground=CMD_FG)
        self.log_text.tag_configure("HIGHLIGHT", foreground=ACCENT)
        self.log_text.tag_configure("STATUS", foreground="#688299")
        self.log_text.tag_configure("DEATH", foreground="#FFAC67")
        self.log_text.tag_configure("ADMIN", foreground=PURPLE)
        self.log_text.tag_configure("MUTED", foreground=MUTED)
        self.log_text.tag_configure("WARNING", foreground=GOLD)
        self.log_text.tag_configure("ERROR", foreground=RED)
        self.log_text.tag_configure("CRITICAL", foreground="#FF5C8A", background="#36111F", font=("Consolas", 10, "bold"))
        self.log_text.tag_configure("CMD_IN", foreground="#FFFFFF", font=("Consolas", 10, "bold"))
        self.log_text.tag_configure("CMD_OUT", foreground=BLUE)
        self.log_text.tag_configure("EMPTY_HINT", foreground=MUTED, font=("Segoe UI", 10, "italic"))

        # Interactive CMD input bar
        cmd_bar = tk.Frame(self.tab_log, bg=PANEL, highlightthickness=1, highlightbackground=EDGE, padx=10, pady=7)
        cmd_bar.pack(fill="x", pady=(6, 0))

        tk.Label(cmd_bar, text="server>", bg=PANEL, fg=ACCENT, font=("Consolas", 10, "bold")).pack(side="left", padx=(2, 8))

        self.var_cmd = tk.StringVar(value="")
        self.cmd_entry = tk.Entry(
            cmd_bar,
            textvariable=self.var_cmd,
            bg=CMD_BG,
            fg="#FFFFFF",
            insertbackground=ACCENT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=EDGE,
            highlightcolor=ACCENT,
            font=("Consolas", 10),
        )
        self.cmd_entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.cmd_entry.bind("<Return>", lambda _e: self._run_console_command())
        self.cmd_entry.bind("<Up>", self._cmd_history_up)
        self.cmd_entry.bind("<Down>", self._cmd_history_down)

        self._make_btn(cmd_bar, "Gửi lệnh", self._run_console_command, bg=ACCENT, fg=BG, active_bg="#73F2C4", bold=True, padx=12, pady=4).pack(
            side="left", padx=(8, 4)
        )
        self._make_btn(cmd_bar, "status", lambda: self._run_console_command("status"), padx=9, pady=4).pack(side="left", padx=2)
        self._make_btn(cmd_bar, "rooms", lambda: self._run_console_command("rooms"), padx=9, pady=4).pack(side="left", padx=2)
        self._make_btn(cmd_bar, "help", lambda: self._run_console_command("help"), padx=9, pady=4).pack(side="left", padx=2)

        self._append_local_console(
            "Neon Slither Server Console sẵn sàng. Gõ 'help' để xem các lệnh (status | rooms | players | kick <username> | start | stop | clear).",
            tag="CMD_OUT",
        )

    def _current_event_filter_key(self):
        return EVENT_FILTER_LABEL_TO_KEY.get(self.var_event_filter.get(), "ALL")

    def _toggle_all_errors_filter(self):
        next_key = "ALL" if self._current_event_filter_key() == "ALL_ERRORS" else "ALL_ERRORS"
        self.var_event_filter.set(EVENT_FILTER_KEY_TO_LABEL[next_key])
        self._rerender_log()

    def _update_event_summary(self):
        critical = 0
        errors = 0
        warnings = 0
        for tag, _text in self.log_buffer:
            if tag == "CRITICAL":
                critical += 1
            elif tag == "ERROR":
                errors += 1
            elif tag == "WARNING":
                warnings += 1
        if critical > 0:
            self.event_summary_var.set(f"{critical} nghiêm trọng · {errors} lỗi · {warnings} cảnh báo")
            self.event_summary_badge.configure(bg=RED_DARK, fg="#FF5C8A")
        elif errors > 0:
            self.event_summary_var.set(f"{errors} lỗi · {warnings} cảnh báo")
            self.event_summary_badge.configure(bg=RED_DARK, fg=RED)
        elif warnings > 0:
            self.event_summary_var.set(f"0 lỗi · {warnings} cảnh báo")
            self.event_summary_badge.configure(bg="#362C15", fg=GOLD)
        else:
            self.event_summary_var.set("0 lỗi · 0 cảnh báo")
            self.event_summary_badge.configure(bg=CARD, fg=MUTED)

    def _append_local_console(self, message, tag="CMD_OUT"):
        self.log_buffer.append((tag, message))
        self._update_event_summary()
        if self._log_matches_filter(tag, message):
            self._insert_log_line(tag, message)

    def _log_matches_filter(self, tag, text):
        return event_matches_filter(
            self._current_event_filter_key(),
            tag,
            text,
            hide_status=self.var_hide_status.get(),
        )

    def _insert_log_line(self, tag, text):
        self.log_text.configure(state="normal")
        if self._log_showing_empty_hint:
            self.log_text.delete("1.0", "end")
            self._log_showing_empty_hint = False
        self.log_text.insert("end", text + "\n", tag)
        # Keep widget line count bounded
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 3200:
            self.log_text.delete("1.0", f"{line_count - 3000}.0")
        if self.var_autoscroll.get():
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _rerender_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self._log_showing_empty_hint = False
        matched = 0
        for tag, text in self.log_buffer:
            if self._log_matches_filter(tag, text):
                self.log_text.insert("end", text + "\n", tag)
                matched += 1
        if matched == 0 and self._current_event_filter_key() != "ALL":
            label = self.var_event_filter.get()
            self.log_text.insert("end", f'— Không có sự kiện nào khớp với bộ lọc: "{label}" —\n', "EMPTY_HINT")
            self._log_showing_empty_hint = True
        if self.var_autoscroll.get():
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self):
        self.log_buffer.clear()
        self._update_event_summary()
        self._rerender_log()

    def _copy_log(self):
        content = "" if self._log_showing_empty_hint else self.log_text.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self._append_local_console("[GUI] Đã sao chép toàn bộ nội dung log hiện tại vào clipboard.", tag="CMD_OUT")

    def _export_log(self):
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="Xuất nhật ký Server",
            defaultextension=".log",
            initialfile="server_export.log",
            filetypes=[("Log files", "*.log"), ("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            content = "" if self._log_showing_empty_hint else self.log_text.get("1.0", "end-1c")
            Path(path).write_text(content, encoding="utf-8")
            self._append_local_console(f"[GUI] Đã xuất log ra file: {path}", tag="CMD_OUT")
        except OSError as exc:
            messagebox.showerror("Lỗi xuất log", str(exc), parent=self.root)

    def _cmd_history_up(self, _event):
        if not self.cmd_history:
            return "break"
        self.cmd_history_idx = max(0, self.cmd_history_idx - 1) if self.cmd_history_idx >= 0 else len(self.cmd_history) - 1
        self.var_cmd.set(self.cmd_history[self.cmd_history_idx])
        self.cmd_entry.icursor("end")
        return "break"

    def _cmd_history_down(self, _event):
        if not self.cmd_history or self.cmd_history_idx < 0:
            return "break"
        self.cmd_history_idx += 1
        if self.cmd_history_idx >= len(self.cmd_history):
            self.cmd_history_idx = -1
            self.var_cmd.set("")
        else:
            self.var_cmd.set(self.cmd_history[self.cmd_history_idx])
            self.cmd_entry.icursor("end")
        return "break"

    def _run_console_command(self, preset=None):
        command = (preset if preset is not None else self.var_cmd.get()).strip()
        if preset is None:
            self.var_cmd.set("")
        if not command:
            return
        self.cmd_history.append(command)
        self.cmd_history_idx = -1
        self._append_local_console(f"server> {command}", tag="CMD_IN")

        lower = command.lower()
        if lower == "clear":
            self._clear_log()
            return
        if lower == "help":
            self._append_local_console(
                "Các lệnh hỗ trợ:\n"
                "  status           - Xem trạng thái kết nối, tick_ms và danh sách phòng (JSON)\n"
                "  rooms            - Xem chi tiết các phòng đang mở (JSON)\n"
                "  players          - Xem danh sách người chơi đang online\n"
                "  kick <username>  - Ngắt kết nối người chơi đang online\n"
                "  start            - Khởi động Server\n"
                "  stop             - Dừng Server an toàn\n"
                "  clear            - Xóa màn hình log",
                tag="CMD_OUT",
            )
            return
        if lower == "start":
            self.start_server()
            return
        if lower == "stop":
            self.stop_server()
            return
        if not self._is_server_running():
            self._append_local_console("Server đang dừng. Dùng lệnh 'start' hoặc bấm nút Khởi động Server.", tag="WARNING")
            return
        if lower in ("status", "rooms"):
            self._append_local_console(json.dumps(self.server.status(), ensure_ascii=False, indent=2), tag="CMD_OUT")
        elif lower == "players":
            snap = self.server.online_snapshot()
            if not snap["users"]:
                self._append_local_console("Hiện không có người chơi nào online.", tag="CMD_OUT")
            else:
                lines = [
                    f"  #{u['id']} {u['username']} ({u['display_name']}) | {u['address']} | {u['room']}"
                    for u in snap["users"]
                ]
                self._append_local_console("Người chơi online:\n" + "\n".join(lines), tag="CMD_OUT")
        elif lower.startswith("kick "):
            target = command[5:].strip()
            if not target:
                self._append_local_console("Cú pháp: kick <username>", tag="WARNING")
            elif self.server.kick_username(target):
                self._append_local_console(f"Đã ngắt kết nối người chơi '{target}'.", tag="ADMIN")
            else:
                self._append_local_console(f"Không tìm thấy người chơi online '{target}'.", tag="WARNING")
        else:
            self._append_local_console("Lệnh không hợp lệ. Gõ 'help' để xem danh sách lệnh.", tag="WARNING")

    # ------------------------------------------------------------------
    # Tab 2: Player CRUD Management
    # ------------------------------------------------------------------
    def _build_players_tab(self):
        toolbar = tk.Frame(self.tab_players, bg=PANEL, highlightthickness=1, highlightbackground=EDGE, padx=10, pady=8)
        toolbar.pack(fill="x", pady=(8, 6))

        tk.Label(toolbar, text="Tìm kiếm:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        search_entry = self._make_entry(toolbar, self.var_player_search, width=28)
        search_entry.pack(side="left", padx=(6, 12), ipady=3)
        self.var_player_search.trace_add("write", lambda *_: self._render_players_tree())

        self._make_btn(
            toolbar, "+ Thêm người chơi", self.add_player_dialog, bg=ACCENT, fg=BG, active_bg="#73F2C4", bold=True, padx=12, pady=5
        ).pack(side="left", padx=(0, 6))
        self._make_btn(
            toolbar, "✎ Sửa người chơi", self.edit_selected_player, bg=BLUE_DARK, fg=BLUE, active_bg="#1E4B68", bold=True, padx=12, pady=5
        ).pack(side="left", padx=(0, 6))
        self._make_btn(
            toolbar, "✕ Xoá người chơi", self.delete_selected_player, bg=RED_DARK, fg=RED, active_bg="#552236", bold=True, padx=12, pady=5
        ).pack(side="left", padx=(0, 6))
        self._make_btn(
            toolbar, "⚡ Kick Online", self.kick_selected_player, bg="#362C15", fg=GOLD, active_bg="#4D3E1C", bold=True, padx=12, pady=5
        ).pack(side="left", padx=(0, 6))
        self._make_btn(toolbar, "↻ Làm mới", self.refresh_players, padx=10, pady=5).pack(side="right")

        # Treeview container
        table_wrap = tk.Frame(self.tab_players, bg=PANEL, highlightthickness=1, highlightbackground=EDGE)
        table_wrap.pack(fill="both", expand=True)

        yscroll = ttk.Scrollbar(table_wrap, orient="vertical")
        xscroll = ttk.Scrollbar(table_wrap, orient="horizontal")
        yscroll.pack(side="right", fill="y")
        xscroll.pack(side="bottom", fill="x")

        cols = ("id", "online", "username", "display_name", "skin_color", "highest_score", "created_at")
        self.players_tree = ttk.Treeview(
            table_wrap,
            columns=cols,
            show="headings",
            selectmode="browse",
            yscrollcommand=yscroll.set,
            xscrollcommand=xscroll.set,
        )
        self.players_tree.pack(fill="both", expand=True)
        yscroll.configure(command=self.players_tree.yview)
        xscroll.configure(command=self.players_tree.xview)

        headers = {
            "id": ("ID", 70, "center"),
            "online": ("Trạng thái", 110, "center"),
            "username": ("Tài khoản (username)", 180, "w"),
            "display_name": ("Tên hiển thị", 200, "w"),
            "skin_color": ("Skin màu", 180, "w"),
            "highest_score": ("Điểm cao nhất", 130, "e"),
            "created_at": ("Ngày tạo", 190, "center"),
        }
        for col, (label, width, anchor) in headers.items():
            self.players_tree.heading(col, text=label, command=lambda c=col: self._sort_players(c))
            self.players_tree.column(col, width=width, minwidth=60, anchor=anchor)

        self.players_tree.tag_configure("even", background=ROW_EVEN)
        self.players_tree.tag_configure("odd", background=ROW_ODD)
        self.players_tree.tag_configure("online_even", background=ROW_EVEN, foreground=ACCENT)
        self.players_tree.tag_configure("online_odd", background=ROW_ODD, foreground=ACCENT)

        self.players_tree.bind("<Double-1>", lambda _e: self.edit_selected_player())
        self.players_tree.bind("<Delete>", lambda _e: self.delete_selected_player())

        # Right-click context menu
        self.player_menu = tk.Menu(self.root, tearoff=0, bg=CARD, fg=TEXT, activebackground=ROW_SELECT, activeforeground=ACCENT)
        self.player_menu.add_command(label="✎ Sửa người chơi", command=self.edit_selected_player)
        self.player_menu.add_command(label="✕ Xoá người chơi", command=self.delete_selected_player)
        self.player_menu.add_separator()
        self.player_menu.add_command(label="⚡ Kick khỏi Server", command=self.kick_selected_player)
        self.player_menu.add_command(label="Sao chép tài khoản", command=self._copy_selected_username)
        self.players_tree.bind("<Button-3>", self._show_player_context_menu)

        self.players_footer_var = tk.StringVar(value="Tổng: 0 người chơi")
        tk.Label(
            self.tab_players,
            textvariable=self.players_footer_var,
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(fill="x", pady=(6, 0))

    def _show_player_context_menu(self, event):
        item = self.players_tree.identify_row(event.y)
        if item:
            self.players_tree.selection_set(item)
            self.player_menu.tk_popup(event.x_root, event.y_root)

    def _selected_player_record(self):
        sel = self.players_tree.selection()
        if not sel:
            return None
        uid = int(sel[0])
        return next((u for u in self._players_cache if u["id"] == uid), None)

    def _copy_selected_username(self):
        user = self._selected_player_record()
        if not user:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(user["username"])

    def _sort_players(self, col):
        cur_col, desc = self._player_sort
        self._player_sort = (col, not desc if cur_col == col else False)
        self._render_players_tree()

    def refresh_players(self):
        if not self.db:
            self._players_cache = []
            self._render_players_tree()
            return
        try:
            self._players_cache = self.db.list_users()
        except Exception as exc:
            LOG.error("Không thể tải danh sách người chơi: %s", exc)
            return
        self._render_players_tree()

    def _render_players_tree(self):
        online_ids = self.server.online_snapshot()["online_ids"] if self._is_server_running() else set()
        selected = self.players_tree.selection()
        selected_id = selected[0] if selected else None

        kw = self.var_player_search.get().strip().lower()
        rows = []
        for u in self._players_cache:
            if kw:
                hay = f"{u['id']} {u['username']} {u['display_name']} {u['skin_color']}".lower()
                if kw not in hay:
                    continue
            rows.append({**u, "online": 1 if u["id"] in online_ids else 0})

        sort_col, desc = self._player_sort

        def sort_key(item):
            val = item.get(sort_col)
            if sort_col in ("id", "highest_score", "online"):
                return int(val or 0)
            return str(val or "").lower()

        rows.sort(key=sort_key, reverse=desc)

        self.players_tree.delete(*self.players_tree.get_children())
        for idx, u in enumerate(rows):
            is_online = bool(u["online"])
            status_label = "● Online" if is_online else "Offline"
            skin_text = SKIN_LABELS.get(u["skin_color"], u["skin_color"])
            tag = ("online_even" if idx % 2 == 0 else "online_odd") if is_online else ("even" if idx % 2 == 0 else "odd")
            self.players_tree.insert(
                "",
                "end",
                iid=str(u["id"]),
                values=(u["id"], status_label, u["username"], u["display_name"], skin_text, u["highest_score"], u["created_at"]),
                tags=(tag,),
            )

        if selected_id and self.players_tree.exists(selected_id):
            self.players_tree.selection_set(selected_id)

        online_count = sum(1 for u in self._players_cache if u["id"] in online_ids)
        self.players_footer_var.set(
            f"Hiển thị {len(rows)} / {len(self._players_cache)} người chơi  ·  Đang online: {online_count}  (Nhấp đúp vào dòng để sửa nhanh)"
        )

    def add_player_dialog(self):
        if not self._ensure_db_ready():
            return

        def submit(data):
            created = self.db.admin_create_user(
                username=data["username"],
                password=data["password"],
                display_name=data["display_name"],
                skin_color=data["skin_color"],
                highest_score=data["highest_score"],
            )
            LOG.info(
                "ADMIN_ADD_USER id=%s username=%s display_name=%s skin=%s score=%s",
                created["id"],
                created["username"],
                created["display_name"],
                created["skin_color"],
                created["highest_score"],
            )
            return created

        dlg = PlayerDialog(self.root, "Thêm người chơi mới", user=None, on_submit=submit)
        self.root.wait_window(dlg)
        if dlg.result:
            self.refresh_players()
            self.refresh_db_tables()

    def edit_selected_player(self):
        if not self._ensure_db_ready():
            return
        user = self._selected_player_record()
        if not user:
            messagebox.showinfo("Chưa chọn người chơi", "Vui lòng chọn một người chơi trong danh sách để sửa.", parent=self.root)
            return

        def submit(data):
            updated = self.db.admin_update_user(
                uid=user["id"],
                username=data["username"],
                display_name=data["display_name"],
                skin_color=data["skin_color"],
                highest_score=data["highest_score"],
                new_password=data["password"],
            )
            if self._is_server_running():
                self.server.sync_online_user(updated)
            pw_note = " (đã đổi mật khẩu)" if data["password"] else ""
            LOG.info(
                "ADMIN_EDIT_USER id=%s username=%s display_name=%s skin=%s score=%s%s",
                updated["id"],
                updated["username"],
                updated["display_name"],
                updated["skin_color"],
                updated["highest_score"],
                pw_note,
            )
            return updated

        dlg = PlayerDialog(self.root, f"Sửa người chơi #{user['id']} ({user['username']})", user=user, on_submit=submit)
        self.root.wait_window(dlg)
        if dlg.result:
            self.refresh_players()
            self.refresh_db_tables()

    def delete_selected_player(self):
        if not self._ensure_db_ready():
            return
        user = self._selected_player_record()
        if not user:
            messagebox.showinfo("Chưa chọn người chơi", "Vui lòng chọn một người chơi trong danh sách để xoá.", parent=self.root)
            return

        try:
            impact = self.db.get_user_delete_impact(user["id"])
        except Exception as exc:
            messagebox.showerror("Lỗi cơ sở dữ liệu", str(exc), parent=self.root)
            return

        is_online = self._is_server_running() and (user["id"] in self.server.online_snapshot()["online_ids"])
        details = [
            f"Bạn có chắc chắn muốn xoá người chơi này?",
            f"",
            f"• ID: #{user['id']}",
            f"• Tài khoản: {user['username']}",
            f"• Tên hiển thị: {user['display_name']}",
        ]
        if is_online:
            details.append("• Trạng thái: ĐANG ONLINE (sẽ bị ngắt kết nối ngay lập tức)")
        if impact["rooms"] or impact["matches"]:
            details.append(
                f"• Dữ liệu liên quan sẽ bị xoá theo ràng buộc khóa ngoại: {impact['rooms']} phòng, {impact['matches']} lịch sử trận đấu."
            )
        details.append("\nHành động này không thể hoàn tác!")

        if not messagebox.askyesno("Xác nhận xoá người chơi", "\n".join(details), icon="warning", parent=self.root):
            return

        try:
            if self._is_server_running():
                self.server.kick_user_id(user["id"], revoke_token=True)
                time.sleep(0.05)
            deleted = self.db.admin_delete_user(user["id"])
            LOG.info(
                "ADMIN_DELETE_USER id=%s username=%s rooms_removed=%d matches_removed=%d",
                deleted["id"],
                deleted["username"],
                deleted["deleted_rooms"],
                deleted["deleted_matches"],
            )
        except Exception as exc:
            messagebox.showerror("Không thể xoá người chơi", str(exc), parent=self.root)
            return

        self.refresh_players()
        self.refresh_db_tables()
        self._refresh_live_tab()

    def kick_selected_player(self):
        user = self._selected_player_record()
        if not user:
            messagebox.showinfo("Chưa chọn người chơi", "Vui lòng chọn một người chơi để Kick.", parent=self.root)
            return
        if not self._is_server_running():
            messagebox.showinfo("Server đang dừng", "Server hiện chưa chạy.", parent=self.root)
            return
        if self.server.kick_user_id(user["id"], revoke_token=False):
            self.refresh_players()
            self._refresh_live_tab()
        else:
            messagebox.showinfo("Không online", f"Người chơi '{user['username']}' hiện không kết nối tới server.", parent=self.root)

    # ------------------------------------------------------------------
    # Tab 3: Full Database Table Viewer
    # ------------------------------------------------------------------
    def _build_db_tab(self):
        body = ttk.Panedwindow(self.tab_db, orient="horizontal")
        body.pack(fill="both", expand=True, pady=(8, 0))

        # Left sidebar: table list
        sidebar = tk.Frame(body, bg=PANEL, highlightthickness=1, highlightbackground=EDGE, width=240)
        sidebar.pack_propagate(False)
        body.add(sidebar, weight=0)

        tk.Label(
            sidebar,
            text="DANH SÁCH BẢNG",
            bg=PANEL,
            fg=ACCENT,
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            padx=12,
            pady=10,
        ).pack(fill="x")

        self.db_info_label = tk.Label(
            sidebar,
            textvariable=self.kpi_db,
            bg=CARD,
            fg=BLUE,
            font=("Consolas", 9),
            anchor="w",
            justify="left",
            wraplength=210,
            padx=10,
            pady=8,
        )
        self.db_info_label.pack(fill="x", padx=10, pady=(0, 8))

        self.tables_tree = ttk.Treeview(sidebar, columns=("table", "count"), show="headings", selectmode="browse")
        self.tables_tree.heading("table", text="Tên bảng")
        self.tables_tree.heading("count", text="Dòng")
        self.tables_tree.column("table", width=155, anchor="w")
        self.tables_tree.column("count", width=60, anchor="e")
        self.tables_tree.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.tables_tree.bind("<<TreeviewSelect>>", self._on_table_selected)

        tk.Checkbutton(
            sidebar,
            text="Tự động làm mới (3s)",
            variable=self.var_db_autorefresh,
            bg=PANEL,
            fg=TEXT,
            selectcolor=CARD,
            activebackground=PANEL,
            activeforeground=ACCENT,
            font=("Segoe UI", 9),
        ).pack(anchor="w", padx=10, pady=(0, 6))

        self._make_btn(
            sidebar, "↻ Tải lại toàn bộ bảng", lambda: self.refresh_db_tables(), bg=BLUE_DARK, fg=BLUE, active_bg="#1F4863", bold=True
        ).pack(fill="x", padx=10, pady=(0, 10))

        # Right main pane: table data + row inspector
        right = tk.Frame(body, bg=BG)
        body.add(right, weight=1)

        toolbar = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=EDGE, padx=10, pady=8)
        toolbar.pack(fill="x", padx=(8, 0), pady=(0, 6))

        self.db_table_title_var = tk.StringVar(value="Chưa chọn bảng")
        tk.Label(toolbar, textvariable=self.db_table_title_var, bg=PANEL, fg=ACCENT, font=("Segoe UI", 10, "bold")).pack(
            side="left", padx=(0, 14)
        )

        tk.Label(toolbar, text="Tìm trong bảng:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        db_search = self._make_entry(toolbar, self.var_db_search, width=24)
        db_search.pack(side="left", padx=(6, 10), ipady=3)
        self.var_db_search.trace_add("write", lambda *_: self._render_db_rows())

        tk.Checkbutton(
            toolbar,
            text="Rút gọn password_hash",
            variable=self.var_db_compact_hash,
            command=self._render_db_rows,
            bg=PANEL,
            fg=MUTED,
            selectcolor=CARD,
            activebackground=PANEL,
            activeforeground=TEXT,
            font=("Segoe UI", 9),
        ).pack(side="left")

        self._make_btn(toolbar, "Xuất CSV", self._export_current_table_csv, padx=10, pady=4).pack(side="right", padx=(6, 0))
        self._make_btn(toolbar, "↻ Làm mới bảng", self._reload_selected_table, padx=10, pady=4).pack(side="right")

        # Split table view + row detail inspector
        right_split = ttk.Panedwindow(right, orient="vertical")
        right_split.pack(fill="both", expand=True, padx=(8, 0))

        grid_wrap = tk.Frame(right_split, bg=PANEL, highlightthickness=1, highlightbackground=EDGE)
        right_split.add(grid_wrap, weight=4)

        yscroll = ttk.Scrollbar(grid_wrap, orient="vertical")
        xscroll = ttk.Scrollbar(grid_wrap, orient="horizontal")
        yscroll.pack(side="right", fill="y")
        xscroll.pack(side="bottom", fill="x")

        self.db_tree = ttk.Treeview(
            grid_wrap,
            show="headings",
            selectmode="browse",
            yscrollcommand=yscroll.set,
            xscrollcommand=xscroll.set,
        )
        self.db_tree.pack(fill="both", expand=True)
        yscroll.configure(command=self.db_tree.yview)
        xscroll.configure(command=self.db_tree.xview)

        self.db_tree.tag_configure("even", background=ROW_EVEN)
        self.db_tree.tag_configure("odd", background=ROW_ODD)
        self.db_tree.bind("<<TreeviewSelect>>", self._on_db_row_selected)

        # Row detail inspector
        inspector_wrap = tk.Frame(right_split, bg=PANEL, highlightthickness=1, highlightbackground=EDGE)
        right_split.add(inspector_wrap, weight=1)

        tk.Label(
            inspector_wrap,
            text="CHI TIẾT BẢN GHI ĐANG CHỌN",
            bg=PANEL,
            fg=MUTED,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
            padx=10,
            pady=4,
        ).pack(fill="x")

        insp_scroll = ttk.Scrollbar(inspector_wrap, orient="vertical")
        insp_scroll.pack(side="right", fill="y")
        self.db_inspector = tk.Text(
            inspector_wrap,
            height=6,
            bg=CMD_BG,
            fg=TEXT,
            font=("Consolas", 9),
            relief="flat",
            wrap="word",
            padx=10,
            pady=6,
            state="disabled",
            yscrollcommand=insp_scroll.set,
        )
        self.db_inspector.pack(fill="both", expand=True)
        insp_scroll.configure(command=self.db_inspector.yview)

    def refresh_db_tables(self, select_default=False):
        if not self.db:
            self.tables_tree.delete(*self.tables_tree.get_children())
            self.db_tree.delete(*self.db_tree.get_children())
            self.db_table_title_var.set("Chưa kết nối cơ sở dữ liệu")
            return
        try:
            tables = self.db.list_tables()
        except Exception as exc:
            LOG.error("Không thể đọc danh sách bảng CSDL: %s", exc)
            return

        current = self.selected_table
        self.tables_tree.delete(*self.tables_tree.get_children())
        for name, count in tables:
            self.tables_tree.insert("", "end", iid=name, values=(name, count))

        valid_names = [t[0] for t in tables]
        if current in valid_names:
            self.tables_tree.selection_set(current)
            self._load_table_data(current)
        elif (select_default or not current) and valid_names:
            first = valid_names[0]
            self.selected_table = first
            self.tables_tree.selection_set(first)
            self._load_table_data(first)

    def _on_table_selected(self, _event=None):
        sel = self.tables_tree.selection()
        if not sel:
            return
        table = sel[0]
        if table != self.selected_table:
            self.selected_table = table
            self._db_sort = (None, False)
            self.var_db_search.set("")
            self._load_table_data(table)

    def _reload_selected_table(self):
        self.refresh_db_tables(select_default=not bool(self.selected_table))

    def _load_table_data(self, table_name):
        if not self.db or not table_name:
            return
        try:
            columns, rows = self.db.read_table(table_name)
        except Exception as exc:
            LOG.error("Không thể đọc bảng '%s': %s", table_name, exc)
            return

        self._db_columns = columns
        self._db_rows = rows

        self.db_tree["columns"] = columns
        for col in columns:
            self.db_tree.heading(col, text=col, command=lambda c=col: self._sort_db_table(c))
            width = self._estimate_col_width(col, columns.index(col), rows)
            anchor = "e" if col in ("id", "user_id", "owner_id", "score", "final_score", "highest_score", "max_length", "capacity", "duration_seconds") else "w"
            self.db_tree.column(col, width=width, minwidth=70, anchor=anchor, stretch=False)

        self._render_db_rows()

    def _estimate_col_width(self, col_name, col_idx, rows):
        if col_name == "password_hash":
            return 260
        max_len = len(col_name)
        for row in rows[:50]:
            val = "" if row[col_idx] is None else str(row[col_idx])
            max_len = max(max_len, min(len(val), 42))
        return max(85, min(320, max_len * 8 + 26))

    def _sort_db_table(self, col):
        cur_col, desc = self._db_sort
        self._db_sort = (col, not desc if cur_col == col else False)
        self._render_db_rows()

    def _render_db_rows(self):
        self.db_tree.delete(*self.db_tree.get_children())
        if not self.selected_table:
            return

        kw = self.var_db_search.get().strip().lower()
        indexed = list(enumerate(self._db_rows))
        if kw:
            indexed = [
                (i, r) for i, r in indexed
                if any(kw in ("" if v is None else str(v)).lower() for v in r)
            ]

        sort_col, desc = self._db_sort
        if sort_col in self._db_columns:
            col_idx = self._db_columns.index(sort_col)

            def key_fn(pair):
                v = pair[1][col_idx]
                if v is None:
                    return (1, 0, "")
                if isinstance(v, (int, float)):
                    return (0, float(v), "")
                s = str(v)
                try:
                    return (0, float(s), "")
                except ValueError:
                    return (0, 0.0, s.lower())

            indexed.sort(key=key_fn, reverse=desc)

        compact = self.var_db_compact_hash.get()
        for row_num, (orig_idx, row) in enumerate(indexed):
            display_vals = []
            for col_name, val in zip(self._db_columns, row):
                if val is None:
                    display_vals.append("NULL")
                elif compact and col_name == "password_hash" and len(str(val)) > 28:
                    s = str(val)
                    display_vals.append(s[:18] + "…" + s[-8:])
                else:
                    display_vals.append(str(val))
            tag = "even" if row_num % 2 == 0 else "odd"
            self.db_tree.insert("", "end", iid=str(orig_idx), values=display_vals, tags=(tag,))

        total = len(self._db_rows)
        shown = len(indexed)
        col_count = len(self._db_columns)
        count_text = f"{shown}/{total} dòng" if shown != total else f"{total} dòng"
        self.db_table_title_var.set(f"Bảng: {self.selected_table}  ({count_text} · {col_count} cột)")
        self._set_inspector_text("Chọn một dòng trong bảng phía trên để xem đầy đủ giá trị từng cột.")

    def _on_db_row_selected(self, _event=None):
        sel = self.db_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._db_rows):
            row = self._db_rows[idx]
            lines = [f"{col:<18} : {'NULL' if val is None else val}" for col, val in zip(self._db_columns, row)]
            self._set_inspector_text("\n".join(lines))

    def _set_inspector_text(self, content):
        self.db_inspector.configure(state="normal")
        self.db_inspector.delete("1.0", "end")
        self.db_inspector.insert("1.0", content)
        self.db_inspector.configure(state="disabled")

    def _export_current_table_csv(self):
        if not self.selected_table or not self._db_columns:
            messagebox.showinfo("Chưa có dữ liệu", "Vui lòng chọn một bảng trước khi xuất CSV.", parent=self.root)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title=f"Xuất bảng {self.selected_table} ra CSV",
            defaultextension=".csv",
            initialfile=f"{self.selected_table}.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(self._db_columns)
                for row in self._db_rows:
                    writer.writerow(["" if v is None else v for v in row])
            messagebox.showinfo("Xuất CSV thành công", f"Đã xuất {len(self._db_rows)} dòng ra:\n{path}", parent=self.root)
        except OSError as exc:
            messagebox.showerror("Lỗi xuất CSV", str(exc), parent=self.root)

    # ------------------------------------------------------------------
    # Tab 4: Live Rooms & Online Users
    # ------------------------------------------------------------------
    def _build_live_tab(self):
        split = ttk.Panedwindow(self.tab_live, orient="vertical")
        split.pack(fill="both", expand=True, pady=(8, 0))

        # Top: Active Rooms
        rooms_panel = tk.Frame(split, bg=PANEL, highlightthickness=1, highlightbackground=EDGE)
        split.add(rooms_panel, weight=1)

        rbar = tk.Frame(rooms_panel, bg=PANEL, padx=10, pady=7)
        rbar.pack(fill="x")
        tk.Label(rbar, text="PHÒNG ĐANG HOẠT ĐỘNG TRÊN SERVER", bg=PANEL, fg=PURPLE, font=("Segoe UI", 9, "bold")).pack(side="left")
        self._make_btn(rbar, "↻ Làm mới", self._refresh_live_tab, padx=10, pady=3).pack(side="right")

        rwrap = tk.Frame(rooms_panel, bg=PANEL)
        rwrap.pack(fill="both", expand=True)
        ry = ttk.Scrollbar(rwrap, orient="vertical")
        ry.pack(side="right", fill="y")
        self.live_rooms_tree = ttk.Treeview(
            rwrap,
            columns=("id", "name", "host", "players", "bots", "status"),
            show="headings",
            yscrollcommand=ry.set,
        )
        self.live_rooms_tree.pack(fill="both", expand=True)
        ry.configure(command=self.live_rooms_tree.yview)
        for col, title, width, anchor in (
            ("id", "ID Phòng", 140, "center"),
            ("name", "Tên phòng", 260, "w"),
            ("host", "Chủ phòng", 180, "w"),
            ("players", "Người chơi", 110, "center"),
            ("bots", "Bot AI", 90, "center"),
            ("status", "Trạng thái", 130, "center"),
        ):
            self.live_rooms_tree.heading(col, text=title)
            self.live_rooms_tree.column(col, width=width, anchor=anchor)
        self.live_rooms_tree.tag_configure("playing", foreground=ACCENT)
        self.live_rooms_tree.tag_configure("waiting", foreground=GOLD)

        # Bottom: Online Users
        users_panel = tk.Frame(split, bg=PANEL, highlightthickness=1, highlightbackground=EDGE)
        split.add(users_panel, weight=1)

        ubar = tk.Frame(users_panel, bg=PANEL, padx=10, pady=7)
        ubar.pack(fill="x")
        tk.Label(ubar, text="NGƯỜI CHƠI ĐANG KẾT NỐI TRỰC TUYẾN", bg=PANEL, fg=BLUE, font=("Segoe UI", 9, "bold")).pack(side="left")
        self._make_btn(
            ubar, "⚡ Kick người chơi đã chọn", self._kick_from_live_tab, bg="#362C15", fg=GOLD, active_bg="#4D3E1C", bold=True, padx=12, pady=3
        ).pack(side="right")

        uwrap = tk.Frame(users_panel, bg=PANEL)
        uwrap.pack(fill="both", expand=True)
        uy = ttk.Scrollbar(uwrap, orient="vertical")
        uy.pack(side="right", fill="y")
        self.live_users_tree = ttk.Treeview(
            uwrap,
            columns=("id", "username", "display_name", "address", "room", "skin", "score"),
            show="headings",
            yscrollcommand=uy.set,
        )
        self.live_users_tree.pack(fill="both", expand=True)
        uy.configure(command=self.live_users_tree.yview)
        for col, title, width, anchor in (
            ("id", "ID", 70, "center"),
            ("username", "Tài khoản", 160, "w"),
            ("display_name", "Tên hiển thị", 180, "w"),
            ("address", "Địa chỉ IP:Port", 170, "center"),
            ("room", "Phòng hiện tại", 240, "w"),
            ("skin", "Skin", 110, "center"),
            ("score", "Điểm cao nhất", 120, "e"),
        ):
            self.live_users_tree.heading(col, text=title)
            self.live_users_tree.column(col, width=width, anchor=anchor)

    def _kick_from_live_tab(self):
        sel = self.live_users_tree.selection()
        if not sel:
            messagebox.showinfo("Chưa chọn người chơi", "Vui lòng chọn một người chơi đang online để Kick.", parent=self.root)
            return
        if not self._is_server_running():
            return
        uid = int(sel[0])
        if self.server.kick_user_id(uid, revoke_token=False):
            self._refresh_live_tab()
            self.refresh_players()

    def _refresh_live_tab(self):
        self.live_rooms_tree.delete(*self.live_rooms_tree.get_children())
        self.live_users_tree.delete(*self.live_users_tree.get_children())
        if not self._is_server_running():
            return
        snap = self.server.online_snapshot()
        for r in snap["rooms"]:
            tag = "playing" if r["status"] == "PLAYING" else "waiting"
            self.live_rooms_tree.insert(
                "",
                "end",
                iid=r["id"],
                values=(r["id"], r["name"], r["host_name"], f"{r['players']} / {r['capacity']}", r["bots"], r["status"]),
                tags=(tag,),
            )
        for u in snap["users"]:
            self.live_users_tree.insert(
                "",
                "end",
                iid=str(u["id"]),
                values=(u["id"], u["username"], u["display_name"], u["address"], u["room"], u["skin_color"], u["highest_score"]),
            )

    # ------------------------------------------------------------------
    # Database & Server Lifecycle
    # ------------------------------------------------------------------
    def _on_db_mode_changed(self):
        if self._is_server_running():
            return
        if self._connect_database(silent=False):
            self.refresh_players()
            self.refresh_db_tables(select_default=True)

    def _connect_database(self, silent=False):
        mode = self.var_db_mode.get().strip().lower()
        db_path = self.db_path or str(ROOT / "data" / "slither.db")
        try:
            self.db = Database(mode, db_path)
            self.kpi_db.set(self.db.connection_summary())
            LOG.info("DATABASE connected: %s", self.db.connection_summary())
            return True
        except Exception as exc:
            self.db = None
            self.kpi_db.set("Lỗi kết nối CSDL")
            msg = f"Không thể mở cơ sở dữ liệu ({mode}): {exc}"
            LOG.error("%s", msg)
            if not silent:
                hint = (
                    "\n\nNếu dùng MySQL, hãy đảm bảo MySQL đang chạy, đã import database/schema_mysql.sql và cấu hình đúng file .env."
                    if mode == "mysql"
                    else ""
                )
                messagebox.showerror("Lỗi kết nối CSDL", msg + hint, parent=self.root)
            return False

    def _ensure_db_ready(self):
        if self.db is not None:
            return True
        return self._connect_database(silent=False)

    def _is_server_running(self):
        return (
            self.server is not None
            and not self.server.stop_event.is_set()
            and self.server_thread is not None
            and self.server_thread.is_alive()
        )

    def _set_controls_state(self, running):
        cfg_state = "disabled" if running else "normal"
        self.entry_host.configure(state=cfg_state)
        self.entry_port.configure(state=cfg_state)
        self.combo_db.configure(state="disabled" if running else "readonly")
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_stop.configure(state="normal" if running else "disabled")

        if running:
            self.status_badge_text.set("● ĐANG CHẠY")
            self.status_badge.configure(bg=ACCENT_DARK, fg=ACCENT)
        else:
            self.status_badge_text.set("● ĐÃ DỪNG")
            self.status_badge.configure(bg=RED_DARK, fg=RED)

    @staticmethod
    def _check_port_available(host, port):
        if port == 0:
            return
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind((host, port))
        finally:
            probe.close()

    def start_server(self):
        if self._is_server_running():
            return
        host = self.var_host.get().strip() or "0.0.0.0"
        try:
            port = int(self.var_port.get().strip())
            if not 0 <= port <= 65535:
                raise ValueError("Port phải nằm trong khoảng 0..65535.")
        except ValueError:
            messagebox.showerror("Cổng không hợp lệ", "Vui lòng nhập số Port hợp lệ (1–65535).", parent=self.root)
            return

        try:
            self._check_port_available(host, port)
        except OSError as exc:
            msg = (
                f"Cổng {host}:{port} đang bị một Server khác chiếm dụng!\n\n"
                f"• Lưu ý: Giao diện này ĐÃ CHẠY SẴN SERVER bên trong, bạn KHÔNG cần mở thêm run_server.bat.\n"
                f"• Hãy tắt cửa sổ run_server.bat (CMD) hoặc Server cũ đang chạy trên cổng {port}, "
                f"rồi bấm '▶ Khởi động Server' lại (hoặc đổi sang cổng khác).\n\n"
                f"Chi tiết lỗi: {exc}"
            )
            LOG.error("Port %s:%s already in use: %s", host, port, exc)
            messagebox.showerror("Cổng mạng đang được sử dụng", msg, parent=self.root)
            return

        if not self._connect_database(silent=False):
            return

        try:
            server = GameServer(self.db, host, port)
        except Exception as exc:
            LOG.error("Không thể khởi tạo GameServer: %s", exc)
            messagebox.showerror("Lỗi khởi tạo Server", str(exc), parent=self.root)
            return

        self.server = server
        self.started_at = time.monotonic()
        self._set_controls_state(True)

        def runner():
            try:
                server.serve_forever()
            except OSError as exc:
                LOG.error("Cannot listen on %s:%s - %s", host, port, exc)
                server.shutdown()
                if not self.closing:
                    self.root.after(0, lambda err=str(exc): self._on_server_failed(err))
            except Exception as exc:
                LOG.exception("Server exited unexpectedly")
                server.shutdown()
                if not self.closing:
                    self.root.after(0, lambda err=str(exc): self._on_server_failed(err))
            finally:
                if not self.closing:
                    self.root.after(0, self._on_server_stopped_ui)

        self.server_thread = threading.Thread(target=runner, daemon=True, name="server-main")
        self.server_thread.start()
        self.refresh_players()
        self.refresh_db_tables(select_default=True)

    def _on_server_failed(self, err):
        self._on_server_stopped_ui()
        messagebox.showerror("Không thể khởi động Server", f"Lỗi lắng nghe cổng mạng:\n{err}", parent=self.root)

    def _on_server_stopped_ui(self):
        if not self._is_server_running():
            self._set_controls_state(False)
            self.started_at = None
            self.kpi_uptime.set("Đã dừng")
            self.kpi_conns.set("0 kết nối · 0 online")
            self.kpi_rooms.set("0 phòng")
            self.kpi_tick.set("0.00 ms")
            self._refresh_live_tab()
            self._render_players_tree()

    def stop_server(self):
        if not self.server:
            return
        srv = self.server
        self.btn_stop.configure(state="disabled")

        def stopper():
            srv.shutdown()
            if not self.closing:
                self.root.after(0, self._on_server_stopped_ui)

        threading.Thread(target=stopper, daemon=True, name="server-stop").start()

    # ------------------------------------------------------------------
    # Periodic Polling & Cleanup
    # ------------------------------------------------------------------
    def _on_tab_changed(self, _event=None):
        current = self.notebook.select()
        if current == str(self.tab_players):
            self.refresh_players()
        elif current == str(self.tab_db):
            self.refresh_db_tables()
        elif current == str(self.tab_live):
            self._refresh_live_tab()

    def _schedule_after(self, key, delay_ms, func):
        if self.closing:
            return
        self._after_ids[key] = self.root.after(delay_ms, func)

    def _cancel_polls(self):
        for job_id in list(self._after_ids.values()):
            try:
                self.root.after_cancel(job_id)
            except tk.TclError:
                pass
        self._after_ids.clear()

    def _schedule_polls(self):
        self._poll_log_queue()
        self._poll_metrics()
        self._poll_db_autorefresh()

    def _poll_log_queue(self):
        if self.closing:
            return
        drained = 0
        while drained < 150:
            try:
                levelno, text = self.log_queue.get_nowait()
            except queue.Empty:
                break
            tag = classify_log_tag(levelno, text)
            self.log_buffer.append((tag, text))
            if self._log_matches_filter(tag, text):
                self._insert_log_line(tag, text)
            drained += 1
        if drained:
            self._update_event_summary()
        self._schedule_after("log", 100, self._poll_log_queue)

    def _poll_metrics(self):
        if self.closing:
            return
        if self._is_server_running():
            snap = self.server.online_snapshot()
            elapsed = int(time.monotonic() - (self.started_at or time.monotonic()))
            hh, rem = divmod(elapsed, 3600)
            mm, ss = divmod(rem, 60)
            self.kpi_uptime.set(f"{hh:02d}:{mm:02d}:{ss:02d}")
            self.kpi_conns.set(f"{snap['connections']} kết nối · {snap['online_count']} online")
            self.kpi_rooms.set(f"{snap['room_count']} phòng")
            self.kpi_tick.set(f"{snap['tick_ms']:.2f} ms")
            if self.notebook.select() == str(self.tab_live):
                self._refresh_live_tab()
            elif self.notebook.select() == str(self.tab_players):
                if self._metrics_tick % 2 == 0:
                    self.refresh_players()
                else:
                    self._render_players_tree()
            self._metrics_tick += 1
        self._schedule_after("metrics", 1000, self._poll_metrics)

    def _poll_db_autorefresh(self):
        if self.closing:
            return
        if self.var_db_autorefresh.get() and self.notebook.select() == str(self.tab_db):
            self.refresh_db_tables()
        self._schedule_after("db", 3000, self._poll_db_autorefresh)

    def on_close(self):
        if self._is_server_running():
            if not messagebox.askyesno(
                "Đóng Server Control Panel",
                "Server hiện đang chạy. Bạn có muốn dừng Server an toàn và đóng cửa sổ không?",
                parent=self.root,
            ):
                return
        self.closing = True
        self._cancel_polls()
        try:
            logging.getLogger().removeHandler(self.log_handler)
        except Exception:
            pass
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
        self.root.destroy()


def run_gui(host=None, port=None, db_mode=None, db_path=None, auto_start=True):
    load_env()
    resolved_host = host or os.getenv("SERVER_HOST", "0.0.0.0")
    resolved_port = int(port if port is not None else os.getenv("SERVER_PORT", "5555"))
    resolved_mode = db_mode or os.getenv("DATABASE_MODE", "sqlite")
    resolved_path = db_path or str(ROOT / "data" / "slither.db")

    root = tk.Tk()
    ServerControlApp(
        root,
        host=resolved_host,
        port=resolved_port,
        db_mode=resolved_mode,
        db_path=resolved_path,
        auto_start=auto_start,
    )
    root.mainloop()
    return 0


if __name__ == "__main__":
    import argparse

    load_env()
    parser = argparse.ArgumentParser(description="Neon Slither Server Control Panel (GUI)")
    parser.add_argument("--host", default=os.getenv("SERVER_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("SERVER_PORT", "5555")))
    parser.add_argument("--database", choices=["sqlite", "mysql"], default=os.getenv("DATABASE_MODE", "sqlite"))
    parser.add_argument("--db-path", default=str(ROOT / "data" / "slither.db"))
    parser.add_argument("--no-autostart", action="store_true", help="Open GUI without immediately starting TCP server")
    cli_args = parser.parse_args()
    raise SystemExit(
        run_gui(
            host=cli_args.host,
            port=cli_args.port,
            db_mode=cli_args.database,
            db_path=cli_args.db_path,
            auto_start=not cli_args.no_autostart,
        )
    )
