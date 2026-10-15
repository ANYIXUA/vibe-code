"""Deterministic loop admission from persisted tool evidence, never model claims."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class LoopPolicy:
    hard_turns: int
    soft_turns: int
    extension: int
    no_progress_turns: int

    def __post_init__(self):
        if any(type(value) is not int or not 1 <= value <= 50 for value in asdict(self).values()):
            raise ValueError('Invalid loop policy')

    def tightened_with(self, other: 'LoopPolicy') -> 'LoopPolicy':
        return LoopPolicy(**{key: min(value, asdict(other)[key]) for key, value in asdict(self).items()})


_COLLECTIONS = {'hits', 'results', 'matches', 'symbols', 'lines', 'research_evidence',
                'items', 'rows', 'records', 'nodes', 'edges', 'tickets', 'logs', 'entries'}
_METADATA = {'summary', 'query', 'pattern', 'score', 'relevance_score', 'timestamp',
             'request_id', 'tool_call_id', 'model_tool_call_id', 'duration_ms', 'latency_ms',
             'status', 'hit_count', 'match_count', 'line_start', 'line_end',
             'result_truncated', 'original_bytes', 'pagination_ref', 'item_count', 'returned_count'}


def _content(value):
    if isinstance(value, dict):
        return {key: _content(item) for key, item in value.items() if key not in _METADATA}
    if isinstance(value, list):
        return [_content(item) for item in value]
    return value


def evidence_fingerprints(observation: dict) -> set[str]:
    if observation.get('status') != 'succeeded':
        return set()
    result = observation.get('result') or {}
    if not isinstance(result, dict):
        return set()
    fragments = []
    collections = _COLLECTIONS.intersection(result)
    if collections:
        for key in sorted(collections):
            values = result[key]
            if isinstance(values, list):
                for item in values:
                    item = _content(item)
                    if item:
                        # Line numbers alone are not globally unique evidence.
                        fragments.append([result.get('file_path') or result.get('path'), item]
                                         if key == 'lines' else item)
    elif 'graph' in result and isinstance(result['graph'], dict):
        return evidence_fingerprints({'status': 'succeeded', 'result': result['graph']})
    elif 'data' in result and isinstance(result['data'], dict):
        return evidence_fingerprints({'status': 'succeeded', 'result': result['data']})
    else:
        content = _content(result)
        if any(value not in (None, '', [], {}) for value in content.values()):
            fragments.append(content)
    return {hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            for item in fragments}


def assess_turn(policy: LoopPolicy, turn: int, observations: list, decisions: list) -> dict:
    """Recompute progress on recovery; query/summary changes do not buy turns."""
    seen, stalled, last_progress_turn = set(), 0, 0
    legacy_tool_turns = [item.get('turn') for item in decisions if item.get('action') == 'call_tool']
    for index, observation in enumerate(observations):
        if observation.get('status') in {'waiting_confirmation', 'manual_review', 'in_progress'}:
            continue
        evidence = evidence_fingerprints(observation)
        latest_progress = bool(evidence - seen)
        stalled = 0 if latest_progress else stalled + 1
        if latest_progress:
            observed_turn = observation.get('turn')
            if observed_turn is None and index < len(legacy_tool_turns):
                observed_turn = legacy_tool_turns[index]
            if type(observed_turn) is int and 1 <= observed_turn < turn:
                last_progress_turn = max(last_progress_turn, observed_turn)
        seen.update(evidence)
    limit = min(policy.soft_turns, policy.hard_turns)
    for decision in decisions:
        saved_limit = decision.get('turn_limit')
        if type(saved_limit) is int:
            limit = min(policy.hard_turns, max(limit, saved_limit))
    reason = None
    if turn >= policy.hard_turns:
        reason = 'max_turns'
    elif stalled >= policy.no_progress_turns:
        reason = 'no_progress'
    elif turn >= limit:
        if last_progress_turn >= turn - policy.extension and last_progress_turn > 0:
            limit = min(policy.hard_turns, max(turn + 1, limit + policy.extension))
        else:
            reason = 'soft_turn_limit'
    return {'turn_limit': limit, 'hard_turns': policy.hard_turns,
            'no_progress_count': stalled, 'evidence_count': len(seen),
            'last_progress_turn': last_progress_turn,
            'finalization_reason': reason}
