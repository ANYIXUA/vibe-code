"""Bounded maintenance for delivered transport records; execution facts are retained."""
from datetime import datetime, timezone

from app.db.models import CodeAgentTask, CodeAgentTaskDispatchOutbox
from app.services.persistence import TASK_TERMINAL_STATUSES


def _validate(before, limit):
    if before.tzinfo is None or before > datetime.now(timezone.utc):
        raise ValueError('before must be a timezone-aware past cutoff')
    if not 1 <= limit <= 1000:
        raise ValueError('limit must be between 1 and 1000')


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


def prune_acknowledged_stream(client, stream, *, before, apply=False, limit=1000):
    """Atomically inspect every group and preserve pending/undelivered messages.

    Never apply to a DLQ: it has no acknowledgement contract. No group means no
    safe deletion. A boundary entry is retained even if already acknowledged.
    """
    _validate(before, limit)
    cutoff = f'{int(before.timestamp() * 1000)}-0'
    return int(client.eval(_PRUNE_STREAM, 1, stream, cutoff, 'apply' if apply else 'dry-run', limit))
