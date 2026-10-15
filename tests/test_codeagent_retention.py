from datetime import timedelta
import importlib.util

from app.db.models import CodeAgentTaskDispatchOutbox
from app.services.persistence import utc_now
from test_state_transition_retry import _make_test_db, _make_task


def test_retention_only_selects_old_delivered_records_of_terminal_tasks():
    spec = importlib.util.find_spec('app.services.codeagent_retention')
    assert spec is not None, 'safe retention entry point is missing'
    from app.services.codeagent_retention import prune_dispatch_history
    db = _make_test_db()
    old = utc_now() - timedelta(days=60)
    ids = {}
    for name, task_status, delivery_status in [('safe', 'completed', 'published'),
            ('pending', 'failed', 'pending'), ('active', 'running', 'published'),
            ('publishing', 'failed', 'publishing')]:
        task = _make_task(db, status=task_status)
        record = CodeAgentTaskDispatchOutbox(task_id=task.id, tenant_id=task.tenant_id,
            task_state_version=0, reason='test', status=delivery_status, available_at=old,
            published_at=old, created_at=old, updated_at=old)
        db.add(record)
        db.commit()
        ids[name] = record.id
    cutoff = utc_now() - timedelta(days=30)
    assert prune_dispatch_history(db, before=cutoff, apply=False) == 1
    assert db.query(CodeAgentTaskDispatchOutbox).count() == 4
    assert prune_dispatch_history(db, before=cutoff, apply=True) == 1
    assert db.get(CodeAgentTaskDispatchOutbox, ids['safe']) is None
    assert db.query(CodeAgentTaskDispatchOutbox).count() == 3
