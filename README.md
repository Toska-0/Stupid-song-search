# Telegram Track List Bot

Telegram-бот принимает список треков текстом, ищет совпадения в нескольких источниках и отправляет найденное аудио.

## Формат ввода

Один трек на строку:

```text
Silo, Steven Cranberry — meaningful love
Softwilly, Yung Kage, isaacwhy, Sadfriendd — KEEP IT UP
yun head — Wasting Time
```

Поддерживаются нумерация и маркеры. До 300 треков за сообщение.

## Источники

| Источник | Что отдаёт | Покрытие |
|----------|------------|----------|
| **Deezer** | превью ~30 сек | очень высокое (популярные треки) |
| **iTunes** | превью ~30 сек | очень высокое |
| **Free To Use** | полный MP3 | royalty-free каталог |
| **Jamendo** | полный MP3 | Creative Commons (нужен `JAMENDO_CLIENT_ID`) |
| **Internet Archive** | полный MP3 | только с явной CC / Public Domain лицензией |
| **Яндекс Музыка** | полные треки при наличии доступа | личный OAuth-токен добавляется в `/settings` |
| **Свои API** | по URL-шаблону | настраивается в `/settings` |

По умолчанию включены Deezer + iTunes + Free To Use + Jamendo.  
Archive выключен по умолчанию (медленно и узкий каталог).

Превью — это не полные треки, зато бот **реально находит** массовую музыку. Полные файлы приходят из Free To Use / Jamendo / Archive / кастомных источников.

При отправке аудио бот задаёт название композиции без `.mp3`, заполняет поле исполнителя (включая нескольких исполнителей, если источник их вернул) и прикрепляет обложку альбома, когда источник её предоставляет. Обложка автоматически приводится к JPEG до 320×320 и менее 200 КБ; если Telegram не принимает изображение, аудио отправляется без него.

## Команды

- `/start` — описание
- `/settings` — включить/выключить источники, добавить свой API и личный токен Яндекс Музыки
- `/help` — то же, что start

## Деплой на Render (Free Web Service)

1. Web Service → этот репозиторий, ветка `main`
2. Runtime: **Python 3**
3. Build: `pip install -r requirements.txt`
4. Start: `python main.py`
5. Env: `BOT_TOKEN` = токен от @BotFather
6. Опционально: `JAMENDO_CLIENT_ID`

Личный токен Яндекс Музыки добавляется самим пользователем в `/settings` → «Яндекс Музыка». Токены хранятся отдельно для каждого Telegram-пользователя в SQLite и шифруются ключом, производным от `BOT_TOKEN`. Исходное сообщение с токеном бот пытается удалить. Для сохранения базы между пересозданиями Render-инстанса укажите `TOKEN_DB_PATH` на подключённый persistent disk.

`RENDER_EXTERNAL_URL` и `PORT` подставляются Render автоматически. Webhook регистрируется при старте.

Free-инстанс засыпает без трафика ~15 минут — первый апдейт после сна может прийти с задержкой.

## Локально

Нужен публичный HTTPS URL для webhook (например ngrok):

```bash
pip install -r requirements.txt
export BOT_TOKEN=...
export RENDER_EXTERNAL_URL=https://your-tunnel.example
python main.py
```

## Свой источник

В `/settings` → «Добавить свой источник»:

```text
Мой API | https://example.com/search?q={query}
```

Плейсхолдеры: `{query}`, `{artist}`, `{title}`.  
Ответ: JSON-массив или объект с `results` / `data` / `tracks`.  
У каждого элемента: `artist`, `title`, `url` (https).
