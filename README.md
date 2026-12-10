# Telegram Track List Bot

Telegram bot that accepts **plain-text track lists** and searches for matching audio in Internet Archive.

## Input format

Send one track per line:

```text
Silo, Steven Cranberry — meaningful love
Softwilly, Yung Kage, isaacwhy, Sadfriendd — KEEP IT UP
Softwilly, Yung Kage, Yumi — XXXMETAKNIGHT
yun head — Wasting Time
```

Numbered and bulleted lines are also accepted. Up to 30 tracks are processed per message.

## Audio source and licensing

The bot searches Internet Archive and sends only files whose item metadata explicitly declares a Creative Commons or Public Domain license. It does not download arbitrary copyrighted recordings. Mainstream commercial tracks may not be available in this source; those tracks will be listed as not found.

## Run locally

1. Install Python 3.11 or newer.
2. Install dependencies: `pip install -r requirements.txt`.
3. Set the environment variable `BOT_TOKEN` to your Telegram bot token.
4. Run: `python main.py`.

No Yandex Music token, playlist URL, Railway configuration, or GitHub Actions runner is required by the application.

## Deploy

Use a persistent Python worker/host and set `BOT_TOKEN` in its environment. GitHub Actions is not used as a permanent bot host.
