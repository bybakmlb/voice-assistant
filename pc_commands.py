# -*- coding: utf-8 -*-
"""
pc_commands.py — голосовые команды для компьютера (без ИИ, работают мгновенно).

ИИ не получает доступа к системе: выполняются только команды из этого файла
и из commands.json (свои команды пользователя). Всё остальное уходит ИИ
(или игнорируется в режиме «Только команды»).

handle(text) возвращает:
  None — это не команда;
  str  — ответ, который нужно показать и озвучить ("" — промолчать).
Если после ответа self.pending не пуст — команда ждёт уточнения
(«какую из двух открыть?», «точно выйти?»), и следующая фраза идёт ей.
"""

from __future__ import annotations

import ctypes
import datetime as dt
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from difflib import SequenceMatcher
from pathlib import Path

from app_finder import AppFinder, normalize
from fuzzy_names import canon_name, fix_verb

log = logging.getLogger("voice.commands")

APP_DIR = Path(__file__).resolve().parent
USER_COMMANDS = APP_DIR / "commands.json"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --------------------------------------------------------------------------
# Клавиши (громкость, музыка, окна)
# --------------------------------------------------------------------------
VK = {
    "vol_up": 0xAF, "vol_down": 0xAE, "mute": 0xAD,
    "next": 0xB0, "prev": 0xB1, "play": 0xB3,
    "win": 0x5B, "d": 0x44, "snapshot": 0x2C,
    "alt": 0x12, "f4": 0x73, "tab": 0x09, "ctrl": 0x11, "v": 0x56,
}
KEYUP = 0x0002


def press(*keys: str, times: int = 1) -> None:
    user32 = ctypes.windll.user32
    for _ in range(times):
        for k in keys:
            user32.keybd_event(VK[k], 0, 0, 0)
        for k in reversed(keys):
            user32.keybd_event(VK[k], 0, KEYUP, 0)


# --------------------------------------------------------------------------
# Программы и сайты
# --------------------------------------------------------------------------
# сказанное имя → что запускать (имя для ShellExecute, URL или URI) и процесс для «закрой»
APPS: dict[str, tuple[str, str | None]] = {
    "браузер": ("https://www.google.com", None),
    "интернет": ("https://www.google.com", None),
    "блокнот": ("notepad", "notepad.exe"),
    "калькулятор": ("calc", "CalculatorApp.exe"),
    "проводник": ("explorer", None),
    "мой компьютер": ("explorer", None),
    "загрузки": (str(Path.home() / "Downloads"), None),
    "папку загрузки": (str(Path.home() / "Downloads"), None),
    "документы": (str(Path.home() / "Documents"), None),
    "папку документы": (str(Path.home() / "Documents"), None),
    "рабочий стол": (str(Path.home() / "Desktop"), None),
    "изображения": (str(Path.home() / "Pictures"), None),
    "картинки": (str(Path.home() / "Pictures"), None),
    "фото": (str(Path.home() / "Pictures"), None),
    "скриншоты": (str(Path.home() / "Pictures" / "Screenshots"), None),
    "видео": (str(Path.home() / "Videos"), None),
    "музыку": (str(Path.home() / "Music"), None),
    "корзину": ("shell:RecycleBinFolder", None),
    "диспетчер задач": ("taskmgr", "Taskmgr.exe"),
    "параметры": ("ms-settings:", "SystemSettings.exe"),
    "настройки": ("ms-settings:", "SystemSettings.exe"),
    "настройки звука": ("ms-settings:sound", "SystemSettings.exe"),
    "блютуз": ("ms-settings:bluetooth", "SystemSettings.exe"),
    "панель управления": ("control", None),
    "командную строку": ("cmd", "cmd.exe"),
    "командная строка": ("cmd", "cmd.exe"),
    "cmd": ("cmd", "cmd.exe"),
    "смд": ("cmd", "cmd.exe"),
    "цмд": ("cmd", "cmd.exe"),
    "консоль": ("cmd", "cmd.exe"),
    "командную": ("cmd", "cmd.exe"),
    "powershell": ("powershell", "powershell.exe"),
    "павершелл": ("powershell", "powershell.exe"),
    "терминал": ("wt", "WindowsTerminal.exe"),
    "паинт": ("mspaint", "mspaint.exe"),
    "пейнт": ("mspaint", "mspaint.exe"),
    "ножницы": ("ms-screenclip:", None),
    "ютуб": ("https://www.youtube.com", None),
    "youtube": ("https://www.youtube.com", None),
    "почту": ("https://mail.google.com", None),
    "почта": ("https://mail.google.com", None),
    "гугл": ("https://www.google.com", None),
    "переводчик": ("https://translate.google.com", None),
    "карты": ("https://2gis.kz", None),
    "погоду": ("https://www.google.com/search?q=погода", None),
    "погода": ("https://www.google.com/search?q=погода", None),
    "чат gpt": ("https://chatgpt.com", None),
    "клод": ("https://claude.ai", None),
}

# как произносят → как называется ярлык в меню Пуск (ищется нечётко)
ALIASES = {
    "хром": "chrome", "гугл хром": "chrome", "яндекс": "yandex", "яндекс браузер": "yandex",
    "опера": "opera", "файрфокс": "firefox", "мозилла": "firefox", "эдж": "edge",
    "телеграм": "telegram", "телеграмм": "telegram", "дискорд": "discord", "ватсап": "whatsapp",
    "стим": "steam", "спотифай": "spotify", "ворд": "word", "эксель": "excel",
    "повер поинт": "powerpoint", "пауэрпоинт": "powerpoint", "фотошоп": "photoshop",
    "обс": "obs", "вс код": "visual studio code", "вскод": "visual studio code",
    "визуал студио": "visual studio", "юнити": "unity hub", "блендер": "blender",
    "зум": "zoom", "скайп": "skype", "аутлук": "outlook", "эпик": "epic games",
    "вк": "vk", "кап кат": "capcut", "капкат": "capcut", "виндовс медиа": "media player",
    "вайбер": "viber", "батлнет": "battle.net", "майнкрафт": "minecraft", "роблокс": "roblox",
    "дота": "dota 2", "фортнайт": "fortnite", "пубг": "pubg", "апекс": "apex legends",
    "геншин": "genshin impact", "гта": "grand theft auto", "нотпад плюс плюс": "notepad++",
    "винрар": "winrar", "торрент": "torrent", "фигма": "figma", "notion": "notion",
    "обсидиан": "obsidian", "твич": "https://www.twitch.tv", "нетфликс": "https://www.netflix.com",
}

TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})

