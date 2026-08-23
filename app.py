from flask import Flask, render_template, request, jsonify, send_file
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

import os
import re
import shutil
import threading
import uuid
import zipfile
import logging
import time


app = Flask(__name__)

# ============================================================
# DIRECTORIES
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)


# ============================================================
# JOB STORAGE
# ============================================================

jobs = {}
jobs_lock = threading.Lock()


# ============================================================
# LOGGING
# ============================================================

# Disable Flask request logs.
# This prevents:
# GET /api/status/... every second
# from filling the terminal.

logging.getLogger("werkzeug").setLevel(logging.ERROR)


# ============================================================
# HELPERS
# ============================================================

def clean_filename(name):
    """
    Make a safe filename for macOS/Windows/Linux.
    """
    name = str(name or "video")

    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = re.sub(r"\s+", " ", name)
    name = name.strip(" .")

    if not name:
        name = "video"

    return name[:180]


def create_job():
    job_id = uuid.uuid4().hex[:8]

    job_dir = os.path.join(DOWNLOAD_DIR, job_id)

    os.makedirs(job_dir, exist_ok=True)

    job = {
        "id": job_id,
        "status": "starting",
        "percentage": 0,
        "current": 0,
        "total": 0,
        "currentTitle": "Preparing...",
        "error": None,
        "cancel_requested": False,
        "folder": job_dir,
        "zip": None,
        "lock": threading.Lock(),
    }

    with jobs_lock:
        jobs[job_id] = job

    return job


def get_job(job_id):
    with jobs_lock:
        return jobs.get(job_id)


def cleanup_job_files(job):
    """
    Completely remove downloaded/temporary files for a job.
    """
    folder = job.get("folder")

    if folder and os.path.exists(folder):
        try:
            shutil.rmtree(folder, ignore_errors=True)
        except Exception:
            pass

    zip_path = job.get("zip")

    if zip_path and os.path.exists(zip_path):
        try:
            os.remove(zip_path)
        except Exception:
            pass


def is_cancelled(job):
    with job["lock"]:
        return job["cancel_requested"]


def set_job(job, **values):
    with job["lock"]:
        job.update(values)


# ============================================================
# YT-DLP OPTIONS
# ============================================================

def base_ydl_options(job):
    """
    Common yt-dlp configuration.

    No artificial rate limit.
    No sleep.
    No playlist delay.
    """

    return {
        "quiet": True,
        "no_warnings": True,

        # Do not slow downloads.
        "ratelimit": None,

        # Faster network behavior.
        "concurrent_fragment_downloads": 8,

        # Retry temporary network failures.
        "retries": 5,
        "fragment_retries": 5,

        # Continue downloading if a fragment temporarily fails.
        "skip_unavailable_fragments": True,

        # Write directly into job folder.
        "paths": {
            "home": job["folder"],
            "temp": job["folder"],
        },

        # Avoid .part files being mistaken for finished files.
        "nopart": False,

        # Keep filenames safe.
        "restrictfilenames": False,

        # Progress callback.
        "progress_hooks": [
            lambda data: progress_hook(job, data)
        ],
    }


# ============================================================
# PROGRESS
# ============================================================

def progress_hook(job, data):
    """
    Called by yt-dlp during download.
    """

    if is_cancelled(job):
        raise DownloadCancelled()

    status = data.get("status")

    if status == "downloading":

        downloaded = data.get("downloaded_bytes") or 0
        total = (
            data.get("total_bytes")
            or data.get("total_bytes_estimate")
            or 0
        )

        if total:
            video_percent = (downloaded / total) * 100
        else:
            video_percent = 0

        current_index = job.get("current", 0)
        total_videos = job.get("total", 1)

        # Overall playlist progress.
        overall = (
            ((current_index - 1) + video_percent / 100)
            / max(total_videos, 1)
        ) * 100

        set_job(
            job,
            percentage=max(0, min(100, round(overall, 1))),
            currentTitle=data.get("info_dict", {}).get(
                "title",
                job.get("currentTitle", "Downloading...")
            ),
        )

    elif status == "finished":

        current_index = job.get("current", 0)
        total_videos = job.get("total", 1)

        overall = (
            current_index / max(total_videos, 1)
        ) * 100

        set_job(
            job,
            percentage=max(0, min(100, round(overall, 1)))
        )


