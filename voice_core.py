# -*- coding: utf-8 -*-
"""
voice_core.py — «движок» голосового ассистента (без интерфейса).

Состав:
  Settings      — настройки в settings.json рядом с программой
  devices       — список микрофонов и динамиков (выбор по имени)
  MicStream     — непрерывный поток с микрофона (16 кГц, моно) + уровень громкости
  Speaker       — озвучка Windows SAPI в WAV и проигрывание на выбранном динамике
  Recognizer    — Whisper (faster-whisper), фильтр «галлюцинаций»
  WakeDetector  — фраза вызова через Vosk (офлайн), нечёткое совпадение
  OpenCodeClient— запросы к агенту OpenCode, сессия сохраняется между запусками
  Assistant     — конечный автомат: ждём фразу → пишем вопрос → распознаём →
                  локальная команда ПК или вопрос ИИ → ответ голосом
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from collections import deque
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

import numpy as np
import sounddevice as sd

APP_DIR = Path(__file__).resolve().parent
SETTINGS_FILE = APP_DIR / "settings.json"
SESSION_FILE = APP_DIR / "session.txt"
MODELS_DIR = APP_DIR / "models"
LOG_FILE = APP_DIR / "app.log"

SAMPLE_RATE = 16_000
BLOCK = 1600  # 100 мс
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

VOSK_MODEL_NAME = "vosk-model-small-ru-0.22"
VOSK_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_NAME}.zip"

DEFAULT_DEVICE = "По умолчанию"

log = logging.getLogger("voice")


def setup_logging() -> None:
    from logging.handlers import RotatingFileHandler

    handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)


# ==========================================================================
# Настройки
# ==========================================================================

@dataclass
class Settings:
    input_device: str = DEFAULT_DEVICE
    output_device: str = DEFAULT_DEVICE
    wake_enabled: bool = True
    trigger_words: bool = True    # «открой/запусти/закрой …» без фразы вызова (только команды)
    wake_phrases: str = "привет ассистент, эй ассистент, окей ассистент, слушай ассистент, ассистент"
    whisper_model: str = "small"
    language: str = "ru"
    ai_model: str = "auto"        # auto = выбирать самому и менять при лимитах
    ai_allow_paid: bool = False   # в авто-режиме после бесплатных пробовать свои платные провайдеры
    agent: str = "voice"
    tts_enabled: bool = True
    tts_voice: str = ""           # пусто = русский голос, если есть
    tts_rate: int = 1             # -10..10
    tts_volume: int = 100         # 0..100
    beeps: bool = True
    silence_sec: float = 1.6
    sensitivity: float = 3.0      # во сколько раз голос громче фона
    pc_commands: bool = True
    ai_enabled: bool = True       # False — режим «Только команды»
    ai_timeout: int = 300
    hotkey: str = "F9"            # глобальная клавиша вызова ("" — выключена)
    hotkey_launch: bool = True    # клавиша запускает ассистента, даже когда он закрыт
    window_geometry: str = ""

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
            for k, v in data.items():
                if hasattr(s, k) and isinstance(v, type(getattr(s, k))):
                    setattr(s, k, v)
                elif hasattr(s, k) and isinstance(getattr(s, k), float) and isinstance(v, int):
                    setattr(s, k, float(v))
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("settings.json повреждён, беру значения по умолчанию")
        return s

    def save(self) -> None:
        try:
            SETTINGS_FILE.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            log.exception("не удалось сохранить настройки")

    def phrases(self) -> list[str]:
        return [p.strip() for p in self.wake_phrases.split(",") if p.strip()] or ["привет ассистент"]


# ==========================================================================
# Устройства
# ==========================================================================

def _preferred_hostapi() -> int | None:
    """MME: самый «терпимый» драйвер Windows (сам пересэмплирует), без дублей."""
    try:
        for i, api in enumerate(sd.query_hostapis()):
            if api.get("name") == "MME":
                return i
    except Exception:  # noqa: BLE001
        pass
    return None


def list_devices(kind: str) -> list[str]:
    """Имена устройств ввода (kind='input') или вывода ('output')."""
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    api = _preferred_hostapi()
    names: list[str] = []
    try:
        for d in sd.query_devices():
            if d.get(key, 0) <= 0:
                continue
            if api is not None and d.get("hostapi") != api:
                continue
            name = d["name"]
            low = name.lower()
            if any(k in low for k in ("sound mapper", "первичный", "primary sound", "переназначение")):
                continue
            if name not in names:
                names.append(name)
    except Exception:  # noqa: BLE001
        log.exception("не удалось получить список устройств")
    return [DEFAULT_DEVICE] + names


def resolve_device(name: str, kind: str) -> int | None:
    """Имя → индекс sounddevice (None = устройство Windows по умолчанию)."""
    if not name or name == DEFAULT_DEVICE:
        return None
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    api = _preferred_hostapi()
    try:
        devs = list(enumerate(sd.query_devices()))
    except Exception:  # noqa: BLE001
        return None
    for i, d in devs:
        if d["name"] == name and d.get(key, 0) > 0 and (api is None or d.get("hostapi") == api):
            return i
    for i, d in devs:  # то же имя у другого драйвера
        if d["name"] == name and d.get(key, 0) > 0:
            return i
    return None


# ==========================================================================
# Звук: сигналы и проигрывание
# ==========================================================================

_play_lock = threading.Lock()
_play_stop = threading.Event()


def play_audio(data: np.ndarray, samplerate: int, device: int | None) -> bool:
    """Проигрывает звук на устройстве. Возвращает False, если прервано stop_audio()."""
    with _play_lock:
        _play_stop.clear()
        try:
            sd.play(data, samplerate, device=device)
        except sd.PortAudioError:
            log.warning("устройство вывода %s не приняло звук, играю на устройстве по умолчанию", device)
            sd.play(data, samplerate)
        duration = len(data) / samplerate
        end = time.time() + duration + 0.3
        while time.time() < end:
            if _play_stop.wait(0.05):
                sd.stop()
                return False
        try:
            sd.wait()
        except Exception:  # noqa: BLE001
            pass
        return True


def stop_audio() -> None:
    _play_stop.set()


def make_beep(freq: float, ms: int = 110, volume: float = 0.25) -> np.ndarray:
    t = np.linspace(0, ms / 1000, int(22050 * ms / 1000), endpoint=False)
    tone = np.sin(2 * np.pi * freq * t) * volume
    fade = min(len(tone) // 4, 300)
    if fade:
        env = np.ones_like(tone)
        env[:fade] = np.linspace(0, 1, fade)
        env[-fade:] = np.linspace(1, 0, fade)
        tone *= env
    return tone.astype(np.float32)


def _resample(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    if orig_sr == target_sr or audio.size == 0:
        return audio
    new_size = max(1, int(round(audio.size * target_sr / orig_sr)))
    x_old = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=new_size, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


# ==========================================================================
# Микрофон: один непрерывный поток
# ==========================================================================

class MicStream:
    """Пишет микрофон блоками по 100 мс (float32, 16 кГц) в очередь."""

    def __init__(self, device: int | None) -> None:
        self.device = device
        self.queue: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=600)
        self.level = 0.0
        self._stream: sd.InputStream | None = None
        self._rate = SAMPLE_RATE

    def start(self) -> None:
        try:
            self._open(SAMPLE_RATE)
        except sd.PortAudioError:
            info = sd.query_devices(self.device if self.device is not None else sd.default.device[0])
            rate = int(info.get("default_samplerate") or 48000)
            log.info("микрофон не поддерживает 16 кГц, пишу в %s Гц с пересэмплированием", rate)
            self._open(rate)

    def _open(self, rate: int) -> None:
        self._rate = rate
        self._stream = sd.InputStream(
            samplerate=rate,
            channels=1,
            dtype="float32",
            blocksize=int(BLOCK * rate / SAMPLE_RATE),
            device=self.device,
            callback=self._callback,
        )
        self._stream.start()

    def _callback(self, indata, frames, time_info, status):  # noqa: ARG002
        block = indata[:, 0].copy()
        if self._rate != SAMPLE_RATE:
            block = _resample(block, self._rate, SAMPLE_RATE)
        self.level = float(np.sqrt(np.mean(np.square(block)))) if block.size else 0.0
        try:
            self.queue.put_nowait(block)
        except queue.Full:
            try:
                self.queue.get_nowait()
                self.queue.put_nowait(block)
            except queue.Empty:
                pass

    def drain(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                return

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001
                pass
            self._stream = None


# ==========================================================================
# Озвучка: Windows SAPI → WAV → выбранный динамик
# ==========================================================================

def clean_for_speech(text: str) -> str:
    t = text
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", "ссылка", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s*[-*+•]\s+", "", t, flags=re.M)
    t = re.sub(r"^\s*\d+[.)]\s+", "", t, flags=re.M)
    t = re.sub(r"[*_~>|#]", "", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def split_for_speech(text: str, limit: int = 280) -> list[str]:
    """Режет текст на куски по предложениям, чтобы речь начиналась быстрее."""
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    chunks: list[str] = []
    cur = ""
    for s in sentences:
        if cur and len(cur) + len(s) + 1 > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def list_voices() -> list[str]:
    """Названия установленных голосов SAPI."""
    try:
        import comtypes.client

        voice = comtypes.client.CreateObject("SAPI.SpVoice")
        tokens = voice.GetVoices()
        return [tokens.Item(i).GetDescription() for i in range(tokens.Count)]
    except Exception:  # noqa: BLE001
        log.exception("не удалось получить список голосов")
        return []


SAFT22kHz16BitMono = 22   # константы SAPI (SpeechLib)
SSFMCreateForWrite = 3


class Speaker:
    """Озвучка. Все вызовы synth() — из одного потока (COM)."""

    def __init__(self) -> None:
        self._voice = None
        self._voice_name = None
        self.tmp = Path(tempfile.gettempdir()) / "voice_assistant_tts.wav"

    def _ensure(self, voice_name: str) -> None:
        import comtypes
        import comtypes.client

        if self._voice is None:
            try:
                comtypes.CoInitialize()
            except OSError:
                pass
            self._voice = comtypes.client.CreateObject("SAPI.SpVoice")
        if voice_name != self._voice_name:
            self._voice_name = voice_name
            tokens = self._voice.GetVoices()
            chosen = None
            descs = [tokens.Item(i).GetDescription() for i in range(tokens.Count)]
            if voice_name and voice_name in descs:
                chosen = descs.index(voice_name)
            else:
                for i, d in enumerate(descs):  # русский голос по умолчанию
                    low = d.lower()
                    if "irina" in low or "pavel" in low or "russian" in low or "ru-ru" in low:
                        chosen = i
                        break
            if chosen is not None:
                self._voice.Voice = tokens.Item(chosen)

    def synth(self, text: str, voice_name: str, rate: int, volume: int) -> tuple[np.ndarray, int]:
        self._ensure(voice_name)
        self._voice.Rate = max(-10, min(10, int(rate)))
        self._voice.Volume = max(0, min(100, int(volume)))
        import comtypes.client

        stream = comtypes.client.CreateObject("SAPI.SpFileStream")
        fmt = comtypes.client.CreateObject("SAPI.SpAudioFormat")
        fmt.Type = SAFT22kHz16BitMono
        stream.Format = fmt
        stream.Open(str(self.tmp), SSFMCreateForWrite)
        try:
            self._voice.AudioOutputStream = stream
            self._voice.Speak(text)
        finally:
            stream.Close()
            self._voice.AudioOutputStream = None
        with wave.open(str(self.tmp), "rb") as w:
            rate_hz = w.getframerate()
            raw = w.readframes(w.getnframes())
        audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return audio, rate_hz


# ==========================================================================
# Распознавание речи
# ==========================================================================

# Фразы, которые Whisper «слышит» в тишине и шуме (знаменитые галлюцинации).
_HALLUCINATIONS = (
    "субтитры", "редактор субтитров", "продолжение следует", "спасибо за просмотр",
    "подписывайтесь", "dimatorzok", "корректор", "ставьте лайк", "до новых встреч",
    "amara.org", "благодарю за внимание",
)


# Подсказка Whisper: названия, которые без неё распознаются криво («его ларант»)
HOTWORDS = ("Ассистент, открой, запусти, закрой, закрывай, выруби, вырубай, отключи, Spotify, Спотифай, Discord, Дискорд, Telegram, Телеграм, "
            "WhatsApp, Ватсап, Steam, Стим, YouTube, ютуб, Chrome, Хром, Edge, Эдж, OBS, Валорант, "
            "Лига Легенд, КС, Counter-Strike, Minecraft, Майнкрафт")


class Recognizer:
    def __init__(self, model_name: str, status: Callable[[str], None]) -> None:
        from faster_whisper import WhisperModel

        status(f"Загружаю модель распознавания «{model_name}» (первый раз скачивается, ~0.5 ГБ)…")
        self.model = WhisperModel(model_name, device="cpu", compute_type="int8")

    def transcribe(self, audio: np.ndarray, language: str | None) -> str:
        segments, _info = self.model.transcribe(
            audio,
            language=language,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
            vad_parameters={"min_silence_duration_ms": 500},
            hotwords=HOTWORDS if language in (None, "ru", "kk") else None,
        )
        parts = []
        for seg in segments:
            if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                continue
            parts.append(seg.text.strip())
        text = " ".join(parts).strip()
        low = text.lower()
        if any(h in low for h in _HALLUCINATIONS) and len(low) < 80:
            log.info("отброшена галлюцинация Whisper: %r", text)
            return ""
        return text


# ==========================================================================
# Фраза вызова
# ==========================================================================

def norm_words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", " ", text.lower().replace("ё", "е")).split()


def _word_match(heard: str, expected: str, threshold: float = 0.8) -> bool:
    return heard == expected or SequenceMatcher(None, heard, expected).ratio() >= threshold


def contains_phrase(words: list[str], phrases: list[list[str]], threshold: float = 0.8) -> bool:
    for ph in phrases:
        n = len(ph)
        for i in range(len(words) - n + 1):
            if all(_word_match(words[i + j], ph[j], threshold) for j in range(n)):
                return True
    return False


def strip_wake(text: str, phrases: list[str]) -> str:
    """Убирает фразу вызова из начала распознанного текста."""
    raw = text.split()
    words = [" ".join(norm_words(w)) for w in raw]
    plist = [norm_words(p) for p in phrases]
    cut = 0
    for ph in plist:
        n = len(ph)
        for i in range(0, min(4, len(words) - n + 1)):
            if all(_word_match(words[i + j], ph[j], 0.7) for j in range(n)):
                cut = max(cut, i + n)
    if cut == 0 and len(words) >= 2:
        # Whisper часто коверкает само обращение: «Привет, Эстент», «Эй, систент»
        for ph in plist:
            if len(ph) >= 2 and _word_match(words[0], ph[0], 0.75) \
                    and SequenceMatcher(None, words[1], ph[-1]).ratio() >= 0.5:
                cut = 2
                break
        else:
            last = plist[-1][-1] if plist and plist[-1] else ""
            if last and SequenceMatcher(None, words[0], last).ratio() >= 0.6:
                cut = 1
    return " ".join(raw[cut:]).strip(" ,.!?-—:;")


def ensure_vosk_model(status: Callable[[str], None]) -> Path:
    target = MODELS_DIR / VOSK_MODEL_NAME
    if target.exists():
        return target
    import urllib.request
    import zipfile

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    part = MODELS_DIR / f"{VOSK_MODEL_NAME}.zip.part"
    status("Скачиваю модель фразы вызова (Vosk, ~45 МБ, один раз)…")
    try:
        with urllib.request.urlopen(VOSK_MODEL_URL, timeout=60) as resp, open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            last = -1
            while chunk := resp.read(1 << 16):
                out.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    if pct // 10 != last:
                        last = pct // 10
                        status(f"Скачиваю модель фразы вызова… {pct}%")
        with zipfile.ZipFile(part) as zf:
            zf.extractall(MODELS_DIR)
    finally:
        part.unlink(missing_ok=True)
    return target


class WakeDetector:
    def __init__(self, status: Callable[[str], None]) -> None:
        from vosk import Model, SetLogLevel

        SetLogLevel(-1)
        path = ensure_vosk_model(status)
        status("Готовлю распознавание фразы вызова…")
        self.model = Model(str(path))
        self.rec = None
        self.phrases: list[list[str]] = []

    def reset(self, phrases: list[str]) -> None:
        from vosk import KaldiRecognizer

        self.phrases = [norm_words(p) for p in phrases if norm_words(p)]
        self.rec = KaldiRecognizer(self.model, SAMPLE_RATE)

    def feed(self, block: np.ndarray, triggers: bool = False) -> str:
        """→ "wake" (фраза вызова), "trigger" (фраза начинается с «открой/запусти/закрой…») или ""."""
        pcm = (np.clip(block, -1, 1) * 32767).astype(np.int16).tobytes()
        if self.rec.AcceptWaveform(pcm):
            text = json.loads(self.rec.Result()).get("text", "")
        else:
            text = json.loads(self.rec.PartialResult()).get("partial", "")
        if not text:
            return ""
        words = norm_words(text)
        if self.phrases and contains_phrase(words, self.phrases):
            return "wake"
        if triggers and words:
            from fuzzy_names import looks_like_command  # noqa: PLC0415

            if looks_like_command(" ".join(words[:3])):
                return "trigger"
        return ""


# ==========================================================================
# OpenCode
# ==========================================================================

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def find_opencode() -> str | None:
    cands: list[Path] = []
    if os.environ.get("LOCALAPPDATA"):
        cands.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "opencode" / "opencode.exe")
    for name in ("opencode.exe", "opencode.cmd", "opencode"):
        found = shutil.which(name)
        if found:
            cands.append(Path(found))
    for c in cands:
        if c.exists():
            return str(c)
    return None


class OpenCodeClient:
    def __init__(self) -> None:
        self.bin = find_opencode()
        self.session = self._load_session()
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        self._archived: bool | None = None
        self.picker = ModelPicker()
        self._models: list[str] = []
        self._models_time = 0.0
        self.current_model: str | None = None
        self.on_model: Callable[[str], None] = lambda m: None
        self.on_info: Callable[[str], None] = lambda t: None

    def _supports_archived(self) -> bool:
        """OpenCode V2 умеет --archived (сессия не засоряет список), V1 — нет."""
        if self._archived is None:
            try:
                out = subprocess.run(
                    self._wrap([self.bin, "run", "--help"]), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30, creationflags=CREATE_NO_WINDOW,
                )
                self._archived = "--archived" in (out.stdout or "") + (out.stderr or "")
            except Exception:  # noqa: BLE001
                self._archived = False
        return self._archived

    @staticmethod
    def _load_session() -> str | None:
        try:
            return SESSION_FILE.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def _save_session(self) -> None:
        try:
            if self.session:
                SESSION_FILE.write_text(self.session, encoding="utf-8")
            else:
                SESSION_FILE.unlink(missing_ok=True)
        except OSError:
            pass

    def new_session(self) -> None:
        self.session = None
        self._save_session()

    def cancel(self) -> None:
        self._cancelled = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def list_models(self) -> list[str]:
        if not self.bin:
            return []
        try:
            out = subprocess.run(
                self._wrap([self.bin, "models"]), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60, creationflags=CREATE_NO_WINDOW,
            ).stdout
        except Exception:  # noqa: BLE001
            return []
        return sorted({ln.strip() for ln in _ANSI.sub("", out).splitlines() if re.fullmatch(r"[\w.-]+/\S+", ln.strip())})

    @staticmethod
    def _wrap(cmd: list[str]) -> list[str]:
        return ["cmd", "/c"] + cmd if cmd[0].lower().endswith((".cmd", ".bat")) else cmd

    # ------------------------------------------------------------------
    # Запрос с автоматическим выбором модели
    # ------------------------------------------------------------------
    def ask(self, text: str, agent: str, model: str, timeout: float,
            allow_paid: bool = False) -> tuple[str | None, str | None]:
        """model: конкретная модель или "" / "auto" — выбрать самому и менять при лимитах."""
        if not self.bin:
            self.bin = find_opencode()
            if not self.bin:
                return None, "Не найден OpenCode. Переустановите программу."
        self._cancelled = False
        if model and model != AUTO_MODEL:
            answer, error, _meta = self._ask_session(text, agent, model, timeout)
            return answer, error

        order = self.picker.order(self.list_models_cached(), allow_paid)
        if not order:  # список моделей не получили — пусть решает агент
            answer, error, _meta = self._ask_session(text, agent, "", timeout)
            return answer, error
        limited = 0
        down = 0
        retries: list[float] = []
        last_error = None
        for m in order:
            if self.picker.blocked(m):
                continue
            self.current_model = m
            self.on_model(m)
            answer, error, meta = self._ask_session(text, agent, m, timeout)
            if self._cancelled:
                return None, "Запрос отменён."
            kind = meta.get("kind")
            if kind == "limit":
                self.picker.block(m, meta.get("retry_ms"))
                limited += 1
                last_error = error
                if isinstance(meta.get("retry_ms"), (int, float)) and meta["retry_ms"] > 0:
                    retries.append(meta["retry_ms"])
                if limited >= MAX_LIMIT_SWITCHES:
                    # три модели подряд в лимите — лимит общий на аккаунт: остальные бесплатные не дёргаем
                    if retries:
                        for x in order:
                            if is_free_model(x) and not self.picker.blocked(x):
                                self.picker.block(x, min(retries))
                    break
                nxt = next((x for x in order if not self.picker.blocked(x)), None)
                if nxt:
                    self.on_info(f"У модели {short_model(m)} кончился лимит — переключаюсь на {short_model(nxt)}.")
                continue
            if kind == "model":
                self.picker.block(m, 24 * 3600 * 1000)
                last_error = error
                continue
            if kind == "down":   # модель лежит — не мучить её 30 минут, взять следующую
                self.picker.block(m, 30 * 60 * 1000)
                last_error = error
                down += 1
                if down >= MAX_LIMIT_SWITCHES:
                    break
                continue
            if not error:
                self.picker.ok(m)
            return answer, error
        wait = min(retries) / 1000 if retries else self.picker.soonest(order)
        if wait is not None:
            mins = max(1, round(wait / 60))
            until = time.strftime("%H:%M", time.localtime(time.time() + wait))
            hint = "" if allow_paid else " Можно включить свои платные модели: Настройки → «ИИ и команды»."
            return None, (f"ИИ сейчас недоступен: бесплатный лимит OpenCode кончился. Освободится примерно "
                          f"через {mins} мин, около {until}. Команды компьютера работают.{hint}")
        return None, last_error or "Нет доступных моделей."

    def list_models_cached(self) -> list[str]:
        if not self._models or time.time() - self._models_time > 6 * 3600:
            models = self.list_models()
            if models:
                self._models, self._models_time = models, time.time()
        return self._models

    def _ask_session(self, text, agent, model, timeout):
        answer, error, sid, meta = self._ask_once(text, agent, model, timeout, self.session)
        if self._cancelled:
            return None, "Запрос отменён.", {}
        if self.session and error and not answer and meta.get("kind") == "other" \
                and re.search(r"(?i)session|not ?found", error):
            log.info("сессия %s не найдена, начинаю новую", self.session)
            answer, error, sid, meta = self._ask_once(text, agent, model, timeout, None)
        if sid:
            self.session = sid
            self._save_session()
        return answer, error, meta

    def _ask_once(self, text, agent, model, timeout, session):
        cmd = [self.bin, "run", "--format", "json", "--agent", agent]
        if session:
            cmd += ["--session", session]
        elif self._supports_archived():
            cmd.append("--archived")
        if model:
            cmd += ["--model", model]
        cmd.append(text)
        log.info("opencode: session=%s model=%s", session, model or "-")
        try:
            self._proc = subprocess.Popen(
                self._wrap(cmd), cwd=str(APP_DIR), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW,
            )
        except FileNotFoundError:
            return None, "Не найден исполняемый файл OpenCode.", None, {"kind": "other"}
        try:
            stdout, stderr = self._proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.communicate()
            return None, f"Модель не ответила за {int(timeout)} секунд.", None, {"kind": "timeout"}
        rc = self._proc.returncode
        self._proc = None
        if self._cancelled:
            return None, "Запрос отменён.", None, {"kind": "cancel"}
        answer, error, sid, meta = parse_opencode_output(stdout, stderr, rc)
        if error:
            log.info("opencode error (%s): %s", meta.get("kind"), error)
        return answer, error, sid, meta


# ==========================================================================
# Выбор модели
# ==========================================================================

AUTO_MODEL = "auto"
MAX_LIMIT_SWITCHES = 3      # подряд упёрлись в лимит 3 модели → лимит, видимо, общий на аккаунт
LIMITS_FILE = APP_DIR / "model_limits.json"

# Порядок предпочтения бесплатных моделей (остальные бесплатные — после них)
PREFERRED_FREE = [
    "opencode/deepseek-v4.1-flash-free",
    "opencode/big-pickle",
    "opencode/mimo-v2.6-flash-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/hy4-flash-free",
    "opencode/nemotron-3.5-lightning-free",
]
KNOWN_FREE = {"opencode/big-pickle"}


def is_free_model(m: str) -> bool:
    return m.startswith("opencode/") and ("free" in m.lower() or m in KNOWN_FREE)


def short_model(m: str) -> str:
    name = m.split("/", 1)[-1]
    return re.sub(r"-free$", "", name)


class ModelPicker:
    """Помнит, у каких моделей кончился лимит и до какого времени (между запусками)."""

    def __init__(self) -> None:
        self.until: dict[str, float] = {}
        self.last_ok: str | None = None
        try:
            data = json.loads(LIMITS_FILE.read_text(encoding="utf-8"))
            self.until = {k: float(v) for k, v in data.get("until", {}).items()}
            self.last_ok = data.get("last_ok")
        except Exception:  # noqa: BLE001
            pass

    def _save(self) -> None:
        now = time.time()
        self.until = {k: v for k, v in self.until.items() if v > now}
        try:
            LIMITS_FILE.write_text(json.dumps({"until": self.until, "last_ok": self.last_ok}, indent=1),
                                   encoding="utf-8")
        except OSError:
            pass

    def order(self, models: list[str], allow_paid: bool) -> list[str]:
        free = [m for m in models if is_free_model(m)]
        ranked = [m for m in PREFERRED_FREE if m in free] + sorted(m for m in free if m not in PREFERRED_FREE)
        if self.last_ok in ranked:  # модель, которая отвечала последней, — первой
            ranked.remove(self.last_ok)
            ranked.insert(0, self.last_ok)
        if allow_paid:
            ranked += [m for m in models if m not in ranked]
        return ranked

    def blocked(self, m: str) -> bool:
        return self.until.get(m, 0) > time.time()

    def block(self, m: str, retry_ms) -> None:
        secs = retry_ms / 1000 if isinstance(retry_ms, (int, float)) and retry_ms > 0 else 3600
        self.until[m] = time.time() + secs
        if self.last_ok == m:
            self.last_ok = None
        self._save()

    def ok(self, m: str) -> None:
        self.until.pop(m, None)
        self.last_ok = m
        self._save()

    def soonest(self, models: list[str]) -> float | None:
        now = time.time()
        waits = [self.until[m] - now for m in models if self.until.get(m, 0) > now]
        return min(waits) if waits else None

    def status(self, models: list[str]) -> list[tuple[str, int]]:
        """[(модель, минут до освобождения или 0)] — для настроек."""
        now = time.time()
        return [(m, max(0, round((self.until.get(m, 0) - now) / 60))) for m in models]


def parse_opencode_output(stdout: str | None, stderr: str | None, rc: int | None):
    """→ (ответ, ошибка, id_сессии, meta) — meta["kind"]: limit | auth | model | context | other."""
    parts: list[str] = []
    tools = 0
    error = None
    meta: dict = {}
    sid = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        sid = sid or ev.get("sessionID") or part.get("sessionID")
        etype = ev.get("type")
        if etype == "text" and isinstance(part.get("text"), str) and part["text"].strip():
            parts.append(part["text"].strip())
        elif etype == "tool_use":
            tools += 1
        elif etype == "error":
            error, meta = format_opencode_error(ev.get("error") or {})
    if error:
        return None, error, sid, meta
    if parts:
        return "\n\n".join(parts), None, sid, {}
    tail = [ln for ln in _ANSI.sub("", stderr or "").strip().splitlines() if ln.strip()]
    if tail:
        msg = tail[-1][:300]
        low = msg.lower()
        if re.search(r"model.*(not found|unknown|not available|does not exist)|unknown model|provider.*not found", low):
            return None, f"OpenCode: {msg}", sid, {"kind": "model"}
        if "free usage limit" in low or "rate limit" in low or "429" in low:
            return None, "Бесплатный лимит модели исчерпан.", sid, {"kind": "limit"}
        return None, f"OpenCode: {msg}", sid, {"kind": "other"}
    if rc not in (0, None):
        return None, f"OpenCode завершился с кодом {rc}.", sid, {"kind": "other"}
    if tools:
        return None, "Модель выполнила действие, но ничего не ответила.", sid, {"kind": "other"}
    return None, "Пустой ответ от модели.", sid, {"kind": "other"}


def format_opencode_error(err: dict) -> tuple[str, dict]:
    data = err.get("data") if isinstance(err.get("data"), dict) else {}
    message = str(err.get("message") or data.get("message") or err.get("name") or "неизвестная ошибка")
    kind = str(err.get("type") or data.get("type") or err.get("name") or "")
    retry = err.get("retryAfterMs") or data.get("retryAfterMs")
    status = err.get("status") or data.get("statusCode")
    low = message.lower()
    if "free-limit" in kind or "FreeUsageLimit" in message or "free usage limit" in low or status == 429:
        wait = f" Подождите примерно {max(1, round(retry / 60000))} мин." if isinstance(retry, (int, float)) and retry > 0 else ""
        return ("Бесплатный лимит модели исчерпан." + wait + " Или выберите другую модель в настройках.",
                {"kind": "limit", "retry_ms": retry})
    if "context length" in low:
        return "Диалог стал слишком длинным. Нажмите «Новый диалог».", {"kind": "context"}
    if status == 401 or any(k in low for k in ("not authenticated", "unauthorized", "no credentials", "not logged in")):
        return "OpenCode не авторизован. Нажмите «Войти в OpenCode» в настройках.", {"kind": "auth"}
    if re.search(r"model.*(not found|unknown|not available|does not exist)|unknown model", low) or "ModelNotFound" in kind:
        return f"Модель недоступна: {message}", {"kind": "model"}
    # временно лежит у провайдера: «Model is unavailable», «Upstream request failed», 5xx, перегрузка
    if re.search(r"unavailable|upstream|overloaded|temporarily|bad gateway|timed? ?out|try again", low) \
            or status in (500, 502, 503, 504, 529):
        return f"Модель временно не работает: {message}", {"kind": "down"}
    return f"Ошибка модели: {message}", {"kind": "other"}


# ==========================================================================
# Ассистент (конечный автомат)
# ==========================================================================

@dataclass
class Event:
    kind: str           # status | user | ai | info | error | state | ready
    text: str = ""
    extra: dict = field(default_factory=dict)


class Assistant:
    """Работает в своём потоке. Интерфейс общается с ним через методы и колбэк on_event."""

    def __init__(self, settings: Settings, on_event: Callable[[Event], None]) -> None:
        self.settings = settings
        self.emit = on_event
        self.mic: MicStream | None = None
        self.speaker = Speaker()
        self.recognizer: Recognizer | None = None
        self.wake: WakeDetector | None = None
        self.ai = OpenCodeClient()
        self.ai.on_model = lambda m: self.emit(Event("model", m))
        self.ai.on_info = lambda t: self.emit(Event("info", t))
        self.commands = None  # создаётся в потоке (pc_commands.Commands)
        self._loaded_whisper = ""
        self._todo: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._running = threading.Event()
        self._cancel = threading.Event()
        self._finish = threading.Event()
        self.state = "loading"
        self.noise = 0.005
        self.last_answer = ""

    # ---- управление из интерфейса ----
    def start(self) -> None:
        self._running.set()
        self._thread = threading.Thread(target=self._run, name="assistant", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._running.clear()
        self.cancel()
        if self.mic:
            self.mic.stop()

    def listen_now(self) -> None:
        self._todo.put(("listen", ""))

    def send_text(self, text: str) -> None:
        self._todo.put(("text", text))

    def say(self, text: str) -> None:
        self._todo.put(("say", text))

    def apply_settings(self) -> None:
        """Перечитать настройки (устройства, модели)."""
        self._todo.put(("reload", ""))

    def set_ai_enabled(self, on: bool) -> None:
        """Режим: True — «Команды и ИИ», False — «Только команды»."""
        self.settings.ai_enabled = bool(on)
        self.settings.save()
        self.emit(Event("mode", "", {"ai": bool(on)}))

    def notify(self, text: str) -> None:
        """Напоминание/таймер: показать в чате и сказать вслух (из любого потока)."""
        self.emit(Event("ai", text, {"local": True, "alert": True}))
        self.last_answer = text
        self._todo.put(("say", text))

    def finish_recording(self) -> None:
        """Закончить фразу сейчас, не дожидаясь паузы."""
        self._finish.set()

    def cancel(self) -> None:
        """Остановить запись / ожидание ответа / речь."""
        self._cancel.set()
        stop_audio()
        self.ai.cancel()

    def mic_level(self) -> float:
        return self.mic.level if self.mic else 0.0

    # ---- внутреннее ----
    def _set_state(self, state: str, status: str) -> None:
        self.state = state
        self.emit(Event("state", status, {"state": state}))

    def _status(self, text: str) -> None:
        self.emit(Event("status", text))

    def _beep(self, freq: float) -> None:
        if self.settings.beeps:
            try:
                play_audio(make_beep(freq), 22050, resolve_device(self.settings.output_device, "output"))
            except Exception:  # noqa: BLE001
                pass

    def _open_mic(self) -> None:
        if self.mic:
            self.mic.stop()
        dev = resolve_device(self.settings.input_device, "input")
        self.mic = MicStream(dev)
        self.mic.start()
        # калибровка фона
        self._set_state("loading", "Калибрую микрофон — помолчите секунду…")
        levels = []
        end = time.time() + 1.0
        while time.time() < end:
            try:
                b = self.mic.queue.get(timeout=0.5)
                levels.append(float(np.sqrt(np.mean(np.square(b)))))
            except queue.Empty:
                break
        self.noise = float(np.median(levels)) if levels else 0.005
        log.info("микрофон %s, фон %.4f", self.settings.input_device, self.noise)

    def _threshold(self) -> float:
        return max(0.008, self.noise * max(1.5, self.settings.sensitivity))

    def _load(self) -> bool:
        s = self.settings
        try:
            if self.recognizer is None or self._loaded_whisper != s.whisper_model:
                self._set_state("loading", "Загрузка модели распознавания…")
                self.recognizer = Recognizer(s.whisper_model, self._status)
                self._loaded_whisper = s.whisper_model
        except Exception as exc:  # noqa: BLE001
            log.exception("whisper")
            self.emit(Event("error", f"Не удалось загрузить Whisper «{s.whisper_model}»: {exc}"))
            return False
        if (s.wake_enabled or s.trigger_words) and self.wake is None:
            try:
                self.wake = WakeDetector(self._status)
            except Exception as exc:  # noqa: BLE001
                log.exception("vosk")
                self.emit(Event("error", f"Фраза вызова недоступна ({exc}). Работаю по кнопке."))
                s.wake_enabled = False
        try:
            self._open_mic()
        except Exception as exc:  # noqa: BLE001
            log.exception("mic")
            self.emit(Event("error", f"Не удалось открыть микрофон «{s.input_device}»: {exc}. "
                                     "Выберите другой в настройках."))
            return False
        if self.commands is None:
            from pc_commands import Commands  # noqa: PLC0415

            self.commands = Commands()
            self.commands.status = self._status
            self.commands.finder.ensure_index()   # индекс программ на дисках — в фоне
        if not self.ai.bin:
            self.emit(Event("error", "Не найден OpenCode — вопросы ИИ работать не будут (команды ПК работают)."))
        return True

    def _idle_status(self) -> None:
        if self.settings.wake_enabled and self.wake:
            ph = self.settings.phrases()[0]
            self._set_state("wait", f"Жду «{ph.capitalize()}» — или нажмите «Говорить»")
        else:
            self._set_state("wait", "Нажмите «Говорить» (или пробел)")

    def _run(self) -> None:
        try:
            self._main_loop()
        except Exception as exc:  # noqa: BLE001
            log.exception("assistant crashed")
            self.emit(Event("error", f"Внутренняя ошибка: {exc}. Подробности в app.log"))
            self._set_state("error", "Ошибка — перезапустите программу")

    def _main_loop(self) -> None:
        ok = self._load()
        self.emit(Event("ready", "", {"ok": ok}))
        while self._running.is_set() and not ok:
            cmd, _ = self._todo.get()
            if cmd == "reload":
                ok = self._load()
                self.emit(Event("ready", "", {"ok": ok}))
            elif cmd == "text":
                pass
        if self.wake:
            self.wake.reset(self.settings.phrases())
        self._idle_status()
        preroll: deque[np.ndarray] = deque(maxlen=12)  # 1.2 с до срабатывания

        while self._running.is_set():
            # задачи из интерфейса
            try:
                cmd, arg = self._todo.get_nowait()
            except queue.Empty:
                cmd, arg = "", ""
            if cmd == "reload":
                self._load()
                if self.wake:
                    self.wake.reset(self.settings.phrases())
                self._idle_status()
                continue
            if cmd == "text" and arg.strip():
                self._handle_text(arg.strip(), typed=True)
                self._after_turn()
                continue
            if cmd == "say":
                self._beep(988)
                self._speak(arg)
                self._after_turn()
                continue
            if cmd == "listen":
                self._cancel.clear()
                self._beep(880)
                self._capture_and_handle(prefix=[], from_wake=False)
                self._after_turn()
                preroll.clear()
                continue

            try:
                block = self.mic.queue.get(timeout=0.1)
            except queue.Empty:
                continue
            preroll.append(block)
            if not self.wake or not (self.settings.wake_enabled or self.settings.trigger_words):
                continue
            hit = self.wake.feed(block, triggers=self.settings.trigger_words)
            if hit == "wake" and not self.settings.wake_enabled:
                hit = ""
            if hit == "wake":
                log.info("фраза вызова услышана")
                self._cancel.clear()
                self._beep(880)
                self._capture_and_handle(prefix=list(preroll), from_wake=True)
                self._after_turn()
                preroll.clear()
            elif hit == "trigger":
                log.info("слово-триггер услышано")
                self._cancel.clear()
                self._capture_and_handle(prefix=list(preroll), from_wake=True, trigger=True)
                self._after_turn()
                preroll.clear()

    def _after_turn(self) -> None:
        if self.mic:
            self.mic.drain()
        if self.wake:
            self.wake.reset(self.settings.phrases())
        self._cancel.clear()
        self._idle_status()

    def _record(self, prefix: list[np.ndarray], from_wake: bool) -> np.ndarray | None:
        """Пишет фразу до паузы. prefix — звук до срабатывания фразы вызова."""
        self._set_state("listen", "Слушаю…")
        chunks = list(prefix)
        thr = self._threshold()
        heard = False
        last_voice = time.time()
        started = time.time()
        # если сработала фраза вызова, человек скорее всего ещё договаривает её
        if from_wake:
            heard, last_voice = True, time.time()
        silence = self.settings.silence_sec
        self._finish.clear()
        while True:
            if self._cancel.is_set():
                return None
            if self._finish.is_set():
                self._finish.clear()
                if not self.mic.queue.empty():
                    chunks.append(self.mic.queue.get_nowait())
                break
            try:
                block = self.mic.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            chunks.append(block)
            now = time.time()
            rms = float(np.sqrt(np.mean(np.square(block))))
            if rms >= thr:
                heard, last_voice = True, now
            if heard and now - last_voice >= silence:
                break
            if not heard and now - started >= 8:
                break
            if now - started >= 60:
                break
        self._beep(620)
        return np.concatenate(chunks) if chunks else np.zeros(0, np.float32)

    def _capture_and_handle(self, prefix: list[np.ndarray], from_wake: bool, trigger: bool = False) -> None:
        audio = self._record(prefix, from_wake)
        if audio is None or audio.size < SAMPLE_RATE * 0.35:
            return
        self._set_state("think", "Распознаю речь…")
        lang = None if self.settings.language == "auto" else self.settings.language
        text = self.recognizer.transcribe(audio, lang)
        if trigger:
            from fuzzy_names import looks_like_command  # noqa: PLC0415

            text = strip_wake(text, self.settings.phrases()) or text
            words = " ".join(norm_words(text))
            if not text or not looks_like_command(words):
                log.info("триггер: не команда, пропускаю: %s", text)
                return
            self._handle_text(text, typed=False, trigger=True)
            return
        if from_wake:
            rest = strip_wake(text, self.settings.phrases())
            if not rest:
                # сказали только «Привет, ассистент» — ждём сам вопрос
                self._cancel.clear()
                self.mic.drain()
                self._beep(880)
                audio = self._record([], False)
                if audio is None or audio.size < SAMPLE_RATE * 0.35:
                    return
                self._set_state("think", "Распознаю речь…")
                rest = self.recognizer.transcribe(audio, lang)
            text = rest
        if not text:
            self.emit(Event("info", "Не расслышал, попробуйте ещё раз."))
            return
        self._handle_text(text, typed=False)

    def _handle_text(self, text: str, typed: bool, trigger: bool = False) -> None:
        log.info("%s: %s", "написано" if typed else ("триггер" if trigger else "распознано"), text)
        s = self.settings
        if trigger:
            # без фразы вызова: только команда; не узнали — молчим (это могла быть обычная речь)
            if not s.pc_commands or self.commands is None:
                return
            try:
                result = self.commands.handle(text, self, trigger=True)
            except Exception:  # noqa: BLE001
                log.exception("команда по триггеру")
                return
            log.info("триггер → %s", result)
            if result is None:
                return
            self.emit(Event("user", text, {"typed": False}))
            if result:
                self.emit(Event("ai", result, {"local": True}))
                self.last_answer = result
                self._speak(result)
            return
        self.emit(Event("user", text, {"typed": typed}))
        if s.pc_commands and self.commands is not None:
            self._set_state("think", "Выполняю…")
            try:
                result = self.commands.handle(text, self)
            except Exception as exc:  # noqa: BLE001
                log.exception("команда")
                result = f"Не получилось выполнить команду: {exc}"
            if result is not None:
                log.info("команда → %s", result or "(молча)")
                if result:
                    self.emit(Event("ai", result, {"local": True}))
                    self.last_answer = result
                    self._speak(result)
                # команда переспросила («какую открыть?») — сразу слушаем ответ
                if self.commands.pending and not typed and not self._cancel.is_set():
                    self.mic.drain()
                    self._beep(880)
                    self._capture_and_handle(prefix=[], from_wake=False)
                return
        if not s.ai_enabled:
            self.emit(Event("info", "Это не команда. Сейчас режим «Только команды» — ИИ не отвечает. "
                                    "Переключить: «включи ИИ» или кнопка вверху."))
            self._beep(330)
            return
        self._set_state("think", "Думаю…")
        answer, error = self.ai.ask(text, s.agent, s.ai_model.strip() or AUTO_MODEL, s.ai_timeout,
                                    allow_paid=s.ai_allow_paid)
        if self._cancel.is_set():
            self.emit(Event("info", "Отменено."))
            return
        if error:
            self.emit(Event("error", error))
            self._speak(error)
            return
        self.emit(Event("ai", answer or ""))
        self.last_answer = answer or ""
        self._speak(answer or "")

    def _speak(self, text: str) -> None:
        s = self.settings
        if not s.tts_enabled:
            return
        spoken = clean_for_speech(text)
        if not spoken:
            return
        self._set_state("speak", "Говорю… (Стоп — прервать)")
        out = resolve_device(s.output_device, "output")
        for chunk in split_for_speech(spoken):
            if self._cancel.is_set():
                break
            try:
                audio, rate = self.speaker.synth(chunk, s.tts_voice, s.tts_rate, s.tts_volume)
            except Exception as exc:  # noqa: BLE001
                log.exception("tts")
                self.emit(Event("error", f"Ошибка озвучки: {exc}"))
                return
            if not play_audio(audio, rate, out):
                break
