from datetime import datetime, timedelta, timezone

import pytest
from redis.exceptions import RedisError

from app.db.models import CodeAgentTaskDispatchOutbox
from app.services.codeagent_dispatch_outbox import stage_task_dispatch, flush_task_dispatch_outbox
from test_codeagent_durable_execution import durable_task

pytestmark = pytest.mark.usefixtures("bound_test_runtime")


def queued_intent(db, task):
    task.status = "queued"
    task.execution_claim_id = None
    db.flush()
    record = stage_task_dispatch(db, task, "test_dispatch")
    db.commit()
    return record.id


def test_dispatch_retries_redis_failure_and_does_not_publish_again_after_ack(durable_task):
    db, task, request = durable_task
    record_id = queued_intent(db, task)
    now = datetime.now(timezone.utc)
    def unavailable(*args, **kwargs):
        raise RedisError("private provider error")
    assert flush_task_dispatch_outbox(db, publisher=unavailable, now=now) == 0
    record = db.get(CodeAgentTaskDispatchOutbox, record_id)
    assert record.status == "pending"
    assert record.last_error == "redis_delivery_failed"
    delivered = []
    publish = lambda task_id, **kwargs: delivered.append(task_id)
    assert flush_task_dispatch_outbox(db, publisher=publish, now=now + timedelta(seconds=5)) == 1
    assert flush_task_dispatch_outbox(db, publisher=publish, now=now + timedelta(seconds=10)) == 0
    assert delivered == [task.id]


def test_dispatch_crash_after_redis_acceptance_is_reclaimable(durable_task):
    db, task, request = durable_task
    record_id = queued_intent(db, task)
    now = datetime.now(timezone.utc)
    delivered = []
    def crash_after_acceptance(task_id, **kwargs):
        delivered.append(task_id)
        raise SystemExit("process died before database acknowledgement")
    with pytest.raises(SystemExit):
        flush_task_dispatch_outbox(db, publisher=crash_after_acceptance, now=now)
    assert db.get(CodeAgentTaskDispatchOutbox, record_id).status == "publishing"
    assert flush_task_dispatch_outbox(db, publisher=lambda task_id, **kwargs: delivered.append(task_id),
                                     now=now + timedelta(seconds=61)) == 1
    assert delivered == [task.id, task.id]
    assert db.get(CodeAgentTaskDispatchOutbox, record_id).status == "published"


def test_dispatch_discards_superseded_task_generation(durable_task):
    db, task, request = durable_task
    record_id = queued_intent(db, task)
    task.state_version += 1
    db.commit()
    delivered = []
    assert flush_task_dispatch_outbox(db, publisher=lambda *args, **kwargs: delivered.append(args)) == 0
    assert delivered == []
    assert db.get(CodeAgentTaskDispatchOutbox, record_id).status == "canceled"
