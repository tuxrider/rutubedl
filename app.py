from __future__ import annotations

import json
import os
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (Flask, Response, jsonify, render_template, request,
                   send_file, stream_with_context)
from werkzeug.middleware.proxy_fix import ProxyFix

import content
import rutube
from downloader import (DOWNLOAD_DIR, STATUS_DONE, STATUS_ERROR,
                        STATUS_QUEUED, task_manager)
from stats import MIN_COUNTED_BYTES, stats

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max body

# nginx — единственный публичный вход: он терминит TLS и проставляет
# X-Forwarded-Proto / X-Forwarded-Host. Без ProxyFix Flask строит
# request.url_root как http://... — и канонический URL, og:url и весь
# sitemap.xml уходят на http (который отвечает 301).
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Статика версионируется (?v=...), поэтому её можно кэшировать надолго.
# Долгий max-age без версии ломал бы показ обновлённого CSS/JS после деплоя.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = timedelta(days=30)

MAX_QUEUE_BATCH = 50

# --------------------------------------------------------------------------
# Реквизиты правовых документов: «Условия использования сервиса» (/terms)
# и «Политика конфиденциальности» (/privacy).
# Обязательно замените контактный e-mail на свой: на него приходят
# обращения пользователей и претензии правообладателей.
# --------------------------------------------------------------------------
TERMS_EMAIL = os.environ.get('RUTUBE_TERMS_EMAIL', 'constantine.litvinenko@yandex.ru')
TERMS_UPDATED = os.environ.get('RUTUBE_TERMS_UPDATED', '03.10.2026')


# --------------------------------------------------------------------------
# Реклама РСЯ (Яндекс) — Floor Ad: sticky-лента, выезжающая снизу экрана.
# Выводится на главной через templates/_ads_slot.html, загрузчик (context.js)
# — через templates/_ads_loader.html один раз в <head>.
#
# Ключевое (проверено по исходнику https://yandex.ru/ads/system/context.js):
# тип floorAd ЖЁСТКО привязан к платформе, под которой блок создан в кабинете:
#   platform "desktop" -> рисуется только на ПК и только при innerWidth >= ~764px
#                         (в коде: 2*(18+0)+728, порог 728 = ширина рекламного места)
#   platform "touch"   -> рисуется только на тач-устройствах
# Чужая платформа = PLATFORM_MISMATCH_NO_RENDER, т.е. молча «нет рекламы».
# Поэтому один и тот же block R-A-20365352-13 на телефоне не покажется НИКОГДА:
# для мобильных нужен отдельный Floor Ad блок в кабинете (platform "touch"),
# его id — в RUTUBE_ADS_FLOOR_MOBILE.
#
# Отключить рекламу (например, в разработке): RUTUBE_ADS=0
# --------------------------------------------------------------------------
ADS_ENABLED = os.environ.get('RUTUBE_ADS', '1').strip().lower() not in (
    '0', 'false', 'no', 'off')
ADS_FLOOR_DESKTOP = os.environ.get('RUTUBE_ADS_FLOOR_DESKTOP', 'R-A-20365352-13').strip()
# Мобильный Floor Ad (создан в кабинете как отдельный блок под touch);
# пусто = на смартфонах/планшетах рекламы не будет вовсе.
ADS_FLOOR_MOBILE = os.environ.get('RUTUBE_ADS_FLOOR_MOBILE', 'R-A-20365352-14').strip()


# --------------------------------------------------------------------------
# Публичный origin сайта. Канонические URL (canonical, og:url, sitemap, robots)
# должны быть КОНСТАНТОЙ, а не производной от заголовка Host: иначе зеркало на
# www или любой чужой Host порождает «свой» canonical. Для разработки/зеркала:
# RUTUBE_SITE_URL.
# --------------------------------------------------------------------------
SITE_URL = os.environ.get('RUTUBE_SITE_URL', 'https://rutubedl.ru').rstrip('/')
ORG_NAME = os.environ.get('RUTUBE_ORG_NAME', 'Rutube Download Manager')

_MONTHS_RU = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
              'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')


@app.template_filter('strftime_ru')
def strftime_ru(iso_date: str) -> str:
    """'2026-11-30' -> '30 ноября 2026' (для «Обновлено …» в шаблонах)."""
    try:
        d = datetime.strptime(str(iso_date), '%Y-%m-%d')
    except (TypeError, ValueError):
        return str(iso_date)
    return f'{d.day} {_MONTHS_RU[d.month - 1]} {d.year}'


