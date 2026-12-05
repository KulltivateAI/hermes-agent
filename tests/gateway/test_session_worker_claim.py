"""Integrations can reserve an operation only inside a live, adopted worker turn."""
from contextlib import closing
from contextvars import copy_context
import json
import os

import pytest

from gateway.session_worker_claim import _adopted_turn, current_worker_claim_transaction
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def frame(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_dispatch import _process_fingerprint

    monkeypatch.setenv('HOME', str(tmp_path/'home'))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    kb.create_board('owned')
    with closing(connect(board='owned')) as conn:
        tid = kb.create_task(conn, title='Current worker', assignee='default')
        task = kb.claim_task(conn, tid)
        data = dict(board='owned', task_id=tid, run_id=task.current_run_id, profile='default',
                    db=str(kb.kanban_db_path(board='owned')), claim_lock=task.claim_lock)
        with kb.write_txn(conn):
            for kind, payload in [
                ('owner_admitted', dict(session_id='session', request_id='kanban:'+json.dumps(['owned',tid,task.current_run_id],separators=(',',':')))),
                ('worker_bound', dict(pid=os.getpid(), started_at=_process_fingerprint(os.getpid()), claim_lock=task.claim_lock)),
            ]:
                kb._append_event(conn, tid, kind, payload, run_id=task.current_run_id)
    return {'scope': {'session_id': 'session'}, 'policy': {'source':'kanban','kanban_json':json.dumps(data)}}


def assert_refused():
    with pytest.raises(AuthorityRefusal), current_worker_claim_transaction():
        pytest.fail('received worker claim')


def test_adoption_is_required_even_with_environment(frame, monkeypatch):
    data=json.loads(frame['policy']['kanban_json'])
    monkeypatch.setenv('HERMES_KANBAN_TASK', data['task_id'])
    monkeypatch.setenv('HERMES_KANBAN_DB', data['db'])
    assert_refused()


def test_scope_revoked_at_turn_end(frame):
    with _adopted_turn(frame):
        retained = copy_context()
        with current_worker_claim_transaction() as (identity, conn):
            assert identity.session_id == 'session' and conn.in_transaction
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    retained.run(assert_refused)


@pytest.mark.parametrize('change', [
    "update tasks set claim_expires='malformed'",
    "update task_runs set claim_expires='malformed'",
    "update tasks set claim_expires=1",
    "update task_runs set claim_expires=1",
    "update task_runs set profile='other'",
    "update task_runs set claim_lock='other'",
    "update tasks set status='blocked'",
    "delete from task_events where kind='owner_admitted'",
    "update task_events set payload='[' where kind='owner_admitted'",
    "update task_events set payload='[]' where kind='worker_bound'",
    "update task_events set payload=json_set(payload,'$.session_id','other') where kind='owner_admitted'",
    "update task_events set payload=json_set(payload,'$.request_id','other') where kind='owner_admitted'",
    "update task_events set payload=json_set(payload,'$.started_at','other') where kind='worker_bound'",
])
def test_revalidation_rolls_back_reservation(frame, change):
    with _adopted_turn(frame):
        with pytest.raises(AuthorityRefusal), current_worker_claim_transaction() as (identity, conn):
            conn.execute("insert into task_comments(task_id,author,body,created_at) values (?,'test','reservation',0)", (identity.task_id,))
            conn.execute(change)
        with current_worker_claim_transaction() as (_, conn):
            assert not conn.execute("select 1 from task_comments where body='reservation'").fetchone()


def test_retirement_before_commit_rolls_back(frame):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    import sqlite3
    import threading

    prepared, finish = threading.Event(), threading.Event()
    def reserve():
        with current_worker_claim_transaction() as (owner, conn):
            conn.execute("insert into task_comments(task_id,author,body,created_at) values (?,'test','reservation',0)", (owner.task_id,))
            prepared.set()
            assert finish.wait(5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with _adopted_turn(frame):
            future = pool.submit(copy_context().run, reserve)
            assert prepared.wait(5)
        finish.set()
        with pytest.raises(AuthorityRefusal):
            future.result(timeout=5)
    db = Path(json.loads(frame['policy']['kanban_json'])['db'])
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        assert not conn.execute("select 1 from task_comments where body='reservation'").fetchone()
