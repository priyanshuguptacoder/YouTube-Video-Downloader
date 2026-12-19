#!/bin/bash

set -e

echo "======================================"
echo " YouTube Local Downloader Setup"
echo "======================================"

if ! command -v brew >/dev/null 2>&1; then
    echo ""
    echo "Homebrew is required."
    echo "Install it from https://brew.sh and run this script again."
    exit 1
fi

echo ""
echo "Installing/updating FFmpeg..."
brew install ffmpeg 2>/dev/null || brew upgrade ffmpeg 2>/dev/null || true

echo ""
echo "Installing/updating Deno..."
brew install deno 2>/dev/null || brew upgrade deno 2>/dev/null || true

echo ""
echo "Creating Python virtual environment..."
python3 -m venv venv

echo ""
echo "Installing/updating Python packages..."
./venv/bin/python -m pip install --upgrade pip
./venv/bin/python -m pip install --upgrade -r requirements.txt

mkdir -p downloads

echo ""
echo "======================================"
echo " Setup completed"
echo "======================================"
echo ""
echo "Start the app with:"
echo "  ./venv/bin/python app.py"
echo ""
echo "Then open:"
echo "  http://localhost:5000"
echo ""
