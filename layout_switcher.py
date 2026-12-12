# -*- coding: utf-8 -*-
"""Автопереключатель раскладки клавиатуры (своими руками «Punto Switcher»).

Если набрать русское слово в английской раскладке («ghbdtn») или английское
в русской («руддщ»), программа замечает это по частотным словарям, стирает
набранное, печатает правильное слово и переключает язык ввода.

Русские буквы б, ю, ж, э, х, ъ живут на клавишах пунктуации, поэтому слова
вроде «,skj» («было») или «ghbdtn/» («привет.») тоже распознаются.

Кроме того, программа исправляет опечатки в уже правильной раскладке
(«привкет» → «привет», «карова» → «корова»), не меняя язык ввода.

Работает через низкоуровневый хук клавиатуры Windows: пробел / Enter / знак
препинания, после которого слово исправляется, не доходит до приложения —
вместо него программа печатает уже исправленный текст и этот же разделитель.

Клавиши (настраиваются в CONFIG):
  Pause              — автопереключение вкл / выкл
  Ctrl+Pause         — исправить последнее слово вручную
  Alt+Pause          — отменить последнюю автозамену
  Ctrl+Alt+Pause     — выход
  Esc                — отменить накопленное слово (не исправлять его)

Запуск:
  python layout_switcher.py
  python layout_switcher.py --dry-run        # только показывать, что бы исправил
  python layout_switcher.py --detect "ghbdtn tckb hello"
  python layout_switcher.py --check          # самопроверка без хука и ввода
"""

from __future__ import annotations

import argparse
import ctypes
import queue
import string
import sys
import threading
import time
import traceback
import winsound
from ctypes import wintypes

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ---------------------------------------------------------------------------
# НАСТРОЙКИ
# ---------------------------------------------------------------------------
CONFIG = {
    # Минимальная длина слова, которое вообще проверяется.
    "MIN_WORD": 3,
    "MAX_WORD": 40,

    # Насколько слово должно быть частотнее в другой раскладке (разница zipf).
    # 1.2 — осторожно, 1.0 — агрессивнее, 2.5 — только явные случаи.
    "MIN_MARGIN": 1.2,
    # Для «чистых» слов без пунктуации порог строже: такое слово уже может
    # быть нормальным словом текущего языка (например, «рук» → «her»).
    "MIN_MARGIN_PLAIN": 1.8,
    # Если «сырое» слово и так частое в текущем языке (zipf >= этого) —
    # не трогать: значит, человек, скорее всего, писал на своём языке.
    "SRC_MAX_PLAIN": 3.0,
    # То же для слов с «подозрительной» пунктуацией. Чуть мягче, потому что
    # здесь сравниваются только буквенные куски: «,elm» — это «elm» (3.4),
    # а настоящее слово «here.» даёт 6.0 и всё равно не тронется.
    "SRC_MAX_MIXED": 3.5,
    # Минимальная частота слова в языке-цели (zipf 0..8). Ниже 2.0 — редкое.
    "MIN_TARGET_SCORE": 2.0,

    # Переключать сам язык ввода, а не только текст.
    "SWITCH_LAYOUT": True,

    # Перехватывать клавишу-разделитель (пробел/Enter/…), чтобы исправить
    # слово до того, как разделитель попадёт в документ. Именно так делает
    # Punto Switcher; при False разделитель проходит, но Enter в некоторых
    # приложениях может сработать дважды.
    "BOUNDARY_SUPPRESS": True,

    # Пауза перед заменой, мс: чтобы приложение успело отрисовать ввод.
    "REPLACE_DELAY_MS": 5,

    # Горячие клавиши.
    "HOTKEY_TOGGLE": "pause",
    "HOTKEY_FIX": "ctrl+pause",
    "HOTKEY_UNDO": "alt+pause",
    "HOTKEY_EXIT": "ctrl+alt+pause",

    "AUTO": True,          # автопереключение включено при старте
    "BEEP": True,          # звуковые сигналы на переключение/ошибку
    "DEBUG": False,        # подробный лог в консоль

    # Исправление опечаток в уже правильной раскладке («привкет» → «привет»).
    "FIX_TYPOS": True,
    # Сколько самых частых слов каждого языка держать в словаре.
    "TYPO_VOCAB": 30000,
    # Опечатки короче этого не трогаем (слишком легко ошибиться).
    "TYPO_MIN_LEN": 5,
    # Если набранное слово и так не редкое (zipf больше) — не трогать.
    # 2.2 — компромисс: «карова» (1.64) и «becouse» (2.11) ещё исправляются,
    # а нормальные редкие слова с большей частотой остаются как есть.
    "TYPO_MAX_SOURCE": 2.2,
    # Насколько частым должно быть исправление и насколько сильнее исходного.
    "MIN_TYPO_SCORE": 3.5,
    "MIN_TYPO_MARGIN": 2.0,
    # Второй кандидат должен быть хуже первого хотя бы на столько — иначе
    # непонятно, что имелось в виду, и слово остаётся как есть.
    "TYPO_CONFIDENCE": 0.8,
}

# Языки: 0x19 — русский, 0x09 — английский (primary language id).
LANG_NAMES = {0x19: "RU", 0x09: "EN"}

# ---------------------------------------------------------------------------
# Раскладки: ЙЦУКЕН <-> QWERTY
# ---------------------------------------------------------------------------
_EN_TO_RU = {
    "q": "й", "w": "ц", "e": "у", "r": "к", "t": "е", "y": "н", "u": "г",
    "i": "ш", "o": "щ", "p": "з",
    "a": "ф", "s": "ы", "d": "в", "f": "а", "g": "п", "h": "р", "j": "о",
    "k": "л", "l": "д",
    "z": "я", "x": "ч", "c": "с", "v": "м", "b": "и", "n": "т", "m": "ь",
}
_RU_TO_EN = {v: k for k, v in _EN_TO_RU.items()}

# Буквы, которые в русской раскладке стоят на клавишах пунктуации, плюс
# «зеркальные» знаки. Из-за них набранное в чужой раскладке слово может
# выглядеть как «,skj» (это «было») — такие символы тоже считаем частью слова.
_EN_TO_RU.update({
    "[": "х", "{": "Х", "]": "ъ", "}": "Ъ",
    ";": "ж", ":": "Ж", "'": "э", '"': "Э",
    ",": "б", "<": "Б", ".": "ю", ">": "Ю",
    "/": ".", "?": ",",
    "`": "ё", "~": "Ё",
    "\\": "\\", "|": "/",
    "@": '"', "#": "№", "$": ";", "^": ":", "&": "?",
})
_RU_TO_EN.update({
    "х": "[", "Х": "{", "ъ": "]", "Ъ": "}",
    "ж": ";", "Ж": ":", "э": "'", "Э": '"',
    "б": ",", "Б": "<", "ю": ".", "Ю": ">",
    "ё": "`", "Ё": "~",
    ".": "/", ",": "?",
    '"': "@", "№": "#", ";": "$", ":": "^", "?": "&", "/": "|",
})

