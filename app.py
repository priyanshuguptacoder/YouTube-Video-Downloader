from flask import Flask, render_template, request, jsonify, send_file
from yt_dlp import YoutubeDL
import os
import threading
import uuid
import zipfile
import shutil
import re
import time
import logging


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
# QUIET FLASK LOGGING
# ============================================================

werkzeug_logger = logging.getLogger("werkzeug")
werkzeug_logger.setLevel(logging.ERROR)


# ============================================================
# YT-DLP OPTIONS
# ============================================================

def ytdlp_base_options():
    return {
        "quiet": True,
        "no_warnings": True,

        # YouTube JS challenge support
        "js_runtimes": {
            "deno": {}
        },

        # Network reliability
        "retries": 5,
        "fragment_retries": 5,
        "continuedl": True,

        # Don't overwrite existing files
        "overwrites": False,

        # Don't print yt-dlp logs
        "logger": QuietLogger(),
    }


class QuietLogger:

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


# ============================================================
# URL HELPERS
# ============================================================

def is_playlist_url(url):
    return "list=" in url


# ============================================================
# SAFE FILE NAME
# ============================================================

def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    name = re.sub(r"\s+", " ", name)
    name = name.strip()

    if not name:
        return "video"

    return name


# ============================================================
# GET VIDEO / PLAYLIST INFORMATION
# ============================================================

