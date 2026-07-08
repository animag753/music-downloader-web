from flask import Flask, request, jsonify, Response, render_template, send_from_directory
from scraper import search_artist_api, download_artist_pipeline, get_artist_albums
import os

app = Flask(__name__)

if not os.path.exists("static"):
    os.makedirs("static")
    
if not os.path.exists("templates"):
    os.makedirs("templates")

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/search')
def search():
    query = request.args.get('q', '')
    if not query:
        return jsonify([])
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
    try:
        results = get_artist_albums(artist_url)
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/cancel')
def cancel():
    task_id = request.args.get('task_id', '')
    if task_id:
        from scraper import cancel_flags
        cancel_flags[task_id] = True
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
    
    def generate():
        try:
            for message in download_artist_pipeline(artist_url, pages, album_url, album_name, task_id):
                yield message
        except Exception as e:
            yield f"data: Ошибка сервера: {str(e)}\n\n"
            
    return Response(generate(), mimetype='text/event-stream')

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
