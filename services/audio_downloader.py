"""
YouTube va SoundCloud dan to'liq qo'shiqni yuklash servisi.
Qidiruv natijalaridan eng yaxshi, rasmiy, to'liq versiyani tanlab MP3 (192kbps) qilib beradi.
"""
import asyncio
import logging
import re
import shutil
import tempfile
from pathlib import Path
import yt_dlp

from .media_utils import (
    MAX_DOWNLOAD_BYTES,
    find_ffmpeg,
    prepare_media_for_telegram,
)

logger = logging.getLogger(__name__)

# Rasmiy audio emas, balki kaver/reaksiya/remiks belgilari
_PENALTY_KEYWORDS = (
    "cover",
    "reaction",
    "reaksiya",
    "1 hour",
    "10 hours",
    "slowed",
    "reverb",
    "nightcore",
    "8d audio",
    "teaser",
    "trailer",
    "#shorts",
    "karaoke",
    "instrumental",
    "parody",
)

_FEAT_NOISE_RE = re.compile(r"\s*[\(\[](?:feat\.?|ft\.?|with|official|explicit|remaster)[^\)\]]*[\)\]]", re.IGNORECASE)


class AudioDownloadError(Exception):
    """Audio yuklashda xatolik yuz berganda chiqadi."""


class AudioDownloader:
    """
    yt-dlp orqali YouTube va SoundCloud dan to'liq qo'shiqni yuklab beradi.
    Kesh orqali bir marta yuklangan qo'shiq file_id ni qayta ishlatadi.
    """

    def __init__(self) -> None:
        self._file_id_cache: dict[str, str] = {}
        self._ffmpeg_path = find_ffmpeg()
        if self._ffmpeg_path:
            logger.info("ffmpeg topildi (%s) — 192kbps MP3 yoqildi.", self._ffmpeg_path)
        else:
            logger.info("ffmpeg topilmadi — audio M4A/MP3 formatida yuklanadi.")

    # ── Kesh ────────────────────────────────────────────────────
    @staticmethod
    def cache_key(artist: str, title: str) -> str:
        return f"{artist.strip().lower()}::{title.strip().lower()}"

    def get_cached_file_id(self, artist: str, title: str) -> str | None:
        return self._file_id_cache.get(self.cache_key(artist, title))

    def save_file_id(self, artist: str, title: str, file_id: str) -> None:
        self._file_id_cache[self.cache_key(artist, title)] = file_id

    # ── Qidiruv strategiyasi ────────────────────────────────────
    @staticmethod
    def _clean_text(text: str) -> str:
        cleaned = _FEAT_NOISE_RE.sub("", text).strip()
        return re.sub(r"\s{2,}", " ", cleaned) or text.strip()

    @classmethod
    def _make_queries(cls, artist: str, title: str) -> list[str]:
        """Bir nechta ishonchli qidiruv variantini tayyorlaydi (YouTube + SoundCloud)."""
        clean_artist = cls._clean_text(artist).split(",")[0].strip()
        clean_title = cls._clean_text(title)
        queries = [
            f"ytsearch4:{artist} - {title} official audio",
            f"ytsearch4:{artist} - {title}",
            f"ytsearch3:{clean_artist} {clean_title}",
            f"ytsearch3:{clean_title} {clean_artist} full",
            f"scsearch3:{clean_artist} {clean_title}",
        ]
        if clean_title and not clean_artist:
            queries.insert(0, f"ytsearch4:{clean_title} official audio")
        # Takrorlanishlarni olib tashlaymiz
        return list(dict.fromkeys(queries))

    # ── yt-dlp sozlamalari ──────────────────────────────────────
    def _ydl_download_opts(self, out_dir: str) -> dict:
        opts: dict = {
            "outtmpl": str(Path(out_dir) / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "retries": 2,
            "fragment_retries": 2,
            "concurrent_fragment_downloads": 8,
            "socket_timeout": 15,
            "max_filesize": MAX_DOWNLOAD_BYTES,
            "match_filter": yt_dlp.utils.match_filter_func("duration <= 43200"),
            # To'g'ridan-to'g'ri M4A/MP3 olamiz — ortiqcha qayta kodlashsiz 3-4x tezroq!
            "format": (
                "bestaudio[ext=m4a][filesize<49M]/"
                "bestaudio[ext=mp3][filesize<49M]/"
                "bestaudio[ext=m4a]/bestaudio/best"
            ),
        }
        if self._ffmpeg_path:
            opts["ffmpeg_location"] = self._ffmpeg_path
        return opts

    @staticmethod
    def _ydl_search_opts() -> dict:
        return {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
            "socket_timeout": 15,
        }

    @staticmethod
    def _rank_entries(entries: list[dict], artist: str, title: str) -> list[dict]:
        """Qidiruv natijalarini moslik darajasiga qarab saralaydi."""
        artist_l = artist.lower()
        title_l = title.lower()
        query_combined = f"{artist_l} {title_l}"

        def score(e: dict) -> int:
            sc = 0
            t = (e.get("title") or "").lower()
            ch = (e.get("channel") or e.get("uploader") or "").lower()
            dur = e.get("duration")

            if title_l and title_l in t:
                sc += 4
            if artist_l and (artist_l in t or artist_l in ch):
                sc += 3
            if " - topic" in ch:
                sc += 3
            for kw in ("official audio", "official music video", "official video", "lyrics"):
                if kw in t:
                    sc += 2
                    break

            for bad in _PENALTY_KEYWORDS:
                if bad in t and bad not in query_combined:
                    sc -= 4

            if dur is not None:
                if 60 <= dur <= 600:
                    sc += 3
                elif 40 <= dur <= 900:
                    sc += 1
                elif dur < 40 or dur > 1800:
                    sc -= 6

            views = e.get("view_count") or 0
            if views > 1_000_000:
                sc += 1
            return sc

        valid = [
            e for e in entries
            if e and (e.get("duration") is None or e.get("duration") > 35)
        ]
        if not valid:
            valid = [e for e in entries if e]
        return sorted(valid, key=score, reverse=True)

    def _extract_downloaded_files(
        self, out_dir: str, info: dict, artist: str, title: str
    ) -> tuple[list[Path], dict] | None:
        files = sorted(
            (p for p in Path(out_dir).glob("*") if p.is_file()),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        for f in files:
            if f.stat().st_size > 0:
                # Faqat .webm/.opus bo'lsa Telegram pleyeri uchun tezkor MP3 ga o'giramiz
                if f.suffix.lower() not in (".mp3", ".m4a", ".aac", ".ogg") and self._ffmpeg_path:
                    import subprocess
                    mp3_out = f.with_suffix(".mp3")
                    try:
                        subprocess.run(
                            [self._ffmpeg_path, "-y", "-i", str(f), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_out)],
                            capture_output=True, text=True, timeout=180, check=True,
                        )
                        if mp3_out.exists() and mp3_out.stat().st_size > 0:
                            f = mp3_out
                    except Exception:
                        pass
                dur = info.get("duration")
                prepared = prepare_media_for_telegram(f, mode="audio", duration=dur)
                meta = {
                    "title": info.get("title") or title,
                    "uploader": info.get("uploader") or info.get("channel") or artist,
                    "duration": dur,
                    "view_count": info.get("view_count"),
                    "thumbnail": info.get("thumbnail"),
                }
                return prepared, meta
        return None

    def _download_sync(
        self,
        artist: str,
        title: str,
        out_dir: str,
        source_url: str | None = None,
    ) -> tuple[list[Path], dict]:
        """Sinxron holda to'liq qo'shiqni yuklab oladi."""
        dl_opts = self._ydl_download_opts(out_dir)
        search_opts = self._ydl_search_opts()

        if source_url:
            try:
                with yt_dlp.YoutubeDL(dl_opts) as ydl:
                    info = ydl.extract_info(source_url, download=True)
                    if info:
                        res = self._extract_downloaded_files(out_dir, info, artist, title)
                        if res:
                            return res
            except Exception as exc:
                logger.debug("Direct source_url download failed (%s): %s", source_url, exc)

        queries = self._make_queries(artist, title)
        for query in queries:
            try:
                with yt_dlp.YoutubeDL(search_opts) as search_ydl:
                    raw = search_ydl.extract_info(query, download=False)
                entries = (raw or {}).get("entries") or ([raw] if raw else [])
                ranked_candidates = self._rank_entries(entries, artist, title)[:2]
                for candidate in ranked_candidates:
                    vid_id = candidate.get("id")
                    target_url = candidate.get("webpage_url") or candidate.get("url")
                    if not target_url and vid_id:
                        target_url = f"https://www.youtube.com/watch?v={vid_id}"
                    if not target_url:
                        continue
                    if not str(target_url).startswith("http") and vid_id:
                        target_url = f"https://www.youtube.com/watch?v={vid_id}"

                    try:
                        with yt_dlp.YoutubeDL(dl_opts) as dl_ydl:
                            info = dl_ydl.extract_info(target_url, download=True)
                            if info:
                                res = self._extract_downloaded_files(out_dir, info, artist, title)
                                if res:
                                    return res
                    except yt_dlp.utils.DownloadError as exc:
                        logger.debug("Candidate '%s' failed: %s", target_url, exc)
                        continue
            except yt_dlp.utils.DownloadError as exc:
                logger.debug("Query '%s' failed: %s", query, exc)
                continue
            except Exception as exc:
                logger.debug("Unexpected download error for '%s': %s", query, exc)
                continue

        raise AudioDownloadError(
            f"'{artist} - {title}' to'liq audioni yuklab bo'lmadi."
        )

    async def download(
        self,
        artist: str,
        title: str,
        source_url: str | None = None,
    ) -> tuple[Path, str, dict]:
        """Birinchi (yoki yagona) to'liq audio faylni qaytaradi (orqaga moslik uchun)."""
        paths, temp_dir, meta = await self.download_parts(
            artist=artist, title=title, source_url=source_url
        )
        return paths[0], temp_dir, meta

    async def download_parts(
        self,
        artist: str,
        title: str,
        source_url: str | None = None,
    ) -> tuple[list[Path], str, dict]:
        """
        To'liq qo'shiqni yuklab (fayllar_royxati, temp_papka, meta) qaytaradi.
        500 MB gacha fayllar avtomatik Telegram limitiga mos qismlarga ajratiladi.
        """
        temp_dir = tempfile.mkdtemp(prefix="vmuzik_full_")
        try:
            files, meta = await asyncio.to_thread(
                self._download_sync, artist, title, temp_dir, source_url
            )
            return files, temp_dir, meta
        except AudioDownloadError:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(temp_dir, ignore_errors=True)
            logger.warning("Audio yuklab olishda kutilmagan xato: %s", exc)
            raise AudioDownloadError(str(exc)) from exc