def _static_mtime() -> float:
    """Самая свежая mtime среди static-файлов (0, если каталога нет)."""
    try:
        files = [p for p in Path(app.static_folder).rglob('*') if p.is_file()]
        return max((p.stat().st_mtime for p in files), default=0)
    except OSError:
        return 0.0


def _content_mtime() -> float:
    """Когда менялся контент сайта: шаблоны + статика + сам app.py."""
    stamps = [_static_mtime(), os.path.getmtime(__file__)]
    tpl = Path(app.root_path) / 'templates'
    try:
        stamps += [p.stat().st_mtime for p in tpl.glob('*.html')]
    except OSError:
        pass
    return max(s for s in stamps if s)


# Кэш-бастер для /static (?v=...): меняется, когда меняется любой static-файл
# (или контент страницы) — см. inject_seo_globals и templates/index.html.
ASSET_VERSION = str(int(_content_mtime())) or 'dev'


def _tpl_mtime(name: str) -> float:
    p = Path(app.root_path) / 'templates' / name
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _iso_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d')


@app.context_processor
def inject_seo_globals():
    return {
        'site_url': SITE_URL,
        'asset_version': ASSET_VERSION,
        'org_name': ORG_NAME,
        'site_updated': _iso_date(_content_mtime()),
        'guides': content.nav_items(),
        'guides_by_slug': content.GUIDES_BY_SLUG,
    }


@app.context_processor
def inject_ads_flag():
    return {
        'ads_enabled': ADS_ENABLED,
        'ads_floor_desktop': ADS_FLOOR_DESKTOP,
        'ads_floor_mobile': ADS_FLOOR_MOBILE,
    }


# --------------------------------------------------------------------------
# Задачи: служебные хелперы
# --------------------------------------------------------------------------
def frontend_safe_task(task: dict) -> dict:
    """Очищаем задачу от служебных полей? Пока оставляем как есть."""
    if task is None:
        return None
    return dict(task)


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
@app.route('/')
def index():
    return render_template('index.html')


# --------------------------------------------------------------------------
# SEO: robots.txt и sitemap.xml
# --------------------------------------------------------------------------
@app.route('/robots.txt')
def robots_txt():
    # Раньше были точечные Disallow (/api/tasks/events, /api/stream):
    # /api/stream-audio, /api/status и /api/files/ оставались открыты для
    # краулеров. Всё /api — служебное, в индексе ему делать нечего.
    content = f"""User-agent: *
Allow: /static/
Disallow: /api/

Sitemap: {SITE_URL}/sitemap.xml
"""
    return Response(content, mimetype='text/plain')


@app.route('/sitemap.xml')
def sitemap_xml():
    root = SITE_URL
    # lastmod обязано отражать реальное изменение документа. Подстановка
    # «сегодня» на каждый запрос обесценивает поле: поисковик перестаёт ему
    # верить, а краулинг получает ложный сигнал обновления.
    entries = [dict(loc=f'{root}/',
                    lastmod=_iso_date(max(_tpl_mtime('index.html'), _static_mtime())),
                    changefreq='weekly', priority='1.0')]
    entries += [dict(loc=f'{root}/{g["slug"]}', lastmod=g['updated'],
                     changefreq='monthly', priority='0.8')
                for g in content.GUIDES]
    entries += [dict(loc=f'{root}/{page}', lastmod=_iso_date(_tpl_mtime(f'{page}.html')),
                     changefreq='monthly', priority='0.3')
                for page in ('terms', 'privacy')]

    urls = '\n'.join(
        f"""  <url>
    <loc>{e['loc']}</loc>
    <lastmod>{e['lastmod']}</lastmod>
    <changefreq>{e['changefreq']}</changefreq>
    <priority>{e['priority']}</priority>
  </url>""" for e in entries)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{urls}
