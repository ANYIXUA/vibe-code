from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.code_agent import ReadonlySqlValidationRequest, validate_sql_tool_request
from app.db.base import Base
from app.db.models import AgentToolAuditLog, ChatSession, CodeAgentTask
from app.services.codeagent_audit_outbox import flush_audit_outbox
from app.services.codeagent_tool_audit import audit_workflow_tool_decision
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.codeagent_workflow import stream_codeagent_workflow_events


def _make_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def _make_task(db):
    session = ChatSession(owner_username="alice", title="工具审计测试")
    db.add(session)
    db.commit()
    db.refresh(session)
    task = CodeAgentTask(
        session_id=session.id,
        requested_by="alice",
        topic="select id from user_accounts",
        agent_name="sql_analyst",
        permission_tags=["public", "database:read"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def test_api_sql_validate_writes_tool_audit_log() -> None:
    db = _make_test_db()

    response = validate_sql_tool_request(
        ReadonlySqlValidationRequest(sql="select id from user_accounts", max_rows=10),
        current_user={
            "username": "alice",
            "role": "dba",
            "tenant_id": "tenant-a",
            "permission_tags": ["public", "DB_READ"],
        },
        db=db,
    )

    audit = db.query(AgentToolAuditLog).one()
    assert response["audit_id"] == audit.id
    assert audit.tool_name == "readonly_sql_query"
    assert audit.action == "validate"
    assert audit.status == "validated"
    assert audit.tenant_id == "tenant-a"
    assert audit.permission_tags == ["public", "DB_READ"]


def test_workflow_tool_decisions_can_be_persisted_as_audit_logs() -> None:
    db = _make_test_db()
    task = _make_task(db)
    gateway = ToolPolicyGateway(db=db)

    list(
        stream_codeagent_workflow_events(
            "select id username from user_accounts readonly sql evidence codeagent_tool_runtime sql_tool_policy",
            "alice",
            agent_name="sql_analyst",
            user_role="dba",
            tool_gateway=gateway,
            task_id=task.id,
            session_id=task.session_id,
            tenant_id=task.tenant_id,
            permission_tags=list(task.permission_tags),
        )
    )

    assert db.query(AgentToolAuditLog).count() == 0
    assert flush_audit_outbox(db, batch_size=100) > 0
    audits = db.query(AgentToolAuditLog).order_by(AgentToolAuditLog.created_at).all()
    assert audits
    assert any(audit.tool_name == "readonly_sql_query" for audit in audits)
    readonly_audit = next(audit for audit in audits if audit.tool_name == "readonly_sql_query")
    assert readonly_audit.action == "policy_decision"
    assert readonly_audit.status == "ask"
