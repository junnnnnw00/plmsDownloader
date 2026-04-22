# POSTECH LMS VOD Downloader

Downloads **MP4 video** and **MP3 audio** from POSTECH LMS (`plms.postech.ac.kr`) lecture pages.

## Requirements

- Python 3.10+
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) (`pip install yt-dlp` or `brew install yt-dlp`)
- [`ffmpeg`](https://ffmpeg.org/) (`brew install ffmpeg`)

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env and fill in your POSTECH ID and password
```

## Usage

```bash
# Default URL (id=222982)
python downloader.py

# Custom URL
python downloader.py "https://plms.postech.ac.kr/mod/vod/viewer.php?id=<ID>"

# Custom output directory
python downloader.py "https://plms.postech.ac.kr/mod/vod/viewer.php?id=<ID>" -o my_lectures
```

Downloaded files are saved to `downloads/` by default:

```
downloads/
  lecture_222982.mp4   ← full video
  lecture_222982.mp3   ← audio only
```

## Configuration

Copy `.env.example` to `.env` and fill in your credentials:

```
POSTECH_ID=your_student_id
POSTECH_PW=your_password
```

The `.env` file is git-ignored and **never committed**.
