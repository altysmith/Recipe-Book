"""Local recipe book. Run python server.py; data stays in user_data."""
import argparse
from datetime import date, timedelta
from contextlib import contextmanager
import base64
import io
import json
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
import tempfile
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, unquote

ROOT = Path(__file__).resolve().parent
CATEGORIES = json.loads((ROOT / 'web/categories.json').read_text())
SHELL_VERSION = 'recipe-shell-v36'

def category_tags(tags):
    lookup = {name.casefold(): name for name in CATEGORIES}
    return list(dict.fromkeys(lookup[t.strip().casefold()] for t in tags if isinstance(t, str) and t.strip().casefold() in lookup)) if isinstance(tags, list) else []

DATA = Path(os.environ.get('RECIPE_DATA_DIR', ROOT / 'user_data'))

@contextmanager
def connect():
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATA / 'recipes.sqlite3')
    db.execute('CREATE TABLE IF NOT EXISTS recipes (id TEXT PRIMARY KEY, title TEXT NOT NULL, document_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
    db.execute('CREATE TABLE IF NOT EXISTS weekly_menus (week_start TEXT PRIMARY KEY, document_json TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
    db.execute('CREATE TABLE IF NOT EXISTS grocery_items (id TEXT PRIMARY KEY, text TEXT NOT NULL, checked INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, checked_at TEXT)')
    if 'checked_at' not in {row[1] for row in db.execute('PRAGMA table_info(grocery_items)')}:
        # Existing checked items have no known check time. Give them a full day
        # from migration rather than guessing from when they were added.
        with db:
            db.execute('BEGIN IMMEDIATE')
            if 'checked_at' not in {row[1] for row in db.execute('PRAGMA table_info(grocery_items)')}:
                db.execute('ALTER TABLE grocery_items ADD COLUMN checked_at TEXT')
                db.execute('UPDATE grocery_items SET checked_at=CURRENT_TIMESTAMP WHERE checked=1')
    try:
        with db:
            yield db
    finally:
        db.close()

def prune_expired_groceries(db):
    db.execute("DELETE FROM grocery_items WHERE checked=1 AND checked_at <= datetime('now', '-24 hours')")

MENU_EXTRAS = ('snacks', 'lunches', 'sweet_treats')

def empty_menu(week):
    return {'week_start': week.isoformat(), 'days': [''] * 7, **dict.fromkeys(MENU_EXTRAS, '')}

def stored_menu(db, week):
    row = db.execute('SELECT document_json FROM weekly_menus WHERE week_start=?', (week.isoformat(),)).fetchone()
    return json.loads(row[0]) if row else empty_menu(week)

def load_weekly_menu(db, week):
    # Keep existing Saturday records intact so older open pages and rollback
    # still work. Sunday views join meals by their actual calendar dates.
    if week.weekday() == 5:
        return stored_menu(db, week)
    previous = stored_menu(db, week - timedelta(days=1))
    following = stored_menu(db, week + timedelta(days=6))
    return {'week_start': week.isoformat(), 'days': previous['days'][1:] + following['days'][:1],
            **{field: previous[field] for field in MENU_EXTRAS}}

def write_stored_menu(db, menu):
    db.execute('INSERT INTO weekly_menus(week_start,document_json) VALUES(?,?) ON CONFLICT(week_start) DO UPDATE SET document_json=excluded.document_json,updated_at=CURRENT_TIMESTAMP',
               (menu['week_start'], json.dumps(menu, ensure_ascii=False)))

def save_weekly_menu(db, menu, changed_days=None, changed_extras=None):
    week = date.fromisoformat(menu['week_start'])
    if changed_days is not None:
        merged = load_weekly_menu(db, week)
        for day in changed_days:
            merged['days'][day] = menu['days'][day]
        merged.update({field: menu[field] for field in (MENU_EXTRAS if changed_extras is None else changed_extras)})
        menu = merged
    if week.weekday() == 5:
        write_stored_menu(db, menu)
    else:
        previous = stored_menu(db, week - timedelta(days=1))
        following = stored_menu(db, week + timedelta(days=6))
        previous['days'][1:] = menu['days'][:6]
        previous.update({field: menu[field] for field in MENU_EXTRAS})
        following['days'][0] = menu['days'][6]
        write_stored_menu(db, previous)
        if menu['days'][6] or db.execute('SELECT 1 FROM weekly_menus WHERE week_start=?', (following['week_start'],)).fetchone():
            write_stored_menu(db, following)
    return menu

def prune_groceries_periodically():
    while True:
        try:
            with connect() as db:
                prune_expired_groceries(db)
        except sqlite3.Error as error:
            print(f'Grocery cleanup failed: {error}', flush=True)
        time.sleep(60)

def draft(text):
    result = {'title': '', 'ingredients': [], 'instructions': [], 'tags': [], 'notes': '', 'import': {'status': 'awaiting_user_review', 'raw_text': text, 'issues': ['Check reading order, quantities, and completeness against the original before saving.']}}
    lines = [line.strip() for line in text.splitlines()]
    headings = {'ingredients', 'ingredient list', 'what you need'}
    first_ingredients = next((i for i, line in enumerate(lines) if line.lower().rstrip(':') in headings), None)
    if first_ingredients is not None:
        # ChatGPT often puts an introduction before the actual recipe title.
        preface = [line for line in lines[:first_ingredients] if line]
        for line in reversed(preface):
            if re.search(r'\d+\s*(?:minutes?|mins?|servings?)\b', line, re.I):
                continue
            result['title'] = line.lstrip('# ').strip('* ')[:200]
            break
        metadata = ' '.join(preface)
        minutes = re.search(r'(\d+)\s*(?:minutes?|mins?)', metadata, re.I)
        servings = re.search(r'(\d+(?:\s*[-–]\s*\d+)?)\s*servings?\b', metadata, re.I)
        if minutes:
            result['total_minutes'] = int(minutes.group(1))
        if servings:
            result['servings'] = servings.group(1).replace('–', '-').replace(' ', '')
    section = None
    current_step = None
    notes = []
    ingredient_lines = lines[first_ingredients + 1:] if first_ingredients is not None else lines
    ingredient_lines = ingredient_lines[:next((i for i, line in enumerate(ingredient_lines)
                                              if line.lower().rstrip(':') in ('instructions', 'directions', 'method', 'preparation', 'steps')),
                                             len(ingredient_lines))]
    bulleted_ingredients = any(re.match(r'^[*•●-]\s+', line) for line in ingredient_lines)
    for line in lines:
        if not line:
            continue
        heading = line.lower().rstrip(':')
        if heading in headings:
            section = 'ingredients'; continue
        if heading in ('instructions', 'directions', 'method', 'preparation', 'steps'):
            section = 'instructions'; continue
        if heading in ('notes', 'nutrition', 'nutrition facts') or heading.startswith(('a couple of suggestions', 'one important consideration')):
            section = 'notes'; current_step = None
            if heading not in ('notes', 'nutrition', 'nutrition facts'):
                notes.append(line)
            continue
        if section == 'ingredients':
            if re.match(r'^[*•●-]\s+', line):
                result['ingredients'].append({'text': re.sub(r'^[*•●-]\s+', '', line)})
            elif not bulleted_ingredients or re.match(r'^\d', line):
                result['ingredients'].append({'text': line})
            # Subheadings such as "Pork and rice" and "Optional drizzle" organize
            # the source, but are not ingredients themselves.
        elif section == 'instructions':
            match = re.match(r'^\d+[.)]\s*(.*)', line)
            if match:
                current_step = {'text': match.group(1)}
                result['instructions'].append(current_step)
            elif current_step is not None:
                current_step['text'] += (' ' if current_step['text'] else '') + line
            else:
                result['instructions'].append({'text': line})
        elif section == 'notes':
            notes.append(re.sub(r'^[*•●-]\s+', '', line))
        elif not result['title']:
            result['title'] = line[:200]
    result['notes'] = '\n'.join(notes)
    if not result['ingredients'] or not result['instructions']:
        result['import']['issues'].append('Some sections could not be recognized. Fill them from the source text; nothing has been discarded from the original.')
    return result

class Handler(BaseHTTPRequestHandler):
    def respond(self, value, status=200):
        self.send_bytes(json.dumps(value, ensure_ascii=False).encode(), 'application/json; charset=utf-8', status)

    def send_bytes(self, content, mime, status=200):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == '/api/groceries':
            with connect() as db:
                prune_expired_groceries(db)
                rows = db.execute('SELECT id,text,checked FROM grocery_items ORDER BY checked,created_at,rowid').fetchall()
            return self.respond([{'id': row[0], 'text': row[1], 'checked': bool(row[2])} for row in rows])
        menu_match = re.fullmatch(r'/api/weekly-menu/(\d{4}-\d{2}-\d{2})', path)
        if menu_match:
            try:
                week = date.fromisoformat(menu_match.group(1))
                if week.weekday() not in (5, 6): raise ValueError()
            except ValueError:
                return self.respond({'error': 'Choose a Sunday to start the week.'}, 400)
            with connect() as db:
                menu = load_weekly_menu(db, week)
            return self.respond(menu)
        match = re.fullmatch(r'/api/import-video/jobs/([A-Za-z0-9_-]{20,64})', path)
        if match:
            from video_jobs import get
            try: return self.respond(get(match.group(1), self.headers.get('X-Import-Token')))
            except ValueError as error: return self.respond({'error': str(error)}, 404)
        if path == '/health':
            return self.respond({'app': 'little-recipe-box', 'version': 1})
        if path == '/api/site-version':
            return self.respond({'shell': SHELL_VERSION})
        if path == '/api/import-video/health':
            from video_import import health
            return self.respond(health())
        if path == '/api/recipes':
            with connect() as db:
                rows = db.execute('SELECT document_json,created_at FROM recipes ORDER BY created_at DESC, rowid DESC').fetchall()
            return self.respond([dict(json.loads(r[0]), tags=category_tags(json.loads(r[0]).get('tags', [])), created_at=r[1]) for r in rows])
        if path == '/api/backup':
            # SQLite's backup API makes a consistent snapshot while the app is open.
            with tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / 'recipes.sqlite3'
                with connect() as source:
                    backup = sqlite3.connect(target)
                    try:
                        source.backup(backup)
                        if backup.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                            raise RuntimeError('Backup integrity check failed')
                        records = [json.loads(row[0]) for row in backup.execute('SELECT document_json FROM recipes')]
                        menus = [json.loads(row[0]) for row in backup.execute('SELECT document_json FROM weekly_menus ORDER BY week_start')]
                        groceries = [{'id': row[0], 'text': row[1], 'checked': bool(row[2])} for row in backup.execute('SELECT id,text,checked FROM grocery_items ORDER BY created_at,rowid')]
                    finally:
                        backup.close()
                output = io.BytesIO()
                with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
                    archive.write(target, 'recipes.sqlite3')
                    archive.writestr('recipes.json', json.dumps(records, ensure_ascii=False, indent=2))
                    archive.writestr('weekly-menus.json', json.dumps(menus, ensure_ascii=False, indent=2))
                    archive.writestr('groceries.json', json.dumps(groceries, ensure_ascii=False, indent=2))
                    for file in (DATA / 'originals').glob('*'):
                        if file.is_file(): archive.write(file, 'originals/' + file.name)
                    archive.writestr('RESTORE.txt', 'Close Recipe Book. Keep a copy of your current user_data folder. Extract recipes.sqlite3 and originals into user_data, then restart. recipes.json, weekly-menus.json, and groceries.json are portable text exports. Photos are included in recipe records. Trash, weekly menus, and the shared grocery list are retained. Browser recipe ingredient checkmarks are device-specific and are not in this backup.')
                content = output.getvalue()
            self.send_response(200)
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Disposition', 'attachment; filename="recipe-book-backup.zip"')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            return self.wfile.write(content)
        if path.startswith('/originals/'):
            base = (DATA / 'originals').resolve()
            file = (base / path.removeprefix('/originals/')).resolve()
        else:
            base = (ROOT / 'web').resolve()
            # Versioned shell paths bypass older cache-first service workers.
            aliases = {'/instagram': 'index.html', '/refresh': 'index.html', '/menu': 'index.html',
                       '/app-v36.js': 'app.js', '/offline-v36.js': 'offline.js', '/style-v36.css': 'style.css',
                       '/app-v35.js': 'app.js', '/offline-v35.js': 'offline.js', '/style-v35.css': 'style.css',
                       '/app-v34.js': 'app.js', '/offline-v34.js': 'offline.js', '/style-v34.css': 'style.css',
                       '/app-v33.js': 'app.js', '/offline-v33.js': 'offline.js', '/style-v33.css': 'style.css',
                       '/app-v31.js': 'app.js', '/offline-v31.js': 'offline.js', '/style-v31.css': 'style.css',
                       '/app-v30.js': 'app.js', '/offline-v30.js': 'offline.js', '/style-v30.css': 'style.css',
                       '/app-v29.js': 'app.js', '/offline-v29.js': 'offline.js', '/style-v29.css': 'style.css',
                       '/app-v28.js': 'app.js', '/offline-v28.js': 'offline.js', '/style-v28.css': 'style.css',
                       '/app-v27.js': 'app.js', '/offline-v27.js': 'offline.js', '/style-v27.css': 'style.css',
                       '/app-v26.js': 'app.js', '/offline-v26.js': 'offline.js', '/style-v26.css': 'style.css',
                       '/app-v25.js': 'app.js', '/offline-v25.js': 'offline.js', '/style-v25.css': 'style.css',
                       '/app-v24.js': 'app.js', '/offline-v24.js': 'offline.js', '/style-v24.css': 'style.css',
                       '/app-v23.js': 'app.js', '/offline-v23.js': 'offline.js', '/style-v23.css': 'style.css',
                       '/app-v22.js': 'app.js', '/offline-v22.js': 'offline.js', '/style-v22.css': 'style.css',
                       '/app-v12.js': 'app.js', '/offline-v12.js': 'offline.js', '/style-v12.css': 'style.css',
                       '/app-v13.js': 'app.js', '/offline-v13.js': 'offline.js', '/style-v13.css': 'style.css',
                       '/app-v14.js': 'app.js', '/offline-v14.js': 'offline.js', '/style-v14.css': 'style.css',
                       '/app-v15.js': 'app.js', '/offline-v15.js': 'offline.js', '/style-v15.css': 'style.css',
                       '/app-v16.js': 'app.js', '/offline-v16.js': 'offline.js', '/style-v16.css': 'style.css',
                       '/app-v17.js': 'app.js', '/offline-v17.js': 'offline.js', '/style-v17.css': 'style.css',
                       '/app-v18.js': 'app.js', '/offline-v18.js': 'offline.js', '/style-v18.css': 'style.css',
                       '/app-v19.js': 'app.js', '/offline-v19.js': 'offline.js', '/style-v19.css': 'style.css',
                       '/app-v20.js': 'app.js', '/offline-v20.js': 'offline.js', '/style-v20.css': 'style.css',
                       '/app-v21.js': 'app.js', '/offline-v21.js': 'offline.js', '/style-v21.css': 'style.css'}
            file = (base / aliases.get(path, 'index.html' if path == '/' else path.lstrip('/'))).resolve()
        if not file.is_relative_to(base) or not file.is_file():
            return self.respond({'error': 'Not found'}, 404)
        self.send_bytes(file.read_bytes(), mimetypes.guess_type(file)[0] or 'application/octet-stream')

    def do_POST(self):
        # Local-only app: reject browser cross-origin writes and non-JSON forms.
        allowed_origin = os.environ.get('RECIPE_PUBLIC_ORIGIN') or 'http://' + self.headers.get('Host', '')
        if self.headers.get('Origin') and self.headers['Origin'] != allowed_origin:
            return self.respond({'error': 'Origin rejected'}, 403)
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            return self.respond({'error': 'Expected JSON'}, 415)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 15_000_000:
                raise ValueError('Upload must be smaller than 10 MB.')
            body = json.loads(self.rfile.read(size))
            if self.path == '/api/groceries':
                if not isinstance(body, dict): raise ValueError('Invalid grocery item.')
                action = body.get('action')
                with connect() as db:
                    prune_expired_groceries(db)
                    if action == 'add':
                        text = body.get('text')
                        if not isinstance(text, str) or len(text) > 20_000:
                            raise ValueError('Keep the grocery draft under 20,000 characters.')
                        items = [line.strip() for line in text.splitlines() if line.strip()]
                        if not items or len(items) > 100 or any(len(item) > 200 for item in items):
                            raise ValueError('Enter 1–100 grocery items, one per line, up to 200 characters each.')
                        db.executemany('INSERT INTO grocery_items(id,text) VALUES(?,?)',
                                       [(uuid.uuid4().hex, item) for item in items])
                    elif action in ('check', 'remove'):
                        item_id = body.get('id')
                        if not isinstance(item_id, str) or not re.fullmatch(r'[0-9a-f]{32}', item_id):
                            raise ValueError('Invalid grocery item.')
                        if action == 'check':
                            if not isinstance(body.get('checked'), bool): raise ValueError('Invalid checked state.')
                            checked = int(body['checked'])
                            cursor = db.execute('UPDATE grocery_items SET checked=?, checked_at=CASE WHEN ?=1 THEN COALESCE(checked_at,CURRENT_TIMESTAMP) ELSE NULL END WHERE id=?', (checked, checked, item_id))
                        else:
                            cursor = db.execute('DELETE FROM grocery_items WHERE id=?', (item_id,))
                        if not cursor.rowcount: return self.respond({'error': 'This item is no longer on the list. Refresh to see the latest list.'}, 404)
                    elif action == 'clear_checked':
                        db.execute('DELETE FROM grocery_items WHERE checked=1')
                    elif action == 'reset':
                        db.execute('DELETE FROM grocery_items')
                    else:
                        raise ValueError('Invalid grocery action.')
                    rows = db.execute('SELECT id,text,checked FROM grocery_items ORDER BY checked,created_at,rowid').fetchall()
                return self.respond([{'id': row[0], 'text': row[1], 'checked': bool(row[2])} for row in rows])
            if self.path == '/api/import-video':
                from video_jobs import create
                return self.respond(create(body.get('url')), 202)
            match = re.fullmatch(r'/api/import-video/jobs/([A-Za-z0-9_-]{20,64})/cancel', self.path)
            if match:
                from video_jobs import cancel
                return self.respond(cancel(match.group(1), self.headers.get('X-Import-Token')))
            if self.path == '/api/import-images':
                from image_import import read_pages
                texts, images = read_pages(body.get('images'))
                result = draft('\n\n'.join(texts))
                result['source_photos'] = images
                result['import']['issues'].insert(0, 'Read from photos. Compare quantities, fractions, temperatures, and page order with the photos before saving.')
                for index, text in enumerate(texts):
                    if not text:
                        result['import']['issues'].append(f'No text could be read on page {index + 1}. Retake that page or fill in its text manually.')
                return self.respond(result)
            if self.path == '/api/import-photo':
                from url_import import import_photo
                return self.respond(import_photo(body.get('url')))
            if self.path == '/api/import-url':
                from url_import import import_url
                return self.respond(import_url(body.get('url')))
            if self.path == '/api/import':
                text = body.get('text', '')
                original = None
                if body.get('pdf'):
                    import pdfplumber
                    content = base64.b64decode(body['pdf'], validate=True)
                    if len(content) > 10_000_000 or not content.startswith(b'%PDF-'):
                        raise ValueError('Choose a PDF smaller than 10 MB.')
                    with pdfplumber.open(io.BytesIO(content)) as pdf:
                        if len(pdf.pages) > 30:
                            raise ValueError('Please import at most 30 pages at a time.')
                        text = '\n\n'.join(p.extract_text() or '' for p in pdf.pages)
                    original = f'originals/{uuid.uuid4().hex}.pdf'
                    (DATA / 'originals').mkdir(parents=True, exist_ok=True)
                    (DATA / original).write_bytes(content)
                if not isinstance(text, str) or len(text) > 500_000:
                    raise ValueError('Recipe text is too large.')
                result = draft(text)
                if original:
                    result['original_pdf'] = original
                if not text.strip():
                    result['import']['issues'].append('No readable text found. This PDF may be scanned. OCR is not available yet; type or paste the recipe while viewing the original.')
                return self.respond(result)
            if self.path == '/api/recipes':
                tags = body.get('tags', [])
                if not isinstance(tags, list) or any(t not in CATEGORIES for t in tags):
                    raise ValueError('Choose categories from the preset list.')
                body['tags'] = list(dict.fromkeys(tags))
                photo = body.get('photo')
                if photo:
                    if not isinstance(photo, str) or not photo.startswith('data:image/jpeg;base64,') or len(photo)>3_000_000:
                        raise ValueError('Choose a smaller photo.')
                    from PIL import Image
                    with Image.open(io.BytesIO(base64.b64decode(photo.split(',',1)[1], validate=True))) as img:
                        if img.format != 'JPEG' or img.width > 1600 or img.height > 1600:
                            raise ValueError('Photo must be a JPEG up to 1600 pixels.')
                        img.verify()
                title = body.get('title', '')
                if not isinstance(title, str) or not title.strip() or len(title) > 200:
                    raise ValueError('Enter a title of 1–200 characters.')
                for field in ('ingredients', 'instructions'):
                    if not isinstance(body.get(field), list) or (field == 'ingredients' and not body[field]) or any(not isinstance(x, dict) or not isinstance(x.get('text'), str) or not x['text'].strip() for x in body[field]):
                        raise ValueError('Add at least one ingredient. Directions are optional; provided lines must contain text.')
                body['title'] = title.strip()
                body['id'] = body.get('id') or uuid.uuid4().hex
                with connect() as db:
                    db.execute('INSERT INTO recipes(id,title,document_json) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, document_json=excluded.document_json, updated_at=CURRENT_TIMESTAMP', (body['id'], body['title'], json.dumps(body, ensure_ascii=False)))
                return self.respond(body)
            if self.path == '/api/weekly-menu':
                if not isinstance(body, dict): raise ValueError('Invalid menu.')
                week = date.fromisoformat(body.get('week_start', ''))
                if week.weekday() not in (5, 6): raise ValueError('Choose a Sunday to start the week.')
                days = body.get('days')
                if not isinstance(days, list) or len(days) != 7 or any(not isinstance(day, str) or len(day) > 1000 for day in days):
                    raise ValueError('Enter up to 1,000 characters per day.')
                extras = {}
                for field in ('snacks', 'lunches', 'sweet_treats'):
                    value = body.get(field, '')
                    if not isinstance(value, str) or len(value) > 2000:
                        raise ValueError('Keep each extra list under 2,000 characters.')
                    extras[field] = value.strip()
                menu = {'week_start': week.isoformat(), 'days': [day.strip() for day in days], **extras}
                changed_days = body.get('changed_days')
                changed_extras = body.get('changed_extras')
                if changed_days is not None and (not isinstance(changed_days, list) or any(type(day) is not int or day not in range(7) for day in changed_days)):
                    raise ValueError('Invalid menu draft days.')
                if changed_extras is not None and (not isinstance(changed_extras, list) or any(field not in MENU_EXTRAS for field in changed_extras)):
                    raise ValueError('Invalid menu draft extras.')
                with connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    menu = save_weekly_menu(db, menu, changed_days, changed_extras)
                return self.respond(menu)
            self.respond({'error': 'Not found'}, 404)
        except (ValueError, TypeError, KeyError) as error:
            self.respond({'error': str(error)}, 400)
        except Exception:
            self.respond({'error': 'Could not process this file or save the recipe. Try another PDF or paste its text.'}, 500)

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8771)
    args = parser.parse_args()
    with connect():
        pass
    threading.Thread(target=prune_groceries_periodically, daemon=True).start()
    print(f'Recipe Book: http://127.0.0.1:{args.port}', flush=True)
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