# ============================================================
# CANCELLATION EXCEPTION
# ============================================================

class DownloadCancelled(Exception):
    pass


# ============================================================
# FORMAT
# ============================================================

def get_format(quality):
    """
    Select video + audio without imposing a download speed limit.
    """

    if quality == "best":
        return (
            "bestvideo+bestaudio/"
            "best"
        )

    try:
        height = int(quality)
    except (ValueError, TypeError):
        height = 1080

    return (
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}]"
    )


# ============================================================
# DOWNLOAD ONE VIDEO
# ============================================================

def download_one(job, url, quality, playlist_index=None):
    """
    Download one video.
    """

    if is_cancelled(job):
        raise DownloadCancelled()

    options = base_ydl_options(job)

    options.update({
        "format": get_format(quality),

        # Merge video + audio.
        "merge_output_format": "mp4",

        # Output filename.
        "outtmpl": os.path.join(
            job["folder"],
            "%(title)s.%(ext)s"
        ),

        # Don't download subtitles/thumbnails/etc.
        "writesubtitles": False,
        "writeautomaticsub": False,
        "writethumbnail": False,
        "writeinfojson": False,
        "writedescription": False,
        "writeannotations": False,

        # Keep playlist behavior controlled.
        "noplaylist": True,

        # Don't overwrite an existing finished file.
        "overwrites": False,
    })

    with YoutubeDL(options) as ydl:
        ydl.download([url])


# ============================================================
# DOWNLOAD WORKER
# ============================================================

def download_worker(job, url, start, end, quality, source_type):
    """
    Background download worker.
    """

    try:
        set_job(
            job,
            status="downloading",
            current=0,
            percentage=0,
            error=None
        )

        # ----------------------------------------------------
        # VIDEO
        # ----------------------------------------------------

        if source_type == "video":

            set_job(
                job,
                total=1,
                current=1,
                currentTitle="Preparing video..."
            )

            download_one(
                job,
                url,
                quality
            )

        # ----------------------------------------------------
        # PLAYLIST
        # ----------------------------------------------------

        else:

            # Extract playlist entries.
            info_options = {
                "quiet": True,
                "no_warnings": True,
                "extract_flat": True,
                "skip_download": True,
            }

            with YoutubeDL(info_options) as ydl:
                info = ydl.extract_info(
                    url,
                    download=False
                )

            entries = info.get("entries") or []

            # Select requested range.
            selected = entries[start - 1:end]

            if not selected:
                raise Exception(
                    "No videos found in the selected range."
                )

            set_job(
                job,
                total=len(selected)
            )

            for index, entry in enumerate(selected, start=1):

                if is_cancelled(job):
                    raise DownloadCancelled()

                video_url = entry.get("url")

                if not video_url:
                    video_id = entry.get("id")

                    if video_id:
                        video_url = (
                            f"https://www.youtube.com/watch?v={video_id}"
                        )

                if not video_url:
                    continue

                title = entry.get(
                    "title",
                    f"Video {index}"
                )

                set_job(
                    job,
                    current=index,
                    currentTitle=title,
                    percentage=round(
                        ((index - 1) / len(selected)) * 100,
                        1
                    )
                )

                download_one(
                    job,
                    video_url,
                    quality,
                    playlist_index=index
                )

                set_job(
                    job,
                    percentage=round(
                        (index / len(selected)) * 100,
                        1
                    )
                )

        # ----------------------------------------------------
        # CANCEL CHECK
        # ----------------------------------------------------

        if is_cancelled(job):
            raise DownloadCancelled()

        # ----------------------------------------------------
        # ZIP
        # ----------------------------------------------------

        set_job(
            job,
            status="zipping",
            currentTitle="Creating ZIP...",
            percentage=99.5
        )

        zip_path = os.path.join(
            DOWNLOAD_DIR,
            f"youtube-videos-{job['id']}.zip"
        )

        files_added = 0

        with zipfile.ZipFile(
            zip_path,
            "w",
            compression=zipfile.ZIP_DEFLATED
        ) as zip_file:

            for root, _, files in os.walk(job["folder"]):

                for filename in files:

                    if filename.endswith(".part"):
                        continue

                    file_path = os.path.join(
                        root,
                        filename
                    )

                    arcname = os.path.relpath(
                        file_path,
                        job["folder"]
                    )

                    zip_file.write(
                        file_path,
                        arcname
                    )

                    files_added += 1

        if files_added == 0:
            raise Exception(
                "Download finished but no video files were found."
            )

        set_job(
            job,
            status="completed",
            percentage=100,
            current=job.get("total", 1),
            currentTitle="Download complete",
            zip=zip_path
        )

    except DownloadCancelled:

        cleanup_job_files(job)

        set_job(
            job,
            status="cancelled",
            percentage=0,
            currentTitle="Download cancelled"
        )

    except Exception as error:

        cleanup_job_files(job)

        set_job(
            job,
            status="error",
            error=str(error),
            currentTitle="Download failed"
        )


