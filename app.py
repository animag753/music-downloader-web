from flask import Flask, request, jsonify, Response, render_template, send_from_directory
from scraper import (
    search_artist_api,
    download_artist_pipeline,
    get_artist_albums,
    set_cancel_flag,
    check_redis_status,
    is_tcp_reachable,
)
import os
import psycopg2

app = Flask(__name__)

if not os.path.exists("static"):
    os.makedirs("static")
    
if not os.path.exists("templates"):
    os.makedirs("templates")


def get_db_connection():
    host = os.getenv("POSTGRES_HOST", "postgres")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    if not is_tcp_reachable(host, port):
        raise ConnectionError(f"PostgreSQL host {host}:{port} unreachable")
    return psycopg2.connect(
        host=host,
        port=port,
        dbname=os.getenv("POSTGRES_DB", "music_downloader"),
        user=os.getenv("POSTGRES_USER", "music_user"),
        password=os.getenv("POSTGRES_PASSWORD", "music_secret_pass"),
        connect_timeout=2,
    )


def init_db():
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
        conn.close()
        print("[OK] PostgreSQL connected and initialized", flush=True)
        return True
    except Exception as e:
        print(f"[WARN] PostgreSQL unavailable at startup: {e}", flush=True)
        return False


def check_postgres_status():
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
        conn.close()
        return "connected"
    except Exception:
        return "unavailable"


def log_action(action: str, target: str):
    try:
        conn = get_db_connection()
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO request_history (action, target) VALUES (%s, %s);",
                    (action, target),
                )
        conn.close()
    except Exception:
        pass


@app.route('/health')
def health():
    return jsonify(
        {
            "status": "ok",
            "service": "music-downloader-web",
            "redis": check_redis_status(),
            "postgres": check_postgres_status(),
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
        set_cancel_flag(task_id)
    return jsonify({"status": "cancelled"})

@app.route('/api/download')
def download():
    artist_url = request.args.get('url', '')
    album_url = request.args.get('album_url')
    album_name = request.args.get('album_name')
    task_id = request.args.get('task_id')
    pages = int(request.args.get('pages', 3))
    
    if not artist_url:
        return "Missing URL", 400

    log_action("download", album_url or artist_url)
    
    def generate():
        try:
            for message in download_artist_pipeline(artist_url, pages, album_url, album_name, task_id):
                yield message
        except Exception as e:
            yield f"data: Ошибка сервера: {str(e)}\n\n"
            
    return Response(generate(), mimetype='text/event-stream')

if __name__ == '__main__':
    port = int(os.getenv("PORT", "5000"))
    print(f"[INFO] Starting Music Downloader Web App on port {port}...", flush=True)
    init_db()
    redis_state = check_redis_status()
    if redis_state == "connected":
        print("[OK] Redis connected", flush=True)
    else:
        print("[WARN] Redis unavailable, using in-memory fallback", flush=True)
    app.run(host='0.0.0.0', port=port)
