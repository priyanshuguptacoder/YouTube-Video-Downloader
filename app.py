from flask import Flask, render_template, request, jsonify, send_file
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

import os
import uuid
import threading
import zipfile
import shutil
import re
import logging
import time
import copy
from concurrent.futures import ThreadPoolExecutor, as_completed


# ============================================================
# APP
# ============================================================

app = Flask(__name__)


# ============================================================
# DIRECTORIES
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DOWNLOADS_DIR = os.path.join(
    BASE_DIR,
    "downloads"
)

COOKIES_FILE = os.path.join(
    BASE_DIR,
    "cookies.txt"
)

ALLOWED_COOKIE_BROWSERS = {
    "chrome",
    "safari",
    "firefox",
    "brave",
    "edge",
    "chromium",
    "opera",
    "vivaldi",
}

os.makedirs(DOWNLOADS_DIR, exist_ok=True)


# ============================================================
# LOGGING
# ============================================================

# Disable Flask request logging.
# The browser polls /api/status repeatedly, so otherwise
# the terminal gets spammed every second.
logging.getLogger("werkzeug").setLevel(logging.ERROR)


# ============================================================
# JOB STORAGE
# ============================================================

jobs = {}

jobs_lock = threading.Lock()
cookie_init_lock = threading.Lock()

INFO_CACHE = {}
INFO_CACHE_LOCK = threading.Lock()
INFO_CACHE_TTL = 300
MAX_PARALLEL_VIDEOS = 3


# ============================================================
# CANCELLATION EXCEPTION
# ============================================================

class DownloadCancelled(Exception):
    pass


# ============================================================
# SAFE FILE NAME
# ============================================================

def safe_filename(name):

    if not name:
        return "video"

    name = re.sub(
        r'[\\/:*?"<>|]',
        "_",
        name
    )

    name = re.sub(
        r"\s+",
        " ",
        name
    )

    name = name.strip()

    return name[:200] if name else "video"


# ============================================================
# HELPERS: EXECUTABLES & ERROR FORMATTING
# ============================================================

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def find_executable(name, extra_dirs=()):

    found = shutil.which(name)

    if found:
        return found

    search_dirs = [
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.deno/bin"),
        *extra_dirs,
    ]

    for directory in search_dirs:
        candidate = os.path.join(directory, name)

        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    return None


def get_js_runtimes():

    runtimes = {}

    deno_path = find_executable("deno")
    if deno_path:
        runtimes["deno"] = {"path": deno_path}

    node_path = find_executable("node")
    if node_path:
        runtimes["node"] = {"path": node_path}

    if not runtimes:
        runtimes["deno"] = {}

    return runtimes


def clean_error_message(error):

    message = ANSI_ESCAPE_RE.sub("", str(error or "")).strip()

    if message.startswith("ERROR:"):
        message = message[len("ERROR:"):].strip()

    return message or "Download failed."


def is_forbidden_error(error):

    text = clean_error_message(error).lower()

    return "403" in text or "forbidden" in text


def is_bot_check_error(error):

    text = clean_error_message(error).lower()

    return (
        "sign in to confirm" in text
        or "not a bot" in text
        or "login_required" in text
        or "use --cookies" in text
    )


def resolve_cookie_mode(raw_mode):

    mode = str(raw_mode or "none").strip().lower()

    if mode == "cookies_file" or mode in ALLOWED_COOKIE_BROWSERS:
        return mode

    return "none"


def validate_cookie_mode(cookie_mode):

    if cookie_mode == "cookies_file" and not os.path.isfile(COOKIES_FILE):
        raise ValueError(
            "No cookies.txt file is saved yet. Upload a cookies.txt file or choose a browser."
        )


def format_user_error(error, cookie_mode="none"):

    message = clean_error_message(error)

    if is_bot_check_error(error):
        if cookie_mode == "none":
            return (
                f"{message} — Choose your browser or upload a cookies.txt file "
                "under YouTube Cookies above, then try again."
            )

        return (
            f"{message} — Try exporting a fresh cookies.txt from an active "
            "logged-in YouTube session or selecting a different browser."
        )

    if is_forbidden_error(error):
        return (
            f"{message} "
            "(Try updating yt-dlp in venv if YouTube changed its stream protection.)"
        )

    return message


