"""有界清理已投递的传输记录，保留执行事实。"""
from datetime import datetime, timezone

from app.db.models import CodeAgentTask, CodeAgentTaskDispatchOutbox
from app.services.persistence import TASK_TERMINAL_STATUSES


# 约束清理截止时间和批次上限，拒绝未来时间、无时区时间及过大批次。
def _validate(before, limit):
    if before.tzinfo is None or before > datetime.now(timezone.utc):
        raise ValueError('before must be a timezone-aware past cutoff')
    if not 1 <= limit <= 1000:
        raise ValueError('limit must be between 1 and 1000')


# 仅清理终态任务已投递或已取消的派发记录，支持只读预览与跳锁批量删除。
def prune_dispatch_history(db, *, before, apply=False, limit=1000):
    _validate(before, limit)
    query = db.query(CodeAgentTaskDispatchOutbox).join(CodeAgentTask).filter(
        CodeAgentTask.status.in_(TASK_TERMINAL_STATUSES),
        CodeAgentTaskDispatchOutbox.status.in_({'published', 'canceled'}),
        CodeAgentTaskDispatchOutbox.updated_at < before,
    ).order_by(CodeAgentTaskDispatchOutbox.updated_at).limit(limit)
    rows = query.with_for_update(skip_locked=True, of=CodeAgentTaskDispatchOutbox).all() if apply else query.all()
    count = len(rows)
    if apply:
        for row in rows:
            db.delete(row)
        db.commit()
    else:
        db.rollback()
    return count


_PRUNE_STREAM = '''
local function less(a,b)
  local am,as = string.match(a, '(%d+)%-(%d+)')
  local bm,bs = string.match(b, '(%d+)%-(%d+)')
  if #am ~= #bm then return #am < #bm end
  if am ~= bm then return am < bm end
  if #as ~= #bs then return #as < #bs end
  return as < bs
end
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local groups = redis.call('XINFO', 'GROUPS', KEYS[1])
if #groups == 0 then return 0 end
local boundary = ARGV[1]
for _, fields in ipairs(groups) do
  local group = {}
  for i=1,#fields,2 do group[fields[i]]=fields[i+1] end
  local delivered = group['last-delivered-id']
  if less(delivered, boundary) then boundary = delivered end
  local pending = redis.call('XPENDING', KEYS[1], group['name'])
  if pending[1] > 0 and less(pending[2], boundary) then boundary = pending[2] end
end
local rows = redis.call('XRANGE', KEYS[1], '-', '(' .. boundary, 'COUNT', ARGV[3])
if ARGV[2] == 'apply' and #rows > 0 then
  local ids = {}
  for _,row in ipairs(rows) do table.insert(ids,row[1]) end
  return redis.call('XDEL', KEYS[1], unpack(ids))
end
return #rows
'''


# 原子检查全部消费者组，仅清理安全边界前已投递且无待确认引用的消息。
def prune_acknowledged_stream(client, stream, *, before, apply=False, limit=1000):
    """原子检查全部消费者组，保留待确认和未投递消息。

    不得用于 DLQ，因为死信没有确认协议；不存在消费者组时也不能安全删除。
    即使边界条目已经确认，仍保留该条目。
    """
    _validate(before, limit)
    cutoff = f'{int(before.timestamp() * 1000)}-0'
    return int(client.eval(_PRUNE_STREAM, 1, stream, cutoff, 'apply' if apply else 'dry-run', limit))
