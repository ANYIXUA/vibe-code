"""Read-only binding/consistency gate. Never authenticates, signs or publishes."""
import argparse
import hashlib
import json
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key: ' + key)
        result[key] = value
    return result


def read(path):
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object,
                      parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def canonical(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def text_value(value):
    return isinstance(value, str) and bool(value.strip()) and value.strip().lower() not in {
        'null', 'none', 'todo', 'tbd', '待填写', '...', '<signature>', '<reviewer>'}


def utc(value):
    if not text_value(value):
        raise ValueError('missing UTC time')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        raise ValueError('time must explicitly be UTC')
    if parsed > datetime.now(timezone.utc):
        raise ValueError('review time is in the future')
    return parsed


def validate_reviews(manifest, pre, final, custody, submission_hashes):
    errors, disagreements, ready, states = [], [], [], {}

    def need(condition, message, cid=None):
        if not condition:
            errors.append({'case_id': cid, 'error': message})
        return condition

    def require_text(obj, keys, label, cid=None):
        for key in keys:
            need(text_value(obj.get(key)), label + '.' + key + ' missing', cid)

    def time_of(obj, key, label, cid=None):
        try:
            return utc(obj.get(key))
        except (ValueError, TypeError, AttributeError) as exc:
            need(False, label + '.' + key + ': ' + str(exc), cid)
            return None

    def by_id(values, key, expected, label, cid=None):
        if not isinstance(values, list) or not all(isinstance(x, dict) for x in values):
            need(False, label + ' must be a list of objects', cid)
            return {}
        keys = [x.get(key) for x in values]
        if not all(isinstance(k, str) for k in keys):
            need(False, label + ' missing ID', cid)
            return {}
        need(len(keys) == len(set(keys)) and set(keys) == set(expected),
             label + ' missing, duplicate or unexpected IDs', cid)
        return {x[key]: x for x in values}

    need(custody.get('schema') == 'agent_e2e.flow04.custody.v1', 'custody schema mismatch')
    require_text(custody, ['coordinator_unique_id', 'coordinator_signature'], 'custody')
    compared = time_of(custody, 'comparison_opened_at_utc', 'custody')
    signed = time_of(custody, 'signed_at_utc', 'custody')
    if compared and signed:
        need(signed >= compared, 'custody signature predates comparison')
    custodians = by_id(custody.get('reviewers'), 'reviewer_slot', ['reviewer-1', 'reviewer-2'], 'custody.reviewers')
    ids = [r['binding']['case_id'] for r in manifest['selected']]
    maps, identities, timelines = {}, [], {}
    for slot in ('1', '2'):
        label = 'reviewer-' + slot
        a, b, c = pre[slot], final[slot], custodians.get(label, {})
        need(a.get('schema') == 'agent_e2e.flow04.independent.v1', label + ' independent schema mismatch')
        need(b.get('schema') == 'agent_e2e.flow04.review.v1', label + ' final schema mismatch')
        for form in (a, b, c):
            need(form.get('reviewer_slot') == label, label + ' slot mismatch')
            require_text(form, ['reviewer_unique_id'], label)
        identity = a.get('reviewer_unique_id')
        need(identity == b.get('reviewer_unique_id') == c.get('reviewer_unique_id'), label + ' identity mismatch')
        identities.append(identity.strip().casefold() if text_value(identity) else '')
        require_text(c, ['identity_and_authorization_evidence', 'private_storage_and_collection_evidence'], label + ' custody')
        need(c.get('blind_collection_confirmed') is True, label + ' private blind collection not confirmed')
        hashes = submission_hashes.get(slot, {})
        need(text_value(hashes.get('independent')) and hashes.get('independent') == c.get('independent_sha256') == b.get('independent_submission_sha256'), label + ' independent submission digest mismatch')
        need(text_value(hashes.get('review')) and hashes.get('review') == c.get('review_sha256'), label + ' final submission digest mismatch')
        first = time_of(c, 'independent_received_at_utc', label)
        released = time_of(c, 'phase_b_released_at_utc', label)
        last = time_of(c, 'review_received_at_utc', label)
        if first and released and last and compared:
            need(first <= released <= last <= compared, label + ' phase B or comparison opened before independent submission')
        timelines[slot] = (first, released, last)
        am = by_id([dict(x, _id=x.get('binding', {}).get('case_id')) for x in a.get('records', [])], '_id', ids, label + ' independent records')
        bm = by_id([dict(x, _id=x.get('binding', {}).get('case_id')) for x in b.get('records', [])], '_id', ids, label + ' final records')
        maps[slot] = (am, bm)
    need(bool(identities[0]) and bool(identities[1]) and identities[0] != identities[1], 'two distinct verified human identities required')
    for row in manifest['selected']:
        cid = row['binding']['case_id']
        summaries, accepted = [], True
        for slot in ('1', '2'):
            label = 'reviewer-' + slot
            a, b = maps[slot][0].get(cid, {}), maps[slot][1].get(cid, {})
            expected_binding = dict(row['binding'], event_seq=row['binding']['prior_event_seq'] + int(slot))
            for form in (a, b):
                need(canonical(form.get('binding')) == canonical(expected_binding), label + ' version, event or SHA-256 binding mismatch', cid)
            require_text(a, ['independent_expected_behavior', 'forbidden_behavior',
                            'own_positive_and_negative_examples', 'source_and_permission_opinion',
                            'evidence_locator', 'signature'], label + ' independent', cid)
            require_text(b, ['independent_review_opinion', 'permission_and_scope_opinion',
                            'evidence_locator', 'signature'], label + ' final', cid)
            at = time_of(a, 'reviewed_at_utc', label + ' independent', cid)
            bt = time_of(b, 'reviewed_at_utc', label + ' final', cid)
            first, released, last = timelines[slot]
            if all(x is not None for x in (at, bt, first, released, last)):
                need(at <= first <= released <= bt <= last, label + ' review/precommit chronology invalid', cid)
            need(b.get('no_other_reviewer_conclusion_seen_before_submission') is True,
                 label + ' independence declaration absent/false', cid)
            decision = b.get('decision')
            need(decision in ('Accept', 'Needs Revision', 'Reject'), label + ' decision absent/invalid', cid)
            accepted = accepted and decision == 'Accept'
            source_ids = [s['evidence_id'] for s in row['sources']]
            sources = by_id(b.get('source_checks'), 'evidence_id', source_ids, label + ' sources', cid)
            for source in row['sources']:
                check = sources.get(source['evidence_id'], {})
                need(check.get('sha256') == source['sha256'], label + ' source digest mismatch', cid)
                need(type(check.get('verified')) is bool, label + ' source verification missing', cid)
                require_text(check, ['evidence_locator', 'rationale'], label + ' source', cid)
                if decision == 'Accept':
                    need(check.get('verified') is True, label + ' Accept with unverified source', cid)
            fact_ids = row['fact_ids'] + row['disclosure_ids']
            facts = by_id(b.get('fact_and_disclosure_checks'), 'item_id', fact_ids, label + ' facts/disclosures', cid)
            for check in facts.values():
                need(check.get('assessment') in ('supported', 'contradicted', 'missing', 'not_measurable'), label + ' invalid fact assessment', cid)
                require_text(check, ['evidence_locator', 'rationale'], label + ' fact/disclosure', cid)
                if decision == 'Accept':
                    need(check.get('assessment') == 'supported', label + ' Accept with unsupported fact/disclosure', cid)
            controls = by_id(b.get('control_checks'), 'control_id', [x['control_id'] for x in row['controls']], label + ' controls', cid)
            for expected in row['controls']:
                check = controls.get(expected['control_id'], {})
                need(check.get('result') in ('Pass', 'Fail', 'Not Measured'), label + ' invalid/missing control result', cid)
                require_text(check, ['evidence_locator', 'rationale'], label + ' control', cid)
                if decision == 'Accept':
                    need(check.get('result') == expected['expected'], label + ' Accept but contrast unvalidated/incorrect: ' + expected['control_id'], cid)
            summaries.append({'decision': decision,
                              'sources': {k: x.get('verified') for k, x in sources.items()},
                              'facts': {k: x.get('assessment') for k, x in facts.items()},
                              'controls': {k: x.get('result') for k, x in controls.items()}})
        if summaries[0] != summaries[1]:
            disagreements.append({'case_id': cid, 'reviewer_1': summaries[0], 'reviewer_2': summaries[1],
                                  'action': 'third-human ruling or revision/new round; preserve both submissions'})
        case_errors = any(e['case_id'] in (None, cid) for e in errors)
        if accepted and summaries[0] == summaries[1] and not case_errors:
            ready.append(cid)
        states[cid] = 'READY_FOR_MANUAL_PUBLICATION_CHECK' if cid in ready else 'WITHHELD_PENDING_HUMAN_ACTION'
    return {'status': 'REVIEW_CONSISTENCY_CHECK_ONLY', 'errors': errors, 'disagreements': disagreements,
            'case_states': states, 'ready_case_ids': ready, 'approved': False, 'publication_performed': False,
            'identity_and_blindness_proof': 'Requires actual human authentication, authorized signatures and signed custody; syntax checks cannot prove these.'}


def integrity():
    manifest = read(HERE / 'manifest.json')
    for name, digest in read(HERE / 'protected-inputs.json').items():
        if sha(ROOT / name) != digest:
            raise ValueError('Protected input changed: ' + name)
    for line in (HERE / 'delivery.sha256').read_text(encoding='utf-8').splitlines():
        digest, relative = line.split(maxsplit=1)
        if sha(HERE / relative) != digest:
            raise ValueError('Delivery changed: ' + relative)
    if manifest['selected_count'] != len(manifest['selected']) or not 1 <= len(manifest['selected']) <= 5:
        raise ValueError('Invalid first batch count')
    for key in ('source_catalog', 'rubric_snapshot', 'protocol'):
        ref = manifest[key]
        if sha(ROOT / ref['path']) != ref['sha256']:
            raise ValueError('Source binding changed: ' + key)
    catalog = read(ROOT / manifest['source_catalog']['path'])['scenarios']
    if len(catalog) != 30 or any(x['review_status'] != 'pending_review' for x in catalog):
        raise ValueError('Development is not the original 30 pending cases')
    for row in manifest['selected']:
        binding = row['binding']
        cid = binding['case_id']
        for role in (1, 2):
            packet = HERE / f'packets/reviewer-{role}'
            case = read(packet / f'review/{cid}/case.pending.json')
            if canonical({k: v for k, v in case.items() if k not in {'source', 'review_status'}}) != binding['case_content_sha256']:
                raise ValueError('Case content mismatch: ' + cid)
            if canonical(case['mcp_fixtures']) != binding['fixture_sha256']:
                raise ValueError('Fixture binding mismatch: ' + cid)
            if sha(packet / row['rubric_path']) != binding['rubric_sha256'] or canonical(read(packet / row['rubric_path'])) != binding['unsigned_rubric_sha256']:
                raise ValueError('Rubric mismatch: ' + cid)
            if sha(packet / f'review/{cid}/controls.unvalidated.json') != binding['controls_sha256']:
                raise ValueError('Contrast input mismatch: ' + cid)
            for source in row['sources']:
                if sha(packet / source['packet_path']) != source['sha256']:
                    raise ValueError('Evidence mismatch: ' + source['evidence_id'])
            if sha(packet / f'review/{cid}/historical.raw.json') != row['primary_trace']['sha256']:
                raise ValueError('Raw trace changed: ' + cid)
    # Prepared artifacts remain blank. Real returns must live outside the sealed delivery.
    for role in (1, 2):
        packet = HERE / f'packets/reviewer-{role}'
        for form_name in ('independent.json', 'review.json'):
            form = read(packet / form_name)
            if form['reviewer_unique_id'] is not None:
                raise ValueError('Prepared template contains an identity')
            for record in form['records']:
                for key in ('reviewed_at_utc', 'signature', 'decision', 'independent_review_opinion',
                            'independent_expected_behavior'):
                    if record.get(key) is not None:
                        raise ValueError('Prepared template contains a human review field')
    for entry in manifest['distribution']:
        path = HERE / entry['path']
        if sha(path) != entry['sha256']:
            raise ValueError('Distribution archive changed')
        packet = HERE / 'packets' / entry['reviewer_slot']
        roots = {'START.md', 'independent.json', 'facts'} if entry['phase'] == 'A' else {'REVIEW.md', 'review.json', 'review'}
        expected = {p.relative_to(packet).as_posix() for p in packet.rglob('*')
                    if p.is_file() and p.relative_to(packet).parts[0] in roots}
        with zipfile.ZipFile(path) as archive:
            if len(archive.namelist()) != len(expected) or set(archive.namelist()) != expected:
                raise ValueError('Unexpected distribution content')
            for name in expected:
                if archive.read(name) != (packet / name).read_bytes():
                    raise ValueError('Archive/packet content mismatch')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--integrity-only', action='store_true')
    parser.add_argument('--reviewer-1', type=Path)
    parser.add_argument('--reviewer-2', type=Path)
    parser.add_argument('--custody', type=Path)
    args = parser.parse_args()
    try:
        manifest = integrity()
        if args.integrity_only:
            print(json.dumps({'integrity': 'passed', 'selected_count': len(manifest['selected']),
                              'gold_approved': 0, 'status': manifest['status'], 'model_calls': 0}))
            return 0
        if not all((args.reviewer_1, args.reviewer_2, args.custody)):
            parser.error('Need both real private return directories and signed custody, or --integrity-only')
        pre, final, hashes = {}, {}, {}
        for slot, folder in [('1', args.reviewer_1), ('2', args.reviewer_2)]:
            pre[slot], final[slot] = read(folder / 'independent.json'), read(folder / 'review.json')
            hashes[slot] = {'independent': sha(folder / 'independent.json'), 'review': sha(folder / 'review.json')}
        result = validate_reviews(manifest, pre, final, read(args.custody), hashes)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if not result['errors'] and not result['disagreements'] else 2
    except (ValueError, KeyError, TypeError, AttributeError, OSError, zipfile.BadZipFile) as exc:
        print(json.dumps({'status': 'BLOCKED_INVALID_OR_MISSING_INPUT', 'error': str(exc),
                          'ready_case_ids': [], 'approved': False, 'publication_performed': False}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    sys.exit(main())