def list_completed_files(job_dir):

    completed = []

    if not job_dir or not os.path.exists(job_dir):
        return completed

    for root, _, files in os.walk(job_dir):
        for filename in files:
            if (
                filename.endswith(".part")
                or filename.endswith(".ytdl")
                or ".part-Frag" in filename
            ):
                continue

            completed.append(os.path.join(root, filename))

    return completed


def cleanup_partial_files(job_dir):

    if not job_dir or not os.path.exists(job_dir):
        return

    for root, _, files in os.walk(job_dir):
        for filename in files:
            if (
                filename.endswith(".part")
                or filename.endswith(".ytdl")
                or ".part-Frag" in filename
            ):
                try:
                    os.remove(os.path.join(root, filename))
                except OSError:
                    pass


# ============================================================
# YT-DLP COMMON OPTIONS
# ============================================================

def base_ydl_options(cookie_mode="none"):

    cookie_mode = resolve_cookie_mode(cookie_mode)

    options = {
        # Keep terminal clean and omit ANSI escape sequences in errors
        "quiet": True,
        "no_warnings": True,
        "color": {
            "stdout": "never",
            "stderr": "never",
        },

        # Retry
        "retries": 10,
        "fragment_retries": 10,
        "extractor_retries": 5,

        # Continue partial downloads
        "continuedl": True,

        # Network timeout
        "socket_timeout": 30,

        # Moderate concurrency to avoid YouTube CDN 403 rate-limiting
        "concurrent_fragment_downloads": 16,
        "http_chunk_size": 10485760,
        "buffersize": 65536,

        # Do not overwrite finished files
        "overwrites": False,

        # Use available JS runtimes and allow updated challenge solver scripts
        "js_runtimes": get_js_runtimes(),
        "remote_components": ["ejs:github"],
    }

    if cookie_mode == "cookies_file" and os.path.isfile(COOKIES_FILE):
        options["cookiefile"] = COOKIES_FILE
    elif cookie_mode in ALLOWED_COOKIE_BROWSERS:
        options["cookiesfrombrowser"] = (cookie_mode,)

    ffmpeg_path = find_executable("ffmpeg")
    if ffmpeg_path:
        options["ffmpeg_location"] = ffmpeg_path

    return options


# ============================================================
# CHECK PLAYLIST
# ============================================================

def is_playlist_url(url):

    return "list=" in url


# ============================================================
# GET YOUTUBE INFORMATION
# ============================================================

def get_youtube_info(url, cookie_mode="none"):

    cookie_mode = resolve_cookie_mode(cookie_mode)
    validate_cookie_mode(cookie_mode)

    cache_key = (url, cookie_mode)
    now = time.monotonic()

    with INFO_CACHE_LOCK:
        cached = INFO_CACHE.get(cache_key)
        if cached and (now - cached[0]) < INFO_CACHE_TTL:
            return copy.deepcopy(cached[1])

    options = base_ydl_options(cookie_mode)

    options.update({
        "skip_download": True,
        "extract_flat": True,
        "noplaylist": not is_playlist_url(url),
    })

    with cookie_init_lock:
        ydl = YoutubeDL(options)

    with ydl:
        info = ydl.extract_info(
            url,
            download=False
        )

    # --------------------------------------------------------
    # SINGLE VIDEO
    # --------------------------------------------------------

    if info.get("_type") != "playlist":

        title = info.get(
            "title",
            "YouTube Video"
        )

        result = {
            "type": "video",
            "title": title,
            "total": 1,
            "videos": [
                {
                    "index": 1,
                    "title": title,
                    "url": url
                }
            ]
        }

        with INFO_CACHE_LOCK:
            if len(INFO_CACHE) > 50:
                INFO_CACHE.clear()
            INFO_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))

        return result

    # --------------------------------------------------------
    # PLAYLIST
    # --------------------------------------------------------

    videos = []

    entries = info.get(
        "entries",
        []
    )

    for index, entry in enumerate(
        entries,
        start=1
    ):

        if not entry:
            continue

        video_url = entry.get(
            "webpage_url"
        )

        if not video_url:

            video_id = entry.get("id")

            if video_id:

                video_url = (
                    "https://www.youtube.com/watch?v="
                    + video_id
                )

        if not video_url:
            continue

        videos.append({
            "index": index,
            "title": entry.get(
                "title",
                f"Video {index}"
            ),
            "url": video_url
        })

    result = {
        "type": "playlist",
        "title": info.get(
            "title",
            "YouTube Playlist"
        ),
        "total": len(videos),
        "videos": videos
    }

    with INFO_CACHE_LOCK:
        if len(INFO_CACHE) > 50:
            INFO_CACHE.clear()
        INFO_CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))

    return result


