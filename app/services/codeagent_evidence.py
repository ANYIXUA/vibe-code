"""按工具声明的证据投影契约。未知工具不从任意字段猜测进展。"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass
from types import MappingProxyType
from collections.abc import Mapping

from prometheus_client import Counter


logger = logging.getLogger(__name__)
EVIDENCE_EXTRACTIONS = Counter(
    'codeagent_evidence_extractions_total',
    'Evidence extraction outcomes; unknown tools share one bounded label.',
    ['tool_name', 'reason'],
)
MAX_EVIDENCE_DEPTH = 32
MAX_EVIDENCE_NODES = 20_000
MAX_EVIDENCE_BYTES = 1_048_576


def _result_layers(observation):
    result = observation.get("result")
    if isinstance(result, Mapping):
        yield result
        if isinstance(result.get("data"), Mapping):
            yield result["data"]


def operation_target(tool: str, arguments: Mapping[str, object]) -> str:
    key = {"apply_patch": "file_path", "git_diff": "file_path", "run_test": "test_target"}.get(tool)
    target = arguments.get(key) if key else None
    return target if isinstance(target, str) else ""


def workspace_path(path: str) -> str:
    return path.replace("\\", "/").removeprefix("/mnt/user-data/").removeprefix("./")


def changed_paths(observation: Mapping[str, object]) -> set[str] | None:
    if observation.get("tool_name") not in ("git_diff", "apply_patch"):
        return None
    for layer in _result_layers(observation):
        if isinstance(layer.get("changed_files"), list):
            return {workspace_path(p) for p in layer["changed_files"] if isinstance(p, str)}
    if isinstance(observation.get("operation_paths"), list):
        return set(observation["operation_paths"])
    target = observation.get("operation_target")
    return {workspace_path(target)} if isinstance(target, str) and target else None


def command_exited_with_error(observation: Mapping[str, object]) -> bool:
    if (observation.get("tool_name") not in ("run_test", "run_build")
            or observation.get("status") not in ("failed", "success", "succeeded")
            or observation.get("permission_action") == "deny" or observation.get("trust") == "blocked"):
        return False
    if any(layer.get("timed_out") or layer.get("status") == "blocked" or layer.get("error_code") in
           ("sandbox_timeout", "sandbox_execution_disabled", "sandbox_output_limit", "sandbox_transport_failed")
           for layer in _result_layers(observation)):
        return False
    return any(type(layer.get(key)) is int and layer[key] != 0
               for layer in _result_layers(observation) for key in ("returncode", "exit_code"))


def operation_succeeded(observation: Mapping[str, object]) -> bool:
    """Honor governance and real command results, including pre-exit-code checkpoints."""
    if (observation.get("status") not in ("success", "succeeded")
            or observation.get("permission_action") == "deny" or observation.get("trust") == "blocked"):
        return False
    if observation.get("operation_succeeded") is False:
        return False
    if observation.get("tool_name") not in ("apply_patch", "git_diff", "run_test", "run_build"):
        return True
    for layer in _result_layers(observation):
        if layer.get("status") in ("failed", "blocked", "error") or layer.get("timed_out") is True:
            return False
        for key in ("returncode", "exit_code"):
            if key in layer and (type(layer[key]) is not int or layer[key] != 0):
                return False
    return True


@dataclass(frozen=True)
class EvidenceSelector:
    """path 为精确路径；many 要求数组；fields=None 保留完整业务值。

    required 要求字段存在且非空；context 将行、SQL 行等绑定到所属文件或列。
    不递归删除任何同名业务字段。不同选择器都会执行，不解包丢弃兄弟分支。
    """

    path: tuple[str, ...]
    many: bool = True
    fields: tuple[str, ...] | None = None
    required: tuple[str, ...] = ()
    context: tuple[tuple[str, ...], ...] = ()
    field_types: tuple[tuple[str, str], ...] = ()
    context_types: tuple[str, ...] = ()
    skip_empty_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvidenceContract:
    version: str
    selectors: tuple[EvidenceSelector, ...]


def _retrieval(path: tuple[str, ...] = ('hits',)) -> EvidenceContract:
    return EvidenceContract('retrieval-v1', (EvidenceSelector(
        path, fields=('path', 'content', 'symbol', 'line_start', 'line_end'), required=('path', 'content'),
        field_types=(('path', 'string'), ('content', 'string'), ('symbol', 'nullable_string'),
                     ('line_start', 'integer'), ('line_end', 'integer')),
    ),))


_LOG_FIELDS = ('timestamp', 'trace_id', 'service', 'level', 'api_path', 'status_code', 'message')
_LINE = EvidenceContract('source-lines-v1', (EvidenceSelector(
    ('lines',), fields=('line_number', 'text'), required=('line_number', 'text'), context=(('file_path',),),
    field_types=(('line_number', 'integer'), ('text', 'string')), context_types=('string',),
    skip_empty_fields=('text',),
),))
_COMMAND = EvidenceContract('command-v1', (EvidenceSelector(
    (), many=False, fields=('returncode', 'stdout', 'stderr'), required=('returncode',),
    field_types=(('returncode', 'integer'), ('stdout', 'string'), ('stderr', 'string')),
),))

# 这是逐工具的输出契约注册表，不按返回键名自动选择行为。
# 新增/改名工具必须显式绑定契约；也可在 MCPToolDefinition 上绑定自己的契约。
EVIDENCE_CONTRACTS: Mapping[str, EvidenceContract] = MappingProxyType({
    'search_code': _retrieval(),
    'knowledge_search': _retrieval(),
    'coding_standard_search': _retrieval(),
    'table_schema_search': _retrieval(),
    'search_knowledge_base': _retrieval(),
    'api_doc_search': _retrieval(('data', 'hits')),
    'deepresearch_retrieval': EvidenceContract('research-v1', (EvidenceSelector(
        ('research_evidence',), fields=('claim', 'citation', 'source_type'), required=('claim', 'citation'),
        field_types=(('claim', 'string'), ('citation', 'string'), ('source_type', 'string')),
    ),)),
    'code_symbol_search': EvidenceContract('symbols-v1', (EvidenceSelector(
        ('symbols',), fields=('name', 'qualified_name', 'path', 'kind', 'line_start', 'line_end', 'signature'), required=('path', 'name'),
        field_types=(('name', 'string'), ('qualified_name', 'string'), ('path', 'string'), ('kind', 'string'),
                     ('line_start', 'integer'), ('line_end', 'integer'), ('signature', 'string')),
    ),)),
    'call_graph_query': EvidenceContract('graph-v1', (
        EvidenceSelector(('graph', 'nodes'), fields=('id', 'label', 'path'), required=('id',),
                         field_types=(('id', 'string'), ('label', 'string'), ('path', 'string'))),
        EvidenceSelector(('graph', 'edges'), fields=('source', 'target'), required=('source', 'target'),
                         field_types=(('source', 'string'), ('target', 'string'))),
    )),
    'web_search_engine': EvidenceContract('web-v1', (EvidenceSelector(
        ('results',), fields=('url', 'title', 'snippet'), required=('url',),
        field_types=(('url', 'string'), ('title', 'string'), ('snippet', 'string')),
    ),)),
    'grep_search_pattern': EvidenceContract('grep-v1', (EvidenceSelector(
        ('matches',), fields=('file_path', 'line_number', 'text'), required=('file_path', 'line_number', 'text'),
        field_types=(('file_path', 'string'), ('line_number', 'integer'), ('text', 'string')),
    ),)),
    'view_source_code': _LINE,
    'list_repository_files': EvidenceContract('repository-directory-v1', (EvidenceSelector(
        ('entries',), fields=('name', 'path', 'type'), required=('name', 'path', 'type'),
        context=(('repository_id',), ('resolved_commit',)),
        context_types=('string', 'string'),
    ),)),
    'read_file': _LINE,
    'log_query': EvidenceContract('logs-v1', (EvidenceSelector(
        ('data', 'logs'), fields=_LOG_FIELDS, required=('message',),
        field_types=tuple((key, 'integer' if key == 'status_code' else 'string') for key in _LOG_FIELDS),
    ),)),
    'fetch_latest_logs': EvidenceContract('logs-v1', (EvidenceSelector(
        ('logs',), fields=_LOG_FIELDS, required=('message',),
        field_types=tuple((key, 'integer' if key == 'status_code' else 'string') for key in _LOG_FIELDS),
    ),)),
    'ticket_query': EvidenceContract('tickets-v1', (EvidenceSelector(
        ('data', 'tickets'), fields=('ticket_id', 'title', 'root_cause', 'resolution'), required=('ticket_id',),
        field_types=tuple((key, 'string') for key in ('ticket_id', 'title', 'root_cause', 'resolution')),
    ),)),
    'readonly_sql_query': EvidenceContract('sql-v1', (EvidenceSelector(
        ('data', 'rows'), context=(('data', 'columns'),),
        context_types=('string_array',),
    ),)),
    'error_code_query': EvidenceContract('error-code-v1', (EvidenceSelector(
        ('data',), many=False, fields=('error_code', 'meaning', 'suggestions'), required=('error_code', 'meaning'),
        field_types=(('error_code', 'string'), ('meaning', 'string'), ('suggestions', 'string_array')),
    ),)),
    'apply_patch': EvidenceContract('patch-v1', (EvidenceSelector(
        (), many=False, fields=('changed_files', 'before_sha256', 'after_sha256'),
        required=('changed_files', 'before_sha256', 'after_sha256'),
        field_types=(('changed_files', 'string_array'), ('before_sha256', 'string'), ('after_sha256', 'string')),
    ),)),
    'git_diff': _COMMAND,
    'run_test': _COMMAND,
    'run_build': _COMMAND,
    # 回读已有证据不增加任务的新事实。
    'get_tool_result': EvidenceContract('tool-result-read-v1', ()),
})


def _validate_json(value: object, depth: int = 0, budget: list[int] | None = None) -> None:
    """在序列化前限制深度、节点数和 UTF-8 字节数，拒绝循环及非法 JSON 值。"""
    if budget is None:
        budget = [MAX_EVIDENCE_NODES, MAX_EVIDENCE_BYTES]
    budget[0] -= 1
    if depth > MAX_EVIDENCE_DEPTH or budget[0] < 0:
        raise ValueError('evidence limit')
    if isinstance(value, str):
        if len(value) > budget[1]:
            raise ValueError('evidence size')
        budget[1] -= len(value.encode('utf-8'))
    elif value is None or type(value) in (bool, int):
        if type(value) is int and value.bit_length() > 4096:
            raise ValueError('integer limit')
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError('nonfinite')
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError('non-string key')
            _validate_json(key, depth + 1, budget)
            _validate_json(item, depth + 1, budget)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1, budget)
    else:
        raise ValueError('non-json')
    if budget[1] < 0:
        raise ValueError('evidence size')


_MISSING = object()


def _at(value: object, path: tuple[str, ...]) -> object:
    for key in path:
        if not isinstance(value, dict):
            return _MISSING
        value = value.get(key, _MISSING)
    return value


def _nonempty(value: object) -> bool:
    return value is not _MISSING and value not in (None, '', [], {})


def _matches_type(value: object, kind: str) -> bool:
    if kind == 'string':
        return isinstance(value, str)
    if kind == 'nullable_string':
        return value is None or isinstance(value, str)
    if kind == 'integer':
        return type(value) is int
    if kind == 'string_array':
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    raise ValueError('invalid declared field type')


def record_evidence_outcome(tool_name: str, reason: str) -> None:
    """指标标签只接受内置工具名；日志不记录结果正文或任意外部名称。"""
    label = tool_name if tool_name in EVIDENCE_CONTRACTS else '__unknown__'
    EVIDENCE_EXTRACTIONS.labels(label, reason).inc()
    level = logging.WARNING if reason in {'unknown_contract', 'invalid_shape', 'invalid_payload', 'missing_turn'} else logging.DEBUG
    logger.log(level, 'Evidence assessment: %s', reason, extra={'tool_name': label, 'evidence_reason': reason})


def extract_fingerprints(observation: Mapping[str, object], contract: EvidenceContract | None) -> set[str]:
    tool_name = str(observation.get('tool_name') or '')
    if observation.get('status') != 'succeeded':
        record_evidence_outcome(tool_name, 'not_succeeded')
        return set()
    if contract is None:
        record_evidence_outcome(tool_name, 'unknown_contract')
        return set()
    result = observation.get('result')
    if not isinstance(result, dict):
        record_evidence_outcome(tool_name, 'invalid_shape')
        return set()
    # A completed empty lookup cannot become evidence, even with contradictory hits.
    if result.get("status") == "not_found":
        record_evidence_outcome(tool_name, 'empty')
        return set()
    try:
        _validate_json(result)
        fingerprints: set[str] = set()
        matched = False
        for selector in contract.selectors:
            selected = _at(result, selector.path)
            if selected is _MISSING:
                raise TypeError('missing declared path')
            matched = True
            if selector.many and not isinstance(selected, list):
                raise TypeError('collection must be list')
            context = [_at(result, path) for path in selector.context]
            if any(value is _MISSING for value in context):
                raise TypeError('missing context')
            if any(not _matches_type(value, kind) for value, kind in zip(context, selector.context_types)):
                raise TypeError('invalid context type')
            if selected and any(not _nonempty(value) for value in context):
                raise TypeError('empty context')
            for item in selected if selector.many else [selected]:
                if not isinstance(item, dict):
                    raise TypeError('record must be object')
                if selector.fields is not None:
                    if any(key in item and not _matches_type(item[key], kind) for key, kind in selector.field_types):
                        raise TypeError('invalid field type')
                    if any(key not in item for key in selector.required):
                        raise TypeError('missing evidence field')
                    # 空白源码行是正常结果，只跳过该行，不丢弃相邻的有效证据。
                    if any(key in item and item[key] == '' for key in selector.skip_empty_fields):
                        continue
                    if any(not _nonempty(item.get(key, _MISSING)) for key in selector.required):
                        raise TypeError('missing evidence field')
                    item = {key: item[key] for key in selector.fields if key in item}
                if not _nonempty(item):
                    continue
                identity = [contract.version, selector.path, context, item]
                if result.get('repository_id'):
                    identity.append([result.get(key) for key in
                        ('repository_id', 'resolved_commit', 'content_sha256')])
                encoded = json.dumps(identity,
                                     sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
                if len(encoded) > MAX_EVIDENCE_BYTES:
                    raise ValueError('encoded limit')
                fingerprints.add(hashlib.sha256(encoded).hexdigest())
        reason = 'evidence' if fingerprints else ('empty' if matched else 'invalid_shape')
        record_evidence_outcome(tool_name, reason)
        return fingerprints
    except TypeError:
        record_evidence_outcome(tool_name, 'invalid_shape')
    except (ValueError, RecursionError, UnicodeError):
        record_evidence_outcome(tool_name, 'invalid_payload')
    return set()
