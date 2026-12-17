#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
voice_chat.py — голосовой чат с агентом OpenCode.

Как это работает:
  1. Программа слушает микрофон и ждёт фразу вызова: «Привет, ассистент»
     (варианты: «Эй, ассистент», «Окей, ассистент», «Ассистент»).
  2. После вызова вы задаёте вопрос голосом (пауза или Enter — конец записи).
  3. Речь распознаётся локально моделью Whisper (faster-whisper).
  4. Текст отправляется агенту OpenCode через `opencode run` (сессия сохраняет контекст).
  5. Ответ озвучивается голосом Windows SAPI (русский голос, если установлен).

Запуск:  python voice_chat.py            (ожидание голосовой команды)
        python voice_chat.py --no-wake   (запись по Enter, без ожидания команды)
Выход:   Ctrl+C
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
import sounddevice as sd

SAMPLE_RATE = 16_000
DEFAULT_AGENT = "voice"
# Сессию создаёт сам OpenCode: её ID берём из JSON-ответа и запоминаем в файл.
# (Раньше тут был выдуманный ID "ses_voice" — OpenCode такую сессию не знает.)
SESSION_FILE = Path(__file__).resolve().parent / "session.txt"
DEFAULT_WHISPER_MODEL = "small"
SCRIPT_DIR = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

VOSK_MODEL_NAME = "vosk-model-small-ru-0.22"
VOSK_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_NAME}.zip"
MODELS_DIR = SCRIPT_DIR / "models"
DEFAULT_WAKE_PHRASES = "привет ассистент, эй ассистент, окей ассистент, слушай ассистент, ассистент"

try:
    import msvcrt

    def _key_pressed() -> str | None:
        try:
            if msvcrt.kbhit():
                return msvcrt.getwch()
        except OSError:  # например, ввод перенаправлен не из консоли
            pass
        return None

except ImportError:  # не-Windows: Enter завершает запись через stdin
    import select

    def _key_pressed() -> str | None:
        if select.select([sys.stdin], [], [], 0)[0]:
            return sys.stdin.read(1)
        return None


# --------------------------------------------------------------------------
# Ввод/вывод
# --------------------------------------------------------------------------

def _configure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _beep(freq: int, dur_ms: int = 120) -> None:
    try:
        import winsound

        winsound.Beep(freq, dur_ms)
    except Exception:
        pass


def _thinking_dots(stop_event: threading.Event) -> None:
    while not stop_event.wait(2.0):
        print(".", end="", flush=True)


# --------------------------------------------------------------------------
# Запись с микрофона
# --------------------------------------------------------------------------

def record_audio(
    threshold: float,
    silence_timeout: float,
    max_duration: float,
    no_speech_timeout: float,
    device: int | str | None,
) -> np.ndarray:
    """Записывает фразу с микрофона до паузы или нажатия Enter."""
    chunks: list[np.ndarray] = []
    stop = threading.Event()
    info = {"heard": False, "last_voice": time.time(), "started": time.time()}

    def callback(indata, frames, time_info, status):  # noqa: ARG001
        chunk = indata.copy()
        chunks.append(chunk)
        now = time.time()
        rms = float(np.sqrt(np.mean(np.square(chunk, dtype=np.float32))))
        if rms >= threshold:
            info["heard"] = True
            info["last_voice"] = now
        if info["heard"] and now - info["last_voice"] >= silence_timeout:
            stop.set()
        elif not info["heard"] and now - info["started"] >= no_speech_timeout:
            stop.set()
        if now - info["started"] >= max_duration:
            stop.set()

    def run_stream(rate: int) -> None:
        with sd.InputStream(
            samplerate=rate,
            channels=1,
            dtype="float32",
            callback=callback,
            device=device,
        ):
            while not stop.is_set():
                key = _key_pressed()
                if key in ("\r", "\n"):
                    break
                time.sleep(0.03)

    print("🎙  Говорите... (Enter — остановить)")
    _beep(880)
    samplerate = SAMPLE_RATE
    try:
        run_stream(samplerate)
    except sd.PortAudioError:
        # Микрофон не поддерживает 16 кГц — пишем с 48 кГц и пересэмплируем.
        chunks.clear()
        stop.clear()
        info.update({"heard": False, "last_voice": time.time(), "started": time.time()})
        samplerate = 48_000
        run_stream(samplerate)
    _beep(660)

    if not chunks:
        return np.zeros(0, dtype=np.float32)
    audio = np.concatenate(chunks).reshape(-1)
    if samplerate != SAMPLE_RATE:
        audio = _resample(audio, samplerate, SAMPLE_RATE)
    return audio