# ============================================================
# UPDATE JOB
# ============================================================

def update_job(job_id, **values):

    with jobs_lock:

        job = jobs.get(job_id)

        if job:

            job.update(values)


# ============================================================
# GET JOB
# ============================================================

def get_job(job_id):

    with jobs_lock:

        return jobs.get(job_id)


def update_video_progress(job_id, video_number, total_videos, video_percent, current_title):

    with jobs_lock:

        job = jobs.get(job_id)

        if not job:
            return

        progress_map = job.setdefault("video_progress", {})
        progress_map[video_number] = max(0.0, min(100.0, float(video_percent)))

        overall = sum(progress_map.values()) / max(1, total_videos)
        completed_so_far = job.get("completedCount", 0)

        job["percentage"] = round(min(99.0, overall), 1)
        job["current"] = max(completed_so_far, len(progress_map))
        job["total"] = total_videos
        job["currentTitle"] = current_title


# ============================================================
# PROGRESS HOOK
# ============================================================

def make_progress_hook(job_id, video_number, total_videos):

    def progress_hook(data):

        job = get_job(job_id)

        if not job:
            raise DownloadCancelled()

        # ----------------------------------------------------
        # CANCELLATION CHECK
        # ----------------------------------------------------

        if job.get("cancel_requested"):

            raise DownloadCancelled(
                "Download cancelled by user."
            )

        # ----------------------------------------------------
        # DOWNLOAD STATUS
        # ----------------------------------------------------

        status = data.get("status")

        if status == "downloading":

            downloaded = data.get(
                "downloaded_bytes",
                0
            )

            total_bytes = data.get(
                "total_bytes"
            ) or data.get(
                "total_bytes_estimate"
            )

            if total_bytes:

                video_percent = (
                    downloaded /
                    total_bytes
                ) * 100

            else:

                video_percent = 0.0

            title = data.get(
                "info_dict",
                {}
            ).get(
                "title",
                "Downloading..."
            )

            update_video_progress(
                job_id,
                video_number,
                total_videos,
                video_percent,
                title
            )

        elif status == "finished":

            title = data.get(
                "info_dict",
                {}
            ).get(
                "title",
                "Processing..."
            )

            update_video_progress(
                job_id,
                video_number,
                total_videos,
                100.0,
                "Processing: " + title
            )

    return progress_hook


# ============================================================
# POSTPROCESSOR HOOK
# ============================================================

def make_postprocessor_hook(job_id):

    def postprocessor_hook(data):

        job = get_job(job_id)

        if not job:
            raise DownloadCancelled()

        if job.get("cancel_requested"):

            raise DownloadCancelled(
                "Download cancelled by user."
            )

    return postprocessor_hook


# ============================================================
# DOWNLOAD ONE VIDEO
# ============================================================

