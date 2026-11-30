// ============================================================
// Rutube Download Manager — Frontend
// ============================================================

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

// ---------- State ----------
let currentMeta = [];        // [{ data, kind }] для предпросмотра
let playlistItems = [];      // для вкладки плейлистов
let pendingBulkUrls = [];    // URL-ы для массовой панели

// ---------- Helpers ----------
// Формат выбирается сегментированными radio (name="format" /
// "playlistFormat"), а не <select> — так вариант виден без клика.
function getFormat(name) {
    const checked = document.querySelector(`input[name="${name}"]:checked`);
    return checked ? checked.value : 'video';
}

function fmtDuration(sec) {
    if (sec == null) return '';
    sec = Number(sec);
    if (sec <= 0) return '';
    // API Rutube возвращает длительность в миллисекундах (например, 263574 = 04:24)
    if (sec > 100000) {
        sec = sec / 1000;
    }
    sec = Math.floor(sec);
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = Math.floor(sec % 60);
    const pad = (x) => String(x).padStart(2, '0');
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

function escapeHtml(str) {
    if (str == null) return '';
    const A = String.fromCharCode(38); // амперсанд
    return String(str)
        .replace(/&/g, A + 'amp;')
        .replace(/</g, A + 'lt;')
        .replace(/>/g, A + 'gt;')
        .replace(/"/g, A + 'quot;')
        .replace(/'/g, A + '#39;');
}

// ---------- Toast ----------
function showToast(message, type = '') {
    const container = $('#toastContainer');
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
        el.style.opacity = '0';
        el.style.transition = 'opacity 0.3s';
        setTimeout(() => el.remove(), 350);
    }, 3500);
}

// ---------- API ----------
async function apiFetch(url, options = {}) {
    const opts = {
        headers: { 'Content-Type': 'application/json' },
        ...options
    };
    if (opts.body && typeof opts.body !== 'string') {
        opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, opts);
    let data = null;
    try { data = await res.json(); } catch { /* noop */ }
    if (!res.ok) {
        throw new Error((data && data.error) || `HTTP ${res.status}`);
    }
    return data;
}

// ---------- Navigation ----------
function switchView(viewName) {
    $$('.view').forEach(v => v.classList.remove('active'));
    // .nav-link теперь <button>: состояние вкладки отдаём и скринридеру,
    // а не только визуальным классом .active
    $$('.nav-link[data-view]').forEach(l => {
        const on = l.dataset.view === viewName;
        l.classList.toggle('active', on);
        if (on) l.setAttribute('aria-current', 'page');
        else l.removeAttribute('aria-current');
    });
    const el = $(`#view-${viewName}`);
    if (el) el.classList.add('active');
    const reduce = window.matchMedia &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
}

// ============================================================
// VIEW: Download / Analysis
// ============================================================
function parseUrls(raw) {
    return raw
        .split('\n')
        .map(s => s.trim())
        .filter(s => s.startsWith('http://') || s.startsWith('https://'));
}

async function analyze() {
    const urls = parseUrls($('#urlInput').value);
    if (urls.length === 0) {
        showToast('Вставьте хотя бы одну ссылку', 'warning');
        return;
    }

    const fmt = getFormat('format');
    $('#loading').classList.remove('hidden');
    $('#errorBox').classList.add('hidden');
    $('#metaResults').innerHTML = '';
    currentMeta = [];
    pendingBulkUrls = [];

    const loadingText = $('#loading span');
    const original = loadingText.textContent;
    let analyzed = 0;

    try {
        for (const url of urls) {
            analyzed++;
            loadingText.textContent = `Анализ ссылки ${analyzed} из ${urls.length}...`;

            const data = await apiFetch('/api/fetch-meta', {
                method: 'POST',
                body: { url }
            });

            if (data.kind === 'video') {
                currentMeta.push({ kind: 'video', data: data.data, url });
                pendingBulkUrls.push(data.data.url || url);
            } else {
                // Плейлист/канал — добавим в массовую панель
                pendingBulkUrls.push(...data.items.map(i => i.url));
                showToast(`Плейлист: добавлено ${data.items.length} ссылок в список массового скачивания`, 'success');
            }
        }
    } catch (e) {
        $('#errorBox').textContent = e.message;
        $('#errorBox').classList.remove('hidden');
    } finally {
        loadingText.textContent = original;
        $('#loading').classList.add('hidden');
    }

    if (pendingBulkUrls.length > 0) {
        $('#bulkPanel').classList.remove('hidden');
        $('#bulkUrls').value = pendingBulkUrls.join('\n');
        $('#bulkLabel').textContent = 'Найдено ссылок: ' + pendingBulkUrls.length;
    }

    renderMetaCards(fmt);
}

function renderMetaCards(fmt) {
    const container = $('#metaResults');
    container.innerHTML = '';

    currentMeta.forEach((item, idx) => {
        const d = item.data;
        if (!d || d.kind === 'playlist') return;

        const card = document.createElement('div');
        card.className = 'video-card';

        const resOptions = (d.resolutions || [])
            .map(r => `<option value="${r}">${r}p</option>`)
            .join('');

        let badges = '';
        if (d.type === 'shorts') badges += '<span class="badge">SHORTS</span>';
        if (d.type === 'yappy') badges += '<span class="badge">YAPPY</span>';
        if (d.has_audio) badges += '<span class="badge badge-audio">🎵 аудио</span>';
        if (d.ffmpeg_available) badges += '<span class="badge badge-res">ffmpeg</span>';

        card.innerHTML = `
            <div class="vc-thumb">
                ${d.thumbnail ? `<img src="${escapeHtml(d.thumbnail)}" alt="" loading="lazy">` : ''}
                <div class="vc-badges">${badges}</div>
                ${d.duration ? `<span class="vc-duration">${fmtDuration(d.duration)}</span>` : ''}
            </div>
            <div class="vc-body">
                <div class="vc-title">${escapeHtml(d.title)}</div>
                <div class="vc-meta">
                    ${d.author ? `👤 ${escapeHtml(d.author)}` : ''}
                    ${d.subtitles_available ? ' · 🎬 субтитры' : ''}
                </div>
                <div class="vc-actions">
                    ${fmt === 'video' ? `
                        <select class="res-select" data-card="${idx}" style="min-width:120px;background:var(--bg);border:1px solid var(--border);color:var(--text);padding:8px;border-radius:8px;font-family:var(--font);">
                            <option value="best">Лучшее</option>
                            ${resOptions}
                        </select>
                    ` : ''}
                    <button class="btn btn-success btn-sm stream-one-btn" data-card="${idx}" data-format="${fmt}">⬇ Скачать сейчас</button>
                </div>
            </div>
        `;
        container.appendChild(card);
    });

    // Скачивание (поток)
    $$('.stream-one-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            const idx = Number(btn.dataset.card);
            const fmt = btn.dataset.format || 'video';
            streamSingle(idx, fmt);
        });
    });
}

