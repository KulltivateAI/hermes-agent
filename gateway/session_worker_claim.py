"""Current dispatcher claim for trusted in-process worker operations."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from persistence.core.errors import AuthorityRefusal


@dataclass(frozen=True)
class WorkerClaim:
    board: str
    task_id: str
    run_id: int
    profile: str
    session_id: str
    db_path: Path = field(repr=False)
    claim_lock: str = field(repr=False)


@dataclass(frozen=True)
class _Binding:
    claim: WorkerClaim
    file_id: tuple[int, int]
    pid: int
    fingerprint: str
    retired: threading.Event
    finish_lock: threading.Lock


_current: ContextVar[_Binding | None] = ContextVar('adopted_worker_claim', default=None)


@contextmanager
def _adopted_turn(frame):
    """Enter only after worker.adopt and bind_worker_context have succeeded."""
    from hermes_cli.kanban_db_dispatch import _process_fingerprint

    binding = None
    policy = frame['policy']
    if policy.get('source') == 'kanban' and policy.get('kanban_json'):
        try:
            context = json.loads(policy['kanban_json'])
            db = Path(context['db']).resolve(strict=True)
            info = db.stat()
            pid = os.getpid()
            fingerprint = _process_fingerprint(pid)
            if fingerprint:
                claim = WorkerClaim(context['board'], context['task_id'], context['run_id'],
                                    context['profile'], frame['scope']['session_id'], db, context['claim_lock'])
                binding = _Binding(claim, (info.st_dev, info.st_ino), pid, fingerprint, threading.Event(), threading.Lock())
        except (KeyError, TypeError, OSError, ValueError):
            # This optional operation must not prevent the worker's ordinary turn.
            binding = None
    token = _current.set(binding)
    try:
        yield
    finally:
        if binding:
            with binding.finish_lock:
                binding.retired.set()
        _current.reset(token)


def _verify(conn, binding):
    from agent.delegation_context import is_dispatcher_owned_worker_context

    if (binding.retired.is_set() or binding.pid != os.getpid()
            or not is_dispatcher_owned_worker_context()):
        raise AuthorityRefusal('stale_kanban_claim')
    info = binding.claim.db_path.stat()
    c = binding.claim
    if (info.st_dev, info.st_ino) != binding.file_id:
        raise AuthorityRefusal('stale_kanban_claim')
    now = int(time.time())
    current = conn.execute(
        "SELECT 1 FROM tasks t JOIN task_runs r ON r.id=t.current_run_id AND r.task_id=t.id "
        "WHERE t.id=? AND r.id=? AND t.status='running' AND r.status='running' "
        "AND r.ended_at IS NULL AND t.assignee=? AND r.profile=t.assignee "
        "AND t.claim_lock=? AND r.claim_lock=t.claim_lock "
        "AND typeof(t.claim_expires)='integer' AND typeof(r.claim_expires)='integer' "
        "AND t.claim_expires>=? AND r.claim_expires>=?",
        (c.task_id, c.run_id, c.profile, c.claim_lock, now, now),
    ).fetchone()
    if not current:
        raise AuthorityRefusal('stale_kanban_claim')
    def marker(kind):
        row = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND run_id=? AND kind=? ORDER BY id DESC LIMIT 1",
            (c.task_id, c.run_id, kind),
        ).fetchone()
        payload = json.loads(row[0]) if row else {}
        if not isinstance(payload, dict):
            raise AuthorityRefusal('invalid_kanban_claim')
        return payload
    admitted, bound = marker('owner_admitted'), marker('worker_bound')
    request_id = 'kanban:' + json.dumps([c.board, c.task_id, c.run_id], separators=(',', ':'))
    if (admitted.get('session_id') != c.session_id or admitted.get('request_id') != request_id
            or (bound.get('pid'), bound.get('claim_lock'), bound.get('started_at')) !=
            (binding.pid, binding.claim.claim_lock, binding.fingerprint)):
        raise AuthorityRefusal('stale_kanban_claim')


@contextmanager
def current_worker_claim_transaction():
    """Validate and use this turn's claim in one short board transaction.

    Trusted handlers check their own operation-specific authority. No shell carrier or
    caller-selected identity enters this API. The handler must not commit, roll back,
    or retain the connection. Finish remote work outside the board lock.
    """
    from agent.delegation_context import is_dispatcher_owned_worker_context
    from hermes_cli.kanban_db_connect import write_txn

    binding = _current.get()
    if binding is None or not is_dispatcher_owned_worker_context() or binding.retired.is_set() or binding.pid != os.getpid():
        raise AuthorityRefusal('permission_denied')
    try:
        connection = sqlite3.connect(binding.claim.db_path.as_uri() + '?mode=rw', uri=True)
    except (OSError, sqlite3.Error) as exc:
        raise AuthorityRefusal('invalid_kanban_claim') from exc

    def validate(conn):
        try:
            _verify(conn, binding)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise AuthorityRefusal('invalid_kanban_claim') from exc

    with closing(connection) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        with ExitStack() as finish, write_txn(conn):
            validate(conn)
            yield binding.claim, conn
            # Release the lock only after write_txn commits or rolls back. A retired
            # turn can finish without waiting for a handler still preparing its write.
            finish.enter_context(binding.finish_lock)
            validate(conn)
