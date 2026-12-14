import os
import time
import re
import json
import urllib.request
import urllib.parse
import zipfile
import shutil
import socket
import threading
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB
from playwright.sync_api import sync_playwright
import redis

cancel_flags = {}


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
    host = os.getenv("REDIS_HOST", "redis")
    port = int(os.getenv("REDIS_PORT", "6379"))
    if not is_tcp_reachable(host, port):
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
        return client
    except Exception:
        return None


def check_redis_status():
    return "connected" if get_redis_client() is not None else "unavailable"


def set_cancel_flag(task_id: str):
    if not task_id:
        return
    cancel_flags[task_id] = True
    client = get_redis_client()
    if client is not None:
        try:
            client.set(f"cancel:{task_id}", "1", ex=3600)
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


def _open_browser(p):
    ws_endpoint = os.getenv("BROWSER_WS_ENDPOINT")
    if ws_endpoint:
        return p.chromium.connect(ws_endpoint)

    cdp_url = os.getenv("BROWSER_CDP_URL")
    if cdp_url:
        try:
            return p.chromium.connect_over_cdp(cdp_url)
        except Exception:
            pass

    return p.chromium.launch(headless=True)

def normalize_text(text):
    text = re.sub(r'\b(feat|ft|prod|remix|by)\b', '', text, flags=re.IGNORECASE)
    text = re.sub(r'[^a-zA-Zа-яА-Я0-9]', '', text).lower()
    return text

def cleanup_old_cache():
    # Удаляем старые папки загрузок
    for item in os.listdir('.'):
        if item.startswith("Downloads_") and os.path.isdir(item):
            try:
                shutil.rmtree(item, ignore_errors=True)
            except:
                pass
                
    # Удаляем старые zip архивы
    static_dir = "static"
    if os.path.exists(static_dir):
        for item in os.listdir(static_dir):
            if item.endswith(".zip"):
                try:
                    os.remove(os.path.join(static_dir, item))
                except:
                    pass