// Потоковое скачивание одного видео (без очереди)
function streamSingle(idx, fmt) {
    const item = currentMeta[idx];
    if (!item || item.kind !== 'video') return;

    let resolution = 'best';
    if (fmt === 'video') {
        const sel = document.querySelector(`.res-select[data-card="${idx}"]`);
        resolution = sel ? sel.value : 'best';
    }
    const url = item.data.url || item.url;
    const qs = new URLSearchParams({ url: url, resolution: resolution });
    const endpoint = fmt === 'mp3' ? '/api/stream-audio' : '/api/stream';

    const a = document.createElement('a');
    a.href = `${endpoint}?${qs.toString()}`;
    a.download = '';
    document.body.appendChild(a);
    a.click();
    a.remove();
    showToast('Скачивание началось', 'success');
}

// ---------- Bulk ----------
// Кнопка «Скачать все сейчас» — потоковое скачивание без очереди
$('#bulkStreamBtn').addEventListener('click', () => {
    const urls = parseUrls($('#bulkUrls').value);
    if (urls.length === 0) {
        showToast('Нет ссылок для скачивания', 'warning');
        return;
    }
    const fmt = getFormat('format');
    urls.forEach((u, i) => {
        setTimeout(() => {
            const qs = new URLSearchParams({ url: u });
            const endpoint = fmt === 'mp3' ? '/api/stream-audio' : '/api/stream';
            const a = document.createElement('a');
            a.href = `${endpoint}?${qs.toString()}`;
            a.download = '';
            document.body.appendChild(a);
            a.click();
            a.remove();
            showToast(`Скачивание ${i + 1} из ${urls.length} началось`, 'success');
        }, 400 * i);
    });
});