def download_video(
    job_id,
    video_url,
    job_dir,
    quality,
    video_number,
    total_videos,
    cookie_mode="none"
):

    job = get_job(job_id)

    if not job:
        raise DownloadCancelled()

    if job.get("cancel_requested"):
        raise DownloadCancelled()

    # --------------------------------------------------------
    # FORMAT
    # --------------------------------------------------------

    if quality == "best":

        format_selector = (
            "bestvideo+bestaudio/best"
        )

    else:

        try:
            height = int(quality)
        except ValueError:
            height = 1080

        format_selector = (
            f"bestvideo[height<={height}]"
            f"+bestaudio/"
            f"best[height<={height}]/"
            f"best"
        )

    # --------------------------------------------------------
    # OUTPUT TEMPLATE
    # --------------------------------------------------------

    if total_videos > 1:
        filename_template = f"{video_number:03d} - %(title)s.%(ext)s"
    else:
        filename_template = "%(title)s.%(ext)s"

    output_template = os.path.join(
        job_dir,
        filename_template
    )

    # --------------------------------------------------------
    # YT-DLP OPTIONS & FALLBACKS FOR 403 FORBIDDEN
    # --------------------------------------------------------

    base_options = {
        "format": format_selector,
        "outtmpl": output_template,

        # Merge video + audio
        "merge_output_format": "mp4",

        # Hooks
        "progress_hooks": [
            make_progress_hook(
                job_id,
                video_number,
                total_videos
            )
        ],
        "postprocessor_hooks": [
            make_postprocessor_hook(
                job_id
            )
        ],

        # Keep temporary files until yt-dlp
        # has safely completed its operation.
        "keepvideo": False,

        # Do not remove partial files ourselves.
        "nopart": False,
    }

    attempt_overrides = [
        {},
        {
            # Retry over IPv4 without cached sigfuncs or concurrent burst
            "source_address": "0.0.0.0",
            "cachedir": False,
            "concurrent_fragment_downloads": 1,
            "http_chunk_size": None,
            "continuedl": False,
        },
        {
            # Fallback to alternative YouTube player clients over IPv4
            "source_address": "0.0.0.0",
            "cachedir": False,
            "concurrent_fragment_downloads": 1,
            "http_chunk_size": None,
            "continuedl": False,
            "extractor_args": {
                "youtube": {
                    "player_client": ["web_safari", "tv", "web"]
                }
            },
        },
    ]

    last_error = None

    for attempt_index, overrides in enumerate(attempt_overrides):

        job = get_job(job_id)

        if not job:
            raise DownloadCancelled()

        if job.get("cancel_requested"):
            raise DownloadCancelled("Download cancelled by user.")

        options = base_ydl_options(cookie_mode)
        options.update(base_options)
        options.update(overrides)

        try:
            with cookie_init_lock:
                ydl = YoutubeDL(options)

            with ydl:
                ydl.download([video_url])
            return

        except DownloadCancelled:
            raise

        except DownloadError as error:
            last_error = error

            if (
                is_bot_check_error(error)
                or not is_forbidden_error(error)
                or attempt_index == len(attempt_overrides) - 1
            ):
                raise

            cleanup_partial_files(job_dir)

    if last_error:
        raise last_error


# ============================================================
# CREATE ZIP
# ============================================================

def create_zip(job_id, job_dir):

    zip_path = os.path.join(
        DOWNLOADS_DIR,
        f"youtube-videos-{job_id}.zip"
    )

    # Remove old ZIP if somehow present
    if os.path.exists(zip_path):

        try:
            os.remove(zip_path)
        except OSError:
            pass

    # Use ZIP_STORED because MP4/WebM media streams are already compressed;
    # skipping deflate makes multi-GB ZIP creation orders of magnitude faster.
    with zipfile.ZipFile(
        zip_path,
        "w",
        zipfile.ZIP_STORED
    ) as zip_file:

        used_names = set()

        for file_path in sorted(list_completed_files(job_dir)):

            arcname = os.path.basename(file_path)

            if arcname in used_names:
                stem, ext = os.path.splitext(arcname)
                counter = 2
                while f"{stem} ({counter}){ext}" in used_names:
                    counter += 1
                arcname = f"{stem} ({counter}){ext}"

            used_names.add(arcname)

            zip_file.write(
                file_path,
                arcname
            )

    return zip_path


# ============================================================
# CLEAN JOB DIRECTORY
# ============================================================

def delete_job_directory(job_dir):

    if not job_dir:
        return

    if not os.path.exists(job_dir):
        return

    try:

        shutil.rmtree(
            job_dir,
            ignore_errors=True
        )

    except Exception:
        pass


