# 🎬 YouTube Downloader Pro

A modern, fast, and feature-rich video & audio downloader powered by **`yt-dlp`** and **FFmpeg**: YouTube, Instagram, Facebook, TikTok, X/Twitter, Vimeo and [1000+ other sites](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md). Features both an interactive **Terminal CLI** and a sleek **Web UI Dashboard** with real-time download progress tracking.

---

## 🌟 Highlights

- **Dual-Mode** (both share one engine, `downloader_core.py`):
  - 🖥️ **Modern Web Dashboard**: Zero-setup single-page app (FastAPI + Tailwind CSS + Lucide Icons) with video previews, real-time WebSocket progress bars, cancel buttons, in-browser media player, file deletion and one-click folder opening.
  - 💻 **CLI**: Interactive prompts *or* fully scriptable flags, with a live progress bar.
- **Video & Audio**:
  - 2160p, 1440p, 1080p, 720p, 480p, 360p or auto, merged to MP4 via FFmpeg.
  - Audio extraction to MP3 (192 kbps), M4A (AAC), Opus, WAV or FLAC.
- **Playlists, Shorts & multi-video posts**:
  - Download complete playlists or pick individual videos (web checkboxes, or `--items 1,3,5-7`).
  - Instagram / Facebook carousels work the same way: each item is fetched by its position in the post.
  - Playlists automatically organized into dedicated named folders.
- **Login cookies** for Instagram, private or members-only media (see below).
- **Time Clipping / Trimming**:
  - Download only a section (e.g. `00:01:30` to `00:03:00`). Either bound may be left empty: "from 1:30 to the end" or "from the start to 0:45".
- **Subtitles**: fetch and embed English / auto-generated subtitles (a subtitle failure never blocks the video).
- **Robust Fallbacks**: retries plus automatic format fallback for restricted (SABR) streams.
- **Self-healing setup**: on start the app checks yt-dlp's age, YouTube's JavaScript challenge solver and a JS runtime, installs or updates whatever is missing, and restarts once to load it.

---

## 🚀 Quick Start

### 1. Launch the Web UI

Double-click **`start_web.bat`** on Windows, or run in terminal:

```bash
python app.py                    # opens http://127.0.0.1:8000 in your browser
python app.py --port 9000 --no-browser
```

Alternatively, from the CLI launcher:
```bash
python yt_cli_downloader.py --web
```

---

### 2. Run the CLI

**Interactive** (no arguments):
```bash
python yt_cli_downloader.py
```

**Non-interactive** (handy for scripts):
```bash
# 720p video
python yt_cli_downloader.py "https://www.youtube.com/watch?v=..." --res 720p

# MP3 of a section only
python yt_cli_downloader.py "https://youtu.be/..." --audio mp3 --start 1:30 --end 3:00

# Items 1, 3 and 5–7 of a playlist as M4A, into a custom folder
python yt_cli_downloader.py "https://www.youtube.com/playlist?list=..." --audio m4a --items 1,3,5-7 -o D:/Music
```

| Flag | Meaning |
| --- | --- |
| `--audio [fmt]` | Audio only (`mp3` default; `m4a`, `opus`, `wav`, `flac`) |
| `--res R` | Video resolution (`auto`, `2160p` … `360p`; default `1080p`) |
| `--start T` / `--end T` | Clip range (`SS`, `MM:SS` or `HH:MM:SS`) |
| `--subs` / `--sub-lang xx` | Embed subtitles (video only) |
| `--items 1,3,5-7` | Playlist selection (default: all) |
| `-o DIR` | Custom output folder |
| `--web` | Launch the Web UI |
| `--update` | Upgrade yt-dlp and exit |

| `--cookies-from-browser B` | Use the login of a browser (`firefox`, `edge`, `chrome`, …) |
| `--cookies FILE` | Use a Netscape-format `cookies.txt` instead |

Run `--update` whenever downloads start failing; most breakages are fixed by a newer yt-dlp.

### YouTube "HTTP Error 403: Forbidden"

