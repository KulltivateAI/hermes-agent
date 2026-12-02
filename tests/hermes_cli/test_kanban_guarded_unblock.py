import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing

PR = 'https://github.com/KulltivateAI/KulltivateAI/pull/5095'


@pytest.mark.parametrize('change', [None, 'reassigned', 'scheduled', 'gave_up', 'new_hold', 'new_binding'])
def test_guarded_unblock_does_not_release_a_successor_hold(tmp_path, monkeypatch, change):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    kb.init_db()
    with connect_closing() as conn, connect_closing() as peer:
        tid = kb.create_task(conn, title='receipt wait', assignee='kull-verify', completion_contract=PR)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (tid,))
            kb._append_event(conn, tid, 'blocked', {'reason': 'receipt wait', 'resume_status': 'review'})
        block = conn.execute("SELECT max(id) FROM task_events WHERE task_id=?", (tid,)).fetchone()[0]
        with kb.write_txn(peer):
            if change == 'reassigned':
                peer.execute("UPDATE tasks SET assignee='kull-worker' WHERE id=?", (tid,))
            elif change == 'scheduled':
                peer.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (tid,))
            elif change in ('gave_up', 'new_hold'):
                kb._append_event(peer, tid, 'gave_up' if change == 'gave_up' else 'blocked', {'reason': 'operator hold'})
            elif change == 'new_binding':
                peer.execute("UPDATE tasks SET completion_contract=? WHERE id=?", (PR.replace('5095', '5096'), tid))
            else:
                kb._append_event(peer, tid, 'worker_result', {})
        before = conn.execute("SELECT count(*) FROM task_events WHERE task_id=?", (tid,)).fetchone()[0]
        result = subprocess.run([
            sys.executable, '-m', 'hermes_cli.main', 'kanban', 'unblock', tid,
            '--if-block', str(block), 'kull-verify', PR, PR, '--reason', 'exact receipt landed',
        ], capture_output=True, text=True, timeout=20, check=False)
        assert (result.returncode == 0) is (change is None), (result.stdout, result.stderr)
        assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=?", (tid,)).fetchone()[0] == before + (2 if change is None else 0)
        if change is None:
            task = kb.get_task(conn, tid)
            assert task is not None and task.status == 'review'
