import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as dispatch, kanban_revision_owner as resume

WORKER = "kull-worker"


@pytest.fixture
def held(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


@pytest.mark.parametrize('state', ['running', 'review', 'review-empty-url'])
@pytest.mark.parametrize('repo_only', [False, True])
def test_only_one_revision_owns_the_same_pr_across_roots(held, state, repo_only):
    conn = held
    contract = resume.REPO if repo_only else resume.pr_url({'pr': 5058})
    first = kb.create_task(conn, title='owner', assignee=WORKER,
                           idempotency_key='revision:5058:t_000000ab:12', completion_contract=contract)
    second = kb.create_task(conn, title='duplicate', assignee=WORKER,
                            idempotency_key='revision:5058:t_000000cd:13',
                            completion_contract=contract)
    unrelated = kb.create_task(conn, title='other repo', assignee=WORKER,
                               idempotency_key='revision:5058:t_000000ab:14', completion_contract='KulltivateAI/KulltivateApp')
    builder = kb.claim_task(conn, first)
    assert builder is not None
    if state.startswith('review'):
        metadata = {'published_pr': ''} if state == 'review-empty-url' else None
        assert kb.request_review(conn, first, expected_run_id=builder.current_run_id,
                                 reviewer='kull-verify', metadata=metadata)
    with kbc.connect_closing() as other:
        assert kb.claim_task(other, second) is None
        assert kb.claim_task(other, unrelated) is not None


@pytest.mark.parametrize('case', ['bound', 'dependency', 'wrong-pr', 'no-run', 'review-reclaim', 'spawn-failure',
                                  'repo-conflict-owner-first', 'repo-conflict-sibling-first', 'repo-conflict-reviewer'])
def test_real_review_return_reserves_pr_for_same_card(held, case):
    conn = held
    url = resume.pr_url({'pr': 5058})
    contract = resume.REPO if case.startswith('repo-conflict') else url
    owner = kb.create_task(conn, title='owner', assignee=WORKER,
                           idempotency_key='revision:5058:t_000000ab:12', completion_contract=contract)
    alternate = kb.create_task(conn, title='duplicate', assignee=WORKER,
                               idempotency_key='revision:5058:t_000000cd:13', completion_contract=contract)
    fresh = kb.create_task(conn, title='fresh', assignee=WORKER, priority=2)
    urgent = kb.create_task(conn, title='urgent', assignee=WORKER, priority=3)
    with kb.write_txn(conn):
        conn.execute('UPDATE tasks SET created_at=1 WHERE id=?', (fresh,))
        conn.execute('UPDATE tasks SET priority=2, created_at=2 WHERE id=?', (owner,))
    if case == 'no-run':
        assert kb.request_review(conn, owner, reviewer='kull-verify')
        assert kb.claim_task(conn, alternate) is not None
        return
    builder = kb.claim_task(conn, owner)
    assert builder is not None
    handoff = resume.pr_url({'pr': 5059}) if case == 'wrong-pr' or case.startswith('repo-conflict') else url
    assert kb.request_review(conn, owner, expected_run_id=builder.current_run_id, reviewer='kull-verify',
                             metadata={'published_pr': handoff})
    reviewer = kb.claim_review_task(conn, owner)
    assert reviewer is not None
    if case == 'repo-conflict-reviewer':
        assert kb.claim_task(conn, alternate) is not None
        return
    if case == 'review-reclaim':
        with kbc.connect_closing() as peer:
            with kb.write_txn(peer):
                peer.execute('UPDATE tasks SET claim_expires=? WHERE id=?', (int(time.time())-1, owner))
            kb.release_stale_claims(peer, failure_limit=10)
            waiting = kb.get_task(peer, owner)
            assert waiting is not None and waiting.status == 'review'
            assert kb.claim_task(peer, alternate) is None
            replacement = kb.claim_review_task(peer, owner)
            assert replacement is not None and replacement.current_run_id != reviewer.current_run_id
            reviewer = replacement
    if case == 'dependency':
        kb.link_tasks(conn, alternate, owner, expected_child_run_id=reviewer.current_run_id)
    assert kb.request_changes(conn, owner, expected_run_id=reviewer.current_run_id,
                              reason='fixture correction') == (True, WORKER)
    with kbc.connect_closing() as other:
        if case == 'spawn-failure':
            assert kb.claim_task(other, owner) is not None
            assert not dispatch._record_task_failure(
                other, owner, 'fixture launch failure', outcome='spawn_failed',
                release_claim=True, end_run=True, failure_limit=10,
            )
        if case not in ('bound', 'review-reclaim', 'spawn-failure'):
            if case == 'repo-conflict-sibling-first':
                assert kb.claim_task(other, alternate) is not None
                assert kb.claim_task(other, owner) is None
                return
            if case in ('wrong-pr', 'repo-conflict-owner-first'):
                assert kb.claim_task(other, owner) is not None
                assert kb.claim_task(other, alternate) is None
                return
            assert kb.claim_task(other, alternate) is not None
            return
        task = kb.get_task(other, owner)
        assert task is not None and task.status == 'ready'
        ready = [row['id'] for row in dispatch._lane_rows(other, 'ready')]
        assert ready.index(urgent) < ready.index(owner) < ready.index(fresh)
        assert kb.claim_task(other, alternate) is None
        assert kb.claim_task(other, owner) is not None


def test_other_repo_legacy_return_does_not_conflict(held):
    conn = held
    owner = kb.create_task(conn, title='owner', assignee=WORKER,
                           idempotency_key='revision:5058:t_000000ab:12',
                           completion_contract=resume.pr_url({'pr': 5058}))
    legacy = kb.create_task(conn, title='legacy', assignee=WORKER,
                            idempotency_key='revision:5058:t_000000cd:13')
    started = kb.claim_task(conn, legacy)
    assert started is not None
    assert kb.request_review(conn, legacy, expected_run_id=started.current_run_id,
                             reviewer='kull-verify', metadata={
                                 'published_pr': 'https://github.com/KulltivateAI/KulltivateApp/pull/5058',
                             })
    review = kb.claim_review_task(conn, legacy)
    assert review is not None
    assert kb.request_changes(conn, legacy, expected_run_id=review.current_run_id,
                              reason='fixture correction') == (True, WORKER)
    assert kb.claim_task(conn, owner) is not None
    assert kb.claim_task(conn, legacy) is not None


@pytest.mark.parametrize('mode', ['operator-summary', 'operator-summary-active', 'reopen', 'reopen-launch-failure'])
def test_only_claimed_handoff_reserves_pr_on_review_reopen(held, mode):
    url = resume.pr_url({'pr': 5058})
    owner = kb.create_task(held, title='owner', assignee=WORKER,
                           idempotency_key='revision:5058:t_000000ab:12', completion_contract=url)
    sibling = kb.create_task(held, title='sibling', assignee=WORKER,
                             idempotency_key='revision:5058:t_000000cd:13', completion_contract=url)
    if mode.startswith('operator-summary'):
        assert kb.request_review(held, owner, reviewer='kull-verify', summary='manual handoff')
        if mode.endswith('-active'):
            assert kb.claim_review_task(held, owner) is not None
        assert kb.claim_task(held, sibling) is not None
        return
    builder = kb.claim_task(held, owner)
    assert builder is not None
    assert kb.request_review(held, owner, expected_run_id=builder.current_run_id,
                             reviewer='kull-verify', metadata={'published_pr': url})
    assert kb.reopen_review_task(held, owner)
    if mode == 'reopen-launch-failure':
        assert kb.claim_task(held, owner) is not None
        assert not dispatch._record_task_failure(
            held, owner, 'failed launch', outcome='spawn_failed',
            release_claim=True, end_run=True, failure_limit=10,
        )
    with kbc.connect_closing() as other:
        assert kb.claim_task(other, sibling) is None
        assert kb.claim_task(other, owner) is not None


def test_oversized_pr_token_does_not_abort_claim(held):
    task = kb.create_task(held, title='legacy', assignee=WORKER,
                          idempotency_key=f"revision:{'9' * 4301}:t_000000ab:12",
                          completion_contract=resume.REPO)
    assert kb.claim_task(held, task) is not None
