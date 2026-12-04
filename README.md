# Rutube Download Manager

Веб-сервис для скачивания видео с [Rutube](https://rutube.ru): MP4 в доступном качестве,
аудио в MP3, вертикальные ролики Shorts/Yappy, а также плейлисты и каналы целиком.

**Живой пример:** <https://rutubedl.ru>

> Self-hosted downloader for Rutube (video / Shorts / Yappy / playlists), MP4 and
> MP3 output, streaming download without server-side queueing.

## Возможности

- **Без установки и регистрации** — вставил ссылку, получил файл.
- **Видео MP4** в доступном для ролика разрешении (от 360p до 4K), выбор качества в карточке.
- **Аудио MP3** — извлечение аудиодорожки через ffmpeg (`libmp3lame`, 192 кбит/с);
  если ffmpeg недоступен, отдаётся исходный `.m4a`.
- **Shorts и Yappy** — тип ссылки определяется автоматически.
- **Плейлисты и каналы** — подгрузка списка, выбор видео галочками, до 50 за раз
  (`playlist`/`plst`, `channel`/`person`).
- **Потоковая отдача** — файл начинает идти сразу, не дожидаясь полной загрузки на сервер.
  Память при этом ограничена в байтах, а не в «сегментах»: на каждый качаемый
  сегмент — свой буфер фиксированной ёмкости (`RutubeVideo.SEGMENT_BUFFER_CHUNKS`),
  суммарно `workers × chunks × CHUNK_SIZE` (по умолчанию ~16 МБ). Раньше окно
  мерилось сегментами, а сегмент 4K-потока — это десятки мегабайт: сервер на
  951 МБ уходил в OOM или в троттлинг с полной остановкой выдачи.
- **Массовый ввод** — несколько ссылок по одной на строку.
- SEO-разметка, `sitemap.xml`, `robots.txt`, инструкционные страницы из `content.py`.

## Быстрый старт

### Docker

```bash
docker compose up -d --build
# http://localhost:5000
```

`docker-compose.yml` поднимает контейнер с ffmpeg, пробрасывает `./downloads` и `./data`.

### Вручную

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

# продакшен-режим: waitress, потоковый WSGI-сервер
./venv/bin/python -c "from waitress import serve; from app import app; serve(app, host='127.0.0.1', port=5000, threads=32)"

# либо простой запуск для разработки
./venv/bin/python app.py
```

Нужен `ffmpeg` в PATH — только для конвертации в MP3.

## Конфигурация

Все переменные опциональны, значения в скобках — по умолчанию.

| Переменная | Назначение |
|---|---|
| `PORT` (`5000`) | порт HTTP |
| `RUTUBE_WORKERS` (`2`) | число фоновых воркеров очереди |
| `RUTUBE_DOWNLOAD_DIR` | каталог временных файлов |
| `RUTUBE_DB_PATH` | путь к SQLite (задачи и счётчики) |
| `RUTUBE_SITE_URL` (`https://rutubedl.ru`) | публичный origin: используется в canonical, `og:url`, `sitemap.xml`, `robots.txt`. Ставится на свой домен |
| `RUTUBE_ORG_NAME` (`Rutube Download Manager`) | имя в JSON-LD и `llms.txt` |
| `RUTUBE_ADS` (`1`) | `0` полностью выключает рекламные блоки |
| `RUTUBE_ADS_FLOOR_DESKTOP` / `RUTUBE_ADS_FLOOR_MOBILE` | id рекламных блоков; см. замечание ниже |
| `RUTUBE_TERMS_EMAIL` / `RUTUBE_TERMS_UPDATED` / `RUTUBE_PRIVACY_UPDATED` | реквизиты и дата в `/terms` и `/privacy` |
| `RUTUBE_STATS_BASE_DOWNLOADS` / `RUTUBE_STATS_BASE_BYTES` | стартовые значения счётчика статистики |

## Структура

```
app.py            Flask-приложение: маршруты, стриминг, sitemap/robots, инструкционные страницы
downloader.py     очередь задач и скачивание (m3u8/HLS, конвертация в MP3)
rutube.py         клиент API Rutube: определение типа ссылки, плейлисты, каналы
content.py        тексты инструкционных страниц (длинный хвост запросов)
stats.py          счётчики скачиваний
templates/        index.html, guide.html, юридические страницы, рекламные включаемые файлы
static/           css/js/иконки
```

## Как добавить инструкцию

В `content.py` добавь элемент в список `GUIDES` (`slug`, `title`, `h1`, `description`,
`facts`, `steps`, `faqs`, `related`, `updated`) — маршрут зарегистрируется сам,
страница попадёт в `sitemap.xml` и во внутреннюю перелинковку.

Правило: в `GUIDES` попадает только то, что сервис действительно делает.

## Про рекламные блоки

Формат `floorAd` привязан к платформе, под которой блок создан в кабинете рекламной
системы: `platform: "desktop"` не отрисуется на телефоне и наоборот. Поэтому нужны
два блока (десктоп + touch), их id задаются через `RUTUBE_ADS_FLOOR_DESKTOP` и
`RUTUBE_ADS_FLOOR_MOBILE`.

## Дисклеймер

Проект **не является официальным** и не аффилирован с Rutube. Используется тот же
открытый API плеера; сервис не обходит приватность и не скачивает удалённые или
закрытые ролики. Скачивайте только контент, на который у вас есть права или
разрешение правообладателя. Полный текст условий и политика конфиденциальности —
на страницах `/terms` и `/privacy` развёрнутого сайта.

## Лицензия

MIT — см. [LICENSE](LICENSE). Лицензия распространяется только на код этого
репозитория и не даёт никаких прав на контент видеохостинга Rutube; сам сервис
не аффилирован с Rutube (см. дисклеймер выше).
