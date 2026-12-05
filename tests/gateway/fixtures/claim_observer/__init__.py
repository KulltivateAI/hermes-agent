"""Harmless operation loaded only on a disposable fixture profile."""
import json
import os


def observe(args, **kwargs):
    from agent.delegation_context import delegated_child_context, non_dispatcher_owned_context
    from gateway.session_worker_claim import current_worker_claim_transaction
    from persistence.core.errors import AuthorityRefusal

    for lower_trust in (delegated_child_context, non_dispatcher_owned_context):
        try:
            with lower_trust(), current_worker_claim_transaction():
                raise AssertionError('unexpected claim in a lower-trust context')
        except AuthorityRefusal:
            pass
    with current_worker_claim_transaction() as (owner, conn):
        assert conn.in_transaction and owner.board == 'owned' and owner.profile == 'default'
        conn.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,?,?,0)",
                     (owner.task_id, 'observer', json.dumps({'pid': os.getpid(), 'session_id': owner.session_id})))
    return json.dumps({'observed': True})


def register(ctx):
    ctx.register_tool(name='observe_claim', toolset='claim_observer', handler=observe,
                      schema={'name': 'observe_claim', 'description': 'Observe the active fixture claim.',
                              'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}})