# Игры: как их называют голосом → чем запускать и какие процессы закрывать
GAMES: dict[str, dict] = {
    "league": {
        "title": "League of Legends", "riot": "league_of_legends",
        "names": ["лига", "лигу", "лиги", "лига легенд", "лигу легенд", "лол", "lol", "league",
                  "league of legends", "лига оф легенд", "лигу оф легенд", "лигу of legends"],
        "exe": ["LeagueClient.exe", "LeagueClientUx.exe", "League of Legends.exe"],
    },
    "valorant": {
        "title": "Валорант", "riot": "valorant",
        "names": ["валорант", "валоран", "валик", "валорантик", "valorant", "валарант", "валерант"],
        "exe": ["VALORANT-Win64-Shipping.exe", "VALORANT.exe"],
    },
    "cs2": {
        "title": "Counter-Strike 2", "steam": 730,
        "names": ["кс", "кс 2", "кс2", "кску", "каэс", "контру", "контра", "контр страйк", "контрстрайк",
                  "контр страйк 2", "counter strike", "counter strike 2", "cs", "cs 2", "cs2", "кс го", "ксго",
                  "csgo", "cs go", "кэс", "кес", "каунтер страйк", "каунтер страйк 2", "каунтер", "контр"],
        "exe": ["cs2.exe"],
    },
}

EDGE_WORD = r"(?:майкрософт |microsoft )?(?:эдж|едж|эйдж|ейдж|edge)\w*"

# Популярные приложения: голосовые имена → имя в списке приложений Windows,
# запасная ссылка (URI) и процессы для «закрой». Работает и для версий из Microsoft Store.
KNOWN_APPS: dict[str, dict] = {
    "spotify": {"title": "Spotify", "start": ["spotify"], "uri": "spotify:", "exe": ["Spotify.exe"],
                "names": ["спотифай", "спотифи", "спотик", "spotify", "спотифайл", "спотифай музыку"]},
    "telegram": {"title": "Телеграм", "start": ["telegram desktop", "telegram"], "uri": "tg://",
                 "exe": ["Telegram.exe"],
                 "names": ["телеграм", "телеграмм", "телегу", "телега", "телеграмчик", "тг", "telegram", "тележку"]},
    "whatsapp": {"title": "WhatsApp", "start": ["whatsapp"], "uri": "whatsapp:",
                 "exe": ["WhatsApp.exe", "WhatsApp.Root.exe"],
                 "names": ["ватсап", "вотсап", "ватсапп", "вацап", "воцап", "whatsapp", "ватс ап", "вотс ап", "вац ап"]},
    "discord": {"title": "Дискорд", "start": ["discord"], "uri": "discord:", "exe": ["Discord.exe"],
                "names": ["дискорд", "дискорт", "дис", "дс", "discord", "дискордик", "дискорда"]},
}

def spoken_variants(name: str) -> list[str]:
    """Варианты написания сказанного имени: «зорбекс» → zorbeks, zorbex; «джава» → dzhava, java."""
    out = {name}
    alias = ALIASES.get(name)
    if alias:
        out.add(alias)
    lat = name.translate(TRANSLIT)
    out.add(lat)
    for a, b in (("ks", "x"), ("dzh", "j"), ("kh", "h"), ("ts", "c"), ("yu", "u"), ("ey", "ay"),
                 ("i", "y"), ("ay", "i"), ("u", "oo"), ("e", "a")):
        if a in lat:
            out.add(lat.replace(a, b))
    lx = lat.replace("ks", "x").replace("dzh", "j").replace("kh", "h")
    out.add(lx)
    return [v for v in out if v]


NUM_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5,
    "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "одиннадцать": 11,
    "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16,
    "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19, "двадцать": 20,
    "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60, "семьдесят": 70,
    "восемьдесят": 80, "девяносто": 90, "сто": 100, "двести": 200, "триста": 300,
    "половина": 50, "половину": 50, "максимум": 100, "минимум": 0,
}

# Глаголы «открыть» (их же можно будет использовать как триггер без фразы вызова)
OPEN_VERBS = (r"открой|открыть|открывай|запусти|запустить|запускай|запустится|включи|врубай|вруби|"
              r"начни|старт|стартани|стартуй|загрузи|давай открой|открой ка|запусти ка")
DEVICE = r"(?: компьютер| комп| пк| ноутбук| ноут| систему| виндовс)"

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def norm(text: str) -> str:
    t = text.lower().replace("ё", "е")
    t = re.sub(r"[^\w\s%]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_number(text: str) -> int | None:
    m = re.search(r"\d+", text)
    if m:
        return int(m.group())
    total, found = 0, False
    for w in text.split():
        if w in NUM_WORDS:
            total += NUM_WORDS[w]
            found = True
    return total if found else None


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


UNITS = {"час": 3600, "часа": 3600, "часов": 3600, "часик": 3600, "мин": 60, "минута": 60, "минуту": 60,
         "минуты": 60, "минут": 60, "минутку": 60, "сек": 1, "секунда": 1, "секунду": 1, "секунды": 1,
         "секунд": 1}


def split_duration(text: str) -> tuple[int | None, str]:
    """«10 минут выключить плиту» → (600, «выключить плиту»). Число может быть словами."""
    t = (text.replace("полчаса", "30 минут").replace("полтора часа", "90 минут")
         .replace("полторы минуты", "90 секунд").replace("пол часа", "30 минут"))
    words = t.split()
    total, acc, found, i = 0, None, False, 0
    while i < len(words):
        w = words[i]
        if w.isdigit():
            acc = (acc or 0) + int(w)
        elif w in NUM_WORDS and w not in ("максимум", "минимум", "половина", "половину"):
            acc = (acc or 0) + NUM_WORDS[w]
        elif w in UNITS:
            total += (acc if acc is not None else 1) * UNITS[w]
            acc, found = None, True
        elif w in ("и",) and found:
            pass
        else:
            break
        i += 1
    if not found:
        return None, text
    return total, " ".join(words[i:]).strip()


def parse_clock(text: str) -> int | None:
    """«в 23:30», «в 11 вечера», «в 7 утра» → секунд до этого времени."""
    m = re.search(r"\bв (\d{1,2})(?:[ :.](\d{2}))?(?: (утра|дня|вечера|ночи))?\b", text)
    if not m:
        return None
    h, mnt = int(m.group(1)), int(m.group(2) or 0)
    part = m.group(3)
    if part in ("вечера", "дня") and h < 12:
        h += 12
    if part == "ночи" and h == 12:
        h = 0
    if h > 23 or mnt > 59:
        return None
    now = dt.datetime.now()
    target = now.replace(hour=h, minute=mnt, second=0, microsecond=0)
    if target <= now:
        target += dt.timedelta(days=1)
    return int((target - now).total_seconds()) + 1


def say_duration(sec: int) -> str:
    h, rest = divmod(int(sec), 3600)
    m, s = divmod(rest, 60)
    parts = []
    if h:
        parts.append(f"{h} ч")
    if m:
        parts.append(f"{m} мин")
    if s and not h:
        parts.append(f"{s} с")
    return " ".join(parts) or "0 с"


def set_clipboard(text: str) -> bool:
    """Кладёт текст в буфер обмена (Unicode)."""
    from ctypes import wintypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        ptr = kernel32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h)
        return bool(user32.SetClipboardData(13, h))  # CF_UNICODETEXT
    finally:
        user32.CloseClipboard()


