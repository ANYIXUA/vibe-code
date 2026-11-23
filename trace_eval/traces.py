"""Collect existing tenant-scoped REST events and retain only diagnostic metadata."""

import ipaddress
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


CONFIG_KEYS = ("prompt", "tools", "orchestration", "model")
TASK_STATUSES = {"queued", "running", "waiting_confirmation", "completed", "failed", "cancelled", "manual_review"}
PUBLIC_ID = re.compile(r"[\w][\w./:@+-]{0,127}\Z")
CODE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}\Z")
CALL_ID = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,127}\Z")


def identifier(value, field):
    if not isinstance(value, str) or not PUBLIC_ID.fullmatch(value):
        raise ValueError(f"{field} 应使用 1–128 位标识符")
    return value


def positive_int(value, field):
    if type(value) is not int or value < 1:
        raise ValueError(f"{field} 必须为正整数")
    return value


def codes(source, names):
    result = {}
    for name in names:
        value = source.get(name)
        pattern = CALL_ID if name == "tool_call_id" else CODE
        if isinstance(value, str) and pattern.fullmatch(value):
            result[name] = value
    return result


def mapping(value):
    return value if isinstance(value, dict) else {}


def verification_fields(source):
    check = mapping(source)
    result = codes(check, ("semantic_status",))
    reasons = check.get("reason_codes")
    if isinstance(reasons, list):
        result["reason_codes"] = [code for code in reasons if isinstance(code, str) and CODE.fullmatch(code)]
    return result


def project_event(raw, task_id):
    if not isinstance(raw, dict) or raw.get("task_id", task_id) != task_id:
        raise ValueError("事件与 task_id 不匹配")
    sequence = positive_int(raw.get("sequence"), "事件序号")
    event = identifier(raw.get("event"), "event")
    payload = raw.get("payload", raw)
    if not isinstance(payload, dict):
        raise ValueError(f"事件 #{sequence} 的 payload 格式无效")
    clean = codes(payload, ("tool", "tool_call_id", "action", "permission_action", "stop_reason",
                            "protocol_error_code", "status"))
    for key in ("attempt", "turn"):
        if type(payload.get(key)) is int and payload[key] >= 0:
            clean[key] = payload[key]
    if isinstance(payload.get("partial_result"), bool):
        clean["partial_result"] = payload["partial_result"]
    if "observation" in payload:
        obs = mapping(payload["observation"])
        observation = codes(obs, ("tool_name", "tool_call_id", "status", "error_code", "permission_action"))
        result = mapping(obs.get("result"))
        remote = codes(result, ("error_code",))
        nested = codes(mapping(result.get("data")), ("error_code",))
        if nested:
            remote["data"] = nested
        if remote:
            observation["result"] = remote
        clean["observation"] = observation
    if "verification" in payload:
        clean["verification"] = verification_fields(payload["verification"])
    if "result" in payload:
        result = mapping(payload["result"])
        summary = codes(result, ("status", "stop_reason"))
        if "verification" in result:
            summary["verification"] = verification_fields(result["verification"])
        if isinstance(result.get("partial_result"), bool):
            summary["partial_result"] = result["partial_result"]
        clean["result"] = summary
    model_error = mapping(payload.get("model_error"))
    if model_error:
        model = codes(model_error, ("code",))
        for key in ("status", "http_status"):
            if type(model_error.get(key)) is int:
                model[key] = model_error[key]
        clean["model_error"] = model
    projected = {"sequence": sequence, "event": event, "payload": clean, **codes(raw, ("stage",))}
    stamp = raw.get("created_at")
    if isinstance(stamp, str) and re.fullmatch(r"[0-9TtZz.:+ -]{10,40}", stamp):
        projected["created_at"] = stamp
    return projected


