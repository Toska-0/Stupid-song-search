# Telegram Track List Bot

Telegram bot that accepts plain-text track lists and searches for matching audio in Internet Archive.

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

The bot searches Internet Archive and sends only files whose item metadata explicitly declares a Creative Commons or Public Domain license. Mainstream commercial tracks may not be available in this source; those tracks will be listed as not found.

## Deploy on Render (free Web Service)

This version uses Telegram webhooks, not long-running polling.

1. Create a **Web Service** connected to this repository and the `main` branch.
2. Select **Python 3**.
3. Set **Build Command** to `pip install -r requirements.txt`.
4. Set **Start Command** to `python main.py`.
5. Select the **Free** instance type if available.
6. Add the environment variable `BOT_TOKEN` with your Telegram bot token.
7. Deploy. The app reads `RENDER_EXTERNAL_URL` and `PORT` automatically and registers its Telegram webhook on startup.

The root URL (`/`) is a health-check endpoint.

### Free-tier behavior

Render Free Web Services spin down after 15 minutes without inbound traffic and can take about a minute to wake up. A Telegram update sent while the service is asleep may be delayed while Render starts the app; webhook delivery can be retried by Telegram. This is free hosting, not guaranteed 24/7 uptime.

## Run locally

1. Install Python 3.11 or newer.
2. Install dependencies: `pip install -r requirements.txt`.
3. Configure a public HTTPS webhook URL in `RENDER_EXTERNAL_URL` and set `BOT_TOKEN`.
4. Run: `python main.py`.

No Yandex Music token, playlist URL, Railway configuration, or GitHub Actions runner is required.
