# Yandex Music Playlist Bot

Telegram bot that reads a Yandex Music playlist and lets a user select tracks from its metadata. It does not bypass DRM or subscription restrictions and does not download protected audio.

## Railway deployment

1. Create a Railway project and deploy this GitHub repository.
2. Railway detects the Dockerfile automatically.
3. In the service Variables, add BOT_TOKEN.
4. Optionally add YANDEX_MUSIC_TOKEN if you have authorized API access.
5. Deploy and check the deployment logs.

No public domain or exposed port is required: the bot uses Telegram long polling.

## Local run

Python 3.12+: install requirements with pip, set BOT_TOKEN, then run python main.py.
