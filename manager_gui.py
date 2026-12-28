"""
Crypto Scanner Manager: one window for the scanner on this computer and/or on
a remote device such as a Raspberry Pi.

    ./run_manager.sh        (Windows: run_manager.bat)

- Devices: turn the scanner on or off on this computer or the remote device,
  or move it from one to the other (the window offers to turn the other one
  off, so you never get double alerts).
- Overview: status, memory, and the end of the saved log file, refreshed only
  when that file changes. It reads the file and is not wired into the scanner,
  so closing or freezing this window can never affect the scanner.
- View menu: light or dark, and the text size. Help menu: guide, donations, about.
- Settings: every value from config.json, checked by the device itself; values
  it refuses are kept as they were.
- Telegram: new details are encrypted on the device they are meant for. For the
  remote device they travel inside SSH on stdin, never on a command line, and
  the key never leaves that device. Afterwards only the last 4 characters show.

Everything remote runs over SSH with your existing key. Connection settings
(host, user, folder - no secrets) live in ~/.config/crypto-scanner-gui/settings.json.
"""
import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import font as tkfont, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from platform_support import IS_WINDOWS, NO_WINDOW, python_exe  # noqa: E402
from secrets_store import mask, validate  # noqa: E402  (no encryption happens in the window)

SETTINGS_FILE = os.path.expanduser("~/.config/crypto-scanner-gui/settings.json")
DEFAULTS = {"host": "", "user": "", "folder": "crypto-scanner", "log_lines": 300,
            "poll_seconds": 2, "manage": "local", "theme": "light", "text_size": "normal"}
VERSION = "1.2.0"
GUIDE_URL = "https://github.com/Tropdilee/crypto-scanner#readme"
DONATE_URL = "https://ko-fi.com/tropdilee"
STATUS_EVERY_S = 60
TEXT_SIZES = {"normal": 1.0, "large": 1.25}

# Text colours by meaning; use_theme() replaces them, so read them when needed.
GREEN, ORANGE, RED, GREY, BLUE = "#1b5e20", "#b36b00", "#c62828", "#666", "#0d47a1"
THEMES = {
    # The first is how ttk's "clam" theme looks by itself.
    "light": {"text": ("#1b5e20", "#b36b00", "#c62828", "#666", "#0d47a1"),
              "bg": "#dcdad5", "fg": "#000000", "field": "#ffffff", "button": "#dcdad5", "hover": "#eeebe7",
              "tab": "#bab5ab", "border": "#9e9a91", "light": "#eeebe7", "dark": "#cfcdc8", "off": "#999999",
              "select": "#4a6984"},
    "dark": {"text": ("#81c784", "#ffb74d", "#ef9a9a", "#a3adba", "#90caf9"),
             "bg": "#1f242b", "fg": "#e8eaed", "field": "#2a3038", "button": "#343c46", "hover": "#414b57",
             "tab": "#181c21", "border": "#4a5461", "light": "#343c46", "dark": "#1f242b", "off": "#6f7985",
             "select": "#3d6a94"},
}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def save_settings(s):
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)


def no_list_reason(answer):
    """Why a device gave no list of markets. An older version does not know the question."""
    message = answer.get("message") or "no answer"
    if message.startswith("usage:"):
        return "this device runs an older version, update it (install.py --update)"
    return message


def _parse(lines):
    lines = [l for l in (lines or "").splitlines() if l.strip()]
    try:
        return json.loads(lines[-1])
    except (IndexError, ValueError):
        return None


class LocalTarget:
    """The scanner on this computer, managed by running scanner_admin.py directly."""
    key, label, role = "local", "This computer", "desktop"
    min_poll_seconds = 0

    def admin(self, action, payload=None, timeout=90):
        try:
            r = subprocess.run([python_exe(), os.path.join(HERE, "scanner_admin.py"), "--role", self.role, action],
                               input=json.dumps(payload) if payload is not None else None,
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=timeout, cwd=HERE, **NO_WINDOW)
        except subprocess.TimeoutExpired:
            return {"ok": False, "message": f"no answer within {timeout}s"}
        return _parse(r.stdout) or {"ok": False, "message": r.stderr.strip()[-300:] or "no answer"}

    def log_signature(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        return f"{int(st.st_mtime)} {st.st_size} {st.st_ino}"

    def log_tail(self, path, lines, block=8192):
        try:
            with open(path, "rb") as f:
                f.seek(0, os.SEEK_END)
                end, data = f.tell(), b""
                while end > 0 and data.count(b"\n") <= lines:
                    step = min(block, end)
                    end -= step
                    f.seek(end)
                    data = f.read(step) + data
        except OSError:
            return None
        return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])

    def close(self):
        pass


class RemoteTarget:
    """
    The scanner on a remote device, over SSH.

    One shared connection, except on Windows: its ssh cannot share connections, so
    every command logs in again there and the log is checked less often.
    """
    key, label, role = "remote", "Remote device", "headless"
    min_poll_seconds = 15 if IS_WINDOWS else 0

    def __init__(self, host, user, folder):
        self.host, self.user, self.folder = host, user, folder
        # %C is a fixed-length hash; macOS allows only about 100 characters here.
        self.control = os.path.expanduser("~/.ssh/cm-cs-%C")

    def _ssh(self):
        share = [] if IS_WINDOWS else ["-o", "ControlMaster=auto", "-o", f"ControlPath={self.control}",
                                       "-o", "ControlPersist=120"]
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", *share, f"{self.user}@{self.host}"]

    def shell(self, command, stdin=None, timeout=30):
        try:
            r = subprocess.run(self._ssh() + [command], input=stdin, capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=timeout, **NO_WINDOW)
            return r.returncode, r.stdout, r.stderr.strip()
        except subprocess.TimeoutExpired:
            return 124, "", f"no answer from {self.host} within {timeout}s"
        except OSError as e:
            return 1, "", str(e)

    def admin(self, action, payload=None, timeout=90):
        cmd = f"cd {shlex.quote(self.folder)} && ./venv/bin/python scanner_admin.py --role {self.role} {action}"
        code, out, err = self.shell(cmd, json.dumps(payload) if payload is not None else None, timeout)
        return _parse(out) or {"ok": False, "message": err or out.strip() or f"exit code {code}"}

    def log_signature(self, path):
        code, out, _ = self.shell(f"stat -c '%Y %s %i' {shlex.quote(path)}", timeout=15)
        return out.strip() if code == 0 else None

    def log_tail(self, path, lines):
        code, out, _ = self.shell(f"tail -n {int(lines)} {shlex.quote(path)}", timeout=20)
        return out if code == 0 else None

    def close(self):
        if IS_WINDOWS:
            return
        subprocess.run(self._ssh()[:-1] + ["-O", "exit", f"{self.user}@{self.host}"],
                       capture_output=True, timeout=5)