# ============================================================
# DOWNLOAD WORKER
# ============================================================

def download_worker(
    job_id,
    videos,
    quality,
    cookie_mode="none"
):

    job = get_job(job_id)

    if not job:
        return

    job_dir = job["job_dir"]

    try:

        # ----------------------------------------------------
        # DOWNLOAD VIDEOS (IN PARALLEL FOR PLAYLISTS)
        # ----------------------------------------------------

        total_videos = len(videos)
        failed_videos = []
        stopped_early_reason = None
        stop_event = threading.Event()
        state_lock = threading.Lock()

        def run_one(position, video):

            if stop_event.is_set():
                return

            job_snapshot = get_job(job_id)

            if not job_snapshot or job_snapshot.get("cancel_requested"):
                raise DownloadCancelled("Download cancelled by user.")

            video_title = video.get(
                "title",
                f"Video {position}"
            )

            video_dir = os.path.join(job_dir, f"{position:03d}")
            os.makedirs(video_dir, exist_ok=True)

            update_video_progress(
                job_id,
                position,
                total_videos,
                0.0,
                video_title
            )

            try:
                download_video(
                    job_id=job_id,
                    video_url=video["url"],
                    job_dir=video_dir,
                    quality=quality,
                    video_number=position,
                    total_videos=total_videos,
                    cookie_mode=cookie_mode
                )

                with jobs_lock:
                    current_job = jobs.get(job_id)
                    if current_job:
                        current_job["completedCount"] = (
                            current_job.get("completedCount", 0) + 1
                        )

            except DownloadCancelled:
                stop_event.set()
                raise

            except DownloadError as error:
                cleanup_partial_files(video_dir)

                error_text = format_user_error(error, cookie_mode)

                with state_lock:
                    failed_videos.append({
                        "index": position,
                        "title": video_title,
                        "error": error_text,
                    })

                if is_bot_check_error(error):
                    with state_lock:
                        nonlocal stopped_early_reason
                        if not stopped_early_reason:
                            stopped_early_reason = error_text
                    stop_event.set()

        max_workers = max(1, min(MAX_PARALLEL_VIDEOS, total_videos))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(run_one, position, video): position
                for position, video in enumerate(videos, start=1)
            }

            for future in as_completed(futures):
                exc = future.exception()

                if isinstance(exc, DownloadCancelled):
                    stop_event.set()
                    for pending in futures:
                        pending.cancel()
                    raise exc

                if stop_event.is_set():
                    for pending in futures:
                        pending.cancel()

                if exc is not None:
                    raise exc

            job = get_job(job_id)

            if not job or job.get("cancel_requested"):
                raise DownloadCancelled()

        failed_videos.sort(key=lambda item: item["index"])

        # ----------------------------------------------------
        # CHECK IF ANY VIDEOS WERE SAVED
        # ----------------------------------------------------

        completed_files = list_completed_files(job_dir)
        completed_count = len(completed_files)

        if completed_count == 0:
            if failed_videos:
                raise DownloadError(failed_videos[-1]["error"])

            raise DownloadError("No videos could be downloaded.")

        # ----------------------------------------------------
        # CREATE ZIP WITH ALL DOWNLOADED VIDEOS
        # ----------------------------------------------------

        update_job(
            job_id,
            percentage=99,
            current=completed_count,
            total=total_videos,
            currentTitle="Creating ZIP..."
        )

        zip_path = create_zip(
            job_id,
            job_dir
        )

        warning_message = None

        if failed_videos:
            if stopped_early_reason:
                first_failed = failed_videos[0]
                warning_message = (
                    f"Saved {completed_count} of {total_videos} videos into ZIP. "
                    f"Stopped at video #{first_failed['index']} ({first_failed['title']}): "
                    f"{stopped_early_reason}"
                )
            else:
                failed_count = len(failed_videos)
                warning_message = (
                    f"Saved {completed_count} of {total_videos} videos into ZIP "
                    f"({failed_count} failed: {failed_videos[0]['error']})."
                )

        # ----------------------------------------------------
        # COMPLETED
        # ----------------------------------------------------

        update_job(
            job_id,
            status="completed",
            percentage=100,
            current=completed_count,
            total=total_videos,
            completedCount=completed_count,
            failedCount=len(failed_videos),
            warning=warning_message,
            currentTitle=(
                "Partial download saved"
                if warning_message
                else "Download complete"
            ),
            zip_path=zip_path
        )

        # ----------------------------------------------------
        # DELETE TEMP JOB DIRECTORY
        # ----------------------------------------------------

        # Important:
        # yt-dlp is completely finished before this happens.
        delete_job_directory(
            job_dir
        )

    except DownloadCancelled:

        # ----------------------------------------------------
        # CANCELLATION
        # ----------------------------------------------------

        update_job(
            job_id,
            status="cancelled",
            percentage=0,
            currentTitle="Download cancelled"
        )

        # ----------------------------------------------------
        # NOW IT IS SAFE TO DELETE FILES
        # ----------------------------------------------------

        delete_job_directory(
            job_dir
        )

        # Delete ZIP if one somehow exists
        zip_path = os.path.join(
            DOWNLOADS_DIR,
            f"youtube-videos-{job_id}.zip"
        )

        if os.path.exists(zip_path):

            try:
                os.remove(zip_path)
            except OSError:
                pass

    except DownloadError as error:

        # ----------------------------------------------------
        # YT-DLP ERROR
        # ----------------------------------------------------

        error_message = format_user_error(error, cookie_mode)

        update_job(
            job_id,
            status="error",
            error=error_message,
            currentTitle="Download failed"
        )

        # Clean only after yt-dlp has stopped
        delete_job_directory(
            job_dir
        )

        zip_path = os.path.join(
            DOWNLOADS_DIR,
            f"youtube-videos-{job_id}.zip"
        )

        if os.path.exists(zip_path):

            try:
                os.remove(zip_path)
            except OSError:
                pass

    except Exception as error:

        # ----------------------------------------------------
        # UNKNOWN ERROR
        # ----------------------------------------------------

        update_job(
            job_id,
            status="error",
            error=clean_error_message(error),
            currentTitle="Download failed"
        )

        # Cleanup AFTER worker has stopped
        delete_job_directory(
            job_dir
        )

        zip_path = os.path.join(
            DOWNLOADS_DIR,
            f"youtube-videos-{job_id}.zip"
        )

        if os.path.exists(zip_path):

            try:
                os.remove(zip_path)
            except OSError:
                pass


