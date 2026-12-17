"""hotkey_watch.py — фоновый «сторож» клавиши вызова, пока окно ассистента закрыто.

Пока ассистент запущен, клавишу (F9 и т. п.) слушает он сам, а сторож её отпускает.
Когда ассистент закрыт — сторож держит клавишу и по нажатию запускает ассистента,
который сразу начинает слушать. Без окна, почти без памяти, микрофон не трогает.
Запускается ассистентом и автозагрузкой Windows (если включено в настройках).
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = APP_DIR / "settings.json"
APP_MUTEX = "Local\\VoiceAssistantOpenCode"
WATCH_MUTEX = "Local\\VoiceAssistantHotkeyWatch"
STARTUP_LNK = "Голосовой ассистент — клавиша.lnk"

HOTKEYS: dict[str, tuple[int, int]] = {  # имя → (модификаторы, виртуальный код)
    **{f"F{i}": (0, 0x6F + i) for i in range(1, 13)},
    "Pause": (0, 0x13), "Scroll Lock": (0, 0x91), "Insert": (0, 0x2D),
    "Home": (0, 0x24), "End": (0, 0x23),
    "Ctrl+Пробел": (0x0002, 0x20), "Ctrl+Alt+Пробел": (0x0002 | 0x0001, 0x20),
    "Alt+Q": (0x0001, 0x51), "Ctrl+Shift+A": (0x0002 | 0x0004, 0x41),
}
HOTKEY_OFF = "Выключена"

WM_HOTKEY, PM_REMOVE, MOD_NOREPEAT, SYNCHRONIZE = 0x0312, 0x0001, 0x4000, 0x00100000
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
kernel32.OpenMutexW.restype = wintypes.HANDLE
kernel32.CreateMutexW.restype = wintypes.HANDLE


def app_running() -> bool:
    h = kernel32.OpenMutexW(SYNCHRONIZE, False, APP_MUTEX)
    if h:
        kernel32.CloseHandle(h)
        return True
    return False


def read_settings() -> tuple[str, bool]:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        data = {}
    return str(data.get("hotkey", "F9")), bool(data.get("hotkey_launch", True))


def pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def launch_app() -> None:
    subprocess.Popen([pythonw(), str(APP_DIR / "voice_app.py"), "--listen"], cwd=str(APP_DIR),
                     creationflags=0x00000008)  # DETACHED_PROCESS


def start_watcher() -> None:
    """Запустить сторожа в фоне (если он уже есть — второй сам выйдет)."""
    subprocess.Popen([pythonw(), str(APP_DIR / "hotkey_watch.py")], cwd=str(APP_DIR),
                     creationflags=0x00000008)


def set_autostart(on: bool) -> None:
    """Ярлык сторожа в автозагрузке Windows."""
    import os

    folder = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup"
    lnk = folder / STARTUP_LNK
    if not on:
        try:
            lnk.unlink()
        except OSError:
            pass
        return
    if lnk.exists() or not folder.is_dir():
        return
    try:
        import comtypes.client

        sh = comtypes.client.CreateObject("WScript.Shell", dynamic=True)
        s = sh.CreateShortcut(str(lnk))
        s.TargetPath = pythonw()
        s.Arguments = f'"{APP_DIR / "hotkey_watch.py"}"'
        s.WorkingDirectory = str(APP_DIR)
        s.Description = "Клавиша вызова голосового ассистента"
        s.Save()
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    mutex = kernel32.CreateMutexW(None, False, WATCH_MUTEX)
    if kernel32.GetLastError() == 183:  # сторож уже работает
        return
    registered: tuple[int, int] | None = None
    msg = wintypes.MSG()
    last_check = 0.0
    key, enabled = read_settings()
    while True:
        now = time.time()
        if now - last_check > 2:
            key, enabled = read_settings()
            last_check = now
            if not enabled:
                break
        want = None if (app_running() or key not in HOTKEYS) else HOTKEYS[key]
        if registered and registered != want:
            user32.UnregisterHotKey(None, 1)
            registered = None
        if want and not registered:
            mods, vk = want
            if user32.RegisterHotKey(None, 1, mods | MOD_NOREPEAT, vk):
                registered = want
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            if msg.message == WM_HOTKEY and registered:
                user32.UnregisterHotKey(None, 1)
                registered = None
                launch_app()
                for _ in range(60):  # ждём, пока ассистент поднимется (не запускать дважды)
                    if app_running():
                        break
                    time.sleep(0.5)
        time.sleep(0.25)
    if registered:
        user32.UnregisterHotKey(None, 1)
    kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
