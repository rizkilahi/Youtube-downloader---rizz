"""Unit tests for downloader_core (no network)."""
import threading

import pytest

import downloader_core as core
from downloader_core import DownloadOptions


# --- formatting -------------------------------------------------------------

@pytest.mark.parametrize("size,expected", [
    (None, "0 B"), (0, "0 B"), (512, "512.0 B"), (2048, "2.0 KB"),
    (5 * 1024 ** 2, "5.0 MB"), (3 * 1024 ** 3, "3.0 GB"),
])
def test_format_bytes(size, expected):
    assert core.format_bytes(size) == expected


@pytest.mark.parametrize("secs,expected", [
    (None, "--:--"), (-1, "--:--"), (0, "00:00"), (59, "00:59"), (90, "01:30"), (3661, "01:01:01"),
])
def test_format_seconds(secs, expected):
    assert core.format_seconds(secs) == expected


def test_format_hms():
    assert core.format_hms(0) == "00:00:00"
    assert core.format_hms(90) == "00:01:30"
    assert core.format_hms(3725.5) == "01:02:05.500"


# --- time parsing -----------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("90", 90), ("1:30", 90), ("01:30", 90), ("1:02:03", 3723), (" 0:05 ", 5), ("1.5", 1.5),
    ("", None), (None, None), ("   ", None),
])
def test_parse_time_valid(text, expected):
    assert core.parse_time(text) == expected


@pytest.mark.parametrize("text", ["abc", "1:2:3:4", "1:75", "-5", "1::2", "1:30x"])
def test_parse_time_invalid(text):
    with pytest.raises(ValueError):
        core.parse_time(text)


def test_normalize_time_always_hms():
    # Regression: "90" used to normalize to "01:30" (MM:SS) rather than HH:MM:SS.
    assert core.normalize_time("90") == "00:01:30"
    assert core.normalize_time("2:05") == "00:02:05"
    assert core.normalize_time("") is None


def test_validate_time_range():
    assert core.validate_time_range("0:10", "0:20") == (10, 20)
    assert core.validate_time_range(None, "20") == (None, 20)
    assert core.validate_time_range("5", None) == (5, None)
    with pytest.raises(ValueError, match="after start"):
        core.validate_time_range("0:20", "0:10")
    with pytest.raises(ValueError):
        core.validate_time_range("0:10", "0:10")


# --- format selector --------------------------------------------------------

def test_format_selector_audio():
    assert core.build_format_selector("audio", "1080p") == "bestaudio/best"


def test_format_selector_auto():
    assert core.build_format_selector("video", "auto") == core.FALLBACK_VIDEO_FORMAT


@pytest.mark.parametrize("res,height", list(core.RESOLUTION_HEIGHTS.items()))
def test_format_selector_every_resolution_is_honoured(res, height):
    # Regression: 1440p/2160p were offered but silently fell back to "auto".
    sel = core.build_format_selector("video", res)
    assert f"height={height}" in sel
    assert sel.endswith(core.FALLBACK_VIDEO_FORMAT)


# --- output dir -------------------------------------------------------------

def test_resolve_output_dir(media_dirs):
    audio, videos = media_dirs
    assert core.resolve_output_dir(DownloadOptions(url="x", mode="video")) == videos
    assert core.resolve_output_dir(DownloadOptions(url="x", mode="audio")) == audio
    pl = core.resolve_output_dir(DownloadOptions(url="x", mode="audio", playlist_folder="My: Mix/2024"))
    assert pl.parent == audio and "/" not in pl.name and ":" not in pl.name


# --- extract_info with a fake YoutubeDL -------------------------------------

class FakeYDL:
    result = None
    last_opts = None

    def __init__(self, opts):
        FakeYDL.last_opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        return FakeYDL.result


def test_extract_info_single_video(monkeypatch):
    FakeYDL.result = {
        "title": "Clip", "duration": 125, "uploader": "Chan", "view_count": 10,
        "webpage_url": "https://youtu.be/abc", "thumbnail": "t.jpg",
        "formats": [{"height": 360}, {"height": 1080}, {"height": None}],
    }
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    info = core.extract_info("https://youtu.be/abc")
    assert not info.is_playlist
    assert info.duration_str == "02:05"
    assert info.available_resolutions == ["auto", "1080p", "720p", "480p", "360p"]


