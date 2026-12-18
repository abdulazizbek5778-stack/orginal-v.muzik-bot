"""
Ijtimoiy tarmoq va video platformalardan audio/video (500 MB gacha) yuklovchi servis.
Qo'llab-quvvatlanadi: Instagram, Telegram, YouTube, TikTok, Twitter/X, Facebook, SoundCloud va boshqalar.
"""
import asyncio
import html as html_lib
import logging
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Literal

import yt_dlp

from .audio_downloader import AudioDownloader
from .media_utils import (
    MAX_DOWNLOAD_BYTES,
    find_ffmpeg,
    prepare_media_for_telegram,
    probe_duration_seconds,
)

logger = logging.getLogger(__name__)

SUPPORTED_DOMAINS = (
    "youtube.com", "youtu.be", "music.youtube.com",
    "instagram.com", "instagr.am",
    "tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "twitter.com", "x.com", "t.co",
    "facebook.com", "fb.com", "fb.watch",
    "t.me", "telegram.me",
    "vk.com", "ok.ru",
    "soundcloud.com",
    "threads.net",
)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_TG_POST_RE = re.compile(
    r"https?://(?:t\.me|telegram\.me)/(?:s/)?(?P<channel>[A-Za-z0-9_]+)/(?P<msg_id>\d+)",
    re.IGNORECASE,
)

_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def normalize_url(url: str) -> str:
    """Havolani tozalaydi va Telegram/Instagram shakllarini standartlashtiradi."""
    cleaned = url.strip().rstrip(".,;!?)'>\"")
    m = _TG_POST_RE.match(cleaned)
    if m:
        return f"https://t.me/{m.group('channel')}/{m.group('msg_id')}"
    cleaned = cleaned.replace("instagram.com/reels/", "instagram.com/reel/")
    return cleaned


def extract_urls(text: str) -> list[str]:
    """Matndan tozalangan URL larni ajratib oladi."""
    return [normalize_url(u) for u in URL_RE.findall(text or "")]


def is_supported_url(url: str) -> bool:
    """URL qo'llab-quvvatlanadigan platformaga tegishli ekanini tekshiradi."""
    url_lower = url.lower()
    return any(domain in url_lower for domain in SUPPORTED_DOMAINS)


class MediaDownloadError(Exception):
    """Yuklab olishda yuzaga keladigan xato."""


