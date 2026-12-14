import os
import time
import re
import json
import base64
import urllib.request
import urllib.parse
import urllib.error
import zipfile
import shutil
import socket
import threading
from collections import OrderedDict
from difflib import SequenceMatcher
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB
import redis
import websocket

DOWNLOADS_DIR = os.path.join("static", "downloads")
_MAX_CANCEL_FLAGS = 1000
cancel_flags: OrderedDict[str, bool] = OrderedDict()
_redis_down_until = 0.0


def is_tcp_reachable(host: str, port: int, timeout: float = 0.5) -> bool:
    """Bounded DNS + TCP check so unavailable Docker Compose hosts don't stall standalone runs."""
    reachable = [False]

    def _probe():
        try:
            with socket.create_connection((host, port), timeout=timeout):
                reachable[0] = True
        except Exception:
            reachable[0] = False

    thread = threading.Thread(target=_probe, daemon=True)
    thread.start()
    thread.join(timeout)
    return reachable[0]


def get_redis_client():
    global _redis_down_until
    now = time.time()
    if now < _redis_down_until:
        return None

    host = os.getenv("REDIS_HOST", "redis")
    port = int(os.getenv("REDIS_PORT", "6379"))
    if not is_tcp_reachable(host, port):
        _redis_down_until = now + 5.0
        return None
    try:
        client = redis.Redis(
            host=host,
            port=port,
            socket_connect_timeout=1,
            socket_timeout=1,
            decode_responses=True,
        )
        client.ping()
        _redis_down_until = 0.0
        return client
    except Exception:
        _redis_down_until = now + 5.0
        return None


def check_redis_status():
    global _redis_down_until
    _redis_down_until = 0.0
    return "connected" if get_redis_client() is not None else "unavailable"


def set_cancel_flag(task_id: str):
    if not task_id:
        return
    cancel_flags[task_id] = True
    cancel_flags.move_to_end(task_id)
    while len(cancel_flags) > _MAX_CANCEL_FLAGS:
        cancel_flags.popitem(last=False)

    client = get_redis_client()
    if client is not None:
        try:
            client.set(f"cancel:{task_id}", "1", ex=3600)
        except Exception:
            pass


def clear_cancel_flag(task_id: str):
    if not task_id:
        return
    cancel_flags.pop(task_id, None)
    client = get_redis_client()
    if client is not None:
        try:
            client.delete(f"cancel:{task_id}")
        except Exception:
            pass


def is_cancelled(task_id: str) -> bool:
    if not task_id:
        return False
    if cancel_flags.get(task_id):
        return True
    client = get_redis_client()
    if client is not None:
        try:
            return client.get(f"cancel:{task_id}") == "1"
        except Exception:
            pass
    return False