def calibrate_noise(device: int | str | None, duration: float = 0.8) -> float:
    """Измеряет уровень фонового шума, чтобы порог срабатывания подходил к микрофону."""
    try:
        frames = sd.rec(
            int(duration * SAMPLE_RATE),
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="float32",
            device=device,
        )
        sd.wait()
        return float(np.sqrt(np.mean(np.square(frames))))
    except Exception:  # noqa: BLE001
        return 0.0


def _resample(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    if orig_sr == target_sr or audio.size == 0:
        return audio
    duration = audio.size / orig_sr
    new_size = max(1, int(duration * target_sr))
    x_old = np.linspace(0.0, duration, num=audio.size, endpoint=False)
    x_new = np.linspace(0.0, duration, num=new_size, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


# --------------------------------------------------------------------------
# Распознавание речи (Whisper)
# --------------------------------------------------------------------------

def load_whisper(model_name: str):
    print(f"🧠 Загружаю модель распознавания «{model_name}» (первый запуск может скачать её)...")
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("faster-whisper не установлен. Выполните: pip install -r requirements.txt")
    try:
        return WhisperModel(model_name, device="cpu", compute_type="int8")
    except Exception as exc:  # noqa: BLE001
        sys.exit(f"Не удалось загрузить модель «{model_name}»: {exc}")


def transcribe(model, audio: np.ndarray, language: str | None) -> str:
    segments, _info = model.transcribe(
        audio,
        language=language,
        beam_size=5,
        vad_filter=True,
        condition_on_previous_text=False,
        vad_parameters={"min_silence_duration_ms": 500},
    )
    return " ".join(seg.text.strip() for seg in segments).strip()


# --------------------------------------------------------------------------
# Озвучка (Windows SAPI: pyttsx3, запасной вариант — PowerShell)
# --------------------------------------------------------------------------

def clean_for_speech(text: str) -> str:
    t = text
    t = re.sub(r"```.*?```", " ", t, flags=re.S)            # блоки кода
    t = re.sub(r"`([^`]*)`", r"\1", t)                       # код в строке
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)              # картинки
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)           # ссылки
    t = re.sub(r"https?://\S+", "ссылка", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)      # заголовки
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)           # маркеры списков
    t = re.sub(r"^\s*\d+[.)]\s+", "", t, flags=re.M)         # нумерация
    t = re.sub(r"[*_~>|#]", "", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", t)  # эмодзи
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > 3000:
        t = t[:3000].rsplit(" ", 1)[0] + "…"
    return t


class Speaker:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.engine = None
        self.backend = "none"
        if not enabled:
            return
        try:
            import pyttsx3

            engine = pyttsx3.init()
            self._pick_voice(engine)
            engine.setProperty("rate", 185)
            self.engine = engine
            self.backend = "pyttsx3"
        except Exception as exc:  # noqa: BLE001
            print(f"⚠  pyttsx3 недоступен ({exc}); озвучиваю через PowerShell.")
            self.backend = "powershell"

    @staticmethod
    def _pick_voice(engine) -> None:
        try:
            voices = engine.getProperty("voices") or []
        except Exception:  # noqa: BLE001
            return
        preferred = None
        for voice in voices:
            label = f"{getattr(voice, 'id', '')} {getattr(voice, 'name', '')}".lower()
            if "irina" in label:
                preferred = voice
                break
            if preferred is None and ("ru-ru" in label or "russian" in label):
                preferred = voice
        if preferred is not None:
            engine.setProperty("voice", preferred.id)
        else:
            print("⚠  Русский голос не найден — будет использован голос по умолчанию.")

    def say(self, text: str) -> None:
        if not self.enabled:
            return
        spoken = clean_for_speech(text)
        if not spoken:
            return
        try:
            if self.backend == "pyttsx3":
                self.engine.say(spoken)
                self.engine.runAndWait()
            else:
                self._say_powershell(spoken)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"⚠  Ошибка озвучки: {exc}")

    @staticmethod
    def _say_powershell(text: str) -> None:
        safe = text.replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$v = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'ru*' } | Select-Object -First 1; "
            "if ($v) { $s.SelectVoice($v.VoiceInfo.Name) }; "
            "$s.Rate = 1; "
            f"$s.Speak('{safe}');"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            creationflags=CREATE_NO_WINDOW,
            timeout=120,
        )