# ============================================================
# HOME
# ============================================================

@app.route("/")
def index():

    return render_template(
        "index.html"
    )


# ============================================================
# API: COOKIES MANAGEMENT
# ============================================================

@app.route("/api/cookies", methods=["GET", "POST", "DELETE"])
def api_cookies():

    if request.method == "GET":
        return jsonify({
            "hasCookiesFile": os.path.isfile(COOKIES_FILE)
        })

    if request.method == "DELETE":
        if os.path.isfile(COOKIES_FILE):
            try:
                os.remove(COOKIES_FILE)
            except OSError as error:
                return jsonify({
                    "error": f"Could not remove cookies file: {error}"
                }), 500

        return jsonify({"hasCookiesFile": False})

    uploaded = request.files.get("file")

    if not uploaded or not uploaded.filename:
        return jsonify({
            "error": "Please select a cookies.txt file."
        }), 400

    raw_bytes = uploaded.read(5 * 1024 * 1024 + 1)

    if len(raw_bytes) > 5 * 1024 * 1024:
        return jsonify({
            "error": "Cookies file is too large (max 5 MB)."
        }), 400

    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return jsonify({
            "error": "cookies.txt must be a UTF-8 plain text file."
        }), 400

    if not content.strip():
        return jsonify({
            "error": "cookies.txt file is empty."
        }), 400

    with open(COOKIES_FILE, "w", encoding="utf-8") as handle:
        handle.write(content)

    return jsonify({"hasCookiesFile": True})