def test_extract_info_playlist_filters_and_uses_flat_mode(monkeypatch):
    FakeYDL.result = {
        "_type": "playlist", "title": "PL", "uploader": "Chan",
        "entries": [
            {"_type": "url", "ie_key": "Youtube", "id": "a1", "title": "One", "duration": 60, "url": "a1",
             "thumbnails": [{"url": "s.jpg"}, {"url": "l.jpg"}]},
            None,
            {"id": "p", "title": "[Private video]"},
            {"id": "d", "title": "[Deleted video]"},
            {"id": "b2", "title": "Two", "duration": None,
             "webpage_url": "https://www.youtube.com/watch?v=b2"},
        ],
    }
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    info = core.extract_info("https://www.youtube.com/playlist?list=X")
    assert FakeYDL.last_opts["extract_flat"] == "in_playlist"  # fast listing
    assert info.is_playlist and info.playlist_count == 2
    first, second = info.entries
    # A bare id in "url" must be turned into a full watch URL.
    assert first["url"] == "https://www.youtube.com/watch?v=a1"
    assert first["thumbnail"] == "l.jpg"
    assert second["index"] == 5 and second["duration"] == 0
    assert first["playlist_item"] is None and second["playlist_item"] is None
    assert info.duration == 60


def test_extract_info_carousel_uses_parent_url_and_index(monkeypatch):
    """Regression: entries without their own page got a made-up youtube.com URL."""
    post = "https://www.instagram.com/p/ABC/"
    FakeYDL.result = {
        "_type": "playlist", "title": "Post by someone", "extractor_key": "Instagram",
        "webpage_url": post,
        "entries": [
            # full entries: "url" is a direct media file, which expires and must not be used
            {"id": "111", "title": "Video 1", "url": "https://scontent.cdninstagram.com/v.mp4"},
            {"id": "222"},  # no title: gets a numbered fallback instead of being dropped
        ],
    }
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    info = core.extract_info(post)
    first, second = info.entries
    assert (first["url"], first["playlist_item"]) == (post, 1)
    assert (second["url"], second["playlist_item"]) == (post, 2)
    assert second["title"] == "Post by someone #2"
    assert "youtube" not in first["url"]


def test_extract_info_carousel_entries_pointing_at_the_post(monkeypatch):
    """Real Instagram carousels give every item the post URL as its webpage_url."""
    post = "https://www.instagram.com/p/BQ0eAlwhDrw/"
    FakeYDL.result = {
        "_type": "playlist", "title": "Post by instagram", "extractor_key": "Instagram",
        "webpage_url": post,
        "entries": [{"id": str(n), "title": f"Video {n}", "webpage_url": post} for n in (1, 2, 3)],
    }
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    info = core.extract_info("https://instagram.com/p/BQ0eAlwhDrw/?igsh=abc")
    assert [(e["url"], e["playlist_item"]) for e in info.entries] == [(post, 1), (post, 2), (post, 3)]


def test_extract_info_flat_url_entry_from_other_site(monkeypatch):
    FakeYDL.result = {
        "_type": "playlist", "title": "Profile", "extractor_key": "TikTokUser",
        "entries": [{"_type": "url", "ie_key": "TikTok", "id": "9",
                     "url": "https://www.tiktok.com/@u/video/9", "title": "Clip"}],
    }
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    (entry,) = core.extract_info("https://www.tiktok.com/@u").entries
    assert entry["url"] == "https://www.tiktok.com/@u/video/9" and entry["playlist_item"] is None


# --- cookies ------------------------------------------------------------------

def test_cookie_options(media_dirs, tmp_path, monkeypatch):
    assert core.cookie_options(None) == {}
    assert core.cookie_options("Firefox") == {"cookiesfrombrowser": ("firefox",)}
    jar = tmp_path / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(core, "COOKIES_FILE", jar)
    assert core.cookie_options("file") == {"cookiefile": str(jar)}
    assert core.cookie_options(str(jar)) == {"cookiefile": str(jar)}
    with pytest.raises(ValueError, match="not found"):
        core.cookie_options(str(tmp_path / "missing.txt"))


