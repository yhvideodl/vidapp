---
title: Video Downloader
emoji: 🎬
colorFrom: indigo
colorTo: purple
sdk: docker
app_port: 7860
pinned: false
---

# Video Downloader

A small Arabic, mobile-first web app that downloads a video from a pasted link.

- Backend: Flask + yt-dlp + ffmpeg (Docker Space, free CPU tier).
- One page: paste a link, pick a quality, download the file.
- Limits: 30 minutes duration, 300 MB file, 15 jobs per IP per hour, 2 concurrent jobs, files deleted after 30 minutes.
