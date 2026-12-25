#!/usr/bin/env python3
"""
downloader_core.py
Shared core downloader engine for YouTube Downloader (yt-dlp + FFmpeg).
Powers both the CLI (yt_cli_downloader.py) and the Web UI (app.py).
"""
from __future__ import annotations

import glob
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import yt_dlp
from yt_dlp.cookies import SUPPORTED_BROWSERS, CookieLoadError
from yt_dlp.utils import DownloadCancelled, DownloadError, sanitize_filename

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
BIN_DIR = BASE_DIR / "bin"
AUDIO_DIR = BASE_DIR / "audio"
VIDEOS_DIR = BASE_DIR / "videos"

AUDIO_DIR.mkdir(parents=True, exist_ok=True)
VIDEOS_DIR.mkdir(parents=True, exist_ok=True)

MODES = ("video", "audio")
RESOLUTION_HEIGHTS: Dict[str, int] = {
    "2160p": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
}
RESOLUTIONS: Tuple[str, ...] = ("auto", *RESOLUTION_HEIGHTS)
AUDIO_FORMATS: Tuple[str, ...] = ("mp3", "m4a", "opus", "wav", "flac")
MEDIA_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus", ".wav", ".flac"}
UNAVAILABLE_TITLES = {"[Private video]", "[Deleted video]"}

# Cookies let yt-dlp act as a logged-in user (Instagram, private / age-restricted media).
# "file" means a Netscape-format cookies.txt in the project folder (never committed).
COOKIES_FILE = BASE_DIR / "cookies.txt"
# Firefox first: Chromium browsers on Windows lock their cookie database while running
# and Chrome encrypts it in a way yt-dlp cannot read (app-bound encryption).
_BROWSER_ORDER = ("firefox", "edge", "chrome", "brave", "opera", "vivaldi", "chromium", "safari")
COOKIE_BROWSERS: Tuple[str, ...] = tuple(dict.fromkeys(
    b for b in (*_BROWSER_ORDER, *sorted(SUPPORTED_BROWSERS)) if b in SUPPORTED_BROWSERS
))
COOKIE_SOURCES: Tuple[str, ...] = ("file", *COOKIE_BROWSERS)
LOGIN_HINT = (
    "This site wants a logged-in session. Log in to it in your browser and pick that "
    "browser under Cookies (Firefox is the most reliable on Windows), or save a "
    "cookies.txt in the app folder."
)

# Used when the precise resolution chain fails (SABR / missing formats).
FALLBACK_VIDEO_FORMAT = "bv*+ba/b"

# No custom User-Agent on purpose: yt-dlp picks the one each YouTube client expects, and a
# forced (stale) browser UA is a classic cause of "HTTP Error 403: Forbidden".

# YouTube needs a JavaScript runtime plus the yt-dlp-ejs solver scripts to unlock its
# signature / "n" challenges; without them downloads fail with HTTP 403 or lose formats.
# Order = preference. Minimum versions mirror yt-dlp's own requirements.
_JS_RUNTIME_SPECS: Dict[str, Tuple[str, Tuple[int, ...]]] = {
    "deno": (r"deno (\d+(?:\.\d+)*)", (2, 3, 0)),
    "node": (r"v(\d+(?:\.\d+)*)", (22, 0, 0)),
    "bun": (r"(\d+(?:\.\d+)*)", (1, 2, 11)),
}
YT_DLP_MAX_AGE_DAYS = 60  # YouTube changes often; older yt-dlp builds start failing
YT_DLP_PACKAGE = "yt-dlp[default,deno]"  # default pulls yt-dlp-ejs, deno ships a JS runtime

__all__ = [
    "AUDIO_DIR", "AUDIO_FORMATS", "BASE_DIR", "COOKIE_BROWSERS", "COOKIE_SOURCES",
    "COOKIES_FILE", "DownloadCancelled", "DownloadOptions",
    "DownloadProgress", "MediaInfo", "MODES", "RESOLUTIONS", "VIDEOS_DIR",
    "build_format_selector", "ensure_ffmpeg", "extract_info", "find_ffmpeg",
    "format_bytes", "format_hms", "format_seconds", "list_downloaded_media",
    "normalize_time", "open_folder", "parse_time", "perform_download",
    "dependency_status", "ensure_dependencies", "find_js_runtime", "prepare_environment",
    "update_yt_dlp", "validate_time_range",
]

# ---------------------------------------------------------------------------
# Dependency verification and system helpers
# ---------------------------------------------------------------------------

_ffmpeg_lock = threading.Lock()
_ffmpeg_cache: Optional[str] = None


def find_ffmpeg() -> Optional[str]:
    """Return the path of an available ffmpeg binary without installing anything."""
    path = shutil.which("ffmpeg")
    if path:
        return path
    local = BIN_DIR / ("ffmpeg.exe" if platform.system() == "Windows" else "ffmpeg")
    if local.exists():
        return str(local)
    return None


