"""
Audio va ovozli xabarlarni (golos) aniqlash servisi:
1. Shazam (shazamio) orqali video, audio yoki ovozli xabardagi musiqani aniqlaydi.
2. Agar foydalanuvchi mikrofonni bosib qo'shiq/ijrochi nomini gapirsa —
   nutqni matnga aylantirib (STT: uz-UZ, ru-RU, en-US) qidiruv so'rovini beradi.
"""
import asyncio
import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from shazamio import Shazam
import speech_recognition as sr

from .media_utils import find_ffmpeg

logger = logging.getLogger(__name__)


@dataclass
class RecognizedSong:
    """Shazam orqali aniqlangan qo'shiq ma'lumotlari."""
    title: str
    artist: str
    shazam_url: str | None = None
    artwork_url: str | None = None


def _extract_sample_sync(src: Path, dst: Path, seconds: int = 22) -> Path:
    """Katta video/audiodan Shazam uchun qisqa toza MP3 parcha ajratadi."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return src
    try:
        subprocess.run(
            [
                ffmpeg, "-y",
                "-i", str(src),
                "-t", str(seconds),
                "-vn",
                "-c:a", "libmp3lame",
                "-b:a", "128k",
                str(dst),
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        if dst.exists() and dst.stat().st_size > 1000:
            return dst
    except Exception as exc:
        logger.debug("Sample extract failed (%s): %s", src, exc)
    return src


async def recognize_song_from_file(file_path: Path) -> RecognizedSong | None:
    """
    Audio yoki video fayldagi musiqani Shazam orqali tezda aniqlaydi.
    Topilmasa None qaytaradi.
    """
    temp_dir = tempfile.mkdtemp(prefix="vmuzik_shazam_")
    shazam = Shazam()
    try:
        sample_path = file_path
        ext = file_path.suffix.lower()
        # OGG/MP3/WAV fayllarni shazamio-core to'g'ridan-to'g'ri o'qiydi; faqat video/katta fayldan 10s namuna olamiz
        if ext in (".mp4", ".mov", ".mkv", ".webm") or file_path.stat().st_size > 6 * 1024 * 1024:
            candidate = Path(temp_dir) / "sample.mp3"
            sample_path = await asyncio.to_thread(_extract_sample_sync, file_path, candidate, 10)

        result = await asyncio.wait_for(shazam.recognize(str(sample_path)), timeout=15)
        track = (result or {}).get("track")
        if not track:
            return None

        title = (track.get("title") or "").strip()
        artist = (track.get("subtitle") or "").strip()
        if not title:
            return None

        images = track.get("images") or {}
        artwork = images.get("coverarthq") or images.get("coverart")
        return RecognizedSong(
            title=title,
            artist=artist or "Unknown",
            shazam_url=track.get("url"),
            artwork_url=artwork,
        )
    except Exception as exc:
        logger.debug("Shazam recognize error: %s", exc)
        return None
    finally:
        try:
            await shazam.close()
        except Exception:
            pass
        shutil.rmtree(temp_dir, ignore_errors=True)


async def get_trending_chart(limit: int = 20) -> list[tuple[str, str]]:
    """
    O'zbekiston va jahondagi eng mashhur Shazam Top xitlarni qaytaradi: [(artist, title), ...].
    """
    shazam = Shazam()
    try:
        for country in ("UZ", "RU"):
            try:
                chart = await asyncio.wait_for(
                    shazam.top_country_tracks(country, limit=limit),
                    timeout=10,
                )
                if chart:
                    return [(c.artist, c.title) for c in chart if c.title and c.artist]
            except Exception:
                continue
        chart = await asyncio.wait_for(shazam.top_world_tracks(limit=limit), timeout=10)
        return [(c.artist, c.title) for c in (chart or []) if c.title and c.artist]
    except Exception as exc:
        logger.debug("Trending chart fetch error: %s", exc)
        return []
    finally:
        try:
            await shazam.close()
        except Exception:
            pass


def _transcribe_sync(voice_path: Path, lang_hint: str) -> str | None:
    """Ovozli xabarni WAV ga aylantirib, nutqni matnga o'giradi."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None

    temp_dir = tempfile.mkdtemp(prefix="vmuzik_stt_")
    try:
        wav_path = Path(temp_dir) / "voice.wav"
        subprocess.run(
            [
                ffmpeg, "-y",
                "-i", str(voice_path),
                "-ar", "16000",
                "-ac", "1",
                "-c:a", "pcm_s16le",
                str(wav_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        if not wav_path.exists() or wav_path.stat().st_size < 1000:
            return None

        recognizer = sr.Recognizer()
        with sr.AudioFile(str(wav_path)) as source:
            audio_data = recognizer.record(source)

        lang_map = {
            "uz": ["uz-UZ", "ru-RU", "en-US"],
            "ru": ["ru-RU", "uz-UZ", "en-US"],
            "en": ["en-US", "uz-UZ", "ru-RU"],
        }
        candidates = lang_map.get(lang_hint, ["uz-UZ", "ru-RU", "en-US"])

        for code in candidates:
            try:
                text = recognizer.recognize_google(audio_data, language=code)
                if text and len(text.strip()) >= 2:
                    return text.strip()
            except sr.UnknownValueError:
                continue
            except sr.RequestError as exc:
                logger.warning("STT tarmoq xatosi (%s): %s", code, exc)
                break
        return None
    except Exception as exc:
        logger.debug("STT error: %s", exc)
        return None
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


async def transcribe_voice_query(voice_path: Path, lang: str = "uz") -> str | None:
    """Ovozli xabardan qo'shiqchi yoki qo'shiq nomini matn ko'rinishida ajratadi."""
    return await asyncio.to_thread(_transcribe_sync, voice_path, lang)