class App:
    def __init__(self, root):
        self.root = root
        self.settings = load_settings()
        self.results = queue.Queue()
        self.local = LocalTarget()
        self.remote = None
        self.state = {"local": None, "remote": None}      # last status per device
        self.log_path = self.log_sig = None
        self.log_busy = False
        self.last_status = 0.0
        self._last_poll = 0.0
        self.form = {}                                     # settings widgets
        self.form_config = {}
        self.markets = {}                                  # what each device can choose from
        self.choice = {}                                   # list tab -> the coins it can add

        root.title("Crypto Scanner Manager")
        root.geometry("1000x820")
        root.minsize(800, 620)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.about = None
        self._build_fonts()
        self._build()
        self._build_menu()
        self.use_text_size()
        self.use_theme()
        if self.settings["host"] and self.settings["user"]:
            self._make_remote()
        if self.settings["manage"] == "remote" and not self.remote:
            self.settings["manage"] = "local"
        self.v_manage.set(self.settings["manage"])
        self.root.after(100, self._pump)
        self.root.after(200, lambda: self.refresh_all(first=True))

    # ------------------------------------------------------ menu and looks

    def _build_menu(self):
        bar = tk.Menu(self.root, tearoff=False)
        self.menus = [bar]

        def menu(parent, title):
            m = tk.Menu(parent, tearoff=False)
            parent.add_cascade(label=title, menu=m)
            self.menus.append(m)
            return m

        view = menu(bar, "View")
        self.v_theme = tk.StringVar(value=self.settings["theme"])
        self.v_size = tk.StringVar(value=self.settings["text_size"])
        themes, sizes = menu(view, "Theme"), menu(view, "Text size")
        for value in THEMES:
            themes.add_radiobutton(label=value.capitalize(), value=value, variable=self.v_theme,
                                   command=self.change_looks)
        for value in TEXT_SIZES:
            sizes.add_radiobutton(label=value.capitalize(), value=value, variable=self.v_size,
                                  command=self.change_looks)
        help_menu = menu(bar, "Help")
        help_menu.add_command(label="Guide (opens your browser)", command=lambda: webbrowser.open(GUIDE_URL))
        help_menu.add_command(label="Support this project (Ko-fi)", command=lambda: webbrowser.open(DONATE_URL))
        help_menu.add_separator()
        help_menu.add_command(label="About", command=self.show_about)
        self.root.config(menu=bar)

    def show_about(self):
        if self.about and self.about.winfo_exists():
            self.about.lift()
            self.about.focus_force()
            return
        w = self.about = tk.Toplevel(self.root)
        w.withdraw()                       # shown once it is in the right place
        w.title("About Crypto Scanner")
        w.transient(self.root)
        w.resizable(False, False)
        f = ttk.Frame(w, padding=20)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=f"Crypto Scanner {VERSION}", font=self.title_font).pack(anchor="w")
        for text in ("Watches crypto prices and tells you when a coin rises or falls fast. It only sends "
                     "notifications: it does not trade, and an alert is not advice to buy.",
                     "Made by Tropdilee. Free and without warranty, under the MIT license."):
            ttk.Label(f, text=text, wraplength=440, justify="left").pack(anchor="w", pady=(10, 0))
        buttons = ttk.Frame(f)
        buttons.pack(fill="x", pady=(20, 0))
        ttk.Button(buttons, text="Buy me a coffee (Ko-fi)",
                   command=lambda: webbrowser.open(DONATE_URL)).pack(side="left")
        close = ttk.Button(buttons, text="Close", command=w.destroy)
        close.pack(side="right")
        w.bind("<Escape>", lambda e: w.destroy())
        w.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - w.winfo_reqheight()) // 3
        w.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        w.deiconify()
        close.focus_set()

    def change_looks(self):
        self.settings.update(theme=self.v_theme.get(), text_size=self.v_size.get())
        self.use_text_size()
        self.use_theme()
        try:
            save_settings(self.settings)
        except OSError as e:
            self.say(f"Could not remember this choice: {e}", ok=False)

    def _build_fonts(self):
        self.fonts = [tkfont.nametofont(n) for n in
                      ("TkDefaultFont", "TkTextFont", "TkFixedFont", "TkMenuFont", "TkHeadingFont")]
        # A copy does not keep the size: Tk mixes up pixels (negative) and points.
        def bold(name, factor=1.0):
            f = tkfont.nametofont(name).copy()
            f.config(weight="bold", size=round(tkfont.nametofont(name).cget("size") * factor))
            return f

        self.title_font, self.alert_font = bold("TkDefaultFont", 1.1), bold("TkFixedFont")
        self.fonts += [self.title_font, self.alert_font]
        self.font_sizes = [f.cget("size") for f in self.fonts]

    def use_text_size(self):
        factor = TEXT_SIZES.get(self.settings["text_size"], 1.0)
        for f, size in zip(self.fonts, self.font_sizes):
            f.config(size=round(size * factor))

    def use_theme(self):
        global GREEN, ORANGE, RED, GREY, BLUE
        old = (GREEN, ORANGE, RED, GREY, BLUE)
        c = THEMES.get(self.settings["theme"], THEMES["light"])
        GREEN, ORANGE, RED, GREY, BLUE = c["text"]
        recolour = dict(zip(old, c["text"]))

        style = ttk.Style(self.root)
        style.configure(".", background=c["bg"], foreground=c["fg"], fieldbackground=c["field"],
                        bordercolor=c["border"], lightcolor=c["light"], darkcolor=c["dark"],
                        troughcolor=c["tab"], insertcolor=c["fg"], arrowcolor=c["fg"],
                        selectbackground=c["select"], selectforeground="#ffffff")
        style.map(".", foreground=[("disabled", c["off"])], background=[("disabled", c["bg"])])
        for name in ("TButton", "TCombobox", "Vertical.TScrollbar"):
            style.configure(name, background=c["button"])
            style.map(name, background=[("disabled", c["bg"]), ("active", c["hover"])])
        style.map("TCombobox", fieldbackground=[("readonly", c["field"])], foreground=[("readonly", c["fg"])],
                  selectbackground=[("readonly", c["field"])], selectforeground=[("readonly", c["fg"])])
        style.configure("TNotebook.Tab", background=c["tab"])
        style.map("TNotebook.Tab", background=[("selected", c["bg"])],
                  lightcolor=[("selected", c["light"]), ("!selected", c["tab"])],
                  bordercolor=[("", c["border"])])
        for name in ("TCheckbutton", "TRadiobutton"):
            style.configure(name, indicatorbackground=c["field"], indicatorforeground=c["fg"])
            style.map(name, background=[("active", c["hover"])],
                      indicatorbackground=[("pressed", c["bg"])])

        plain = {"background": c["field"], "foreground": c["fg"],
                 "selectbackground": c["select"], "selectforeground": "#ffffff",
                 "relief": "flat", "highlightthickness": 1,
                 "highlightbackground": c["border"], "highlightcolor": c["border"]}
        self.root.option_add("*TCombobox*Listbox.background", c["field"])
        self.root.option_add("*TCombobox*Listbox.foreground", c["fg"])
        self.root.config(background=c["bg"])
        self.canvas.config(background=c["bg"])
        self.txt.config(insertbackground=c["fg"], **plain)
        self.txt.vbar.config(background=c["button"], activebackground=c["hover"], troughcolor=c["tab"],
                             highlightthickness=0, relief="flat", borderwidth=1)
        for box in (*self.list_box.values(), *self.coin_box.values()):
            box.config(**plain)
        for m in self.menus:
            m.config(relief="flat", background=c["bg"], foreground=c["fg"], activebackground=c["select"],
                     activeforeground="#ffffff", selectcolor=c["fg"])
        for tag, colour in (("warn", ORANGE), ("err", RED), ("alert", GREEN), ("fall", RED), ("start", BLUE)):
            self.txt.tag_config(tag, foreground=colour)

        def walk(widget):
            for w in widget.winfo_children():
                if isinstance(w, ttk.Label) and str(w.cget("foreground")) in recolour:
                    w.config(foreground=recolour[str(w.cget("foreground"))])
                walk(w)
        walk(self.root)

    # ------------------------------------------------------------- layout

    def _build(self):
        pad = {"padx": 8, "pady": 4}
        dev = ttk.LabelFrame(self.root, text="Where the scanner runs")
        dev.pack(fill="x", **pad)
        self.v_manage = tk.StringVar(value="local")
        self.dev_state, self.dev_btn = {}, {}
        for row, key, text in ((0, "local", "This computer"), (1, "remote", "Remote device")):
            ttk.Radiobutton(dev, text=text, value=key, variable=self.v_manage,
                            command=self.on_manage_change).grid(row=row, column=0, sticky="w", padx=8, pady=4)
            self.dev_state[key] = ttk.Label(dev, text="-", width=46)
            self.dev_state[key].grid(row=row, column=1, sticky="w")
            self.dev_btn[key] = ttk.Button(dev, text="Turn on", width=10,
                                           command=lambda k=key: self.toggle(k))
            self.dev_btn[key].grid(row=row, column=2, padx=6)
        conn = ttk.Frame(dev)
        conn.grid(row=2, column=0, columnspan=3, sticky="w", padx=(28, 6), pady=(0, 2))
        self.v_host = tk.StringVar(value=self.settings["host"])
        self.v_user = tk.StringVar(value=self.settings["user"])
        self.v_folder = tk.StringVar(value=self.settings["folder"])
        for label, var, width in (("host", self.v_host, 15), ("user", self.v_user, 11), ("folder", self.v_folder, 14)):
            ttk.Label(conn, text=label, foreground=GREY).pack(side="left", padx=(4, 2))
            ttk.Entry(conn, textvariable=var, width=width).pack(side="left")
        ttk.Button(conn, text="Connect", command=self.connect).pack(side="left", padx=6)
        ttk.Label(dev, text="The tabs below manage the device you select here.",
                  foreground=GREY).grid(row=3, column=0, columnspan=3, sticky="w", padx=8, pady=(2, 4))

        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, **pad)
        self._build_overview(ttk.Frame(self.tabs))
        self._build_settings(ttk.Frame(self.tabs))
        self._build_telegram(ttk.Frame(self.tabs))
        self.list_box, self.list_entry, self.list_info = {}, {}, {}
        self.coin_box, self.coin_info = {}, {}
        self._build_list(ttk.Frame(self.tabs), "follow", "Follow")
        self._build_list(ttk.Frame(self.tabs), "ignore", "Ignore")
        self.tabs.bind("<<NotebookTabChanged>>", self.on_tab)

        self.lbl_msg = ttk.Label(self.root, text="", anchor="w")
        self.lbl_msg.pack(fill="x", padx=10, pady=(0, 6))

    def _build_overview(self, f):
        self.tabs.add(f, text="Overview & log")
        top = ttk.Frame(f)
        top.pack(fill="x", padx=6, pady=6)
        self.lbl_service = ttk.Label(top, text="-", font=self.title_font)
        self.lbl_service.grid(row=0, column=0, sticky="w")
        self.lbl_rule = ttk.Label(top, text="")
        self.lbl_rule.grid(row=1, column=0, sticky="w")
        self.lbl_host = ttk.Label(top, text="", foreground=GREY)
        self.lbl_host.grid(row=2, column=0, sticky="w")
        top.columnconfigure(0, weight=1)
        btns = ttk.Frame(top)
        btns.grid(row=0, column=1, rowspan=3, sticky="e")
        ttk.Button(btns, text="Refresh", command=self.refresh_all).pack(side="left", padx=3)
        self.btn_restart = ttk.Button(btns, text="Restart scanner", command=self.restart)
        self.btn_restart.pack(side="left", padx=3)

        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=6)
        self.lbl_log = ttk.Label(bar, text="", foreground=GREY)
        self.lbl_log.pack(side="left")
        self.paused = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="pause", variable=self.paused).pack(side="right")
        self.txt = ScrolledText(f, wrap="none", height=18, font="TkFixedFont", state="disabled")
        self.txt.pack(fill="both", expand=True, padx=6, pady=6)
        self.txt.tag_config("fall", font=self.alert_font)
        self.txt.tag_config("alert", font=self.alert_font)          # use_theme() sets the colours

    def _build_settings(self, f):
        self.tabs.add(f, text="Settings")
        bar = ttk.Frame(f)
        bar.pack(fill="x", padx=6, pady=6)
        self.lbl_settings = ttk.Label(bar, text="", foreground=GREY)
        self.lbl_settings.pack(side="left")
        ttk.Button(bar, text="Save", command=self.save_settings_form).pack(side="right", padx=3)
        ttk.Button(bar, text="Reload", command=self.load_settings_form).pack(side="right", padx=3)
        canvas = self.canvas = tk.Canvas(f, highlightthickness=0)
        scroll = ttk.Scrollbar(f, orient="vertical", command=canvas.yview)
        self.form_frame = ttk.Frame(canvas)
        self.form_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=self.form_frame, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=(0, 6))
        scroll.pack(side="right", fill="y", pady=(0, 6))
        canvas.bind_all("<Button-4>", lambda e: canvas.yview_scroll(-2, "units"))
        canvas.bind_all("<Button-5>", lambda e: canvas.yview_scroll(2, "units"))
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))

    def _build_telegram(self, f):
        self.tabs.add(f, text="Telegram")
        self.lbl_tg = ttk.Label(f, text="-")
        self.lbl_tg.grid(row=0, column=0, columnspan=3, sticky="w", padx=8, pady=(10, 8))
        ttk.Label(f, text="New bot token").grid(row=1, column=0, sticky="w", padx=8)
        self.v_token = tk.StringVar()
        self.e_token = ttk.Entry(f, textvariable=self.v_token, show="•", width=52)
        self.e_token.grid(row=1, column=1, sticky="w", pady=2)
        self.v_show = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="show while typing", variable=self.v_show,
                        command=lambda: self.e_token.config(show="" if self.v_show.get() else "•")
                        ).grid(row=1, column=2, sticky="w", padx=6)
        ttk.Label(f, text="New chat id").grid(row=2, column=0, sticky="w", padx=8)
        self.v_chat = tk.StringVar()
        ttk.Entry(f, textvariable=self.v_chat, width=24).grid(row=2, column=1, sticky="w", pady=2)
        row = ttk.Frame(f)
        row.grid(row=3, column=0, columnspan=3, sticky="w", padx=8, pady=(8, 4))
        ttk.Button(row, text="Apply and encrypt", command=self.apply_telegram).pack(side="left", padx=(0, 6))
        ttk.Button(row, text="Send test message", command=self.test_telegram).pack(side="left", padx=6)
        self.btn_encrypt = ttk.Button(row, text="Encrypt current details", command=self.encrypt_existing)
        self.btn_encrypt.pack(side="left", padx=6)
        ttk.Label(f, foreground=GREY, justify="left", text=(
            "Details are encrypted on the selected device with a key that never leaves it.\n"
            "Get a token from @BotFather, and your chat id from @userinfobot (or test_telegram.py).\n"
            "Send your bot a message first, then 'Send test message' checks both.")
                  ).grid(row=4, column=0, columnspan=3, sticky="w", padx=8, pady=(10, 0))

    def _build_list(self, f, name, title):
        """The Follow and Ignore tabs: same layout, different list."""
        self.tabs.add(f, text=title)
        self.list_info[name] = ttk.Label(f, text="", foreground=GREY, justify="left")
        self.list_info[name].pack(anchor="w", padx=8, pady=(10, 6))
        both = ttk.Frame(f)
        both.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        both.columnconfigure((0, 1), weight=1, uniform="lists")
        both.rowconfigure(2, weight=1)

        # Left: search the exchange's coins and add them. Right: the coins on this list.
        ttk.Label(both, text="Search a coin, for example BTC").grid(row=0, column=0, sticky="w")
        row = ttk.Frame(both)
        row.grid(row=1, column=0, sticky="ew", pady=4, padx=(0, 8))
        self.list_entry[name] = tk.StringVar()
        entry = ttk.Entry(row, textvariable=self.list_entry[name], width=18)
        entry.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Add", command=lambda: self.add_coins(name)).pack(side="left", padx=(6, 0))
        self.coin_info[name] = ttk.Label(both, text="", foreground=GREY)
        self.coin_info[name].grid(row=3, column=0, sticky="w")
        ttk.Label(both, text=f"Coins you {name}").grid(row=0, column=1, sticky="w")
        ttk.Button(both, text="Remove selected", command=lambda: self.remove_coins(name)
                   ).grid(row=1, column=1, sticky="w", pady=4)
        for column, boxes in ((0, self.coin_box), (1, self.list_box)):
            frame = ttk.Frame(both)
            frame.grid(row=2, column=column, sticky="nsew", padx=(0, 8) if column == 0 else 0)
            # exportselection: otherwise selecting in one list clears the other.
            box = tk.Listbox(frame, selectmode="extended", activestyle="none", font="TkFixedFont",
                             exportselection=False)
            bar = ttk.Scrollbar(frame, orient="vertical", command=box.yview)
            box.configure(yscrollcommand=bar.set)
            box.pack(side="left", fill="both", expand=True)
            bar.pack(side="right", fill="y")
            boxes[name] = box
        self.list_entry[name].trace_add("write", lambda *_: self.show_choice(name))
        entry.bind("<Return>", lambda e: self.add_coins(name))
        entry.bind("<Down>", lambda e: self._into_choice(name))
        self.coin_box[name].bind("<Double-Button-1>", lambda e: self.add_coins(name))
        self.coin_box[name].bind("<Return>", lambda e: self.add_coins(name))

    # ----------------------------------------------------------- plumbing

    def _bg(self, fn, done):
        def work():
            try:
                res = fn()
            except Exception as e:
                res = {"ok": False, "message": str(e)}
            self.results.put((done, res))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            while True:
                done, res = self.results.get_nowait()
                done(res)
        except queue.Empty:
            pass
        if time.time() - self.last_status > STATUS_EVERY_S:
            self.refresh_all(quiet=True)
        self._poll_log()
        self.root.after(250, self._pump)

    def say(self, text, ok=True):
        self.lbl_msg.config(text=text, foreground=GREEN if ok else RED)

    def target(self, key=None):
        key = key or self.v_manage.get()
        return self.local if key == "local" else self.remote

    def running(self, key=None):
        r = self.state.get(key or self.v_manage.get()) or {}
        return bool(r.get("ok") and r["service"]["running"])

    def warmup(self, key=None):
        r = self.state.get(key or self.v_manage.get()) or {}
        return r.get("warmup", "No alerts for a while as its window fills.")

    def other(self, key):
        return "remote" if key == "local" else "local"

    # ------------------------------------------------------------ devices

    def _make_remote(self):
        if self.remote:
            self.remote.close()
        self.remote = RemoteTarget(self.settings["host"], self.settings["user"], self.settings["folder"])

    def connect(self):
        host, user = self.v_host.get().strip(), self.v_user.get().strip()
        if not host or not user:
            return self.say("Fill in the remote device's host and user first.", ok=False)
        self.settings.update(host=host, user=user, folder=self.v_folder.get().strip() or "crypto-scanner")
        save_settings(self.settings)
        self._make_remote()
        self.state["remote"] = None
        self.dev_state["remote"].config(text="connecting...", foreground=GREY)
        self.refresh_all()

    def on_manage_change(self):
        key = self.v_manage.get()
        if key == "remote" and not self.remote:
            self.v_manage.set("local")
            return self.say("Set up the remote device first: fill in host and user, then Connect.", ok=False)
        self.settings["manage"] = key
        save_settings(self.settings)
        self.log_path = self.log_sig = None
        self._clear_log()
        self.form_config = {}
        self._render_status()
        self.on_tab()

    def refresh_all(self, quiet=False, first=False):
        self.last_status = time.time()
        if not quiet:
            self.say("Checking...")
        for key in ("local", "remote"):
            t = self.target(key)
            if t is None:
                self.dev_state["remote"].config(text="not set up (fill in host and user, then Connect)",
                                                foreground=GREY)
                self.dev_btn["remote"].state(["disabled"])
                continue
            self._bg(lambda t=t: t.admin("status"), lambda r, k=key: self._got_status(k, r, quiet))

    def _got_status(self, key, r, quiet):
        self.state[key] = r
        lbl, btn = self.dev_state[key], self.dev_btn[key]
        if r.get("ok") and not isinstance(r.get("service"), dict):
            # An older scanner_admin.py, or something else answering: don't trust it.
            r = {"ok": False, "message": "unexpected answer; deploy the latest files to this device"}
            self.state[key] = r
        if not r.get("ok"):
            lbl.config(text="not reachable" if key == "remote" else "problem: " + r.get("message", "")[:60],
                       foreground=RED)
            btn.state(["disabled"])
            if key == self.v_manage.get():
                self.say(f"{self.target(key).label}: {r.get('message', 'no answer')}", ok=False)
            return
        s, h = r["service"], r["host"]
        name = h.get("hostname", "")
        if s["running"]:
            boot = {"system": "starts at boot", "user": "starts at login"}.get(
                s["scope"], "starts at login" if s.get("enabled") else "won't restart by itself")
            text, colour = f"● on  ({boot})", GREEN
            if s.get("login_missing"):
                text, colour = "● on, but it will NOT start at login: Turn off and on again", ORANGE
            if s.get("paused"):
                text, colour = "● on, alerts paused with /off in Telegram", ORANGE
        else:
            text, colour = "○ off", GREY
        if s.get("instances", 0) > 1:
            text, colour = text + f"  - WARNING: {s['instances']} copies running", RED
        lbl.config(text=f"{text}   {name}", foreground=colour)
        btn.config(text="Turn off" if s["running"] else "Turn on")
        btn.state(["!disabled"])
        if key == self.v_manage.get():
            self._render_status()
            if not quiet:
                self.say("Up to date.")

    def _render_status(self):
        r = self.state.get(self.v_manage.get())
        self.btn_restart.state(["!disabled"] if self.running() else ["disabled"])
        self._render_lists()
        if not r or not r.get("ok"):
            for w in (self.lbl_service, self.lbl_rule, self.lbl_host, self.lbl_tg):
                w.config(text="-")
            return
        s, h, c, t = r["service"], r["host"], r["config"], r["telegram"]
        state = "running" if s["running"] else "off"
        since = f"   since {s['since']}" if s["running"] and s.get("since") else ""
        dot = "\u25cf" if s["running"] else "\u25cb"
        self.lbl_service.config(text=f"{dot} {state}{since}", foreground=GREEN if s["running"] else GREY)
        self.lbl_rule.config(text=(
            f"{c['exchange'].capitalize()} {c['quote_asset']}  |  alert at "
            # A device that still runs an older version sends no "rule".
            f"{c.get('rule') or '+%g%%' % c['alert_threshold_percent']} "
            f"within {c['window_minutes']} min  |  one alert per coin per {c['min_alert_interval_seconds'] // 60} min"
            f"  |  min. volume {c['min_quote_volume_24h']:,.0f} {c['quote_asset']}/day"))
        parts = []
        if s.get("rss_mb"):
            parts.append(f"scanner {s['rss_mb']} MB")
        if "mem_available_mb" in h:
            parts.append(f"free {h['mem_available_mb']} of {h['mem_total_mb']} MB")
        if "temp_c" in h:
            parts.append(f"{h['temp_c']} C")
        if "uptime_s" in h:
            parts.append(f"up {h['uptime_s'] // 86400}d {h['uptime_s'] % 86400 // 3600}h")
        self.lbl_host.config(text=f"{h.get('hostname', '')}:  " + "  |  ".join(parts))
        if t.get("error"):
            self.lbl_tg.config(text=f"Problem: {t['error']}", foreground=RED)
        elif not t.get("configured"):
            self.lbl_tg.config(text="No Telegram details saved on this device yet.", foreground=ORANGE)
        else:
            enc = "encrypted ✓" if t["encrypted"] else "NOT encrypted - use 'Encrypt current details'"
            self.lbl_tg.config(text=f"Saved: token {mask(t['token_last4'])}   chat {mask(t['chat_last4'])}   ({enc})",
                               foreground=GREEN if t["encrypted"] else ORANGE)
        self.btn_encrypt.state(["!disabled"] if t.get("plain") else ["disabled"])
        if r.get("log_path") != self.log_path:
            self.log_path, self.log_sig = r.get("log_path"), None

    def toggle(self, key):
        t, r = self.target(key), self.state.get(key) or {}
        running = r.get("ok") and r["service"]["running"]
        if running:
            if not messagebox.askyesno("Turn off", f"Turn the scanner off on {t.label}?\n\n"
                                                   "It also stops starting by itself after a reboot."):
                return
            return self._switch(key, "off")
        other = self.state.get(self.other(key)) or {}
        stop_other = False
        if other.get("ok") and other["service"]["running"]:
            stop_other = messagebox.askyesnocancel(
                "Turn on", f"The scanner is also running on {self.target(self.other(key)).label}.\n\n"
                           "Turn that one off, so you don't get every alert twice?")
            if stop_other is None:
                return
        note = ("A laptop only scans while it is awake; a Pi or always-on PC is better for 24/7."
                if key == "local" else "")
        # Joined explicitly: two strings side by side would silently become one.
        question = "\n\n".join(p for p in (f"Turn the scanner on on {t.label}?", self.warmup(key), note) if p)
        if not messagebox.askyesno("Turn on", question):
            return
        self._switch(key, "on", stop_other)

    def _switch(self, key, action, stop_other=False):
        self.say(f"{'Turning on' if action == 'on' else 'Turning off'} on {self.target(key).label}...")
        for k in ("local", "remote"):
            self.dev_btn[k].state(["disabled"])

        def work():
            msgs = []
            if stop_other:
                o = self.target(self.other(key)).admin("off")
                msgs.append(f"{self.target(self.other(key)).label}: {o.get('message')}")
            r = self.target(key).admin(action, timeout=120)
            msgs.append(f"{self.target(key).label}: {r.get('message')}")
            return {"ok": r.get("ok", False), "message": "  ".join(msgs)}

        self._bg(work, lambda r: (self.say(r["message"], ok=r["ok"]), self.refresh_all(quiet=True)))

    def restart(self):
        t = self.target()
        if not t:
            return
        if not self.running():
            return self.say("The scanner is off. Use Turn on, which also makes it start by itself.", ok=False)
        if not messagebox.askyesno("Restart", f"Restart the scanner on {t.label}?\n\n{self.warmup()}"):
            return
        self.say("Restarting...")
        self._bg(lambda: t.admin("restart", timeout=120),
                 lambda r: (self.say(r.get("message", ""), ok=r.get("ok", False)), self.refresh_all(quiet=True)))

    # --------------------------------------------------- follow and ignore

    def _render_lists(self):
        r = self.state.get(self.v_manage.get()) or {}
        lists = r.get("lists")
        for name, box in self.list_box.items():
            coins = lists[name] if lists else []
            if list(box.get(0, "end")) != coins:           # leave a selection alone if nothing changed
                box.delete(0, "end")
                for coin in coins:
                    box.insert("end", coin)
        if not r.get("ok"):
            follow = ignore = "-"
        elif not lists:
            follow = ignore = "This device runs an older version: update it first (install.py --update)."
        else:
            f = r["follow"]
            follow = (f"Alerts for these coins start at {f.get('text') or '+%g%%' % f['threshold']}, "
                      "also in quiet markets.\n"
                      + ("The daily overview is off." if f["at"] == "off" else
                         f"A daily overview arrives in Telegram at {f['at']}.")
                      + " Change both in Settings.")
            ignore = "These coins never give an alert."
        self.list_info["follow"].config(text=follow)
        self.list_info["ignore"].config(text=ignore)
        if self.tabs.index(self.tabs.select()) in (3, 4):
            self.load_choice()

    def load_markets(self, exchange, quote, done):
        """
        What the exchange offers, asked by the device itself and remembered for an hour.
        `done` also gets the answer when it failed, and nothing if another device was chosen.
        """
        t = self.target()
        if not t:
            return
        key = (t.key, exchange, quote)
        known = self.markets.get(key)
        if known and time.time() - known[0] < 3600:
            return done(known[1])

        def got(r):
            if r.get("ok"):
                self.markets[key] = (time.time(), r)
            if self.target() is t:
                done(r)

        self._bg(lambda: t.admin("markets", {"exchange": exchange, "quote": quote}), got)

    def load_choice(self):
        c = (self.state.get(self.v_manage.get()) or {}).get("config")
        if not c:
            self.choice = {}
            return [self.show_choice(name) for name in self.coin_box]
        exchange, quote = c["exchange"], c["quote_asset"]

        def got(r):
            coins = r["coins"].get(quote, []) if r.get("ok") else []
            self.choice = {"coins": coins, "why": "" if r.get("ok") else no_list_reason(r), "on": f"{quote} on {exchange.capitalize()}"}
            for name in self.coin_box:
                self.show_choice(name)

        self.load_markets(exchange, quote, got)

    def show_choice(self, name):
        """The coins that match what is typed, best matches first, without those already listed."""
        coins, box, info = self.choice.get("coins", []), self.coin_box[name], self.coin_info[name]
        typed = self.list_entry[name].get().upper().replace(",", " ").split()
        search = typed[-1].split("-")[0] if typed else ""
        there = set(self.list_box[name].get(0, "end"))
        found = [c for c in coins if search in c and c not in there]
        found.sort(key=lambda c: (c != search, not c.startswith(search), c))
        if list(box.get(0, "end")) != found:            # keep the selection when nothing changed
            box.delete(0, "end")
            box.insert("end", *found)
        why = self.choice.get("why")
        info.config(text=("Type the name and click Add" + (f":\n{why}." if why else ".")) if not coins else
                    f"{len(found)} of {len(coins)} coins in {self.choice['on']}. Double-click adds one.")

    def _into_choice(self, name):
        box = self.coin_box[name]
        if box.size():
            box.focus_set()
            box.selection_clear(0, "end")
            box.selection_set(0)
            box.activate(0)

    def add_coins(self, name):
        box = self.coin_box[name]
        coins = [box.get(i) for i in box.curselection()]
        if not coins:
            coins = self.list_entry[name].get().replace(",", " ").split()
        if not coins:
            return self.say("Choose a coin in the list first, or type its name.", ok=False)
            whole = coins[0].upper().split("-")[0] in self.choice.get("coins", []) if coins else True
            if len(coins) == 1 and box.size() == 1 and not whole:
                coins = [box.get(0)]                    # typed far enough to leave one coin
        self._edit_list(name, {"list": name, "add": coins})

    def remove_coins(self, name):
        box = self.list_box[name]
        coins = [box.get(i) for i in box.curselection()]
        if not coins:
            return self.say("Select one or more coins in the list first.", ok=False)
        self._edit_list(name, {"list": name, "remove": coins})

    def _edit_list(self, name, payload):
        t = self.target()
        if not t:
            return
        self.say(f"Saving on {t.label}...")

        def done(r):
            self.say(r.get("message", ""), ok=r.get("ok", False))
            if r.get("ok"):
                if "add" in payload:
                    self.coin_box[name].selection_clear(0, "end")
                    self.list_entry[name].set("")
                if self.state.get(t.key):
                    self.state[t.key]["lists"] = r["lists"]
                self._render_lists()

        self._bg(lambda p=payload: t.admin("edit-list", p), done)

    # ------------------------------------------------------------ settings

    def on_tab(self, _event=None):
        tab = self.tabs.index(self.tabs.select())
        if tab == 1 and not self.form_config:
            self.load_settings_form()
        elif tab in (3, 4):
            self._render_lists()
            self.refresh_all(quiet=True)        # the lists can also change from Telegram

    def load_settings_form(self):
        t = self.target()
        if not t:
            return
        self.lbl_settings.config(text=f"Loading settings from {t.label}...")
        self._bg(lambda: t.admin("get-config"), self._render_form)

    def _render_form(self, r):
        for w in self.form_frame.winfo_children():
            w.destroy()
        self.form = {}
        if not r.get("ok"):
            self.lbl_settings.config(text=f"Could not load: {r.get('message')}", foreground=RED)
            return
        self.form_config = r["config"]
        bounds, choices = r["bounds"], r["choices"]
        boxes, hints = {}, {}
        self.lbl_settings.config(text=f"Settings on {self.target().label}. Changes apply after a restart.",
                                 foreground=GREY)
        for i, (key, prompt, kind) in enumerate(r["fields"]):
            value = self.form_config.get(key)
            prompt = prompt.replace(" yes/no", "")        # it's a checkbox here
            ttk.Label(self.form_frame, text=prompt).grid(row=i, column=0, sticky="w", padx=6, pady=2)
            if kind == "bool":
                var = tk.BooleanVar(value=bool(value))
                ttk.Checkbutton(self.form_frame, variable=var).grid(row=i, column=1, sticky="w")
            elif kind == "choice" or key == "quote_asset":
                var = tk.StringVar(value=str(value))
                # The quote assets come from the exchange; until then, and without it, you can type.
                box = ttk.Combobox(self.form_frame, textvariable=var, values=choices.get(key, []),
                                   state="readonly" if kind == "choice" else "normal", width=12)
                box.grid(row=i, column=1, sticky="w")
                for wheel in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    box.bind(wheel, self._scroll_form)
                boxes[key] = box
            else:
                var = tk.StringVar(value="" if value is None else str(value))
                ttk.Entry(self.form_frame, textvariable=var, width=14).grid(row=i, column=1, sticky="w")
            fmt = lambda v: f"{v:,.0f}" if abs(v) >= 1000 else f"{v:g}"
            hint = f"{fmt(bounds[key][0])} - {fmt(bounds[key][1])}" if key in bounds else ""
            hints[key] = ttk.Label(self.form_frame, text=hint, foreground=GREY)
            hints[key].grid(row=i, column=2, sticky="w", padx=8)
            self.form[key] = (kind, var)
        if "quote_asset" in boxes:
            self._link_quote(boxes, hints)

    def _scroll_form(self, event):
        """Scrolling past a drop-down must not change the setting in it."""
        up = event.num == 4 or getattr(event, "delta", 0) > 0
        self.canvas.yview_scroll(-2 if up else 2, "units")
        return "break"

    def _link_quote(self, boxes, hints):
        """The quote assets follow the exchange, and the minimum volume follows the quote asset."""
        saved, form = self.form_config, self.form
        exchange, quote = form["exchange"][1], form["quote_asset"][1]
        volume, box, hint = form["min_quote_volume_24h"][1], boxes["quote_asset"], hints["quote_asset"]
        answer, last = {}, {"volume": volume.get()}

        def show(_event=None):
            coins = answer.get("coins", {})
            if not coins:
                return
            n = len(coins.get(quote.get(), []))
            hint.config(text=f"{n} coins on {exchange.get().capitalize()}" + (", very few" if n < 25 else ""),
                        foreground=ORANGE if n < 25 else GREY)
            text = f"counted in {quote.get()}"
            if volume.get() == last["volume"]:          # leave your own number alone
                same = (exchange.get(), quote.get()) == (saved["exchange"], saved["quote_asset"])
                rate = 1 if quote.get() == saved["quote_asset"] else answer["rates"].get(quote.get())
                amount = saved["min_quote_volume_24h"] * (rate or 1)
                volume.set(str(amount if same or rate == 1 else float(f"{amount:.2g}")))
                last["volume"] = volume.get()
                if not rate:
                    text += ": check this number"
                elif not same and rate != 1:
                    text += f", about the same as {saved['min_quote_volume_24h']:,.0f} {saved['quote_asset']}"
            hints["min_quote_volume_24h"].config(text=text)

        def load(_event=None):
            chosen = exchange.get()
            hint.config(text="loading the list...", foreground=GREY)
            box.config(state="normal")

            def got(r):
                if not box.winfo_exists() or exchange.get() != chosen:
                    return                              # the form was rebuilt or changed meanwhile
                answer.clear()
                if not r.get("ok"):
                    return hint.config(text=f"Type it: {no_list_reason(r)}", foreground=ORANGE)
                answer.update(r)
                box.config(values=sorted(r["coins"], key=lambda q: (-len(r["coins"][q]), q)), state="readonly")
                if chosen != saved["exchange"] or quote.get() not in r["coins"]:
                    quote.set(saved["quote_asset"] if chosen == saved["exchange"] else r["default"])
                show()

            self.load_markets(chosen, saved["quote_asset"], got)

        boxes["exchange"].bind("<<ComboboxSelected>>", load)
        box.bind("<<ComboboxSelected>>", show)
        load()

    def save_settings_form(self):
        t = self.target()
        if not t or not self.form:
            return
        changes, problems = {}, []
        for key, (kind, var) in self.form.items():
            raw, old = var.get(), self.form_config.get(key)
            try:
                if kind == "bool":
                    value = bool(raw)
                elif kind == "int":
                    value = int(str(raw).strip())
                elif kind == "float":
                    value = float(str(raw).strip().replace(",", "."))
                else:
                    value = str(raw).strip()
            except ValueError:
                problems.append(f"{key}: '{raw}' is not a number")
                continue
            if value != old:
                changes[key] = value
        if problems:
            return self.say("Not saved: " + "; ".join(problems), ok=False)
        if not changes:
            return self.say("No changes to save.")
        self.say(f"Saving {len(changes)} change(s) on {t.label}...")

        def done(r):
            self.say(r.get("message", ""), ok=r.get("ok", False))
            if "config" in r:
                self.load_settings_form()
            if r.get("warmup") is not None and self.state.get(t.key):
                # The last status still describes the old window; the device sent the new text.
                self.state[t.key]["warmup"] = r["warmup"]
            # Only offer it for a running scanner: restarting one that is off would
            # start it without making it start at login.
            if r.get("changed") and r.get("restart_needed", True) and self.running() and messagebox.askyesno(
                    "Restart?", f"{r['message']}\n\nRestart the scanner on {t.label} now to use them?\n"
                                f"{self.warmup()}"):
                self._bg(lambda: t.admin("restart", timeout=120),
                         lambda x: (self.say(x.get("message", ""), ok=x.get("ok", False)),
                                    self.refresh_all(quiet=True)))
            self.refresh_all(quiet=True)

        self._bg(lambda c=changes: t.admin("set-config", {"changes": c}), done)

    # ------------------------------------------------------------ telegram

    def apply_telegram(self):
        t = self.target()
        token, chat = self.v_token.get().strip(), self.v_chat.get().strip()
        problems = validate(token, chat)
        if problems:
            return self.say("Not saved: " + "; ".join(problems), ok=False)
        if not t:
            return self.say("Choose a device first.", ok=False)
        self.say(f"Encrypting on {t.label}...")

        def done(r):
            if not r.get("ok"):
                return self.say(f"Not saved: {r.get('message')}", ok=False)
            self.v_token.set("")
            self.v_chat.set("")
            self.say(r["message"])
            self.refresh_all(quiet=True)
            if self.running() and messagebox.askyesno(
                    "Restart?", "Saved and encrypted.\n\nThe scanner reads these details when it "
                                f"starts. Restart it now?\n{self.warmup()}"):
                self._bg(lambda: t.admin("restart", timeout=120),
                         lambda x: (self.say(x.get("message", ""), ok=x.get("ok", False)),
                                    self.refresh_all(quiet=True)))

        # Bound into the call, so a later change to the local name can't reach the thread.
        self._bg(lambda p={"token": token, "chat_id": chat}: t.admin("set-telegram", p), done)

    def test_telegram(self):
        t = self.target()
        if not t:
            return
        self.say(f"Sending a test message from {t.label}...")
        self._bg(lambda: t.admin("test-telegram"), lambda r: self.say(r.get("message", ""), ok=r.get("ok", False)))

    def encrypt_existing(self):
        t = self.target()
        if not t or not messagebox.askyesno("Encrypt", f"Encrypt the Telegram details stored on {t.label}?"):
            return
        self._bg(lambda: t.admin("encrypt-existing"),
                 lambda r: (self.say(r.get("message", ""), ok=r.get("ok", False)), self.refresh_all(quiet=True)))

    # ------------------------------------------------------------------ log

    def _clear_log(self):
        self.txt.config(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.config(state="disabled")
        self.lbl_log.config(text="")

    def _poll_log(self):
        t = self.target()
        now = time.time()
        if (not t or self.paused.get() or self.log_busy or not self.log_path
                or now - self._last_poll < max(self.settings["poll_seconds"], t.min_poll_seconds)):
            return
        self._last_poll = now
        self.log_busy = True
        path, known = self.log_path, self.log_sig

        def work():
            sig = t.log_signature(path)
            if sig is None:
                return {"sig": None, "path": path}
            if sig == known:
                return {"sig": sig, "path": path, "unchanged": True}
            # Changed, rotated (new inode) or shrunk: read the end of the current file.
            return {"sig": sig, "path": path, "text": t.log_tail(path, self.settings["log_lines"])}

        self._bg(work, self._show_log)

    def _show_log(self, r):
        self.log_busy = False
        if r.get("path") != self.log_path:
            return                                  # the device was switched meanwhile
        if r.get("sig") is None:
            self.lbl_log.config(text="no log file yet (the scanner has not run here)")
            return
        mtime = time.strftime("%H:%M:%S", time.localtime(int(r["sig"].split()[0])))
        self.lbl_log.config(text=f"{os.path.basename(self.log_path)}  |  file last saved {mtime}  |  "
                                 f"checked {time.strftime('%H:%M:%S')}")
        if r.get("unchanged") or r.get("text") is None:
            return
        self.log_sig = r["sig"]
        at_bottom = self.txt.yview()[1] > 0.999
        self.txt.config(state="normal")
        self.txt.delete("1.0", "end")
        for line in r["text"].splitlines():
            tag = ("err" if " ERROR " in line else "warn" if " WARNING " in line
                   else "fall" if " | Fall: " in line else "alert" if " alert | " in line else "start" if "Scanner started" in line else "")
            self.txt.insert("end", line + "\n", tag)
        self.txt.config(state="disabled")
        if at_bottom or self.txt.yview() == (0.0, 1.0):
            self.txt.see("end")

    def on_close(self):
        if self.remote:
            try:
                self.remote.close()
            except Exception:
                pass
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