YouTube now hides its video URLs behind JavaScript challenges. yt-dlp solves them with
**yt-dlp-ejs** plus a **JavaScript runtime** (Deno 2.3+, Node 22+ or Bun 1.2.11+). Without
them, or with an old yt-dlp, downloads fail with HTTP 403. The app handles this itself:

- `requirements.txt` installs `yt-dlp[default,deno]` (solver + a bundled Deno, no PATH setup needed).
- `start_web.bat` upgrades yt-dlp on every launch.
- On start, the CLI and web server upgrade anything missing or a yt-dlp older than 60 days,
  then restart once. The web status bar shows the JS runtime in use, or a ⚠ with what is wrong.

Manual fix: `python -m pip install --upgrade "yt-dlp[default,deno]"`, then restart.

---

## 🔑 Instagram, private posts & login cookies

Public YouTube, TikTok and Facebook videos need no login. Instagram (often), private posts and
members-only media need the cookies of a browser where you are logged in to that site.
In the Web UI pick it under **Login** below the link field; in the CLI use
`--cookies-from-browser firefox` (interactive mode offers it automatically when a site asks for a login).

| Source | Notes on Windows |
| --- | --- |
| **Firefox** | Most reliable: works while Firefox is open. |
| Edge, Brave, Opera… | Close the browser completely first; it locks its cookie database while running. |
| Chrome | Usually fails: Chrome 127+ encrypts cookies so other programs cannot read them. |
| `cookies.txt` | Export with a "Get cookies.txt" browser extension and save it as `cookies.txt` in the app folder (pick *cookies.txt · app folder*), or pass any path with `--cookies`. |

Cookies are your logged-in session: `cookies.txt` is git-ignored, never share it.
The cookie choice is only used locally by yt-dlp to talk to the site you are downloading from.

---

## 🔌 HTTP API (used by the Web UI)

| Method & path | Purpose |
| --- | --- |
| `GET /api/system` | FFmpeg / yt-dlp status and supported options |
| `POST /api/info` | Inspect a video or playlist URL (`cookies`: a browser name or `file`) |
| `POST /api/download` | Queue one or more downloads (validated: mode, resolution, format, time range, cookies, `playlist_item`) |
| `GET /api/jobs` | Current queue |
| `POST /api/jobs/{id}/cancel` | Cancel a queued or running download |
| `DELETE /api/jobs` | Clear finished / failed / cancelled jobs |
| `GET /api/history` | Files in `audio/` and `videos/` |
| `GET` / `DELETE /api/files/{audio\|video}/{path}` | Stream or delete a downloaded file |
| `POST /api/open-folder` | Open a media folder in the file explorer |
| `WS /ws` | Real-time job updates |

The server only listens on `127.0.0.1`, sends no CORS headers (other websites can't call it), and rejects any path outside `audio/` and `videos/`.

---

## 🧪 Tests

```bash
pip install -r requirements-dev.txt
python -m pytest              # fast offline suite (download engine mocked)
python -m pytest --network    # also downloads a real 19-second video from YouTube
```

---

## 📁 File Structure

```text
Youtube-downloader---rizz/
├── app.py                  # FastAPI server, WebSocket manager & task queue
├── downloader_core.py      # Core download engine, metadata extractor & FFmpeg helper
├── yt_cli_downloader.py    # Command-line front-end (interactive + flags)
├── start_web.bat           # 1-click Windows launcher
├── requirements.txt        # Runtime dependencies
├── requirements-dev.txt    # + pytest / httpx for the test suite
├── tests/                  # pytest suite (core, API, CLI, network integration)
├── templates/
│   └── index.html          # Dark-mode SPA frontend
├── audio/                  # Downloaded audio files
├── videos/                 # Downloaded video files
└── bin/                    # Local FFmpeg binary (auto-downloaded if not in PATH)
```

---

## 📦 Requirements

- **Python**: 3.9+ (Tested on Python 3.14)
- **FFmpeg**: Automatically detected from system PATH or auto-downloaded into `bin/`
- Dependencies listed in `requirements.txt`: `yt-dlp[default,deno]`, `fastapi`, `uvicorn[standard]`, `colorama`
- **JavaScript runtime** for YouTube: Deno is installed automatically with yt-dlp; Node 22+ or Bun are used if present