# ============================================================
# HOME
# ============================================================

@app.route("/")
def index():
    return render_template("index.html")


# ============================================================
# INFO API
# ============================================================

@app.route("/api/info", methods=["POST"])
def api_info():

    data = request.get_json(silent=True) or {}

    url = str(data.get("url", "")).strip()

    if not url:
        return jsonify({
            "error": "Paste a YouTube URL first."
        }), 400

    try:

        options = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }

        # First determine whether it is a playlist.
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(
                url,
                download=False
            )

        entries = info.get("entries")

        # ----------------------------------------------------
        # PLAYLIST
        # ----------------------------------------------------

        if entries is not None:

            entries = list(entries)

            valid_entries = [
                entry for entry in entries
                if entry
            ]

            total = len(valid_entries)

            title = info.get(
                "title",
                "YouTube Playlist"
            )

            return jsonify({
                "type": "playlist",
                "title": title,
                "total": total
            })

        # ----------------------------------------------------
        # VIDEO
        # ----------------------------------------------------

        title = info.get(
            "title",
            "YouTube Video"
        )

        return jsonify({
            "type": "video",
            "title": title,
            "total": 1
        })

    except Exception as error:

        return jsonify({
            "error": str(error)
        }), 400


# ============================================================
# START DOWNLOAD
# ============================================================

@app.route("/api/download", methods=["POST"])
def api_download():

    data = request.get_json(silent=True) or {}

    url = str(data.get("url", "")).strip()
    quality = str(data.get("quality", "1080"))

    source_type = data.get(
        "sourceType",
        "playlist"
    )

    try:
        start = int(data.get("start", 1))
    except (ValueError, TypeError):
        start = 1

    try:
        end = int(data.get("end", 1))
    except (ValueError, TypeError):
        end = 1

    if not url:
        return jsonify({
            "error": "YouTube URL is required."
        }), 400

    if start < 1:
        return jsonify({
            "error": "Start video must be at least 1."
        }), 400

    if end < start:
        return jsonify({
            "error": "End video must be greater than or equal to start."
        }), 400

    # Determine source type again if frontend didn't provide it.
    try:

        info_options = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }

        with YoutubeDL(info_options) as ydl:
            info = ydl.extract_info(
                url,
                download=False
            )

        if info.get("entries") is not None:
            source_type = "playlist"
        else:
            source_type = "video"

    except Exception as error:

        return jsonify({
            "error": str(error)
        }), 400

    # --------------------------------------------------------
    # VIDEO
    # --------------------------------------------------------

    if source_type == "video":

        start = 1
        end = 1

    # --------------------------------------------------------
    # PLAYLIST RANGE VALIDATION
    # --------------------------------------------------------

    else:

        entries = info.get("entries") or []

        total = len([
            entry for entry in entries
            if entry
        ])

        if total == 0:
            return jsonify({
                "error": "Playlist contains no videos."
            }), 400

        if end > total:

            return jsonify({
                "error": (
                    f"Choose a valid range from 1 to {total}."
                )
            }), 400

    # --------------------------------------------------------
    # CREATE JOB
    # --------------------------------------------------------

    job = create_job()

    set_job(
        job,
        total=1 if source_type == "video" else end - start + 1,
        current=0,
        currentTitle="Preparing..."
    )

    # --------------------------------------------------------
    # BACKGROUND THREAD
    # --------------------------------------------------------

    thread = threading.Thread(
        target=download_worker,
        args=(
            job,
            url,
            start,
            end,
            quality,
            source_type
        ),
        daemon=True
    )

    thread.start()

    return jsonify({
        "jobId": job["id"]
    })


