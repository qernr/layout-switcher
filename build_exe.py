# -*- coding: utf-8 -*-
"""Сборка оконной версии в один exe (PyInstaller).

Запуск:
    python build_exe.py

Результат:
    Раскладка.exe рядом с этим скриптом.

Берём только русский и английский словари wordfreq (4 файла вместо ~60 МБ),
поэтому exe получается заметно меньше. Иконка рисуется тут же, без Pillow.
"""

from __future__ import annotations

import importlib.util
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "Раскладка"
ENTRY = HERE / "layout_switcher_gui.py"
EXCLUDES = ("jieba", "mecab", "ipadic", "matplotlib", "pandas", "scipy",
            "pytest")
WORDFREQ_FILES = ("large_en.msgpack.gz", "small_en.msgpack.gz",
                  "large_ru.msgpack.gz", "small_ru.msgpack.gz")


# ---------------------------------------------------------------------------
# Иконка (32-битный BMP внутри ICO, без внешних библиотек)
# ---------------------------------------------------------------------------
def _rounded(x: int, y: int, left: int, top: int, right: int, bottom: int,
             radius: int) -> bool:
    if not (left <= x < right and top <= y < bottom):
        return False
    cx = left + radius
    cy = top + radius
    if x < left + radius and y < top + radius:
        return (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2
    cx = right - radius - 1
    if x > right - radius - 1 and y < top + radius:
        return (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2
    cy = bottom - radius - 1
    if x < left + radius and y > bottom - radius - 1:
        return (x - (left + radius)) ** 2 + (y - cy) ** 2 <= radius ** 2
    if x > right - radius - 1 and y > bottom - radius - 1:
        return (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2
    return True


def make_icon(path: Path, size: int = 64) -> None:
    body = (0x1f, 0x3b, 0x73, 255)
    edge = (0x0d, 0x1f, 0x3d, 255)
    key = (0xe8, 0xee, 0xfc, 255)
    clear = (0, 0, 0, 0)

    def pixel(x: int, y: int) -> tuple:
        if not _rounded(x, y, 2, 2, size - 2, size - 2, 12):
            return clear
        if not _rounded(x, y, 4, 4, size - 4, size - 4, 10):
            return edge
        for row_y in (size // 5, size // 5 + 12, size // 5 + 24):
            for col_x in (10, 20, 30, 40):
                if col_x <= x < col_x + 7 and row_y <= y < row_y + 7:
                    return key
        if 16 <= x < 48 and size - 14 <= y < size - 9:
            return key
        return body

    rows = []
    for y in range(size - 1, -1, -1):            # BMP хранится снизу вверх
        for x in range(size):
            b, g, r, a = pixel(x, y)
            rows.append(struct.pack("<BBBB", b, g, r, a))
    pixels = b"".join(rows)
    mask = b"\x00" * (((size + 31) // 32) * 4 * size)

    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0,
                         len(pixels), 0, 0, 0, 0)
    image = header + pixels + mask
    entry = struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32,
                        len(image), 22)
    path.write_bytes(struct.pack("<HHH", 0, 1, 1) + entry + image)


# ---------------------------------------------------------------------------
# Сборка
# ---------------------------------------------------------------------------
def wordfreq_data_args() -> list[str]:
    spec = importlib.util.find_spec("wordfreq")
    if spec is None or not spec.origin:
        raise SystemExit("wordfreq не установлен:  python -m pip install wordfreq")
    data_dir = Path(spec.origin).parent / "data"
    missing = [name for name in WORDFREQ_FILES
               if not (data_dir / name).is_file()]
    if missing:
        raise SystemExit("В wordfreq не хватает файлов словарей: "
                         + ", ".join(missing))
    args: list[str] = []
    for name in WORDFREQ_FILES:
        args += ["--add-data", f"{data_dir / name};wordfreq/data"]
    return args


def main() -> int:
    if not ENTRY.is_file():
        raise SystemExit(f"Не найден {ENTRY}")

    build_root = Path(tempfile.gettempdir()) / "layout_switcher_build"
    work = build_root / "work"
    spec_dir = build_root / "spec"
    work.mkdir(parents=True, exist_ok=True)
    spec_dir.mkdir(parents=True, exist_ok=True)
    icon = build_root / "layout.ico"
    make_icon(icon)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", NAME,
        "--icon", str(icon),
        "--paths", str(HERE),
        "--distpath", str(HERE),
        "--workpath", str(work),
        "--specpath", str(spec_dir),
        "--log-level", "WARN",
        *[f"--exclude-module={name}" for name in EXCLUDES],
        *wordfreq_data_args(),
        str(ENTRY),
    ]
    print("Сборка exe, это может занять минуту…")
    print(" ".join(f'"{c}"' if " " in c else c for c in cmd))
    result = subprocess.run(cmd, cwd=str(HERE))
    if result.returncode != 0:
        return result.returncode

    exe = HERE / f"{NAME}.exe"
    if not exe.is_file():
        print("PyInstaller не создал exe.")
        return 1

    size_mb = exe.stat().st_size / (1024 * 1024)
    print(f"\nГотово: {exe}  ({size_mb:.1f} МБ)")

    settings = Path(tempfile.gettempdir()) / "layout_switcher_selftest"
    settings.mkdir(parents=True, exist_ok=True)
    probe = subprocess.run(
        [str(exe), "--selftest", "--settings", str(settings / "settings.json")],
        cwd=str(HERE), timeout=180)
    print(f"Самопроверка exe: {'OK' if probe.returncode == 0 else 'ОШИБКА'} "
          f"(код {probe.returncode})")
    if probe.returncode != 0:
        log_file = settings / "selftest.log"
        if log_file.is_file():
            print(log_file.read_text(encoding="utf-8", errors="replace")[-4000:])
    return 0 if probe.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