def download_artist_pipeline(artist_url, pages=3, album_url=None, album_name=None, task_id=None):
    yield "data: Очистка старого кэша...\n\n"
    cleanup_old_cache()
    
    yield "data: Инициализация браузера...\n\n"
    
    artist_slug = artist_url.strip("/").split("/")[-1]
    
    if album_url and album_name:
        safe_album = "".join(c for c in album_name if c.isalnum() or c in " .-_()").strip()
        save_dir = f"Downloads_{artist_slug}_{safe_album}"
        zip_name = f"{artist_slug}_{safe_album}.zip"
    else:
        save_dir = f"Downloads_{artist_slug}"
        zip_name = f"{artist_slug}_Collection.zip"
        
    zip_path = os.path.join("static", zip_name)
        
    if not os.path.exists(save_dir):
        os.makedirs(save_dir)
        
    yield f"data: Создана временная папка {save_dir}\n\n"
    
    track_to_album = {}
    
    def handle_cancel():
        if task_id and is_cancelled(task_id):
            if os.path.exists(save_dir):
                shutil.rmtree(save_dir, ignore_errors=True)
            if os.path.exists(zip_path):
                os.remove(zip_path)
            return True
        return False
    
    with sync_playwright() as p:
        browser = _open_browser(p)
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()
        
        # 1. Загрузка треков
        yield "data: [1/3] Начинаем парсинг треков...\n\n"
        
        if album_url and album_name:
            urls_to_visit = [album_url]
        else:
            urls_to_visit = [f"{artist_url}/tracks?page={i}" for i in range(1, pages + 1)]
            
        for idx_url, url in enumerate(urls_to_visit, 1):
            if handle_cancel():
                yield "data: DONE_CANCELLED|\n\n"
                return
                
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=15000)
            except:
                pass
            page.wait_for_timeout(2000)
            
            if handle_cancel():
                yield "data: DONE_CANCELLED|\n\n"
                return
                
            yield f"data: Считываем страницу {idx_url}...\n\n"
            
            try:
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            except:
                pass
            page.wait_for_timeout(1000)
            
            buttons = page.locator('button[title^="Скачать трек"]').all()
            if not buttons and not album_url:
                yield f"data: На странице {idx_url} больше нет треков.\n\n"
                break
                
            yield f"data: Найдено {len(buttons)} треков.\n\n"
            
            for idx, btn in enumerate(buttons, 1):
                if handle_cancel():
                    yield "data: DONE_CANCELLED|\n\n"
                    return
                    
                title = btn.get_attribute('title')
                if not title: continue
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
                
                if not os.path.exists(filepath):
                    max_retries = 3
                    success = False
                    
                    for attempt in range(max_retries):
                        if handle_cancel():
                            yield "data: DONE_CANCELLED|\n\n"
                            return
                            
                        try:
                            # Небольшая пауза между скачиваниями (имитация реального пользователя)
                            page.wait_for_timeout(1500)
                            
                            btn.scroll_into_view_if_needed()
                            # Увеличиваем таймаут до 60 секунд
                            with page.expect_download(timeout=60000) as download_info:
                                btn.evaluate("node => node.click()")
                            download = download_info.value
                            download.save_as(filepath)
                            
                            if attempt > 0:
                                yield f"data: Скачан трек {idx}/{len(buttons)}: {safe_title} (со {attempt + 1} попытки)\n\n"
                            else:
                                yield f"data: Скачан трек {idx}/{len(buttons)}: {safe_title}\n\n"
                            success = True
                            break
                        except Exception as e:
                            if attempt < max_retries - 1:
                                yield f"data: Ошибка скачивания {safe_title} (попытка {attempt + 1}), пробуем снова...\n\n"
                                # Обновляем страницу, если что-то зависло? Лучше просто подождать
                                page.wait_for_timeout(3000)
                            else:
                                yield f"data: Ошибка скачивания {safe_title}: превышен лимит попыток. Ошибка: {e}\n\n"
                else:
                    yield f"data: Трек {idx}/{len(buttons)} уже существует, пропускаем.\n\n"
                
        # 2. Сбор альбомов (если нужно)
        if not album_url:
            if handle_cancel():
                yield "data: DONE_CANCELLED|\n\n"
                return
                
            yield "data: [2/3] Начинаем сбор базы альбомов...\n\n"
            albums_url = artist_url.rstrip("/") + "/albums"
            try:
                page.goto(albums_url, wait_until="domcontentloaded", timeout=15000)
            except:
                pass
            page.wait_for_timeout(2000)
            
            album_links = page.locator('a[href^="/albums/"]').all()
            albums_to_visit = []
            for link in album_links:
                href = link.get_attribute("href")
                title = link.get_attribute("title")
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
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                except:
                    pass
                page.wait_for_timeout(1000)
                
                previous_height = 0
                while True:
                    try:
                        current_height = page.evaluate("document.body.scrollHeight")
                        if current_height == previous_height:
                            break
                        previous_height = current_height
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(500)
                    except:
                        break
                        
                buttons = page.locator('button[title^="Скачать трек"]').all()
                for btn in buttons:
                    btn_title = btn.get_attribute("title")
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
                yield f"data: Альбом '{a_name}' проанализирован.\n\n"
        else:
            yield "data: [2/3] Сбор альбомов пропущен (выбран один альбом).\n\n"
            
        browser.close()
        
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
            
            # 100% чистка тегов и установка правильных!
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
            album = track_to_album.get(safe_title)
            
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
    
    # Ensure static directory exists
    if not os.path.exists("static"):
        os.makedirs("static")
        
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, f_names in os.walk(save_dir):
            for f in f_names:
                zf.write(os.path.join(root, f), os.path.relpath(os.path.join(root, f), save_dir))
                
    # Удаляем временную папку с сырыми MP3, так как они уже в архиве
    shutil.rmtree(save_dir, ignore_errors=True)
                
    yield f"data: Архив готов! Временные файлы удалены.\n\n"
    yield f"data: DONE|/static/{zip_name}\n\n"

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

    with sync_playwright() as p:
        browser = _open_browser(p)
        page = browser.new_page()
        try:
            # Правильный формат URL для поиска на сайте: /search/запрос
            page.goto(f"https://music.pesni.me/search/{urllib.parse.quote(query.lower())}", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(2000)
            
            artists = []
            links = page.locator('a[href^="/artists/"]').all()
            for link in links:
                href = link.get_attribute('href')
                name = link.inner_text().strip()
                if href and name:
                    artists.append({"name": name, "url": "https://music.pesni.me" + href})
            
            unique_artists = []
            seen = set()
            from difflib import SequenceMatcher
            
            for a in artists:
                if a['url'] not in seen and a['name']:
                    # Проверяем, насколько имя артиста похоже на запрос, чтобы отсеять левый мусор с сайта
                    similarity = SequenceMatcher(None, query.lower(), a['name'].lower()).ratio()
                    if query.lower() in a['name'].lower() or similarity > 0.4:
                        seen.add(a['url'])
                        unique_artists.append(a)

            if client is not None:
                try:
                    client.set(cache_key, json.dumps(unique_artists, ensure_ascii=False), ex=1800)
                except Exception:
                    pass
                    
            return unique_artists
        finally:
            browser.close()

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

    with sync_playwright() as p:
        browser = _open_browser(p)
        page = browser.new_page()
        try:
            albums_url = artist_url.rstrip("/") + "/albums"
            page.goto(albums_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(2000)
            
            album_links = page.locator('a[href^="/albums/"]').all()
            albums = []
            seen = set()
            for link in album_links:
                href = link.get_attribute("href")
                title = link.get_attribute("title")
                if href and title and href not in seen:
                    clean_title = title.replace("Слушать альбом ", "").strip()
                    albums.append({"name": clean_title, "url": "https://music.pesni.me" + href})
                    seen.add(href)

            if client is not None:
                try:
                    client.set(cache_key, json.dumps(albums, ensure_ascii=False), ex=1800)
                except Exception:
                    pass

            return albums
        except Exception as e:
            return []
        finally:
            browser.close()
