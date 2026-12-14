from flask import Flask, request, jsonify, Response, render_template
from scraper import (
    search_artist_api,
    download_artist_pipeline,
    get_artist_albums,
    set_cancel_flag,
    check_redis_status,
    is_tcp_reachable,
    DOWNLOADS_DIR,
)
import os
import re
import time
import urllib.parse
import psycopg2

app = Flask(__name__)

os.makedirs(DOWNLOADS_DIR, exist_ok=True)
os.makedirs("templates", exist_ok=True)

_db_initialized = False
_db_down_until = 0.0
_ALLOWED_HOSTS = {"music.pesni.me", "www.music.pesni.me"}


def is_allowed_music_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return parsed.scheme == "https" and parsed.netloc.lower() in _ALLOWED_HOSTS
    except Exception:
        return False


def get_db_connection():
    global _db_down_until
    now = time.time()
    if now < _db_down_until:
        raise ConnectionError("PostgreSQL cooldown active")
    host = os.getenv("POSTGRES_HOST", "postgres")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    if not is_tcp_reachable(host, port):
        _db_down_until = now + 5.0
        raise ConnectionError(f"PostgreSQL host {host}:{port} unreachable")
    _db_down_until = 0.0
    return psycopg2.connect(
        host=host,
        port=port,
        dbname=os.getenv("POSTGRES_DB", "music_downloader"),
        user=os.getenv("POSTGRES_USER", "music_user"),
        password=os.getenv("POSTGRES_PASSWORD", "music_secret_pass"),
        connect_timeout=2,
    )


def init_db():
    global _db_initialized
    conn = None
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS request_history (
                        id SERIAL PRIMARY KEY,
                        action VARCHAR(32) NOT NULL,
                        target TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
        _db_initialized = True
        print("[OK] PostgreSQL connected and initialized", flush=True)
        return True
    except Exception as e:
        print(f"[WARN] PostgreSQL unavailable at startup: {e}", flush=True)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def check_postgres_status():
    global _db_down_until
    _db_down_until = 0.0
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
        return "connected"
    except Exception:
        return "unavailable"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def log_action(action: str, target: str):
    if not _db_initialized:
        init_db()
    conn = None
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO request_history (action, target) VALUES (%s, %s);",
                    (action, target),
                )
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def bootstrap():
    port = int(os.getenv("PORT", "5000"))
    print(f"[INFO] Starting Music Downloader Web App on port {port}...", flush=True)
    init_db()
    redis_state = check_redis_status()
    if redis_state == "connected":
        print("[OK] Redis connected", flush=True)
    else:
        print("[WARN] Redis unavailable, using in-memory fallback", flush=True)


@app.route('/health')
def health():
    redis_status = check_redis_status()
    postgres_status = check_postgres_status()
    require_deps = os.getenv("REQUIRE_DEPS", "false").lower() in ("1", "true", "yes")

    if require_deps and (redis_status != "connected" or postgres_status != "connected"):
        return jsonify(
            {
                "status": "degraded",
                "service": "music-downloader-web",
                "redis": redis_status,
                "postgres": postgres_status,
            }
        ), 503

    return jsonify(
        {
            "status": "ok",
            "service": "music-downloader-web",
            "redis": redis_status,
            "postgres": postgres_status,
        }
    ), 200


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/search')
def search():
    query = request.args.get('q', '')
    if not query:
        return jsonify([])
    log_action("search", query)
    try:
        results = search_artist_api(query)
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/albums')
def albums():
    artist_url = request.args.get('url', '')
    if not artist_url:
        return jsonify([])
    if not is_allowed_music_url(artist_url):
        return jsonify({"error": "Invalid 'url' parameter"}), 400
    log_action("albums", artist_url)
    try:
        results = get_artist_albums(artist_url)
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/cancel')
def cancel():
    task_id = request.args.get('task_id', '')
    if task_id:
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', task_id):
            return jsonify({"error": "Invalid 'task_id' parameter"}), 400
        set_cancel_flag(task_id)
    return jsonify({"status": "cancelled"})


@app.route('/api/download')
def download():
    artist_url = request.args.get('url', '')
    album_url = request.args.get('album_url')
    album_name = request.args.get('album_name')
    task_id = request.args.get('task_id')
    if task_id and not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', task_id):
        return jsonify({"error": "Invalid 'task_id' parameter"}), 400
    try:
        pages = int(request.args.get('pages', 3))
        if pages < 1:
            raise ValueError("pages must be >= 1")
    except ValueError:
        return jsonify({"error": "Invalid 'pages' parameter"}), 400

    if not artist_url:
        return "Missing URL", 400
    if not is_allowed_music_url(artist_url):
        return jsonify({"error": "Invalid 'url' parameter"}), 400
    if album_url and not is_allowed_music_url(album_url):
        return jsonify({"error": "Invalid 'album_url' parameter"}), 400
    if album_url and not album_name:
        album_name = album_url.strip("/").split("/")[-1] or "album"

    log_action("download", album_url or artist_url)

    def generate():
        try:
            for message in download_artist_pipeline(artist_url, pages, album_url, album_name, task_id):
                yield message
        except Exception as e:
            yield f"data: Ошибка сервера: {str(e)}\n\n"

    return Response(generate(), mimetype='text/event-stream')


bootstrap()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv("PORT", "5000")))
