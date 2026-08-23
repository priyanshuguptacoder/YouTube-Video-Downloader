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
# YT-DLP COMMON OPTIONS
# ============================================================

def base_ydl_options():

    return {
        # Keep terminal clean
        "quiet": True,
        "no_warnings": True,

        # Retry
        "retries": 10,
        "fragment_retries": 10,

        # Continue partial downloads
        "continuedl": True,

        # Network timeout
        "socket_timeout": 30,

        # Faster downloading
        "concurrent_fragment_downloads": 8,

        # Do not overwrite finished files
        "overwrites": False,

        # Use Deno if available for YouTube JS challenges
        "js_runtimes": {
            "deno": {}
        },
    }


# ============================================================
# CHECK PLAYLIST
# ============================================================

def is_playlist_url(url):

    return "list=" in url


# ============================================================
# GET YOUTUBE INFORMATION
# ============================================================

def get_youtube_info(url):

    options = base_ydl_options()

    options.update({
        "skip_download": True,
        "extract_flat": True,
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

        title = info.get(
            "title",
            "YouTube Video"
        )

        return {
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

                video_percent = max(
                    0,
                    min(
                        100,
                        video_percent
                    )
                )

                # Overall percentage
                overall = (
                    (
                        video_number - 1
                    ) * 100
                    + video_percent
                ) / total_videos

            else:

                overall = (
                    (video_number - 1)
                    * 100
                ) / total_videos

            title = data.get(
                "info_dict",
                {}
            ).get(
                "title",
                "Downloading..."
            )

            update_job(
                job_id,
                percentage=round(
                    overall,
                    1
                ),
                current=video_number,
                total=total_videos,
                currentTitle=title
            )

        elif status == "finished":

            overall = (
                video_number * 100
            ) / total_videos

            title = data.get(
                "info_dict",
                {}
            ).get(
                "title",
                "Processing..."
            )

            update_job(
                job_id,
                percentage=round(
                    overall,
                    1
                ),
                current=video_number,
                total=total_videos,
                currentTitle=(
                    "Processing: "
                    + title
                )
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
    total_videos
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

    output_template = os.path.join(
        job_dir,
        "%(title)s.%(ext)s"
    )

    # --------------------------------------------------------
    # YT-DLP OPTIONS
    # --------------------------------------------------------

    options = base_ydl_options()

    options.update({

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

        # Faster fragments
        "concurrent_fragment_downloads": 8,

        # Better retry behavior
        "retries": 10,
        "fragment_retries": 10,

        # Don't print progress to terminal
        "quiet": True,
        "no_warnings": True,
    })

    # --------------------------------------------------------
    # DOWNLOAD
    # --------------------------------------------------------

    with YoutubeDL(options) as ydl:

        ydl.download([
            video_url
        ])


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

    with zipfile.ZipFile(
        zip_path,
        "w",
        zipfile.ZIP_DEFLATED
    ) as zip_file:

        for root, dirs, files in os.walk(
            job_dir
        ):

            for filename in files:

                # Ignore temporary files
                if filename.endswith(".part"):
                    continue

                if filename.endswith(".ytdl"):
                    continue

                file_path = os.path.join(
                    root,
                    filename
                )

                arcname = os.path.relpath(
                    file_path,
                    job_dir
                )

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
    quality
):

    job = get_job(job_id)

    if not job:
        return

    job_dir = job["job_dir"]

    try:

        # ----------------------------------------------------
        # DOWNLOAD EACH VIDEO
        # ----------------------------------------------------

        total_videos = len(videos)

        for position, video in enumerate(
            videos,
            start=1
        ):

            # -----------------------------------------------
            # CHECK CANCELLATION BEFORE VIDEO
            # -----------------------------------------------

            job = get_job(job_id)

            if not job:
                raise DownloadCancelled()

            if job.get("cancel_requested"):

                raise DownloadCancelled()

            update_job(
                job_id,
                current=position,
                total=total_videos,
                currentTitle=video.get(
                    "title",
                    f"Video {position}"
                )
            )

            # -----------------------------------------------
            # DOWNLOAD
            # -----------------------------------------------

            download_video(
                job_id=job_id,
                video_url=video["url"],
                job_dir=job_dir,
                quality=quality,
                video_number=position,
                total_videos=total_videos
            )

            # -----------------------------------------------
            # CHECK AGAIN AFTER DOWNLOAD
            # -----------------------------------------------

            job = get_job(job_id)

            if not job:
                raise DownloadCancelled()

            if job.get("cancel_requested"):

                raise DownloadCancelled()

        # ----------------------------------------------------
        # CREATE ZIP
        # ----------------------------------------------------

        update_job(
            job_id,
            percentage=99,
            current=total_videos,
            total=total_videos,
            currentTitle="Creating ZIP..."
        )

        zip_path = create_zip(
            job_id,
            job_dir
        )

        # ----------------------------------------------------
        # COMPLETED
        # ----------------------------------------------------

        update_job(
            job_id,
            status="completed",
            percentage=100,
            current=total_videos,
            total=total_videos,
            currentTitle="Download complete",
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

        error_message = str(error)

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
            error=str(error),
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
# API: VIDEO / PLAYLIST INFO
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
            url
        )

        return jsonify(info)

    except Exception as error:

        return jsonify({
            "error": str(error)
        }), 500


# ============================================================
# API: START DOWNLOAD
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
            url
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
                quality
            ),
            daemon=True
        )

        thread.start()

        return jsonify({
            "jobId": job_id
        })

    except ValueError:

        return jsonify({
            "error": "Invalid start or end value."
        }), 400

    except Exception as error:

        return jsonify({
            "error": str(error)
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