# --------------------------------------------------------------------------
# Голосовая команда вызова (Vosk, офлайн)
# --------------------------------------------------------------------------

def ensure_vosk_model() -> Path:
    """Возвращает путь к русской модели Vosk, при необходимости скачивает её."""
    target = MODELS_DIR / VOSK_MODEL_NAME
    if target.exists():
        return target

    import urllib.request
    import zipfile

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    archive = MODELS_DIR / f"{VOSK_MODEL_NAME}.zip.part"
    print("📥 Скачиваю модель голосовой команды (Vosk, ~45 МБ, один раз)...")
    try:
        with urllib.request.urlopen(VOSK_MODEL_URL, timeout=60) as resp, open(archive, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            next_mark = 10
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    if pct >= next_mark:
                        print(f"   {min(pct, 100)}%")
                        next_mark = pct - pct % 10 + 10
        print("📦 Распаковываю...")
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(MODELS_DIR)
    finally:
        try:
            archive.unlink(missing_ok=True)
        except OSError:
            pass

    if not target.exists():
        for entry in MODELS_DIR.iterdir():
            if entry.is_dir() and entry.name.startswith("vosk-model-small-ru"):
                return entry
    return target


def load_vosk_model():
    """Загружает модель Vosk для распознавания фразы вызова."""
    try:
        from vosk import Model, SetLogLevel
    except ImportError as exc:
        raise RuntimeError("не установлен пакет vosk — выполните: pip install vosk") from exc
    SetLogLevel(-1)
    model_dir = ensure_vosk_model()
    if not model_dir.exists():
        raise RuntimeError(f"модель Vosk не найдена: {model_dir}")
    print("👂 Готовлю распознавание голосовой команды (Vosk)...")
    return Model(str(model_dir))


def _words(text: str) -> list[str]:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е"))
    return cleaned.split()


def _word_match(heard: str, expected: str, threshold: float = 0.8) -> bool:
    if heard == expected:
        return True
    return SequenceMatcher(None, heard, expected).ratio() >= threshold


def _contains_wake(text: str, wake_phrases: list[list[str]]) -> bool:
    """Нечёткий поиск фразы вызова в распознанном тексте (слова могут слегка искажаться)."""
    words = _words(text)
    if not words:
        return False
    for phrase in wake_phrases:
        size = len(phrase)
        if size == 0 or size > len(words):
            continue
        for i in range(len(words) - size + 1):
            if all(_word_match(words[i + j], phrase[j]) for j in range(size)):
                return True
    return False


def wake_listen(model, wake_phrases: list[str], device: int | str | None) -> str:
    """Слушает микрофон, пока не прозвучит фраза вызова.

    Распознавание идёт без ограничения словаря (иначе Vosk подгоняет любую речь
    под фразы вызова и ложно срабатывает), а совпадение проверяется нечётко.
    Возвращает распознанный фрагмент; пустая строка — ручной запуск по Enter.
    """
    from vosk import KaldiRecognizer

    normalized = [" ".join(_words(p)) for p in wake_phrases if _words(p)]
    phrases = [_words(p) for p in normalized]
    recognizer = KaldiRecognizer(model, SAMPLE_RATE)

    print("🔔 Жду команду: " + " / ".join(f"«{p}»" for p in wake_phrases))
    print("   (или нажмите Enter, чтобы начать запись вручную; Ctrl+C — выход)")

    with sd.RawInputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="int16",
        blocksize=4000,
        device=device,
    ) as stream:
        while True:
            key = _key_pressed()
            if key in ("\r", "\n"):
                return ""
            data, _overflow = stream.read(4000)
            if recognizer.AcceptWaveform(bytes(data)):
                text = json.loads(recognizer.Result()).get("text", "")
                if _contains_wake(text, phrases):
                    return text
            else:
                partial = json.loads(recognizer.PartialResult()).get("partial", "")
                if _contains_wake(partial, phrases):
                    return partial


