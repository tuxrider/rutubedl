from __future__ import annotations

import json
import queue
import threading
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from flask import (Flask, Response, jsonify, render_template, request,
                   send_file, stream_with_context)

import rutube
from downloader import (DOWNLOAD_DIR, STATUS_DONE, STATUS_ERROR,
                        STATUS_QUEUED, task_manager)

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max body

MAX_QUEUE_BATCH = 50


# --------------------------------------------------------------------------
# SSE: поток событий прогресса
# --------------------------------------------------------------------------
class SSEBroker:
    def __init__(self):
        self._queue: 'queue.Queue[dict]' = queue.Queue(maxsize=1000)
        self._lock = threading.Lock()

    def publish(self, data: dict):
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            # Старые события выкидываем, новые важнее
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(data)
            except Exception:
                pass

    def subscribe(self):
        """Бесконечный генератор SSE-событий."""
        while True:
            try:
                data = self._queue.get(timeout=15)
            except queue.Empty:
                # heartbeat
                yield ': ping\n\n'
                continue
            yield f'data: {json.dumps(data, ensure_ascii=False)}\n\n'


sse_broker = SSEBroker()
# Все события менеджера задач дублируются в SSE-брокер
task_manager.subscribe(sse_broker.publish)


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
    root = request.url_root.rstrip('/')
    content = f"""User-agent: *
Allow: /
Disallow: /api/tasks/events
Disallow: /api/stream

Sitemap: {root}/sitemap.xml
"""
    return Response(content, mimetype='text/plain')


@app.route('/sitemap.xml')
def sitemap_xml():
    root = request.url_root.rstrip('/')
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>{root}/</loc>
    <lastmod>{now}</lastmod>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>
"""
    return Response(content, mimetype='application/xml')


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
    sse_broker.publish({'type': 'deleted', 'task_id': task_id})
    return jsonify({'ok': True})


@app.route('/api/tasks/events', methods=['GET'])
def task_events():
    """SSE-поток: прогресс и статусы задач."""
    return Response(
        stream_with_context(sse_broker.subscribe()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive',
        }
    )


@app.route('/api/status', methods=['GET'])
def server_status():
    return jsonify(task_manager.stats())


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
            try:
                for chunk in video.iter_segments():
                    yield chunk
            except Exception as e:
                app.logger.error(f'Ошибка стриминга видео: {e}')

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
            ffmpeg = _sh.which('ffmpeg')
            if not ffmpeg:
                # Нет ffmpeg — отдаём аудио-исходник без конвертации
                for chunk in source.iter_segments():
                    yield chunk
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
                    yield item
            finally:
                proc.wait(timeout=15)
                if proc.returncode not in (0, None):
                    app.logger.error(f'ffmpeg завершился с кодом {proc.returncode}')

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
