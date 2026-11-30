"""Публичные счётчики загрузок (строка статистики на главной странице).

Считаем только реально отданные загрузки: инкремент происходит после того,
как поток дослан до конца, и только если отдано не меньше MIN_COUNTED_BYTES
(обрыв соединения и мелкие запросы не засчитываются).

Хранилище — та же SQLite-база, что и очередь задач (путь задаётся
RUTUBE_DB_PATH), отдельная таблица counters. Отдельный файл не нужен:
база уже монтируется в volume при деплое.

Если сайт работал до появления счётчика, «хвост» прошлых загрузок можно
учесть через переменные окружения RUTUBE_STATS_BASE_DOWNLOADS и
RUTUBE_STATS_BASE_BYTES.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get('RUTUBE_DB_PATH', str(BASE_DIR / 'data.db')))

# Ниже этого объёма загрузку не засчитываем: это обрыв, превью или HEAD
MIN_COUNTED_BYTES = 256 * 1024

# Исторический «хвост»: загрузки, случившиеся до появления счётчика
BASE_DOWNLOADS = int(os.environ.get('RUTUBE_STATS_BASE_DOWNLOADS') or 0)
BASE_BYTES = int(os.environ.get('RUTUBE_STATS_BASE_BYTES') or 0)

DOWNLOAD_KINDS = ('video', 'audio', 'queue')


class StatsStore:
    """Простейшие счётчики key → value поверх SQLite."""

    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _write(self, sql: str, params=()):
        conn = self._connect()
        try:
            with conn:
                conn.execute(sql, params)
        finally:
            conn.close()

    def _init_db(self):
        with self._lock:
            self._write('''
                CREATE TABLE IF NOT EXISTS counters (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0
                )
            ''')

    def add(self, key: str, amount: int = 1) -> None:
        """Прибавить значение к счётчику (создаёт его при необходимости)."""
        if amount <= 0:
            return
        with self._lock:
            self._write(
                '''INSERT INTO counters (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = value + excluded.value''',
                (key, amount),
            )

    def add_download(self, kind: str, size: int = 0) -> None:
        """Зачесть одну отданную загрузку: kind — video / audio / queue."""
        with self._lock:
            self._write(
                '''INSERT INTO counters (key, value) VALUES (?, 1)
                   ON CONFLICT(key) DO UPDATE SET value = value + 1''',
                (f'downloads_{kind}',),
            )
            if size > 0:
                self._write(
                    '''INSERT INTO counters (key, value) VALUES ('bytes_sent', ?)
                       ON CONFLICT(key) DO UPDATE SET value = value + excluded.value''',
                    (size,),
                )

    def values(self) -> dict:
        conn = self._connect()
        try:
            rows = conn.execute('SELECT key, value FROM counters').fetchall()
            return {row['key']: row['value'] for row in rows}
        finally:
            conn.close()

    def snapshot(self) -> dict:
        """Готовый к отдаче в JSON снимок с учётом исторического хвоста."""
        values = self.values()
        downloads = sum(values.get(f'downloads_{kind}', 0) for kind in DOWNLOAD_KINDS)
        return {
            'downloads': BASE_DOWNLOADS + downloads,
            'downloads_video': values.get('downloads_video', 0),
            'downloads_audio': values.get('downloads_audio', 0),
            'bytes': BASE_BYTES + values.get('bytes_sent', 0),
        }


# Глобальный счётчик (единый для приложения)
stats = StatsStore()
