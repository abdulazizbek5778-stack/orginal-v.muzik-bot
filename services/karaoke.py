"""
Karaoke servisi: istalgan qo'shiqdan vokalni kamaytirib / ajratib,
kuylash uchun instrumental (minus) trek yaratadi.
- Agar Demucs (AI) o'rnatilgan bo'lsa — AI stem ajratishdan foydalanadi.
- Aks holda — ffmpeg studiya filtri (bass saqlangan holda markaziy vokalni olib tashlash)
  orqali 2-4 soniyada sifatli karaoke yaratadi.
"""
import asyncio
import logging
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .media_utils import find_ffmpeg

logger = logging.getLogger(__name__)

# Demucs mavjudligini tekshirish
try:
    import demucs.separate  # noqa: F401
    DEMUCS_AVAILABLE = True
except ImportError:
    DEMUCS_AVAILABLE = False

KARAOKE_AVAILABLE = bool(DEMUCS_AVAILABLE or find_ffmpeg())


class KaraokeError(Exception):
    """Karaoke yaratishda xatolik."""


def _is_stereo(audio_path: Path, ffmpeg_path: str) -> bool:
    """Fayl stereo (2 kanalli) ekanini tekshiradi."""
    try:
        proc = subprocess.run(
            [ffmpeg_path, "-i", str(audio_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        stderr = proc.stderr or ""
        return bool(re.search(r"\bAudio:.*\b(?:stereo|2 channels|5\.1)\b", stderr, re.I))
    except Exception:
        return True


def _run_demucs_sync(audio_path: Path, out_dir: str) -> tuple[Path, Path]:
    """Demucs AI orqali vokal va instrumental ga ajratadi."""
    cmd = [
        sys.executable, "-m", "demucs",
        "--two-stems", "vocals",
        "-n", "htdemucs",
        "-o", out_dir,
        "--mp3",
        "--mp3-bitrate", "192",
        str(audio_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise KaraokeError(f"Demucs xatosi: {result.stderr[:300]}")

    stem_name = audio_path.stem
    stems_dir = Path(out_dir) / "htdemucs" / stem_name
    instrumental = stems_dir / "no_vocals.mp3"
    vocals = stems_dir / "vocals.mp3"

    if not instrumental.exists():
        candidates = list(Path(out_dir).rglob("no_vocals.*"))
        vocal_cands = list(Path(out_dir).rglob("vocals.*"))
        if not candidates:
            raise KaraokeError("Instrumental fayl yaratilmadi.")
        instrumental = candidates[0]
        vocals = vocal_cands[0] if vocal_cands else instrumental

    return instrumental, vocals


def _run_ffmpeg_karaoke_sync(audio_path: Path, out_dir: str) -> tuple[Path, Path | None]:
    """
    Tezkor ffmpeg karaoke yaratuvchi:
    - Stereo treklarda past chastotalarni (<170 Hz — bas va zarblar) saqlab qoladi,
      yuqori chastotalarda esa markaziy vokalni (L-R) olib tashlaydi.
    - Mono treklarda vokal diapazonini (350–3200 Hz) yumshoq pasaytiradi.
    """
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise KaraokeError("Karaoke yaratish uchun ffmpeg topilmadi.")

    out_path = Path(out_dir) / f"{audio_path.stem}_karaoke.mp3"
    stereo = _is_stereo(audio_path, ffmpeg)

    if stereo:
        flt = (
            "[0:a]asplit=2[low][high];"
            "[low]lowpass=f=170,volume=0.9[bass];"
            "[high]highpass=f=170,stereotools=mlev=0.02:slev=1.0,"
            "equalizer=f=2200:t=q:w=1.5:g=-3[side];"
            "[bass][side]amix=inputs=2:duration=first:weights=1 1.15,"
            "acompressor=threshold=-18dB:ratio=2.5,alimiter=limit=0.95[out]"
        )
        cmd = [
            ffmpeg, "-y",
            "-i", str(audio_path),
            "-vn",
            "-filter_complex", flt,
            "-map", "[out]",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(out_path),
        ]
    else:
        flt = (
            "equalizer=f=1000:t=q:w=1.0:g=-10,"
            "equalizer=f=2400:t=q:w=1.2:g=-10,"
            "acompressor=threshold=-18dB:ratio=2.5,alimiter=limit=0.95"
        )
        cmd = [
            ffmpeg, "-y",
            "-i", str(audio_path),
            "-vn",
            "-af", flt,
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(out_path),
        ]

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if res.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        raise KaraokeError(f"FFmpeg karaoke xatosi: {(res.stderr or '')[-250:]}")

    return out_path, None


async def make_karaoke(audio_path: Path) -> tuple[Path, Path | None, str]:
    """
    Async karaoke yaratish funksiyasi.
    Qaytaradi: (instrumental_yoli, vocals_yoli_yoki_None, temp_papka)
    """
    if not KARAOKE_AVAILABLE:
        raise KaraokeError("Karaoke yaratish uchun ffmpeg yoki demucs mavjud emas.")

    temp_dir = tempfile.mkdtemp(prefix="vmuzik_karaoke_")
    try:
        if DEMUCS_AVAILABLE:
            try:
                instrumental, vocals = await asyncio.to_thread(
                    _run_demucs_sync, audio_path, temp_dir
                )
                return instrumental, vocals, temp_dir
            except Exception as exc:
                logger.warning("Demucs ishlamadi (%s), ffmpeg ga o'tilmoqda...", exc)

        instrumental, vocals = await asyncio.to_thread(
            _run_ffmpeg_karaoke_sync, audio_path, temp_dir
        )
        return instrumental, vocals, temp_dir
    except KaraokeError:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise KaraokeError(str(exc)) from exc
