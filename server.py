"""Serve the internal polymer benchmark snapshot. Python 3.9+, stdlib only."""
import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

import agent_api
import standard_api

BASE = Path(__file__).resolve().parent
PAGE_SIZE = 30
STATIC = {'/': ('index.html', 'text/html'), '/index.html': ('index.html', 'text/html'),
          '/styles.css': ('styles.css', 'text/css'), '/app.js': ('app.js', 'text/javascript'),
          '/rich.js': ('rich.js', 'text/javascript'),
          '/api-guide': ('api-guide.html', 'text/html')}
VENDOR_TYPES = {'.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
                '.woff2': 'font/woff2', '.woff': 'font/woff', '.ttf': 'font/ttf', '.txt': 'text/plain; charset=utf-8'}
# Only files shipped in the release can be served. No path from a request is opened directly.
VENDOR = {'/' + path.relative_to(BASE/'web').as_posix(): (path, VENDOR_TYPES[path.suffix])
          for path in (BASE/'web'/'vendor').rglob('*') if path.is_file() and path.suffix in VENDOR_TYPES}


def records(cursor):
    return [dict(row) for row in cursor]


def _uploaded_qids(uploads):
    result = {}
    if uploads:
        for (dataset, qid) in uploads['questions']:
            result.setdefault(dataset, set()).add(qid)
    return result


def overview(db, uploads=None):
    datasets = records(db.execute('''SELECT d.*, (SELECT count(*) FROM questions WHERE dataset=d.id) AS n
                                    FROM datasets d ORDER BY d.rowid'''))
    models = [r[0] for r in db.execute('SELECT DISTINCT model FROM scores ORDER BY model')]
    scores = records(db.execute('SELECT * FROM scores ORDER BY rowid'))
    if uploads:
        by_id = {d['id']: d for d in datasets}
        uploaded_qids = _uploaded_qids(uploads)
        for ds in uploads['datasets'].values():
            known = uploaded_qids.get(ds['id'], set())
            if ds['id'] in by_id:
                snapshot_qids = {row[0] for row in db.execute('SELECT qid FROM questions WHERE dataset=?', (ds['id'],))}
                merged = dict(by_id[ds['id']])
                merged['n'] = len(snapshot_qids | known)
                by_id[ds['id']] = merged
            else:
                datasets.append(dict(ds, n=len(known)))
        models = sorted(set(models) | uploads['models'])
        present = {(row['dataset'], row['model']) for row in scores}
        for key, row in uploads['scores'].items():
            if key not in present:
                scores.append(row)
    return dict(version=db.execute('SELECT version FROM metadata').fetchone()[0], datasets=datasets,
                models=models, scores=scores)


def _has_dataset(db, uploads, dataset):
    if db.execute('SELECT 1 FROM datasets WHERE id=?', (dataset,)).fetchone():
        return True
    return bool(uploads and dataset in uploads['datasets'])


def _has_model(db, uploads, model):
    if db.execute('SELECT 1 FROM scores WHERE model=? LIMIT 1', (model,)).fetchone():
        return True
    return bool(uploads and model in uploads['models'])


def _merged_questions(db, uploads, dataset):
    rows = records(db.execute('SELECT qid, title, category, prompt FROM questions WHERE dataset=? ORDER BY rowid', (dataset,)))
    seen = {row['qid'] for row in rows}
    for (ds, qid), question in uploads['questions'].items():
        if ds != dataset or qid in seen:
            continue
        seen.add(qid)
        rows.append({'qid': qid, 'title': question['title'], 'category': question['category'],
                     'prompt': question['prompt']})
    return rows


