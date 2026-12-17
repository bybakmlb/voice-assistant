# -*- coding: utf-8 -*-
"""
pc_commands.py — голосовые команды для компьютера (без ИИ, работают мгновенно).

ИИ не получает доступа к системе: выполняются только команды из этого файла
и из commands.json (свои команды пользователя). Всё остальное уходит ИИ.

handle(text) возвращает:
  None — это не команда, отправить вопрос ИИ;
  str  — ответ, который нужно показать и озвучить ("" — промолчать).
"""

from __future__ import annotations

import ctypes
import datetime as dt
import json
import logging
import os
import re
import subprocess
import urllib.parse
import webbrowser
from difflib import SequenceMatcher
from pathlib import Path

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
    "документы": (str(Path.home() / "Documents"), None),
    "рабочий стол": (str(Path.home() / "Desktop"), None),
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

NUM_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5,
    "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10, "двадцать": 20,
    "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60, "семьдесят": 70,
    "восемьдесят": 80, "девяносто": 90, "сто": 100, "половина": 50, "половину": 50,
    "максимум": 100, "минимум": 0,
}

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


class Commands:
    def __init__(self) -> None:
        self._shortcuts: dict[str, str] | None = None
        self._start_apps: dict[str, str] | None = None
        self.user_commands = self._load_user_commands()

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
            data = json.loads(USER_COMMANDS.read_text(encoding="utf-8"))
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

    def find_shortcut(self, spoken: str) -> str | None:
        target = ALIASES.get(spoken, spoken)
        variants = {target, spoken, spoken.translate(TRANSLIT)}
        best, best_score = None, 0.0
        for name, path in self.shortcuts().items():
            for v in variants:
                if not v:
                    continue
                if name == v:
                    return path
                score = _ratio(v, name)
                if v in name.split() or name.startswith(v + " "):
                    score = max(score, 0.9)
                elif len(v) >= 4 and v in name:
                    score = max(score, 0.8)
                if score > best_score:
                    best, best_score = path, score
        return best if best_score >= 0.72 else None

    # ---------------- главный разбор ----------------
    def handle(self, text: str, assistant=None) -> str | None:
        t = norm(text)
        t = re.sub(r"^(пожалуйста|ассистент|слушай|эй|окей|ну)\s+", "", t)
        t = re.sub(r"\s+пожалуйста$", "", t)
        if not t:
            return None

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
            return ("Я отвечаю на любые вопросы через ИИ. А ещё могу открыть программу или сайт, "
                    "найти что-то в интернете или на ютубе, изменить громкость, управлять музыкой, "
                    "запустить Лигу, Валорант или КС, открыть Спотифай, Телеграм, Ватсап или Дискорд, свернуть окна, сделать скриншот, заблокировать или выключить компьютер, "
                    "сказать время и дату.")

        # время и дата
        if re.fullmatch(r"(сколько (сейчас )?времени|который (сейчас )?час|сколько время|время)", t):
            now = dt.datetime.now()
            return f"Сейчас {now.hour}:{now.minute:02d}."
        if re.fullmatch(r"(какое )?(сегодня )?(число|дата|какое сегодня число|какой сегодня день)( сегодня)?", t) \
                or t in ("какой сегодня день", "какое сегодня число", "какой день недели"):
            d = dt.date.today()
            return f"Сегодня {WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month - 1]} {d.year} года."

        # громкость
        r = self._volume(t)
        if r is not None:
            return r

        # музыка / видео
        if re.fullmatch(r"(пауза|поставь на паузу|останови (музыку|видео)|продолжи|играй|"
                        r"включи музыку|продолжи (музыку|видео)|воспроизведи)", t):
            press("play")
            return ""
        if re.fullmatch(r"(следующ(ий|ая|ее)( трек| песня| видео)?|дальше|переключи( трек| песню)?)", t):
            press("next")
            return ""
        if re.fullmatch(r"(предыдущ(ий|ая|ее)( трек| песня| видео)?|назад|верни( трек| песню)?)", t):
            press("prev")
            return ""

        # окна и экран
        if re.fullmatch(r"(сверни( все| всё)?( окна)?|сверни все|свернуть( все)?( окна)?|скрой( все)? окна|"
                        r"покажи рабочий стол|на рабочий стол|win d|вин д)", t):
            press("win", "d")
            return ""
        if re.fullmatch(r"(сделай |сними )?(скриншот|снимок экрана)", t):
            press("win", "snapshot")
            return "Скриншот сохранён в папку Изображения, Снимки экрана."

        # питание
        if re.fullmatch(r"(заблокируй|блокируй|заблокировать)( компьютер| экран| пк)?", t):
            ctypes.windll.user32.LockWorkStation()
            return ""
        if re.fullmatch(r"(отмени|отменить|отмена) (выключени[ея]|перезагрузк[иу])", t):
            self._run(["shutdown", "/a"])
            return "Выключение отменено."
        if re.fullmatch(r"(выключи|выключить|выруби|заверши работу)( компьютер| пк| комп)?", t) and t not in ("выключи",):
            self._run(["shutdown", "/s", "/t", "60", "/c", "Выключение голосовой командой. Отмена: «отмени выключение»"])
            return "Выключаю компьютер через минуту. Скажите «отмени выключение», если передумали."
        if re.fullmatch(r"(перезагрузи|перезагрузить|ребутни)( компьютер| пк| комп)?", t):
            self._run(["shutdown", "/r", "/t", "60", "/c", "Перезагрузка голосовой командой. Отмена: «отмени перезагрузку»"])
            return "Перезагружаю через минуту. Скажите «отмени перезагрузку», если передумали."
        if re.fullmatch(r"(спящий режим|усни|режим сна|в сон)", t):
            self._run(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])
            return ""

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

        # «ютуб в эдже» без «открой»
        m = re.fullmatch(r"([\w ]{2,30}) (в|во|через) " + EDGE_WORD, t)
        if m and not re.match(r"(как|что|почему|зачем|где|когда|сколько)\b", t):
            return self._open_named(t)

        # «поиграем в валорант», «го в кс»
        m = re.match(r"^(давай )?(поиграем|сыграем|играть|го|погнали|пошли)( в| во)? (.+)$", t)
        if m and self._find_game(m.group(4).strip()):
            return self._launch_game(self._find_game(m.group(4).strip()))

        # открыть / закрыть
        m = re.match(r"^(открой|запусти|запустится|включи|открыть|запустить)( мне)? (программу |приложение |сайт |игру )?(.+)$", t)
        if m:
            return self._open_named(m.group(4).strip())
        m = re.match(r"^(закрой|закрыть|выключи|заверши)( программу| приложение)? (.+)$", t)
        if m:
            return self._close_named(m.group(3).strip())
        return None

    # ---------------- реализация ----------------
    def _volume(self, t: str) -> str | None:
        if re.fullmatch(r"(выключи звук|без звука|убери звук|мут|замьють?|включи звук|верни звук)", t):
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

    @staticmethod
    def _run(cmd: list[str]) -> None:
        subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)

    @staticmethod
    def _open(target: str) -> None:
        log.info("открываю %s", target)
        os.startfile(target)  # noqa: S606 — ShellExecute: программы, папки, ссылки, ярлыки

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

    @staticmethod
    def _riot_client() -> str | None:
        cfg = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Riot Games" / "RiotClientInstalls.json"
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            for key in ("rc_default", "rc_live"):
                path = data.get(key)
                if path and Path(path).exists():
                    return str(Path(path))
        except Exception:  # noqa: BLE001
            pass
        for drive in ("C", "D", "E"):
            p = Path(f"{drive}:/Riot Games/Riot Client/RiotClientServices.exe")
            if p.exists():
                return str(p)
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
    def start_apps(self) -> dict[str, str]:
        """Имя → AppID из списка «Все приложения» (shell:AppsFolder)."""
        if self._start_apps is None:
            found: dict[str, str] = {}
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
                        found.setdefault(low, path)
            except Exception:  # noqa: BLE001
                log.exception("не удалось прочитать список приложений")
            self._start_apps = found
        return self._start_apps

    def find_start_app(self, spoken: str, names: list[str] | None = None) -> tuple[str, str] | None:
        """Ищет приложение по имени. names — точные варианты имени (для KNOWN_APPS)."""
        apps = self.start_apps()
        for n in names or []:
            for name, appid in apps.items():
                if name == n or name.startswith(n + " "):
                    return name, appid
        if names:
            return None
        target = ALIASES.get(spoken, spoken)
        variants = [v for v in {target, spoken, spoken.translate(TRANSLIT)} if len(v) >= 3]
        best, best_score = None, 0.0
        for name, appid in apps.items():
            for v in variants:
                score = 1.0 if name == v else _ratio(v, name)
                if v in name.split() or name.startswith(v + " "):
                    score = max(score, 0.9)
                if score > best_score:
                    best, best_score = (name, appid), score
        return best if best_score >= 0.8 else None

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

    def _launch_known(self, key: str) -> str:
        a = KNOWN_APPS[key]
        app = self.find_start_app("", names=a["start"])
        if app:
            self._launch_start_app(*app)
            return f"Открываю {a['title']}."
        try:
            self._open(a["uri"])
            return f"Открываю {a['title']}."
        except OSError:
            pass
        lnk = self.find_shortcut(a["start"][0])
        if lnk:
            self._open(lnk)
            return f"Открываю {a['title']}."
        return f"Не нашёл {a['title']} — оно установлено?"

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

    def _open_named(self, name: str) -> str:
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
        known = self._find_known(name)
        if known:
            return self._launch_known(known)
        app = self.find_start_app(name)
        if app:
            return self._launch_start_app(*app)
        lnk = self.find_shortcut(name)
        if lnk:
            self._open(lnk)
            return f"Открываю {Path(lnk).stem}."
        alias = ALIASES.get(name)
        if alias:
            try:
                self._open(alias)
                return f"Открываю {name}."
            except OSError:
                pass
        if re.fullmatch(r"[\w-]+\.(ru|kz|com|org|net|io|ai|me|tv)", name.replace(" точка ", ".")):
            webbrowser.open("https://" + name.replace(" точка ", "."))
            return f"Открываю сайт {name}."
        return f"Не нашёл программу «{name}». Её можно добавить в файл commands.json."

    def _close_named(self, name: str) -> str | None:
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
            lnk = self.find_shortcut(name)
            if lnk and lnk.lower().endswith(".lnk"):
                exe = self._lnk_target_exe(lnk)
        if not exe:
            if name in ("звук", "музыку", "компьютер"):
                return None
            return f"Не знаю, как закрыть «{name}»."
        self._run(["taskkill", "/im", exe])
        return f"Закрываю {name}."

    @staticmethod
    def _lnk_target_exe(lnk: str) -> str | None:
        try:
            import comtypes.client

            shell = comtypes.client.CreateObject("WScript.Shell", dynamic=True)
            target = shell.CreateShortcut(lnk).TargetPath
            return Path(target).name if target.lower().endswith(".exe") else None
        except Exception:  # noqa: BLE001
            return None
