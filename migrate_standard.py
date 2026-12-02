"""Add canonical Bench Atlas v1 tables to an existing SQLite snapshot."""
import argparse
import json
import sqlite3
from pathlib import Path

from build import SCHEMA


def migrate(path: Path) -> int:
    db = sqlite3.connect(path)
    try:
        db.executescript(SCHEMA[SCHEMA.index('CREATE TABLE IF NOT EXISTS benchmark_questions'):])
        questions = db.execute('SELECT dataset, qid, title, prompt, reference, solution, assets, category FROM questions').fetchall()
        for dataset, qid, title, prompt, reference, solution, assets, category in questions:
            payload = {'schema_version': 'bench-atlas.question.v1', 'dataset_id': dataset, 'question_id': qid,
                       'title': title, 'category': category,
                       'raw_data': {'prompt': prompt, 'reference_answer': reference, 'reference_solution': solution,
                                    'assets': json.loads(assets)}}
            db.execute('INSERT OR REPLACE INTO benchmark_questions VALUES(?,?,?)',
                       (dataset, qid, json.dumps(payload, ensure_ascii=False)))
        answers = db.execute('SELECT dataset, qid, model, answer, reasoning, verdict, score, basis, version FROM answers').fetchall()
        for dataset, qid, model, answer, reasoning, verdict, score, basis, version in answers:
            question = db.execute('SELECT prompt, reference, solution, assets FROM questions WHERE dataset=? AND qid=?', (dataset, qid)).fetchone()
            payload = {'schema_version': 'bench-atlas.eval.v1', 'idempotency_key': f'legacy:{dataset}:{qid}:{model}:{version}',
                       'question': {'dataset_id': dataset, 'question_id': qid, 'raw_data': {
                           'prompt': question[0], 'reference_answer': question[1], 'reference_solution': question[2], 'assets': json.loads(question[3])}},
                       'model': {'model_id': model}, 'request': {'prompt': question[0]},
                       'response': {'content': answer, 'reasoning': reasoning},
                       'judgment': {'verdict': verdict, 'score': score, 'basis': basis},
                       'run': {'version': version, 'source': 'legacy-migration'}}
            db.execute('INSERT OR REPLACE INTO benchmark_evaluations VALUES(?,?,?,?)',
                       (dataset, qid, model, json.dumps(payload, ensure_ascii=False)))
        db.commit()
        return len(questions) + len(answers)
    finally:
        db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    args = parser.parse_args()
    print(f'Migrated {migrate(args.database)} records')