# ============================================================
# API: VIDEO / PLAYLIST INFO
# ============================================================

@app.route(
    "/api/info",
    methods=["POST"]
)
def api_info():

    cookie_mode = "none"

    try:

        data = request.get_json(
            silent=True
        ) or {}

        url = data.get(
            "url",
            ""
        ).strip()

        cookie_mode = resolve_cookie_mode(
            data.get("cookieMode")
        )

        if not url:

            return jsonify({
                "error": "YouTube URL is required."
            }), 400

        if (
            "youtube.com" not in url
            and "youtu.be" not in url
        ):

            return jsonify({
                "error": "Please enter a valid YouTube URL."
            }), 400

        info = get_youtube_info(
            url,
            cookie_mode=cookie_mode
        )

        return jsonify(info)

    except ValueError as error:

        return jsonify({
            "error": str(error)
        }), 400

    except Exception as error:

        return jsonify({
            "error": format_user_error(error, cookie_mode)
        }), 500


# ============================================================
# API: START DOWNLOAD
# ============================================================

@app.route(
    "/api/download",
    methods=["POST"]
)
def api_download():

    cookie_mode = "none"

    try:

        data = request.get_json(
            silent=True
        ) or {}

        url = data.get(
            "url",
            ""
        ).strip()

        cookie_mode = resolve_cookie_mode(
            data.get("cookieMode")
        )

        quality = str(
            data.get(
                "quality",
                "1080"
            )
        )

        start = int(
            data.get(
                "start",
                1
            )
        )

        end = int(
            data.get(
                "end",
                1
            )
        )

        if not url:

            return jsonify({
                "error": "YouTube URL is required."
            }), 400

        # ----------------------------------------------------
        # GET VIDEO INFO
        # ----------------------------------------------------

        info = get_youtube_info(
            url,
            cookie_mode=cookie_mode
        )

        # ----------------------------------------------------
        # SELECT VIDEOS
        # ----------------------------------------------------

        if info["type"] == "video":

            videos = info["videos"]

        else:

            all_videos = info["videos"]

            total = len(all_videos)

            if start < 1:

                start = 1

            if end > total:

                end = total

            if start > end:

                return jsonify({
                    "error": "Invalid playlist range."
                }), 400

            videos = all_videos[
                start - 1:end
            ]

        if not videos:

            return jsonify({
                "error": "No videos found."
            }), 400

        # ----------------------------------------------------
        # CREATE JOB
        # ----------------------------------------------------

        job_id = uuid.uuid4().hex[:8]

        job_dir = os.path.join(
            DOWNLOADS_DIR,
            job_id
        )

        os.makedirs(
            job_dir,
            exist_ok=True
        )

        # ----------------------------------------------------
        # JOB OBJECT
        # ----------------------------------------------------

        job = {
            "id": job_id,

            "status": "downloading",

            "percentage": 0,

            "current": 0,

            "total": len(videos),

            "currentTitle": "Preparing...",

            "error": None,

            "warning": None,

            "completedCount": 0,

            "failedCount": 0,

            "video_progress": {},

            "zip_path": None,

            "job_dir": job_dir,

            "cancel_requested": False,
        }

        with jobs_lock:

            jobs[job_id] = job

        # ----------------------------------------------------
        # START BACKGROUND THREAD
        # ----------------------------------------------------

        thread = threading.Thread(
            target=download_worker,
            args=(
                job_id,
                videos,
                quality,
                cookie_mode
            ),
            daemon=True
        )

        thread.start()

        return jsonify({
            "jobId": job_id,
            "total": len(videos)
        })

    except ValueError as error:

        message = str(error)
        if "invalid literal" in message.lower():
            message = "Invalid start or end value."

        return jsonify({
            "error": message
        }), 400

    except Exception as error:

        return jsonify({
            "error": format_user_error(error, cookie_mode)
        }), 500


# ============================================================
# API: JOB STATUS
# ============================================================