WINDOWS_FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"


def _install_ffmpeg() -> Optional[str]:
    system = platform.system()
    if system == "Linux" and shutil.which("apt-get"):
        # "sudo -n" fails fast instead of blocking a background thread on a password prompt.
        sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]  # type: ignore[attr-defined]
        subprocess.check_call([*sudo, "apt-get", "update", "-y"])
        subprocess.check_call([*sudo, "apt-get", "install", "-y", "ffmpeg"])
        return shutil.which("ffmpeg")
    if system == "Darwin" and shutil.which("brew"):
        subprocess.check_call(["brew", "install", "ffmpeg"])
        return shutil.which("ffmpeg")
    if system == "Windows":
        BIN_DIR.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "ffmpeg.zip"
            urllib.request.urlretrieve(WINDOWS_FFMPEG_URL, archive)  # stream to disk, not RAM
            with zipfile.ZipFile(archive) as zf:
                # ffprobe is optional but lets yt-dlp's post-processors inspect streams properly.
                for name in ("ffprobe.exe", "ffmpeg.exe"):  # ffmpeg last: its presence marks success
                    member = next((m for m in zf.namelist() if m.endswith(f"/bin/{name}")), None)
                    if member is None:
                        continue
                    tmp = Path(td) / name
                    with zf.open(member) as src, open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    shutil.move(str(tmp), BIN_DIR / name)  # never leave a half-written exe
        exe = BIN_DIR / "ffmpeg.exe"
        return str(exe) if exe.exists() else None
    return None


def ensure_ffmpeg() -> str:
    """Find ffmpeg, installing a static build if needed. Result is cached."""
    global _ffmpeg_cache
    with _ffmpeg_lock:
        if _ffmpeg_cache:
            return _ffmpeg_cache
        path = find_ffmpeg()
        if not path:
            try:
                path = _install_ffmpeg()
            except Exception as exc:  # network / permission issues
                print(f"Warning: Failed to auto-install FFmpeg: {exc}", file=sys.stderr)
        if path:
            bin_dir = str(Path(path).parent)
            current = os.environ.get("PATH", "")
            if bin_dir not in current.split(os.pathsep):
                os.environ["PATH"] = bin_dir + os.pathsep + current
            _ffmpeg_cache = path
            return path
        return "ffmpeg"


def make_console_safe() -> None:
    """
    Stop emoji / non-Latin titles from crashing print() when stdout is not UTF-8
    (legacy Windows code pages, or output redirected to a file).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def update_yt_dlp() -> bool:
    """Upgrade yt-dlp together with its YouTube solver scripts and the Deno runtime."""
    base = [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet",
            "--disable-pip-version-check", "--no-warn-script-location", YT_DLP_PACKAGE]
    for cmd in (base, base + ["--user"]):  # --user when site-packages is not writable
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode == 0:
            reset_js_runtime_cache()
            return True
    return False


# ---------------------------------------------------------------------------
# JavaScript runtime & dependency health (needed for YouTube)
# ---------------------------------------------------------------------------

_js_lock = threading.Lock()
_js_cache: Dict[str, Any] = {}


def _runtime_candidates(name: str) -> List[str]:
    """Possible executables for a runtime, including pip-installed ones off PATH."""
    found: List[str] = []
    if name == "deno":
        try:
            import deno  # the "deno" PyPI package bundles the binary

            found.append(deno.find_deno_bin())
        except Exception:
            pass
    if shutil.which(name):
        found.append(shutil.which(name))  # type: ignore[arg-type]
    exe = name + (sysconfig.get_config_var("EXE") or "")
    for scheme in (None, f"{os.name}_user"):  # yt-dlp itself only checks the first
        try:
            scripts = sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")
        except KeyError:
            continue
        if scripts and os.path.isfile(os.path.join(scripts, exe)):
            found.append(os.path.join(scripts, exe))
    return list(dict.fromkeys(found))


def _runtime_version(path: str, pattern: str) -> Optional[Tuple[int, ...]]:
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(pattern, (out.stdout or "").strip())
    return tuple(int(x) for x in match.group(1).split(".")) if match else None


def find_js_runtime() -> Optional[Dict[str, str]]:
    """Return {"name", "path", "version"} of the first supported JS runtime, or None."""
    with _js_lock:
        if "runtime" not in _js_cache:
            _js_cache["runtime"] = None
            for name, (pattern, minimum) in _JS_RUNTIME_SPECS.items():
                for path in _runtime_candidates(name):
                    version = _runtime_version(path, pattern)
                    if version and version >= minimum:
                        _js_cache["runtime"] = {
                            "name": name, "path": path, "version": ".".join(map(str, version))}
                        break
                if _js_cache["runtime"]:
                    break
        return _js_cache["runtime"]


def reset_js_runtime_cache() -> None:
    with _js_lock:
        _js_cache.clear()


def has_ejs() -> bool:
    return importlib.util.find_spec("yt_dlp_ejs") is not None


def js_runtime_options() -> Dict[str, Any]:
    """yt-dlp options that let it solve YouTube's JavaScript challenges."""
    opts: Dict[str, Any] = {}
    runtime = find_js_runtime()
    if runtime:
        opts["js_runtimes"] = {runtime["name"]: {"path": runtime["path"]}}
    if not has_ejs():
        # Solver scripts not installed: let yt-dlp fetch them from its official GitHub.
        opts["remote_components"] = ["ejs:github"]
    return opts