def test_cookies_are_passed_to_yt_dlp(monkeypatch):
    FakeYDL.result = {"title": "x", "formats": []}
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    core.extract_info("https://www.instagram.com/reel/x/", cookies="firefox")
    assert FakeYDL.last_opts["cookiesfrombrowser"] == ("firefox",)


def test_login_error_gets_hint(monkeypatch):
    FakeYDL.result = None

    class LoginWall(FakeYDL):
        def extract_info(self, url, download=False):
            FakeYDL.last_opts["logger"].error(
                "ERROR: [Instagram] x: Requested content is not available, rate-limit reached "
                "or login required. Use --cookies-from-browser or --cookies")
            return None

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", LoginWall)
    with pytest.raises(ValueError) as exc:
        core.extract_info("https://www.instagram.com/reel/x/")
    assert "login required" in str(exc.value) and "Cookies" in str(exc.value)
    # With cookies already in use the hint would be noise.
    with pytest.raises(ValueError) as exc:
        core.extract_info("https://www.instagram.com/reel/x/", cookies="firefox")
    assert core.LOGIN_HINT not in str(exc.value)


def test_cookie_load_error_is_reported(media_dirs, monkeypatch):
    class Locked(FakeYDL):
        def __init__(self, opts):
            try:
                raise PermissionError("database is locked")
            except PermissionError:
                raise core.CookieLoadError("failed to load cookies")

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", Locked)
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    with pytest.raises(RuntimeError, match="Close the browser"):
        core.perform_download(DownloadOptions(url="u", cookies="chrome"))
    with pytest.raises(ValueError, match="Close the browser"):
        core.extract_info("u", cookies="chrome")


def test_cookie_failure_reported_as_download_error(media_dirs, monkeypatch):
    """yt-dlp without ignoreerrors wraps cookie failures in a DownloadError."""
    class Encrypted(FakeYDL):
        def extract_info(self, url, download=False):
            raise core.DownloadError("ERROR: ERROR: Failed to decrypt with DPAPI. See ...")

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", Encrypted)
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    with pytest.raises(RuntimeError) as exc:
        core.perform_download(DownloadOptions(url="u", cookies="chrome"))
    msg = str(exc.value)
    assert msg.startswith("Could not read cookies from 'chrome': Failed to decrypt")
    assert "Firefox" in msg and "ERROR:" not in msg


def test_playlist_item_download(media_dirs, monkeypatch):
    _, videos = media_dirs

    class Carousel(FakeYDL):
        def extract_info(self, url, download=False):
            out = videos / "Video_2_1080p.mp4"
            out.write_bytes(b"x" * 2048)
            return {"_type": "playlist", "entries": [
                {"title": "Video 2", "requested_downloads": [{"filepath": str(out)}]}]}

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", Carousel)
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    path = core.perform_download(DownloadOptions(url="https://www.instagram.com/p/ABC/", playlist_item=2))
    assert path.name == "Video_2_1080p.mp4"
    assert FakeYDL.last_opts["playlist_items"] == "2" and FakeYDL.last_opts["noplaylist"] is False


def test_extract_info_failure_raises(monkeypatch):
    FakeYDL.result = None
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    with pytest.raises(ValueError):
        core.extract_info("https://youtu.be/nope")


# --- perform_download validation & cancellation ------------------------------

def test_perform_download_rejects_bad_options(media_dirs):
    with pytest.raises(ValueError):
        core.perform_download(DownloadOptions(url="x", mode="gif"))
    with pytest.raises(ValueError):
        core.perform_download(DownloadOptions(url="x", mode="audio", audio_fmt="aiff"))
    with pytest.raises(ValueError):
        core.perform_download(DownloadOptions(url="x", resolution="999p"))
    with pytest.raises(ValueError):
        core.perform_download(DownloadOptions(url="x", start_time="0:30", end_time="0:10"))


def test_perform_download_cancelled_before_start(media_dirs, monkeypatch):
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: pytest.fail("should not reach ffmpeg"))
    ev = threading.Event()
    ev.set()
    with pytest.raises(core.DownloadCancelled):
        core.perform_download(DownloadOptions(url="x"), cancel_event=ev)


