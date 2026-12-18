"""
Media fayllar (audio va video) bilan ishlash uchun yordamchi funksiyalar:
- ffmpeg ni topish (tizim yoki imageio-ffmpeg orqali)
- 500 MB gacha bo'lgan fayllarni Telegram 50 MB limitiga moslab siqish yoki qismlarga bo'lish
"""
import logging
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

# Telegram Bot API bitta xabarda maksimal yuklash limiti (50 MB; xavfsiz chegara 47 MB)
TELEGRAM_SAFE_UPLOAD_BYTES = 47 * 1024 * 1024
# Bot qabul qiladigan maksimal fayl hajmi (10 000 MB = 10 GB)
MAX_DOWNLOAD_BYTES = 10000 * 1024 * 1024

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def find_ffmpeg() -> str | None:
    """Tizimda yoki imageio-ffmpeg ichida ffmpeg mavjud bo'lsa yo'lini qaytaradi."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ):
        if Path(candidate).is_file():
            return candidate
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:
        pass
    return None


def max_upload_bytes() -> int:
    """Agar lokal Telegram Bot API server sozlangan bo'lsa 500 MB, aks holda 47 MB."""
    if os.getenv("TELEGRAM_API_URL", "").strip():
        return MAX_DOWNLOAD_BYTES
    return TELEGRAM_SAFE_UPLOAD_BYTES


def probe_duration_seconds(file_path: Path, ffmpeg_path: str | None = None) -> float | None:
    """ffmpeg -i orqali fayl davomiyligini (soniyalarda) aniqlaydi."""
    ffmpeg = ffmpeg_path or find_ffmpeg()
    if not ffmpeg:
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-i", str(file_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        m = _DURATION_RE.search(proc.stderr or "")
        if not m:
            return None
        h, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
        total = h * 3600 + mins * 60 + secs
        return total if total > 0 else None
    except Exception:
        return None


def _split_by_time(
    file_path: Path,
    out_dir: Path,
    ffmpeg: str,
    chunk_seconds: int,
    ext: str,
    prefix: str,
) -> list[Path]:
    """Faylni qayta kodlamasdan (-c copy) tezda teng vaqtli qismlarga bo'ladi."""
    pattern = str(out_dir / f"{prefix}_%03d.{ext}")
    cmd = [
        ffmpeg, "-y",
        "-i", str(file_path),
        "-c", "copy",
        "-map", "0",
        "-f", "segment",
        "-segment_time", str(max(5, chunk_seconds)),
        "-reset_timestamps", "1",
    ]
    if ext == "mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(pattern)

    subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=True)
    parts = sorted(out_dir.glob(f"{prefix}_*.{ext}"))
    return [p for p in parts if p.stat().st_size > 0]


def _ensure_parts_under_limit(
    parts: list[Path],
    out_dir: Path,
    ffmpeg: str,
    limit_bytes: int,
    ext: str,
    depth: int = 0,
) -> list[Path]:
    """VBR tufayli biror qism limitdan oshsa, o'sha qismni yana ikkiga bo'ladi."""
    result: list[Path] = []
    for idx, part in enumerate(parts):
        size = part.stat().st_size
        if size <= limit_bytes or depth >= 3:
            result.append(part)
            continue
        dur = probe_duration_seconds(part, ffmpeg) or 60.0
        half_sec = max(5, int(dur / max(2, math.ceil(size / (limit_bytes * 0.85)))))
        sub_parts = _split_by_time(
            part, out_dir, ffmpeg, half_sec, ext, prefix=f"sub{depth}_{idx}"
        )
        if sub_parts:
            result.extend(
                _ensure_parts_under_limit(
                    sub_parts, out_dir, ffmpeg, limit_bytes, ext, depth + 1
                )
            )
        else:
            result.append(part)
    return result