# ============================================================
# STATUS API
# ============================================================

@app.route("/api/status/<job_id>", methods=["GET"])
def api_status(job_id):

    job = get_job(job_id)

    if not job:
        return jsonify({
            "error": "Job not found."
        }), 404

    with job["lock"]:

        return jsonify({
            "status": job["status"],
            "percentage": job["percentage"],
            "current": job["current"],
            "total": job["total"],
            "currentTitle": job["currentTitle"],
            "error": job["error"]
        })


# ============================================================
# CANCEL API
# ============================================================

@app.route("/api/cancel/<job_id>", methods=["POST"])
def api_cancel(job_id):

    job = get_job(job_id)

    if not job:
        return jsonify({
            "error": "Job not found."
        }), 404

    with job["lock"]:

        if job["status"] in (
            "completed",
            "cancelled",
            "error"
        ):
            return jsonify({
                "status": job["status"]
            })

        job["cancel_requested"] = True
        job["status"] = "cancelling"
        job["currentTitle"] = "Cancelling..."

    return jsonify({
        "status": "cancelling"
    })


# ============================================================
# DOWNLOAD ZIP
# ============================================================

@app.route("/api/download/<job_id>", methods=["GET"])
def download_zip(job_id):

    job = get_job(job_id)

    if not job:
        return jsonify({
            "error": "Job not found."
        }), 404

    with job["lock"]:

        if job["status"] != "completed":
            return jsonify({
                "error": "Download is not completed yet."
            }), 400

        zip_path = job.get("zip")

    if not zip_path or not os.path.exists(zip_path):

        return jsonify({
            "error": "ZIP file no longer exists."
        }), 404

    return send_file(
        zip_path,
        as_attachment=True,
        download_name=os.path.basename(zip_path),
        mimetype="application/zip"
    )


# ============================================================
# CLEAN OLD JOBS
# ============================================================

def cleanup_old_jobs():

    """
    Remove abandoned job folders and ZIP files
    older than 6 hours.

    This is only housekeeping.
    It does NOT run during downloads.
    """

    while True:

        try:

            now = time.time()

            if not os.path.exists(DOWNLOAD_DIR):
                time.sleep(3600)
                continue

            for name in os.listdir(DOWNLOAD_DIR):

                path = os.path.join(
                    DOWNLOAD_DIR,
                    name
                )

                try:

                    age = now - os.path.getmtime(path)

                    if age > 6 * 60 * 60:

                        if os.path.isdir(path):
                            shutil.rmtree(
                                path,
                                ignore_errors=True
                            )

                        elif name.endswith(".zip"):
                            os.remove(path)

                except Exception:
                    pass

        except Exception:
            pass

        # Housekeeping every hour.
        time.sleep(3600)


# ============================================================
# STARTUP
# ============================================================

if __name__ == "__main__":

    cleanup_thread = threading.Thread(
        target=cleanup_old_jobs,
        daemon=True
    )

    cleanup_thread.start()

    print("")
    print("==========================================")
    print("       YouTube Local Downloader")
    print("==========================================")
    print("")
    print("Open: http://localhost:5001")
    print("")
    print("Audio: ENABLED")
    print("Multiple videos: ENABLED")
    print("Cancellation: ENABLED")
    print("Fast downloads: ENABLED")
    print("Terminal request logs: OFF")
    print("==========================================")
    print("")

    app.run(
        host="127.0.0.1",
        port=5001,
        debug=False,
        threaded=True
    )