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
    $$('.nav-link').forEach(l => l.classList.toggle('active', l.dataset.view === viewName));
    const el = $(`#view-${viewName}`);
    if (el) el.classList.add('active');
    window.scrollTo({ top: 0, behavior: 'smooth' });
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

    const fmt = $('#formatSelect').value;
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
    const fmt = $('#formatSelect').value;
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
    const fmt = $('#playlistFormat').value;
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
    $('#formatSelect').addEventListener('change', () => {
        const fmt = $('#formatSelect').value;
        $('#analyzeBtn').textContent = fmt === 'mp3' ? 'Анализировать (MP3)' : 'Анализировать';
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
}

// ---------- Init ----------
initEvents();