def prepare_media_for_telegram(
    file_path: Path,
    mode: Literal["audio", "video"],
    duration: int | float | None = None,
    limit_bytes: int | None = None,
) -> list[Path]:
    """
    Yuklangan faylni (10 000 MB gacha) Telegramga yuborishga tayyorlaydi:
    - Limitdan kichik bo'lsa o'zini qaytaradi.
    - Katta bo'lsa: avval siqib ko'radi (mos kelsa bitta fayl), bo'lmasa
      sifatni buzmasdan bir nechta ijro etiladigan qismlarga bo'ladi.
    """
    target_limit = limit_bytes or max_upload_bytes()
    size = file_path.stat().st_size
    if size <= target_limit:
        return [file_path]

    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        logger.warning("ffmpeg yo'q, %d baytli faylni bo'lib bo'lmadi.", size)
        return [file_path]

    out_dir = file_path.parent / "tg_parts"
    out_dir.mkdir(exist_ok=True)
    dur = float(duration) if duration and duration > 0 else probe_duration_seconds(file_path, ffmpeg)

    if mode == "audio":
        # 1. Agar audio 47 MB dan katta bo'lsa, avval 96k/64k MP3 qilib siqamiz
        bitrate = "64k" if size > 120 * 1024 * 1024 else "96k"
        compressed = out_dir / "compressed_audio.mp3"
        try:
            subprocess.run(
                [
                    ffmpeg, "-y",
                    "-i", str(file_path),
                    "-vn",
                    "-c:a", "libmp3lame",
                    "-b:a", bitrate,
                    str(compressed),
                ],
                capture_output=True,
                text=True,
                timeout=300,
                check=True,
            )
            if compressed.exists() and 0 < compressed.stat().st_size <= target_limit:
                return [compressed]
            source_for_split = compressed if compressed.exists() else file_path
        except Exception as exc:
            logger.debug("Audio compression failed: %s", exc)
            source_for_split = file_path

        src_size = source_for_split.stat().st_size
        src_dur = probe_duration_seconds(source_for_split, ffmpeg) or dur or 3600.0
        n_parts = max(2, math.ceil(src_size / (42 * 1024 * 1024)))
        chunk_sec = max(30, int(src_dur / n_parts))
        ext = source_for_split.suffix.lstrip(".") or "mp3"
        try:
            parts = _split_by_time(source_for_split, out_dir, ffmpeg, chunk_sec, ext, "apart")
            if parts:
                return _ensure_parts_under_limit(parts, out_dir, ffmpeg, target_limit, ext)
        except Exception as exc:
            logger.warning("Audio splitting failed: %s", exc)
        return [source_for_split]

    # mode == "video"
    # 1. Agar video 140 MB gacha va 10 daqiqadan qisqa bo'lsa — bitta MP4 ga siqib ko'ramiz
    if size <= 140 * 1024 * 1024 and dur and dur <= 600:
        total_kbps = int((43 * 8 * 1024) / dur)
        video_kbps = total_kbps - 96
        if video_kbps >= 350:
            compressed_vid = out_dir / "compressed_video.mp4"
            try:
                subprocess.run(
                    [
                        ffmpeg, "-y",
                        "-i", str(file_path),
                        "-vf", "scale='min(1280,iw)':-2",
                        "-c:v", "libx264",
                        "-preset", "veryfast",
                        "-b:v", f"{video_kbps}k",
                        "-maxrate", f"{int(video_kbps * 1.2)}k",
                        "-bufsize", f"{video_kbps * 2}k",
                        "-c:a", "aac",
                        "-b:a", "96k",
                        "-movflags", "+faststart",
                        str(compressed_vid),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=True,
                )
                if compressed_vid.exists() and 0 < compressed_vid.stat().st_size <= target_limit:
                    return [compressed_vid]
            except Exception as exc:
                logger.debug("Video compression failed, falling back to split: %s", exc)

    # 2. 140–500 MB (yoki uzun) videolarni sifatini buzmasdan tezda qismlarga bo'lamiz
    est_dur = dur or 600.0
    n_parts = max(2, math.ceil(size / (41 * 1024 * 1024)))
    chunk_sec = max(10, int(est_dur / n_parts))
    try:
        parts = _split_by_time(file_path, out_dir, ffmpeg, chunk_sec, "mp4", "vpart")
        if parts:
            return _ensure_parts_under_limit(parts, out_dir, ffmpeg, target_limit, "mp4")
    except Exception as exc:
        logger.warning("Video fast split failed, trying re-encode split: %s", exc)
        # Ba'zan source .webm/.mkv bo'lsa -c copy mp4 ga o'tmaydi — qayta kodlab bo'lamiz
        try:
            pattern = str(out_dir / "vrec_%03d.mp4")
            subprocess.run(
                [
                    ffmpeg, "-y",
                    "-i", str(file_path),
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "26",
                    "-c:a", "aac",
                    "-b:a", "128k",
                    "-f", "segment",
                    "-segment_time", str(chunk_sec),
                    "-reset_timestamps", "1",
                    "-movflags", "+faststart",
                    pattern,
                ],
                capture_output=True,
                text=True,
                timeout=300,
                check=True,
            )
            parts = sorted(out_dir.glob("vrec_*.mp4"))
            if parts:
                return _ensure_parts_under_limit(parts, out_dir, ffmpeg, target_limit, "mp4")
        except Exception as exc2:
            logger.warning("Video re-encode split failed: %s", exc2)

    return [file_path]