def _version_key(version: str) -> Tuple[int, ...]:
    """Numeric version key: pip reports "2026.8.19" where yt-dlp says "2026.08.19"."""
    return tuple(int(x) for x in re.findall(r"\d+", str(version)))


def _version_date(version: str) -> Optional[date]:
    try:
        y, m, d = (int(x) for x in version.split(".")[:3])
        return date(y, m, d)
    except (ValueError, TypeError):
        return None


def _installed_yt_dlp_version() -> str:
    try:
        from importlib.metadata import version

        return version("yt-dlp")
    except Exception:
        return yt_dlp.version.__version__


def dependency_status() -> Dict[str, Any]:
    """Health of everything downloads depend on, with human-readable problems."""
    loaded = yt_dlp.version.__version__
    built = _version_date(loaded)
    age = (date.today() - built).days if built else None
    runtime = find_js_runtime()
    ffmpeg = find_ffmpeg()
    status: Dict[str, Any] = {
        "yt_dlp": {"version": loaded, "age_days": age,
                   "outdated": age is not None and age > YT_DLP_MAX_AGE_DAYS},
        "ejs": has_ejs(),
        "js_runtime": runtime,
        "ffmpeg": ffmpeg,
        # pip already installed a newer yt-dlp than the one this process imported
        "restart_required": _version_key(_installed_yt_dlp_version()) > _version_key(loaded),
    }
    problems = []
    if status["yt_dlp"]["outdated"]:
        problems.append(f"yt-dlp {loaded} is {age} days old; YouTube downloads may fail (HTTP 403).")
    if not runtime:
        problems.append("No JavaScript runtime (Deno 2.3+, Node 22+ or Bun): YouTube may fail with HTTP 403.")
    if not status["ejs"]:
        problems.append("yt-dlp-ejs (YouTube challenge solver) is not installed; fetched from GitHub instead.")
    if not ffmpeg:
        problems.append("FFmpeg not found; it will be installed on the first download.")
    if status["restart_required"]:
        problems.append("yt-dlp was updated; restart the app to use the new version.")
    status["problems"] = problems
    status["ok"] = not problems
    return status


def ensure_dependencies(
    auto_install: bool = True, log: Callable[[str], None] = print
) -> Dict[str, Any]:
    """
    Check the download stack and, when something YouTube needs is missing or yt-dlp is
    stale, install/upgrade it with pip. Returns dependency_status() afterwards; its
    "restart_required" flag says the process must restart to load the new yt-dlp.
    """
    status = dependency_status()
    needs_update = (status["yt_dlp"]["outdated"] or not status["ejs"]
                    or not status["js_runtime"])
    if needs_update and auto_install and not status["restart_required"]:
        log("Updating yt-dlp, its YouTube solver and the Deno runtime (one-time, may take a minute)…")
        if update_yt_dlp():
            status = dependency_status()
            log("Dependencies updated.")
        else:
            log("Could not update automatically (offline or no permission). "
                f"Run: python -m pip install --upgrade \"{YT_DLP_PACKAGE}\"")
    return status


def format_bytes(size: Optional[float]) -> str:
    """Format bytes to human-readable string (KB, MB, GB)."""
    if size is None or size <= 0:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024.0:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def format_seconds(seconds: Optional[float]) -> str:
    """Format seconds into HH:MM:SS or MM:SS (for display)."""
    if seconds is None or seconds < 0:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_hms(seconds: float) -> str:
    """Format seconds as HH:MM:SS (with .mmm when fractional), as ffmpeg expects."""
    whole = int(seconds)
    frac = seconds - whole
    m, s = divmod(whole, 60)
    h, m = divmod(m, 60)
    out = f"{h:02d}:{m:02d}:{s:02d}"
    if frac > 1e-9:
        out += f".{int(round(frac * 1000)):03d}"
    return out


_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")