def test_perform_download_falls_back_on_format_error(media_dirs, monkeypatch):
    """Regression: with ignoreerrors=True the format fallback could never trigger."""
    audio, videos = media_dirs
    calls = []

    class FailingThenOk(FakeYDL):
        def extract_info(self, url, download=False):
            calls.append(self.opts["format"])
            if len(calls) == 1:
                raise core.DownloadError("ERROR: Requested format is not available")
            out = videos / "Clip_720p.mp4"
            out.write_bytes(b"x" * 2048)
            return {"title": "Clip", "requested_downloads": [{"filepath": str(out)}]}

        def __init__(self, opts):
            self.opts = opts

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FailingThenOk)
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    statuses = []
    path = core.perform_download(
        DownloadOptions(url="https://youtu.be/x", resolution="720p", title="Clip"),
        progress_callback=lambda p: statuses.append(p.status),
    )
    assert path.name == "Clip_720p.mp4"
    assert calls[0] != calls[1] and calls[1] == core.FALLBACK_VIDEO_FORMAT
    assert statuses[0] == "queued" and statuses[-1] == "finished"


def test_perform_download_reports_error(media_dirs, monkeypatch):
    class AlwaysFails(FakeYDL):
        def extract_info(self, url, download=False):
            raise core.DownloadError("ERROR: Video unavailable")

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", AlwaysFails)
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    seen = []
    with pytest.raises(RuntimeError, match="Video unavailable"):
        core.perform_download(DownloadOptions(url="x", mode="audio"),
                              progress_callback=lambda p: seen.append((p.status, p.error_msg)))
    assert seen[-1][0] == "error" and "Video unavailable" in seen[-1][1]


# --- console safety ----------------------------------------------------------

def test_make_console_safe_on_cp1252(tmp_path):
    """Regression: the server crashed on startup printing emoji to a cp1252 stdout."""
    import os
    import subprocess
    import sys

    code = "import downloader_core as c; c.make_console_safe(); print('\\U0001f680 ok')"
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    out = subprocess.run([sys.executable, "-c", code], cwd=core.BASE_DIR, env=env,
                         capture_output=True)
    assert out.returncode == 0, out.stderr.decode(errors="replace")
    assert b"ok" in out.stdout


# --- history ----------------------------------------------------------------

def test_list_downloaded_media(media_dirs):
    audio, videos = media_dirs
    (audio / "song_mp3.mp3").write_bytes(b"a" * 10)
    (audio / "My_Playlist").mkdir()
    (audio / "My_Playlist" / "track.m4a").write_bytes(b"b" * 20)
    (videos / "clip.mp4").write_bytes(b"c" * 30)
    (videos / "notes.txt").write_text("ignored")
    (videos / "clip.clip.tmp.mp4").write_bytes(b"tmp")

    files = core.list_downloaded_media()
    by_name = {f["name"]: f for f in files}
    assert set(by_name) == {"song_mp3.mp3", "track.m4a", "clip.mp4"}
    assert by_name["track.m4a"]["folder"] == "My_Playlist"
    assert by_name["track.m4a"]["media_rel"] == "My_Playlist/track.m4a"
    assert by_name["clip.mp4"]["media_type"] == "video"
    assert by_name["song_mp3.mp3"]["folder"] is None


# --- retry fallbacks ----------------------------------------------------------

def test_fallbacks_chain_subtitles_then_format(media_dirs, monkeypatch):
    """A subtitle failure followed by a format failure must try both fallbacks."""
    _, videos = media_dirs
    calls = []

    class Flaky(FakeYDL):
        def __init__(self, opts):
            self.opts = opts

        def extract_info(self, url, download=False):
            calls.append((self.opts["format"], bool(self.opts.get("writesubtitles"))))
            if len(calls) == 1:
                raise core.DownloadError("ERROR: Unable to download video subtitles: HTTP 429")
            if len(calls) == 2:
                raise core.DownloadError("ERROR: Requested format is not available")
            out = videos / "Clip_720p.mp4"
            out.write_bytes(b"x" * 2048)
            return {"title": "Clip", "requested_downloads": [{"filepath": str(out)}]}

    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", Flaky)
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    path = core.perform_download(DownloadOptions(url="u", resolution="720p", subtitles=True))
    assert path.name == "Clip_720p.mp4"
    assert calls[0][1] is True and calls[1][1] is False
    assert calls[2] == (core.FALLBACK_VIDEO_FORMAT, False)


