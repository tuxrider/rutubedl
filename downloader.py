from __future__ import annotations

import json
import os
import queue
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

import rutube
from stats import stats

# --- Константы ---
STATUS_QUEUED = 'queued'
STATUS_DOWNLOADING = 'downloading'
STATUS_DONE = 'done'
STATUS_ERROR = 'error'

BASE_DIR = Path(__file__).resolve().parent

# Пути настраиваются через env (для Docker) и по умолчанию локальные
DOWNLOAD_DIR = Path(os.environ.get('RUTUBE_DOWNLOAD_DIR', str(BASE_DIR / 'downloads')))
DB_PATH = Path(os.environ.get('RUTUBE_DB_PATH', str(BASE_DIR / 'data.db')))

# Создаём каталог для загрузок при импорте
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

WORKERS_DEFAULT = 2
WORKERS = int(os.environ.get('RUTUBE_WORKERS', str(WORKERS_DEFAULT)))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskStore:
    """SQLite-хранилище задач с потокобезопасным доступом."""

    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock, self._connect() as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url TEXT NOT NULL,
                    video_id TEXT,
                    video_type TEXT,
                    title TEXT,
                    author TEXT,
                    thumbnail TEXT,
                    resolution TEXT,
                    fmt TEXT NOT NULL DEFAULT 'video',
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress REAL NOT NULL DEFAULT 0,
                    file_path TEXT,
                    file_size INTEGER DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    position INTEGER DEFAULT 0
                )
            ''')

    def create(self, url: str, fmt: str = 'video', resolution: Optional[str] = None) -> int:
        with self._lock, self._connect() as conn:
            max_pos = conn.execute(
                'SELECT COALESCE(MAX(position), 0) FROM tasks WHERE status IN (?, ?)',
                (STATUS_QUEUED, STATUS_DOWNLOADING)
            ).fetchone()[0]
            cur = conn.execute(
                '''INSERT INTO tasks
                   (url, fmt, resolution, status, created_at, position)
                   VALUES (?, ?, ?, ?, ?, ?)''',
                (url, fmt, resolution, STATUS_QUEUED, _now_iso(), max_pos + 1)
            )
            return cur.lastrowid

    def get(self, task_id: int) -> Optional[dict]:
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
            return dict(row) if row else None

    def list(self, limit: int = 100, status: Optional[str] = None) -> List[dict]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    'SELECT * FROM tasks WHERE status = ? ORDER BY id DESC LIMIT ?',
                    (status, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    'SELECT * FROM tasks ORDER BY id DESC LIMIT ?', (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    def update(self, task_id: int, **fields):
        if not fields:
            return
        allowed = {
            'video_id', 'video_type', 'title', 'author', 'thumbnail',
            'resolution', 'fmt', 'status', 'progress', 'file_path',
            'file_size', 'error', 'finished_at', 'position',
        }
        data = {k: v for k, v in fields.items() if k in allowed}
        if not data:
            return
        sets = ', '.join(f'{k} = ?' for k in data)
        vals = list(data.values()) + [task_id]
        with self._lock, self._connect() as conn:
            conn.execute(f'UPDATE tasks SET {sets} WHERE id = ?', vals)

    def delete(self, task_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
            return cur.rowcount > 0

    def recover_interrupted(self):
        """После рестарта: незавершённые задачи → error."""
        with self._lock, self._connect() as conn:
            conn.execute(
                '''UPDATE tasks SET status = ?, error = ?
                   WHERE status IN (?, ?)''',
                (STATUS_ERROR, 'Задача прервана перезапуском сервера',
                 STATUS_QUEUED, STATUS_DOWNLOADING)
            )

    def stats(self) -> dict:
        with self._lock, self._connect() as conn:
            counts = {}
            for row in conn.execute('SELECT status, COUNT(*) as c FROM tasks GROUP BY status'):
                counts[row['status']] = row['c']
            total_files = conn.execute(
                'SELECT COALESCE(SUM(file_size), 0) FROM tasks WHERE status = ?',
                (STATUS_DONE,)
            ).fetchone()[0]
            return {
                'total': sum(counts.values()),
                'queued': counts.get(STATUS_QUEUED, 0),
                'downloading': counts.get(STATUS_DOWNLOADING, 0),
                'done': counts.get(STATUS_DONE, 0),
                'error': counts.get(STATUS_ERROR, 0),
                'total_size': total_files,
            }


class TaskManager:
    """Фоновая очередь задач с пулом воркеров."""

    def __init__(self, workers: int = WORKERS):
        self.workers = workers
        self.store = TaskStore()
        self._queue: 'queue.Queue[int]' = queue.Queue()
        self._threads: List[threading.Thread] = []
        self._stop_event = threading.Event()
        self._subscribers: List[Callable[[dict], None]] = []
        self._sub_lock = threading.Lock()
        self.store.recover_interrupted()
        self._start_workers()

    # ---- Публичное API диспетчера ----

    def add_task(self, url: str, fmt: str = 'video', resolution: Optional[str] = None) -> int:
        task_id = self.store.create(url, fmt, resolution)
        self._queue.put(task_id)
        return task_id

    def add_tasks(self, urls: List[str], fmt: str = 'video', max_items: int = 50,
                  resolution: Optional[str] = None) -> List[int]:
        ids = []
        for url in urls[:max_items]:
            ids.append(self.add_task(url, fmt, resolution))
        return ids

    def get_task(self, task_id: int) -> Optional[dict]:
        return self.store.get(task_id)

    def list_tasks(self, limit: int = 100, status: Optional[str] = None) -> List[dict]:
        return self.store.list(limit=limit, status=status)

    def delete_task(self, task_id: int) -> bool:
        task = self.store.get(task_id)
        if not task:
            return False
        # Удаляем файл, если есть
        if task.get('file_path'):
            try:
                Path(task['file_path']).unlink(missing_ok=True)
            except Exception:
                pass
        return self.store.delete(task_id)

    def stats(self) -> dict:
        s = self.store.stats()
        s['active_workers'] = sum(1 for t in self._threads if t.is_alive())
        s['max_workers'] = self.workers
        return s

    # ---- Подписка на события (для SSE) ----

    def subscribe(self, callback: Callable[[dict], None]):
        with self._sub_lock:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[dict], None]):
        with self._sub_lock:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

    def _notify(self, data: dict):
        with self._sub_lock:
            subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(data)
            except Exception:
                pass

    # ---- Воркеры ----

    def _start_workers(self):
        for _ in range(self.workers):
            t = threading.Thread(target=self._worker_loop, daemon=True)
            t.start()
            self._threads.append(t)

    def _worker_loop(self):
        while not self._stop_event.is_set():
            try:
                task_id = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._process_task(task_id)
            except Exception as e:
                self.store.update(task_id, status=STATUS_ERROR,
                                  error=str(e), finished_at=_now_iso())
                self._notify({'type': 'task', 'task': self.store.get(task_id)})
            finally:
                self._queue.task_done()

    def _process_task(self, task_id: int):
        task = self.store.get(task_id)
        if not task:
            return

        url = task['url']
        fmt = task.get('fmt') or 'video'

        self.store.update(
            task_id, status=STATUS_DOWNLOADING, progress=0,
            error=None, finished_at=None
        )
        self._notify({'type': 'task', 'task': self.store.get(task_id)})

        try:
            rt = rutube.Rutube(url)
            rt.playlist  # прогреть плейлист (может бросить исключение — выйдем в error)

            meta = rt.metadata()
            self.store.update(
                task_id,
                video_id=meta.get('video_id'),
                video_type=meta.get('type'),
                title=meta.get('title'),
                author=meta.get('author'),
                thumbnail=meta.get('thumbnail'),
                progress=1,
            )

            # Выбор источника
            if fmt == 'mp3':
                source = rt.get_audio() or rt.get_best()
                if source is None:
                    raise RuntimeError('Не удалось получить аудиодорожку')
                resolution = 'audio'
            else:
                resolution = task.get('resolution') or 'best'
                if resolution == 'best':
                    source = rt.get_best()
                    resolution = getattr(source, 'resolution', 'best') if source else 'best'
                else:
                    try:
                        res_int = int(resolution)
                        source = rt.get_by_resolution(res_int)
                    except ValueError:
                        source = rt.get_best()
                        resolution = getattr(source, 'resolution', 'best') if source else 'best'
                if source is None:
                    raise RuntimeError('Не найдено видео с указанным разрешением')

            self.store.update(task_id, resolution=resolution)

            # Путь к файлу. Всегда скачиваем во временный MP4-контейнер,
            # чтобы MP3-конвертация не конфликтовала с исходным файлом.
            title = meta.get('title') or rt.video_id
            safe = rutube.sanitize_filename(title)
            source_ext = 'mp4'
            filename = f"{safe}_{resolution}.{source_ext}"
            file_path = DOWNLOAD_DIR / filename

            # Дедупликация имён
            counter = 1
            while file_path.exists():
                file_path = DOWNLOAD_DIR / f"{safe}_{resolution}_{counter}.{source_ext}"
                counter += 1

            def progress_cb(done: int, total: int):
                percent = max(0, min(100, int(done / total * 100))) if total else 100
                self.store.update(task_id, progress=percent)
                if percent % 2 == 0 or done == total:
                    self._notify({'type': 'progress', 'task_id': task_id, 'progress': percent})

            # Скачивание
            source.download_to_file(file_path, progress_cb=progress_cb, workers=2)

            size = file_path.stat().st_size if file_path.exists() else 0

            # MP3: конвертируем в .mp3 (ffmpeg) или оставляем .m4a (без ffmpeg)
            if fmt == 'mp3':
                if rutube.ffmpeg_available():
                    dest = DOWNLOAD_DIR / f"{safe}_{resolution}.mp3"
                    dc = 1
                    while dest.exists():
                        dest = DOWNLOAD_DIR / f"{safe}_{resolution}_{dc}.mp3"
                        dc += 1
                    self._convert_to_mp3(file_path, dest)
                    file_path.unlink(missing_ok=True)
                    file_path = dest
                    size = file_path.stat().st_size
                else:
                    dest = DOWNLOAD_DIR / f"{safe}_{resolution}.m4a"
                    dd = 1
                    while dest.exists():
                        dest = DOWNLOAD_DIR / f"{safe}_{resolution}_{dd}.m4a"
                        dd += 1
                    file_path.replace(dest)
                    file_path = dest
                    size = file_path.stat().st_size

            # Субтитры (опционально, только для видео)
            if fmt == 'video' and rt.subtitles:
                subs_path = DOWNLOAD_DIR / f"{safe}_{resolution}.vtt"
                try:
                    subs_path.write_text(rt.subtitles, encoding='utf-8')
                except Exception:
                    pass

            self.store.update(
                task_id,
                status=STATUS_DONE,
                progress=100,
                file_path=str(file_path),
                file_size=size,
                finished_at=_now_iso(),
            )
            # Публичный счётчик: задача доведена до конца
            stats.add_download('queue', size)
            self._notify({'type': 'task', 'task': self.store.get(task_id)})

        except Exception as e:
            self.store.update(task_id, status=STATUS_ERROR, error=str(e),
                              finished_at=_now_iso())
            self._notify({'type': 'task', 'task': self.store.get(task_id)})

    @staticmethod
    def _convert_to_mp3(source: Path, target: Path, bitrate: str = '192k'):
        import subprocess
        cmd = ['ffmpeg', '-y', '-i', str(source), '-vn', '-acodec', 'libmp3lame',
               '-b:a', bitrate, str(target)]
        res = subprocess.run(cmd, capture_output=True, timeout=600)
        if res.returncode != 0:
            raise RuntimeError(
                f'Ошибка конвертации в MP3: {res.stderr.decode("utf-8", "ignore")[-500:]}'
            )

    def shutdown(self):
        self._stop_event.set()


# Глобальный менеджер задач (единый для приложения)
task_manager = TaskManager()