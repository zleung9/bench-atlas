import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import threading

from server import Handler, ThreadingHTTPServer
from standard_api import init_db


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


class StandardApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / 'uploads.sqlite'
        init_db(str(self.db_path)).close()
        server = ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
        server.db_uri = 'file:empty?mode=memory&cache=shared'
        # The GET endpoint only needs the writable store for this test.
        server.write_db_path = str(self.db_path)
        server.upload_token = 'test-token'
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{server.server_port}/api/v1'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.tmp.cleanup()

    def payload(self, key='stable-key'):
        return {
            'schema_version': 'bench-atlas.eval.v1',
            'idempotency_key': key,
            'question': {'dataset_id': 'demo', 'question_id': 'q1', 'raw_data': {'prompt': '2+2?'}},
            'model': {'model_id': 'model-a', 'provider': 'demo'},
            'request': {'messages': [{'role': 'user', 'content': '2+2?'}]},
            'response': {'content': '4', 'reasoning': '算术'},
            'judgment': {'verdict': 'correct', 'score': 1, 'evaluator': {'model_id': 'judge-a', 'method': 'rule'}},
        }

    def post(self, data, token='test-token'):
        request = Request(self.base + '/evaluations', data=json.dumps(data).encode(), method='POST', headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token})
        with urlopen(request, timeout=5) as response:
            return response.status, json.load(response)

    def test_upload_is_idempotent_and_queryable(self):
        status, first = self.post(self.payload())
        self.assertEqual(status, 201)
        status, second = self.post(self.payload())
        self.assertEqual(status, 200)
        self.assertEqual(first['submission_id'], second['submission_id'])
        with urlopen(self.base + '/evaluations?dataset=demo&question=q1', timeout=5) as response:
            result = json.load(response)
        self.assertEqual(result['pagination']['total'], 1)
        self.assertEqual(result['items'][0]['response']['content'], '4')

    def test_invalid_token_rejected(self):
        with self.assertRaises(HTTPError) as context:
            self.post(self.payload('another-key'), token='wrong')
        self.assertEqual(context.exception.code, 401)


if __name__ == '__main__':
    unittest.main()