def normalize(record):
    if not isinstance(record, dict) or record.get("schema_version", 1) != 1:
        raise ValueError("不支持的轨迹格式")
    task = mapping(record.get("task"))
    task_id = identifier(task.get("task_id"), "task_id")
    status = task.get("status")
    if not isinstance(status, str) or status not in TASK_STATUSES:
        raise ValueError(f"{task_id} 缺少有效任务状态")
    if not isinstance(record.get("events"), list):
        raise ValueError(f"{task_id} 缺少事件数组")
    events = {}
    for row in record["events"]:
        event = project_event(row, task_id)
        seq = event["sequence"]
        if seq in events and events[seq] != event:
            raise ValueError(f"{task_id} 事件序号 #{seq} 内容冲突")
        events[seq] = event
    config = record.get("config", {})
    if not isinstance(config, dict):
        raise ValueError("config 应为实验配置标识对象")
    source = record.get("source", "imported")
    if source not in ("synthetic", "task_api", "imported"):
        raise ValueError("source 应为 synthetic、task_api 或 imported")
    return {
        "schema_version": 1, "source": source, "case_id": identifier(record.get("case_id", task_id), "case_id"),
        "variant": identifier(record.get("variant", "current"), "variant"),
        "repeat": positive_int(record.get("repeat", 1), "repeat"),
        "config": {key: identifier(config[key], key) for key in CONFIG_KEYS if key in config},
        "task": {"task_id": task_id, "status": status, **codes(task, ("runtime_version",))},
        "events": [events[seq] for seq in sorted(events)],
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_reader(base_url, token):
    parsed = urlsplit(base_url)
    host = parsed.hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost"
    if not host or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("API 地址必须仅包含协议、主机和路径")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError("远程 API 需要 HTTPS，本机回环地址可使用 HTTP")
    if not token or "\r" in token or "\n" in token:
        raise ValueError("请通过 CODEAGENT_EVAL_TOKEN 提供当前账号的访问令牌")
    opener = build_opener(NoRedirect())

    def get(path):
        request = Request(base_url.rstrip("/") + path, headers={"Authorization": f"Bearer {token}"})
        try:
            with opener.open(request, timeout=20) as response:
                limit = 32 * 1024 * 1024
                body = response.read(limit + 1)
        except HTTPError as exc:
            raise ValueError(f"任务 API 返回 HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError):
            raise ValueError("任务 API 连接失败，请核对地址和服务状态") from None
        if len(body) > limit:
            raise ValueError("单页超过 32 MiB，请降低 --page-size")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("任务 API 应返回 JSON 对象")
        return data

    return get


def collect(task_id, get, *, page_size=50, max_events=10000, **metadata):
    identifier(task_id, "task_id")
    if not CODE.fullmatch(task_id) or task_id in {".", ".."}:
        raise ValueError("无效的任务路径标识")
    if not 1 <= page_size <= 500 or max_events < 1:
        raise ValueError("page-size 应在 1–500 之间，max-events 应为正整数")
    path = "/code-agent/tasks/" + quote(task_id, safe="")
    task = mapping(get(path).get("task"))
    if task.get("task_id") != task_id:
        raise ValueError("API 任务标识与请求不符")
    events = []
    cursor = 0
    while True:
        page = get(path + "/events?" + urlencode({"after_sequence": cursor, "limit": page_size}))
        rows = page.get("events")
        if page.get("task_id") != task_id or not isinstance(rows, list) or len(rows) > page_size:
            raise ValueError("API 事件页格式或任务标识错误")
        if len(events) + len(rows) > max_events:
            raise ValueError("轨迹超过 --max-events，未输出截断样本")
        for raw in rows:
            event = project_event(raw, task_id)
            if event["sequence"] <= cursor:
                raise ValueError("API 事件游标未向前推进")
            events.append(event)
            cursor = event["sequence"]
        if len(rows) < page_size:
            break
    end = mapping(get(path).get("task"))
    if any(task.get(key) != end.get(key) for key in ("task_id", "status", "retry_count", "updated_at")):
        raise ValueError("采集期间任务状态已变化，请重新采集")
    return normalize({**metadata, "task": task, "events": events, "source": "task_api"})
