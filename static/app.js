document.addEventListener('DOMContentLoaded', () => {
    const searchInput = document.getElementById('searchInput');
    const searchBtn = document.getElementById('searchBtn');
    const searchBtnText = document.getElementById('searchBtnText');
    const searchSpinner = document.getElementById('searchSpinner');
    const searchResults = document.getElementById('searchResults');
    
    const albumsSection = document.getElementById('albumsSection');
    const backToSearchBtn = document.getElementById('backToSearchBtn');
    const downloadAllBtn = document.getElementById('downloadAllBtn');
    const albumsGrid = document.getElementById('albumsGrid');
    
    const processSection = document.getElementById('processSection');
    const consoleOutput = document.getElementById('consoleOutput');
    const downloadBtn = document.getElementById('downloadBtn');
    const statusIndicator = document.getElementById('statusIndicator');

    let currentArtistUrl = "";

    function escapeHtml(str) {
        return String(str)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    searchBtn.addEventListener('click', performSearch);
    searchInput.addEventListener('keypress', (e) => {
        if (e.key === 'Enter') performSearch();
    });
    
    backToSearchBtn.addEventListener('click', () => {
        albumsSection.classList.add('hidden');
        searchResults.classList.remove('hidden');
    });

    downloadAllBtn.addEventListener('click', () => {
        startDownload(currentArtistUrl, null, null);
    });

    async function performSearch() {
        const query = searchInput.value.trim();
        if (!query) return;

        searchBtnText.classList.add('hidden');
        searchSpinner.classList.remove('hidden');
        searchBtn.disabled = true;
        searchResults.innerHTML = '';
        searchResults.classList.remove('hidden');
        albumsSection.classList.add('hidden');
        processSection.classList.add('hidden');
        downloadBtn.classList.add('hidden');

        try {
            const res = await fetch(`/api/search?q=${encodeURIComponent(query)}`);
            const data = await res.json();

            if (!res.ok || data.error) {
                searchResults.innerHTML = `<div class="artist-card" style="color:red">${escapeHtml(data.error || 'Ошибка сервера')}</div>`;
            } else if (!Array.isArray(data) || data.length === 0) {
                searchResults.innerHTML = '<div class="artist-card">Ничего не найдено</div>';
            } else {
                data.forEach(artist => {
                    const card = document.createElement('div');
                    card.className = 'artist-card';
                    card.innerHTML = `
                        <div class="artist-info">
                            <h3>${escapeHtml(artist.name)}</h3>
                        </div>
                        <button class="select-btn" data-url="${escapeHtml(artist.url)}">Выбрать</button>
                    `;
                    searchResults.appendChild(card);
                });

                document.querySelectorAll('.select-btn').forEach(btn => {
                    btn.addEventListener('click', (e) => {
                        const url = e.target.getAttribute('data-url');
                        fetchAlbums(url);
                    });
                });
            }
        } catch (e) {
            searchResults.innerHTML = `<div class="artist-card" style="color:red">Ошибка соединения</div>`;
        } finally {
            searchBtnText.classList.remove('hidden');
            searchSpinner.classList.add('hidden');
            searchBtn.disabled = false;
        }
    }

    async function fetchAlbums(artistUrl) {
        currentArtistUrl = artistUrl;
        searchResults.classList.add('hidden');
        albumsSection.classList.remove('hidden');
        albumsGrid.innerHTML = '<div style="grid-column: span 2; text-align: center; padding: 20px;">Загрузка альбомов...</div>';
        
        try {
            const res = await fetch(`/api/albums?url=${encodeURIComponent(artistUrl)}`);
            const albums = await res.json();
            
            albumsGrid.innerHTML = '';

            if (!res.ok || albums.error) {
                albumsGrid.innerHTML = `<div style="grid-column: span 2; color:red">${escapeHtml(albums.error || 'Ошибка загрузки альбомов')}</div>`;
            } else if (!Array.isArray(albums) || albums.length === 0) {
                albumsGrid.innerHTML = '<div style="grid-column: span 2; text-align: center; color: var(--text-muted);">Альбомы не найдены. Вы можете скачать все треки.</div>';
            } else {
                albums.forEach(album => {
                    const card = document.createElement('div');
                    card.className = 'album-card';
                    card.innerHTML = `<div class="album-name">${escapeHtml(album.name)}</div>`;
                    card.addEventListener('click', () => {
                        startDownload(artistUrl, album.url, album.name);
                    });
                    albumsGrid.appendChild(card);
                });
            }
        } catch (e) {
            albumsGrid.innerHTML = `<div style="grid-column: span 2; color:red">Ошибка загрузки альбомов</div>`;
        }
    }

    const stopBtn = document.getElementById('stopBtn');
    let currentEventSource = null;
    let currentTaskId = null;

    stopBtn.addEventListener('click', async () => {
        if (currentTaskId) {
            stopBtn.disabled = true;
            stopBtn.textContent = 'Отменяем...';
            try {
                await fetch(`/api/cancel?task_id=${currentTaskId}`);
            } catch (e) {}
        }
    });

    function startDownload(artistUrl, albumUrl, albumName) {
        albumsSection.classList.add('hidden');
        processSection.classList.remove('hidden');
        consoleOutput.innerHTML = '<div>Подключение к серверу...</div>';
        downloadBtn.classList.add('hidden');
        stopBtn.classList.remove('hidden');
        stopBtn.disabled = false;
        stopBtn.textContent = 'Отменить';
        statusIndicator.style.backgroundColor = 'var(--primary)';
        statusIndicator.style.animation = 'pulse 2s infinite';

        currentTaskId = Date.now().toString();

        let url = `/api/download?url=${encodeURIComponent(artistUrl)}&task_id=${currentTaskId}`;
        if (albumUrl && albumName) {
            url += `&album_url=${encodeURIComponent(albumUrl)}&album_name=${encodeURIComponent(albumName)}`;
        }

        if (currentEventSource) {
            currentEventSource.close();
        }
        currentEventSource = new EventSource(url);

        currentEventSource.onmessage = function(event) {
            const text = event.data;
            if (text.startsWith("DONE|")) {
                const zipUrl = text.split("|")[1];
                currentEventSource.close();
                statusIndicator.style.backgroundColor = 'var(--success)';
                statusIndicator.style.animation = 'none';
                
                downloadBtn.href = zipUrl;
                downloadBtn.classList.remove('hidden');
                stopBtn.classList.add('hidden');
                
                consoleOutput.innerHTML += `<div style="color: #10b981; font-weight: bold;">[УСПЕХ] Все готово! Нажмите кнопку ниже для скачивания архива.</div>`;
                consoleOutput.scrollTop = consoleOutput.scrollHeight;
            } else if (text.startsWith("DONE_CANCELLED|")) {
                currentEventSource.close();
                statusIndicator.style.backgroundColor = 'var(--text-muted)';
                statusIndicator.style.animation = 'none';
                stopBtn.classList.add('hidden');
                
                consoleOutput.innerHTML += `<div style="color: #ef4444; font-weight: bold;">[ОТМЕНА] Скачивание прервано. Скачанные файлы удалены.</div>`;
                consoleOutput.scrollTop = consoleOutput.scrollHeight;
            } else {
                const line = document.createElement('div');
                line.textContent = `> ${text}`;
                consoleOutput.appendChild(line);
                consoleOutput.scrollTop = consoleOutput.scrollHeight;
            }
        };

        currentEventSource.onerror = function() {
            currentEventSource.close();
            statusIndicator.style.backgroundColor = 'red';
            statusIndicator.style.animation = 'none';
            stopBtn.classList.add('hidden');
        };
    }
});
