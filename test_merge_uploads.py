"""Uploads must appear on the homepage without republishing the snapshot."""
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from build import SCHEMA
from server import Handler, ThreadingHTTPServer
from standard_api import init_db


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


def submission(dataset, qid, model, content, verdict, score):
    return {
        'schema_version': 'bench-atlas.eval.v1',
        'idempotency_key': f'{dataset}-{qid}-{model}',
        'question': {'dataset_id': dataset, 'question_id': qid,
                     'raw_data': {'question': f'Question {qid}', 'prompt': f'Prompt {qid}',
                                  'reference_answer': 'Answer', 'subject': 'Test'}},
        'model': {'model_id': model},
        'request': {'prompt': f'Prompt {qid}'},
        'response': {'content': content, 'reasoning': 'Reasoning'},
        'judgment': {'verdict': verdict, 'score': score, 'basis': 'Rule'},
    }


class MergeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        tmp = Path(tmp.name)
        db_path, write_path = tmp/'board.sqlite', tmp/'uploads.sqlite'
        db = sqlite3.connect(db_path)
        db.executescript(SCHEMA)
        db.execute("INSERT INTO metadata VALUES('fixture-v2')")
        db.execute("INSERT INTO datasets VALUES('example','Example','Accuracy','Existing')")
        db.execute("INSERT INTO scores VALUES('example','old-model',NULL,NULL,NULL,'batch-a')")
        db.execute('INSERT INTO questions VALUES(?,?,?,?,?,?,?,?)',
                   ('example', 'q1', 'Existing title', 'Prompt q1', 'Ref', None, '[]', 'cat'))
        db.execute('INSERT INTO answers VALUES(?,?,?,?,?,?,?,?,?)',
                   ('example', 'q1', 'old-model', 'old', None, '正确', '1', 'old basis', 'batch-a'))
        db.commit(); db.close()
        store = init_db(str(write_path))
        for payload in (
            submission('example', 'q1', 'new-model', 'new answer', '错误', 0),
            submission('fresh', 'f1', 'new-model', 'fresh answer', '正确', 1),
            submission('fresh', 'f2', 'new-model', 'fresh answer 2', '正确', 1),
        ):
            from standard_api import submit
            submit(store, payload)
        store.close()
        srv = ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
        srv.db_uri = db_path.as_uri() + '?mode=ro&immutable=1'
        srv.write_db_path = str(write_path)
        srv.upload_token = 't'
        srv.provenance = {}
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        cls.addClassCleanup(srv.server_close)
        cls.addClassCleanup(th.join)
        cls.addClassCleanup(srv.shutdown)
        cls.base = 'http://127.0.0.1:%s/api' % srv.server_port

    def get(self, path, **params):
        with urlopen(self.base + path + ('?' + urlencode(params) if params else ''), timeout=5) as response:
            return json.load(response)

    def test_overview_lists_uploaded_dataset_and_model(self):
        data = self.get('/overview')
        ids = {d['id'] for d in data['datasets']}
        self.assertEqual(ids, {'example', 'fresh'})
        fresh = next(d for d in data['datasets'] if d['id'] == 'fresh')
        self.assertEqual(fresh['n'], 2)
        self.assertIn('new-model', data['models'])
        score = next(s for s in data['scores'] if s['dataset'] == 'fresh' and s['model'] == 'new-model')
        self.assertIn('正确 2/2', score['primary'])

    def test_question_list_merges_uploads(self):
        data = self.get('/questions', dataset='fresh', model='new-model')
        self.assertEqual(data['total'], 2)
        self.assertEqual({item['verdict'] for item in data['items']}, {'正确'})
        merged = self.get('/questions', dataset='example', model='new-model')
        self.assertEqual(merged['total'], 1)
        self.assertEqual(merged['items'][0]['score'], '0')

    def test_detail_prefers_uploaded_answer(self):
        data = self.get('/detail', dataset='fresh', qid='f1')
        self.assertEqual(data['question']['reference'], 'Answer')
        self.assertEqual(data['answers'][0]['answer'], 'fresh answer')
        merged = self.get('/detail', dataset='example', qid='q1')
        self.assertEqual([a['model'] for a in merged['answers']], ['new-model', 'old-model'])


if __name__ == '__main__':
    unittest.main()
