"""Same-board claim fence for independently reviewed PR revisions."""

import json
import re

REPO = "KulltivateAI/KulltivateAI"


def revision_claim_conflicts(conn, task_id):
    row = conn.execute(
        "SELECT idempotency_key, completion_contract, (SELECT metadata FROM task_runs "
        "WHERE task_id=t.id AND outcome='review_requested' ORDER BY id DESC LIMIT 1) AS handoff "
        "FROM tasks t WHERE id=?", (task_id,),
    ).fetchone()
    if not row or row['completion_contract'] not in (REPO, None) and not str(row['completion_contract']).startswith(f'https://github.com/{REPO}/pull/'):
        return False
    match = re.fullmatch(r'revision:([1-9][0-9]*):t_[0-9a-f]{8}:[1-9][0-9]*', row['idempotency_key'] or '')
    if not match:
        return False
    pr = match[1]
    url = pr_url({'pr': pr})
    # Runs in the same write transaction as claim_task. An admitted sibling
    # reserves this PR through the independent review handoff, even across roots.
    published = _published_pr(row['handoff'])
    if (row['completion_contract'] in (REPO, url)
            or (row['completion_contract'] is None and published == url)):
        siblings = conn.execute(
            "SELECT t.id, t.idempotency_key, t.status, t.completion_contract, t.current_run_id, "
            "r.id AS run_id, r.outcome, r.status AS run_status, "
            "ret.id AS return_id, ret.outcome AS return_outcome, "
            "rr.id AS handoff_run_id, rr.metadata AS handoff, "
            "EXISTS (SELECT 1 FROM task_events e WHERE e.task_id=t.id AND e.run_id=rr.id "
            "AND e.kind='claimed' AND CASE WHEN json_valid(e.payload) THEN "
            "COALESCE(json_extract(e.payload,'$.source_status'),'ready')='ready' ELSE 0 END) AS builder_claimed, "
            "EXISTS (SELECT 1 FROM task_events e WHERE e.task_id=t.id AND e.kind='review_reopened' "
            "AND e.id > (SELECT MAX(bound.id) FROM task_events bound WHERE bound.task_id=t.id "
            "AND bound.run_id=ret.id AND bound.kind IN ('claimed','review_requested'))) AS reopened, "
            "(SELECT e.payload FROM task_events e WHERE e.task_id=t.id AND e.run_id=r.id "
            "AND e.kind='claimed' ORDER BY e.id DESC LIMIT 1) AS latest_claim "
            "FROM tasks t LEFT JOIN task_runs r ON r.id = "
            "(SELECT MAX(id) FROM task_runs WHERE task_id=t.id) "
            "LEFT JOIN task_runs ret ON ret.id = (SELECT MAX(x.id) FROM task_runs x "
            "WHERE x.task_id=t.id AND x.outcome IS NOT 'spawn_failed') "
            "LEFT JOIN task_runs rr ON rr.id = (SELECT MAX(h.id) FROM task_runs h "
            "WHERE h.task_id=t.id AND h.outcome='review_requested') "
            "WHERE t.idempotency_key LIKE ? AND t.status IN ('running','review','ready') "
            "AND (t.completion_contract IS NULL OR t.completion_contract IN (?, ?)) "
            "AND (t.status!='ready' OR NOT EXISTS (SELECT 1 FROM task_links l "
            "JOIN tasks p ON p.id=l.parent_id WHERE l.child_id=t.id AND p.status NOT IN ('done','archived')))",
            (f'revision:{pr}:%', REPO, url),
        )
        returned = []
        for sibling in siblings:
            if not re.fullmatch(rf'revision:{pr}:t_[0-9a-f]{{8}}:[1-9][0-9]*', sibling['idempotency_key'] or ''):
                continue
            active = (sibling['status'] == 'running' and sibling['run_status'] == 'running'
                      and sibling['current_run_id'] == sibling['run_id'])
            try:
                claim = json.loads(sibling['latest_claim'] or '{}')
            except (ValueError, TypeError):
                claim = None
            review_claim = isinstance(claim, dict) and claim.get('source_status') == 'review'
            # An older handoff is not evidence about the current builder.
            if active and not review_claim and sibling['completion_contract'] in (REPO, url) and sibling['id'] != task_id:
                return True
            published = _published_pr(sibling['handoff'])
            if published not in (None, url) or (published is None and sibling['completion_contract'] not in (REPO, url)):
                continue
            retrying_review = False
            if sibling['status'] == 'review' and sibling['handoff_run_id'] is not None:
                retrying_review = (sibling['run_id'] > sibling['handoff_run_id']
                                   and review_claim
                                   and sibling['outcome'] not in (None, 'completed', 'changes_requested'))
            reviewing = (sibling['status'] == 'review' and sibling['builder_claimed']
                         and (sibling['outcome'] == 'review_requested' or retrying_review))
            # An active reviewer is not an author; require a claimed builder
            # handoff before using that review to reserve the PR.
            if (active and (not review_claim or sibling['builder_claimed'])) or reviewing:
                if sibling['id'] != task_id:
                    return True
            elif (sibling['status'] == 'ready' and sibling['builder_claimed']
                  and (sibling['return_outcome'] == 'changes_requested' or sibling['reopened'])):
                # A failed launch performed no revision work. A retry must
                # retain the preceding review-return reservation.
                returned.append((sibling['return_id'], sibling['id']))
        # If pre-existing duplicates both returned from review, pick one
        # deterministically instead of having each card block the other.
        if returned and min(returned)[1] != task_id:
            return True
    return False


def pr_url(intent):
    return f"https://github.com/{REPO}/pull/{intent['pr']}"


def _published_pr(metadata):
    try:
        facts = json.loads(metadata or '{}')
    except (ValueError, TypeError):
        return False
    if not isinstance(facts, dict):
        return False
    published = facts.get('published_pr')
    return None if published == '' else published