class CDPClient:
    """Lightweight Chrome DevTools Protocol client over WebSocket without Playwright/Node.js."""

    def __init__(self, cdp_url: str | None = None, timeout: float = 30.0):
        self.cdp_url = (cdp_url or os.getenv("BROWSER_CDP_URL", "http://host.docker.internal:9222")).rstrip("/")
        self.timeout = timeout
        self.tab_id = None
        self.ws = None
        self._msg_id = 0
        self._events = []

    def __enter__(self):
        self.open_tab()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _localhost_header(self) -> str:
        parsed = urllib.parse.urlparse(self.cdp_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return f"localhost:{port}"

    def _http_json(self, path: str, method: str = "PUT"):
        url = f"{self.cdp_url}{path}"
        headers = {"Host": self._localhost_header()}
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 405 and method == "PUT":
                req_get = urllib.request.Request(url, method="GET", headers=headers)
                with urllib.request.urlopen(req_get, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            raise

    def open_tab(self):
        tab_info = self._http_json("/json/new?about:blank", method="PUT")
        self.tab_id = tab_info["id"]
        ws_url = tab_info["webSocketDebuggerUrl"]

        parsed_cdp = urllib.parse.urlparse(self.cdp_url)
        parsed_ws = urllib.parse.urlparse(ws_url)
        if parsed_cdp.netloc and parsed_ws.netloc != parsed_cdp.netloc:
            ws_scheme = "wss" if parsed_cdp.scheme == "https" else "ws"
            ws_url = urllib.parse.urlunparse(parsed_ws._replace(scheme=ws_scheme, netloc=parsed_cdp.netloc))

        try:
            self.ws = websocket.create_connection(
                ws_url,
                timeout=self.timeout,
                host=self._localhost_header(),
                suppress_origin=True,
            )
            self.send("Page.enable")
            self.send("Runtime.enable")
            self.send("Network.enable")
        except Exception:
            self.close()
            raise

    def send(self, method: str, params: dict | None = None) -> dict:
        if self.ws is None:
            raise RuntimeError("CDP WebSocket is not connected")
        self._msg_id += 1
        msg_id = self._msg_id
        payload = {"id": msg_id, "method": method, "params": params or {}}
        self.ws.send(json.dumps(payload))

        while True:
            raw = self.ws.recv()
            data = json.loads(raw)
            if data.get("id") == msg_id:
                if "error" in data:
                    raise RuntimeError(f"CDP error on {method}: {data['error']}")
                return data.get("result", {})
            self._events.append(data)

    def navigate(self, url: str, wait_sec: float = 2.0):
        self.send("Page.navigate", {"url": url})
        time.sleep(wait_sec)

    def eval_js(self, expression: str):
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def intercept_downloads(self):
        """Deny host disk writes so Chromium emits downloadWillBegin with the MP3 URL instead."""
        self._events.clear()
        try:
            self.send(
                "Browser.setDownloadBehavior",
                {"behavior": "deny", "eventsEnabled": True},
            )
        except Exception:
            self.send("Page.setDownloadBehavior", {"behavior": "deny"})

    def poll_events(self, timeout: float = 0.2):
        if self.ws is None:
            return []
        prev_timeout = self.ws.gettimeout()
        self.ws.settimeout(timeout)
        try:
            while True:
                raw = self.ws.recv()
                self._events.append(json.loads(raw))
        except Exception:
            pass
        finally:
            self.ws.settimeout(prev_timeout)
        events = self._events[:]
        self._events.clear()
        return events

    def get_cookies_header(self, url: str) -> str:
        res = self.send("Network.getCookies", {"urls": [url]})
        cookies = res.get("cookies", [])
        return "; ".join(f"{c['name']}={c['value']}" for c in cookies)

    def close(self):
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        if self.tab_id:
            try:
                req = urllib.request.Request(
                    f"{self.cdp_url}/json/close/{self.tab_id}",
                    method="GET",
                    headers={"Host": self._localhost_header()},
                )
                urllib.request.urlopen(req, timeout=2).close()
            except Exception:
                pass
            self.tab_id = None


def normalize_text(text: str) -> str:
    text = re.sub(r'\b(feat|ft|prod|remix|by)\b', '', text, flags=re.IGNORECASE)
    text = re.sub(r'[^a-zA-Zа-яА-Я0-9]', '', text).lower()
    return text


def cleanup_old_cache(max_age_sec: int = 3600):
    now = time.time()

    for item in os.listdir('.'):
        if item.startswith("Downloads_") and os.path.isdir(item):
            try:
                if now - os.path.getmtime(item) > max_age_sec:
                    shutil.rmtree(item, ignore_errors=True)
            except Exception:
                pass

    if os.path.exists(DOWNLOADS_DIR):
        for item in os.listdir(DOWNLOADS_DIR):
            if item.endswith(".zip"):
                full_path = os.path.join(DOWNLOADS_DIR, item)
                try:
                    if now - os.path.getmtime(full_path) > max_age_sec:
                        os.remove(full_path)
                except Exception:
                    pass


def _download_mp3_via_cdp_url(cdp: CDPClient, page_url: str, target_path: str, timeout_sec: float = 60.0):
    """Wait for Chromium's downloadWillBegin event and stream the MP3 directly into target_path."""
    deadline = time.time() + timeout_sec
    download_url = None
    while time.time() < deadline:
        for ev in cdp.poll_events(timeout=0.3):
            if ev.get("method") in ("Page.downloadWillBegin", "Browser.downloadWillBegin"):
                download_url = ev.get("params", {}).get("url")
                if download_url:
                    break
        if download_url:
            break

    if not download_url:
        raise TimeoutError("Timed out waiting for browser download URL")

    if download_url.startswith(("blob:", "data:")):
        b64_data = cdp.eval_js(
            f"""(async () => {{
                const resp = await fetch({json.dumps(download_url)});
                const buf = await resp.arrayBuffer();
                const bytes = new Uint8Array(buf);
                let bin = '';
                for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
                return btoa(bin);
            }})()"""
        )
        with open(target_path, "wb") as f:
            f.write(base64.b64decode(b64_data))
        return

    ua = cdp.eval_js("navigator.userAgent") or "Mozilla/5.0"
    cookie_hdr = cdp.get_cookies_header(download_url)
    headers = {"User-Agent": ua, "Referer": page_url}
    if cookie_hdr:
        headers["Cookie"] = cookie_hdr

    req = urllib.request.Request(download_url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp, open(target_path, "wb") as out:
        shutil.copyfileobj(resp, out)


def download_artist_pipeline(artist_url, pages=3, album_url=None, album_name=None, task_id=None):
    yield "data: Очистка устаревшего кэша...\n\n"
    cleanup_old_cache()

    yield "data: Инициализация браузера через CDP...\n\n"

    raw_slug = artist_url.strip("/").split("/")[-1]
    artist_slug = re.sub(r'[^a-zA-Z0-9._-]', '', raw_slug).strip(".") or "artist"
    clean_task_id = re.sub(r'[^a-zA-Z0-9_-]', '', str(task_id))[:64] if task_id else ""
    task_suffix = f"_{clean_task_id}" if clean_task_id else ""

    if album_url:
        effective_album = album_name or album_url.strip("/").split("/")[-1] or "album"
        safe_album = "".join(c for c in effective_album if c.isalnum() or c in " .-_()").strip(". ") or "album"
        save_dir = f"Downloads_{artist_slug}_{safe_album}{task_suffix}"
        zip_name = f"{artist_slug}_{safe_album}{task_suffix}.zip"
    else:
        save_dir = f"Downloads_{artist_slug}{task_suffix}"
        zip_name = f"{artist_slug}_Collection{task_suffix}.zip"

    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
    zip_path = os.path.join(DOWNLOADS_DIR, zip_name)
    if not os.path.abspath(zip_path).startswith(os.path.abspath(DOWNLOADS_DIR) + os.sep):
        raise ValueError("Invalid archive path")

    os.makedirs(save_dir, exist_ok=True)
    yield f"data: Создана временная папка {save_dir}\n\n"

    track_to_album = {}
    track_to_album_norm = {}

    def handle_cancel():
        if task_id and is_cancelled(task_id):
            if os.path.exists(save_dir):
                shutil.rmtree(save_dir, ignore_errors=True)
            if os.path.exists(zip_path):
                os.remove(zip_path)
            clear_cancel_flag(task_id)
            return True
        return False

    try:
        with CDPClient() as cdp:
            cdp.intercept_downloads()

            yield "data: [1/3] Начинаем парсинг треков...\n\n"

            if album_url:
                urls_to_visit = [album_url]
            else:
                urls_to_visit = [f"{artist_url}/tracks?page={i}" for i in range(1, pages + 1)]

            for idx_url, url in enumerate(urls_to_visit, 1):
                if handle_cancel():
                    yield "data: DONE_CANCELLED|\n\n"
                    return

                try:
                    cdp.navigate(url, wait_sec=2.0)
                except Exception:
                    pass

                if handle_cancel():
                    yield "data: DONE_CANCELLED|\n\n"
                    return

                yield f"data: Считываем страницу {idx_url}...\n\n"

                try:
                    cdp.eval_js("window.scrollTo(0, document.body.scrollHeight)")
                except Exception:
                    pass
                time.sleep(1.0)

                titles = cdp.eval_js(
                    """Array.from(document.querySelectorAll('button[title^="Скачать трек"]'))
                            .map(b => b.getAttribute('title') || '')"""
                ) or []

                if not titles and not album_url:
                    yield f"data: На странице {idx_url} больше нет треков.\n\n"
                    break

                yield f"data: Найдено {len(titles)} треков.\n\n"

                for idx, title in enumerate(titles, 1):
                    if handle_cancel():
                        yield "data: DONE_CANCELLED|\n\n"
                        return

                    if not title:
                        continue
                    track_name = title.replace("Скачать трек ", "").strip()
                    safe_title = "".join(c for c in track_name if c.isalnum() or c in " .-_()").strip()
                    filepath = os.path.join(save_dir, f"{safe_title}.mp3")

                    if album_name:
                        if " - " in track_name:
                            _, clean_title = track_name.split(" - ", 1)
                        else:
                            clean_title = track_name
                        safe_title_lower = "".join(c for c in clean_title if c.isalnum() or c in " .-_()").strip().lower()
                        track_to_album[safe_title_lower] = album_name
                        track_to_album_norm[normalize_text(clean_title)] = album_name

                    if not os.path.exists(filepath):
                        max_retries = 3
                        for attempt in range(max_retries):
                            if handle_cancel():
                                yield "data: DONE_CANCELLED|\n\n"
                                return

                            try:
                                time.sleep(1.5)
                                cdp.poll_events(timeout=0.05)
                                cdp.eval_js(
                                    f"""(() => {{
                                        const btns = document.querySelectorAll('button[title^="Скачать трек"]');
                                        const btn = btns[{idx - 1}];
                                        if (!btn) throw new Error('Button not found');
                                        btn.scrollIntoView({{block: 'center'}});
                                        btn.click();
                                    }})()"""
                                )
                                _download_mp3_via_cdp_url(cdp, url, filepath, timeout_sec=60.0)

                                if attempt > 0:
                                    yield f"data: Скачан трек {idx}/{len(titles)}: {safe_title} (со {attempt + 1} попытки)\n\n"
                                else:
                                    yield f"data: Скачан трек {idx}/{len(titles)}: {safe_title}\n\n"
                                break
                            except Exception as e:
                                if os.path.exists(filepath):
                                    os.remove(filepath)
                                if attempt < max_retries - 1:
                                    yield f"data: Ошибка скачивания {safe_title} (попытка {attempt + 1}), пробуем снова...\n\n"
                                    time.sleep(3.0)
                                else:
                                    yield f"data: Ошибка скачивания {safe_title}: превышен лимит попыток. Ошибка: {e}\n\n"
                    else:
                        yield f"data: Трек {idx}/{len(titles)} уже существует, пропускаем.\n\n"

            if not album_url:
                if handle_cancel():
                    yield "data: DONE_CANCELLED|\n\n"
                    return

                yield "data: [2/3] Начинаем сбор базы альбомов...\n\n"
                albums_url = artist_url.rstrip("/") + "/albums"
                try:
                    cdp.navigate(albums_url, wait_sec=2.0)
                except Exception:
                    pass

                raw_albums = cdp.eval_js(
                    """Array.from(document.querySelectorAll('a[href^="/albums/"]'))
                            .map(a => ({href: a.getAttribute('href'), title: a.getAttribute('title')}))"""
                ) or []

                albums_to_visit = []
                for item in raw_albums:
                    href = item.get("href")
                    title = item.get("title")
                    if href and title:
                        clean_title = title.replace("Слушать альбом ", "").strip()
                        albums_to_visit.append((clean_title, href))

                albums_to_visit = list(set(albums_to_visit))
                yield f"data: Найдено {len(albums_to_visit)} альбомов.\n\n"

                for a_name, href in albums_to_visit:
                    if handle_cancel():
                        yield "data: DONE_CANCELLED|\n\n"
                        return

                    url = f"https://music.pesni.me{href}"
                    try:
                        cdp.navigate(url, wait_sec=1.0)
                    except Exception:
                        pass

                    previous_height = 0
                    while True:
                        try:
                            current_height = cdp.eval_js("document.body.scrollHeight") or 0
                            if current_height == previous_height:
                                break
                            previous_height = current_height
                            cdp.eval_js("window.scrollTo(0, document.body.scrollHeight)")
                            time.sleep(0.5)
                        except Exception:
                            break

                    btn_titles = cdp.eval_js(
                        """Array.from(document.querySelectorAll('button[title^="Скачать трек"]'))
                                .map(b => b.getAttribute('title') || '')"""
                    ) or []

                    for btn_title in btn_titles:
                        if btn_title:
                            t_name = btn_title.replace("Скачать трек ", "").strip()
                            t_name = re.sub(r'\s*\([^)]* 20\d\d\)$', '', t_name, flags=re.IGNORECASE)

                            if a_name.lower() == "vk акустика" and "акустика" not in t_name.lower():
                                t_name += " (Акустика)"

                            if " - " in t_name:
                                _, clean_title = t_name.split(" - ", 1)
                            else:
                                clean_title = t_name

                            safe_name = "".join(c for c in clean_title if c.isalnum() or c in " .-_()").strip().lower()
                            track_to_album[safe_name] = a_name
                            track_to_album_norm[normalize_text(clean_title)] = a_name
                    yield f"data: Альбом '{a_name}' проанализирован.\n\n"
            else:
                yield "data: [2/3] Сбор альбомов пропущен (выбран один альбом).\n\n"

        if handle_cancel():
            yield "data: DONE_CANCELLED|\n\n"
            return

        yield "data: [3/3] Начинаем простановку тегов и упаковку...\n\n"

        files = [f for f in os.listdir(save_dir) if f.endswith('.mp3')]
        count_updated = 0
        count_not_found = 0

        for file in files:
            if handle_cancel():
                yield "data: DONE_CANCELLED|\n\n"
                return

            filepath = os.path.join(save_dir, file)
            try:
                audio = MP3(filepath, ID3=ID3)

                if audio.tags is not None:
                    audio.tags.clear()
                audio.add_tags()

                name_without_ext = file[:-4].strip()
                if " - " in name_without_ext:
                    artist, title = name_without_ext.split(" - ", 1)
                else:
                    artist = artist_slug
                    title = name_without_ext

                audio.tags.add(TIT2(encoding=3, text=title))
                audio.tags.add(TPE1(encoding=3, text=artist))

                safe_title = "".join(c for c in title if c.isalnum() or c in " .-_()").strip().lower()
                album = track_to_album.get(safe_title) or track_to_album_norm.get(normalize_text(title))

                if album:
                    audio.tags.add(TALB(encoding=3, text=album))
                    count_updated += 1
                else:
                    count_not_found += 1

                audio.save(v2_version=3)
            except Exception as e:
                yield f"data: Ошибка тегов {file}: {e}\n\n"

        yield f"data: Теги готовы. Альбомов: {count_updated}, Синглов: {count_not_found}\n\n"

        if handle_cancel():
            yield "data: DONE_CANCELLED|\n\n"
            return

        yield "data: Создаем ZIP архив...\n\n"

        os.makedirs(DOWNLOADS_DIR, exist_ok=True)
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for root, _, f_names in os.walk(save_dir):
                for f in f_names:
                    zf.write(os.path.join(root, f), os.path.relpath(os.path.join(root, f), save_dir))

        shutil.rmtree(save_dir, ignore_errors=True)

        yield "data: Архив готов! Временные файлы удалены.\n\n"
        yield f"data: DONE|/static/downloads/{zip_name}\n\n"
    finally:
        clear_cancel_flag(task_id)


def search_artist_api(query):
    cache_key = f"search:{query.strip().lower()}"
    client = get_redis_client()
    if client is not None:
        try:
            cached = client.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    with CDPClient() as cdp:
        cdp.navigate(f"https://music.pesni.me/search/{urllib.parse.quote(query.lower())}", wait_sec=2.0)

        raw_links = cdp.eval_js(
            """Array.from(document.querySelectorAll('a[href^="/artists/"]'))
                    .map(a => ({href: a.getAttribute('href'), name: (a.innerText || '').trim()}))"""
        ) or []

        artists = [
            {"name": item["name"], "url": "https://music.pesni.me" + item["href"]}
            for item in raw_links
            if item.get("href") and item.get("name")
        ]

        unique_artists = []
        seen = set()
        for a in artists:
            if a['url'] not in seen and a['name']:
                similarity = SequenceMatcher(None, query.lower(), a['name'].lower()).ratio()
                if query.lower() in a['name'].lower() or similarity > 0.4:
                    seen.add(a['url'])
                    unique_artists.append(a)

        if client is not None and unique_artists:
            try:
                client.set(cache_key, json.dumps(unique_artists, ensure_ascii=False), ex=1800)
            except Exception:
                pass

        return unique_artists


def get_artist_albums(artist_url):
    cache_key = f"albums:{artist_url.strip()}"
    client = get_redis_client()
    if client is not None:
        try:
            cached = client.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    try:
        with CDPClient() as cdp:
            albums_url = artist_url.rstrip("/") + "/albums"
            cdp.navigate(albums_url, wait_sec=2.0)

            raw_links = cdp.eval_js(
                """Array.from(document.querySelectorAll('a[href^="/albums/"]'))
                        .map(a => ({href: a.getAttribute('href'), title: a.getAttribute('title')}))"""
            ) or []

            albums = []
            seen = set()
            for item in raw_links:
                href = item.get("href")
                title = item.get("title")
                if href and title and href not in seen:
                    clean_title = title.replace("Слушать альбом ", "").strip()
                    albums.append({"name": clean_title, "url": "https://music.pesni.me" + href})
                    seen.add(href)

            if client is not None and albums:
                try:
                    client.set(cache_key, json.dumps(albums, ensure_ascii=False), ex=1800)
                except Exception:
                    pass

            return albums
    except Exception:
        return []