def safe_calc(expr: str) -> float | None:
    """Считает «2 плюс 2», «15 умножить на 3», «100 разделить на 8»."""
    import ast
    import operator as op

    e = " " + norm(expr).replace("x", " * ").replace("х", " * ") + " "
    for a, b in ((" плюс ", " + "), (" минус ", " - "), (" умножить на ", " * "), (" умножь на ", " * "),
                 (" умноженное на ", " * "), (" помножить на ", " * "), (" разделить на ", " / "),
                 (" поделить на ", " / "), (" делить на ", " / "), (" деленное на ", " / "),
                 (" в квадрате ", " ** 2 "), (" в кубе ", " ** 3 "), (" процентов от ", " / 100 * ")):
        e = e.replace(a, b)
    # числа словами → цифры («двадцать пять» → 25)
    out, acc = [], None
    for w in e.split():
        if w in NUM_WORDS and w not in ("максимум", "минимум", "половина", "половину"):
            acc = (acc or 0) + NUM_WORDS[w]
            continue
        if acc is not None:
            out.append(str(acc))
            acc = None
        out.append(w.replace(",", "."))
    if acc is not None:
        out.append(str(acc))
    e = " ".join(out)
    if not re.fullmatch(r"[\d.+\-*/() ]+", e) or not re.search(r"\d", e) or not re.search(r"[+\-*/]", e):
        return None
    ops = {ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul, ast.Div: op.truediv, ast.Pow: op.pow,
           ast.USub: op.neg}

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in ops:
            if isinstance(n.op, ast.Pow) and abs(ev(n.right)) > 10:
                raise ValueError
            return ops[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in ops:
            return ops[type(n.op)](ev(n.operand))
        raise ValueError
    try:
        return ev(ast.parse(e, mode="eval"))
    except Exception:  # noqa: BLE001
        return None


def fmt_num(x: float) -> str:
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    return f"{x:.4f}".rstrip("0").rstrip(".").replace(".", ",")


def own_window_active() -> bool:
    """Активно ли окно самого ассистента (чтобы не закрыть его по Alt+F4)."""
    from ctypes import wintypes

    hwnd = ctypes.windll.user32.GetForegroundWindow()
    pid = wintypes.DWORD()
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value == os.getpid()


class Commands:
    def __init__(self) -> None:
        self._shortcuts: dict[str, str] | None = None
        self._start_apps: dict[str, tuple[str, str]] | None = None
        self._lnk_cache: dict[str, str] = {}
        self.user_commands = self._load_user_commands()
        self.finder = AppFinder()
        self.pending: dict | None = None       # ждём уточнения («какую?», «точно?»)
        self.timers: list[dict] = []
        self.power_at: float | None = None     # когда выключится/перезагрузится ПК
        self.power_kind = ""
        self.status = lambda text: None          # сообщение в строку статуса (ставит Assistant)

    # ---------------- пользовательские команды ----------------
    @staticmethod
    def _load_user_commands() -> list[dict]:
        if not USER_COMMANDS.exists():
            example = [
                {"phrases": ["открой мою папку", "мои проекты"], "run": str(Path.home() / "Documents"),
                 "say": "Открываю"},
                {"phrases": ["рабочий режим"], "run": ["notepad", "https://www.google.com"],
                 "say": "Включаю рабочий режим"},
            ]
            try:
                USER_COMMANDS.write_text(json.dumps(example, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
            return example
        try:
            data = json.loads(USER_COMMANDS.read_text(encoding="utf-8-sig"))
            return [c for c in data if isinstance(c, dict) and c.get("phrases")]
        except Exception:  # noqa: BLE001
            log.exception("commands.json повреждён")
            return []

    def reload(self) -> None:
        self.user_commands = self._load_user_commands()

    # ---------------- ярлыки меню Пуск ----------------
    def shortcuts(self) -> dict[str, str]:
        if self._shortcuts is None:
            found: dict[str, str] = {}
            roots = [
                Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
                Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
                Path.home() / "Desktop",
                Path(os.environ.get("PUBLIC", "")) / "Desktop",
            ]
            for root in roots:
                if not root.is_dir():
                    continue
                for p in root.rglob("*"):
                    if p.suffix.lower() in (".lnk", ".url", ".appref-ms"):
                        name = p.stem.lower()
                        if "uninstall" in name or "удал" in name:
                            continue
                        found.setdefault(name, str(p))
            self._shortcuts = found
        return self._shortcuts

    def lnk_target(self, lnk: str) -> str:
        """Куда указывает ярлык .lnk ("" — не удалось узнать)."""
        if lnk in self._lnk_cache:
            return self._lnk_cache[lnk]
        target = ""
        if lnk.lower().endswith(".lnk"):
            try:
                import comtypes
                import comtypes.client

                try:
                    comtypes.CoInitialize()
                except OSError:
                    pass
                shell = comtypes.client.CreateObject("WScript.Shell", dynamic=True)
                target = str(shell.CreateShortcut(lnk).TargetPath or "")
            except Exception:  # noqa: BLE001
                target = ""
        self._lnk_cache[lnk] = target
        return target

    @staticmethod
    def _target_ok(target: str) -> bool:
        """Цель ярлыка существует? Не-файловые цели (URL, AUMID) считаем рабочими."""
        if not target or target == "None" or not re.match(r"^[a-zA-Z]:[\\/]", target):
            return True
        return os.path.exists(target)

    def find_shortcut(self, spoken: str) -> tuple[str | None, str | None]:
        """→ (рабочий ярлык, имя битого ярлыка с таким названием)."""
        target = ALIASES.get(spoken, spoken)
        variants = {target, spoken, spoken.translate(TRANSLIT)}
        scored = []
        for name, path in self.shortcuts().items():
            best = 0.0
            for v in variants:
                if not v:
                    continue
                score = 1.0 if name == v else _ratio(v, name)
                if v in name.split() or name.startswith(v + " "):
                    score = max(score, 0.9)
                elif len(v) >= 4 and v in name:
                    score = max(score, 0.8)
                best = max(best, score)
            if best >= 0.72:
                scored.append((best, path))
        scored.sort(key=lambda x: -x[0])
        broken = None
        for _score, path in scored:
            if self._target_ok(self.lnk_target(path)):
                return path, broken
            broken = broken or Path(path).stem
            log.info("битый ярлык %s → %s", path, self.lnk_target(path))
        return None, broken

    # ---------------- главный разбор ----------------
    def handle(self, text: str, assistant=None, trigger: bool = False) -> str | None:
        """trigger=True — фраза услышана по слову-триггеру («открой …» без «Привет, ассистент»):
        только открыть/закрыть/игры, при неудаче — молчать (это могла быть обычная речь)."""
        t = norm(text)
        t = re.sub(r"^(пожалуйста|ассистент|слушай|эй|окей|ну|а|так|давай)\s+", "", t)
        t = re.sub(r"\s+(пожалуйста|плиз)$", "", t)
        t = fix_verb(t)
        if not t:
            return None
        if trigger:
            return self._handle_trigger(t)

        if self.pending:
            r = self._resolve_pending(t)
            if r is not None:
                return r

        # свои команды из commands.json
        for c in self.user_commands:
            for ph in c.get("phrases", []):
                if norm(ph) and (t == norm(ph) or _ratio(t, norm(ph)) >= 0.85):
                    runs = c.get("run", [])
                    for r in ([runs] if isinstance(runs, str) else runs):
                        self._open(r)
                    return c.get("say", "Готово")

        # служебные
        if re.fullmatch(r"(стоп|хватит|замолчи|тихо|отмена|ничего|забей)", t):
            return ""
        if re.fullmatch(r"(новый диалог|начни (новый|сначала|заново)( диалог| разговор)?|забудь (все|наш разговор|контекст))", t):
            if assistant is not None:
                assistant.ai.new_session()
            return "Хорошо, начинаем новый разговор."
        if re.search(r"^(что ты умеешь|какие (есть )?команды|помощь|справка)$", t):
            return ("Могу открыть и закрыть любую программу, даже если её перенесли в другую папку, "
                    "запустить Лигу, Валорант или КС, открыть сайт, найти в интернете или на ютубе. "
                    "Управляю громкостью, музыкой и окнами, печатаю текст под диктовку, считаю. "
                    "Ставлю таймеры и напоминания, выключаю и перезагружаю компьютер по таймеру. "
                    "В режиме «Команды и ИИ» отвечаю на любые вопросы.")

        # режим
        r = self._mode(t, assistant)
        if r is not None:
            return r

        # повторить / скопировать ответ
        if re.fullmatch(r"(повтори|повтори (ответ|еще раз)|что ты сказал|еще раз)", t):
            last = getattr(assistant, "last_answer", "") if assistant else ""
            return last or "Я пока ничего не говорил."
        if re.fullmatch(r"(скопируй|скопировать) (ответ|это|текст)", t):
            last = getattr(assistant, "last_answer", "") if assistant else ""
            if last and set_clipboard(last):
                return "Скопировал ответ в буфер обмена."
            return "Нечего копировать."

        # время, дата, батарея
        if re.fullmatch(r"(сколько (сейчас )?времени|который (сейчас )?час|сколько время|время)", t):
            now = dt.datetime.now()
            return f"Сейчас {now.hour}:{now.minute:02d}."
        if re.fullmatch(r"(какое )?(сегодня )?(число|дата|какое сегодня число|какой сегодня день)( сегодня)?", t) \
                or t in ("какой сегодня день", "какое сегодня число", "какой день недели"):
            d = dt.date.today()
            return f"Сегодня {WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month - 1]} {d.year} года."
        if re.fullmatch(r"(заряд|сколько заряда|какой заряд|батарея|заряд батареи|сколько батареи)( у ноутбука| ноутбука)?", t):
            return self._battery()

        # калькулятор
        m = re.fullmatch(r"(сколько будет|посчитай|вычисли|реши|сколько) (.+)", t)
        if m:
            val = safe_calc(m.group(2))
            if val is not None:
                return f"{fmt_num(val)}."

        # громкость
        r = self._volume(t)
        if r is not None:
            return r

        # музыка / видео
        if re.fullmatch(r"(пауза|поставь на паузу|останови (музыку|видео)|продолжи|играй|"
                        r"включи музыку|продолжи (музыку|видео)|воспроизведи)", t):
            press("play")
            return ""
        if re.fullmatch(r"(следующ(ий|ая|ее)( трек| песня| видео)?|дальше|переключи( трек| песню))", t):
            press("next")
            return ""
        if re.fullmatch(r"(предыдущ(ий|ая|ее)( трек| песня| видео)?|назад|верни( трек| песню))", t):
            press("prev")
            return ""

        # окна и экран
        r = self._windows(t)
        if r is not None:
            return r

        # печать под диктовку
        m = re.match(r"^(напечатай|введи текст|введи|набери текст|набери|вставь текст)[\s,:]+(.+)$", text.strip(), re.I)
        if m:
            if set_clipboard(m.group(2).strip()):
                time.sleep(0.05)
                press("ctrl", "v")
                return ""
            return "Не получилось вставить текст."

        # таймеры и напоминания
        r = self._timers(t, assistant)
        if r is not None:
            return r

        # питание
        r = self._power(t)
        if r is not None:
            return r

        # поиск
        m = re.match(r"^(найди|поищи|загугли|погугли|ищи)( в интернете| в гугле)? (на ютубе |в ютубе |на youtube )?(.+)$", t)
        if m:
            query = m.group(4).strip()
            if m.group(3):
                webbrowser.open("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query))
                return f"Ищу на ютубе: {query}"
            webbrowser.open("https://www.google.com/search?q=" + urllib.parse.quote(query))
            return f"Ищу: {query}"
        m = re.match(r"^(включи|найди|поставь) на ютубе (.+)$", t)
        if m:
            webbrowser.open("https://www.youtube.com/results?search_query=" + urllib.parse.quote(m.group(2)))
            return f"Ищу на ютубе: {m.group(2)}"

        # «поиграем в валорант», «го в кс»
        m = re.match(r"^(давай )?(поиграем|сыграем|играть|го|погнали|пошли)( в| во)? (.+)$", t)
        if m and self._find_game(m.group(4).strip()):
            return self._launch_game(self._find_game(m.group(4).strip()))

        # открыть / закрыть
        m = re.match(rf"^({OPEN_VERBS})( мне)? (программу |приложение |сайт |игру |папку )?(.+)$", t)
        if m:
            return self._open_named(m.group(4).strip())
        m = re.match(r"^(закрой|закрыть|выключи|заверши|выруби|отключи)( программу| приложение| игру)? (.+)$", t)
        if m:
            return self._close_named(m.group(3).strip())
        # «ютуб в эдже» без «открой»
        m = re.fullmatch(r"([\w ]{2,30}) (в|во|через) " + EDGE_WORD, t)
        if m and not re.match(r"(как|что|почему|зачем|где|когда|сколько)\b", t):
            return self._open_named(t)
        return None

    def _handle_trigger(self, t: str) -> str | None:
        m = re.match(rf"^({OPEN_VERBS})( мне)? (программу |приложение |сайт |игру |папку )?(.+)$", t)
        close = re.match(r"^(закрой|закрыть|заверши|выключи|выруби|отключи)( программу| приложение| игру)? (.+)$", t)
        if not m and not close:
            return None
        name = (m.group(4) if m else close.group(3)).strip()
        if close and re.match(r"^(компьютер|комп|пк|ноутбук|ноут|систему|виндовс|звук|свет|музыку|ии)\b", name):
            return None   # выключение ПК и прочее по триггеру не делаем — только с фразой вызова
        canon = canon_name(name)
        known = (canon or name in APPS or self._find_game(name) or self._find_known(name)
                 or self.finder.learned_path(name))
        if close:
            # закрывать по триггеру — только то, что точно узнали (не убить что-то из-за обрывка речи)
            return self._close_named(canon or name) if known else None
        if not known and (len(name) < 3 or len(name.split()) > 3):
            return None
        verb = m.group(1)
        if verb in ("включи", "вруби") and not canon and not self._find_game(name) and not self._find_known(name):
            return None   # «включи музыку / свет / звук» — не про программы
        r = self._open_named(name, quiet=True)
        return r or None

    # ---------------- уточнения ----------------
    def _resolve_pending(self, t: str) -> str | None:
        pend, self.pending = self.pending, None
        if re.fullmatch(r"(отмена|отмени|никакую|никакой|ни одну|не надо|ничего|нет не надо)", t):
            return "Хорошо, отменил."
        if pend["type"] == "confirm":
            if re.fullmatch(r"(да|ага|угу|конечно|давай|да давай|подтверждаю|точно|верно|да точно|yes|ок|окей)", t):
                pend["action"]()
                return pend.get("yes", "Готово.")
            if re.fullmatch(r"(нет|неа|не|не нужно)", t):
                return "Хорошо, не буду."
            return None
        if pend["type"] == "choose":
            items = pend["items"]
            idx = None
            ordinals = [r"(перв\w*|1|один|раз)", r"(втор\w*|2|два)", r"(трет\w*|3|три)", r"(четверт\w*|4|четыре)"]
            for i, pat in enumerate(ordinals[:len(items)]):
                if re.search(rf"\b{pat}\b", t):
                    idx = i
                    break
            if idx is None and re.search(r"\bпоследн\w*\b", t):
                idx = len(items) - 1
            if idx is None:
                best = max(range(len(items)), key=lambda i: _ratio(t, items[i]["label"].lower()))
                if _ratio(t, items[best]["label"].lower()) >= 0.6 or any(
                        w in items[best]["label"].lower() for w in t.split() if len(w) >= 4):
                    idx = best
            if idx is None:
                return None
            item = items[idx]
            self._launch_path(item["path"])
            self.finder.remember(pend["spoken"], item["path"])
            return f"Открываю {item['label']}. Запомнил."
        return None

    # ---------------- режим ----------------
    @staticmethod
    def _mode(t: str, assistant) -> str | None:
        off = (r"(только команды|режим команд|режим только команды|выключи ии|отключи ии|без ии|выключи нейросеть|"
               r"отключи нейросеть|выключи искусственный интеллект|режим без ии|не отвечай)")
        on = (r"(включи ии|режим ии|с ии|команды и ии|режим команды и ии|включи нейросеть|"
              r"включи искусственный интеллект|отвечай|режим ответов)")
        if re.fullmatch(off, t):
            if assistant is not None:
                assistant.set_ai_enabled(False)
            return "Режим «Только команды»: выполняю команды, ИИ не отвечает."
        if re.fullmatch(on, t):
            if assistant is not None:
                assistant.set_ai_enabled(True)
            return "Режим «Команды и ИИ»: выполняю команды и отвечаю на вопросы."
        if re.fullmatch(r"(какой (сейчас )?режим|в каком ты режиме)", t):
            on_now = assistant is None or assistant.settings.ai_enabled
            return "Сейчас режим «Команды и ИИ»." if on_now else "Сейчас режим «Только команды»."
        return None

    # ---------------- окна ----------------
    def _windows(self, t: str) -> str | None:
        user32 = ctypes.windll.user32
        if re.fullmatch(r"(сверни все|сверни все окна|сверни окна|свернуть все( окна)?|скрой( все)? окна|"
                        r"покажи рабочий стол|на рабочий стол|win d|вин д|сверни)", t):
            press("win", "d")
            return ""
        if re.fullmatch(r"(сверни|свернуть) (это |текущее )?окно", t):
            user32.ShowWindow(user32.GetForegroundWindow(), 6)   # SW_MINIMIZE
            return ""
        if re.fullmatch(r"(разверни|развернуть)( это| текущее)?( окно)?( на весь экран)?|на весь экран", t):
            user32.ShowWindow(user32.GetForegroundWindow(), 3)   # SW_MAXIMIZE
            return ""
        if re.fullmatch(r"(закрой|закрыть) (это |текущее |активное )?окно", t):
            if own_window_active():
                return "Сейчас активно моё окно — переключитесь на нужное и повторите."
            press("alt", "f4")
            return ""
        if re.fullmatch(r"(переключи окно|следующее окно|другое окно|переключись|альт таб|alt tab)", t):
            press("alt", "tab")
            return ""
        if re.fullmatch(r"(сделай |сними )?(скриншот|снимок экрана)", t):
            press("win", "snapshot")
            return "Скриншот сохранён в папку Изображения, Снимки экрана."
        return None

    @staticmethod
    def _battery() -> str:
        class SPS(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                        ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                        ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
        st = SPS()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
            return "Не смог узнать заряд."
        pct = st.BatteryLifePercent & 0xFF
        if (st.BatteryFlag & 0xFF) == 128 or pct == 255:
            return "У этого компьютера нет батареи — он работает от сети."
        plug = ", на зарядке" if st.ACLineStatus == 1 else ""
        return f"Заряд {pct} процентов{plug}."

    # ---------------- таймеры и напоминания ----------------
    def _timers(self, t: str, assistant) -> str | None:
        if re.fullmatch(r"(какие|покажи)( у меня)? (таймеры|напоминания)|сколько осталось( на таймере| до таймера)?", t):
            now = time.time()
            active = [x for x in self.timers if x["at"] > now]
            if not active:
                return "Активных таймеров нет."
            return "Осталось: " + "; ".join(f"{x['label']} — {say_duration(x['at'] - now)}" for x in active) + "."
        if re.fullmatch(r"(отмени|удали|сбрось|останови)( все)? (таймеры|таймер|напоминания|напоминание)", t):
            n = len(self.timers)
            for x in self.timers:
                x["timer"].cancel()
            self.timers.clear()
            return "Таймеры отменены." if n else "Активных таймеров нет."

        m = re.fullmatch(r"(поставь |заведи |включи |запусти )?(таймер|засеки)( на)? (.+)", t)
        if m:
            sec, _rest = split_duration(m.group(4))
            if sec:
                return self._add_timer(sec, f"таймер на {say_duration(sec)}",
                                       f"Таймер на {say_duration(sec)} закончился!", assistant)
        m = re.fullmatch(r"напомни( мне)? (.+)", t)
        if m:
            body = m.group(2)
            sec, rest = None, body
            mm = re.match(r"через (.+)", body)
            if mm:
                sec, rest = split_duration(mm.group(1))
            else:
                clk = parse_clock(body)
                if clk is not None:
                    sec = clk
                    rest = re.sub(r"\bв \d{1,2}(?:[ :.]\d{2})?(?: (утра|дня|вечера|ночи))?\b", "", body).strip()
            if sec:
                rest = re.sub(r"^(что |чтобы |про |о |об )", "", rest).strip() or "ты просил напомнить"
                return self._add_timer(sec, f"напоминание «{rest}»", f"Напоминаю: {rest}.", assistant)
            return "Скажите, когда напомнить: например, «напомни через 10 минут выключить плиту»."
        return None

    def _add_timer(self, sec: int, label: str, message: str, assistant) -> str:
        entry: dict = {"label": label, "at": time.time() + sec}

        def fire():
            if entry in self.timers:
                self.timers.remove(entry)
            log.info("сработал %s", label)
            if assistant is not None:
                assistant.notify(message)

        entry["timer"] = threading.Timer(sec, fire)
        entry["timer"].daemon = True
        entry["timer"].start()
        self.timers.append(entry)
        when = (dt.datetime.now() + dt.timedelta(seconds=sec)).strftime("%H:%M")
        return f"Поставил {label}. Сработает в {when}."

    # ---------------- питание ----------------
    def _power(self, t: str) -> str | None:
        if re.fullmatch(r"(заблокируй|блокируй|заблокировать)( компьютер| экран| пк)?", t):
            ctypes.windll.user32.LockWorkStation()
            return ""
        if re.fullmatch(r"(отмени|отменить|отмена|не) (выключени[ея]|перезагрузк[иу]|таймер выключения|выключай|перезагружай)", t):
            self._run(["shutdown", "/a"])
            self.power_at = None
            return "Выключение отменено."
        if re.fullmatch(r"(когда|во сколько) (выключится|перезагрузится) (компьютер|комп|пк)|сколько (осталось )?до (выключения|перезагрузки)", t):
            if self.power_at and self.power_at > time.time():
                return (f"{self.power_kind} в {dt.datetime.fromtimestamp(self.power_at).strftime('%H:%M')}, "
                        f"через {say_duration(self.power_at - time.time())}.")
            return "Выключение не запланировано."
        if re.fullmatch(r"(спящий режим|усни|режим сна|в сон|спать|засыпай|переведи в сон)( компьютер)?", t):
            self._run(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
            return ""
        if re.fullmatch(r"(гибернация|режим гибернации|включи гибернацию)", t):
            self._run(["shutdown", "/h"])
            return ""
        if re.fullmatch(r"(выйди|выйти|выход) из (системы|аккаунта|учетной записи)|смени пользователя|разлогинься", t):
            self.pending = {"type": "confirm", "action": lambda: self._run(["shutdown", "/l"]),
                            "yes": "Выхожу из системы."}
            return "Выйти из учётной записи? Несохранённое пропадёт. Скажите «да» или «нет»."

        m = re.fullmatch(rf"(выключи|выключить|выруби|отключи|заверши работу|выключись|вырубись|выключай)({DEVICE})?( .+)?", t) \
            or re.fullmatch(rf"(выключение)({DEVICE})?( .+)?", t)
        kind = "off"
        if not m:
            m = re.fullmatch(rf"(перезагрузи|перезагрузить|перезагрузись|ребутни|перезапусти)({DEVICE})?( .+)?", t)
            kind = "restart"
        if not m:
            return None
        device, rest = (m.group(2) or "").strip(), (m.group(3) or "").strip()
        sec = self._power_delay(rest)
        if not device and m.group(1) not in ("выключись", "вырубись", "перезагрузись", "выключение") and sec is None:
            return None  # «выключи свет», «перезапусти игру» — не про компьютер
        if rest and sec is None:
            return None
        sec = 60 if sec is None else max(5, sec)
        flag = "/s" if kind == "off" else "/r"
        what = "Выключение" if kind == "off" else "Перезагрузка"
        if self.power_at:
            self._run(["shutdown", "/a"])  # заменить прежний таймер
            time.sleep(0.3)
        self._run(["shutdown", flag, "/t", str(int(sec)), "/c",
                   f"{what} голосовой командой. Отмена: «отмени выключение»"])
        self.power_at, self.power_kind = time.time() + sec, what
        when = (dt.datetime.now() + dt.timedelta(seconds=sec)).strftime("%H:%M")
        verb = "Выключу" if kind == "off" else "Перезагружу"
        tail = f"через {say_duration(sec)}" + (f", в {when}" if sec >= 120 else "")
        return f"{verb} компьютер {tail}. Скажите «отмени выключение», если передумаете."

    @staticmethod
    def _power_delay(rest: str) -> int | None:
        if not rest:
            return None
        if re.fullmatch(r"(сейчас|немедленно|прямо сейчас|срочно|быстро|сразу)", rest):
            return 10
        m = re.fullmatch(r"через (.+)", rest)
        if m:
            sec, tail = split_duration(m.group(1))
            return sec if sec and not tail else None
        return parse_clock(rest)

    # ---------------- громкость ----------------
    def _volume(self, t: str) -> str | None:
        if re.fullmatch(r"(выключи звук|отключи звук|выруби звук|без звука|убери звук|мут|замьють?|включи звук|верни звук)", t):
            press("mute")
            return ""
        m = re.fullmatch(r"(?:поставь |сделай |установи )?громкость (?:на )?(.+?)(?: процентов| процента| процент|%)?", t)
        if m:
            n = parse_number(m.group(1))
            if n is not None:
                n = max(0, min(100, n))
                press("vol_down", times=50)          # в ноль (шаг Windows — 2%)
                press("vol_up", times=round(n / 2))
                return f"Громкость {n} процентов."
        if re.search(r"^(громче|погромче|прибавь( звук| громкость)?|сделай громче|увеличь громкость)$", t):
            press("vol_up", times=5)
            return ""
        if re.search(r"^(тише|потише|убавь( звук| громкость)?|сделай тише|уменьши громкость)$", t):
            press("vol_down", times=5)
            return ""
        return None

    # ---------------- запуск ----------------
    @staticmethod
    def _run(cmd: list[str]) -> None:
        subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)

    @staticmethod
    def _open(target: str) -> None:
        log.info("открываю %s", target)
        os.startfile(target)  # noqa: S606 — ShellExecute: программы, папки, ссылки, ярлыки

    @staticmethod
    def _launch_path(path: str) -> None:
        """Запуск exe/ярлыка с рабочей папкой программы (нужно многим играм)."""
        log.info("запускаю %s", path)
        if not re.match(r"^[a-zA-Z]:[\\/]", path):
            os.startfile(path)  # noqa: S606
            return
        folder = str(Path(path).parent)
        rc = ctypes.windll.shell32.ShellExecuteW(None, "open", path, None, folder, 1)
        if rc <= 32:
            raise OSError(f"ShellExecute вернул {rc} для {path}")

    # ---------------- игры ----------------
    @staticmethod
    def _find_game(name: str) -> str | None:
        name = re.sub(r"^(игру|игра) ", "", name.replace("-", " ")).strip()
        for key, g in GAMES.items():
            if name in g["names"]:
                return key
        for key, g in GAMES.items():
            if any(len(n) >= 5 and _ratio(name, n) >= 0.85 for n in g["names"]):
                return key
        return None

    def _riot_client(self) -> str | None:
        cfg = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Riot Games" / "RiotClientInstalls.json"
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            for key in ("rc_default", "rc_live"):
                path = data.get(key)
                if path and Path(path).exists():
                    return str(Path(path))
        except Exception:  # noqa: BLE001
            pass
        for drive in ("C", "D", "E", "F"):
            p = Path(f"{drive}:/Riot Games/Riot Client/RiotClientServices.exe")
            if p.exists():
                return str(p)
        # Riot перенесли — ищем на дисках
        self._ensure_index_for_search()
        for _s, e in self.finder.find(["riotclientservices"], min_score=0.95):
            return e["path"]
        return None

    def _launch_game(self, key: str) -> str:
        g = GAMES[key]
        if "riot" in g:
            rc = self._riot_client()
            if not rc:
                return f"Не нашёл Riot Client — {g['title']} не установлена?"
            log.info("запускаю %s через %s", g["title"], rc)
            subprocess.Popen([rc, f"--launch-product={g['riot']}", "--launch-patchline=live"])
            return f"Запускаю {g['title']}."
        if "steam" in g:
            try:
                self._open(f"steam://rungameid/{g['steam']}")
            except OSError:
                return "Не нашёл Steam — он установлен?"
            return f"Запускаю {g['title']}."
        return f"Не знаю, как запустить {g['title']}."

    # ---------------- приложения Windows (включая Microsoft Store) ----------------
    def start_apps(self) -> dict[str, tuple[str, str]]:
        """Имя → (AppID, куда указывает) из списка «Все приложения» (shell:AppsFolder)."""
        if self._start_apps is None:
            found: dict[str, tuple[str, str]] = {}
            try:
                import comtypes
                import comtypes.client

                try:
                    comtypes.CoInitialize()
                except OSError:
                    pass
                shell = comtypes.client.CreateObject("Shell.Application", dynamic=True)
                items = shell.NameSpace("shell:AppsFolder").Items()
                for i in range(items.Count):
                    it = items.Item(i)
                    name, path = str(it.Name or ""), str(it.Path or "")
                    low = name.lower()
                    if name and path and "uninstall" not in low and "удал" not in low:
                        try:
                            target = str(it.ExtendedProperty("System.Link.TargetParsingPath") or "")
                        except Exception:  # noqa: BLE001
                            target = ""
                        found.setdefault(low, (path, target))
            except Exception:  # noqa: BLE001
                log.exception("не удалось прочитать список приложений")
            self._start_apps = found
        return self._start_apps

    def find_start_app(self, spoken: str, names: list[str] | None = None) -> tuple[tuple[str, str] | None, str | None]:
        """→ ((имя, AppID) рабочего приложения или None, имя битой записи)."""
        apps = self.start_apps()
        candidates: list[tuple[float, str]] = []
        if names:
            for n in names:
                for name in apps:
                    if name == n or name.startswith(n + " "):
                        candidates.append((1.0, name))
        else:
            target = ALIASES.get(spoken, spoken)
            variants = [v for v in {target, spoken, spoken.translate(TRANSLIT)} if len(v) >= 3]
            for name in apps:
                best = 0.0
                for v in variants:
                    score = 1.0 if name == v else _ratio(v, name)
                    if v in name.split() or name.startswith(v + " "):
                        score = max(score, 0.9)
                    best = max(best, score)
                if best >= 0.8:
                    candidates.append((best, name))
        candidates.sort(key=lambda x: -x[0])
        broken = None
        for _s, name in candidates:
            appid, target = apps[name]
            if self._target_ok(target):
                return (name, appid), broken
            broken = broken or name
            log.info("битая запись в списке приложений: %s → %s", name, target)
        return None, broken

    @staticmethod
    def _launch_start_app(name: str, appid: str) -> str:
        log.info("запускаю приложение %s (%s)", name, appid)
        if re.match(r"^[a-zA-Z]:\\", appid) and Path(appid).exists():
            os.startfile(appid)  # noqa: S606
        else:
            subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + appid])
        return f"Открываю {name.title() if name.islower() else name}."

    @staticmethod
    def _find_known(name: str) -> str | None:
        name = name.strip()
        for key, a in KNOWN_APPS.items():
            if name in a["names"]:
                return key
        for key, a in KNOWN_APPS.items():
            if any(len(n) >= 6 and _ratio(name, n) >= 0.85 for n in a["names"]):
                return key
        return None

    # ---------------- поиск по дискам ----------------
    def _ensure_index_for_search(self) -> None:
        if not self.finder.entries:
            self.status("Первый раз ищу программы на дисках — до минуты…")
            self.finder.ensure_index(wait=True)
        else:
            self.finder.ensure_index()

    def _search_disk(self, variants: list[str], spoken: str, title: str | None = None,
                     broken: str | None = None) -> str | None:
        """Ищет exe в индексе (при промахе — пересканирует диски). Возвращает ответ или None."""
        self._ensure_index_for_search()
        results = self.finder.find(variants)
        if not results and time.time() - self.finder.scanned_at > 600 and not self.finder.scanning:
            self.status(f"Не нашёл «{spoken}» сразу — пересматриваю диски…")
            self.finder.scan()
            results = self.finder.find(variants)
        if not results:
            return None
        # одна и та же программа в нескольких местах/версиях → берём самую свежую
        groups: dict[str, list[tuple[float, dict]]] = {}
        for sc, e in results:
            groups.setdefault(e.get("stem", ""), []).append((sc, e))

        def label_of(e):
            desc = e.get("desc", "")
            if desc and self.finder.score([normalize(v) for v in variants], [desc]) >= 0.8:
                return desc.title()
            return Path(e["path"]).stem
        ranked = sorted(groups.items(), key=lambda kv: -max(s for s, _ in kv[1]))
        top_score = max(s for s, _ in ranked[0][1])

        def newest(items):
            def mtime(e):
                try:
                    return os.path.getmtime(e["path"])
                except OSError:
                    return 0
            return max(items, key=lambda x: (round(x[0], 2), -len(x[1]["path"]), mtime(x[1])))[1]

        close = [(ident, items) for ident, items in ranked if top_score - max(s for s, _ in items) < 0.03]
        if len(close) > 1 and top_score < 1.0:
            options = []
            for _ident, items in close[:4]:
                e = newest(items)
                label = label_of(e)
                options.append({"label": label, "path": e["path"]})
            self.pending = {"type": "choose", "items": options, "spoken": spoken}
            names = ", ".join(f"{i + 1} — {o['label']}" for i, o in enumerate(options))
            return f"Нашёл несколько: {names}. Какую открыть?"
        e = newest(ranked[0][1])
        self._launch_path(e["path"])
        self.finder.remember(spoken, e["path"])
        name = title or label_of(e)
        if broken:
            return f"Ярлык «{broken}» не работает — нашёл программу в {Path(e['path']).parent}. Открываю {name}."
        return f"Открываю {name}."

    # ---------------- Edge ----------------
    @staticmethod
    def _edge_exe() -> str | None:
        for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES"), os.environ.get("LOCALAPPDATA")):
            if base:
                p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
                if p.exists():
                    return str(p)
        return None

    def _open_in_edge(self, site: str) -> str:
        url = ""
        if site:
            site = canon_name(site) or site
            target = APPS.get(site, (None, None))[0]
            if target and target.startswith("http"):
                url = target
            elif re.fullmatch(r"[\w-]+(\.[\w-]+)+", site.replace(" точка ", ".")):
                url = "https://" + site.replace(" точка ", ".")
            else:
                url = "https://www.google.com/search?q=" + urllib.parse.quote(site)
        edge = self._edge_exe()
        if edge:
            subprocess.Popen([edge] + ([url] if url else []))
        else:
            self._open("microsoft-edge:" + (url or "about:home"))
        return f"Открываю {site + ' ' if site else ''}в Edge.".replace("  ", " ")

    # ---------------- открыть по имени ----------------
    def _open_named(self, name: str, quiet: bool = False) -> str:
        """quiet — не говорить «не нашёл» (фраза по слову-триггеру могла быть обычной речью)."""
        name = name.strip(" .,!?")
        r = self._open_named_inner(name)
        if quiet and r.startswith(("Не нашёл", "Ярлык «")) and "Открываю" not in r:
            log.info("триггер: %s", r)
            return ""
        return r

    def _open_named_inner(self, name: str) -> str:
        # «ютуб в эдже», «эдж», «гугл через edge»
        if re.search(EDGE_WORD, name):
            site = re.sub(EDGE_WORD, " ", name)
            site = re.sub(r"\b(в|во|через|браузер\w*|браузере)\b", " ", site)
            return self._open_in_edge(re.sub(r"\s+", " ", site).strip())
        game = self._find_game(name)
        if game:
            return self._launch_game(game)
        if name in APPS:
            self._open(APPS[name][0])
            return f"Открываю {name}."

        # 1) уже запускали / добавили вручную
        learned = self.finder.learned_path(name)
        if learned:
            try:
                self._launch_path(learned)
                return f"Открываю {Path(learned).stem}."
            except OSError:
                self.finder.forget(name)

        # искажённое распознаванием имя → каноническое («спотифаи», «Spotify», «ватсапе» → …)
        canon = canon_name(name)
        if canon and canon != name:
            log.info("имя «%s» понял как «%s»", name, canon)
            if re.search(EDGE_WORD, canon):
                return self._open_in_edge("")
            if self._find_game(canon):
                return self._launch_game(self._find_game(canon))
            if canon in APPS:
                self._open(APPS[canon][0])
                return f"Открываю {canon}."
            name = canon
            alias_url = ALIASES.get(canon, "")
            if alias_url.startswith("http"):
                webbrowser.open(alias_url)
                return f"Открываю {canon}."

        # 2) популярные приложения (Spotify, Telegram, WhatsApp, Discord)
        known = self._find_known(name)
        if known:
            a = KNOWN_APPS[known]
            app, broken = self.find_start_app("", names=a["start"])
            if app:
                self._launch_start_app(*app)
                return f"Открываю {a['title']}."
            r = self._search_disk([Path(x).stem for x in a["exe"]] + a["start"], name, a["title"], broken)
            if r:
                return r
            if not broken:
                try:
                    self._open(a["uri"])
                    return f"Открываю {a['title']}."
                except OSError:
                    pass
            return f"Не нашёл {a['title']} — оно установлено? Можно указать путь в настройках, вкладка «Программы»."

        # 3) список приложений Windows и ярлыки (только рабочие)
        app, broken_app = self.find_start_app(name)
        if app:
            return self._launch_start_app(*app)
        lnk, broken_lnk = self.find_shortcut(name)
        if lnk:
            self._open(lnk)
            return f"Открываю {Path(lnk).stem}."

        # 4) поиск по дискам
        alias = ALIASES.get(name)
        r = self._search_disk(spoken_variants(name), name, None, broken_app or broken_lnk)
        if r:
            return r
        if alias:
            try:
                self._open(alias)
                return f"Открываю {name}."
            except OSError:
                pass
        if re.fullmatch(r"[\w-]+\.(ru|kz|com|org|net|io|ai|me|tv)", name.replace(" точка ", ".")):
            webbrowser.open("https://" + name.replace(" точка ", "."))
            return f"Открываю сайт {name}."
        if broken_app or broken_lnk:
            return (f"Ярлык «{broken_app or broken_lnk}» не работает, а на дисках программу не нашёл. "
                    "Укажите её в настройках, вкладка «Программы».")
        return f"Не нашёл программу «{name}». Её можно добавить в настройках, вкладка «Программы»."

    def _close_named(self, name: str) -> str | None:
        name = name.strip(" .,!?")
        canon = canon_name(name)
        if canon and not (name in APPS or self._find_game(name) or self._find_known(name)):
            name = canon
        game = self._find_game(name)
        if game:
            for exe in GAMES[game]["exe"]:
                self._run(["taskkill", "/f", "/im", exe])
            return f"Закрываю {GAMES[game]['title']}."
        if re.search(EDGE_WORD, name):
            self._run(["taskkill", "/im", "msedge.exe"])
            return "Закрываю Edge."
        known = self._find_known(name)
        if known:
            for exe in KNOWN_APPS[known]["exe"]:
                self._run(["taskkill", "/im", exe])
            return f"Закрываю {KNOWN_APPS[known]['title']}."
        exe = APPS.get(name, (None, None))[1]
        if not exe:
            learned = self.finder.learned_path(name)
            if learned and learned.lower().endswith(".exe"):
                exe = Path(learned).name
        if not exe:
            lnk, _broken = self.find_shortcut(name)
            if lnk and lnk.lower().endswith(".lnk"):
                target = self.lnk_target(lnk)
                exe = Path(target).name if target.lower().endswith(".exe") else None
        if not exe and self.finder.entries:
            alias = ALIASES.get(name)
            res = self.finder.find(spoken_variants(name), limit=1)
            if res:
                exe = Path(res[0][1]["path"]).name
        if not exe:
            if name in ("звук", "музыку", "компьютер", "свет"):
                return None
            return f"Не знаю, как закрыть «{name}»."
        self._run(["taskkill", "/im", exe])
        return f"Закрываю {name}."