def get_info(url):

    options = ytdlp_base_options()

    options.update({
        "extract_flat": True,
        "skip_download": True,
        "noplaylist": not is_playlist_url(url),
    })

    with YoutubeDL(options) as ydl:

        info = ydl.extract_info(
            url,
            download=False
        )

    # --------------------------------------------------------
    # SINGLE VIDEO
    # --------------------------------------------------------

    if info.get("_type") != "playlist":

        return {
            "type": "video",
            "title": info.get(
                "title",
                "YouTube Video"
            ),
            "total": 1,
            "videos": [
                {
                    "index": 1,
                    "title": info.get(
                        "title",
                        "YouTube Video"
                    ),
                    "url": url
                }
            ]
        }

    # --------------------------------------------------------
    # PLAYLIST
    # --------------------------------------------------------

    videos = []

    for index, entry in enumerate(
        info.get("entries", []),
        start=1
    ):

        if not entry:
            continue

        video_url = entry.get("webpage_url")

        if not video_url and entry.get("id"):
            video_url = (
                "https://www.youtube.com/watch?v="
                + entry["id"]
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

    return {
        "type": "playlist",
        "title": info.get(
            "title",
            "YouTube Playlist"
        ),
        "total": len(videos),
        "videos": videos
    }


# ============================================================
# PROGRESS HOOK
# ============================================================

def progress_hook(job_id, data):

    with jobs_lock:

        job = jobs.get(job_id)

        if not job:
            return

        # ----------------------------------------------------
        # CANCEL CURRENT DOWNLOAD
        # ----------------------------------------------------

        if job.get("cancelled"):
            raise Exception("DOWNLOAD_CANCELLED")

        # ----------------------------------------------------
        # DOWNLOAD PROGRESS
        # ----------------------------------------------------

        if data.get("status") == "downloading":

            total = (
                data.get("total_bytes")
                or data.get("total_bytes_estimate")
            )

            downloaded = data.get(
                "downloaded_bytes",
                0
            )

            if total:

                percentage = (
                    downloaded * 100 / total
                )

                job["percentage"] = round(
                    percentage,
                    1
                )

            job["speed"] = data.get(
                "_speed_str",
                ""
            )

            job["eta"] = data.get(
                "_eta_str",
                ""
            )

        elif data.get("status") == "finished":

            job["percentage"] = 100


# ============================================================
# CLEAN DIRECTORY
# ============================================================

def remove_directory(path):

    try:

        if os.path.exists(path):
            shutil.rmtree(
                path,
                ignore_errors=True
            )

    except Exception:
        pass


# ============================================================
# CLEAN FILE
# ============================================================

def remove_file(path):

    try:

        if os.path.exists(path):
            os.remove(path)

    except Exception:
        pass


# ============================================================
# TERMINAL STATUS
# PRINT ONLY EVERY 30 SECONDS
# ============================================================

def print_status_30_seconds(job_id):

    job = jobs.get(job_id)

    if not job:
        return

    now = time.time()

    last_print = job.get(
        "last_terminal_print",
        0
    )

    if now - last_print < 30:
        return

    job["last_terminal_print"] = now

    current = job.get("current", 0)
    total = job.get("total", 0)
    percentage = job.get(
        "percentage",
        0
    )

    title = job.get(
        "current_title",
        "Preparing..."
    )

    speed = job.get(
        "speed",
        ""
    )

    eta = job.get(
        "eta",
        ""
    )

    print(
        f"[DOWNLOAD] "
        f"{current}/{total} | "
        f"{percentage}% | "
        f"{title}"
    )

    if speed or eta:

        extra = []

        if speed:
            extra.append(
                f"Speed: {speed}"
            )

        if eta:
            extra.append(
                f"ETA: {eta}"
            )

        print(
            "           "
            + " | ".join(extra)
        )


# ============================================================
# DOWNLOAD WORKER
# ============================================================

def download_worker(
    job_id,
    videos,
    quality
):

    job = jobs.get(job_id)

    if not job:
        return

    job_dir = os.path.join(
        DOWNLOAD_DIR,
        job_id
    )

    os.makedirs(
        job_dir,
        exist_ok=True
    )

    job["status"] = "downloading"
    job["total"] = len(videos)
    job["current"] = 0
    job["percentage"] = 0

    zip_path = os.path.join(
        DOWNLOAD_DIR,
        f"youtube-videos-{job_id}.zip"
    )

    try:

        # ====================================================
        # DOWNLOAD EACH VIDEO
        # ====================================================

        for position, video in enumerate(
            videos,
            start=1
        ):

            # ------------------------------------------------
            # CHECK CANCELLATION BEFORE NEXT VIDEO
            # ------------------------------------------------

            if job.get("cancelled"):

                job["status"] = "cancelled"

                remove_directory(job_dir)
                remove_file(zip_path)

                return

            job["current"] = position
            job["current_title"] = video["title"]
            job["percentage"] = 0
            job["speed"] = ""
            job["eta"] = ""

            # ------------------------------------------------
            # FORMAT
            # ------------------------------------------------

            if quality == "best":

                format_string = (
                    "bestvideo+bestaudio/best"
                )

            else:

                format_string = (
                    f"bestvideo[height<={quality}]"
                    f"+bestaudio/"
                    f"best[height<={quality}]/best"
                )

            # ------------------------------------------------
            # SAFE TITLE
            # ------------------------------------------------

            title = safe_filename(
                video["title"]
            )

            # ------------------------------------------------
            # OUTPUT TEMPLATE
            # ------------------------------------------------

            output_template = os.path.join(
                job_dir,
                f"{position:02d} - {title}.%(ext)s"
            )

            options = ytdlp_base_options()

            options.update({

                # Video + Audio
                "format": format_string,

                # MP4 output
                "merge_output_format": "mp4",

                # Current video output
                "outtmpl": output_template,

                # One URL at a time
                "noplaylist": True,

                # Progress
                "progress_hooks": [
                    lambda data,
                    jid=job_id:
                    progress_hook(
                        jid,
                        data
                    )
                ],

                # Postprocessor
                "postprocessors": [],

            })

            # ------------------------------------------------
            # DOWNLOAD
            # ------------------------------------------------

            try:

                with YoutubeDL(options) as ydl:

                    ydl.download([
                        video["url"]
                    ])

            except Exception as e:

                if (
                    "DOWNLOAD_CANCELLED"
                    in str(e)
                    or job.get("cancelled")
                ):

                    job["status"] = "cancelled"

                    remove_directory(job_dir)
                    remove_file(zip_path)

                    return

                raise

            # ------------------------------------------------
            # 30 SECOND TERMINAL UPDATE
            # ------------------------------------------------

            print_status_30_seconds(
                job_id
            )

        # ====================================================
        # CHECK CANCEL BEFORE ZIP
        # ====================================================

        if job.get("cancelled"):

            job["status"] = "cancelled"

            remove_directory(job_dir)
            remove_file(zip_path)

            return

        # ====================================================
        # CREATE ZIP
        # ====================================================

        job["status"] = "creating_zip"
        job["percentage"] = 100

        print(
            f"[ZIP] Creating ZIP for job {job_id}..."
        )

        with zipfile.ZipFile(
            zip_path,
            "w",
            zipfile.ZIP_DEFLATED
        ) as zf:

            for root, _, filenames in os.walk(
                job_dir
            ):

                for filename in filenames:

                    full_path = os.path.join(
                        root,
                        filename
                    )

                    zf.write(
                        full_path,
                        arcname=filename
                    )

        # ====================================================
        # REMOVE TEMP DOWNLOAD DIRECTORY
        # ====================================================

        remove_directory(job_dir)

        # ====================================================
        # COMPLETED
        # ====================================================

        job["status"] = "completed"
        job["percentage"] = 100
        job["zip_path"] = zip_path

        print(
            f"[DONE] Job {job_id} completed."
        )

    except Exception as e:

        print(
            f"[ERROR] Job {job_id}: {e}"
        )

        job["status"] = "error"
        job["error"] = str(e)

        # ----------------------------------------------------
        # CLEAN EVERYTHING ON ERROR
        # ----------------------------------------------------

        remove_directory(job_dir)
        remove_file(zip_path)


# ============================================================
# HOME
# ============================================================

@app.route("/")
def index():

    return render_template(
        "index.html"
    )


# ============================================================
# VIDEO / PLAYLIST INFO
# ============================================================

@app.route(
    "/api/info",
    methods=["POST"]
)
def api_info():

    try:

        data = request.get_json(
            silent=True
        ) or {}

        url = data.get(
            "url",
            ""
        ).strip()

        if not url:

            return jsonify({
                "error":
                "Paste a YouTube URL first."
            }), 400

        info = get_info(url)

        return jsonify({

            "type": info["type"],

            "title": info["title"],

            "total": info["total"],

            "videos": info["videos"]

        })

    except Exception as e:

        return jsonify({
            "error": str(e)
        }), 500


# ============================================================
# START DOWNLOAD
# ============================================================

@app.route(
    "/api/download",
    methods=["POST"]
)
def api_download():

    try:

        data = request.get_json(
            silent=True
        ) or {}

        url = data.get(
            "url",
            ""
        ).strip()

        quality = str(
            data.get(
                "quality",
                "1080"
            )
        )

        if not url:

            return jsonify({
                "error":
                "Paste a YouTube URL first."
            }), 400

        allowed_quality = {
            "2160",
            "1440",
            "1080",
            "720",
            "480",
            "360",
            "best"
        }

        if quality not in allowed_quality:

            return jsonify({
                "error":
                "Invalid quality."
            }), 400

        # ----------------------------------------------------
        # GET INFO
        # ----------------------------------------------------

        info = get_info(url)

        # ----------------------------------------------------
        # SINGLE VIDEO
        # ----------------------------------------------------

        if info["type"] == "video":

            selected = info["videos"]

        # ----------------------------------------------------
        # PLAYLIST
        # ----------------------------------------------------

        else:

            try:

                start = int(
                    data.get(
                        "start",
                        1
                    )
                )

                end = int(
                    data.get(
                        "end",
                        info["total"]
                    )
                )

            except (
                TypeError,
                ValueError
            ):

                return jsonify({
                    "error":
                    "Start and end must be numbers."
                }), 400

            if start < 1:

                return jsonify({
                    "error":
                    "Start video must be at least 1."
                }), 400

            if end < start:

                return jsonify({
                    "error":
                    "End video must be greater than or equal to start."
                }), 400

            if start > info["total"]:

                return jsonify({
                    "error":
                    f"Playlist has only "
                    f"{info['total']} videos."
                }), 400

            end = min(
                end,
                info["total"]
            )

            selected = [
                video
                for video in info["videos"]
                if start <= video["index"] <= end
            ]

            if not selected:

                return jsonify({
                    "error":
                    "No videos found."
                }), 400

        # ----------------------------------------------------
        # CREATE JOB
        # ----------------------------------------------------

        job_id = uuid.uuid4().hex[:8]

        jobs[job_id] = {

            "status": "queued",

            "current": 0,

            "total": len(selected),

            "percentage": 0,

            "current_title": "",

            "speed": "",

            "eta": "",

            "cancelled": False,

            "zip_path": None,

            "error": None,

            "last_terminal_print": 0,

        }

        # ----------------------------------------------------
        # START THREAD
        # ----------------------------------------------------

        thread = threading.Thread(

            target=download_worker,

            args=(
                job_id,
                selected,
                quality
            ),

            daemon=True

        )

        thread.start()

        return jsonify({

            "jobId": job_id,

            "total": len(selected),

            "type": info["type"]

        })

    except Exception as e:

        return jsonify({
            "error": str(e)
        }), 500


# ============================================================
# JOB STATUS
# ============================================================

@app.route(
    "/api/status/<job_id>"
)
def api_status(job_id):

    job = jobs.get(job_id)

    if not job:

        return jsonify({
            "error":
            "Job not found."
        }), 404

    return jsonify({

        "status":
        job.get("status"),

        "current":
        job.get(
            "current",
            0
        ),

        "total":
        job.get(
            "total",
            0
        ),

        "percentage":
        job.get(
            "percentage",
            0
        ),

        "currentTitle":
        job.get(
            "current_title",
            ""
        ),

        "speed":
        job.get(
            "speed",
            ""
        ),

        "eta":
        job.get(
            "eta",
            ""
        ),

        "error":
        job.get(
            "error"
        ),

    })


# ============================================================
# DOWNLOAD ZIP
# ============================================================

@app.route(
    "/api/download/<job_id>"
)
def api_download_file(job_id):

    job = jobs.get(job_id)

    if not job:

        return jsonify({
            "error":
            "Job not found."
        }), 404

    if job.get("status") != "completed":

        return jsonify({
            "error":
            "Download is not ready."
        }), 400

    zip_path = job.get(
        "zip_path"
    )

    if not zip_path or not os.path.exists(
        zip_path
    ):

        return jsonify({
            "error":
            "ZIP file no longer exists."
        }), 404

    return send_file(

        zip_path,

        as_attachment=True,

        download_name=os.path.basename(
            zip_path
        )

    )


# ============================================================
# CANCEL DOWNLOAD
# ============================================================

@app.route(
    "/api/cancel/<job_id>",
    methods=["POST"]
)
def api_cancel(job_id):

    job = jobs.get(job_id)

    if not job:

        return jsonify({
            "error":
            "Job not found."
        }), 404

    status = job.get(
        "status"
    )

    if status in (
        "completed",
        "cancelled",
        "error"
    ):

        return jsonify({
            "message":
            "Job is already finished."
        })

    # --------------------------------------------------------
    # REQUEST CANCELLATION
    # --------------------------------------------------------

    job["cancelled"] = True

    # --------------------------------------------------------
    # If queued, cancel immediately
    # --------------------------------------------------------

    if status == "queued":

        job["status"] = "cancelled"

    return jsonify({

        "message":
        "Cancellation requested.",

        "status":
        "cancelled"

        if status == "queued"
        else "cancelling"

    })


# ============================================================
# CLEAN OLD JOBS
# ============================================================

def cleanup_old_jobs():

    while True:

        time.sleep(3600)

        now = time.time()

        expired_jobs = []

        for job_id, job in list(
            jobs.items()
        ):

            created = job.get(
                "created_at",
                now
            )

            # 6 hours
            if now - created > 21600:

                expired_jobs.append(
                    job_id
                )

        for job_id in expired_jobs:

            job = jobs.pop(
                job_id,
                None
            )

            if not job:
                continue

            zip_path = job.get(
                "zip_path"
            )

            if zip_path:
                remove_file(
                    zip_path
                )


# ============================================================
# START CLEANUP THREAD
# ============================================================

cleanup_thread = threading.Thread(
    target=cleanup_old_jobs,
    daemon=True
)

cleanup_thread.start()


# ============================================================
# RUN APPLICATION
# ============================================================

if __name__ == "__main__":

    print("")
    print("======================================")
    print(" YouTube Local Downloader")
    print("======================================")
    print(" Open: http://localhost:5001")
    print("")
    print(" Terminal request logs: OFF")
    print(" Download status: every 30 seconds")
    print(" Audio: ENABLED")
    print(" Multiple videos: ENABLED")
    print(" Cancellation: ENABLED")
    print(" Temporary files: CLEANED")
    print("======================================")
    print("")

    app.run(
        host="127.0.0.1",
        port=5001,
        debug=False,
        use_reloader=False
    )