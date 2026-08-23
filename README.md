# YouTube Local Downloader

A local-only Flask application for downloading a single YouTube video or a selected range from a YouTube playlist.

## Features

- Single YouTube video
- YouTube playlist
- Playlist start/end video selection
- Quality selection
- Video-only downloads
- Progress display
- Cancel request
- ZIP download
- No database
- No login
- No deployment
- Runs entirely on your Mac

## Setup

From Terminal:

```bash
cd /path/to/youtube-downloader
chmod +x setup.sh
./setup.sh
```

Then start:

```bash
./venv/bin/python app.py
```

Open:

```text
http://localhost:5000
```

## Quality

The quality selector accepts:

- 2160p
- 1440p
- 1080p
- 720p
- 480p
- 360p
- Best available

The downloader always requests video only. No audio stream is requested.

## Important

The exact container/extension can depend on the stream YouTube provides. High-quality video-only streams may be WebM rather than MP4.

Use this only for content you have permission to download and where downloading is permitted.
