"""Independent, restartable breath queue. Never modify the transcript database."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

MODEL_URL = 'https://huggingface.co/pbTechLab/respiro-en-onnx/resolve/c6901b7500c78b8274a140d59a0ecbecc205959b/respiro-en.onnx'
SHA = '3ccc55d4130b2465f8a7975178a30317d45babb7de5e7b3533fae1810c9b7138'


def intervals(scores, threshold):
    start = last = None
    for i, value in enumerate(scores):
        if value >= threshold:
            if start is None:
                start = i
            last = i
        elif start is not None and i - last > 4:
            if last - start >= 6:
                yield start, last + 1
            start = None
    if start is not None and last - start >= 6:
        yield start, last + 1


class Breaths:
    def __init__(self, core):
        self.core = core
        self.wake = threading.Event()
        self.closed = False
        self.child = None
        self.phase = ''
        self.current = None
        self.failure = ''
        self.thread = None

    @contextmanager
    def db(self):
        con = sqlite3.connect(self.core.DATA_PATH.with_name('breaths.sqlite3'), timeout=10)
        try:
            with con:
                con.execute('CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY, state TEXT, scores BLOB, stars TEXT DEFAULT "[]", error TEXT)')
                con.execute('CREATE TABLE IF NOT EXISTS settings(auto INTEGER)')
                yield con
        finally:
            con.close()

    def automatic(self):
        with self.db() as db:
            return db.execute('SELECT coalesce((SELECT auto FROM settings),1)').fetchone()[0] == 1

    def enqueue(self, ids, retry=False, redo=False):
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO items(id,state) VALUES (?, 'queued')", [(i,) for i in ids])
            if redo:
                db.executemany("UPDATE items SET state='queued' WHERE id=? AND state='done'", [(i,) for i in ids])
            if retry:
                db.executemany("UPDATE items SET state='queued', error=NULL WHERE id=? AND state='error'", [(i,) for i in ids])
        if retry:
            self.failure = ''
        self.wake.set()

    def uploaded(self, aid):
        try:
            if self.automatic():
                self.enqueue([aid])
        except Exception as exc:
            self.core.audit('breath_queue_error', audio_id=aid, error=str(exc))

    def rows(self, audios, include=True):
        query = ("SELECT state,scores,stars,error FROM items WHERE id=?" if include else
                 "SELECT state,NULL,NULL,error FROM items WHERE id=?")
        with self.db() as db:
            return {a['id']: db.execute(query, (a['id'],)).fetchone() for a in audios}

    def pack(self, audios):
        rows = self.rows(audios)
        for a in audios:
            row = rows[a['id']]
            if row and row[1]:
                a['breath_v1'] = [row[1].hex(), json.loads(row[2])]

    def unpack(self, audios):
        with self.db() as db:
            for a in audios:
                item = a.pop('breath_v1', None)
                if not isinstance(item, list) or len(item) != 2:
                    continue
                raw, stars = item
                if not isinstance(raw, str) or not isinstance(stars, list):
                    continue
                try:
                    scores = bytes.fromhex(raw)
                except ValueError:
                    continue
                if scores and all(type(n) is int and 0 <= n < len(scores) for n in stars):
                    db.execute("INSERT OR REPLACE INTO items(id,state,scores,stars) VALUES (?,'done',?,?)",
                               (a['id'], scores, json.dumps(stars)))

    def start(self):
        self.closed = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        self.wake.set()

    def stop_child(self):
        child = self.child
        if child and child.poll() is None:
            child.kill()
            child.wait(timeout=4)

    def close(self):
        self.closed = True
        self.wake.set()
        self.stop_child()
        if self.thread:
            self.thread.join(timeout=2)

    def prepare(self):
        if self.child and self.child.poll() is None:
            return
        root = self.core.DATA_PATH.parent / 'breath_models'
        root.mkdir(exist_ok=True)
        path = root / 'respiro-en.onnx'
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != SHA:
            self.phase = '모델 다운로드 중 (약 12 MB)'
            with urllib.request.urlopen(MODEL_URL, timeout=45) as request:
                blob = request.read(13000000)
            if hashlib.sha256(blob).hexdigest() != SHA:
                raise ValueError('Respiro 모델 무결성 확인 실패')
            tmp = path.with_suffix('.part')
            tmp.write_bytes(blob)
            tmp.replace(path)
        if self.closed:
            return
        self.phase = '모델 준비 중'
        with (root / 'worker.log').open('ab') as log:
            self.child = subprocess.Popen([sys.executable, '-u', str(Path(__file__).with_name('breath_worker.py')), str(path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True, encoding='utf-8',
                env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='2', MKL_NUM_THREADS='1'),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

    def run(self):
        while not self.closed:
            self.wake.wait()
            self.wake.clear()
            try:
                while not self.closed and not self.failure:
                    with self.db() as db:
                        job = db.execute("SELECT id FROM items WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
                    if not job:
                        break
                    self.current = job[0]
                    self.prepare()
                    if self.closed:
                        break
                    with self.db() as db:
                        if not db.execute("SELECT 1 FROM items WHERE id=? AND state='queued'", job).fetchone():
                            continue
                    a = next((x for x in self.core.load_data()['audios'] if x['id'] == self.current), None)
                    if not a:
                        with self.db() as db:
                            db.execute('DELETE FROM items WHERE id=?', job)
                        continue
                    self.phase = '분석 중 · ' + str(a.get('orig_filename') or a['path'])
                    src = self.core.UPLOAD_DIR / a['path']
                    timer = threading.Timer(max(120, float(a.get('duration') or 0) * 2), self.stop_child)
                    timer.start()
                    try:
                        self.child.stdin.write(json.dumps(str(src)) + '\n')
                        self.child.stdin.flush()
                        line = self.child.stdout.readline()
                    finally:
                        timer.cancel()
                    if not line:
                        raise RuntimeError('숨소리 분석 프로세스 종료 · breath_models/worker.log 확인')
                    result = json.loads(line)
                    error = result.get('error')
                    with self.db() as db:
                        db.execute("UPDATE items SET state=?,scores=coalesce(?,scores),error=? WHERE id=? AND state='queued'",
                                   ('error' if error else 'done', None if error else bytes.fromhex(result['scores']), error, self.current))
                    if error:
                        self.core.audit('breath_error', audio_id=self.current, error=error)
                    self.current = None
            except Exception as exc:
                self.failure = str(exc)
                self.core.audit('breath_worker_error', audio_id=self.current, error=self.failure)
                self.stop_child()
            finally:
                self.current = None
                self.phase = ''
        self.stop_child()

    def profile(self, profile_id):
        return [a for a in self.core.load_data()['audios'] if a['profile_id'] == profile_id]

    def status(self, profile_id: str, sensitivity: str = 'balanced', include: bool = True):
        audios = self.profile(profile_id)
        rows = self.rows(audios, include)
        threshold = {'strict': 128, 'balanced': 16, 'sensitive': 3}.get(sensitivity, 16)
        results = []
        errors = []
        done = pending = 0
        for a in audios:
            aid = a['id']
            row = rows[aid]
            if not row:
                continue
            state, scores, raw_stars, error = row
            if state == 'queued':
                pending += 1
            if state == 'error':
                errors.append(str(a.get('orig_filename') or aid) + ': ' + str(error))
            if state == 'done':
                done += 1
            if not include or not scores:
                continue
            stars = json.loads(raw_stars)
            for start, end in intervals(scores, threshold):
                peak = max(range(start, end), key=scores.__getitem__)
                results.append(dict(audio_id=aid, start_s=start/100, end_s=end/100,
                    score=round(sum(scores[start:end]) / (end-start) / 2.55),
                    name=a.get('orig_filename') or a['path'], peak=peak,
                    favorite=any(start <= n < end for n in stars)))
        return dict(total=len(audios), done=done, pending=pending, failed=len(errors),
                    phase=self.phase if self.current in rows else '', error=(self.failure if pending else '') or next(iter(errors),''),
                    blocked=bool(pending and self.failure), results=results)

    def control(self, profile_id: str, action: str):
        ids = [a['id'] for a in self.profile(profile_id)]
        if action in ('start', 'redo'):
            self.enqueue(ids, retry=True, redo=action == 'redo')
        elif action == 'stop':
            with self.db() as db:
                current = self.current if self.phase.startswith('분석 중') else None
                waiting = [(aid,) for aid in ids if aid != current]
                db.executemany("UPDATE items SET state='done' WHERE id=? AND state='queued' AND scores IS NOT NULL", waiting)
                db.executemany("DELETE FROM items WHERE id=? AND state='queued'", waiting)
        else:
            raise HTTPException(400, '잘못된 명령')
        return {'ok': True}

    def star(self, audio_id: str, start: int, end: int, favorite: bool):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT scores, stars FROM items WHERE id=? AND scores IS NOT NULL", (audio_id,)).fetchone()
            if not row or not 0 <= start < end <= len(row[0]):
                raise HTTPException(404, '분석 구간을 찾지 못했습니다.')
            stars = [n for n in json.loads(row[1]) if not start <= n < end]
            if favorite:
                stars.append(max(range(start, end), key=row[0].__getitem__))
            db.execute('UPDATE items SET stars=? WHERE id=?', (json.dumps(stars), audio_id))
        return {'ok': True}

    def settings(self, auto: bool):
        with self.db() as db:
            db.execute('DELETE FROM settings')
            db.execute('INSERT INTO settings VALUES (?)', (int(auto),))
        return {'auto': auto}


def install(core):
    manager = Breaths(core)
    core.BREATHS = manager
    app = core.app
    app.on_event('startup')(manager.start)
    app.on_event('shutdown')(manager.close)
    app.get('/api/breaths')(manager.status)
    app.post('/api/breaths/control')(manager.control)
    app.post('/api/breaths/star')(manager.star)
    app.get('/api/breaths/settings')(manager.automatic)
    app.post('/api/breaths/settings')(manager.settings)
