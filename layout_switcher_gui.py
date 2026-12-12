# -*- coding: utf-8 -*-
"""Графическая оболочка переключателя раскладки (Tkinter, без лишних зависимостей).

Запуск из исходников:
    pythonw layout_switcher_gui.py

Возможности:
  * кнопка «включить / выключить» автопереключение;
  * все настройки в одном окне (пороги, задержка, звук, горячие клавиши);
  * журнал замен и счётчик исправленных слов;
  * самопроверка (--check) прямо из окна;
  * автозапуск вместе с Windows (HKCU\\...\\Run);
  * настройки сохраняются в %APPDATA%\\LayoutSwitcher\\settings.json.

Служебные аргументы:
    --settings ПУТЬ   свой файл настроек;
    --selftest        проверить запуск и выйти (для автотестов и сборки).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import json
import os
import queue
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import messagebox, ttk

APP_NAME = "Переключатель раскладки"
APP_ID = "LayoutSwitcher"
MUTEX_NAME = "Local\\LayoutSwitcher.SingleInstance"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "LayoutSwitcher"


# ---------------------------------------------------------------------------
# Пути и служебные функции
# ---------------------------------------------------------------------------
def default_settings_path() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, APP_ID, "settings.json")


def _ensure_streams() -> None:
    """В оконном exe нет stdout/stderr — уводим их в файл рядом с настройками."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        folder = os.path.dirname(default_settings_path())
        os.makedirs(folder, exist_ok=True)
        stream = open(os.path.join(folder, "app.log"), "a",
                      encoding="utf-8", buffering=1)
    except OSError:
        return
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


_ensure_streams()

import layout_switcher as ls  # noqa: E402  (после подмены потоков)


BOOL_KEYS = ("AUTO", "SWITCH_LAYOUT", "BOUNDARY_SUPPRESS", "BEEP",
             "FIX_TYPOS")
INT_KEYS = {
    "MIN_WORD": (2, 20),
    "MAX_WORD": (5, 200),
    "REPLACE_DELAY_MS": (0, 1000),
    "TYPO_MIN_LEN": (3, 20),
}
FLOAT_KEYS = {
    "MIN_MARGIN": (0.1, 6.0),
    "MIN_MARGIN_PLAIN": (0.1, 6.0),
    "SRC_MAX_PLAIN": (0.0, 6.0),
    "SRC_MAX_MIXED": (0.0, 6.0),
    "MIN_TARGET_SCORE": (0.0, 6.0),
}
HOTKEY_KEYS = ("HOTKEY_TOGGLE", "HOTKEY_FIX", "HOTKEY_UNDO", "HOTKEY_EXIT")

DEFAULTS = {k: ls.CONFIG[k] for k in
            (*BOOL_KEYS, *INT_KEYS, *FLOAT_KEYS, *HOTKEY_KEYS)}
DEFAULTS["AUTOSTART"] = False

# Значения по умолчанию для кнопки «Вернуть стандартные клавиши».
HOTKEY_DEFAULTS = {k: DEFAULTS[k] for k in HOTKEY_KEYS}

# Пресеты чувствительности: строгий / обычный / агрессивный.
PRESETS = {
    "Осторожно": {"MIN_MARGIN": 2.0, "MIN_MARGIN_PLAIN": 2.2,
                  "SRC_MAX_PLAIN": 2.5, "SRC_MAX_MIXED": 3.0,
                  "MIN_TARGET_SCORE": 2.2},
    "Обычно": {k: DEFAULTS[k] for k in FLOAT_KEYS},
    "Агрессивно": {"MIN_MARGIN": 1.0, "MIN_MARGIN_PLAIN": 1.5,
                   "SRC_MAX_PLAIN": 3.6, "SRC_MAX_MIXED": 4.0,
                   "MIN_TARGET_SCORE": 1.7},
}


def _coerce(value, like):
    """Привести значение из JSON к типу настройки по умолчанию."""
    if isinstance(like, bool):
        return bool(value)
    if isinstance(like, int):
        return int(value)
    return float(value)


