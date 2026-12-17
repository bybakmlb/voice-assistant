# -*- coding: utf-8 -*-
"""
voice_app.py — окно голосового ассистента (Tkinter, входит в Python).

Запуск: pythonw voice_app.py   (ярлык «Голосовой ассистент» на рабочем столе)
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import numpy as np

import voice_core as core

log = logging.getLogger("voice.app")

# ---- глобальная горячая клавиша (WinAPI RegisterHotKey) ----
import hotkey_watch  # noqa: E402
from hotkey_watch import HOTKEY_OFF, HOTKEYS  # noqa: E402,F401

AUTO_LABEL = "Авто — выбирать самому (рекомендуется)"


class HotkeyListener:
    """Ловит клавишу во всей системе (даже в игре или свёрнутом окне)."""

    WM_HOTKEY, WM_QUIT, MOD_NOREPEAT = 0x0312, 0x0012, 0x4000

    def __init__(self, on_press) -> None:
        self.on_press = on_press
        self._thread: threading.Thread | None = None
        self._tid = 0

    def set(self, name: str, on_result) -> None:
        self.stop()
        if not name or name not in HOTKEYS:
            return
        mods, vk = HOTKEYS[name]
        ready = threading.Event()
        result = {"ok": False}

        def loop():
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._tid = kernel32.GetCurrentThreadId()
            # клавишу может ещё держать фоновый сторож — он отпустит её за полсекунды
            for _ in range(12):
                result["ok"] = bool(user32.RegisterHotKey(None, 1, mods | self.MOD_NOREPEAT, vk))
                if result["ok"]:
                    break
                time.sleep(0.3)
            ready.set()
            if not result["ok"]:
                return
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == self.WM_HOTKEY:
                    self.on_press()
            user32.UnregisterHotKey(None, 1)

        self._thread = threading.Thread(target=loop, name="hotkey", daemon=True)
        self._thread.start()
        ready.wait(5)
        on_result(result["ok"])

    def stop(self) -> None:
        if self._thread and self._thread.is_alive() and self._tid:
            import ctypes

            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)
            self._thread.join(1)
        self._thread = None
        self._tid = 0

# ---- палитра ----
BG = "#16181d"
PANEL = "#1f2229"
FIELD = "#272b34"
BORDER = "#323743"
TEXT = "#e6e8ee"
MUTED = "#8b92a3"
ACCENT = "#4f8cff"
GREEN = "#3ecf8e"
RED = "#ff6b6b"
YELLOW = "#f5c451"
PURPLE = "#b48cff"

STATE_COLORS = {
    "loading": MUTED, "wait": GREEN, "listen": RED, "think": YELLOW,
    "speak": PURPLE, "error": RED,
}

FONT = ("Segoe UI", 10)
FONT_B = ("Segoe UI Semibold", 10)
FONT_BIG = ("Segoe UI Semibold", 12)
FONT_SMALL = ("Segoe UI", 9)


def apply_theme(root: tk.Tk) -> None:
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=TEXT, fieldbackground=FIELD, bordercolor=BORDER,
                 lightcolor=BORDER, darkcolor=BORDER, font=FONT, troughcolor=FIELD,
                 selectbackground=ACCENT, selectforeground="white", insertcolor=TEXT)
    st.configure("TFrame", background=BG)
    st.configure("Panel.TFrame", background=PANEL)
    st.configure("TLabel", background=BG, foreground=TEXT)
    st.configure("Panel.TLabel", background=PANEL)
    st.configure("Muted.TLabel", background=BG, foreground=MUTED, font=FONT_SMALL)
    st.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED, font=FONT_SMALL)
    st.configure("Head.TLabel", background=BG, foreground=TEXT, font=FONT_BIG)
    st.configure("TButton", background=FIELD, foreground=TEXT, padding=(12, 7), borderwidth=0, focusthickness=0)
    st.map("TButton", background=[("pressed", BORDER), ("active", "#30353f"), ("disabled", PANEL)],
           foreground=[("disabled", MUTED)])
    st.configure("Accent.TButton", background=ACCENT, foreground="white", font=FONT_B, padding=(18, 9))
    st.map("Accent.TButton", background=[("pressed", "#3a6fd8"), ("active", "#679cff")])
    st.configure("Stop.TButton", background="#3a2328", foreground="#ffb3b3")
    st.map("Stop.TButton", background=[("active", "#4a2a31")])
    st.configure("TCheckbutton", background=BG, foreground=TEXT)
    st.map("TCheckbutton", background=[("active", BG)], indicatorcolor=[("selected", ACCENT), ("!selected", FIELD)])
    st.configure("TCombobox", fieldbackground=FIELD, background=FIELD, foreground=TEXT, arrowcolor=TEXT, padding=5)
    st.map("TCombobox", fieldbackground=[("readonly", FIELD)], foreground=[("readonly", TEXT)])
    root.option_add("*TCombobox*Listbox.background", FIELD)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
    root.option_add("*TCombobox*Listbox.font", FONT)
    st.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, padding=6)
    st.configure("TNotebook", background=BG, borderwidth=0)
    st.configure("TNotebook.Tab", background=PANEL, foreground=MUTED, padding=(14, 6), borderwidth=0)
    st.map("TNotebook.Tab", background=[("selected", FIELD)], foreground=[("selected", TEXT)])
    st.configure("Horizontal.TScale", background=BG, troughcolor=FIELD)
    st.configure("Horizontal.TProgressbar", background=GREEN, troughcolor=FIELD, borderwidth=0, thickness=6)
    # переключатель режима (две «сегментные» кнопки)
    st.configure("Seg.TRadiobutton", background=FIELD, foreground=MUTED, padding=(12, 5), indicatorsize=0,
                 borderwidth=0, font=FONT_SMALL)
    st.layout("Seg.TRadiobutton", [("Radiobutton.padding", {"sticky": "nswe", "children": [
        ("Radiobutton.label", {"sticky": "nswe"})]})])
    st.map("Seg.TRadiobutton", background=[("selected", ACCENT), ("active", "#30353f")],
           foreground=[("selected", "white"), ("active", TEXT)])
    st.configure("Treeview", background=FIELD, fieldbackground=FIELD, foreground=TEXT, rowheight=24, borderwidth=0)
    st.configure("Treeview.Heading", background=PANEL, foreground=MUTED, borderwidth=0)
    st.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", "white")])


class LevelBar(tk.Canvas):
    """Индикатор громкости микрофона с отметкой порога."""

    def __init__(self, master, width=160, height=8, bg=PANEL):
        super().__init__(master, width=width, height=height, bg=bg, highlightthickness=0)
        self.w, self.h = width, height
        self.shown = 0.0

    def set(self, level: float, threshold: float | None = None) -> None:
        # логарифмическая шкала: 0.001 … 0.3
        val = 0.0 if level <= 0 else min(1.0, max(0.0, (np.log10(level) + 3) / 2.5))
        self.shown = max(val, self.shown * 0.85)
        self.delete("all")
        self.create_rectangle(0, 0, self.w, self.h, fill=FIELD, width=0)
        color = GREEN if threshold is None or level >= threshold else "#2f6b55"
        self.create_rectangle(0, 0, int(self.w * self.shown), self.h, fill=color, width=0)
        if threshold:
            x = int(self.w * min(1.0, max(0.0, (np.log10(threshold) + 3) / 2.5)))
            self.create_line(x, 0, x, self.h, fill=YELLOW)


# ==========================================================================
# Главное окно
# ==========================================================================

class App:
    def __init__(self) -> None:
        core.setup_logging()
        self.settings = core.Settings.load()
        self.events: "queue.Queue[core.Event]" = queue.Queue()

        self.root = tk.Tk()
        self.root.title("Голосовой ассистент")
        self.root.configure(bg=BG)
        self.root.minsize(520, 460)
        try:
            self.root.tk.call("tk", "scaling", self.root.winfo_fpixels("1i") / 72.0)
        except tk.TclError:
            pass
        self.root.geometry(self.settings.window_geometry or "640x720")
        apply_theme(self.root)
        self._build()

        self.assistant = core.Assistant(self.settings, self.events.put)
        self.assistant.start()
        self.ready = False

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<Escape>", lambda e: self.stop())
        self.root.bind("<space>", self._on_space)
        self.root.bind("<Control-n>", lambda e: self.new_dialog())
        self.root.bind("<Control-m>", lambda e: self._toggle_mode())
        self.root.after(50, self._poll)
        self.hotkey = HotkeyListener(lambda: self.root.after(0, self.hotkey_pressed))
        self.apply_hotkey()
        self.root.after(3000, self.sync_watcher)
        self.add_info("Привет! Скажите «Привет, ассистент» или нажмите «Говорить». "
                      "Скажите «что ты умеешь», чтобы узнать команды.")

    # ---------------- интерфейс ----------------
    def _build(self) -> None:
        top = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 12))
        top.pack(fill="x")
        self.dot = tk.Canvas(top, width=12, height=12, bg=PANEL, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, 10))
        self._dot = self.dot.create_oval(1, 1, 11, 11, fill=MUTED, width=0)
        box = ttk.Frame(top, style="Panel.TFrame")
        box.pack(side="left", fill="x", expand=True)
        self.status = ttk.Label(box, text="Запуск…", style="Panel.TLabel", font=FONT_B)
        self.status.pack(anchor="w")
        self.substatus = ttk.Label(box, text="", style="PanelMuted.TLabel")
        self.substatus.pack(anchor="w")
        right = ttk.Frame(top, style="Panel.TFrame")
        right.pack(side="right")
        ttk.Label(right, text="Микрофон", style="PanelMuted.TLabel").pack(anchor="e")
        self.level = LevelBar(right)
        self.level.pack(anchor="e", pady=(3, 0))
        modebar = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 0, 16, 10))
        modebar.pack(fill="x")
        ttk.Label(modebar, text="Режим:", style="PanelMuted.TLabel").pack(side="left", padx=(0, 8))
        seg = ttk.Frame(modebar, style="Panel.TFrame")
        seg.pack(side="left")
        self.mode = tk.StringVar(value="ai" if self.settings.ai_enabled else "cmd")
        ttk.Radiobutton(seg, text="Только команды (ИИ молчит)", value="cmd", variable=self.mode, style="Seg.TRadiobutton",
                        command=self._mode_clicked, takefocus=False).pack(side="left")
        ttk.Radiobutton(seg, text="Команды + ответы ИИ", value="ai", variable=self.mode, style="Seg.TRadiobutton",
                        command=self._mode_clicked, takefocus=False).pack(side="left", padx=(2, 0))

        self.hint = ttk.Label(self.root, text="Пробел — говорить · Esc — стоп · Ctrl+N — новый диалог · Ctrl+M — режим",
                              style="Muted.TLabel", padding=(16, 0, 16, 8))
        self.hint.pack(side="bottom", fill="x")

        # кнопки
        bar = ttk.Frame(self.root, padding=(16, 6, 16, 14))
        bar.pack(side="bottom", fill="x")
        self.talk_btn = ttk.Button(bar, text="🎙  Говорить", style="Accent.TButton", command=self.listen)
        self.talk_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="■  Стоп", style="Stop.TButton", command=self.stop)
        self.stop_btn.pack(side="left", padx=(8, 0))
        ttk.Button(bar, text="⚙  Настройки", command=self.open_settings).pack(side="right")
        ttk.Button(bar, text="Новый диалог", command=self.new_dialog).pack(side="right", padx=(0, 8))
        self.pin = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Поверх окон", variable=self.pin,
                        command=lambda: self.root.attributes("-topmost", self.pin.get())).pack(side="right", padx=(0, 12))
        # ввод текстом
        entry_row = ttk.Frame(self.root, padding=(16, 4, 16, 6))
        entry_row.pack(side="bottom", fill="x")
        self.entry = ttk.Entry(entry_row, font=("Segoe UI", 11))
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda e: self.send_typed())
        self.entry.bind("<Escape>", lambda e: (self.root.focus_set(), "break"))
        ttk.Button(entry_row, text="Отправить", command=self.send_typed).pack(side="left", padx=(8, 0))
        self._placeholder = "Или напишите вопрос и нажмите Enter…"
        self._set_placeholder()
        self.entry.bind("<FocusIn>", self._clear_placeholder)
        self.entry.bind("<FocusOut>", lambda e: self._set_placeholder())

        # чат
        mid = ttk.Frame(self.root, padding=(16, 12, 16, 6))
        mid.pack(fill="both", expand=True)
        self.chat = tk.Text(mid, bg=BG, fg=TEXT, font=("Segoe UI", 11), wrap="word", relief="flat",
                            highlightthickness=0, padx=4, pady=4, cursor="arrow", spacing1=2, spacing3=2)
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.chat.yview)
        self.chat.configure(yscrollcommand=sb.set, state="disabled")
        sb.pack(side="right", fill="y")
        self.chat.pack(side="left", fill="both", expand=True)
        self.chat.tag_configure("who_user", foreground=ACCENT, font=("Segoe UI Semibold", 10), spacing1=12)
        self.chat.tag_configure("who_ai", foreground=GREEN, font=("Segoe UI Semibold", 10), spacing1=12)
        self.chat.tag_configure("who_pc", foreground=YELLOW, font=("Segoe UI Semibold", 10), spacing1=12)
        self.chat.tag_configure("time", foreground=MUTED, font=FONT_SMALL)
        self.chat.tag_configure("body", lmargin1=2, lmargin2=2)
        self.chat.tag_configure("info", foreground=MUTED, font=("Segoe UI", 10, "italic"), spacing1=10)
        self.chat.tag_configure("error", foreground=RED, spacing1=10)

    def _set_placeholder(self) -> None:
        if not self.entry.get():
            self.entry.insert(0, self._placeholder)
            self.entry.configure(foreground=MUTED)

    def _clear_placeholder(self, _e=None) -> None:
        if self.entry.get() == self._placeholder:
            self.entry.delete(0, "end")
            self.entry.configure(foreground=TEXT)

    def _on_space(self, event):
        if event.widget is self.entry or isinstance(event.widget, (ttk.Entry, tk.Entry, ttk.Combobox)):
            return None
        self.listen()
        return "break"

    # ---------------- чат ----------------
    def _append(self, parts: list[tuple[str, str]]) -> None:
        self.chat.configure(state="normal")
        at_end = self.chat.yview()[1] > 0.98
        for text, tag in parts:
            self.chat.insert("end", text, tag)
        self.chat.configure(state="disabled")
        if at_end or True:
            self.chat.see("end")

    def _sep(self) -> str:
        return "\n" if self.chat.index("end-1c") != "1.0" else ""

    def add_message(self, who: str, text: str, tag: str) -> None:
        stamp = time.strftime("%H:%M")
        self._append([(self._sep() + who, tag), (f"  {stamp}\n", "time"), (text, "body")])

    def add_info(self, text: str) -> None:
        self._append([(self._sep() + text, "info")])

    def add_error(self, text: str) -> None:
        self._append([(self._sep() + "⚠ " + text, "error")])

    # ---------------- действия ----------------
    def listen(self) -> None:
        if not self.ready:
            return
        if self.assistant.state in ("wait",):
            self.assistant.listen_now()
        elif self.assistant.state == "speak":
            self.assistant.cancel()
            self.root.after(250, self.assistant.listen_now)

    def _mode_clicked(self) -> None:
        on = self.mode.get() == "ai"
        if on != self.settings.ai_enabled:
            self.assistant.set_ai_enabled(on)
            self.add_info("Режим «Команды + ИИ»: команды и ответы на вопросы." if on else
                          "Режим «Только команды»: выполняю команды, ИИ молчит.")

    def _toggle_mode(self) -> None:
        self.mode.set("cmd" if self.mode.get() == "ai" else "ai")
        self._mode_clicked()

    def _flash(self) -> None:
        """Мигнуть кнопкой на панели задач, если окно не активно (напоминание)."""
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            ctypes.windll.user32.FlashWindow(hwnd, True)
        except Exception:  # noqa: BLE001
            pass

    def _update_substatus(self) -> None:
        sel = self.settings.ai_model.strip()
        if not sel or sel == core.AUTO_MODEL:
            cur = getattr(self, "current_model", None)
            model = f"авто ({core.short_model(cur)})" if cur else "авто"
        else:
            model = core.short_model(sel)
        self.substatus.configure(text=f"ИИ: {model} · микрофон: {self.settings.input_device}")

    def apply_hotkey(self) -> None:
        key = self.settings.hotkey

        def done(ok: bool) -> None:
            if not ok:
                self.add_error(f"Клавиша {key} уже занята другой программой — выберите другую в настройках.")

        self.hotkey.set(key, done)
        keytxt = f"{key} (в любом окне) или Пробел" if key in HOTKEYS else "Пробел"
        self.hint.configure(text=f"{keytxt} — говорить · Esc — стоп · Ctrl+N — новый диалог · Ctrl+M — режим")

    def sync_watcher(self) -> None:
        """Фоновый сторож клавиши: держит её, пока окно закрыто; автозагрузка с Windows."""
        on = bool(self.settings.hotkey_launch and self.settings.hotkey in HOTKEYS)
        try:
            hotkey_watch.set_autostart(on)
            if on:
                hotkey_watch.start_watcher()
        except Exception:  # noqa: BLE001
            log.exception("сторож клавиши")

    def hotkey_pressed(self) -> None:
        """Одна клавиша: ждём → слушать; слушаем → закончить фразу; говорим → перебить и слушать."""
        if not self.ready:
            return
        st = self.assistant.state
        if st == "wait":
            self.assistant.listen_now()
        elif st == "listen":
            self.assistant.finish_recording()
        elif st == "speak":
            self.assistant.cancel()
            self.root.after(250, self.assistant.listen_now)

    def stop(self) -> None:
        self.assistant.cancel()

    def new_dialog(self) -> None:
        self.assistant.ai.new_session()
        self.add_info("Начат новый диалог — ИИ забыл прошлый разговор.")

    def send_typed(self) -> None:
        text = self.entry.get().strip()
        if not text or text == self._placeholder:
            return
        self.entry.delete(0, "end")
        if self.assistant.state not in ("wait",):
            self.assistant.cancel()
        self.assistant.send_text(text)

    def open_settings(self) -> None:
        SettingsDialog(self)

    # ---------------- события движка ----------------
    def _poll(self) -> None:
        try:
            while True:
                ev = self.events.get_nowait()
                self._handle(ev)
        except queue.Empty:
            pass
        lvl = self.assistant.mic_level()
        self.level.set(lvl, self.assistant._threshold() if self.ready else None)
        self.root.after(50, self._poll)

    def _handle(self, ev: core.Event) -> None:
        if ev.kind == "state":
            st = ev.extra.get("state", "")
            self.status.configure(text=ev.text)
            self.dot.itemconfigure(self._dot, fill=STATE_COLORS.get(st, MUTED))
            busy = st in ("listen", "think", "speak")
            self.talk_btn.state(["disabled"] if st in ("listen", "think", "loading") else ["!disabled"])
            self.stop_btn.state(["!disabled"] if busy else ["disabled"])
            self._update_substatus()
        elif ev.kind == "mode":
            self.mode.set("ai" if ev.extra.get("ai") else "cmd")
        elif ev.kind == "model":
            self.current_model = ev.text
            self._update_substatus()
        elif ev.kind == "status":
            self.status.configure(text=ev.text)
        elif ev.kind == "user":
            self.add_message("Вы", ev.text, "who_user")
        elif ev.kind == "ai":
            if ev.extra.get("alert"):
                self.add_message("⏰ Напоминание", ev.text, "who_pc")
                self._flash()
            elif ev.extra.get("local"):
                self.add_message("Компьютер", ev.text, "who_pc")
            else:
                self.add_message("Ассистент", ev.text, "who_ai")
        elif ev.kind == "info":
            self.add_info(ev.text)
        elif ev.kind == "error":
            self.add_error(ev.text)
        elif ev.kind == "ready":
            self.ready = bool(ev.extra.get("ok"))
            if self.ready and "--listen" in sys.argv:   # запущен клавишей, пока был закрыт
                sys.argv.remove("--listen")
                self.root.after(200, self.assistant.listen_now)
            if not self.ready:
                self.status.configure(text="Не удалось запуститься — проверьте настройки")
                self.dot.itemconfigure(self._dot, fill=RED)

    def on_close(self) -> None:
        self.settings.window_geometry = self.root.geometry()
        self.settings.save()
        self.hotkey.stop()
        self.assistant.shutdown()
        self.root.after(150, self.root.destroy)

    def run(self) -> None:
        self.root.mainloop()


# ==========================================================================
# Настройки
# ==========================================================================

WHISPER_MODELS = [
    ("tiny", "tiny — очень быстро, неточно (75 МБ)"),
    ("base", "base — быстро (150 МБ)"),
    ("small", "small — баланс, рекомендуется (500 МБ)"),
    ("medium", "medium — точнее, медленно (1.5 ГБ)"),
    ("large-v3-turbo", "large-v3-turbo — самое точное, нужен мощный ПК (1.6 ГБ)"),
]
LANGS = [("ru", "Русский"), ("kk", "Қазақша"), ("en", "English"), ("auto", "Определять сам")]


class SettingsDialog:
    def __init__(self, app: App) -> None:
        self.app = app
        s = app.settings
        self.win = tk.Toplevel(app.root)
        self.win.title("Настройки")
        self.win.configure(bg=BG)
        self.win.transient(app.root)
        self.win.geometry("580x700")
        self.win.minsize(540, 640)
        self._test_stream = None
        self._test_level = 0.0

        nb = ttk.Notebook(self.win)
        nb.pack(fill="both", expand=True, padx=14, pady=(14, 6))

        # ---- Звук ----
        f = self._tab(nb, "Звук")
        self.in_dev = tk.StringVar(value=s.input_device)
        self.out_dev = tk.StringVar(value=s.output_device)
        ttk.Label(f, text="Микрофон (запись)").grid(row=0, column=0, columnspan=2, sticky="w")
        self.in_box = ttk.Combobox(f, textvariable=self.in_dev, state="readonly", width=48)
        self.in_box.grid(row=1, column=0, sticky="we", pady=(4, 4))
        ttk.Button(f, text="Проверить", command=self.test_mic).grid(row=1, column=1, padx=(8, 0))
        self.test_bar = LevelBar(f, width=300, height=10, bg=BG)
        self.test_bar.grid(row=2, column=0, sticky="w", pady=(2, 0))
        self.mic_hint = ttk.Label(f, text="Нажмите «Проверить» и скажите что-нибудь.", style="Muted.TLabel")
        self.mic_hint.grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 16))
        ttk.Label(f, text="Динамики / наушники (воспроизведение)").grid(row=4, column=0, columnspan=2, sticky="w")
        self.out_box = ttk.Combobox(f, textvariable=self.out_dev, state="readonly", width=48)
        self.out_box.grid(row=5, column=0, sticky="we", pady=(4, 4))
        ttk.Button(f, text="Проверить", command=self.test_speaker).grid(row=5, column=1, padx=(8, 0))
        ttk.Button(f, text="Обновить список устройств", command=self.refresh_devices).grid(
            row=6, column=0, sticky="w", pady=(16, 0))
        f.columnconfigure(0, weight=1)
        self.refresh_devices()

        # ---- Голос ----
        f = self._tab(nb, "Голос")
        self.tts = tk.BooleanVar(value=s.tts_enabled)
        self.beeps = tk.BooleanVar(value=s.beeps)
        ttk.Checkbutton(f, text="Озвучивать ответы", variable=self.tts).grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(f, text="Звуковые сигналы начала и конца записи", variable=self.beeps).grid(
            row=1, column=0, sticky="w", pady=(4, 12))
        ttk.Label(f, text="Голос").grid(row=2, column=0, sticky="w")
        voices = core.list_voices()
        self.voice = tk.StringVar(value=s.tts_voice or "Автоматически (русский)")
        ttk.Combobox(f, textvariable=self.voice, state="readonly", values=["Автоматически (русский)"] + voices,
                     width=50).grid(row=3, column=0, sticky="we", pady=(4, 2))
        if not any(("irina" in v.lower() or "pavel" in v.lower() or "russian" in v.lower()) for v in voices):
            ttk.Label(f, text="Русский голос не установлен. Параметры Windows → Время и язык → Речь → "
                              "Добавить голоса → Русский.", style="Muted.TLabel", wraplength=480).grid(
                row=4, column=0, sticky="w")
        self.rate = tk.IntVar(value=s.tts_rate)
        self.volume = tk.IntVar(value=s.tts_volume)
        self._scale(f, "Скорость речи", self.rate, -5, 6, 5, lambda v: f"{int(v):+d}")
        self._scale(f, "Громкость голоса", self.volume, 10, 100, 7, lambda v: f"{int(v)}%")
        ttk.Button(f, text="Послушать", command=self.test_speaker).grid(row=9, column=0, sticky="w", pady=(12, 0))
        f.columnconfigure(0, weight=1)

        # ---- Распознавание ----
        f = self._tab(nb, "Распознавание")
        self.wake = tk.BooleanVar(value=s.wake_enabled)
        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="w")
        ttk.Checkbutton(top, text="Ждать фразу вызова (без неё — только кнопка или пробел)",
                        variable=self.wake).pack(anchor="w")
        self.triggers = tk.BooleanVar(value=s.trigger_words)
        ttk.Checkbutton(top, text="Слова-триггеры: «открой / запусти / закрой …» + программа — без фразы вызова",
                        variable=self.triggers).pack(anchor="w", pady=(4, 0))
        ttk.Label(f, text="Фразы вызова через запятую").grid(row=1, column=0, sticky="w", pady=(10, 0))
        self.phrases = tk.StringVar(value=s.wake_phrases)
        ttk.Entry(f, textvariable=self.phrases).grid(row=2, column=0, sticky="we", pady=(4, 0))
        ttk.Label(f, text="Можно сразу: «Привет, ассистент, какая столица Канады?»", style="Muted.TLabel").grid(
            row=3, column=0, sticky="w", pady=(2, 10))
        ttk.Label(f, text="Модель распознавания речи").grid(row=4, column=0, sticky="w")
        self.whisper = tk.StringVar(value=dict(WHISPER_MODELS).get(s.whisper_model, s.whisper_model))
        ttk.Combobox(f, textvariable=self.whisper, state="readonly", values=[d for _, d in WHISPER_MODELS]).grid(
            row=5, column=0, sticky="we", pady=(4, 10))
        ttk.Label(f, text="Язык речи").grid(row=6, column=0, sticky="w")
        self.lang = tk.StringVar(value=dict(LANGS).get(s.language, s.language))
        ttk.Combobox(f, textvariable=self.lang, state="readonly", values=[d for _, d in LANGS]).grid(
            row=7, column=0, sticky="we", pady=(4, 6))
        ttk.Label(f, text="Клавиша вызова (работает в любом окне, даже в игре)").grid(
            row=12, column=0, sticky="w", pady=(10, 0))
        self.hotkey = tk.StringVar(value=s.hotkey if s.hotkey in HOTKEYS else HOTKEY_OFF)
        ttk.Combobox(f, textvariable=self.hotkey, state="readonly", values=[HOTKEY_OFF] + list(HOTKEYS)).grid(
            row=13, column=0, sticky="we", pady=(4, 0))
        hk = ttk.Frame(f)
        hk.grid(row=14, column=0, sticky="we")
        ttk.Label(hk, text="Нажали — слушает; ещё раз — закончить фразу; во время ответа — перебить.",
                  style="Muted.TLabel").pack(anchor="w")
        self.hk_launch = tk.BooleanVar(value=s.hotkey_launch)
        ttk.Checkbutton(hk, text="Клавиша запускает ассистента, даже когда он закрыт (и после перезагрузки ПК)",
                        variable=self.hk_launch).pack(anchor="w", pady=(4, 0))
        self.silence = tk.DoubleVar(value=s.silence_sec)
        self.sens = tk.DoubleVar(value=s.sensitivity)
        self._scale(f, "Пауза, после которой фраза считается законченной", self.silence, 0.8, 4.0, 8,
                    lambda v: f"{float(v):.1f} с")
        self._scale(f, "Порог голоса (больше — меньше реагирует на шум)", self.sens, 1.5, 8.0, 10,
                    lambda v: f"×{float(v):.1f}")
        f.columnconfigure(0, weight=1)

        # ---- Программы ----
        f = self._tab(nb, "Программы")
        ttk.Label(f, text="Программы ищутся в меню Пуск, реестре и на всех дисках — даже если их перенесли.",
                  style="Muted.TLabel", wraplength=500).grid(row=0, column=0, columnspan=3, sticky="w")
        self.index_info = ttk.Label(f, text="", style="Muted.TLabel")
        self.index_info.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Button(f, text="Пересканировать диски", command=self.rescan).grid(row=1, column=2, sticky="e")
        ttk.Label(f, text="Запомненные программы (голосовое имя → файл)").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(14, 4))
        self.learned = ttk.Treeview(f, columns=("name", "path"), show="headings", height=9)
        self.learned.heading("name", text="Говорить")
        self.learned.heading("path", text="Файл")
        self.learned.column("name", width=130, stretch=False)
        self.learned.column("path", width=360)
        self.learned.grid(row=3, column=0, columnspan=3, sticky="nsew")
        row = ttk.Frame(f)
        row.grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Button(row, text="Добавить программу…", command=self.add_program).pack(side="left")
        ttk.Button(row, text="Удалить", command=self.remove_program).pack(side="left", padx=(8, 0))
        ttk.Label(f, text="Если программа открывается не та — добавьте её вручную: выберите .exe и скажите, "
                          "как её называть.", style="Muted.TLabel", wraplength=500).grid(
            row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))
        f.columnconfigure(0, weight=1)
        f.rowconfigure(3, weight=1)
        self._refresh_programs()

        # ---- ИИ и команды ----
        f = self._tab(nb, "ИИ и команды")
        ttk.Label(f, text="Модель ИИ").grid(row=0, column=0, sticky="w")
        sel = s.ai_model.strip()
        self.model = tk.StringVar(value=AUTO_LABEL if not sel or sel == core.AUTO_MODEL else sel)
        self.model_box = ttk.Combobox(f, textvariable=self.model, values=[AUTO_LABEL], state="readonly")
        self.model_box.grid(row=1, column=0, sticky="we", pady=(4, 2))
        ttk.Button(f, text="Обновить список", command=self.load_models).grid(row=1, column=1, padx=(8, 0))
        ttk.Label(f, text="«Авто»: сам выбирает бесплатную модель и переключается, когда у неё кончился лимит.",
                  style="Muted.TLabel", wraplength=470).grid(row=2, column=0, columnspan=2, sticky="w")
        self.paid = tk.BooleanVar(value=s.ai_allow_paid)
        ttk.Checkbutton(f, text="Если бесплатные кончились — пробовать мои платные модели (могут списать деньги)",
                        variable=self.paid).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 2))
        self.limits = ttk.Label(f, text="", style="Muted.TLabel", wraplength=470, justify="left")
        self.limits.grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 8))
        ttk.Button(f, text="Войти в аккаунт OpenCode", command=self.login).grid(row=5, column=0, sticky="w")
        self.pc = tk.BooleanVar(value=s.pc_commands)
        ttk.Checkbutton(f, text="Голосовые команды компьютера (открой, громкость, музыка, выключи…)",
                        variable=self.pc).grid(row=6, column=0, columnspan=2, sticky="w", pady=(18, 4))
        ttk.Label(f, text="Свои команды: фраза → программа, папка или сайт. Пример уже лежит в файле.",
                  style="Muted.TLabel").grid(row=7, column=0, columnspan=2, sticky="w")
        row = ttk.Frame(f)
        row.grid(row=8, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(row, text="Открыть commands.json", command=self.open_commands).pack(side="left")
        ttk.Button(row, text="Папка программы", command=lambda: os.startfile(core.APP_DIR)).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="Журнал", command=lambda: os.startfile(core.LOG_FILE) if core.LOG_FILE.exists() else None
                   ).pack(side="left", padx=(8, 0))
        f.columnconfigure(0, weight=1)

        btns = ttk.Frame(self.win, padding=(14, 6, 14, 14))
        btns.pack(fill="x")
        ttk.Button(btns, text="Сохранить", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(btns, text="Отмена", command=self.close).pack(side="right", padx=(0, 8))
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.load_models(quiet=True)
        self.win.after(60, self._tick)

    # ---- помощники ----
    @staticmethod
    def _tab(nb: ttk.Notebook, title: str) -> ttk.Frame:
        f = ttk.Frame(nb, padding=16)
        nb.add(f, text=title)
        return f

    @staticmethod
    def _scale(f, label, var, lo, hi, row, fmt) -> None:
        ttk.Label(f, text=label).grid(row=row, column=0, sticky="w", pady=(10, 0))
        line = ttk.Frame(f)
        line.grid(row=row + 1, column=0, sticky="we")
        val = ttk.Label(line, text=fmt(var.get()), width=7)
        ttk.Scale(line, from_=lo, to=hi, variable=var,
                  command=lambda v: val.configure(text=fmt(v))).pack(side="left", fill="x", expand=True)
        val.pack(side="left", padx=(8, 0))

    def refresh_devices(self) -> None:
        self.in_box.configure(values=core.list_devices("input"))
        self.out_box.configure(values=core.list_devices("output"))

    def _tick(self) -> None:
        if not self.win.winfo_exists():
            return
        if self._test_stream is not None:
            self.test_bar.set(self._test_level)
        self.win.after(60, self._tick)

    def test_mic(self) -> None:
        self._stop_test()
        import sounddevice as sd

        dev = core.resolve_device(self.in_dev.get(), "input")

        def cb(indata, frames, t, status):  # noqa: ARG001
            self._test_level = float(np.sqrt(np.mean(np.square(indata))))

        try:
            self._test_stream = sd.InputStream(device=dev, channels=1, dtype="float32", callback=cb)
            self._test_stream.start()
            self.mic_hint.configure(text="Говорите — полоска должна прыгать. Проверка выключится через 8 с.")
            self.win.after(8000, self._stop_test)
        except Exception as exc:  # noqa: BLE001
            self._test_stream = None
            self.mic_hint.configure(text=f"Не удалось открыть микрофон: {exc}")

    def _stop_test(self) -> None:
        if self._test_stream is not None:
            try:
                self._test_stream.stop()
                self._test_stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._test_stream = None
            self.test_bar.set(0)
            self.mic_hint.configure(text="Нажмите «Проверить» и скажите что-нибудь.")

    def test_speaker(self) -> None:
        dev = core.resolve_device(self.out_dev.get(), "output")
        voice = "" if self.voice.get().startswith("Автоматически") else self.voice.get()
        rate, vol = int(self.rate.get()), int(self.volume.get())

        def work():
            try:
                sp = core.Speaker()
                audio, sr = sp.synth("Привет! Так звучит мой голос.", voice, rate, vol)
                core.play_audio(audio, sr, dev)
            except Exception as exc:  # noqa: BLE001
                log.exception("тест динамика")
                self.win.after(0, lambda: messagebox.showerror("Звук", f"Не получилось: {exc}", parent=self.win))

        threading.Thread(target=work, daemon=True).start()

    # ---- программы ----
    def _finder(self):
        cmds = self.app.assistant.commands
        return cmds.finder if cmds is not None else None

    def _refresh_programs(self) -> None:
        fd = self._finder()
        if fd is None:
            self.index_info.configure(text="Индекс ещё загружается…")
            return
        if fd.scanning:
            self.index_info.configure(text="Сканирую диски…")
            self.win.after(1500, lambda: self.win.winfo_exists() and self._refresh_programs())
        elif fd.entries:
            when = time.strftime("%d.%m %H:%M", time.localtime(fd.scanned_at))
            self.index_info.configure(text=f"В индексе {len(fd.entries)} программ · обновлён {when}")
        else:
            self.index_info.configure(text="Индекс пуст — нажмите «Пересканировать диски».")
        self.learned.delete(*self.learned.get_children())
        for name, path in sorted(fd.learned.items()):
            self.learned.insert("", "end", values=(name, path))

    def rescan(self) -> None:
        fd = self._finder()
        if fd is not None:
            fd.ensure_index(force=True)
            self._refresh_programs()

    def add_program(self) -> None:
        fd = self._finder()
        if fd is None:
            return
        path = filedialog.askopenfilename(parent=self.win, title="Выберите программу",
                                          filetypes=[("Программы и ярлыки", "*.exe *.lnk *.url *.bat"),
                                                     ("Все файлы", "*.*")])
        if not path:
            return
        path = os.path.normpath(path)
        default = os.path.splitext(os.path.basename(path))[0].lower()
        name = simpledialog.askstring("Имя программы", "Как вы будете её называть голосом?\n"
                                      "Например: дискорд, моя игра, проект",
                                      initialvalue=default, parent=self.win)
        if name and name.strip():
            fd.remember(name.strip(), path)
            self._refresh_programs()

    def remove_program(self) -> None:
        fd = self._finder()
        for item in self.learned.selection():
            name = self.learned.item(item, "values")[0]
            fd.learned.pop(name, None)
        if fd is not None:
            fd._save_learned()
            self._refresh_programs()

    def load_models(self, quiet: bool = False) -> None:
        ai = self.app.assistant.ai

        def work():
            models = ai.list_models()
            if models:
                ai._models, ai._models_time = models, time.time()
            free = [m for m in models if core.is_free_model(m)]
            rest = [m for m in models if m not in free]
            values = [AUTO_LABEL] + free + rest
            lines = []
            for m, mins in ai.picker.status(ai.picker.order(models, False)):
                lines.append(f"{core.short_model(m)}: " + (f"лимит, ещё ~{mins} мин" if mins else "доступна"))

            def done():
                if not self.win.winfo_exists():
                    return
                self.model_box.configure(values=values)
                self.limits.configure(text=("Бесплатные модели — " + "; ".join(lines)) if lines else
                                      "Список моделей пуст — проверьте вход в OpenCode.")
                if not models and not quiet:
                    messagebox.showinfo("Модели", "Список пуст. Проверьте, что выполнен вход в OpenCode.",
                                        parent=self.win)
            self.win.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    def login(self) -> None:
        exe = self.app.assistant.ai.bin or core.find_opencode()
        if not exe:
            messagebox.showerror("OpenCode", "OpenCode не найден. Переустановите программу.", parent=self.win)
            return
        subprocess.Popen(["cmd", "/k", exe, "auth", "login"], creationflags=subprocess.CREATE_NEW_CONSOLE)

    def open_commands(self) -> None:
        path = core.APP_DIR / "commands.json"
        if not path.exists() and self.app.assistant.commands is not None:
            self.app.assistant.commands.reload()
        if path.exists():
            subprocess.Popen(["notepad.exe", str(path)])

    def save(self) -> None:
        s = self.app.settings
        old = (s.input_device, s.whisper_model, s.wake_enabled, s.wake_phrases, s.sensitivity, s.trigger_words)
        s.input_device = self.in_dev.get() or core.DEFAULT_DEVICE
        s.output_device = self.out_dev.get() or core.DEFAULT_DEVICE
        s.tts_enabled = self.tts.get()
        s.beeps = self.beeps.get()
        s.tts_voice = "" if self.voice.get().startswith("Автоматически") else self.voice.get()
        s.tts_rate = int(round(self.rate.get()))
        s.tts_volume = int(round(self.volume.get()))
        s.wake_enabled = self.wake.get()
        s.trigger_words = self.triggers.get()
        s.wake_phrases = self.phrases.get().strip() or core.Settings().wake_phrases
        s.whisper_model = {d: k for k, d in WHISPER_MODELS}.get(self.whisper.get(), s.whisper_model)
        s.language = {d: k for k, d in LANGS}.get(self.lang.get(), s.language)
        s.silence_sec = round(float(self.silence.get()), 1)
        s.sensitivity = round(float(self.sens.get()), 1)
        s.ai_model = core.AUTO_MODEL if self.model.get() in ("", AUTO_LABEL) else self.model.get().strip()
        s.ai_allow_paid = self.paid.get()
        self.app._update_substatus()
        s.pc_commands = self.pc.get()
        new_hotkey = "" if self.hotkey.get() == HOTKEY_OFF else self.hotkey.get()
        hotkey_changed = new_hotkey != s.hotkey
        s.hotkey = new_hotkey
        s.hotkey_launch = self.hk_launch.get()
        s.save()
        if hotkey_changed:
            self.app.apply_hotkey()
        self.app.sync_watcher()
        if self.app.assistant.commands is not None:
            self.app.assistant.commands.reload()
        new = (s.input_device, s.whisper_model, s.wake_enabled, s.wake_phrases, s.sensitivity, s.trigger_words)
        if new != old:
            self.app.assistant.cancel()
            self.app.assistant.apply_settings()
        self.app.add_info("Настройки сохранены.")
        self.close()

    def close(self) -> None:
        self._stop_test()
        self.win.destroy()


_MUTEX = None


def already_running() -> bool:
    """Второй запуск: показать уже открытое окно и выйти (иначе два микрофона и две клавиши)."""
    global _MUTEX
    import ctypes

    kernel32, user32 = ctypes.windll.kernel32, ctypes.windll.user32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _MUTEX = kernel32.CreateMutexW(None, False, "Local\\VoiceAssistantOpenCode")
    if kernel32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
        return False
    hwnd = user32.FindWindowW(None, "Голосовой ассистент")
    if hwnd:
        user32.ShowWindow(hwnd, 9)
        user32.SetForegroundWindow(hwnd)
    return True


def main() -> None:
    if "--allow-second" not in sys.argv and already_running():
        return
    try:
        App().run()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger().exception("fatal")
        try:
            messagebox.showerror("Голосовой ассистент", f"Ошибка запуска: {exc}\n\nПодробности: {core.LOG_FILE}")
        except Exception:  # noqa: BLE001
            print(exc, file=sys.stderr)


if __name__ == "__main__":
    main()