@app.route(
    "/api/status/<job_id>",
    methods=["GET"]
)
def api_status(job_id):

    job = get_job(job_id)

    if not job:

        return jsonify({
            "status": "error",
            "error": "Job not found."
        }), 404

    return jsonify({
        "status": job.get(
            "status",
            "downloading"
        ),

        "percentage": job.get(
            "percentage",
            0
        ),

        "current": job.get(
            "current",
            0
        ),

        "total": job.get(
            "total",
            0
        ),

        "currentTitle": job.get(
            "currentTitle",
            "Preparing..."
        ),

        "error": job.get(
            "error"
        ),

        "warning": job.get(
            "warning"
        ),

        "completedCount": job.get(
            "completedCount",
            0
        ),

        "failedCount": job.get(
            "failedCount",
            0
        )
    })


# ============================================================
# API: CANCEL DOWNLOAD
# ============================================================

@app.route(
    "/api/cancel/<job_id>",
    methods=["POST"]
)
def api_cancel(job_id):

    job = get_job(job_id)

    if not job:

        return jsonify({
            "error": "Job not found."
        }), 404

    # --------------------------------------------------------
    # ALREADY COMPLETED
    # --------------------------------------------------------

    if job.get("status") == "completed":

        return jsonify({
            "error": "Download is already completed."
        }), 400

    # --------------------------------------------------------
    # ALREADY CANCELLED
    # --------------------------------------------------------

    if job.get("status") == "cancelled":

        return jsonify({
            "status": "cancelled"
        })

    # --------------------------------------------------------
    # REQUEST CANCELLATION
    # --------------------------------------------------------

    with jobs_lock:

        if job_id in jobs:

            jobs[job_id][
                "cancel_requested"
            ] = True

            jobs[job_id][
                "currentTitle"
            ] = "Cancelling..."

    return jsonify({
        "status": "cancelling"
    })


# ============================================================
# API: DOWNLOAD ZIP
# ============================================================

@app.route(
    "/api/download/<job_id>",
    methods=["GET"]
)
def api_download_zip(job_id):

    job = get_job(job_id)

    if not job:

        return jsonify({
            "error": "Job not found."
        }), 404

    if job.get("status") != "completed":

        return jsonify({
            "error": "Download is not complete."
        }), 400

    zip_path = job.get(
        "zip_path"
    )

    if not zip_path:

        return jsonify({
            "error": "ZIP file not found."
        }), 404

    if not os.path.exists(zip_path):

        return jsonify({
            "error": "ZIP file no longer exists."
        }), 404

    return send_file(
        zip_path,
        as_attachment=True,
        download_name=(
            f"youtube-videos-{job_id}.zip"
        ),
        mimetype="application/zip"
    )


# ============================================================
# CLEAN OLD JOBS
# ============================================================

def cleanup_old_jobs():

    # This only removes abandoned empty/temporary
    # job folders when the application starts.
    #
    # It does NOT run while a download is active.

    try:

        for name in os.listdir(
            DOWNLOADS_DIR
        ):

            path = os.path.join(
                DOWNLOADS_DIR,
                name
            )

            # Never touch .gitkeep
            if name == ".gitkeep":
                continue

            # Don't touch ZIP files here
            if name.endswith(".zip"):
                continue

            # Only remove directories
            if not os.path.isdir(path):
                continue

            # Don't remove active jobs
            if get_job(name):
                continue

            try:

                shutil.rmtree(
                    path,
                    ignore_errors=True
                )

            except Exception:
                pass

    except Exception:
        pass


# ============================================================
# START APPLICATION
# ============================================================

if __name__ == "__main__":

    cleanup_old_jobs()

    print()
    print(
        "=========================================="
    )
    print(
        "        YouTube Local Downloader"
    )
    print(
        "=========================================="
    )
    print(
        "Open: http://localhost:5001"
    )
    print(
        "Audio: ENABLED"
    )
    print(
        "Multiple videos: ENABLED"
    )
    print(
        "Cancellation: ENABLED"
    )
    print(
        "Fast fragments: ENABLED"
    )
    print(
        "Terminal request logs: OFF"
    )
    print(
        "=========================================="
    )
    print()

    app.run(
        host="127.0.0.1",
        port=5001,
        debug=False,
        threaded=True
    )