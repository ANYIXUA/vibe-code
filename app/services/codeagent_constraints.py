"""以经授权任务的用户原文建立可重放的约束账本。"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re


def new_ledger() -> dict:
    return {"schema_version": 1, "entries": [], "messages": {}, "history_unknown": False}


def inherit_ledger(ledger: dict) -> dict:
    child = deepcopy(ledger)
    _expire_turn(child)
    return child


def _expire_turn(ledger: dict) -> None:
    restore = {}
    for entry in ledger["entries"]:
        if entry["scope"] == "turn" and entry["status"] in {"active", "conflicted"}:
            entry["status"] = "expired"
        if entry["scope"] == "turn":
            restore.update(entry.pop("restore_on_expiry", {}))
    for entry in ledger["entries"]:
        if entry["constraint_id"] not in restore or entry["status"] != "superseded":
            continue
        # 例外期间用户可能已永久更正同一事项，不可再恢复更正前的限制。
        if not any(new["created_order"] > entry["created_order"] and new["scope"] != "turn"
                   and _same_issue(entry, new["predicate"], new["value"]) for new in ledger["entries"]):
            entry["status"] = restore[entry["constraint_id"]]


_QUOTED = re.compile(
    r'~~~[\s\S]*?(?:~~~|\Z)|```[\s\S]*?(?:```|\Z)|^[ \t]*>.*|'
    r'“[^”]*”|「[^」]*」|‘[^’]*’|"[^"\n]*"|(?<!\w)\'[^\'\n]*\'(?!\w)', re.M)
_ENDORSE = re.compile(r"(?<!不)(?<!不要)(?<!禁止)(?:请)?按(?:照)?(?:这段|以下|上述|这条|如下)(?:的)?(?:要求|指令)执行")
_CLAUSE = re.compile(
    r"[。！？；;!?\n]|\.(?=\s|$)|[，,](?!\s*(?:除非|但|除了|例外|否则|仅当|[^，,。；;\n]*除外))"
    r"|(?:并且?|且|同时)(?=\s*(?:尽量|优先|最好|只|仅|不超过|必须|禁止|不要|不得|先问|用中文|用英文))")
_REVOKE = re.compile(r"^(?:请|现在|我|帮我|请你|\s)*(?:撤销|取消|解除|不再要求)")
_KEEP = re.compile(r"(?:不要|禁止|不得|不能|不可|不许)(?:撤销|取消|解除)")
_REPLACE = re.compile(r"改成|改为|更正|纠正|现在改|取代")
_HINT = re.compile(r"只|不要|不得|必须|禁止|最多|至少|仅限|不许|不能|务必|先.+再|\b(?:must|only|never)\b", re.I)
_LIMIT = re.compile(r"(?:不超过|最多|限于|上限为?|至多)\s*(\d{1,9})\s*字|(\d{1,9})\s*字(?:以)?内")
_FILE = r"(?:[-.A-Za-z_0-9/\\]+|`[^`\n]+`)"
_PATHS = re.compile(
    r"(?:(?:只|仅)(?:允许|能|可以|可)?(?:修改|改动|改|编辑|写入)(?:文件)?|"
    r"\bonly\s+(?:edit|modify|change)\s+)\s*"
    rf"({_FILE}(?:\s*(?:和|与|及|、|以及|and)\s*{_FILE})*)", re.I)
_WINDOW = re.compile(
    r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日?(?:至|到|~|～)(?:(\d{4})年)?(?:(\d{1,2})月)?(\d{1,2})日"
    r"|(\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?Z?)?)(?:至|到|~|～)(\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d)?Z?)?)")
_RULES = (
    ("prohibition", "no_network", r"(?:禁止|不要|不能|不许|不得|不允许|不可)(?:使用)?(?:联网|网络|上网|访问网络)|离线模式|(?:donotaccess|no)network"),
    ("prohibition", "no_migrations", r"(?:禁止|不要|不能|不许|不得|不允许|不可)(?:改动|修改|改|动|执行|做|碰)?(?:数据库)?迁移"),
    ("permission", "allow_migrations", r"^(?:现在|以后|今后|本轮|这轮|后续|改为|改成|我|明确|也|已经|此次|这次)*(?:可以|允许)(?:改动|修改|改|动|执行|做)(?:数据库)?迁移$"),
    ("permission", "read_only", r"只读|只(?:做)?分析|(?:禁止|不要|不得|不允许)(?:写入|修改文件|改代码)|\bread-only\b"),
    ("permission", "ask_before_write", r"先(?:问我|确认|征得.*?同意|审批)再(?:写|改|修改)|(?:写入|修改)前.*?(?:问我|确认|审批)"),
    ("output", "json_only", r"(?:只|仅)(?:能|允许)?(?:输出|返回|给出|回复)(?:合法的?|有效的?)?JSON|JSONonly"),
    ("verification", "require_test", r"(?:必须|务必|改完|修改后)(?:要|执行|运行|跑|做)*(?:单元测试|单测|测试|pytest)"),
)
_REVOKE_KEYS = {
    "max_chars": "字数|长度", "json_only": "JSON", "no_network": "联网|网络",
    "no_migrations": "迁移", "read_only": "只读", "require_test": "单测|测试",
    "language": "语言|中文|英文", "only_modify": "修改范围|路径限制|只改|只修改",
    "ask_before_write": "写入审批|写前确认", "time_window": "时间窗|日期范围",
}


def _rules(clause: str):
    compact = re.sub(r"\s+", "", clause)
    if re.search(r"尽量|优先|最好|偏好|更喜欢", clause) and not re.search(r"禁止|必须|不得", clause):
        yield "preference", "preference", clause
        return
    for paths in _PATHS.finditer(clause):
        yield "scope", "only_modify", [p.strip("`") for p in re.findall(_FILE, paths[1]) if p.lower() != "and"]
    for kind, predicate, pattern in _RULES:
        if re.search(pattern, compact, re.I):
            yield kind, predicate, True
    for match in re.finditer(r"(?:禁止|不要|不得|不允许)(?:调用|使用|执行)?(?:工具)?\s*`?([a-zA-Z][a-zA-Z0-9_]+)", clause):
        yield "prohibition", "forbid_tool", match[1]
    for match in _LIMIT.finditer(clause):
        yield "output", "max_chars", int(match[1] or match[2])
    for match in re.finditer(r"(?:只用|使用|用|只允许|只输出)(中文|英文)|(中文|英文)(?:回答|回复|输出)", compact):
        yield "output", "language", "zh" if (match[1] or match[2]) == "中文" else "en"
    window = _WINDOW.search(compact)
    if window and re.search(r"只|仅|时间窗|范围|限定", clause):
        if window[7]:
            dates = [window[7], window[8]]
        else:
            year = window[1] or window[4]
            end_year = window[4] or year
            dates = [(year + "-" if year else "") + f"{int(window[2]):02}-{int(window[3]):02}",
                     (end_year + "-" if end_year else "") + f"{int(window[5] or window[2]):02}-{int(window[6]):02}"]
        yield "data_window", "time_window", dates
    if re.search(r"先.+再", clause) and "问我" not in clause:
        yield "method", "sequence", clause
    if re.search(r"视为|按.+口径", clause):
        yield "assumption", "assumption", clause


def _segments(text):
    """保留原文偏移。只有相邻的明确采纳指令可使引文成为候选。"""
    last = 0
    for quote in _QUOTED.finditer(text):
        before = text[last:quote.start()]
        endorse = _ENDORSE.search(before)
        after = re.match(r"[\s，,。]*" + _ENDORSE.pattern, text[quote.end():])
        start, end = quote.span()
        if endorse and not before[endorse.end():].strip(" \t\n:："):
            start = last + endorse.start()
        elif after:
            end += after.end()
        yield from _clauses(text, last, start)
        if (start, end) != quote.span():
            yield start, end, quote.group().strip('“”「」‘’"\'`~> '), {
                "quote_start": quote.start(), "quote_end": quote.end()}
        last = end
    yield from _clauses(text, last, len(text))


def _clauses(text, start, end):
    for delimiter in _CLAUSE.finditer(text, start, end):
        yield from _split_revocation(text, start, delimiter.start())
        start = delimiter.end()
    yield from _split_revocation(text, start, end)


def _split_revocation(text, start, end):
    clause = text[start:end]
    if _REVOKE.match(clause):
        boundary = re.search(r"(?:[，,]\s*)?(?:但(?:是)?|不过|仍|而(?=保留))", clause)
        if boundary:
            yield start, start + boundary.start(), clause[:boundary.start()], {}
            start += boundary.end()
            clause = text[start:end]
            if re.match(r"\s*(?:仍然?|继续)?保留", clause):
                return
    yield start, end, clause, {}


def _same_issue(old, predicate, value):
    if predicate == "allow_migrations" and old["predicate"] in {"no_migrations", "only_modify"}:
        return True
    if old["predicate"] == "allow_migrations" and predicate in {"only_modify", "no_migrations"}:
        return True
    if predicate in {"forbid_tool", "unclassified", "sequence", "assumption", "preference"}:
        return old["predicate"] == predicate and old["value"] == value
    return old["predicate"] == predicate


def register_user_message(ledger: dict, *, task_id: str, message_id: str, text: str, role: str = "user") -> None:
    if (role != "user" or not isinstance(text, str)
            or not all(isinstance(key, str) and key for key in (task_id, message_id))):
        raise ValueError("invalid_constraint_source")
    digest = hashlib.sha256(text.encode()).hexdigest()
    entries = ledger["entries"]
    messages = ledger["messages"].setdefault(task_id, {})
    if message_id in messages:
        if messages[message_id] != digest:
            raise ValueError("changed_constraint_source")
        return
    messages[message_id] = digest
    for start, end, clause, quote in _segments(text):
        if not clause.strip() or text[end:end + 1] in {"？", "?"} or clause.rstrip().endswith(("吗", "么")):
            continue
        source = {"task_id": task_id, "message_id": message_id, "span_start": start,
                  "span_end": end, "source_sha256": digest, **quote}
        if _REVOKE.match(clause):
            target = _KEEP.split(clause, maxsplit=1)[0]
            for old in entries:
                pattern = _REVOKE_KEYS.get(old["predicate"])
                if old["status"] in {"active", "conflicted"} and (
                    old["constraint_id"] in target or (pattern and re.search(pattern, target, re.I))
                ):
                    old["status"] = "revoked"
                    old["revoked_by"] = source
            continue
        if _KEEP.search(clause):
            continue
        rules = list(_rules(clause))
        if not rules and _HINT.search(clause):
            rules = [("unclassified", "unclassified", clause)]
        scope = "task"
        if re.search(r"以后|今后|后续|一直|整个会话|本会话", clause):
            scope = "session"
        elif re.search(r"本轮|这轮|此次回答|这次回答", clause):
            scope = "turn"
        for index, (kind, predicate, value) in enumerate(rules):
            identity = json.dumps([task_id, message_id, start, end, index], ensure_ascii=False)
            entry = {
                "constraint_id": hashlib.sha256(identity.encode()).hexdigest()[:24],
                "kind": kind, "predicate": predicate, "value": value,
                "subject": ",".join(value) if predicate == "only_modify" else predicate,
                "scope": scope, "hardness": "soft" if kind == "preference" else "hard",
                "status": "active", "verbatim": text[start:end],
                "source": source,
                "supersedes": [], "created_order": len(entries) + 1,
            }
            for old in entries:
                if old["status"] not in {"active", "conflicted"} or not _same_issue(old, predicate, value):
                    continue
                same_message = old["source"]["message_id"] == message_id and old["source"]["task_id"] == task_id
                if (same_message and not _REPLACE.search(clause)
                        and (old["value"] != value or old["predicate"] != predicate)):
                    old["status"] = entry["status"] = "conflicted"
                else:
                    if scope == "turn" and old["scope"] != "turn":
                        entry.setdefault("restore_on_expiry", {})[old["constraint_id"]] = old["status"]
                    old["status"] = "superseded"
                    entry["supersedes"].append(old["constraint_id"])
            entries.append(entry)


def build_ledger(sources: dict[str, str]) -> dict:
    """调用方按分支顺序提供已核验的祖先和当前任务原文。"""
    ledger = new_ledger()
    for task_id, text in sources.items():
        _expire_turn(ledger)
        register_user_message(ledger, task_id=task_id, message_id=task_id, text=text)
    return ledger


def validate_ledger(ledger: dict, sources: dict[str, str]) -> None:
    if not isinstance(ledger, dict) or type(ledger.get("history_unknown")) is not bool:
        raise ValueError("invalid_constraint_ledger")
    expected = build_ledger(sources)
    expected["history_unknown"] = ledger["history_unknown"]
    # JSON 严格比较使布尔值与 0/1 有别，同时校验来源、规则值、顺序和撤销链。
    if json.dumps(ledger, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("invalid_constraint_ledger")