def test_fallback_not_repeated():
    opts = {"format": core.FALLBACK_VIDEO_FORMAT, "postprocessors": []}
    # "auto" already uses the fallback format: retrying would only repeat the same failure.
    assert core._fallback_opts(opts, "requested format is not available", is_audio=False) is None
    assert core._fallback_opts({"format": "x"}, "format", is_audio=True) is None
    assert core._fallback_opts({"format": "x"}, "video unavailable", is_audio=False) is None


def test_error_messages_are_cleaned():
    raw = ("\x1b[0;31mERROR:\x1b[0m [Site] abc: Unable to download webpage: [SSL: "
           "CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, certificate "
           "is not valid for 'www.example.com'. (_ssl.c:1082); please report this issue on "
           "https://github.com/yt-dlp/yt-dlp/issues?q= , filling out the appropriate issue "
           "template. Confirm you are on the latest version using yt-dlp -U")
    msg = core._friendly_error(raw, cookies=None)
    assert msg.startswith("[Site] abc: Unable to download webpage")
    assert "\x1b" not in msg and "please report" not in msg and "yt-dlp -U" not in msg
    assert msg.endswith(core.NETWORK_BLOCK_HINT)
    assert core._friendly_error("\x1b[0;31mERROR:\x1b[0m Video unavailable", None) == "Video unavailable"


# --- dependencies: JS runtime, solver, yt-dlp freshness ----------------------------

@pytest.fixture
def fresh_runtime_cache():
    core.reset_js_runtime_cache()
    yield
    core.reset_js_runtime_cache()


def test_find_js_runtime_prefers_supported_versions(monkeypatch, fresh_runtime_cache):
    paths = {"deno": [], "node": ["C:/old/node.exe", "C:/new/node.exe"], "bun": ["bun"]}
    versions = {"C:/old/node.exe": (20, 11, 0), "C:/new/node.exe": (24, 1, 0), "bun": (1, 3, 0)}
    monkeypatch.setattr(core, "_runtime_candidates", lambda name: paths[name])
    monkeypatch.setattr(core, "_runtime_version", lambda path, pattern: versions.get(path))
    # Node 20 is below yt-dlp's minimum (22) and must be skipped.
    assert core.find_js_runtime() == {"name": "node", "path": "C:/new/node.exe", "version": "24.1.0"}


def test_find_js_runtime_none(monkeypatch, fresh_runtime_cache):
    monkeypatch.setattr(core, "_runtime_candidates", lambda name: [])
    assert core.find_js_runtime() is None


def test_js_runtime_options(monkeypatch):
    monkeypatch.setattr(core, "find_js_runtime", lambda: {"name": "deno", "path": "D:/deno.exe", "version": "2.9"})
    monkeypatch.setattr(core, "has_ejs", lambda: True)
    assert core.js_runtime_options() == {"js_runtimes": {"deno": {"path": "D:/deno.exe"}}}
    monkeypatch.setattr(core, "find_js_runtime", lambda: None)
    monkeypatch.setattr(core, "has_ejs", lambda: False)
    # Without the solver package, yt-dlp may fetch it from its official GitHub.
    assert core.js_runtime_options() == {"remote_components": ["ejs:github"]}


def test_download_options_use_js_runtime_and_no_forced_user_agent(media_dirs, monkeypatch):
    """Regression: a stale forced Chrome UA is a classic cause of YouTube HTTP 403."""
    monkeypatch.setattr(core, "js_runtime_options", lambda: {"js_runtimes": {"node": {"path": "n"}}})
    monkeypatch.setattr(core, "ensure_ffmpeg", lambda: "ffmpeg")
    FakeYDL.result = None
    monkeypatch.setattr(core.yt_dlp, "YoutubeDL", FakeYDL)
    with pytest.raises(RuntimeError):
        core.perform_download(DownloadOptions(url="u"))
    assert "user_agent" not in FakeYDL.last_opts
    assert FakeYDL.last_opts["js_runtimes"] == {"node": {"path": "n"}}
    with pytest.raises(ValueError):
        core.extract_info("u")
    assert FakeYDL.last_opts["js_runtimes"] == {"node": {"path": "n"}}