def parse_time(value: Optional[str]) -> Optional[float]:
    """
    Parse "SS", "MM:SS" or "HH:MM:SS" (optionally with fractional seconds) into seconds.
    Returns None for empty input; raises ValueError for malformed input.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = [p.strip() for p in text.split(":")]
    if len(parts) > 3 or any(not _NUM_RE.match(p) for p in parts):
        raise ValueError(f"Invalid time '{text}'. Use SS, MM:SS or HH:MM:SS.")
    numbers = [float(p) for p in parts]
    if any(n >= 60 for n in numbers[1:]):
        raise ValueError(f"Invalid time '{text}': minutes/seconds must be below 60.")
    total = 0.0
    for n in numbers:
        total = total * 60 + n
    return total


def normalize_time(value: Optional[str]) -> Optional[str]:
    """Normalize a time string to HH:MM:SS. Raises ValueError when malformed."""
    seconds = parse_time(value)
    return None if seconds is None else format_hms(seconds)


def validate_time_range(
    start: Optional[str], end: Optional[str]
) -> Tuple[Optional[float], Optional[float]]:
    """Parse and validate a clip range. Either bound may be omitted."""
    start_s = parse_time(start)
    end_s = parse_time(end)
    if start_s is not None and end_s is not None and end_s <= start_s:
        raise ValueError("End time must be after start time.")
    if end_s is not None and end_s <= 0:
        raise ValueError("End time must be greater than zero.")
    return start_s, end_s


def open_folder(folder_path: Path | str) -> bool:
    """Open folder in OS file explorer."""
    path = Path(folder_path).resolve()
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
    try:
        system = platform.system()
        if system == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif system == "Darwin":
            subprocess.run(["open", str(path)], check=False)
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
        return True
    except Exception as e:
        print(f"Failed to open folder: {e}", file=sys.stderr)
        return False


def prepare_environment(log: Callable[[str], None] = print) -> Dict[str, Any]:
    """
    Startup routine for the CLI and the web server: make sure the download stack is
    ready, restart once if pip just upgraded yt-dlp, and report anything still missing.
    """
    restarted = os.environ.get("YTDL_RESTARTED") == "1"
    status = ensure_dependencies(auto_install=not restarted, log=log)
    if status["restart_required"] and not restarted:
        log("Restarting to load the updated yt-dlp…")
        env = {**os.environ, "YTDL_RESTARTED": "1"}
        sys.exit(subprocess.call([sys.executable, *sys.argv], env=env))
    for problem in status["problems"]:
        log(f"Warning: {problem}")
    return status


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class MediaInfo:
    url: str
    title: str
    thumbnail: str
    uploader: str
    duration: int
    duration_str: str
    views: Optional[int]
    is_playlist: bool = False
    playlist_count: int = 0
    entries: List[Dict[str, Any]] = field(default_factory=list)
    available_resolutions: List[str] = field(default_factory=list)


@dataclass
class DownloadOptions:
    url: str
    mode: str = "video"  # "video" or "audio"
    resolution: str = "1080p"  # see RESOLUTIONS
    audio_fmt: str = "mp3"  # see AUDIO_FORMATS
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    subtitles: bool = False
    subtitle_lang: str = "en"
    playlist_folder: Optional[str] = None
    output_dir: Optional[Path] = None
    title: Optional[str] = None  # known title, shown before yt-dlp reports one
    # 1-based position inside `url` when it is a multi-item post/album/playlist whose
    # entries have no URL of their own (e.g. an Instagram carousel).
    playlist_item: Optional[int] = None
    cookies: Optional[str] = None  # see COOKIE_SOURCES, or a path to a cookies.txt


@dataclass
class DownloadProgress:
    job_id: str
    title: str
    status: str  # 'queued', 'downloading', 'processing', 'finished', 'error', 'cancelled'
    percent: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_str: str = ""
    eta_str: str = ""
    error_msg: str = ""
    output_path: Optional[str] = None


class _YdlLogger:
    """Silences yt-dlp console output while remembering error messages."""

    def __init__(self) -> None:
        self.errors: List[str] = []

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        self.errors.append(msg)


# ---------------------------------------------------------------------------
# Metadata extraction
# ---------------------------------------------------------------------------

def _is_youtube(*infos: Dict[str, Any]) -> bool:
    for info in infos:
        key = info.get("ie_key") or info.get("extractor_key") or ""
        if key.lower().startswith("youtube"):
            return True
    return False


def _url_key(url: str) -> str:
    """Compare page URLs loosely: ignore scheme, "www.", query, fragment and trailing "/"."""
    u = re.sub(r"^https?://(www\.)?", "", str(url).strip().lower())
    return re.split(r"[?#]", u, maxsplit=1)[0].rstrip("/")


def _entry_target(
    entry: Dict[str, Any], parent: Dict[str, Any], parent_url: str, position: int
) -> Tuple[str, Optional[int]]:
    """
    Return (url, playlist_item) for downloading one playlist entry.

    An entry with its own page is downloaded from that URL. An entry without one (an
    Instagram / Facebook carousel item, or a bare id from a non-YouTube site) is
    downloaded as item `position` of the parent URL, rather than guessing a URL.
    """
    for key in ("webpage_url", "original_url", "url"):
        value = entry.get(key)
        if value and str(value).startswith(("http://", "https://")):
            # A media-file URL (googlevideo, cdninstagram…) expires; only use page URLs.
            if key != "url" or entry.get("_type") in ("url", "url_transparent"):
                return str(value), None
    if entry.get("id") and _is_youtube(entry, parent):
        return f"https://www.youtube.com/watch?v={entry['id']}", None
    return parent_url, position


def _entry_thumbnail(entry: Dict[str, Any]) -> str:
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    thumbs = entry.get("thumbnails") or []
    return thumbs[-1].get("url", "") if thumbs else ""


def cookie_options(cookies: Optional[str]) -> Dict[str, Any]:
    """
    Translate a cookie source into yt-dlp options: a browser name (see COOKIE_BROWSERS),
    "file" for COOKIES_FILE, or a path to a Netscape-format cookies.txt.
    """
    if not cookies:
        return {}
    name = cookies.strip()
    if name.lower() in COOKIE_BROWSERS:
        return {"cookiesfrombrowser": (name.lower(),)}
    path = COOKIES_FILE if name.lower() == "file" else Path(name).expanduser()
    if not path.is_file():
        raise ValueError(f"Cookies file not found: {path}")
    return {"cookiefile": str(path)}


_LOGIN_MARKERS = ("login", "log in", "sign in", "cookies", "registered users", "authenticat")


_COOKIE_FAILURE_MARKERS = ("cookie database", "decrypt", "dpapi", "cookies from", "keyring")
_CHROMIUM = ("chrome", "edge", "brave", "opera", "vivaldi", "chromium", "whale")


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# yt-dlp's "please report this issue" boilerplate is addressed to developers, not users.
_REPORT_RE = re.compile(r";?\s*please report this issue on\s+https?://\S+.*$", re.I | re.S)
FORBIDDEN_HINT = (
    "The site refused the download. For YouTube this almost always means yt-dlp is outdated "
    "or its JavaScript solver is missing: restart the app (it updates itself) or run "
    "\"python yt_cli_downloader.py --update\"."
)
NETWORK_BLOCK_HINT = (
    "The connection to this site was intercepted (its certificate belongs to another host). "
    "This usually means the site is blocked by your internet provider or network firewall."
)


def _clean(message: str) -> str:
    """Make a yt-dlp message readable: no colour codes, prefixes or bug-report boilerplate."""
    text = _ANSI_RE.sub("", str(message)).strip()
    text = re.sub(r"^(ERROR:\s*)+", "", text)
    return _REPORT_RE.sub("", text).strip()


def _cookie_error(cookies: Optional[str], cause: Any) -> str:
    message = f"Could not read cookies from '{cookies}': {_clean(cause)}"
    if (cookies or "").lower() in _CHROMIUM:
        message += ("\nOn Windows, Chromium browsers lock their cookies while open, and Chrome "
                    "encrypts them so they cannot be read at all. Close the browser completely "
                    "and retry, or use Firefox or a cookies.txt file instead.")
    return message


def _friendly_error(message: str, cookies: Optional[str]) -> str:
    """Strip yt-dlp prefixes and explain cookie / login problems."""
    message = _clean(message)
    lowered = message.lower()
    if cookies and any(k in lowered for k in _COOKIE_FAILURE_MARKERS):
        return _cookie_error(cookies, message)
    if not cookies and any(k in lowered for k in _LOGIN_MARKERS):
        return f"{message}\n{LOGIN_HINT}"
    if "hostname mismatch" in lowered:
        return f"{message}\n{NETWORK_BLOCK_HINT}"
    if "403" in lowered and "forbidden" in lowered:
        return f"{message}\n{FORBIDDEN_HINT}"
    return message


def extract_info(
    url: str, fetch_playlist_items: bool = False, cookies: Optional[str] = None
) -> MediaInfo:
    """
    Extract metadata for a video or playlist from any site yt-dlp supports.

    Playlists are listed with flat extraction (fast) unless fetch_playlist_items=True,
    which resolves every entry fully (slow, but yields complete metadata).
    """
    logger = _YdlLogger()
    ydl_opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "logger": logger,
        "extract_flat": False if fetch_playlist_items else "in_playlist",
        **js_runtime_options(),
        **cookie_options(cookies),
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except CookieLoadError as exc:
        detail = logger.errors[-1] if logger.errors else (exc.__context__ or exc)
        raise ValueError(_cookie_error(cookies, detail)) from exc
    if not info:
        detail = logger.errors[-1] if logger.errors else "Could not retrieve information for this URL."
        raise ValueError(_friendly_error(detail, cookies))

    if info.get("_type") == "playlist" or "entries" in info:
        parent_url = info.get("webpage_url") or url
        parent_title = info.get("title") or "Playlist"
        entries = [(i, e) for i, e in enumerate(info.get("entries") or [])
                   if e and e.get("title") not in UNAVAILABLE_TITLES]
        targets = [_entry_target(e, info, parent_url, i + 1) for i, e in entries]
        # Carousel items often report the post itself as their page: such a URL (or one
        # shared by several entries) cannot pick one item, so address them by position.
        page_urls = [t[0] for t in targets]
        parents = {_url_key(parent_url), _url_key(url)}
        targets = [
            (parent_url, i + 1) if item is None and (
                _url_key(u) in parents or page_urls.count(u) > 1) else (u, item)
            for (i, _), (u, item) in zip(entries, targets)
        ]
        valid_entries = []
        for (i, entry), (entry_url, item) in zip(entries, targets):
            duration = entry.get("duration") or 0
            valid_entries.append({
                "index": i + 1,
                "id": entry.get("id"),
                "title": entry.get("title") or f"{parent_title} #{i + 1}",
                "duration": duration,
                "duration_str": format_seconds(duration),
                "url": entry_url,
                "playlist_item": item,
                "thumbnail": _entry_thumbnail(entry),
                "uploader": entry.get("uploader") or entry.get("channel") or "Unknown",
            })

        total_duration = int(sum(e["duration"] for e in valid_entries))
        return MediaInfo(
            url=url,
            title=info.get("title") or "YouTube Playlist",
            thumbnail=_entry_thumbnail(info) or (valid_entries[0]["thumbnail"] if valid_entries else ""),
            uploader=info.get("uploader") or info.get("channel") or "Various Artists",
            duration=total_duration,
            duration_str=format_seconds(total_duration),
            views=None,
            is_playlist=True,
            playlist_count=len(valid_entries),
            entries=valid_entries,
            available_resolutions=list(RESOLUTIONS),
        )

    # Single video
    heights = {f.get("height") for f in info.get("formats") or [] if f.get("height")}
    max_height = max(heights) if heights else 0
    available = ["auto"] + [r for r, h in RESOLUTION_HEIGHTS.items() if max_height >= h]

    duration = info.get("duration") or 0
    return MediaInfo(
        url=info.get("webpage_url") or url,
        title=info.get("title") or "Unknown Title",
        thumbnail=_entry_thumbnail(info),
        uploader=info.get("uploader") or info.get("channel") or "Unknown",
        duration=int(duration),
        duration_str=format_seconds(duration),
        views=info.get("view_count"),
        is_playlist=False,
        playlist_count=0,
        entries=[],
        available_resolutions=available,
    )


# ---------------------------------------------------------------------------
# Download logic
# ---------------------------------------------------------------------------

def build_format_selector(mode: str, resolution: str) -> str:
    """Return the yt-dlp format selector for a mode/resolution combination."""
    if mode == "audio":
        return "bestaudio/best"
    h = RESOLUTION_HEIGHTS.get(resolution)
    if not h:
        return FALLBACK_VIDEO_FORMAT
    return (
        f"bv*[height={h}][vcodec~='^(avc1|h264)']+ba[ext=m4a]/"
        f"bv*[height={h}]+ba/"
        f"bv*[height<={h}][vcodec~='^(avc1|h264)']+ba/"
        f"bv*[height<={h}]+ba/"
        f"b[height<={h}]/"
        f"{FALLBACK_VIDEO_FORMAT}"
    )


def resolve_output_dir(options: DownloadOptions) -> Path:
    if options.output_dir:
        return Path(options.output_dir)
    base = AUDIO_DIR if options.mode == "audio" else VIDEOS_DIR
    if options.playlist_folder:
        return base / sanitize_filename(options.playlist_folder, restricted=True)
    return base


def _time_tag(seconds: Optional[float], default: str) -> str:
    return default if seconds is None else format_hms(seconds).replace(":", "").replace(".", "")


def _trim_media(
    ffmpeg_exe: str, src: Path, start: Optional[float], end: Optional[float], is_audio: bool
) -> bool:
    """Trim src in place. Tries a fast stream copy, then falls back to re-encoding."""
    tmp = src.with_name(f"{src.stem}.clip.tmp{src.suffix}")
    seek: List[str] = []
    if start is not None:
        seek += ["-ss", format_hms(start)]
    if end is not None:
        seek += ["-to", format_hms(end)]
    base = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", *seek, "-i", str(src)]

    if is_audio:
        attempts = [
            base + ["-map", "0:a", "-c", "copy", str(tmp)],
            base + ["-map", "0:a", str(tmp)],  # let ffmpeg choose the encoder by extension
        ]
    else:
        attempts = [
            base + ["-map", "0", "-c", "copy", str(tmp)],
            base + ["-map", "0:v?", "-map", "0:a?", "-c:v", "libx264", "-preset", "fast",
                    "-crf", "18", "-c:a", "aac", str(tmp)],
        ]

    for cmd in attempts:
        rc = subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if rc == 0 and tmp.exists() and tmp.stat().st_size > 1024:
            os.replace(tmp, src)
            return True
    if tmp.exists():
        tmp.unlink()
    return False


def _locate_output(info: Dict[str, Any], ydl: yt_dlp.YoutubeDL, out_dir: Path) -> Optional[Path]:
    """Find the final file produced by yt-dlp (after merging/post-processing)."""
    for rd in reversed(info.get("requested_downloads") or []):
        fp = rd.get("filepath")
        if fp and Path(fp).exists():
            return Path(fp)
    if info.get("filepath") and Path(info["filepath"]).exists():
        return Path(info["filepath"])
    # Fallback: glob on the expected stem (escaped — titles may contain glob chars).
    stem = Path(ydl.prepare_filename(info)).stem
    pattern = glob.escape(str(out_dir / stem)) + ".*"
    candidates = [
        Path(p) for p in glob.glob(pattern)
        if Path(p).suffix.lower() in MEDIA_EXTENSIONS and ".clip.tmp" not in p
    ]
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


def _fallback_opts(
    opts: Dict[str, Any], message: str, is_audio: bool
) -> Optional[Dict[str, Any]]:
    """
    Return relaxed yt-dlp options for a retry after a DownloadError, or None when no
    fallback applies. Each fallback is applied at most once, so retries always end.
    """
    if opts.get("writesubtitles") and "subtitle" in message:
        # Subtitle fetch failures (e.g. HTTP 429) should not kill the media download.
        retry = {k: v for k, v in opts.items()
                 if k not in ("writesubtitles", "writeautomaticsub", "subtitleslangs")}
        retry["postprocessors"] = [
            pp for pp in opts["postprocessors"] if pp["key"] != "FFmpegEmbedSubtitle"
        ]
        return retry
    if (not is_audio and opts.get("format") != FALLBACK_VIDEO_FORMAT
            and ("format" in message or "sabr" in message)):
        return {**opts, "format": FALLBACK_VIDEO_FORMAT}
    return None


def perform_download(
    options: DownloadOptions,
    progress_callback: Optional[Callable[[DownloadProgress], None]] = None,
    job_id: str = "cli_task",
    cancel_event: Optional[threading.Event] = None,
) -> Path:
    """
    Download a single video or audio track and return the path of the final file.

    Raises ValueError for invalid options, DownloadCancelled when cancel_event is set,
    and RuntimeError when the download fails.
    """
    if options.mode not in MODES:
        raise ValueError(f"Invalid mode '{options.mode}'.")
    is_audio = options.mode == "audio"
    if is_audio and options.audio_fmt not in AUDIO_FORMATS:
        raise ValueError(f"Unsupported audio format '{options.audio_fmt}'.")
    if not is_audio and options.resolution not in RESOLUTIONS:
        raise ValueError(f"Unsupported resolution '{options.resolution}'.")
    start_s, end_s = validate_time_range(options.start_time, options.end_time)
    trim = start_s is not None or end_s is not None
    cookie_opts = cookie_options(options.cookies)  # raises ValueError for a missing file

    out_dir = resolve_output_dir(options)
    out_dir.mkdir(parents=True, exist_ok=True)

    quality_tag = options.audio_fmt if is_audio else options.resolution
    if trim:
        quality_tag += f"_{_time_tag(start_s, 'start')}-{_time_tag(end_s, 'end')}"

    progress = DownloadProgress(
        job_id=job_id, title=options.title or "Media Download", status="queued"
    )
    temp_files: set[str] = set()

    def emit() -> None:
        if progress_callback:
            progress_callback(progress)

    def check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled("Download cancelled by user")

    def fail(status: str, message: str) -> None:
        progress.status = status
        progress.error_msg = message
        emit()

    emit()
    check_cancel()
    ffmpeg_exe = ensure_ffmpeg()

    def progress_hook(d: Dict[str, Any]) -> None:
        check_cancel()
        title = (d.get("info_dict") or {}).get("title")
        if title:
            progress.title = title
        for key in ("tmpfilename", "filename"):
            if d.get(key):
                temp_files.add(d[key])

        if d.get("status") == "downloading":
            progress.status = "downloading"
            downloaded = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            progress.downloaded_bytes = downloaded
            progress.total_bytes = total
            if total > 0:
                progress.percent = min(round(downloaded / total * 100, 1), 100.0)
            if d.get("speed"):
                progress.speed_str = f"{format_bytes(d['speed'])}/s"
            if d.get("eta") is not None:
                progress.eta_str = format_seconds(d["eta"])
            emit()
        elif d.get("status") == "finished":
            progress.status = "processing"
            progress.percent = 100.0
            progress.eta_str = ""
            emit()

    def postprocessor_hook(d: Dict[str, Any]) -> None:
        check_cancel()
        if d.get("status") == "started" and progress.status != "processing":
            progress.status = "processing"
            emit()

    logger = _YdlLogger()
    ydl_opts: Dict[str, Any] = {
        "ffmpeg_location": ffmpeg_exe,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": options.playlist_item is None,
        "logger": logger,
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "extractor_retries": 3,
        "fragment_retries": 3,
        "retry_sleep_functions": {"http": lambda n: 2 ** n},
        "restrictfilenames": True,
        "windowsfilenames": True,
        # The id keeps generic titles apart ("Video by instagram"); the title is capped
        # in bytes so long Facebook captions stay inside Windows' path limit.
        "outtmpl": str(out_dir / f"%(title).120B_%(id)s_{quality_tag}.%(ext)s"),
        "format": build_format_selector(options.mode, options.resolution),
        **js_runtime_options(),
        **cookie_opts,
    }
    if options.playlist_item is not None:
        ydl_opts["playlist_items"] = str(options.playlist_item)

    if is_audio:
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": options.audio_fmt,
            "preferredquality": "192",
        }]
    else:
        ydl_opts["merge_output_format"] = "mp4"
        ydl_opts["postprocessors"] = [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}]

    if options.subtitles:
        ydl_opts["writesubtitles"] = True
        ydl_opts["writeautomaticsub"] = True
        ydl_opts["subtitleslangs"] = list(dict.fromkeys([options.subtitle_lang, "en"]))
        if not is_audio:
            ydl_opts["postprocessors"].append({"key": "FFmpegEmbedSubtitle"})

    def run(opts: Dict[str, Any]) -> Tuple[Dict[str, Any], yt_dlp.YoutubeDL]:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(options.url, download=True)
        if not info:
            raise DownloadError(logger.errors[-1] if logger.errors else "No information returned")
        if info.get("_type") == "playlist" or "entries" in info:
            if options.playlist_item is None:
                raise ValueError("Playlist URLs must be expanded into individual videos first.")
            entries = [e for e in info.get("entries") or [] if e]
            if not entries:
                raise DownloadError(logger.errors[-1] if logger.errors
                                    else f"Item {options.playlist_item} could not be downloaded")
            info = entries[0]
        return info, ydl

    def cleanup_temp() -> None:
        for name in temp_files:
            for path in (Path(name), Path(f"{name}.part"), Path(f"{name}.ytdl")):
                if path.suffix in (".part", ".ytdl") and path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass

    try:
        attempt_opts = ydl_opts
        while True:
            try:
                info, ydl = run(attempt_opts)
                break
            except DownloadError as err:
                retry_opts = _fallback_opts(attempt_opts, str(err).lower(), is_audio)
                if retry_opts is None:
                    raise
                check_cancel()
                attempt_opts = retry_opts
    except DownloadCancelled:
        cleanup_temp()
        fail("cancelled", "Download cancelled by user")
        raise
    except CookieLoadError as exc:
        message = _cookie_error(options.cookies, logger.errors[-1] if logger.errors else exc)
        fail("error", message)
        raise RuntimeError(message) from exc
    except DownloadError as exc:
        cleanup_temp()
        message = _friendly_error(str(exc), options.cookies)
        fail("error", f"Download failed: {message}")
        raise RuntimeError(message) from exc
    except ValueError as exc:
        fail("error", str(exc))
        raise

    final_file = _locate_output(info, ydl, out_dir)
    if not final_file:
        fail("error", "Output file not found after download.")
        raise FileNotFoundError("Downloaded file could not be located.")

    if trim:
        progress.status = "processing"
        emit()
        if not _trim_media(ffmpeg_exe, final_file, start_s, end_s, is_audio):
            fail("error", "FFmpeg could not trim the requested section.")
            raise RuntimeError("FFmpeg could not trim the requested section.")

    progress.status = "finished"
    progress.percent = 100.0
    progress.output_path = str(final_file)
    emit()
    return final_file


# ---------------------------------------------------------------------------
# File explorer / history helper
# ---------------------------------------------------------------------------

def list_downloaded_media() -> List[Dict[str, Any]]:
    """Scan audio/ and videos/ directories for downloaded files."""
    results = []
    for media_dir, media_type in [(AUDIO_DIR, "audio"), (VIDEOS_DIR, "video")]:
        if not media_dir.exists():
            continue
        for file in media_dir.rglob("*"):
            if not file.is_file() or file.suffix.lower() not in MEDIA_EXTENSIONS:
                continue
            if ".clip.tmp" in file.name:
                continue
            stat = file.stat()
            results.append({
                "name": file.name,
                "rel_path": file.relative_to(BASE_DIR).as_posix() if file.is_relative_to(BASE_DIR) else file.name,
                "media_rel": file.relative_to(media_dir).as_posix(),
                "full_path": str(file),
                "media_type": media_type,
                "size_bytes": stat.st_size,
                "size_str": format_bytes(stat.st_size),
                "modified_time": stat.st_mtime,
                "folder": file.parent.relative_to(media_dir).as_posix() if file.parent != media_dir else None,
            })

    results.sort(key=lambda x: x["modified_time"], reverse=True)
    return results
