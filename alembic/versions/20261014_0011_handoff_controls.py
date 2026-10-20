"""任务取消、执行租约与持久化模型计费。"""
from alembic import op
import sqlalchemy as sa

revision = '20261014_0011'
down_revision = '20261013_0010'
branch_labels = None
depends_on = None


# 添加任务取消与租约字段，并创建持久化模型调用及配额账本。
def upgrade():
    for name in ('cancel_requested_at', 'heartbeat_at', 'lease_expires_at'):
        op.add_column('codeagent_tasks', sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.create_table('codeagent_model_quota_buckets',
        sa.Column('key', sa.String(100), primary_key=True),
        sa.Column('charged_tokens', sa.Integer(), nullable=False),
        sa.Column('charged_cost', sa.Numeric(24, 12), nullable=False))
    op.create_table('codeagent_model_calls',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('invocation_id', sa.String(36), nullable=False),
        sa.Column('task_id', sa.String(36), nullable=True),
        sa.Column('turn', sa.Integer(), nullable=True),
        sa.Column('attempt', sa.Integer(), nullable=True),
        sa.Column('execution_claim_id', sa.String(64), nullable=True),
        sa.Column('provider_attempt', sa.Integer(), nullable=False),
        sa.Column('provider', sa.String(100), nullable=False),
        sa.Column('model', sa.String(255), nullable=False),
        sa.Column('interface', sa.String(32), nullable=False),
        sa.Column('status', sa.String(32), nullable=False),
        sa.Column('day_bucket', sa.String(100), nullable=False),
        sa.Column('month_bucket', sa.String(100), nullable=False),
        sa.Column('request_hash', sa.String(64), nullable=False),
        sa.Column('response_hash', sa.String(64), nullable=True),
        sa.Column('reserved_tokens', sa.Integer(), nullable=False),
        sa.Column('reserved_cost', sa.Numeric(24, 12), nullable=True),
        sa.Column('charged_tokens', sa.Integer(), nullable=False),
        sa.Column('charged_cost', sa.Numeric(24, 12), nullable=True),
        sa.Column('prompt_tokens', sa.Integer(), nullable=True),
        sa.Column('completion_tokens', sa.Integer(), nullable=True),
        sa.Column('total_tokens', sa.Integer(), nullable=True),
        sa.Column('usage_known', sa.Boolean(), nullable=False),
        sa.Column('price_snapshot', sa.JSON(), nullable=True),
        sa.Column('latency_ms', sa.Integer(), nullable=True),
        sa.Column('finish_reason', sa.String(100), nullable=True),
        sa.Column('error_code', sa.String(80), nullable=True),
        sa.Column('http_status', sa.Integer(), nullable=True),
        sa.Column('retryable', sa.Boolean(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True))
    op.create_index('ix_codeagent_model_calls_invocation_id', 'codeagent_model_calls', ['invocation_id'])
    op.create_index('ix_codeagent_model_calls_task_id', 'codeagent_model_calls', ['task_id'])


# 确认取消、租约和模型计费事实已妥善保存后，撤销相关结构。
def downgrade():
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT COUNT(*) FROM codeagent_tasks WHERE cancel_requested_at IS NOT NULL OR status='cancelled' OR lease_expires_at IS NOT NULL")):
        raise RuntimeError('Preserve cancellation and lease facts before downgrade')
    if (connection.scalar(sa.text('SELECT COUNT(*) FROM codeagent_model_calls')) or
            connection.scalar(sa.text('SELECT COUNT(*) FROM codeagent_model_quota_buckets'))):
        raise RuntimeError('Archive and migrate model accounting facts before downgrade')
    op.drop_table('codeagent_model_calls')
    op.drop_table('codeagent_model_quota_buckets')
    with op.batch_alter_table('codeagent_tasks') as batch:
        for name in ('cancel_requested_at', 'heartbeat_at', 'lease_expires_at'):
            batch.drop_column(name)
