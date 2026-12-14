# Music Downloader Web App

Веб-приложение на базе Flask и Gunicorn для поиска дискографий и отдельных альбомов на сайте `music.pesni.me`, скачивания треков через внешний браузер Chromium (Chrome DevTools Protocol), простановки ID3-тегов (`mutagen`) и упаковки результата в ZIP-архив с трансляцией прогресса через SSE.

## Особенности
- **Поиск и каталог**: поиск артистов и загрузка списков альбомов с кэшированием в Redis.
- **Лёгкий контейнер без встроенного браузера**: взаимодействие с Chromium идёт через нативный CDP-клиент (`websocket-client`) по адресу `BROWSER_CDP_URL`.
- **Живая консоль (SSE)**: пошаговый прогресс транслируется в веб-интерфейс в реальном времени.
- **ID3-теги и ZIP-архив**: автоматическая очистка названий и упаковка в `/app/static/downloads/`.
- **Надёжность и наблюдаемость**: хранение флагов отмены в Redis, история запросов в PostgreSQL, эндпоинт `/health` и запуск на Gunicorn.

## Как запустить (Docker Compose)

1. Запустите Chromium на хосте с включённым портом отладки CDP:
   ```bash
   chrome --headless --remote-debugging-port=9222 --remote-debugging-address=0.0.0.0
   ```
2. Скопируйте `.env.example` в `.env` (или используйте значения по умолчанию из `compose.yaml`):
   ```bash
   cp .env.example .env
   ```
3. Поднимите окружение (`app` + `postgres` + `redis`):
   ```bash
   docker compose up -d --build
   ```
4. Откройте в браузере: **[http://localhost:5000](http://localhost:5000)** (проверка здоровья: `GET /health`).

## Технологии
- **Backend**: Python 3.12, Flask, Gunicorn, CDP (`websocket-client`), Mutagen (ID3).
- **Data & Cache**: PostgreSQL 16, Redis 7.
- **Frontend**: HTML5, CSS3, Vanilla JS, Server-Sent Events (SSE).
- **Deployment**: Multi-stage Docker (`python:3.12-alpine`), Docker Compose (`compose.yaml`).