// ============================================================
// VIEW: Playlists
// ============================================================
async function loadPlaylist() {
    const url = $('#playlistUrl').value.trim();
    if (!url) {
        showToast('Вставьте ссылку на плейлист или канал', 'warning');
        return;
    }

    $('#playlistLoading').classList.remove('hidden');
    $('#playlistError').classList.add('hidden');
    $('#playlistList').innerHTML = '';
    $('#plResultHeader').classList.add('hidden');
    $("#addAllPlaylistBtn").disabled = false;

    try {
        const data = await apiFetch('/api/fetch-meta', {
            method: 'POST',
            body: { url }
        });

        if (data.kind !== 'video') {
            playlistItems = data.items || [];
            renderPlaylist(playlistItems);
        } else {
            playlistItems = [data.data];
            renderPlaylist([{
                title: data.data.title,
                url: data.data.url || url,
                thumbnail: data.data.thumbnail,
                duration: data.data.duration,
                author: data.data.author
            }]);
        }
    } catch (e) {
        $('#playlistError').textContent = e.message;
        $('#playlistError').classList.remove('hidden');
    } finally {
        $('#playlistLoading').classList.add('hidden');
    }
}

function renderPlaylist(items) {
    const container = $('#playlistList');
    container.innerHTML = '';
    $('#plCount').textContent = items.length;
    $('#plResultHeader').classList.remove('hidden');

    items.forEach((item, idx) => {
        const el = document.createElement('div');
        el.className = 'pl-item';
        el.innerHTML = `
            <input type="checkbox" data-pl="${idx}" checked>
            ${item.thumbnail ? `<img class="pl-thumb" src="${escapeHtml(item.thumbnail)}" alt="" loading="lazy">` : '<div class="pl-thumb" style="background:var(--bg)"></div>'}
            <div class="pl-info">
                <div class="pl-title">${escapeHtml(item.title)}</div>
                ${item.author || item.duration ? `<div class="pl-meta">${escapeHtml([item.author, fmtDuration(item.duration)].filter(Boolean).join(' · '))}</div>` : ''}
            </div>
        `;
        el.addEventListener('click', (e) => {
            if (e.target.tagName !== 'INPUT') {
                const cb = el.querySelector('input[type="checkbox"]');
                cb.checked = !cb.checked;
                el.classList.toggle('selected', cb.checked);
            }
        });
        el.querySelector('input[type="checkbox"]').addEventListener('change', () => {
            el.classList.toggle('selected', el.querySelector('input[type="checkbox"]').checked);
        });
        el.classList.add('selected');
        container.appendChild(el);
    });

    updatePlaylistHeaderVisibility();
}

function updatePlaylistHeaderVisibility() {
    const hasItems = $('#plResultHeader') && !$('#plResultHeader').classList.contains('hidden');
    if (!hasItems) return;
    const checkedCount = document.querySelectorAll('#playlistList input[type="checkbox"]:checked').length;
    $('#plCount').textContent = checkedCount;
    $("#addAllPlaylistBtn").textContent = `Скачать выбранные (${checkedCount}) сейчас`;
}

async function addSelectedPlaylist() {
    const fmt = getFormat('playlistFormat');
    const selected = [];
    document.querySelectorAll('#playlistList input[type="checkbox"]:checked').forEach(cb => {
        const item = playlistItems[Number(cb.dataset.pl)];
        if (item && item.url) selected.push(item.url);
    });

    if (selected.length === 0) {
        showToast('Выберите хотя бы одно видео', 'warning');
        return;
    }

    // Потоковое скачивание выбранных (без очереди)
    selected.forEach((u, i) => {
        setTimeout(() => {
            const qs = new URLSearchParams({ url: u });
            const endpoint = fmt === 'mp3' ? '/api/stream-audio' : '/api/stream';
            const a = document.createElement('a');
            a.href = `${endpoint}?${qs.toString()}`;
            a.download = '';
            document.body.appendChild(a);
            a.click();
            a.remove();
            showToast(`Скачивание ${i + 1} из ${selected.length} началось`, 'success');
        }, 400 * i);
    });
}