def questions(db, get, uploads=None):
    dataset, model = get('dataset'), get('model')
    if not _has_dataset(db, uploads, dataset):
        raise LookupError('未找到评测集')
    if model and not _has_model(db, uploads, model):
        raise LookupError('未找到模型')
    if not uploads:
        # Keep unanswered questions visible in a model's list.
        source = ''' FROM questions q LEFT JOIN answers a ON a.dataset=q.dataset AND a.qid=q.qid AND a.model=?
                      WHERE q.dataset=?'''
        args = [model, dataset]
        verdicts = [row[0] for row in db.execute('SELECT DISTINCT verdict FROM answers WHERE dataset=? AND model=? AND verdict IS NOT NULL ORDER BY verdict', (dataset,model))]
        if get('verdict'):
            source += ' AND a.verdict=?'
            args.append(get('verdict'))
        search = get('q').strip()
        if search:
            source += " AND (instr(lower(q.qid),lower(?))>0 OR instr(lower(q.title),lower(?))>0 OR instr(lower(q.prompt),lower(?))>0 OR instr(lower(q.category),lower(?))>0)"
            args.extend([search]*4)
        total = db.execute('SELECT count(*)' + source, args).fetchone()[0]
        page = max(1, min(int(get('page') or '1'), max(1, (total + PAGE_SIZE-1)//PAGE_SIZE)))
        items = records(db.execute('SELECT q.qid, q.title, q.category, a.verdict, a.score' + source + ' ORDER BY q.rowid LIMIT ? OFFSET ?', args + [PAGE_SIZE, (page-1)*PAGE_SIZE]))
        return dict(items=items, total=total, page=page, page_size=PAGE_SIZE, verdicts=verdicts)

    answers = {(row['model'], row['qid']): row for row in records(
        db.execute('SELECT model, qid, verdict, score FROM answers WHERE dataset=?', (dataset,)))}
    for (ds, qid, m), answer in uploads['answers'].items():
        if ds == dataset:
            answers[(m, qid)] = {**answer, 'qid': qid}
    verdicts = sorted({answer['verdict'] for (m, qid), answer in answers.items()
                       if m == model and answer.get('verdict')})
    rows = _merged_questions(db, uploads, dataset)
    verdict = get('verdict')
    search = get('q').strip().lower()
    items = []
    for row in rows:
        answer = answers.get((model, row['qid'])) if model else None
        if verdict and (not answer or answer.get('verdict') != verdict):
            continue
        if search:
            haystack = row['qid'] + ' ' + (row['title'] or '') + ' ' + (row['prompt'] or '') + ' ' + (row['category'] or '')
            if search not in haystack.lower():
                continue
        items.append({'qid': row['qid'], 'title': row['title'], 'category': row['category'],
                      'verdict': answer.get('verdict') if answer else None,
                      'score': answer.get('score') if answer else None})
    total = len(items)
    page = max(1, min(int(get('page') or '1'), max(1, (total + PAGE_SIZE-1)//PAGE_SIZE)))
    start = (page - 1) * PAGE_SIZE
    return dict(items=items[start:start+PAGE_SIZE], total=total, page=page,
                page_size=PAGE_SIZE, verdicts=verdicts)


def detail(db, get, uploads=None):
    ds, qid = get('dataset'), get('qid')
    row = db.execute('SELECT rowid, * FROM questions WHERE dataset=? AND qid=?', (ds,qid)).fetchone()
    if row:
        q = dict(row)
        idx = q.pop('rowid')
        q['assets'] = json.loads(q['assets'])
        prev = db.execute('SELECT qid FROM questions WHERE dataset=? AND rowid<? ORDER BY rowid DESC LIMIT 1', (ds,idx)).fetchone()
        nxt = db.execute('SELECT qid FROM questions WHERE dataset=? AND rowid>? ORDER BY rowid LIMIT 1', (ds,idx)).fetchone()
        prev, nxt = (prev[0] if prev else None), (nxt[0] if nxt else None)
        answers = records(db.execute('SELECT model, answer, reasoning, verdict, score, basis, version FROM answers WHERE dataset=? AND qid=? ORDER BY model', (ds,qid)))
    else:
        uploaded = uploads['questions'].get((ds, qid)) if uploads else None
        if not uploaded:
            raise LookupError('未找到题目')
        q = {'dataset_id': ds, 'qid': qid, 'title': uploaded['title'], 'prompt': uploaded['prompt'],
             'reference': uploaded['reference'], 'solution': uploaded['solution'],
             'assets': uploaded['assets'], 'category': uploaded['category'],
             'review_criteria': uploaded['review_criteria']}
        ordered = sorted(qid for (d, qid) in (uploads['questions'] if uploads else {}) if d == ds)
        pos = ordered.index(qid)
        prev = ordered[pos-1] if pos else None
        nxt = ordered[pos+1] if pos + 1 < len(ordered) else None
        answers = []
    if uploads:
        by_model = {answer['model']: answer for answer in answers}
        for (d, uploaded_qid, model), answer in uploads['answers'].items():
            if d == ds and uploaded_qid == qid:
                by_model[model] = dict(answer)
        answers = [by_model[model] for model in sorted(by_model)]
    return dict(question=q, answers=answers, prev=prev, next=nxt)


class Handler(BaseHTTPRequestHandler):
    server_version = 'PolymerBoard/1'
    sys_version = ''

    def respond(self, status, mime, payload, cache='no-cache'):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'self'")
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(payload)

    def json(self, status, data):
        self.respond(status, 'application/json; charset=utf-8', json.dumps(data, ensure_ascii=False, allow_nan=False).encode())

    def do_HEAD(self):
        self.do_GET()

    def reject_write(self):
        self.send_response(405)
        self.send_header('Allow', 'GET, HEAD')
        body = b'{"error":"Read-only service. Use GET or HEAD."}'
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            url = urlsplit(self.path)
            if url.path != '/api/v1/evaluations':
                return self.reject_write()
            if not self.server.write_db_path:
                self.json(503, {'error': 'Upload API is disabled on this read-only service'})
                return
            if not standard_api.authorized(self.headers, self.server.upload_token):
                self.json(401, {'error': 'Missing or invalid Bearer token'})
                return
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0 or length > standard_api.MAX_BODY:
                raise ValueError('request body must be between 1 byte and 10 MiB')
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError('request body must be UTF-8 JSON') from exc
            with standard_api.init_db(self.server.write_db_path) as db:
                data, created = standard_api.submit(db, payload, self.headers.get('X-Uploader-Id'))
            self.json(201 if created else 200, data)
        except (ValueError, OverflowError) as exc:
            self.json(400, {'error': str(exc) or 'invalid request'})
        except sqlite3.IntegrityError as exc:
            self.json(409, {'error': 'submission conflicts with an existing record'})
        except OSError:
            self.json(503, {'error': 'upload store is unavailable'})

    do_PUT = do_PATCH = do_DELETE = reject_write

    def do_GET(self):
        try:
            url = urlsplit(self.path)
            if url.path in STATIC:
                filename, mime = STATIC[url.path]
                return self.respond(200, mime + '; charset=utf-8', (BASE/'web'/filename).read_bytes())
            if url.path in VENDOR:
                path, mime = VENDOR[url.path]
                return self.respond(200, mime, path.read_bytes())
            is_v1 = url.path == '/api/v1' or url.path.startswith('/api/v1/')
            standard_list = url.path == '/api/v1/evaluations'
            standard_item = url.path.startswith('/api/v1/evaluations/') and len(url.path) > len('/api/v1/evaluations/')
            if is_v1 and url.path == '/api/v1/openapi.json':
                if url.query:
                    raise ValueError('Unexpected query parameters')
                return self.respond(200, 'application/json; charset=utf-8', (BASE/'openapi.json').read_bytes())
            if not is_v1 and url.path not in ('/api/overview', '/api/questions', '/api/detail', '/health') and not re.fullmatch(r'/media/[a-f0-9]{64}(?:\.(?:png|jpg|webp))?', url.path):
                raise LookupError('未找到页面')
            query = parse_qs(url.query, keep_blank_values=is_v1, max_num_fields=12)
            def get(k):
                return query.get(k, [''])[0]
            if standard_list or standard_item:
                if not self.server.write_db_path:
                    raise LookupError('standardized evaluation store is not configured')
                with standard_api.init_db(self.server.write_db_path) as writable:
                    if standard_item:
                        data = standard_api.get_submission(writable, url.path.rsplit('/', 1)[1])
                    else:
                        limit = int(get('limit') or '100')
                        offset = int(get('offset') or '0')
                        data = standard_api.list_submissions(writable, get('dataset'), get('question') or None, get('model') or None, limit, offset)
                return self.json(200, {'api_version': 'v1', **data})
            # Uploaded records live in a separate writable store and are merged
            # at read time, so new datasets and results appear without republishing.
            write_db = getattr(self.server, 'write_db_path', None)
            uploads = standard_api.contributions(Path(write_db)) if write_db else None
            with closing(sqlite3.connect(self.server.db_uri, uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN')
                if url.path.startswith('/media/'):
                    img = db.execute('SELECT mime,data FROM images WHERE id=?', (url.path[7:71],)).fetchone()
                    if not img:
                        raise LookupError('未找到题图')
                    return self.respond(200, img[0], img[1], 'private, max-age=31536000, immutable')
                if is_v1:
                    data = agent_api.dispatch(db, url.path, query, self.server.provenance)
                elif url.path == '/health':
                    data = {'status':'ok', 'version': db.execute('SELECT version FROM metadata').fetchone()[0]}
                elif url.path == '/api/overview':
                    data = overview(db, uploads)
                elif url.path == '/api/questions':
                    data = questions(db, get, uploads)
                else:
                    data = detail(db, get, uploads)
                self.json(200, data)
        except (BrokenPipeError, ConnectionResetError):
            return
        except LookupError as exc:
            self.json(404, {'error':str(exc)})
        except (ValueError, OverflowError) as exc:
            self.json(400, {'error':str(exc) or '无效的请求参数'})
        except (OSError, sqlite3.Error):
            self.log_error('快照或页面读取失败')
            self.json(503, {'error':'暂时无法读取已发布的快照'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=18176)
    parser.add_argument('--db', type=Path, default=BASE/'release'/'board.sqlite')
    parser.add_argument('--provenance', type=Path, help='Matching per-dataset provenance directory for a custom snapshot')
    parser.add_argument('--write-db', type=Path, help='Optional writable SQLite store for standardized evaluation uploads')
    parser.add_argument('--upload-token', default=os.environ.get('BENCH_ATLAS_UPLOAD_TOKEN'), help='Bearer token for uploads, preferably supplied through BENCH_ATLAS_UPLOAD_TOKEN')
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error('需先构建数据快照')
    server = ThreadingHTTPServer((args.bind,args.port), Handler)
    server.db_uri = args.db.resolve().as_uri() + '?mode=ro&immutable=1'
    directory = args.provenance
    if directory is None and args.db.resolve() == (BASE/'release'/'board.sqlite').resolve():
        directory = BASE/'data'/'provenance'
    if args.provenance is not None and not directory.is_dir():
        parser.error('--provenance must point to a directory')
    if args.write_db is not None:
        args.write_db.parent.mkdir(parents=True, exist_ok=True)
        standard_api.init_db(str(args.write_db)).close()
    if args.write_db is not None and not args.upload_token:
        parser.error('--write-db requires --upload-token or BENCH_ATLAS_UPLOAD_TOKEN')
    server.write_db_path = str(args.write_db) if args.write_db else None
    server.upload_token = args.upload_token
    server.provenance = {p.stem: json.loads(p.read_text(encoding='utf-8'))
                         for p in directory.glob('*.json')} if directory else {}
    print(f'Serving benchmark board at http://{args.bind}:{args.port}/', flush=True)
    server.serve_forever()
