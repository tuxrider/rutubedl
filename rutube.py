from __future__ import annotations

import abc
import enum
import json
import queue
import re
import shutil
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock, Thread
from typing import BinaryIO, Callable, List, Optional, Text, Union

import m3u8
import requests

# Запросы к Rutube и CDN не должны зависеть от системного прокси.
# Иначе фоновые/потоковые запросы могут висеть из-за прокси-переменных окружения.
_orig_session_init = requests.sessions.Session.__init__


def _no_proxy_session_init(self, *args, **kwargs):
    _orig_session_init(self, *args, **kwargs)
    self.trust_env = False


requests.sessions.Session.__init__ = _no_proxy_session_init

FORBIDDEN_CHARS = ('/', '\\', ':', '*', '?', '"', '<', '>', '|',)
TIMEOUT = 5
RETRY = 5
# Кусок при потоковой передаче. Без этого всё тело ответа оседает в RAM:
# requests.get без stream=True буферизует ответ целиком, и на роликах по 600+ МБ
# это заканчивалось OOM-kill'ом юнита (journalctl: «Failed with result
# 'oom-kill'», пики 520–608 МБ при 951 МБ на сервере).
CHUNK_SIZE = 1 << 20
DATA_URL_TEMPLATE = r'https://rutube.ru/api/play/options/{}/?no_404=true&referer=https%253A%252F%252Frutube.ru&pver=v2'
YAPPY_URL_TEMPLATE = r'https://rutube.ru/pangolin/api/web/yappy/yappypage/?client=wdp&source=shorts&videoId={}'
PLAYLIST_API_TEMPLATE = r'https://rutube.ru/api/video/pl/{}/?page=1&per_page=50'
PERSON_API_TEMPLATE = r'https://rutube.ru/api/video/person/{}/?page=1&per_page=50'
SUBTITLES_API_TEMPLATES = (
    r'https://rutube.ru/api/video/{}/subtitles/',
    r'https://rutube.ru/pangolin/api/web/video/subtitles/?video_id={}',
)