</urlset>
"""
    return Response(xml, mimetype='application/xml')


# --------------------------------------------------------------------------
# Условия использования сервиса
# --------------------------------------------------------------------------
@app.route('/terms')
def terms():
    return render_template('terms.html',
                           contact_email=TERMS_EMAIL,
                           doc_updated=TERMS_UPDATED)


# --------------------------------------------------------------------------
# Политика конфиденциальности
# --------------------------------------------------------------------------
PRIVACY_UPDATED = os.environ.get('RUTUBE_PRIVACY_UPDATED', '03.10.2026')


@app.route('/privacy')
def privacy():
    return render_template('privacy.html',
                           contact_email=TERMS_EMAIL,
                           doc_updated=PRIVACY_UPDATED)


# --------------------------------------------------------------------------
# Инструкционные страницы (длинный хвост). Текст живёт в content.py,
# маршруты регистрируются списком — иначе каждая новая страница требовала бы
# нового @route и дублирования в sitemap.
# --------------------------------------------------------------------------
def _make_guide_view(slug: str):
    def view():
        return render_template('guide.html', guide=content.GUIDES_BY_SLUG[slug])
    view.__name__ = 'guide_' + slug.replace('-', '_')
    return view


for _guide in content.GUIDES:
    app.add_url_rule('/' + _guide['slug'], endpoint=_guide['slug'],
                     view_func=_make_guide_view(_guide['slug']))


# --------------------------------------------------------------------------
# llms.txt — экспериментальный формат: краткое описание сайта для ИИ-краулеров.
# На позиции в Google НЕ влияет; здесь потому, что страницы-инструкции легко
# перечислить, а цена — один текстовый ответ.
# --------------------------------------------------------------------------
@app.route('/llms.txt')
def llms_txt():
    g = content.GUIDES
    lines = [
        f'# {ORG_NAME}',
        '',
        '> Веб-сервис для скачивания видео с Rutube: MP4 в доступном качестве (вплоть '
        'до 4K), извлечение аудио в MP3 192 кбит/с, поддержка Shorts и Yappy, '
        'массовое скачивание ссылок и плейлистов/каналов (до 50 роликов за раз). '
        'Без регистрации и водяных знаков. Язык интерфейса — русский.',
        '',
        '## Инструмент',
        f'- [{ORG_NAME}]({SITE_URL}/): главная страница, принимает до нескольких ссылок '
        'по одной на строку',
        '',
        '## Инструкции',
    ]
    lines += [f'- [{x["h1"]}]({SITE_URL}/{x["slug"]}): {x["description"]}' for x in g]
    lines += [
        '',
        '## Правовое',
        f'- [Условия использования сервиса]({SITE_URL}/terms): неофициальный статус, '
        'ограничения ответственности, контактный e-mail',
        f'- [Политика конфиденциальности]({SITE_URL}/privacy): какие данные обрабатываются',
        '',
        '## Примечания',
        '- Сервис не обходит приватность и не скачивает удалённые или закрытые ролики.',
        '- Отдаётся исходный поток Rutube; своих водяных знаков не добавляется.',
        '- Скачивать разрешено только контент, на который у пользователя есть права '
        'или разрешение правообладателя.',
        f'- Контакт: {TERMS_EMAIL}',
    ]
    return Response('\n'.join(lines) + '\n', mimetype='text/plain')


# --------------------------------------------------------------------------
# Favicon: несколько роботов и браузеров по умолчанию запрашивают
# /favicon.ico в корне сайта, поэтому отдаём его напрямую (200 OK).
# --------------------------------------------------------------------------
@app.route('/favicon.svg')
def favicon_svg():
    return app.send_static_file('img/favicon.svg')


@app.route('/favicon.ico')
def favicon_ico():
    # Настоящий ICO-файл, доступный по прямой ссылке (200 OK).
    ico_path = Path(app.static_folder) / 'img' / 'favicon.ico'
    return Response(ico_path.read_bytes(), mimetype='image/x-icon')




# --------------------------------------------------------------------------
# API: метаданные
# --------------------------------------------------------------------------
@app.route('/api/fetch-meta', methods=['POST'])
def fetch_meta():
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'Необходимо указать URL'}), 400

    try:
        kind = rutube.classify_url(url)
        if kind in ('playlist', 'channel'):
            items = (rutube.get_playlist_videos(url) if kind == 'playlist'
                     else rutube.get_channel_videos(url))
            if not items:
                return jsonify({'error': 'В плейлисте/канале нет видео'}), 404
            return jsonify({
                'kind': kind,
                'url': url,
                'count': len(items),
                'items': items[:MAX_QUEUE_BATCH],
            })

        rt = rutube.Rutube(url)
        meta = rt.metadata()
        return jsonify({'kind': 'video', 'data': meta})

    except Exception as e:
        return jsonify({'error': f'Ошибка парсинга: {e}'}), 500


# --------------------------------------------------------------------------
# API: задачи (очередь)
# --------------------------------------------------------------------------
@app.route('/api/tasks', methods=['POST'])
def create_tasks():
    data = request.get_json(silent=True) or {}
    urls = data.get('urls') or data.get('url')
    if not urls:
        return jsonify({'error': 'Не указаны ссылки'}), 400

    if isinstance(urls, str):
        urls = [u.strip() for u in urls.splitlines() if u.strip()]
    elif isinstance(urls, list):
        urls = [str(u).strip() for u in urls if str(u).strip()]
    else:
        return jsonify({'error': 'Неверный формат ссылок'}), 400

    fmt = (data.get('format') or 'video').lower()
    if fmt not in ('video', 'mp3'):
        fmt = 'video'

    resolution = data.get('resolution')
    if resolution is not None and str(resolution).lower() not in ('best', 'auto'):
        try:
            int(resolution)
        except (TypeError, ValueError):
            resolution = None

    if not urls:
        return jsonify({'error': 'Нет валидных ссылок'}), 400
    if len(urls) > MAX_QUEUE_BATCH:
        urls = urls[:MAX_QUEUE_BATCH]

    ids = task_manager.add_tasks(urls, fmt=fmt, max_items=MAX_QUEUE_BATCH,
                                 resolution=resolution)
    tasks = [frontend_safe_task(task_manager.get_task(i)) for i in ids]
    return jsonify({'tasks': tasks, 'count': len(tasks)}), 201


@app.route('/api/tasks', methods=['GET'])
def list_tasks():
    try:
        limit = min(int(request.args.get('limit', 100)), 200)
    except ValueError:
        limit = 100
    status = request.args.get('status')
    tasks = task_manager.list_tasks(limit=limit, status=status)
    return jsonify({'tasks': [frontend_safe_task(t) for t in tasks]})


@app.route('/api/tasks/<int:task_id>', methods=['GET'])
def get_task(task_id: int):
    task = task_manager.get_task(task_id)
    if not task:
        return jsonify({'error': 'Задача не найдена'}), 404
    return jsonify({'task': frontend_safe_task(task)})


@app.route('/api/tasks/<int:task_id>', methods=['DELETE'])
def delete_task(task_id: int):
    ok = task_manager.delete_task(task_id)
    if not ok:
        return jsonify({'error': 'Задача не найдена'}), 404
    return jsonify({'ok': True})


@app.route('/api/status', methods=['GET'])
def server_status():
    return jsonify(task_manager.stats())


@app.route('/api/stats', methods=['GET'])
def public_stats():
    """Публичные счётчики загрузок — для строки статистики на главной."""
    return jsonify(stats.snapshot()), 200, {'Cache-Control': 'public, max-age=60'}


# --------------------------------------------------------------------------
# Файлы: скачивание результата
# --------------------------------------------------------------------------
@app.route('/api/files/<path:filename>', methods=['GET'])
def download_file(filename: str):
    """Отдача готового файла по имени."""
    # Защита от path traversal
    safe_name = Path(filename).name
    file_path = DOWNLOAD_DIR / safe_name
    if not file_path.exists():
        return jsonify({'error': 'Файл не найден'}), 404
    return send_file(file_path, as_attachment=True, download_name=safe_name)


# --------------------------------------------------------------------------
# Мгновенное потоковое скачивание
# --------------------------------------------------------------------------
def _stream_filename(rt, video, ext: str) -> str:
    safe_title = rutube.sanitize_filename(rt.title or rt.video_id)
    return f'{safe_title}_{video.resolution}.{ext}'


def _content_disposition(rt, filename: str) -> str:
    # ASCII-fallback обязан быть чистым ASCII (HTTP-заголовки = latin-1)
    ext = filename.rsplit('.', 1)[-1] if '.' in filename else 'mp4'
    ascii_filename = f'{rt.video_id}.{ext}'
    encoded = urllib.parse.quote(filename)
    return (
        f'attachment; filename="{ascii_filename}"; '
        f"filename*=UTF-8''{encoded}"
    )


@app.route('/api/stream', methods=['GET'])
def stream_video():
    """Мгновенная потоковая отдача MP4-видео."""
    url = request.args.get('url')
    resolution = request.args.get('resolution', 'best')

    if not url:
        return 'Отсутствуют параметры', 400

    try:
        rt = rutube.Rutube(url)

        if resolution == 'best':
            video = rt.get_best()
        else:
            video = rt.get_by_resolution(int(resolution))
        if not video:
            return 'Разрешение не найдено', 404

        filename = _stream_filename(rt, video, 'mp4')

        def generate():
            sent = 0
            completed = False
            try:
                for chunk in video.iter_segments():
                    sent += len(chunk)
                    yield chunk
                completed = True
            except Exception as e:
                app.logger.error(f'Ошибка стриминга видео: {e}')
            finally:
                # Засчитываем только полностью отданную загрузку
                if completed and sent >= MIN_COUNTED_BYTES:
                    stats.add_download('video', sent)

        # Отдаём поток сразу (chunked transfer-encoding без Content-Length),
        # чтобы первый байт ушёл мгновенно, не дожидаясь оценки размера.
        return Response(
            stream_with_context(generate()),
            mimetype='video/mp4',
            headers={
                'Content-Disposition': _content_disposition(rt, filename),
                'Cache-Control': 'no-cache, no-store, must-revalidate',
                'X-Accel-Buffering': 'no',
            }
        )
    except Exception as e:
        return f'Ошибка скачивания: {str(e)}', 500


@app.route('/api/stream-audio', methods=['GET'])
def stream_audio():
    """Мгновенная потоковая конвертация в MP3."""
    url = request.args.get('url')

    if not url:
        return 'Отсутствуют параметры', 400

    try:
        rt = rutube.Rutube(url)
        # Пытаемся взять аудиодорожку, иначе видео (ffmpeg извлечёт звук)
        source = rt.get_audio() or rt.get_best()
        if source is None:
            return 'Не удалось получить аудио', 404

        filename = _stream_filename(rt, source, 'mp3')
        total_size = 0  # при конвертации размер неизвестен заранее -> chunked

        def generate():
            import subprocess
            import shutil as _sh
            import queue as _queue
            sent = 0
            completed = False
            proc = None
            try:
                ffmpeg = _sh.which('ffmpeg')
                if not ffmpeg:
                    # Нет ffmpeg — отдаём аудио-исходник без конвертации
                    for chunk in source.iter_segments():
                        sent += len(chunk)
                        yield chunk
                    completed = True
                    return

                # ffmpeg читает поток из stdin, пишет MP3 в stdout.
                # Важно: stdout читаем в отдельном потоке, иначе большой ввод
                # заполнит pipe-буфер ffmpeg → deadlock (клиент не получает ответ).
                cmd = [ffmpeg, '-y', '-i', 'pipe:0', '-vn',
                       '-acodec', 'libmp3lame', '-b:a', '192k', '-f', 'mp3', 'pipe:1']
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=1024 * 1024
                )
                q: '_queue.Queue' = _queue.Queue()

                def reader():
                    try:
                        while True:
                            data = proc.stdout.read(64 * 1024)
                            if not data:
                                break
                            q.put(data)
                    finally:
                        q.put(None)

                import threading as _threading
                th = _threading.Thread(target=reader, daemon=True)
                th.start()
                try:
                    # Подаём сегменты в ffmpeg
                    for chunk in source.iter_segments():
                        proc.stdin.write(chunk)
                    proc.stdin.close()
                    # Выдаём MP3-чанки по мере поступления
                    while True:
                        item = q.get()
                        if item is None:
                            break
                        sent += len(item)
                        yield item
                    completed = True
                finally:
                    proc.wait(timeout=15)
                    if proc.returncode not in (0, None):
                        app.logger.error(f'ffmpeg завершился с кодом {proc.returncode}')
            finally:
                # Засчитываем только полностью отданную загрузку
                if completed and sent >= MIN_COUNTED_BYTES:
                    stats.add_download('audio', sent)

        return Response(
            stream_with_context(generate()),
            mimetype='audio/mpeg',
            headers={
                'Content-Disposition': _content_disposition(rt, filename),
                'Cache-Control': 'no-cache, no-store, must-revalidate',
                'X-Accel-Buffering': 'no',
            }
        )
    except Exception as e:
        return f'Ошибка скачивания: {str(e)}', 500


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Не найдено'}), 404
    return render_template('index.html'), 404


@app.errorhandler(500)
def server_error(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Внутренняя ошибка сервера'}), 500
    return render_template('index.html'), 500


if __name__ == '__main__':
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    # threaded=True важен для SSE: параллельные запросы не блокируются долгим SSE-соединением
    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