def load_settings(path: str) -> dict:
    data = dict(DEFAULTS)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return data
    if not isinstance(raw, dict):
        return data
    for key, default in DEFAULTS.items():
        if key not in raw:
            continue
        try:
            data[key] = _coerce(raw[key], default)
        except (TypeError, ValueError):
            pass
    return data


def save_settings(path: str, settings: dict) -> None:
    data = {k: settings[k] for k in DEFAULTS}
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Автозапуск вместе с Windows
# ---------------------------------------------------------------------------
def autostart_command() -> str:
    exe = sys.executable
    if getattr(sys, "frozen", False):
        return f'"{exe}"'
    if exe.lower().endswith("python.exe"):
        pythonw = exe[:-4] + "w.exe"
        if os.path.exists(pythonw):
            exe = pythonw
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def autostart_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_VALUE)
            return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ,
                              autostart_command())
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


# ---------------------------------------------------------------------------
# Одноэкземплярность
# ---------------------------------------------------------------------------
_mutex_handle = None


def already_running() -> bool:
    global _mutex_handle
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool,
                                      ctypes.c_wchar_p]
    _mutex_handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return bool(_mutex_handle) and kernel32.GetLastError() == 183


# ---------------------------------------------------------------------------
# Окно
# ---------------------------------------------------------------------------
class App:
    def __init__(self, root: tk.Tk, settings_path: str | None = None):
        self.root = root
        self.settings_path = settings_path or default_settings_path()
        self.settings = load_settings(self.settings_path)
        self.settings["AUTOSTART"] = autostart_enabled()

        self.log_queue: queue.Queue = queue.Queue()
        self.fixed = 0
        self.last_fix = ""
        self.root_hwnd = 0
        self.engine = None
        self.detector = None
        self.layouts = None
        self.hook = None
        self._closed = False
        self._icon = None
        self.selftest = False

        self.labels = {
            "MIN_MARGIN": "Порог для слов с пунктуацией",
            "MIN_MARGIN_PLAIN": "Порог для обычных слов",
            "SRC_MAX_PLAIN": "Максимальная частота «сырого» слова",
            "SRC_MAX_MIXED": "То же для слов с пунктуацией",
            "MIN_TARGET_SCORE": "Минимальная частота результата",
            "MIN_WORD": "Минимальная длина слова",
            "MAX_WORD": "Максимальная длина слова",
            "REPLACE_DELAY_MS": "Пауза перед заменой, мс",
            "TYPO_MIN_LEN": "Минимальная длина опечатки",
            "HOTKEY_TOGGLE": "Включить / выключить",
            "HOTKEY_FIX": "Исправить слово вручную",
            "HOTKEY_UNDO": "Отменить замену",
            "HOTKEY_EXIT": "Выход",
        }

        self._make_vars()
        self._build_ui()
        self._set_icon()

        self.root.protocol("WM_DELETE_WINDOW", self.shutdown)
        self.root.after(60, self._start_engine)
        self.root.after(150, self._drain)
        self.root.after(500, self._tick)

    # -- переменные --------------------------------------------------------
    def _make_vars(self) -> None:
        s = self.settings
        self.v_bool = {k: tk.BooleanVar(value=bool(s[k])) for k in BOOL_KEYS}
        self.v_int = {k: tk.StringVar(value=str(s[k])) for k in INT_KEYS}
        self.v_float = {k: tk.StringVar(value=str(s[k])) for k in FLOAT_KEYS}
        self.v_hot = {k: tk.StringVar(value=str(s[k])) for k in HOTKEY_KEYS}
        self.v_autostart = tk.BooleanVar(value=bool(s["AUTOSTART"]))
        self.status_var = tk.StringVar(value="Запуск…")

    # -- интерфейс ---------------------------------------------------------
    def _build_ui(self) -> None:
        self.root.title(APP_NAME)
        self.root.geometry("720x640")
        self.root.minsize(660, 580)

        style = ttk.Style(self.root)
        for theme in ("vista", "winnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        head = ttk.Frame(self.root, padding=(14, 12, 14, 4))
        head.pack(fill="x")
        self.auto_label = tk.Label(head, text="", font=("Segoe UI", 12, "bold"))
        self.auto_label.pack(side="left")
        self.toggle_btn = ttk.Button(head, text="Выключить", width=12,
                                     command=self.toggle_auto)
        self.toggle_btn.pack(side="left", padx=(14, 0))
        ttk.Button(head, text="Выход", command=self.shutdown).pack(side="right")
        ttk.Button(head, text="Проверка", command=self.run_check).pack(
            side="right", padx=(0, 8))

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(8, 0))
        self._build_basic_tab()
        self._build_sense_tab()
        self._build_hotkey_tab()
        self._build_log_tab()

        foot = ttk.Frame(self.root, padding=(14, 8, 14, 12))
        foot.pack(fill="x")
        ttk.Button(foot, text="Применить", command=self.apply).pack(side="left")
        ttk.Button(foot, text="Сбросить", command=self.reset_settings).pack(
            side="left", padx=(8, 0))
        ttk.Label(foot, textvariable=self.status_var,
                  foreground="#444").pack(side="right")

        self._sync_auto()

    def _build_basic_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(tab, text="Основное")

        def check_row(title: str, var: tk.BooleanVar, hint: str = "") -> None:
            row = ttk.Frame(tab)
            row.pack(fill="x", pady=3)
            ttk.Checkbutton(row, text=title, variable=var).pack(anchor="w")
            if hint:
                ttk.Label(row, text=hint, foreground="#6a6a6a").pack(
                    anchor="w", padx=(24, 0))

        def num_row(title: str, var: tk.StringVar, lo: int, hi: int,
                    hint: str = "") -> None:
            row = ttk.Frame(tab)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=title, width=38).pack(side="left")
            ttk.Spinbox(row, from_=lo, to=hi, increment=1, width=7,
                        textvariable=var).pack(side="left")
            if hint:
                ttk.Label(row, text=hint, foreground="#6a6a6a").pack(
                    side="left", padx=(10, 0))

        check_row("Включать автопереключение при старте",
                  self.v_bool["AUTO"],
                  "Если выключено — после запуска включите кнопкой сверху.")
        check_row("Переключать и сам язык ввода",
                  self.v_bool["SWITCH_LAYOUT"],
                  "Иначе меняется только текст, а раскладка остаётся прежней.")
        check_row("Перехватывать пробел/Enter при замене",
                  self.v_bool["BOUNDARY_SUPPRESS"],
                  "Так слово исправляется до попадания разделителя в документ.")
        check_row("Исправлять опечатки в правильной раскладке",
                  self.v_bool["FIX_TYPOS"],
                  "Например, привкет → привет. Язык ввода при этом не меняется.")
        check_row("Звуковые сигналы", self.v_bool["BEEP"])

        ttk.Separator(tab).pack(fill="x", pady=10)
        num_row(self.labels["MIN_WORD"], self.v_int["MIN_WORD"], 2, 20)
        num_row(self.labels["MAX_WORD"], self.v_int["MAX_WORD"], 5, 200)
        num_row(self.labels["TYPO_MIN_LEN"], self.v_int["TYPO_MIN_LEN"], 3, 20,
                "Слова короче не исправляются.")
        num_row(self.labels["REPLACE_DELAY_MS"], self.v_int["REPLACE_DELAY_MS"],
                0, 1000, "0–20 мс обычно достаточно.")

        ttk.Separator(tab).pack(fill="x", pady=10)
        check_row("Запускать при входе в Windows", self.v_autostart,
                  "Прописывает программу в автозапуск текущего пользователя.")

    def _build_sense_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(tab, text="Чувствительность")

        ttk.Label(tab, text="Готовые профили:", font=("Segoe UI", 9, "bold")
                  ).pack(anchor="w")
        preset_row = ttk.Frame(tab)
        preset_row.pack(anchor="w", pady=(4, 10))
        for name, values in PRESETS.items():
            ttk.Button(preset_row, text=name,
                       command=lambda n=name: self.apply_preset(n)).pack(
                side="left", padx=(0, 6))
        ttk.Label(tab, text="Чем выше пороги, тем реже программа трогает текст "
                           "и тем больше ошибок пропускает.",
                  foreground="#6a6a6a", wraplength=640, justify="left").pack(
            anchor="w", pady=(0, 10))

        def float_row(key: str, lo: float, hi: float) -> None:
            row = ttk.Frame(tab)
            row.pack(fill="x", pady=4)
            ttk.Label(row, text=self.labels[key], width=38).pack(side="left")
            ttk.Spinbox(row, from_=lo, to=hi, increment=0.1, width=7,
                        textvariable=self.v_float[key]).pack(side="left")

        for key, (lo, hi) in FLOAT_KEYS.items():
            float_row(key, lo, hi)

        ttk.Label(
            tab,
            text=("Пороги — это разница частот (zipf) между набранным и "
                  "переставленным словом. «Осторожно» — меньше ложных "
                  "срабатываний, «Агрессивно» — больше исправлений."),
            foreground="#6a6a6a", wraplength=640, justify="left").pack(
            anchor="w", pady=(12, 0))

    def _build_hotkey_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(tab, text="Клавиши")

        ttk.Label(tab, text="Формат: pause, ctrl+pause, alt+shift+f9",
                  foreground="#6a6a6a").pack(anchor="w", pady=(0, 10))
        for key in HOTKEY_KEYS:
            row = ttk.Frame(tab)
            row.pack(fill="x", pady=5)
            ttk.Label(row, text=self.labels[key], width=30).pack(side="left")
            ttk.Entry(row, textvariable=self.v_hot[key], width=26).pack(
                side="left")

        ttk.Button(tab, text="Вернуть стандартные клавиши",
                   command=self.reset_hotkeys).pack(anchor="w", pady=(14, 0))
        ttk.Label(
            tab,
            text=("Клавиши работают в любой программе, даже когда это окно "
                  "свёрнуто. Pause — включить/выключить, Ctrl+Pause — "
                  "исправить, Alt+Pause — отменить, Ctrl+Alt+Pause — выход."),
            foreground="#6a6a6a", wraplength=640, justify="left").pack(
            anchor="w", pady=(14, 0))

    def _build_log_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text="Журнал")

        box = ttk.Frame(tab)
        box.pack(fill="both", expand=True)
        self.log_text = tk.Text(box, height=18, wrap="word", state="disabled",
                                font=("Consolas", 9))
        scroll = ttk.Scrollbar(box, orient="vertical",
                               command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        row = ttk.Frame(tab)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="Очистить", command=self.clear_log).pack(
            side="left")

    # -- иконка ------------------------------------------------------------
    def _set_icon(self) -> None:
        try:
            img = tk.PhotoImage(width=32, height=32)
            edge, body, key = "#0d1f3d", "#1f3b73", "#e8eefc"
            img.put(edge, to=(3, 2, 29, 30))
            img.put(body, to=(4, 3, 28, 29))
            for y in (8, 14, 20):
                for x in (7, 12, 17, 22):
                    img.put(key, to=(x, y, x + 3, y + 3))
            img.put(key, to=(10, 25, 22, 27))
            self.root.iconphoto(True, img)
            self._icon = img
        except tk.TclError:
            pass

    # -- запуск движка -----------------------------------------------------
    def _show_error(self, title: str, text: str) -> None:
        print(f"[{title}] {text}", file=sys.stderr)
        if self.selftest:
            return
        messagebox.showerror(title, text, parent=self.root)

    def _start_engine(self) -> None:
        if self.engine is not None or self._closed:
            return
        try:
            self.status_var.set("Загрузка словарей…")
            self.root.update_idletasks()
            # Настройки из settings.json должны действовать с самого старта,
            # а не только после кнопки «Применить».
            for key in DEFAULTS:
                if key in ls.CONFIG:
                    ls.CONFIG[key] = self.settings[key]
            self.detector = ls.Detector(ls.CONFIG)
            self.layouts = ls.LayoutSwitcher(self.log)
            engine = ls.Engine(ls.CONFIG, self.detector, self.layouts,
                               self.log, dry_run=False)

            try:
                hotkeys = {k: ls.Hotkey(str(self.settings[k]))
                           for k in HOTKEY_KEYS}
            except ValueError:
                for k in HOTKEY_KEYS:
                    self.settings[k] = HOTKEY_DEFAULTS[k]
                hotkeys = {k: ls.Hotkey(HOTKEY_DEFAULTS[k])
                           for k in HOTKEY_KEYS}
            engine.bind_hotkeys(hotkeys["HOTKEY_TOGGLE"],
                                hotkeys["HOTKEY_FIX"],
                                hotkeys["HOTKEY_UNDO"],
                                hotkeys["HOTKEY_EXIT"])

            self.root.update_idletasks()
            self.root_hwnd = int(ls.user32.GetAncestor(self.root.winfo_id(), 2))
            engine.own_window = self._is_own_window
            engine.on_fix = self._on_fix
            self.engine = engine

            hook = ls.KeyboardHook(engine)
            hook.start()
            hook.ready.wait(3.0)
            if not hook.handle:
                self._show_error(
                    APP_NAME,
                    "Не удалось установить перехват клавиатуры:\n"
                    f"{hook.error}\n\n"
                    "Запустите программу заново обычным двойным кликом.")
                self.shutdown()
                return
            self.hook = hook
            self.status_var.set("Готово.")
            self.log("Переключатель запущен.")
            self._sync_auto()

            if not (self.layouts.hkls.get(0x19) and self.layouts.hkls.get(0x09)):
                self.log("[!] В Windows должны быть установлены русский "
                         "и английский языки ввода.")
        except SystemExit as e:                      # нет wordfreq и т. п.
            self._show_error(APP_NAME, str(e))
            self.shutdown()
        except Exception:
            traceback.print_exc()
            self._show_error(
                APP_NAME,
                "Не удалось запустить переключатель:\n\n"
                + traceback.format_exc(limit=4))
            self.shutdown()

    def _is_own_window(self, hwnd) -> bool:
        return bool(self.root_hwnd) and hwnd == self.root_hwnd

    # -- действия ----------------------------------------------------------
    def _sync_auto(self) -> None:
        on = bool(self.engine.auto) if self.engine else bool(self.settings["AUTO"])
        self.auto_label.config(
            text="● Автопереключение включено" if on
            else "● Автопереключение выключено",
            fg="#1a7f37" if on else "#b42318")
        self.toggle_btn.config(text="Выключить" if on else "Включить")

    def toggle_auto(self) -> None:
        if self.engine is None:
            messagebox.showinfo(APP_NAME, "Подождите, словари ещё загружаются.",
                                parent=self.root)
            return
        with self.engine.lock:
            self.engine.auto = not self.engine.auto
        self.engine.beep("ok" if self.engine.auto else "off")
        self.log("Автопереключение: " + ("ВКЛ" if self.engine.auto else "ВЫКЛ"))
        self._sync_auto()

    def apply(self) -> bool:
        try:
            values = self._read_ui()
        except ValueError as e:
            messagebox.showerror("Настройки", str(e), parent=self.root)
            return False
        try:
            hotkeys = {k: ls.Hotkey(values[k]) for k in HOTKEY_KEYS}
        except ValueError as e:
            messagebox.showerror("Горячие клавиши",
                                 f"Неверная комбинация:\n{e}", parent=self.root)
            return False

        old_typo_min = self.settings.get("TYPO_MIN_LEN")
        self.settings.update(values)
        for key, value in values.items():
            ls.CONFIG[key] = value
        if self.detector is not None and values["FIX_TYPOS"]:
            # При смене минимальной длины словарь нужно пересобрать.
            self.detector.prepare_typos(
                rebuild=values["TYPO_MIN_LEN"] != old_typo_min)
        if self.engine is not None:
            self.engine.bind_hotkeys(hotkeys["HOTKEY_TOGGLE"],
                                     hotkeys["HOTKEY_FIX"],
                                     hotkeys["HOTKEY_UNDO"],
                                     hotkeys["HOTKEY_EXIT"])

        want = bool(self.v_autostart.get())
        try:
            set_autostart(want)
            self.settings["AUTOSTART"] = want
        except OSError as e:
            messagebox.showwarning("Автозапуск",
                                   f"Не удалось изменить автозапуск:\n{e}",
                                   parent=self.root)
        try:
            self._save()
        except OSError as e:
            messagebox.showerror("Настройки",
                                 f"Не удалось сохранить настройки:\n{e}",
                                 parent=self.root)
            return False
        self.log("Настройки применены.")
        self._sync_auto()
        return True

    def _read_ui(self) -> dict:
        values = {k: bool(v.get()) for k, v in self.v_bool.items()}
        for key, (lo, hi) in INT_KEYS.items():
            text = (self.v_int[key].get() or "").strip().replace(",", ".")
            try:
                value = int(text)
            except ValueError:
                raise ValueError(f"«{self.labels[key]}»: нужно целое число.")
            if not lo <= value <= hi:
                raise ValueError(f"«{self.labels[key]}»: допустимо "
                                 f"от {lo} до {hi}.")
            values[key] = value
        for key, (lo, hi) in FLOAT_KEYS.items():
            text = (self.v_float[key].get() or "").strip().replace(",", ".")
            try:
                value = round(float(text), 2)
            except ValueError:
                raise ValueError(f"«{self.labels[key]}»: нужно число.")
            if not lo <= value <= hi:
                raise ValueError(f"«{self.labels[key]}»: допустимо "
                                 f"от {lo} до {hi}.")
            values[key] = value
        for key in HOTKEY_KEYS:
            text = (self.v_hot[key].get() or "").strip()
            if not text:
                raise ValueError(f"«{self.labels[key]}»: укажите клавишу.")
            values[key] = text
        if values["MAX_WORD"] < values["MIN_WORD"]:
            raise ValueError("Максимальная длина слова меньше минимальной.")
        return values

    def apply_preset(self, name: str) -> None:
        for key, value in PRESETS[name].items():
            self.v_float[key].set(str(value))
        if self.apply():
            self.log(f"Профиль чувствительности: {name}.")

    def reset_settings(self) -> None:
        if not messagebox.askyesno("Сброс",
                                   "Вернуть все настройки по умолчанию?",
                                   parent=self.root):
            return
        self.settings = dict(DEFAULTS)
        self._fill_ui()
        self.v_autostart.set(False)
        self.apply()
        self.log("Настройки сброшены.")

    def reset_hotkeys(self) -> None:
        for key, value in HOTKEY_DEFAULTS.items():
            self.v_hot[key].set(str(value))

    def _fill_ui(self) -> None:
        for key, var in self.v_bool.items():
            var.set(bool(self.settings[key]))
        for key, var in self.v_int.items():
            var.set(str(self.settings[key]))
        for key, var in self.v_float.items():
            var.set(str(self.settings[key]))
        for key, var in self.v_hot.items():
            var.set(str(self.settings[key]))

    def _save(self) -> None:
        save_settings(self.settings_path, self.settings)

    # -- журнал ------------------------------------------------------------
    def log(self, msg: str) -> None:
        self.log_queue.put(("log", msg))

    def _on_fix(self, job) -> None:
        self.log_queue.put(("fix", f"{job.original} → {job.text}"))

    def _drain(self) -> None:
        try:
            while True:
                item = self.log_queue.get_nowait()
                if item[0] == "log":
                    self._append(item[1])
                elif item[0] == "fix":
                    self.fixed += 1
                    self.last_fix = item[1].strip()
                elif item[0] == "check":
                    _, code, text = item
                    for line in text.splitlines():
                        if line.strip():
                            self._append(line)
                    if code == 0:
                        messagebox.showinfo("Проверка",
                                            "Все проверки пройдены.",
                                            parent=self.root)
                    else:
                        messagebox.showwarning(
                            "Проверка",
                            "Есть ошибки — подробности в журнале.",
                            parent=self.root)
        except queue.Empty:
            pass
        if not self._closed:
            self.root.after(120, self._drain)

    def _append(self, msg: str) -> None:
        widget = self.log_text
        widget.configure(state="normal")
        lines = int(widget.index("end-1c").split(".")[0])
        if lines > 1200:
            widget.delete("1.0", "200.0")
        widget.insert("end", time.strftime("[%H:%M:%S] ") + msg + "\n")
        widget.see("end")
        widget.configure(state="disabled")

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _tick(self) -> None:
        if self._closed:
            return
        if self.engine is not None and not self.engine.running:
            # Глобальная клавиша «выход» выставляет engine.running = False.
            self.shutdown()
            return
        if self.engine is not None:
            self._sync_auto()
            try:
                lang = ls.LANG_NAMES.get(ls.foreground_hkl() & 0x3FF, "?")
            except Exception:
                lang = "?"
            parts = [f"Исправлено: {self.fixed}", f"язык: {lang}"]
            if self.last_fix:
                parts.append("последнее: " + self.last_fix)
            self.status_var.set("   ·   ".join(parts))
        if not self._closed:
            self.root.after(500, self._tick)

    def run_check(self) -> None:
        if self.detector is None:
            messagebox.showinfo(APP_NAME, "Подождите, словари ещё загружаются.",
                                parent=self.root)
            return
        self.log("Запуск самопроверки…")

        def work() -> None:
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    code = ls.selfcheck()
            except Exception:
                buf.write(traceback.format_exc())
                code = 1
            self.log_queue.put(("check", code, buf.getvalue()))

        threading.Thread(target=work, daemon=True, name="selfcheck").start()

    # -- завершение --------------------------------------------------------
    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._save()
        except Exception:
            traceback.print_exc()
        if self.engine is not None:
            try:
                self.engine.stop()
            except Exception:
                pass
        if self.hook is not None:
            try:
                self.hook.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run_selftest(self) -> int:
        """Проверка сборки: окно скрыто, движок и настройки проверяются."""
        self.selftest = True
        try:
            folder = os.path.dirname(os.path.abspath(self.settings_path))
            os.makedirs(folder, exist_ok=True)
            stream = open(os.path.join(folder, "selftest.log"), "w",
                          encoding="utf-8")
            sys.stdout = sys.stderr = stream
        except OSError:
            pass
        self.root.withdraw()
        self._start_engine()
        hook_ok = bool(self.hook is not None and self.hook.handle)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                check_code = ls.selfcheck()
        except Exception:
            buf.write(traceback.format_exc())
            check_code = 1
        print(buf.getvalue())
        saved_ok = False
        try:
            self._save()
            saved_ok = (load_settings(self.settings_path)["MIN_MARGIN"]
                        == self.settings["MIN_MARGIN"])
        except Exception:
            traceback.print_exc()
        print(f"selftest: hook={hook_ok} check={check_code} "
              f"settings={saved_ok} path={self.settings_path}")
        self.shutdown()
        return 0 if (hook_ok and check_code == 0 and saved_ok) else 1


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(add_help=True,
                                     description=APP_NAME)
    parser.add_argument("--settings", metavar="ПУТЬ", default=None,
                        help="файл настроек (по умолчанию %APPDATA%)")
    parser.add_argument("--selftest", action="store_true",
                        help="проверить запуск и выйти")
    args = parser.parse_args()

    if not args.selftest and already_running():
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(APP_NAME, "Программа уже запущена.")
        root.destroy()
        return 0

    root = tk.Tk()
    app = App(root, settings_path=args.settings)
    if args.selftest:
        return app.run_selftest()
    root.mainloop()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(APP_NAME, traceback.format_exc())
            root.destroy()
        except Exception:
            pass
        sys.exit(1)
