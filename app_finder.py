# -*- coding: utf-8 -*-
"""
app_finder.py — находит программы, даже если их перенесли в другую папку.

Где ищет (по порядку надёжности):
  1. Запомненные пути (apps_learned.json): что уже запускали голосом или добавили вручную.
  2. Реестр: App Paths и списки установленных программ (Uninstall: DisplayIcon, InstallLocation).
  3. Диски: .exe в Program Files, AppData, папках пользователя и на всех локальных дисках
     (глубина ограничена, системные и служебные папки пропускаются).

Индекс сохраняется в apps_index.json и обновляется в фоне раз в сутки, а также
сразу, если программа не нашлась («перенёс Discord на диск D» — найдётся при
следующей попытке).
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import string
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path

log = logging.getLogger("voice.finder")

APP_DIR = Path(__file__).resolve().parent
INDEX_FILE = APP_DIR / "apps_index.json"
LEARNED_FILE = APP_DIR / "apps_learned.json"
INDEX_MAX_AGE = 24 * 3600
SCAN_TIME_LIMIT = 90.0
SCAN_ENTRY_LIMIT = 600_000

# Папки, в которые не заходим (имя в нижнем регистре)
SKIP_DIRS = {
    "windows", "$recycle.bin", "system volume information", "recovery", "$windows.~bt", "$windows.~ws",
    "windowsapps", "winsxs", "temp", "tmp", "cache", "caches", "code cache", "gpucache", "crashpad",
    "crashdumps", "logs", "node_modules", ".git", ".svn", "__pycache__", "site-packages", ".venv", "venv",
    "packages", "package cache", "installer", "microsoft", "microsoft.net", "windows defender",
    "windows kits", "reference assemblies", "dotnet", "nuget", "common files", "internet explorer",
    "windowspowershell", "modifiablewindowsapps", "msbuild", "driverstore", "drivers", "intel",
    "nvidia corporation", "amd", "realtek", "d3dscache", "squirrel", "squirreltemp", "electron",
    "library", "shadercache", "localcache", "steamapps\\workshop", "downloading", "shared", "redist",
    "_commonredist", "directx", "vcredist", "prerequisites", "support", "jre", "jdk", "android",
    "sdk", "build", "obj", "dist-packages", "anaconda3", "miniconda3", "python", "programs\\python",
    "huggingface", "pip", "conda", "go", "cargo", "rustup", "gradle", ".gradle", "m2", ".m2",
    "unity\\hub\\editor", "editor", "data", "resources", "locales", "swiftshader", "plugins", "addons",
}
# На корне системного диска заходим только в «нестандартные» папки (C:\Games, C:\Riot Games…)
SYSTEM_ROOT_SKIP = {"windows", "users", "program files", "program files (x86)", "programdata",
                    "perflogs", "intel", "amd", "nvidia", "drivers", "msocache", "onedrivetemp",
                    "$recycle.bin", "system volume information", "recovery", "documents and settings"}

JUNK_EXE = re.compile(
    r"(unins|uninstall|setup|^install|installer|update|updater|crash|helper|report|elevat|redist|"
    r"createdump|squirrel|notification|webview|cefsharp|subprocess|^service|svc$|daemon|regasm|regsvr|"
    r"^7z|^java|^python|^pip|^node$|^npm|^cmd$|repair|diagnost|telemetry|migrat|register|"
    r"^vc_|vcredist|dxsetup|dxwebsetup|^ue4prereq|prereq|bootstrap|^dotnet|^msiexec|"
    r"^unitycrash|^crs-|_x64_|^debug|^test|benchmark|^config|^cli$|^ffmpeg|^ffprobe|^git|^ssh|^curl|"
    r"^wget|^tar$|^unzip|^zip$|^conhost|^clang|^gcc|^ld$|^cl$|^link$|^lib$|^make$|^cmake|^nasm|"
    r"proxy|sysinfo|^drivers$|handler|^elevation|_service$|^wer|^gpu|renderer|^ux|uxrender|"
    r"^cef|^steamerror|^steamservice|^gldriverquery|^vulkandriverquery|^steamwebhelper|-test$|_test$)",
    re.IGNORECASE,
)

GENERIC_FOLDER = re.compile(
    r"^(bin|bin64|bin32|x64|x86|win64|win32|64bit|32bit|app|app-[\d.]+|application|current|latest|"
    r"release|stable|live|game|client|launcher|binaries|windows|win|program|programs|[\d.]+|v[\d.]+)$",
    re.IGNORECASE,
)


def normalize(name: str) -> str:
    n = name.lower().replace("ё", "е")
    n = re.sub(r"\.(exe|lnk|url)$", "", n)
    n = re.sub(r"\(x86\)|\(x64\)|\bx64\b|\bx86\b|\bwin64\b|\bwin32\b|\b64[ -]?bit\b|\b32[ -]?bit\b", " ", n)
    n = re.sub(r"\bv?\d+(\.\d+)+\b", " ", n)          # версии 1.2.3
    n = re.sub(r"(?<=[a-zа-я])(64|32)\b", "", n)          # obs64 → obs
    n = n.replace("++", " plus plus")
    n = re.sub(r"[_\-.+()\[\],]", " ", n)
    n = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def file_description(path: str) -> str:
    """FileDescription / ProductName из ресурсов exe («Discord», «Telegram Desktop»)."""
    try:
        ver = ctypes.windll.version
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        ln = ctypes.c_uint()
        if not ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(ln)) or not ln.value:
            langs = [(0x0409, 0x04B0)]
        else:
            arr = (ctypes.c_ushort * (ln.value // 2)).from_address(ptr.value)
            langs = [(arr[i], arr[i + 1]) for i in range(0, len(arr) - 1, 2)] + [(0x0409, 0x04B0)]
        for lang, cp in langs:
            for key in ("FileDescription", "ProductName"):
                sub = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{key}"
                if ver.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(ln)) and ln.value:
                    text = ctypes.wstring_at(ptr.value, ln.value).strip("\x00 ").strip()
                    if text:
                        return text
    except Exception:  # noqa: BLE001
        pass
    return ""


def _folder_name(path: Path) -> str:
    p = path.parent
    for _ in range(3):
        if not GENERIC_FOLDER.match(p.name) and p.name:
            return p.name
        p = p.parent
    return path.parent.name


def _fixed_drives() -> list[str]:
    drives = []
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i, letter in enumerate(string.ascii_uppercase):
            if mask & (1 << i):
                root = f"{letter}:\\"
                if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:  # DRIVE_FIXED
                    drives.append(root)
    except Exception:  # noqa: BLE001
        drives = ["C:\\"]
    return drives


def default_roots() -> list[tuple[str, int]]:
    """[(папка, глубина)] для поиска .exe."""
    env = os.environ
    roots: list[tuple[str, int]] = []

    def add(p: str | None, depth: int) -> None:
        if p and os.path.isdir(p) and all(os.path.normcase(p) != os.path.normcase(r) for r, _ in roots):
            roots.append((p, depth))

    for key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        add(env.get(key), 4)
    add(env.get("LOCALAPPDATA"), 4)
    add(env.get("APPDATA"), 3)
    home = Path.home()
    for sub in ("Desktop", "Documents", "Downloads", "Games", "Игры", "Apps", "Programs", "Soft", "Software"):
        add(str(home / sub), 4)
    system = (env.get("SystemDrive") or "C:") + "\\"
    for drive in _fixed_drives():
        if os.path.normcase(drive) == os.path.normcase(system):
            try:
                for entry in os.scandir(drive):
                    if entry.is_dir(follow_symlinks=False) and entry.name.lower() not in SYSTEM_ROOT_SKIP \
                            and not entry.name.startswith(("$", ".")):
                        add(entry.path, 4)
            except OSError:
                pass
        else:
            add(drive, 5)
    return roots


def _registry_entries() -> list[dict]:
    """Программы из реестра: App Paths и Uninstall."""
    import winreg

    out: list[dict] = []
    hives = [(winreg.HKEY_LOCAL_MACHINE, 0), (winreg.HKEY_CURRENT_USER, 0)]
    views = [winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY]

    def subkeys(hive, path, view):
        try:
            with winreg.OpenKey(hive, path, 0, winreg.KEY_READ | view) as k:
                i = 0
                while True:
                    try:
                        name = winreg.EnumKey(k, i)
                    except OSError:
                        return
                    i += 1
                    try:
                        with winreg.OpenKey(k, name) as sk:
                            yield name, sk
                    except OSError:
                        continue
        except OSError:
            return

    def val(key, name):
        try:
            v, _ = winreg.QueryValueEx(key, name)
            return str(v) if v is not None else ""
        except OSError:
            return ""

    for hive, _ in hives:
        for view in views:
            for name, k in subkeys(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths", view):
                exe = val(k, "").strip('"')
                if exe.lower().endswith(".exe"):
                    out.append({"path": exe, "extra": [Path(name).stem]})
            for _name, k in subkeys(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", view):
                disp = val(k, "DisplayName")
                if not disp or val(k, "SystemComponent") == "1":
                    continue
                icon = val(k, "DisplayIcon").split(",")[0].strip().strip('"')
                if icon.lower().endswith(".exe") and not JUNK_EXE.search(Path(icon).stem):
                    out.append({"path": icon, "extra": [disp]})
                loc = val(k, "InstallLocation").strip().strip('"')
                if loc and os.path.isdir(loc):
                    out.append({"dir": loc, "extra": [disp]})
    return out


class AppFinder:
    def __init__(self) -> None:
        self.entries: list[dict] = []
        self.scanned_at = 0.0
        self.learned: dict[str, str] = {}
        self._lock = threading.Lock()
        self._scan_thread: threading.Thread | None = None
        self._load()

    # ---------------- хранение ----------------
    def _load(self) -> None:
        try:
            data = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
            self.entries = data.get("entries", [])
            self.scanned_at = float(data.get("scanned_at", 0))
        except Exception:  # noqa: BLE001
            pass
        try:
            self.learned = json.loads(LEARNED_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            self.learned = {}

    def _save_index(self) -> None:
        try:
            INDEX_FILE.write_text(json.dumps({"scanned_at": self.scanned_at, "entries": self.entries},
                                             ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.exception("не удалось сохранить индекс программ")

    def _save_learned(self) -> None:
        try:
            LEARNED_FILE.write_text(json.dumps(self.learned, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    # ---------------- запомненные ----------------
    def learned_path(self, spoken: str) -> str | None:
        path = self.learned.get(normalize(spoken))
        if path and (os.path.exists(path) or not re.match(r"^[a-zA-Z]:\\", path)):
            return path
        if path:
            log.info("запомненный путь %s для «%s» больше не существует", path, spoken)
        return None

    def remember(self, spoken: str, path: str) -> None:
        key = normalize(spoken)
        if key and self.learned.get(key) != path:
            self.learned[key] = path
            self._save_learned()

    def forget(self, spoken: str) -> None:
        if self.learned.pop(normalize(spoken), None):
            self._save_learned()

    # ---------------- индекс ----------------
    @property
    def scanning(self) -> bool:
        return bool(self._scan_thread and self._scan_thread.is_alive())

    def ensure_index(self, force: bool = False, wait: bool = False) -> None:
        stale = not self.entries or time.time() - self.scanned_at > INDEX_MAX_AGE
        if (force or stale) and not self.scanning:
            self._scan_thread = threading.Thread(target=self.scan, name="app-scan", daemon=True)
            self._scan_thread.start()
        if wait and self._scan_thread:
            self._scan_thread.join(SCAN_TIME_LIMIT + 10)

    def scan(self, roots: list[tuple[str, int]] | None = None) -> int:
        started = time.time()
        found: dict[str, dict] = {}
        visited = 0

        def add_exe(path: str, extra: list[str] | None = None, trusted: bool = False) -> None:
            key = os.path.normcase(path)
            if "\\windowsapps\\" in key:   # exe из Microsoft Store напрямую не запускаются
                return
            stem = Path(path).stem
            if JUNK_EXE.search(stem) and not trusted:
                return
            e = found.get(key)
            if e is None:
                e = {"path": path, "stem": normalize(stem), "folder": normalize(_folder_name(Path(path))),
                     "reg": [], "desc": ""}
                found[key] = e
            for n in extra or []:
                nn = normalize(n)
                if nn and nn not in e["reg"]:
                    e["reg"].append(nn)

        def walk(root: str, depth: int, extra: list[str] | None = None) -> None:
            nonlocal visited
            stack = [(root, 0)]
            while stack:
                if visited > SCAN_ENTRY_LIMIT or time.time() - started > SCAN_TIME_LIMIT:
                    return
                d, lvl = stack.pop()
                try:
                    with os.scandir(d) as it:
                        for entry in it:
                            visited += 1
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    low = entry.name.lower()
                                    if lvl + 1 < depth and low not in SKIP_DIRS and not low.startswith(("$", ".")):
                                        stack.append((entry.path, lvl + 1))
                                elif entry.name.lower().endswith(".exe"):
                                    add_exe(entry.path, extra)
                            except OSError:
                                continue
                except OSError:
                    continue

        try:
            for item in _registry_entries():
                if "path" in item and os.path.isfile(item["path"]):
                    add_exe(item["path"], item["extra"], trusted=True)
                elif "dir" in item:
                    walk(item["dir"], 3, item["extra"])
        except Exception:  # noqa: BLE001
            log.exception("чтение реестра")
        for root, depth in (roots or default_roots()):
            walk(root, depth)

        # описание из ресурсов exe — даёт нормальные имена («Telegram Desktop»)
        for e in found.values():
            if time.time() - started > SCAN_TIME_LIMIT + 30:
                break
            desc = normalize(file_description(e["path"]))
            if desc and len(desc) < 60:
                e["desc"] = desc
        with self._lock:
            self.entries = list(found.values())
            self.scanned_at = time.time()
        self._save_index()
        log.info("индекс программ: %d exe, просмотрено %d, %.1f с", len(found), visited, time.time() - started)
        return len(found)

    # ---------------- поиск ----------------
    @staticmethod
    def score(variants: list[str], names: list[str]) -> float:
        best = 0.0
        for v in variants:
            vc = v.replace(" ", "")
            for n in names:
                if not n:
                    continue
                if v == n or vc == n.replace(" ", ""):
                    return 1.0
                s = SequenceMatcher(None, v, n).ratio()
                words = n.split()
                if v in words or n.startswith(v + " ") or (len(words) > 1 and words[0] == v):
                    # «obs» в «obs ffmpeg mux» — совпадение слабее, чем «obs studio»
                    s = max(s, 0.92 - 0.03 * max(0, len(words) - len(v.split()) - 1))
                elif len(vc) >= 5 and vc in n.replace(" ", ""):
                    s = max(s, 0.86)
                best = max(best, s)
        return best

    @classmethod
    def entry_score(cls, variants: list[str], e: dict) -> float:
        """Имя самого exe важнее описания, описание — важнее реестра и папки."""
        return max(
            cls.score(variants, [e.get("stem", "")]),
            cls.score(variants, [e.get("desc", "")]) * 0.98,
            cls.score(variants, e.get("reg", [])) * 0.95,
            cls.score(variants, [e.get("folder", "")]) * 0.9,
        )

    def find(self, variants: list[str], min_score: float = 0.85, limit: int = 5) -> list[tuple[float, dict]]:
        vs = [normalize(v) for v in variants if v and len(normalize(v)) >= 2]
        if not vs:
            return []
        with self._lock:
            entries = list(self.entries)
        scored = []
        for e in entries:
            if "stem" not in e:
                continue
            s = self.entry_score(vs, e)
            if s >= min_score and os.path.exists(e["path"]):
                scored.append((s, e))
        scored.sort(key=lambda x: (-x[0], len(x[1]["path"])))
        return scored[:limit]