# 🛡️ Заголовки для обхода защиты от ботов
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Accept': '*/*',
    'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
    'Referer': 'https://rutube.ru/',
}

AUDIO_RESOLUTION = (0, 0)


class VideoType(enum.Enum):
    VIDEO = 'video'
    SHORTS = 'shorts'
    YAPPY = 'yappy'


def sanitize_filename(title: Text) -> str:
    """Очистка имени файла от запрещённых символов."""
    title = ''.join(filter(lambda x: x not in FORBIDDEN_CHARS, str(title or '')))
    title = re.sub(r'\s+', ' ', title).strip(' ._')
    return title or 'video'


def ffmpeg_available() -> bool:
    """Есть ли ffmpeg в системе (нужен для конвертации в MP3)."""
    return shutil.which('ffmpeg') is not None


def classify_url(url: Text) -> str:
    """Определяет тип ссылки: video / shorts / yappy / playlist / channel."""
    url = url or ''
    if '/shorts/' in url:
        return VideoType.SHORTS.value
    if '/yappy/' in url:
        return VideoType.YAPPY.value
    if re.search(r'(?:playlist|plst)/\d+', url):
        return 'playlist'
    if re.search(r'(?:channel|person)/\d+', url):
        return 'channel'
    return VideoType.VIDEO.value


def extract_video_id(url: Text, video_type: str) -> str:
    result = re.findall(rf'{video_type}\/([\w\d]+)', url or '')
    if not result:
        raise ValueError('Не удалось извлечь ID видео из ссылки')
    return result[0]


def get_playlist_videos(url: Text) -> List[dict]:
    """Список видео из плейлиста Rutube."""
    m = re.search(r'(?:playlist|plst)/(\d+)', url or '')
    if not m:
        raise ValueError('Не удалось извлечь ID плейлиста из ссылки')
    api_url = PLAYLIST_API_TEMPLATE.format(m.group(1))
    r = requests.get(api_url, headers=HEADERS, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f'API плейлиста вернул статус {r.status_code}')
    results = r.json().get('results', [])
    items = []
    for item in results:
        video_url = item.get('video_url')
        if not video_url:
            continue
        items.append({
            'title': item.get('title') or 'Без названия',
            'url': video_url,
            'thumbnail': item.get('thumbnail_url'),
            'duration': item.get('duration'),
            'author': (item.get('author') or {}).get('name'),
        })
    return items


def get_channel_videos(url: Text) -> List[dict]:
    """Список видео автора/канала Rutube."""
    m = re.search(r'(?:channel|person)/(\d+)', url or '')
    if not m:
        raise ValueError('Не удалось извлечь ID автора из ссылки')
    api_url = PERSON_API_TEMPLATE.format(m.group(1))
    r = requests.get(api_url, headers=HEADERS, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f'API автора вернул статус {r.status_code}')
    results = r.json().get('results', [])
    items = []
    for item in results:
        video_url = item.get('video_url')
        if not video_url:
            continue
        items.append({
            'title': item.get('title') or 'Без названия',
            'url': video_url,
            'thumbnail': item.get('thumbnail_url'),
            'duration': item.get('duration'),
            'author': (item.get('author') or {}).get('name'),
        })
    return items


def fetch_subtitles(video_id: Text) -> Optional[Text]:
    """Пытается получить субтитры (.vtt/.srt) для видео. None если недоступны."""
    for template in SUBTITLES_API_TEMPLATES:
        try:
            r = requests.get(template.format(video_id), headers=HEADERS, timeout=10)
            if r.status_code == 200 and r.text and r.text.strip():
                return r.text
        except Exception:
            continue
    return None


class VideoAbstract(abc.ABC):
    @abc.abstractproperty
    def title(self) -> Text:
        ...

    @abc.abstractproperty
    def resolution(self) -> Text:
        ...

    @abc.abstractmethod
    def download_to_file(self, path, progress_cb: Optional[Callable] = None, workers: int = 1, **kwargs):
        ...

    @property
    def is_audio(self) -> bool:
        return False


class RutubeVideo(VideoAbstract):
    _id = None
    _title = None
    _base_path = None
    _reserve_path = None
    _codecs = None
    _resolution = None
    _segment_urls = None
    _duration = None
    _is_audio = False

    def __str__(self):
        return f'{self._title} ({self.resolution})'

    def __repr__(self):
        return f'{self._title} ({self.resolution})'

    def __init__(self, playlist, data, params, is_audio: bool = False, *args, **kwargs):
        self._id = params.get('video_id')
        self._title = params.get('title')
        self._duration = params.get('duration')
        self._base_path = playlist.uri
        self._is_audio = bool(is_audio)
        resolution = playlist.stream_info.resolution
        if is_audio or resolution is None:
            self._resolution = AUDIO_RESOLUTION
        else:
            self._resolution = tuple(resolution)
        self._codecs = playlist.stream_info.codecs
        # Запасной путь по умолчанию — основной (без дублей не создаётся отдельный резерв)
        self._reserve_path = playlist.uri

    @property
    def title(self):
        return self.__str__()

    @property
    def is_audio(self) -> bool:
        return self._is_audio

    def set_reserve_path(self, uri: Text):
        self._reserve_path = uri

    def _get_segment_urls(self) -> List[Text]:
        if self._segment_urls:
            return self._segment_urls

        last_exc = None
        for path in self._segment_sources():
            try:
                r = self._get_data_with_retry(path)
                data = m3u8.loads(r.text)
                self._segment_urls = [segment['uri'] for segment in data.data['segments']]
                return self._segment_urls
            except Exception as e:
                last_exc = e
        raise last_exc

    def _segment_sources(self) -> List[Text]:
        """Список путей к плейлисту сегментов (основной + запасной)."""
        paths = [self._base_path]
        if self._reserve_path and self._reserve_path != self._base_path:
            paths.append(self._reserve_path)
        return paths

    @property
    def resolution(self):
        if self._is_audio:
            return 'audio'
        if self._resolution and isinstance(self._resolution, (tuple, list)):
            return 'x'.join(map(str, self._resolution))
        return 'audio'

    @staticmethod
    def _make_segment_uri(base_uri, segment_uri):
        return f'{base_uri[:base_uri.index(".m3u8")]}/{segment_uri.split("/")[-1]}'

    @staticmethod
    def _get_data_with_retry(uri: Text, stream: bool = False) -> requests.Response:
        last_exc = None
        for attempt in range(RETRY):
            try:
                r = requests.get(uri, headers=HEADERS, timeout=15, stream=stream)
                if r.status_code == 200:
                    return r
                # при stream тело не читано — соединение надо закрыть явно,
                # иначе оно висит в пуле до таймаута
                r.close()
                last_exc = RuntimeError(f'HTTP {r.status_code} для {uri}')
            except Exception as e:
                last_exc = e
            if attempt < RETRY - 1:
                time.sleep(min(2 ** attempt, 5))
        raise last_exc or RuntimeError(f'Не удалось получить {uri}')

    def _get_segment_data_by_uri(self, uri: Text, stream: bool = False) -> requests.Response:
        return self._get_data_with_retry(uri, stream=stream)

    def _segment_uris(self, uri: Text) -> List[Text]:
        """Основной и запасной адрес сегмента, без повторов и пустых."""
        out: List[Text] = []
        for path in (self._base_path, self._reserve_path):
            if not path:
                continue
            candidate = self._make_segment_uri(path, uri)
            if candidate not in out:
                out.append(candidate)
        return out

    def _iter_segment(self, uri: Text, bar: Optional[Callable] = None):
        """Куски сегмента размером CHUNK_SIZE, без удержания всего тела в RAM.

        Запасной адрес пробуется только пока не ушло ни одного байта, иначе
        клиенту досталась бы склейка из двух разных потоков.
        """
        last_exc = None
        for segment_uri in self._segment_uris(uri):
            emitted = 0
            try:
                with self._get_segment_data_by_uri(segment_uri, stream=True) as r:
                    for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue
                        emitted += len(chunk)
                        yield chunk
                if bar:
                    bar()
                return
            except Exception as exc:
                last_exc = exc
                if emitted:
                    break
        if last_exc:
            raise last_exc

    def _get_segment_content(self, args) -> bytes:
        """Весь сегмент в памяти — используется многопоточной записью на диск."""
        uri, bar = args
        return b''.join(self._iter_segment(uri, bar))

    def estimate_size(self) -> int:
        """Быстрая оценка размера: размер первого сегмента x количество сегментов."""
        try:
            urls = self._get_segment_urls()
            if not urls:
                return 0
            first = self._get_segment_data_by_uri(
                self._make_segment_uri(self._base_path, urls[0])
            )
            one = int(first.headers.get('Content-Length', 0))
            return one * len(urls)
        except Exception:
            return 0

    def exact_size(self) -> int:
        """Точный размер: сумма Content-Length всех сегментов (параллельно)."""
        try:
            urls = self._get_segment_urls()
            if not urls:
                return 0

            def head_size(uri: Text) -> int:
                try:
                    r = self._get_segment_data_by_uri(
                        self._make_segment_uri(self._base_path, uri)
                    )
                    return int(r.headers.get('Content-Length', 0))
                except Exception:
                    return 0

            urls = self._get_segment_urls()
            if not urls:
                return 0
            with ThreadPoolExecutor(max_workers=10) as pool:
                sizes = list(pool.map(head_size, urls))
            return sum(sizes)
        except Exception:
            return 0

    def iter_segments(self):
        """Потоковый итератор байтов видео — кусками, а не целыми сегментами.

        Так /api/stream держит в памяти один CHUNK_SIZE независимо от того,
        сколько сегментов в плейлисте (на progressive-рендере сегмент один,
        и он же — весь файл).
        """
        for uri in self._get_segment_urls():
            yield from self._iter_segment(uri)

    # Сколько КУСКОВ (не сегментов) висит в буфере на один качаемый сегмент.
    # Окно обязательно в байтах: сегмент 4K-потока — это десятки мегабайт,
    # и лимит «2 сегмента в полёте» спокойно стоил 400+ МБ, что на этом сервере
    # упиралось в MemoryHigh и превращалось в ступор всего хоста.
    SEGMENT_BUFFER_CHUNKS = 8

    _SEGMENT_END = object()

    def _write_threads(self, bar, stream: BinaryIO, workers: int = 2,
                       chunks_per_segment: int = None) -> None:
        """Параллельная закачка сегментов с буфером, ограниченным в БАЙТАХ.

        На каждый сегмент в полёте — своя `queue.Queue(maxsize=cap)`: воркер
        кладёт куски и блокируется, когда его буфер полон. Таким образом быстрые
        сеть-против-медленной-защите не дают накопить в памяти весь ролик:
        максимум = workers * cap * CHUNK_SIZE (по умолчанию 16 МБ).

        Порядок записи соблюдается: буферы сегментов читаются строго по порядку
        плейлиста, поэтому на выходе всё ещё корректный MP4/TX-поток.
        """
        urls = self._get_segment_urls()

        # Один сегмент = весь файл: и так пишем кусками.
        if len(urls) <= 1:
            for uri in urls:
                for chunk in self._iter_segment(uri, bar):
                    stream.write(chunk)
            return

        cap = max(2, chunks_per_segment or self.SEGMENT_BUFFER_CHUNKS)

        def fetch(uri: Text, out: 'queue.Queue') -> None:
            try:
                for chunk in self._iter_segment(uri):
                    out.put(chunk)
            except BaseException as exc:      # ошибку тащим читателю через буфер
                out.put(exc)
            finally:
                out.put(self._SEGMENT_END)

        it = iter(urls)
        slots = deque()
        pool = ThreadPoolExecutor(max_workers=workers)

        def submit_next() -> bool:
            try:
                uri = next(it)
            except StopIteration:
                return False
            buf = queue.Queue(maxsize=cap)
            pool.submit(fetch, uri, buf)
            slots.append(buf)
            return True

        for _ in range(workers):
            if not submit_next():
                break

        error: Optional[BaseException] = None
        try:
            while slots:
                buf = slots.popleft()
                try:
                    while True:
                        item = buf.get()
                        if item is self._SEGMENT_END:
                            break
                        if isinstance(item, BaseException):
                            raise item
                        stream.write(item)
                except BaseException as exc:
                    error = exc
                    break
                if bar:
                    bar()
                submit_next()
        finally:
            # недочитанные буферы иначе оставят воркеры навечно в put()
            for buf in slots:
                while buf.get() is not self._SEGMENT_END:
                    pass
            pool.shutdown(wait=True, cancel_futures=True)
        if error:
            raise error

    def _write(self, stream: BinaryIO, workers: int = 0, progress_cb: Optional[Callable] = None, **kwargs):
        urls = self._get_segment_urls()
        total = len(urls)
        state = {'done': 0}
        lock = Lock()

        def bar():
            with lock:
                state['done'] += 1
                if progress_cb:
                    progress_cb(state['done'], total)

        if workers and workers > 1:
            self._write_threads(bar, stream, workers)
        else:
            for uri in urls:
                for chunk in self._iter_segment(uri, bar):
                    stream.write(chunk)

    def download_to_file(self, path, progress_cb: Optional[Callable] = None, workers: int = 2, **kwargs):
        """Скачивание видео/аудио в файл с колбэком прогресса progress_cb(done, total)."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'wb') as stream:
            self._write(stream, workers=workers, progress_cb=progress_cb)


class YappyVideo(VideoAbstract):
    _id = None
    _link = None
    _resolution = (1920, 1080)

    def __init__(self, video_id, link, *args, **kwargs):
        self._id = video_id
        self._link = link

    def __str__(self):
        return f'{self.title}'

    def __repr__(self):
        return str(self)

    @property
    def title(self):
        return self._id

    @property
    def resolution(self):
        return 'x'.join(map(str, self._resolution))

    def download_to_file(self, path, progress_cb: Optional[Callable] = None, workers: int = 1, **kwargs):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with requests.get(self._link, headers=HEADERS, timeout=30, stream=True) as r:
            if r.status_code != 200:
                raise RuntimeError(f'Ошибка скачивания: HTTP {r.status_code}')
            total = int(r.headers.get('Content-Length', 0) or 0)
            done = 0
            with open(path, 'wb') as stream:
                # было stream.write(r.content) — весь ролик в оперативке
                for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    stream.write(chunk)
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total or done)


class BasePlaylist(abc.ABC):
    _playlist: List[Union[RutubeVideo, YappyVideo]] = []

    @abc.abstractmethod
    def __init__(self, *args, **kwargs):
        ...

    def __iter__(self):
        return iter(self._playlist)

    def __next__(self):
        for video in self._playlist:
            yield video

    def __repr__(self):
        return str(self._playlist)

    def __getitem__(self, i):
        return self._playlist[i]

    def __len__(self):
        return len(self._playlist) if self._playlist else 0

    @property
    def available_resolutions(self) -> List[Text]:
        return [v._resolution[-1] for v in self._playlist]

    def get_best(self) -> RutubeVideo | None:
        if self._playlist:
            return self._playlist[-1]

    def get_worst(self) -> RutubeVideo | None:
        if self._playlist:
            return self._playlist[0]

    def get_by_resolution(self, value: int) -> RutubeVideo | None:
        value = int(value)
        if self._playlist:
            for video in reversed(self._playlist):
                if video._resolution[-1] == value:
                    return video


class RutubePlaylist(BasePlaylist):
    _audio = None

    def __init__(self, data, params, *args, **kwargs):
        _playlist_dict = {}
        audio_items = []
        for playlist in data.playlists:
            res = playlist.stream_info.resolution
            # Аудио-дорожки: без разрешения или с (0,0)
            if res is None or (isinstance(res, tuple) and res == AUDIO_RESOLUTION):
                audio_items.append(playlist)
                continue
            res = tuple(res)
            if res in _playlist_dict:
                # Резервный путь для того же качества
                _playlist_dict[res].set_reserve_path(playlist.uri)
            else:
                _playlist_dict[res] = RutubeVideo(playlist, data, params)
        self._playlist: List[RutubeVideo] = list(_playlist_dict.values())

        # Аудио выбираем последнее доступное (обычно самое лучшее)
        if audio_items:
            self._audio = RutubeVideo(audio_items[-1], data, params, is_audio=True)

    def get_audio(self) -> RutubeVideo | None:
        return self._audio if self._audio is not None else None


class YappyPlaylist(BasePlaylist):
    _video_id = None

    def __init__(self, video_id, *args, **kwargs):
        self._video_id = video_id
        self._playlist = [YappyVideo(self._video_id, self._get_video_link())]

    def _get_videos(self) -> list:
        r = requests.get(YAPPY_URL_TEMPLATE.format(self._video_id), headers=HEADERS, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f'API Yappy вернул статус {r.status_code}')

        results: list = r.json().get('results')
        if not results:
            raise RuntimeError('Не найдено видео по ссылке Yappy')
        return results

    def _get_video_link(self):
        return self._get_videos()[0].get('link')


class Rutube:
    _data_url = None
    _data = None
    _video_url = None
    _video_id = None
    _m3u8_url = None
    _m3u8_data = None
    _title = None
    _duration = None
    _playlist: RutubePlaylist | YappyPlaylist = None
    _type = VideoType.VIDEO

    def __init__(self, video_url, *args, **kwargs):
        self._video_url = video_url

        if self._check_url():
            if f'/{VideoType.SHORTS.value}/' in self._video_url:
                self._type = VideoType.SHORTS
            elif f'/{VideoType.YAPPY.value}/' in self._video_url:
                self._type = VideoType.YAPPY

            self._video_id = self._get_video_id()

            if self._type != VideoType.YAPPY:
                self._data_url = self._get_data_url()
                self._data = self._get_data()
                self._m3u8_url = self._get_m3u8_url()
                self._m3u8_data = self._get_m3u8_data()
                self._title = self._get_title()
                self._duration = self._data.get('duration')

    def __len__(self):
        return len(self.playlist) if self.playlist else 0

    @property
    def is_video(self):
        return self._type == VideoType.VIDEO

    @property
    def is_shorts(self):
        return self._type == VideoType.SHORTS

    @property
    def is_yappy(self):
        return self._type == VideoType.YAPPY

    @property
    def video_id(self):
        return self._video_id

    @property
    def video_url(self):
        return self._video_url

    @property
    def title(self):
        return self._title or self._video_id or 'Без названия'

    @property
    def duration(self):
        return self._duration

    @property
    def author(self) -> Optional[Text]:
        if not self._data:
            return None
        return (self._data.get('author') or {}).get('name')

    @property
    def author_url(self) -> Optional[Text]:
        if not self._data:
            return None
        return (self._data.get('author') or {}).get('url')

    @property
    def thumbnail(self) -> Optional[Text]:
        if not self._data:
            return None
        return self._data.get('thumbnail_url') or self._data.get('thumbnail')

    @property
    def description(self) -> Optional[Text]:
        if not self._data:
            return None
        return self._data.get('description')

    @property
    def subtitles(self) -> Optional[Text]:
        """Сырые субтитры (.vtt) или None."""
        if self.is_yappy:
            return None
        return fetch_subtitles(self._video_id)

    def _get_data_url(self):
        return DATA_URL_TEMPLATE.format(self._video_id)

    @property
    def _params(self):
        return dict(
            video_id=self._video_id,
            video_url=self._video_url,
            title=self._title,
            duration=self._duration,
        )

    def _get_video_id(self):
        return extract_video_id(self._video_url, self._type.value)

    def _get_data(self):
        r = requests.get(self._data_url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f'API Rutube вернул статус {r.status_code}')
        return json.loads(r.content)

    def _check_url(self):
        try:
            r = requests.get(self._video_url, headers=HEADERS, timeout=15)
        except Exception as e:
            raise RuntimeError(f'Ссылка недоступна: {e}')
        if r.status_code != 200:
            raise RuntimeError(f'{self._video_url} недоступен (HTTP {r.status_code})')
        return True

    def _get_title(self):
        title = self._data.get('title')
        return sanitize_filename(title) or self._video_id

    @property
    def playlist(self):
        if not self._playlist:
            self._playlist = self._get_playlist()
        return self._playlist

    @property
    def available_resolutions(self) -> List[Text]:
        return self.playlist.available_resolutions

    def get_best(self) -> RutubeVideo | None:
        if self.playlist:
            return self._playlist.get_best()

    def get_worst(self) -> RutubeVideo | None:
        if self.playlist:
            return self.playlist.get_worst()

    def get_by_resolution(self, value: int) -> RutubeVideo | None:
        if self.playlist:
            return self.playlist.get_by_resolution(value)

    def get_audio(self) -> RutubeVideo | None:
        """Аудио-дорожка (для MP3). None если недоступна."""
        playlist = self.playlist
        if isinstance(playlist, RutubePlaylist):
            return playlist.get_audio()
        if self.is_yappy:
            # Для Yappy аудио выделить нельзя — вернём само видео как аудио-источник
            return playlist[0]
        return None

    def get_video_with_audio(self) -> RutubeVideo | None:
        """Видео, которое можно скачать, и из которого есть аудиодорожка."""
        return self.get_best()

    def _get_playlist(self) -> Union[RutubePlaylist, YappyPlaylist]:
        if self._type == VideoType.YAPPY:
            return YappyPlaylist(self._video_id)
        return RutubePlaylist(self._m3u8_data, self._params)

    def _get_m3u8_url(self):
        vb = self._data.get('video_balancer') or {}
        m3u8 = vb.get('m3u8')
        if not m3u8:
            # Прямой эфир или live-трансляция
            if self._data.get('stream_type') in ('live', 'rtmp') or self._data.get('live_streams'):
                raise RuntimeError('Прямые эфиры не поддерживаются для скачивания')
            raise RuntimeError('Не удалось найти поток (m3u8) для этого видео — возможно, оно недоступно для скачивания')
        return m3u8

    def _get_m3u8_data(self):
        r = requests.get(self._m3u8_url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f'Не удалось получить m3u8 (HTTP {r.status_code})')
        return m3u8.loads(r.text)

    def metadata(self) -> dict:
        """Полное метаданные для UI (карточка видео)."""
        return {
            'video_id': self._video_id,
            'url': self._video_url,
            'title': self.title,
            'author': self.author,
            'author_url': self.author_url,
            'thumbnail': self.thumbnail,
            'description': self.description,
            'duration': self.duration,
            'type': self._type.value,
            'resolutions': self.available_resolutions,
            'has_audio': self.get_audio() is not None,
            'ffmpeg_available': ffmpeg_available(),
            'subtitles_available': self.subtitles is not None,
        }