def _healthy(monkeypatch, version="2026.12.12", today=(2026, 12, 25)):
    from datetime import date as real_date

    class FakeDate(real_date):
        @classmethod
        def today(cls):
            return real_date(*today)

    monkeypatch.setattr(core, "date", FakeDate)
    monkeypatch.setattr(core.yt_dlp.version, "__version__", version)
    monkeypatch.setattr(core, "_installed_yt_dlp_version", lambda: version)
    monkeypatch.setattr(core, "find_js_runtime", lambda: {"name": "deno", "path": "d", "version": "2.9"})
    monkeypatch.setattr(core, "has_ejs", lambda: True)
    monkeypatch.setattr(core, "find_ffmpeg", lambda: "ffmpeg")


def test_dependency_status_healthy(monkeypatch):
    _healthy(monkeypatch)
    st = core.dependency_status()
    assert st["ok"] and st["problems"] == [] and st["yt_dlp"]["age_days"] == 13


def test_dependency_status_reports_problems(monkeypatch):
    _healthy(monkeypatch, version="2026.08.19")
    monkeypatch.setattr(core, "find_js_runtime", lambda: None)
    monkeypatch.setattr(core, "has_ejs", lambda: False)
    st = core.dependency_status()
    assert st["yt_dlp"]["outdated"] and not st["ok"]
    text = " ".join(st["problems"])
    assert "days old" in text and "JavaScript runtime" in text and "yt-dlp-ejs" in text


def test_ensure_dependencies_updates_only_when_needed(monkeypatch):
    _healthy(monkeypatch)
    calls = []
    monkeypatch.setattr(core, "update_yt_dlp", lambda: calls.append(1) or True)
    core.ensure_dependencies(log=lambda m: None)
    assert calls == []  # healthy: no pip run
    monkeypatch.setattr(core, "find_js_runtime", lambda: None)
    core.ensure_dependencies(log=lambda m: None)
    assert calls == [1]
    core.ensure_dependencies(auto_install=False, log=lambda m: None)
    assert calls == [1]


def test_prepare_environment_restarts_once_after_update(monkeypatch):
    _healthy(monkeypatch)
    monkeypatch.setattr(core, "_installed_yt_dlp_version", lambda: "2026.12.20")  # pip upgraded
    monkeypatch.delenv("YTDL_RESTARTED", raising=False)
    launched = []
    monkeypatch.setattr(core.subprocess, "call", lambda cmd, env=None: launched.append(env) or 0)
    with pytest.raises(SystemExit):
        core.prepare_environment(log=lambda m: None)
    assert launched[0]["YTDL_RESTARTED"] == "1"
    # The restarted child never restarts again (no loop), it only warns.
    monkeypatch.setenv("YTDL_RESTARTED", "1")
    logs = []
    core.prepare_environment(log=logs.append)
    assert len(launched) == 1 and any("restart" in m for m in logs)


def test_forbidden_error_gets_update_hint():
    msg = core._friendly_error("ERROR: unable to download video data: HTTP Error 403: Forbidden", None)
    assert msg.startswith("unable to download video data") and msg.endswith(core.FORBIDDEN_HINT)


def test_restart_not_triggered_by_version_spelling(monkeypatch):
    """Regression: pip's "2026.8.19" vs yt-dlp's "2026.08.19" looked like an upgrade."""
    _healthy(monkeypatch, version="2026.12.02")
    monkeypatch.setattr(core, "_installed_yt_dlp_version", lambda: "2026.12.2")
    assert core.dependency_status()["restart_required"] is False
    monkeypatch.setattr(core, "_installed_yt_dlp_version", lambda: "2026.12.12")
    assert core.dependency_status()["restart_required"] is True