# Символы, которые могут оказаться буквой «чужой» раскладки. Только они
# накапливаются в буфере слова: остаток строки режется по остальной пунктуации.
SUSPICIOUS = set("[];',./`{}:\"<>?~")

_RU_LETTERS = set("абвгдеёжзийклмнопрстуфхцчшщъыьэюя")
_EN_LETTERS = set(string.ascii_letters)
_EN_LOWER = set(string.ascii_lowercase)

# --- поиск опечаток --------------------------------------------------------
# Штрафы за вид правки: чем правдоподобнее опечатка, тем меньше штраф.
# Замена «а↔о» и «е↔и» — классические ошибки, а замена согласной —
# уже подозрительна, поэтому при выборе между кандидатами она проигрывает.
_TYPO_EDIT_PENALTY = 0.8       # лишняя / пропущенная буква
_TYPO_TRANSPOSE_PENALTY = 0.6  # перестановка соседних букв
_TYPO_CHEAP_PENALTY = 0.1      # «похожие» гласные: а↔о, е↔и, …
_TYPO_VOWEL_PENALTY = 1.3      # разные гласные
_TYPO_CONSONANT_PENALTY = 1.3  # замена согласной (или гласной на согласную)

_RU_VOWELS = set("аеёиоуыэюя")
_EN_VOWELS = set("aeiouy")
_TYPO_CHEAP_PAIRS = {
    "ru": (set("ао"), set("еи"), set("яе"), set("ую"), set("ыи"), set("эе")),
    "en": (set("ae"), set("ei"), set("ou"), set("ao"), set("iy"), set("ue")),
}


def is_russian_char(ch: str) -> bool:
    return ch.lower() in _RU_LETTERS


def is_english_char(ch: str) -> bool:
    return ch in _EN_LETTERS


def is_letter(ch: str) -> bool:
    return is_russian_char(ch) or is_english_char(ch)


def is_word_char(ch: str) -> bool:
    """Буква или «подозрительная» пунктуация (возможная буква чужой раскладки)."""
    return is_letter(ch) or ch in SUSPICIOUS


def word_script(word: str) -> str | None:
    """'ru' / 'en' для слова из букв одного алфавита, иначе None."""
    has_ru = any(is_russian_char(ch) for ch in word)
    has_en = any(is_english_char(ch) for ch in word)
    if has_ru and not has_en:
        return "ru"
    if has_en and not has_ru:
        return "en"
    return None


def _cheap_vowel_pair(lang: str, a: str, b: str) -> bool:
    """Похожи ли гласные настолько, что их путают чаще обычного."""
    return any(a in pair and b in pair for pair in _TYPO_CHEAP_PAIRS[lang])


def swap_layout(text: str) -> str:
    """Переставляет символы в другую раскладку, сохраняя регистр."""
    out = []
    for ch in text:
        low = ch.lower()
        if low in _EN_TO_RU:
            dst = _EN_TO_RU[low]
        elif low in _RU_TO_EN:
            dst = _RU_TO_EN[low]
        else:
            out.append(ch)
            continue
        out.append(dst.upper() if ch.isupper() and dst.isalpha() else dst)
    return "".join(out)


# ---------------------------------------------------------------------------
# Win32
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

HHOOK = ctypes.c_void_p
LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t

WH_KEYBOARD_LL = 13
HC_ACTION = 0
WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_QUIT = 0x0012
WM_INPUTLANGCHANGEREQUEST = 0x0050
LLKHF_INJECTED = 0x10
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_BACK, VK_TAB, VK_RETURN, VK_SHIFT = 0x08, 0x09, 0x0D, 0x10
VK_CONTROL, VK_MENU, VK_PAUSE, VK_CAPITAL = 0x11, 0x12, 0x13, 0x14
VK_ESCAPE, VK_SPACE = 0x1B, 0x20
VK_LSHIFT, VK_RSHIFT = 0xA0, 0xA1
VK_LCONTROL, VK_RCONTROL = 0xA2, 0xA3
VK_LMENU, VK_RMENU = 0xA4, 0xA5
VK_LWIN, VK_RWIN = 0x5B, 0x5C

MODIFIER_VKS = {
    VK_SHIFT, VK_LSHIFT, VK_RSHIFT,
    VK_CONTROL, VK_LCONTROL, VK_RCONTROL,
    VK_MENU, VK_LMENU, VK_RMENU,
    VK_LWIN, VK_RWIN,
}

# Клавиши, после которых накопленное слово уже не связано с курсором.
NAV_VKS = {VK_ESCAPE, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
           0x2D, 0x2E}  # pgup/pgdn/end/home/arrows/ins/del


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = (
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG), ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    )


class KEYBDINPUT(ctypes.Structure):
    _fields_ = (
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    )


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = (
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    )