def _build_ydl_opts(
    out_dir: str,
    mode: Literal["audio", "video"],
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> dict:
    """yt-dlp sozlamalarini 10 000 MB gacha bo'lgan fayllar uchun tayyorlaydi."""
    out_tmpl = str(Path(out_dir) / "%(id)s.%(ext)s")
    ffmpeg_path = find_ffmpeg()

    common: dict = {
        "outtmpl": out_tmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "retries": 2,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 8,
        "socket_timeout": 20,
        "max_filesize": max_bytes,
        "http_headers": {"User-Agent": _BROWSER_UA},
    }
    cookies_file = Path("cookies.txt")
    if cookies_file.is_file():
        common["cookiefile"] = str(cookies_file)

    if mode == "audio":
        if ffmpeg_path:
            common["ffmpeg_location"] = ffmpeg_path
            common["format"] = (
                f"bestaudio[filesize<{max_bytes}]/"
                f"best[filesize<{max_bytes}]/bestaudio/best"
            )
            common["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
        else:
            common["format"] = (
                f"bestaudio[ext=m4a][filesize<{max_bytes}]/"
                f"bestaudio[ext=mp3][filesize<{max_bytes}]/"
                f"bestaudio[filesize<{max_bytes}]/bestaudio/best"
            )
    else:
        if ffmpeg_path:
            common["ffmpeg_location"] = ffmpeg_path
            common["format"] = (
                f"best[height<=720][ext=mp4][filesize<{max_bytes}]/"
                f"best[ext=mp4][filesize<{max_bytes}]/"
                f"bestvideo[height<=720][ext=mp4][filesize<{max_bytes}]+bestaudio[ext=m4a]/"
                f"bestvideo[ext=mp4][filesize<{max_bytes}]+bestaudio[ext=m4a]/"
                f"bestvideo[filesize<{max_bytes}]+bestaudio/"
                f"best[filesize<{max_bytes}]/best"
            )
            common["merge_output_format"] = "mp4"
        else:
            common["format"] = (
                f"best[ext=mp4][filesize<{max_bytes}]/"
                f"best[filesize<{max_bytes}]/best"
            )
    return common


def _download_http_stream(media_url: str, dest: Path, max_bytes: int = MAX_DOWNLOAD_BYTES) -> int:
    """To'g'ridan-to'g'ri HTTP oqimdan faylni yuklaydi (10 000 MB gacha)."""
    req = urllib.request.Request(media_url, headers={"User-Agent": _BROWSER_UA})
    total = 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MediaDownloadError("Fayl hajmi 10 000 MB dan katta.")
            f.write(chunk)
    return total


def _extract_mp3_with_ffmpeg(src: Path, out_dir: Path) -> Path:
    """Video yoki audio fayldan 192kbps MP3 ajratib oladi."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return src
    mp3_path = out_dir / f"{src.stem}.mp3"
    subprocess.run(
        [
            ffmpeg, "-y",
            "-i", str(src),
            "-vn",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            str(mp3_path),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=True,
    )
    if mp3_path.exists() and mp3_path.stat().st_size > 0:
        return mp3_path
    return src


def _download_telegram_post_sync(
    url: str, out_dir: str, mode: Literal["audio", "video"]
) -> tuple[list[Path], dict] | None:
    """
    Ommaviy Telegram kanallaridagi video, dumaloq video, ovozli xabar
    yoki musiqa postlarini embed sahifa orqali yuklab oladi.
    """
    m = _TG_POST_RE.match(url)
    if not m:
        return None

    embed_url = f"https://t.me/{m.group('channel')}/{m.group('msg_id')}?embed=1"
    req = urllib.request.Request(embed_url, headers={"User-Agent": _BROWSER_UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            page = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        logger.debug("Telegram embed fetch failed: %s", exc)
        return None

    def _strip_tags(raw: str) -> str:
        return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()

    author_m = re.search(r'class="tgme_widget_message_author[^"]*"[^>]*>(.*?)</a>', page, re.S)
    author = _strip_tags(author_m.group(1)) if author_m else m.group("channel")

    text_m = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', page, re.S)
    post_text = _strip_tags(text_m.group(1)) if text_m else ""

    doc_title_m = re.search(
        r'class="tgme_widget_message_document_title[^"]*"[^>]*>(.*?)</div>', page, re.S
    )
    doc_title = _strip_tags(doc_title_m.group(1)) if doc_title_m else ""

    video_m = re.search(r'<video[^>]+src="([^"]+)"', page)
    audio_m = re.search(r'<audio[^>]+src="([^"]+)"', page)
    thumb_m = re.search(r"background-image:url\('([^']+)'\)", page)

    title = doc_title or (post_text[:80] if post_text else f"Telegram #{m.group('msg_id')}")
    out_path = Path(out_dir)

    media_src = None
    is_video_src = False
    if mode == "video" and video_m:
        media_src = html_lib.unescape(video_m.group(1))
        is_video_src = True
    elif mode == "audio" and audio_m:
        media_src = html_lib.unescape(audio_m.group(1))
    elif video_m:
        media_src = html_lib.unescape(video_m.group(1))
        is_video_src = True
    elif audio_m:
        media_src = html_lib.unescape(audio_m.group(1))

    if media_src:
        ext = "mp4" if is_video_src else "ogg"
        raw_file = out_path / f"tg_{m.group('msg_id')}.{ext}"
        _download_http_stream(media_src, raw_file)
        if mode == "audio" and is_video_src:
            raw_file = _extract_mp3_with_ffmpeg(raw_file, out_path)
        dur = probe_duration_seconds(raw_file)
        parts = prepare_media_for_telegram(raw_file, mode=mode, duration=dur)
        return parts, {
            "title": title,
            "uploader": author,
            "duration": int(dur) if dur else None,
            "thumbnail": html_lib.unescape(thumb_m.group(1)) if thumb_m else None,
            "webpage_url": url,
            "total_size_mb": round(raw_file.stat().st_size / (1024 * 1024), 1),
        }

    # Agar Telegram postida audio fayl nomi bo'lsa-yu, web embed havolani bermasa — nomidan to'liq topamiz
    if mode == "audio" and (doc_title or post_text):
        search_name = re.sub(r"\.(mp3|m4a|ogg|flac|wav)$", "", doc_title or post_text, flags=re.I)
        search_name = search_name.strip()[:80]
        if search_name:
            dl = AudioDownloader()
            try:
                files, dl_meta = dl._download_sync("", search_name, out_dir)
                return files, {
                    "title": search_name,
                    "uploader": author,
                    "duration": dl_meta.get("duration"),
                    "thumbnail": dl_meta.get("thumbnail"),
                    "webpage_url": url,
                    "total_size_mb": round(sum(p.stat().st_size for p in files) / (1024 * 1024), 1),
                }
            except Exception as exc:
                logger.debug("Telegram doc_title audio fallback failed: %s", exc)

    return None


def _download_sync(
    url: str, out_dir: str, mode: Literal["audio", "video"]
) -> tuple[list[Path], dict]:
    """Sinxron holda yt-dlp yoki Telegram embed orqali 500 MB gacha media yuklaydi."""
    clean_url = normalize_url(url)

    # 1. Telegram postlari uchun maxsus (video + audio + dumaloq video + hujjat) qo'llab-quvvatlash
    if _TG_POST_RE.match(clean_url):
        tg_res = _download_telegram_post_sync(clean_url, out_dir, mode)
        if tg_res:
            return tg_res

    # 2. Instagram, YouTube, TikTok va boshqa platformalar uchun yt-dlp
    opts = _build_ydl_opts(out_dir, mode)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(clean_url, download=True)
    except yt_dlp.utils.DownloadError as exc:
        # Agar Instagram/TikTok da audio-only format topilmasa, videoni olib MP3 qilamiz
        if mode == "audio" and find_ffmpeg():
            fallback_opts = _build_ydl_opts(out_dir, "video")
            with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                info = ydl.extract_info(clean_url, download=True)
        else:
            raise MediaDownloadError(str(exc)) from exc

    if isinstance(info, dict) and "entries" in info and info["entries"]:
        info = info["entries"][0]
    info = info or {}

    files = sorted(
        (p for p in Path(out_dir).glob("*") if p.is_file()),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not files:
        raise MediaDownloadError("Fayl yuklanmadi (bo'sh papka).")

    main_file = files[0]
    if mode == "audio" and main_file.suffix.lower() not in (".mp3", ".m4a", ".ogg"):
        main_file = _extract_mp3_with_ffmpeg(main_file, Path(out_dir))

    orig_size_mb = round(main_file.stat().st_size / (1024 * 1024), 1)
    dur = info.get("duration") or probe_duration_seconds(main_file)
    parts = prepare_media_for_telegram(main_file, mode=mode, duration=dur)

    music_track = (info.get("track") or "").strip()
    music_artist = (info.get("artist") or info.get("creator") or "").strip()
    if music_track.lower().startswith("original audio"):
        music_track = ""

    return parts, {
        "title": info.get("title") or "Media",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "description": info.get("description") or "",
        "duration": int(dur) if dur else None,
        "thumbnail": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url") or clean_url,
        "total_size_mb": orig_size_mb,
        "music_track": music_track,
        "music_artist": music_artist,
    }


async def download_media(
    url: str,
    mode: Literal["audio", "video"] = "audio",
) -> tuple[Path, dict, str]:
    """Bitta fayl qaytaruvchi yordamchi (orqaga moslik uchun)."""
    parts, meta, temp_dir = await download_media_parts(url, mode=mode)
    return parts[0], meta, temp_dir


async def download_media_parts(
    url: str,
    mode: Literal["audio", "video"] = "audio",
) -> tuple[list[Path], dict, str]:
    """
    Linkdan audio yoki video yuklab oladi (500 MB gacha).
    Qaytaradi: (fayllar_royxati, meta_ma'lumot, vaqtinchalik_papka)
    """
    temp_dir = tempfile.mkdtemp(prefix="vmuzik_link_")
    try:
        parts, meta = await asyncio.to_thread(
            _download_sync, url, temp_dir, mode
        )
        return parts, meta, temp_dir
    except MediaDownloadError:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise MediaDownloadError(str(exc)) from exc


def _extract_meta_sync(url: str) -> dict:
    """Yuklamasdan havola metama'lumotini (qo'shiq nomi/ijrochi) oladi."""
    clean_url = normalize_url(url)
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 15,
        "http_headers": {"User-Agent": _BROWSER_UA},
    }
    cookies_file = Path("cookies.txt")
    if cookies_file.is_file():
        opts["cookiefile"] = str(cookies_file)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(clean_url, download=False) or {}
    if isinstance(info, dict) and "entries" in info and info["entries"]:
        info = info["entries"][0] or {}
    music_track = (info.get("track") or "").strip()
    music_artist = (info.get("artist") or info.get("creator") or "").strip()
    if music_track.lower().startswith("original audio"):
        music_track = ""
    return {
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "description": info.get("description") or "",
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "music_track": music_track,
        "music_artist": music_artist,
    }


async def extract_url_metadata(url: str) -> dict:
    """Async holda havola metama'lumotini oladi."""
    try:
        return await asyncio.to_thread(_extract_meta_sync, url)
    except Exception as exc:
        logger.debug("Metadata extract failed (%s): %s", url, exc)
        return {}