// ============================================================
// Счётчик загрузок
// ============================================================
// Пока загрузок мало, счётчик не показываем: «3 файла» выглядит хуже, чем ничего
const COUNTER_MIN_SHOW = 25;

function pluralRu(n, one, few, many) {
    const mod10 = n % 10;
    const mod100 = n % 100;
    if (mod10 === 1 && mod100 !== 11) return one;
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
    return many;
}

function formatBytes(bytes) {
    if (!bytes) return '0 Б';
    const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    const i = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    const value = bytes / Math.pow(1024, i);
    const digits = (i === 0 || value >= 100) ? 0 : 1;
    return `${value.toFixed(digits).replace('.', ',')} ${units[i]}`;
}

function animateNumber(el, target, duration = 900) {
    const start = performance.now();
    const step = (now) => {
        const p = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - p, 3);
        el.textContent = Math.round(target * eased).toLocaleString('ru-RU');
        if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
}

async function loadDownloadCounter() {
    const block = $('#stats');
    if (!block) return;
    try {
        const res = await fetch('/api/stats', { headers: { 'Accept': 'application/json' } });
        if (!res.ok) return;
        const data = await res.json();
        const downloads = Number(data.downloads) || 0;
        if (downloads < COUNTER_MIN_SHOW) return;

        $('#statDownloadsWord').textContent = pluralRu(downloads, 'файл', 'файла', 'файлов');
        $('#statVolume').textContent = formatBytes(Number(data.bytes) || 0);
        block.classList.remove('hidden');

        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
            $('#statDownloads').textContent = downloads.toLocaleString('ru-RU');
        } else {
            animateNumber($('#statDownloads'), downloads);
        }
    } catch {
        // Счётчик не критичен: молча оставляем его скрытым
    }
}

// ============================================================
// Events / Init
// ============================================================
function initEvents() {
    // Навигация
    $$('.nav-link').forEach(link => {
        link.addEventListener('click', (e) => {
            e.preventDefault();
            switchView(link.dataset.view);
        });
    });

    // Кнопки
    $('#analyzeBtn').addEventListener('click', analyze);
    $('#pasteBtn').addEventListener('click', async () => {
        try {
            const text = await navigator.clipboard.readText();
            if (text) {
                $('#urlInput').value = text;
                showToast('Ссылки вставлены из буфера', 'success');
            } else {
                showToast('Буфер пуст', 'warning');
            }
        } catch {
            showToast('Не удалось прочитать буфер обмена', 'error');
        }
    });
    $('#clearBtn').addEventListener('click', () => {
        $('#urlInput').value = '';
        $('#metaResults').innerHTML = '';
        $('#errorBox').classList.add('hidden');
        $('#bulkPanel').classList.add('hidden');
        currentMeta = [];
    });

    // Меняем подпись кнопки при смене формата
    $$('input[name="format"]').forEach(radio => {
        radio.addEventListener('change', () => {
            $('#analyzeBtn').textContent =
                getFormat('format') === 'mp3' ? 'Анализировать (MP3)' : 'Анализировать';
        });
    });

    // Плейлисты
    $('#loadPlaylistBtn').addEventListener('click', loadPlaylist);
    $('#addAllPlaylistBtn').addEventListener('click', addSelectedPlaylist);
    $('#playlistList').addEventListener('change', updatePlaylistHeaderVisibility);
    $('#playlistUrl').addEventListener('keydown', (e) => {
        if (e.key === 'Enter') loadPlaylist();
    });

    // Ввод Enter в поле URL
    $('#urlInput').addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) analyze();
    });

    // Счётчик загрузок
    loadDownloadCounter();
}

// ---------- Init ----------
initEvents();