class _INPUTUNION(ctypes.Union):
    _fields_ = (("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT))


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = (("type", wintypes.DWORD), ("u", _INPUTUNION))


LowLevelKeyboardProc = ctypes.WINFUNCTYPE(
    LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int, LowLevelKeyboardProc, ctypes.c_void_p, wintypes.DWORD]
user32.SetWindowsHookExW.restype = HHOOK
user32.UnhookWindowsHookEx.argtypes = [HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                               wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                            ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
user32.GetKeyboardLayout.restype = ctypes.c_void_p
user32.GetKeyboardLayoutList.argtypes = [ctypes.c_int,
                                         ctypes.POINTER(ctypes.c_void_p)]
user32.GetKeyboardLayoutList.restype = ctypes.c_int
user32.ToUnicodeEx.argtypes = [
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_ubyte),
    wintypes.LPWSTR, ctypes.c_int, wintypes.UINT, ctypes.c_void_p]
user32.ToUnicodeEx.restype = ctypes.c_int
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
user32.MapVirtualKeyExW.restype = wintypes.UINT
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = ctypes.c_void_p
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


# ---------------------------------------------------------------------------
# Ввод: отправка нажатий
# ---------------------------------------------------------------------------
def _key_event(vk: int, scan: int, up: bool = False,
               unicode: bool = False) -> INPUT:
    flags = 0
    if up:
        flags |= KEYEVENTF_KEYUP
    if unicode:
        flags |= KEYEVENTF_UNICODE
    return INPUT(type=INPUT_KEYBOARD,
                 ki=KEYBDINPUT(wVk=0 if unicode else vk, wScan=scan,
                               dwFlags=flags, time=0, dwExtraInfo=0))


def send_events(events: list[INPUT]) -> None:
    if not events:
        return
    arr = (INPUT * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def type_unicode(text: str) -> None:
    events = []
    for ch in text:
        if ch in "\r\n":
            events += [_key_event(VK_RETURN, 0x1C), _key_event(VK_RETURN, 0x1C, True)]
            continue
        code = ord(ch)
        if code > 0xFFFF:
            continue
        events.append(_key_event(0, code, unicode=True))
        events.append(_key_event(0, code, up=True, unicode=True))
    send_events(events)


def tap_vk(vk: int, scan: int) -> None:
    send_events([_key_event(vk, scan), _key_event(vk, scan, up=True)])


def press_backspaces(count: int) -> None:
    events = []
    for _ in range(count):
        events.append(_key_event(VK_BACK, 0x0E))
        events.append(_key_event(VK_BACK, 0x0E, up=True))
    send_events(events)


def hkl_of_window(hwnd) -> int:
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    return int(user32.GetKeyboardLayout(tid) or 0)


def foreground_hkl() -> int:
    return hkl_of_window(user32.GetForegroundWindow())


def char_from_key(vk: int, scan: int, shift: bool, caps: bool,
                  hkl: int) -> str:
    """Символ, который клавиша даст в указанной раскладке (как в приложении)."""
    state = (ctypes.c_ubyte * 256)()
    if shift:
        state[0x10] = 0x80
    if caps:
        state[0x14] = 0x01
    buf = ctypes.create_unicode_buffer(8)
    n = user32.ToUnicodeEx(vk, scan, state, buf, 8, 0, hkl or None)
    if n == -1:  # мёртвая клавиша — второй вызов сбрасывает её состояние
        user32.ToUnicodeEx(vk, scan, state, buf, 8, 0, hkl or None)
        return ""
    if n <= 0:
        return ""
    return buf.value


# ---------------------------------------------------------------------------
# Язык ввода активного окна
# ---------------------------------------------------------------------------
class LayoutSwitcher:
    """Переключение языка ввода чужого окна (WM_INPUTLANGCHANGEREQUEST)."""

    def __init__(self, log):
        self.log = log
        self.hkls: dict[int, int] = {}
        for h in self._list_layouts():
            self.hkls.setdefault(h & 0x3FF, h)
        self.warned: set[str] = set()

    @staticmethod
    def _list_layouts() -> list[int]:
        n = user32.GetKeyboardLayoutList(0, None)
        if n <= 0:
            return []
        arr = (ctypes.c_void_p * n)()
        user32.GetKeyboardLayoutList(n, arr)
        return [int(arr[i] or 0) for i in range(n)]

    def available(self) -> list[str]:
        return [LANG_NAMES[k] for k in self.hkls if k in LANG_NAMES]

    def current(self) -> str:
        hkl = foreground_hkl()
        return LANG_NAMES.get(hkl & 0x3FF, "??")

    def switch_to(self, lang: str) -> bool:
        key = 0x19 if lang == "ru" else 0x09
        hkl = self.hkls.get(key)
        if not hkl:
            if lang not in self.warned:
                self.warned.add(lang)
                self.log(f"Раскладка {lang.upper()} не установлена в Windows — "
                         "меняю только текст.")
            return False

        hwnd = user32.GetForegroundWindow()
        tid = user32.GetWindowThreadProcessId(hwnd, None)
        if int(user32.GetKeyboardLayout(tid) or 0) == hkl:
            return True

        user32.PostMessageW(hwnd, WM_INPUTLANGCHANGEREQUEST, 0, hkl)
        if self._wait_layout(tid, hkl, 0.25):
            return True

        # Некоторые приложения игнорируют сообщение — жмём Alt+Shift.
        send_events([_key_event(VK_LMENU, 0x38)])
        time.sleep(0.01)
        send_events([_key_event(VK_LSHIFT, 0x2A), _key_event(VK_LSHIFT, 0x2A, True)])
        time.sleep(0.01)
        send_events([_key_event(VK_LMENU, 0x38, up=True)])
        if self._wait_layout(tid, hkl, 0.25):
            return True
        self.log("Не удалось переключить язык ввода в активном окне.")
        return False

    @staticmethod
    def _wait_layout(tid: int, hkl: int, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if int(user32.GetKeyboardLayout(tid) or 0) == hkl:
                return True
            time.sleep(0.01)
        return False


# ---------------------------------------------------------------------------
# Определение «не та раскладка»
# ---------------------------------------------------------------------------
class Fix:
    """Результат анализа буфера."""
    __slots__ = ("text", "lang", "src_lang", "word", "margin", "typo")

    def __init__(self, text: str, lang: str | None, src_lang: str, word: str,
                 margin: float = 0.0, typo: bool = False):
        self.text = text          # что напечатать вместо буфера
        self.lang = lang          # какой язык включить ("ru"/"en"/None)
        self.src_lang = src_lang  # язык, который был включён
        self.word = word          # распознанное слово (для лога)
        self.margin = margin
        self.typo = typo          # True — исправлена опечатка, язык не меняем


class Detector:
    def __init__(self, cfg):
        try:
            from wordfreq import zipf_frequency
        except ImportError:
            raise SystemExit(
                "Не установлена библиотека wordfreq.\n"
                "Установите её:  python -m pip install wordfreq")
        self._zipf = zipf_frequency
        self.cfg = cfg
        self._cache: dict[tuple[str, str], float] = {}
        # Словари частых слов для поиска опечаток: язык → {слово: zipf}.
        self._typo_vocab: dict[str, dict[str, float]] = {}
        self._typo_cache: dict[tuple[str, str], str] = {}
        if cfg["FIX_TYPOS"]:
            self.prepare_typos()
        self.warm_up()

    def _score(self, word: str, lang: str) -> float:
        key = (word, lang)
        val = self._cache.get(key)
        if val is None:
            val = self._zipf(word, lang)
            if len(self._cache) > 20000:
                self._cache.clear()
            self._cache[key] = val
        return val

    def warm_up(self) -> None:
        for w in ("привет", "hello", "раскладка", "keyboard", ",skj", "ghbdtn/"):
            self._score(w, "ru")
            self._score(w, "en")

    # -- словарь и кандидаты для опечаток ---------------------------------
    def _build_typo_vocab(self, lang: str) -> dict[str, float]:
        from wordfreq import top_n_list
        min_len = max(2, int(self.cfg["TYPO_MIN_LEN"]) - 1)
        max_len = int(self.cfg["MAX_WORD"])
        vocab: dict[str, float] = {}
        for word in top_n_list(lang, int(self.cfg["TYPO_VOCAB"])):
            low = word.lower()
            if len(low) < min_len or len(low) > max_len:
                continue
            if not low.isalpha() or word_script(low) != lang:
                continue
            vocab[low] = float(self._zipf(low, lang))
        return vocab

    def prepare_typos(self, rebuild: bool = False) -> None:
        """Построить словари для поиска опечаток (один раз, при старте)."""
        if rebuild:
            self._typo_vocab.clear()
            self._typo_cache.clear()
        for lang in ("ru", "en"):
            if lang not in self._typo_vocab:
                self._typo_vocab[lang] = self._build_typo_vocab(lang)

    @staticmethod
    def _typo_candidates(lang: str, word: str) -> dict[str, float]:
        """Все слова на расстоянии одной правки: вариант → штраф."""
        letters = _RU_LETTERS if lang == "ru" else _EN_LOWER
        vowels = _RU_VOWELS if lang == "ru" else _EN_VOWELS
        out: dict[str, float] = {}

        def add(candidate: str, penalty: float) -> None:
            if candidate == word:
                return
            old = out.get(candidate)
            if old is None or penalty < old:
                out[candidate] = penalty

        n = len(word)
        for i in range(n):                       # лишняя буква
            # Лишняя гласная в самом конце — обычно не опечатка, а окончание
            # или название; такие слова лучше не трогать.
            if i == n - 1 and word[i] in vowels:
                continue
            add(word[:i] + word[i + 1:], _TYPO_EDIT_PENALTY)
        for i in range(n - 1):                   # перестановка соседних
            if word[i] != word[i + 1]:
                add(word[:i] + word[i + 1] + word[i] + word[i + 2:],
                    _TYPO_TRANSPOSE_PENALTY)
        for i in range(n):                       # замена буквы
            for ch in letters:
                if ch == word[i]:
                    continue
                if ch in vowels and word[i] in vowels:
                    penalty = (_TYPO_CHEAP_PENALTY
                               if _cheap_vowel_pair(lang, ch, word[i])
                               else _TYPO_VOWEL_PENALTY)
                else:
                    penalty = _TYPO_CONSONANT_PENALTY
                add(word[:i] + ch + word[i + 1:], penalty)
        for i in range(n + 1):                   # пропущенная буква
            for ch in letters:
                add(word[:i] + ch + word[i:], _TYPO_EDIT_PENALTY)
        return out

    def _typo_fix(self, part: str, lang: str) -> Fix | None:
        """Исправить опечатку в слове, набранном в правильной раскладке."""
        cfg = self.cfg
        if not cfg["FIX_TYPOS"]:
            return None
        if not part.isalpha() or word_script(part) != lang:
            return None
        if not int(cfg["TYPO_MIN_LEN"]) <= len(part) <= int(cfg["MAX_WORD"]):
            return None
        # Смешанный регистр и аббревиатуры не трогаем; «Привкет» → «Привет».
        if part.isupper():
            return None
        capitalize = part[:1].isupper()
        if not part.islower() and not (capitalize and part[1:].islower()):
            return None

        low = part.lower()
        cached = self._typo_cache.get((low, lang))
        if cached is not None:
            if not cached:
                return None
            if capitalize:
                cached = cached[:1].upper() + cached[1:]
            return Fix(cached, None, lang, part, typo=True)

        if lang not in self._typo_vocab:
            self.prepare_typos()
        vocab = self._typo_vocab.get(lang, {})
        source = vocab.get(low)
        if source is None:
            source = self._score(low, lang)
        if source > cfg["TYPO_MAX_SOURCE"]:
            self._typo_cache[(low, lang)] = ""
            return None

        scored = sorted(
            ((vocab[w] - penalty, vocab[w], w)
             for w, penalty in self._typo_candidates(lang, low).items()
             if w in vocab),
            reverse=True)
        if not scored:
            self._typo_cache[(low, lang)] = ""
            return None

        best, best_raw, best_word = scored[0]
        second = scored[1][0] if len(scored) > 1 else 0.0
        if cfg["DEBUG"]:
            print(f"    [typo] {part!r}: исходное={source:.2f}, "
                  f"кандидаты={[(round(s, 2), w) for s, _, w in scored[:3]]}")
        if not (best_raw >= cfg["MIN_TYPO_SCORE"]
                and best_raw - source >= cfg["MIN_TYPO_MARGIN"]
                and best - second >= cfg["TYPO_CONFIDENCE"]):
            self._typo_cache[(low, lang)] = ""
            return None

        if capitalize:
            best_word = best_word[:1].upper() + best_word[1:]
        if len(self._typo_cache) > 5000:
            self._typo_cache.clear()
        self._typo_cache[(low, lang)] = best_word.lower()
        return Fix(best_word, None, lang, part, best_raw - source, typo=True)

    @staticmethod
    def _spans(buf: str) -> list[tuple[int, int]]:
        """Варианты «где в буфере собственно слово»: края могут быть
        пунктуацией, которая при неверной раскладке является буквой."""
        n = len(buf)
        lead = 0
        while lead < n and buf[lead] in SUSPICIOUS:
            lead += 1
        trail = n
        while trail > lead and buf[trail - 1] in SUSPICIOUS:
            trail -= 1
        spans = set()
        for start in (0, lead):
            for end in (trail, n):
                if end - start > 0:
                    spans.add((start, end))
        return sorted(spans)

    @staticmethod
    def _letter_runs(text: str) -> list[str]:
        runs, cur = [], []
        for ch in text:
            if is_letter(ch):
                cur.append(ch)
            elif cur:
                runs.append("".join(cur))
                cur = []
        if cur:
            runs.append("".join(cur))
        return runs

    def _src_plausibility(self, part: str, lang: str, plain: bool) -> float:
        """Насколько набранное похоже на нормальное слово текущего языка.

        Для слова с «подозрительной» пунктуацией смотрим на его буквенные
        куски: «here.» — это слово here, а «[e;t» — случайные буквы.
        """
        if plain:
            return self._score(part.lower(), lang)
        runs = [r for r in self._letter_runs(part) if len(r) >= 3]
        return max((self._score(r.lower(), lang) for r in runs), default=0.0)

    def analyse(self, buf: str, force: bool = False) -> Fix | None:
        """Разобрать буфер: вернуть исправление или None."""
        cfg = self.cfg
        if not buf:
            return None

        best: tuple[int, float, Fix] | None = None
        for start, end in self._spans(buf):
            part = buf[start:end]
            src_lang = word_script(part)
            if src_lang is None:
                continue
            if sum(1 for ch in part if is_word_char(ch)) < cfg["MIN_WORD"]:
                continue
            dst_lang = "en" if src_lang == "ru" else "ru"
            fixed = swap_layout(part)
            if fixed == part or word_script(fixed) != dst_lang:
                continue

            plain = all(is_letter(ch) for ch in part)
            score_src = self._src_plausibility(part, src_lang, plain)
            score_dst = self._score(fixed.lower(), dst_lang)
            margin = score_dst - score_src
            if cfg["DEBUG"]:
                print(f"    [detect] {part!r}: {src_lang}={score_src:.2f} "
                      f"→ {fixed!r}: {dst_lang}={score_dst:.2f}")
            if not force:
                if score_dst < cfg["MIN_TARGET_SCORE"]:
                    continue
                if score_src >= (cfg["SRC_MAX_PLAIN"] if plain
                                 else cfg["SRC_MAX_MIXED"]):
                    continue
                min_margin = (cfg["MIN_MARGIN_PLAIN"] if plain
                              else cfg["MIN_MARGIN"])
                if margin < min_margin:
                    continue

            text = buf[:start] + fixed + buf[end:]
            fix = Fix(text, dst_lang, src_lang, part, margin)
            # Из подходящих вариантов берём самое длинное слово: «этого»
            # должно стать «этого», а не «того»; «ghbdtn/» → «привет.».
            key = (end - start, margin)
            if best is None or key > (best[0], best[1]):
                best = (end - start, margin, fix)

        if best is not None:
            return best[2]

        # Раскладка ни при чём — возможно, это опечатка в правильном языке.
        if cfg["FIX_TYPOS"]:
            lang = word_script(buf)
            if lang is not None:
                return self._typo_fix(buf, lang)
        return None

    def swap(self, word: str) -> str | None:
        """Совместимый короткий API: что напечатать вместо слова."""
        fix = self.analyse(word)
        return fix.text if fix else None


# ---------------------------------------------------------------------------
# Горячие клавиши
# ---------------------------------------------------------------------------
_VK_NAMES = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "pause": 0x13,
    "capslock": 0x14, "esc": 0x1B, "space": 0x20, "pageup": 0x21,
    "pagedown": 0x22, "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26,
    "right": 0x27, "down": 0x28, "insert": 0x2D, "delete": 0x2E,
    "printscreen": 0x2C, "scrolllock": 0x91, "numlock": 0x90,
    "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF,
}
for _i in range(1, 13):
    _VK_NAMES[f"f{_i}"] = 0x6F + _i
for _c in string.ascii_lowercase:
    _VK_NAMES[_c] = ord(_c.upper())
for _c in string.digits:
    _VK_NAMES[_c] = ord(_c)


class Hotkey:
    def __init__(self, spec: str):
        self.vk = 0
        self.mods: frozenset[str] = frozenset()
        mods: set[str] = set()
        for part in spec.lower().split("+"):
            part = part.strip()
            if not part:
                continue
            if part in ("ctrl", "control"):
                mods.add("ctrl")
            elif part == "shift":
                mods.add("shift")
            elif part in ("alt", "menu"):
                mods.add("alt")
            elif part in ("win", "super"):
                mods.add("win")
            elif part in _VK_NAMES:
                self.vk = _VK_NAMES[part]
            else:
                raise ValueError(f"Неизвестная клавиша в горячей клавише: {part!r}")
        if not self.vk:
            raise ValueError(f"В горячей клавише нет основной клавиши: {spec!r}")
        self.mods = frozenset(mods)


# ---------------------------------------------------------------------------
# Задание на замену текста
# ---------------------------------------------------------------------------
class Job:
    __slots__ = ("backspaces", "text", "boundary", "layout", "label",
                 "original", "src_lang")

    def __init__(self, backspaces: int, text: str, boundary, layout: str | None,
                 label: str = "", original: str = "", src_lang: str | None = None):
        self.backspaces = backspaces
        self.text = text
        self.boundary = boundary      # ("vk", vk, scan) | ("text", ch) | None
        self.layout = layout          # "ru" / "en" / None
        self.label = label
        self.original = original      # что было набрано (для отмены)
        self.src_lang = src_lang      # какой язык вернуть при отмене


def _boundary_of(vk: int, char: str):
    if vk == VK_SPACE:
        return ("vk", VK_SPACE, 0x39)
    if vk == VK_RETURN:
        return ("vk", VK_RETURN, 0x1C)
    if vk == VK_TAB:
        return ("vk", VK_TAB, 0x0F)
    if char:
        return ("text", char)
    return None


# ---------------------------------------------------------------------------
# Движок: буфер слова, решения, очередь замен
# ---------------------------------------------------------------------------
class Engine:
    def __init__(self, cfg, detector: Detector, layouts: LayoutSwitcher,
                 log, dry_run: bool = False):
        self.cfg = cfg
        self.detector = detector
        self.layouts = layouts
        self.log = log
        self.dry_run = dry_run
        self.auto = bool(cfg["AUTO"])
        self.running = True

        self.lock = threading.RLock()
        self.word = ""                 # текущее недописанное слово
        self.last_done = None          # (word, boundary) последнее законченное
        self.armed = False             # после разделителя ничего не нажато
        self.last_fix = None           # Job последней автозамены (для отмены)
        self._hwnd = None
        # Необязательные колбэки: GUI может запретить замену в своём окне и
        # получать уведомления о каждой выполненной замене.
        self.own_window = None         # callable(hwnd) -> bool
        self.on_fix = None             # callable(Job)

        self.shift = bool(user32.GetAsyncKeyState(VK_SHIFT) & 0x8000)
        self.ctrl = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
        self.alt = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
        self.win = False
        self.caps = bool(user32.GetAsyncKeyState(VK_CAPITAL) & 0x0001)

        self._down: set[int] = set()
        self._jobs: queue.Queue[Job | None] = queue.Queue()
        self._thread = threading.Thread(target=self._worker, daemon=True,
                                        name="replace-worker")
        self._thread.start()

    # -- служебное ---------------------------------------------------------
    def beep(self, kind: str = "ok") -> None:
        """Короткий звук в отдельном потоке: хук не должен ждать сигнала."""
        if not self.cfg["BEEP"]:
            return
        freq, ms = {"ok": (1050, 55), "off": (520, 70),
                    "err": (340, 120)}.get(kind, (800, 60))

        def play() -> None:
            try:
                winsound.Beep(freq, ms)
            except Exception:
                pass

        threading.Thread(target=play, daemon=True).start()

    def _mods(self) -> frozenset[str]:
        mods = set()
        if self.ctrl:
            mods.add("ctrl")
        if self.shift:
            mods.add("shift")
        if self.alt:
            mods.add("alt")
        if self.win:
            mods.add("win")
        return frozenset(mods)

    def _update_mods(self, vk: int, down: bool) -> None:
        if vk in (VK_SHIFT, VK_LSHIFT, VK_RSHIFT):
            self.shift = down
        elif vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL):
            self.ctrl = down
        elif vk in (VK_MENU, VK_LMENU, VK_RMENU):
            self.alt = down
        elif vk in (VK_LWIN, VK_RWIN):
            self.win = down
        elif vk == VK_CAPITAL and down:
            self.caps = not self.caps

    def _submit(self, job: Job) -> None:
        if self.dry_run:
            self.log(f"[dry-run] стереть {job.backspaces} "
                     f"и напечатать «{job.text}» {job.layout or ''}".rstrip())
            return
        self._jobs.put(job)

    def _worker(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            try:
                self._execute(job)
            except Exception:
                self.log("Ошибка при замене текста:")
                traceback.print_exc()

    def _execute(self, job: Job) -> None:
        time.sleep(max(0, self.cfg["REPLACE_DELAY_MS"]) / 1000.0)
        if job.layout and self.cfg["SWITCH_LAYOUT"]:
            self.layouts.switch_to(job.layout)
        press_backspaces(job.backspaces)
        if job.text:
            type_unicode(job.text)
        if job.boundary:
            if job.boundary[0] == "vk":
                tap_vk(job.boundary[1], job.boundary[2])
            else:
                type_unicode(job.boundary[1])
        if job.label:
            self.log(job.label)
        if self.on_fix is not None:
            try:
                self.on_fix(job)
            except Exception:
                traceback.print_exc()

    # -- хук ---------------------------------------------------------------
    def on_keyup(self, kb) -> None:
        vk = kb.vkCode
        if vk in MODIFIER_VKS:
            self._update_mods(vk, False)
        self._down.discard(vk)

    def on_keydown(self, kb) -> bool:
        """Вернуть True, если клавишу нужно подавить (не пускать в приложение)."""
        vk, scan = kb.vkCode, kb.scanCode
        self._update_mods(vk, True)

        if vk in MODIFIER_VKS:
            return False

        # Смена активного окна = новый текст, старый буфер не актуален.
        hwnd = user32.GetForegroundWindow()
        if hwnd != self._hwnd:
            self._hwnd = hwnd
            with self.lock:
                self.word = ""
                self.last_done = None
                self.armed = False

        repeat = vk in self._down
        self._down.add(vk)

        # 1) Горячие клавиши.
        if not repeat and self._hotkey(vk):
            return True

        # В своём окне (настройки, журнал) текст не исправляем.
        if self.own_window is not None and self.own_window(hwnd):
            with self.lock:
                self.word = ""
            return False

        # 2) Любая обычная клавиша отменяет возможность «отменить замену».
        with self.lock:
            self.last_fix = None
            self.armed = False

        # 3) Backspace правит буфер.
        if vk == VK_BACK:
            with self.lock:
                self.word = self.word[:-1]
            return False
        if vk in NAV_VKS:
            with self.lock:
                self.word = ""
                self.last_done = None
                self.armed = False
            return False

        # 4) Символ.
        char = ""
        if not (self.ctrl or self.alt):
            char = char_from_key(vk, scan, self.shift, self.caps,
                                 hkl_of_window(hwnd))
            if len(char) != 1:
                char = ""

        if char and is_word_char(char):
            with self.lock:
                if len(self.word) >= self.cfg["MAX_WORD"]:
                    self.word = ""
                self.word += char
            return False

        if char and (char.isprintable() or char in "\t\r\n"):
            return self._on_boundary(char, vk)

        # Непечатаемые клавиши (стрелки уже обработаны) — сбросить слово.
        with self.lock:
            self.word = ""
        return False

    def _on_boundary(self, char: str, vk: int) -> bool:
        boundary = _boundary_of(vk, char)
        with self.lock:
            word = self.word
            self.word = ""
            self.last_done = (word, boundary) if word else None
            self.armed = bool(word) and boundary is not None

        if (not word or not self.auto
                or self._mods() & {"ctrl", "alt", "win"}):
            return False

        fix = self.detector.analyse(word)
        if not fix:
            return False

        # Если разделитель перехватываем — его напечатаем сами после замены.
        # Если нет — он уже ушёл в приложение, и повторять его нельзя.
        suppress = bool(self.cfg["BOUNDARY_SUPPRESS"])
        lang = fix.lang
        if fix.typo:
            label = f"опечатка: {word} → {fix.text}"
        else:
            label = (f"{word} → {fix.text}   "
                     f"({LANG_NAMES.get(0x19 if lang == 'ru' else 0x09, lang)})")
        job = Job(len(word), fix.text, boundary if suppress else None, lang,
                  original=word, src_lang=fix.src_lang, label=label)
        with self.lock:
            if self.dry_run:
                # В режиме показа ничего не печатаем, значит и отменять нечего.
                self.last_fix = None
                self.armed = False
            else:
                self.last_fix = job
        self._submit(job)

        if self.dry_run:
            return False
        return suppress

    # -- ручные действия ----------------------------------------------------
    def _hotkey(self, vk: int) -> bool:
        mods = self._mods()
        cfg = self.cfg
        if vk == self._hk_fix.vk and mods == self._hk_fix.mods:
            self.fix_last(force=True)
            return True
        if vk == self._hk_undo.vk and mods == self._hk_undo.mods:
            self.undo_last()
            return True
        if vk == self._hk_toggle.vk and mods == self._hk_toggle.mods:
            with self.lock:
                self.auto = not self.auto
            self.log("Автопереключение: " + ("ВКЛ" if self.auto else "ВЫКЛ"))
            self.beep("ok" if self.auto else "off")
            return True
        if vk == self._hk_exit.vk and mods == self._hk_exit.mods:
            self.log("Выход.")
            self.running = False
            return True
        return False

    def bind_hotkeys(self, toggle: Hotkey, fix: Hotkey, undo: Hotkey,
                     exit_: Hotkey) -> None:
        self._hk_toggle, self._hk_fix = toggle, fix
        self._hk_undo, self._hk_exit = undo, exit_

    def fix_last(self, force: bool = False) -> None:
        """Принудительно исправить текущее или последнее слово."""
        with self.lock:
            word, boundary = "", None
            if self.word:
                word, boundary = self.word, None
                self.word = ""
            elif self.armed and self.last_done:
                word, boundary = self.last_done
                self.armed = False
            self.last_fix = None

        if not word or word_script(word) is None:
            self.beep("err")
            self.log("Нечего исправлять: слово не набрано.")
            return
        # Сначала пробуем обычные правила (раскладку и опечатку). Если ничего
        # не нашлось — принудительно меняем раскладку, как раньше.
        fix = self.detector.analyse(word)
        if fix is None:
            fix = self.detector.analyse(word, force=True)
        text = fix.text if fix else swap_layout(word)
        if text == word:
            self.beep("err")
            return
        src_lang = fix.src_lang if fix else word_script(word)
        lang = fix.lang if fix else ("en" if src_lang == "ru" else "ru")
        backspaces = len(word) + (1 if boundary else 0)
        if fix is not None and fix.typo:
            label = f"вручную (опечатка): {word} → {text}"
        else:
            label = f"вручную: {word} → {text}"
        job = Job(backspaces, text, boundary, lang, original=word,
                  src_lang=src_lang, label=label)
        self._submit(job)

    def undo_last(self) -> None:
        with self.lock:
            job = self.last_fix
            self.last_fix = None
        if job is None:
            self.beep("err")
            self.log("Отменять нечего.")
            return
        back_lang = job.src_lang or ("en" if job.layout == "ru" else "ru")
        backspaces = len(job.text) + (1 if job.boundary else 0)
        undo = Job(backspaces, job.original, job.boundary, back_lang,
                   original=job.text, src_lang=job.layout,
                   label=f"отменено: {job.text} → {job.original}")
        self._submit(undo)

    # -- остановка ---------------------------------------------------------
    def stop(self) -> None:
        self._jobs.put(None)


# ---------------------------------------------------------------------------
# Хук клавиатуры
# ---------------------------------------------------------------------------
class KeyboardHook(threading.Thread):
    def __init__(self, engine: Engine):
        super().__init__(daemon=True, name="keyboard-hook")
        self.engine = engine
        self.error: str | None = None
        self.ready = threading.Event()
        self.handle = None
        self.tid = 0
        self._proc = LowLevelKeyboardProc(self._dispatch)

    def run(self) -> None:
        self.tid = kernel32.GetCurrentThreadId()
        self.handle = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, self._proc, kernel32.GetModuleHandleW(None), 0)
        if not self.handle:
            self.error = f"SetWindowsHookEx завершился ошибкой {ctypes.get_last_error()}"
            self.ready.set()
            return
        self.ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnhookWindowsHookEx(self.handle)
        self.handle = None

    def stop(self) -> None:
        if self.tid:
            user32.PostThreadMessageW(self.tid, WM_QUIT, 0, 0)

    def _dispatch(self, nCode: int, wParam: int, lParam: int) -> int:
        try:
            if nCode == HC_ACTION:
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (kb.flags & LLKHF_INJECTED):
                    if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        if self.engine.on_keydown(kb):
                            return 1
                    elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                        self.engine.on_keyup(kb)
        except Exception:
            if CONFIG["DEBUG"]:
                traceback.print_exc()
        return user32.CallNextHookEx(None, nCode, wParam, lParam)


# ---------------------------------------------------------------------------
# Самопроверка (python layout_switcher.py --check)
# ---------------------------------------------------------------------------
def _os_char(scan: int, shift: bool, hkl: int) -> str:
    vk = user32.MapVirtualKeyExW(scan, 3, hkl)  # MAPVK_VSC_TO_VK_EX
    return char_from_key(vk, scan, shift, False, hkl)


def selfcheck() -> int:
    ok = True
    fails = 0

    def check(cond: bool, title: str, details: str = "") -> None:
        nonlocal ok, fails
        mark = "OK  " if cond else "FAIL"
        print(f"  [{mark}] {title}" + (f"  {details}" if details and not cond else ""))
        if not cond:
            ok = False
            fails += 1

    print("1. Таблица раскладок")
    pairs = {"q": "й", "w": "ц", "e": "у", "r": "к", "t": "е", "y": "н",
             "u": "г", "i": "ш", "o": "щ", "p": "з", "a": "ф", "s": "ы",
             "d": "в", "f": "а", "g": "п", "h": "р", "j": "о", "k": "л",
             "l": "д", "z": "я", "x": "ч", "c": "с", "v": "м", "b": "и",
             "n": "т", "m": "ь"}
    bad = [f"{en}->{ru}" for en, ru in pairs.items()
           if swap_layout(en) != ru or swap_layout(ru) != en]
    check(not bad, "EN ↔ RU для всех 26 букв", str(bad))
    check(swap_layout("ghbdtn") == "привет", "ghbdtn → привет",
          swap_layout("ghbdtn"))
    check(swap_layout("Ghbdtn") == "Привет", "регистр сохраняется",
          swap_layout("Ghbdtn"))
    check(swap_layout("Руддщ") == "Hello", "Руддщ → Hello",
          swap_layout("Руддщ"))
    check(swap_layout("ру") == "he", "обратное направление", swap_layout("ру"))

    print("2. Сверка с раскладками Windows")
    layouts = LayoutSwitcher._list_layouts()
    hkl_ru = next((h for h in layouts if h & 0x3FF == 0x19), None)
    hkl_en = next((h for h in layouts if h & 0x3FF == 0x09), None)
    scan_of = {"q": 0x10, "w": 0x11, "e": 0x12, "r": 0x13, "t": 0x14,
               "y": 0x15, "u": 0x16, "i": 0x17, "o": 0x18, "p": 0x19,
               "a": 0x1E, "s": 0x1F, "d": 0x20, "f": 0x21, "g": 0x22,
               "h": 0x23, "j": 0x24, "k": 0x25, "l": 0x26, "z": 0x2C,
               "x": 0x2D, "c": 0x2E, "v": 0x2F, "b": 0x30, "n": 0x31,
               "m": 0x32}
    if hkl_ru and hkl_en:
        bad = []
        for en, ru in pairs.items():
            got_ru = _os_char(scan_of[en], False, hkl_ru)
            got_en = _os_char(scan_of[en], False, hkl_en)
            if got_ru != ru or got_en != en:
                bad.append(f"{en}/{ru}:{got_en}/{got_ru}")
        check(not bad, "Windows подтверждает таблицу", str(bad))
        check(_os_char(scan_of["q"], True, hkl_ru) == "Й", "Shift в RU")

        punct_scans = {"[": (0x1A, "{"), "]": (0x1B, "}"),
                       ";": (0x27, ":"), "'": (0x28, '"'),
                       ",": (0x33, "<"), ".": (0x34, ">"),
                       "/": (0x35, "?"), "`": (0x29, "~"),
                       "\\": (0x2B, "|")}
        bad = []
        for ch, (sc, sh) in punct_scans.items():
            got = _os_char(sc, False, hkl_ru)
            got_sh = _os_char(sc, True, hkl_ru)
            if got != _EN_TO_RU[ch] or got_sh != _EN_TO_RU[sh]:
                bad.append(f"{ch}:{got}/{got_sh} != "
                           f"{_EN_TO_RU[ch]}/{_EN_TO_RU[sh]}")
        check(not bad, "пунктуация-буквы (б, ю, ж, …)", str(bad))
    else:
        print("  [!] В Windows установлена не пара EN+RU — сверка пропущена")

    print("3. Определение раскладки")
    try:
        det = Detector(CONFIG)
    except SystemExit as e:
        print(f"  [FAIL] {e}")
        return 1
    must_fix = {
        "ghbdtn": "привет", "tckb": "если", "ntrcn": "текст",
        "vjq": "мой", "ljv": "дом", "rfr": "как", "dct": "все",
        "pyfybt": "знание",
    }
    for word, want in must_fix.items():
        got = det.swap(word)
        check(got == want, f"{word} → {want}", f"получено {got!r}")

    must_fix_rev = {"руддщ": "hello", "еуые": "test", "цщкдв": "world",
                    "црфе": "what", "знерщт": "python"}
    for word, want in must_fix_rev.items():
        got = det.swap(word)
        check(got == want, f"{word} → {want}", f"получено {got!r}")

    must_fix_punct = {
        ",skj": "было",        # б, ю, ж, э, х, ъ живут на клавишах пунктуации
        "nj;t": "тоже",
        ",elm": "будь",
        "rjytxyj": "конечно",
        "ghbdtn,": "привет,",  # запятая — настоящий разделитель
        "ghbdtn/": "привет.",  # а «/» — это точка в русской раскладке
        "руддщ/": "hello.",
    }
    for word, want in must_fix_punct.items():
        got = det.swap(word)
        check(got == want, f"{word!r} → {want!r}", f"получено {got!r}")

    must_keep = ["hello", "world", "test", "python", "keyboard", "program",
                 "mother", "window", "привет", "тест", "раскладка",
                 "программа", "человек", "дом", "код", "the", "cat",
                 "hello,", "don't", "example.com", "here", "herb",
                 "ещё", "рук", "руку", "домой;"]
    bad = [(w, det.swap(w)) for w in must_keep if det.swap(w) is not None]
    check(not bad, "корректные слова не трогаются", str(bad))

    print("4. Исправление опечаток")
    typo_must = {
        "привкет": "привет",
        "карова": "корова",
        "программма": "программа",
        "ттест": "тест",
        "малоко": "молоко",
        "сабака": "собака",
        "человк": "человек",
        "превет": "привет",
        "wrold": "world",
        "becouse": "because",
    }
    for word, want in typo_must.items():
        fix = det.analyse(word)
        got = fix.text if fix and fix.typo else None
        check(got == want, f"опечатка: {word} → {want}", f"получено {got!r}")

    fix = det.analyse("Привкет")
    check(bool(fix and fix.typo and fix.text == "Привет"),
          "регистр опечатки: Привкет → Привет",
          f"получено {fix.text if fix else None!r}")
    fix = det.analyse("привкет")
    check(bool(fix and fix.typo and fix.lang is None and fix.src_lang == "ru"),
          "при опечатке язык ввода не меняется",
          f"lang={fix.lang if fix else None!r}")

    typo_keep = ["привет", "тест", "раскладка", "программа", "корова",
                 "hello", "world", "дом", "кот", "Иван", "ПРИВКЕТ",
                 "привкет2", "привкет,"]
    bad = [(w, det.analyse(w).text) for w in typo_keep if det.analyse(w)]
    check(not bad, "нормальные слова и аббревиатуры не трогаются", str(bad))

    print()
    if ok:
        print("Все проверки пройдены.")
        return 0
    print(f"Провалено проверок: {fails}")
    return 1


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------
def detect_cli(words: list[str]) -> int:
    det = Detector(CONFIG)
    for arg in words:
        for w in arg.split():
            fix = det.analyse(w)
            if fix is None:
                print(f"{w}: без изменений")
            elif fix.typo:
                print(f"{w} → {fix.text}   (опечатка)")
            else:
                print(f"{w} → {fix.text}   (раскладка "
                      f"{fix.src_lang.upper()} → {fix.lang.upper()})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Автопереключатель раскладки клавиатуры",
        add_help=True)
    ap.add_argument("--check", action="store_true",
                    help="самопроверка (без хука и без ввода)")
    ap.add_argument("--dry-run", action="store_true",
                    help="ничего не исправлять, только показывать решения")
    ap.add_argument("--no-auto", action="store_true",
                    help="не включать автопереключение при старте")
    ap.add_argument("--detect", nargs="+", metavar="СЛОВО",
                    help="проверить слова и выйти")
    ap.add_argument("--debug", action="store_true", help="подробный лог")
    args = ap.parse_args()

    if args.check:
        return selfcheck()
    CONFIG["DEBUG"] = CONFIG["DEBUG"] or args.debug
    if args.detect:
        return detect_cli(args.detect)

    CONFIG["AUTO"] = CONFIG["AUTO"] and not args.no_auto

    def log(msg: str) -> None:
        print(time.strftime("[%H:%M:%S] ") + msg, flush=True)

    print("=" * 62)
    print("  Автопереключатель раскладки клавиатуры")
    print("=" * 62)

    detector = Detector(CONFIG)
    layouts = LayoutSwitcher(log)
    print(f"  Раскладки в Windows: {', '.join(layouts.available()) or 'нет'}")
    print(f"  Активный язык: {layouts.current()}")
    if not layouts.hkls.get(0x19) or not layouts.hkls.get(0x09):
        print("  [!] Установите в Windows и русский, и английский язык ввода.")

    engine = Engine(CONFIG, detector, layouts, log, dry_run=args.dry_run)
    try:
        hk = {name: Hotkey(CONFIG[name]) for name in
              ("HOTKEY_TOGGLE", "HOTKEY_FIX", "HOTKEY_UNDO", "HOTKEY_EXIT")}
    except ValueError as e:
        print(f"Ошибка в настройках горячих клавиш: {e}")
        return 2
    engine.bind_hotkeys(hk["HOTKEY_TOGGLE"], hk["HOTKEY_FIX"],
                        hk["HOTKEY_UNDO"], hk["HOTKEY_EXIT"])

    hook = KeyboardHook(engine)
    hook.start()
    hook.ready.wait(3.0)
    if not hook.handle:
        print(f"Не удалось установить хук клавиатуры: {hook.error}")
        print("Запустите программу обычным двойным кликом (не из другой программы "
              "с урезанными правами) и попробуйте ещё раз.")
        return 3

    print(f"  Автопереключение: {'ВКЛ' if engine.auto else 'ВЫКЛ'}"
          + ("  (dry-run — только показывает)" if args.dry_run else ""))
    print(f"  {CONFIG['HOTKEY_TOGGLE']:<12} — автопереключение вкл/выкл")
    print(f"  {CONFIG['HOTKEY_FIX']:<12} — исправить последнее слово")
    print(f"  {CONFIG['HOTKEY_UNDO']:<12} — отменить автозамену")
    print(f"  {CONFIG['HOTKEY_EXIT']:<12} — выход")
    print("  Esc перед разделителем — не исправлять набранное слово")
    print("  Для остановки можно также просто закрыть это окно.")
    print("-" * 62, flush=True)

    try:
        while engine.running:
            time.sleep(0.2)
    except KeyboardInterrupt:
        print()
    finally:
        engine.stop()
        hook.stop()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        sys.exit(1)