# --------------------------------------------------------------------------
# Общение с OpenCode
# --------------------------------------------------------------------------

def find_opencode(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    candidates: list[Path] = []
    localappdata = os.environ.get("LOCALAPPDATA", "")
    if localappdata:
        candidates.append(Path(localappdata) / "Programs" / "opencode" / "opencode.exe")
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        candidates.append(
            Path(appdata) / "npm" / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
        )
    for name in ("opencode.exe", "opencode.cmd", "opencode"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def load_session() -> str | None:
    try:
        sid = SESSION_FILE.read_text(encoding="utf-8").strip()
        return sid or None
    except OSError:
        return None


def save_session(sid: str | None) -> None:
    try:
        if sid:
            SESSION_FILE.write_text(sid, encoding="utf-8")
        else:
            SESSION_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def ask_ai(
    opencode_bin: str,
    agent: str,
    session: str | None,
    model: str | None,
    text: str,
    timeout: float,
) -> tuple[str | None, str | None, str | None]:
    """Отправляет текст агенту. Возвращает (ответ, ошибка, id_сессии).

    Если сохранённая сессия не найдена (удалена, другая версия OpenCode),
    повторяет запрос в новой сессии.
    """
    answer, error, sid = _ask_once(opencode_bin, agent, session, model, text, timeout)
    if session and error and not answer and re.search(r"(?i)session|not ?found|404", error):
        print("ℹ  Старая сессия не найдена — начинаю новый диалог.")
        answer, error, sid = _ask_once(opencode_bin, agent, None, model, text, timeout)
    return answer, error, sid or session


def _ask_once(
    opencode_bin: str,
    agent: str,
    session: str | None,
    model: str | None,
    text: str,
    timeout: float,
) -> tuple[str | None, str | None, str | None]:
    cmd = [opencode_bin, "run", "--format", "json", "--agent", agent]
    if session:
        cmd += ["--session", session]
    if model:
        cmd += ["--model", model]
    cmd.append(text)
    if opencode_bin.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd", "/c"] + cmd

    print("⏳ Думаю", end="", flush=True)
    stop_dots = threading.Event()
    dots = threading.Thread(target=_thinking_dots, args=(stop_dots,), daemon=True)
    dots.start()
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(SCRIPT_DIR),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
        except FileNotFoundError:
            return None, "Не найден исполняемый файл OpenCode.", None
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return None, f"Модель не ответила за {int(timeout)} секунд. Попробуйте ещё раз.", None
        except KeyboardInterrupt:
            proc.kill()
            raise
    finally:
        stop_dots.set()
        dots.join(timeout=1)
        print()

    return _parse_run_output(stdout, stderr, proc.returncode)


def _parse_run_output(
    stdout: str | None, stderr: str | None, returncode: int | None
) -> tuple[str | None, str | None, str | None]:
    answer, error, sid = _parse_events(stdout, stderr, returncode)
    return answer, error, sid


def _find_session_id(event: dict) -> str | None:
    for obj in (event, event.get("part") or {}, event.get("properties") or {}):
        if isinstance(obj, dict):
            sid = obj.get("sessionID") or obj.get("sessionId") or obj.get("session_id")
            if isinstance(sid, str) and sid:
                return sid
    return None


def _parse_events(
    stdout: str | None, stderr: str | None, returncode: int | None
) -> tuple[str | None, str | None, str | None]:
    parts: list[str] = []
    tools: list[str] = []
    error_message: str | None = None
    session_id: str | None = None

    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        session_id = session_id or _find_session_id(event)
        etype = event.get("type")
        if etype == "text":
            part = event.get("part") or {}
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        elif etype == "tool_use":
            part = event.get("part") or {}
            tool = part.get("tool")
            if tool:
                tools.append(str(tool))
        elif etype == "error":
            error_message = _format_error(event.get("error") or {})

    if error_message:
        return None, error_message, session_id

    answer = "\n\n".join(parts)
    if answer:
        return answer, None, session_id

    if returncode not in (0, None):
        detail = (stderr or "").strip().splitlines()
        tail = detail[-1] if detail else ""
        if tail:
            return None, f"OpenCode завершился с ошибкой: {tail[:300]}", session_id
        return None, f"OpenCode завершился с кодом {returncode}.", session_id
    if tools:
        return None, "Модель выполнила действие, но не дала текстового ответа.", session_id
    return None, "Пустой ответ от модели.", session_id


def _format_error(err: dict) -> str:
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    message = (
        err.get("message")
        or data.get("message")
        or err.get("name")
        or "Неизвестная ошибка"
    )
    kind = str(err.get("type") or data.get("type") or "")
    retry = err.get("retryAfterMs") or data.get("retryAfterMs")

    if (
        "free-limit" in kind
        or "FreeUsageLimit" in str(message)
        or err.get("status") == 429
        or data.get("statusCode") == 429
    ):
        wait = ""
        if isinstance(retry, (int, float)) and retry > 0:
            wait = f" Подождите примерно {max(1, round(retry / 60000))} мин."
        return (
            "Бесплатный лимит модели исчерпан." + wait +
            " Можно подождать или выбрать другую модель: --model provider/model."
        )
    if "context length" in str(message):
        return "Запрос слишком длинный для выбранной модели. Начните новый диалог с флагом --new-session."
    low = str(message).lower()
    if (
        "not authenticated" in low
        or "unauthorized" in low
        or "no credentials" in low
        or "not logged in" in low
        or err.get("status") == 401
        or data.get("statusCode") == 401
    ):
        return "OpenCode не авторизован. Выполните в командной строке: opencode auth login"
    return f"Ошибка модели: {message}"


# --------------------------------------------------------------------------
# Точка входа
# --------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Голосовой чат с агентом OpenCode (распознавание Whisper + озвучка SAPI).",
    )
    parser.add_argument("--model", help="Модель OpenCode, например opencode/deepseek-v4.1-flash-free")
    parser.add_argument("--offline", action="store_true",
                        help="Локальная модель Ollama (ollama/qwen3.5:4b): без интернета и лимитов, но медленнее")
    parser.add_argument("--agent", default=DEFAULT_AGENT, help=f"Агент OpenCode (по умолчанию: {DEFAULT_AGENT})")
    parser.add_argument("--session", help="ID существующей сессии OpenCode (по умолчанию: последняя сохранённая)")
    parser.add_argument("--new-session", action="store_true", help="Начать новый диалог (новый ID сессии)")
    parser.add_argument("--whisper-model", default=DEFAULT_WHISPER_MODEL,
                        help=f"Модель Whisper: tiny, base, small, medium (по умолчанию: {DEFAULT_WHISPER_MODEL})")
    parser.add_argument("--language", default="ru", help="Язык речи: ru, en, ... или auto (по умолчанию: ru)")
    parser.add_argument("--no-tts", action="store_true", help="Не озвучивать ответы")
    parser.add_argument("--no-beeps", action="store_true", help="Отключить звуковые сигналы записи")
    parser.add_argument("--no-wake", action="store_true",
                        help="Не ждать голосовую команду: начинать запись по Enter")
    parser.add_argument("--wake-phrase", default=DEFAULT_WAKE_PHRASES,
                        help="Фразы вызова через запятую (по умолчанию: %(default)s)")
    parser.add_argument("--device", help="Устройство ввода (номер или имя), см. --list-devices")
    parser.add_argument("--list-devices", action="store_true", help="Показать аудиоустройства и выйти")
    parser.add_argument("--threshold", type=float, default=0.01,
                        help="Минимальный порог громкости; адаптируется к шуму микрофона")
    parser.add_argument("--silence", type=float, default=2.0,
                        help="Секунд тишины до авто-остановки (по умолчанию: 2.0)")
    parser.add_argument("--timeout", type=float, default=300.0,
                        help="Максимальное ожидание ответа модели, сек (по умолчанию: 300)")
    parser.add_argument("--opencode-bin", help="Путь к opencode.exe (обычно определяется автоматически)")
    parser.add_argument("--once", action="store_true", help="Задать один вопрос и выйти")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    _configure_stdout()

    if args.list_devices:
        print(sd.query_devices())
        return 0

    try:
        default_input = sd.query_devices(kind="input")
        mic_name = default_input.get("name", "неизвестно")
    except Exception as exc:  # noqa: BLE001
        print(f"⚠  Не удалось найти микрофон: {exc}")
        print("   Проверьте, что микрофон подключён, или укажите устройство: --list-devices / --device.")
        return 1

    opencode_bin = find_opencode(args.opencode_bin)
    if not opencode_bin:
        print("⚠  Не найден CLI OpenCode.")
        print("   Запустите установщик VoiceChat-Setup.exe или установите: npm install -g @opencode/cli")
        return 1

    if args.new_session:
        save_session(None)
        session = None
    else:
        session = args.session or load_session()

    model = args.model or ("ollama/qwen3.5:4b" if args.offline else None)

    print("=" * 62)
    print("  Голосовой чат с OpenCode")
    print("=" * 62)
    print(f"  Микрофон: {mic_name}")
    print(f"  Агент: {args.agent}   Сессия: {session or 'новая'}")
    print(f"  Модель ИИ: {model or 'по умолчанию (из настроек агента)'}")
    print("  Ctrl+C — выход.")
    print()

    whisper = load_whisper(args.whisper_model)
    speaker = Speaker(enabled=not args.no_tts)
    language = None if args.language.lower() == "auto" else args.language
    no_speech_timeout = 15.0

    print("🎚  Калибрую микрофон (помолчите секунду)...")
    noise = calibrate_noise(args.device)
    threshold = max(args.threshold, noise * 3.0)
    print(f"   Порог чувствительности: {threshold:.3f} (фон: {noise:.3f})")
    print()

    wake_mode = not args.no_wake
    wake_phrases = [p.strip() for p in args.wake_phrase.split(",") if p.strip()]
    vosk_model = None
    if wake_mode:
        if not wake_phrases:
            wake_phrases = ["привет ассистент"]
        try:
            vosk_model = load_vosk_model()
        except Exception as exc:  # noqa: BLE001
            print(f"⚠  Голосовая команда недоступна: {exc}")
            print("   Продолжаю в режиме записи по Enter (как с --no-wake).")
            wake_mode = False
        print()

    while True:
        try:
            if wake_mode:
                try:
                    heard = wake_listen(vosk_model, wake_phrases, args.device)
                except sd.PortAudioError as exc:
                    print(f"⚠  Микрофон не отдаёт 16 кГц для голосовой команды ({exc}).")
                    print("   Перехожу в режим записи по Enter.\n")
                    wake_mode = False
                    continue
                if heard:
                    print(f"👂 Услышал: «{heard}»")
                else:
                    print("⌨️  Ручной запуск.")
            else:
                input("Нажмите Enter, чтобы говорить... ")
            audio = record_audio(
                threshold=threshold,
                silence_timeout=args.silence,
                max_duration=60.0,
                no_speech_timeout=no_speech_timeout,
                device=args.device,
            )
            duration = len(audio) / SAMPLE_RATE
            if duration < 0.35:
                print("⚠  Слишком короткая запись — попробуйте ещё раз.\n")
                continue

            print("🧠 Распознаю речь...")
            user_text = transcribe(whisper, audio, language)
            if not user_text:
                print("⚠  Не расслышал. Попробуйте ещё раз.\n")
                continue
            print(f"🗣  Вы: {user_text}\n")

            answer, error, session = ask_ai(
                opencode_bin=opencode_bin,
                agent=args.agent,
                session=session,
                model=model,
                text=user_text,
                timeout=args.timeout,
            )
            save_session(session)
            if error:
                print(f"⚠  {error}\n")
                speaker.say(error)
                if args.once:
                    return 1
                continue
            if not answer:
                print("⚠  Пустой ответ от модели.\n")
                if args.once:
                    return 1
                continue

            print(f"🤖 {answer}\n")
            speaker.say(answer)
            if args.once:
                return 0

        except (KeyboardInterrupt, EOFError):
            print("\nДо встречи!")
            return 0


if __name__ == "__main__":
    sys.exit(main())
