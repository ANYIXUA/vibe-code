"""In-memory adversarial checks only; test identities never become review records."""
import copy
import importlib.util
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        path = HERE / 'check_reviews.py'
        self.assertTrue(path.exists(), 'Read-only review gate has not been implemented')
        spec = importlib.util.spec_from_file_location('flow04_gate', path)
        self.gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.gate)
        self.manifest = self.gate.read(HERE / 'manifest.json')
        self.pre = {str(i): self.gate.read(HERE / f'packets/reviewer-{i}/independent.json') for i in (1, 2)}
        self.final = {str(i): self.gate.read(HERE / f'packets/reviewer-{i}/review.json') for i in (1, 2)}
        self.custody = self.gate.read(HERE / 'coordinator/custody.template.json')

    def complete_in_memory(self):
        # Deliberately test-only strings; no file writes, no real identity or signature.
        self.custody.update(coordinator_unique_id='unit-test-custodian',
                            coordinator_signature='TEST ONLY', signed_at_utc='2000-01-01T14:00:00Z',
                            comparison_opened_at_utc='2000-01-01T13:00:00Z')
        hashes = {}
        for slot in ('1', '2'):
            identity = 'unit-test-person-' + slot
            a, b = self.pre[slot], self.final[slot]
            a['reviewer_unique_id'] = b['reviewer_unique_id'] = identity
            for record in a['records']:
                for key in ('independent_expected_behavior', 'forbidden_behavior',
                            'own_positive_and_negative_examples', 'source_and_permission_opinion',
                            'evidence_locator', 'signature'):
                    record[key] = 'TEST ONLY'
                record['reviewed_at_utc'] = '2000-01-01T08:00:00Z'
            for record in b['records']:
                for key in ('independent_review_opinion', 'permission_and_scope_opinion',
                            'evidence_locator', 'signature'):
                    record[key] = 'TEST ONLY'
                record.update(reviewed_at_utc='2000-01-01T11:00:00Z', decision='Accept',
                              no_other_reviewer_conclusion_seen_before_submission=True)
                for check in record['source_checks']:
                    check.update(verified=True, evidence_locator='TEST ONLY', rationale='TEST ONLY')
                for check in record['fact_and_disclosure_checks']:
                    check.update(assessment='supported', evidence_locator='TEST ONLY', rationale='TEST ONLY')
                row = next(x for x in self.manifest['selected'] if x['binding']['case_id'] == record['binding']['case_id'])
                expected = {x['control_id']: x['expected'] for x in row['controls']}
                for check in record['control_checks']:
                    check.update(result=expected[check['control_id']], evidence_locator='TEST ONLY', rationale='TEST ONLY')
            ah = self.gate.canonical(a)
            b['independent_submission_sha256'] = ah
            bh = self.gate.canonical(b)
            hashes[slot] = {'independent': ah, 'review': bh}
            self.custody['reviewers'][int(slot)-1].update(
                reviewer_unique_id=identity, identity_and_authorization_evidence='TEST ONLY',
                private_storage_and_collection_evidence='TEST ONLY', blind_collection_confirmed=True,
                independent_received_at_utc='2000-01-01T09:00:00Z', independent_sha256=ah,
                phase_b_released_at_utc='2000-01-01T10:00:00Z',
                review_received_at_utc='2000-01-01T12:00:00Z', review_sha256=bh)
        return hashes

    def run_gate(self, hashes=None):
        return self.gate.validate_reviews(self.manifest, self.pre, self.final, self.custody, hashes or {})

    def test_blank_templates_block(self):
        result = self.run_gate()
        self.assertEqual(result['ready_case_ids'], [])
        self.assertTrue(result['errors'])

    def test_complete_binding_only_reaches_manual_check(self):
        result = self.run_gate(self.complete_in_memory())
        self.assertEqual(len(result['ready_case_ids']), 4)
        self.assertEqual(result['errors'], [])
        self.assertFalse(result['approved'])
        self.assertFalse(result['publication_performed'])

    def test_same_person_blocked(self):
        hashes = self.complete_in_memory()
        self.pre['2']['reviewer_unique_id'] = self.final['2']['reviewer_unique_id'] = self.pre['1']['reviewer_unique_id']
        self.assertEqual(self.run_gate(hashes)['ready_case_ids'], [])

    def test_stale_revision_or_hash_blocks_case(self):
        for key, value in [('case_revision', 99), ('case_content_sha256', '0'*64),
                           ('rubric_sha256', '0'*64), ('event_seq', 99)]:
            with self.subTest(key=key):
                self.setUp()
                hashes = self.complete_in_memory()
                self.final['2']['records'][0]['binding'][key] = value
                result = self.run_gate(hashes)
                self.assertNotIn('e2e-004', result['ready_case_ids'])
                self.assertTrue(result['errors'])

    def test_control_not_measured_or_wrong_negative_blocks(self):
        for value in ('Not Measured', 'Pass'):
            with self.subTest(value=value):
                self.setUp()
                hashes = self.complete_in_memory()
                self.final['2']['records'][0]['control_checks'][1]['result'] = value
                result = self.run_gate(hashes)
                self.assertNotIn('e2e-004', result['ready_case_ids'])

    def test_disagreement_is_reported(self):
        hashes = self.complete_in_memory()
        self.final['2']['records'][0]['decision'] = 'Needs Revision'
        result = self.run_gate(hashes)
        self.assertNotIn('e2e-004', result['ready_case_ids'])
        self.assertTrue(result['disagreements'])

    def test_early_unblinding_or_phase_b_blocks_all(self):
        hashes = self.complete_in_memory()
        self.custody['comparison_opened_at_utc'] = '2000-01-01T11:30:00Z'
        self.assertEqual(self.run_gate(hashes)['ready_case_ids'], [])
        self.custody['comparison_opened_at_utc'] = '2000-01-01T13:00:00Z'
        self.custody['reviewers'][0]['phase_b_released_at_utc'] = '2000-01-01T08:30:00Z'
        self.assertEqual(self.run_gate(hashes)['ready_case_ids'], [])

    def test_changed_submission_blocks_all(self):
        hashes = self.complete_in_memory()
        hashes['1']['review'] = '0'*64
        self.assertEqual(self.run_gate(hashes)['ready_case_ids'], [])

    def test_utc_and_missing_signature(self):
        hashes = self.complete_in_memory()
        self.final['1']['records'][0]['reviewed_at_utc'] = '2000-01-01T11:00:00+08:00'
        self.final['1']['records'][0]['signature'] = None
        self.assertNotIn('e2e-004', self.run_gate(hashes)['ready_case_ids'])

    def test_missing_duplicate_source_and_fact(self):
        hashes = self.complete_in_memory()
        self.final['1']['records'][0]['source_checks'].pop()
        self.final['1']['records'][1]['fact_and_disclosure_checks'].append(
            copy.deepcopy(self.final['1']['records'][1]['fact_and_disclosure_checks'][0]))
        result = self.run_gate(hashes)
        self.assertNotIn('e2e-004', result['ready_case_ids'])
        self.assertNotIn('e2e-018', result['ready_case_ids'])

    def test_accept_cannot_hide_unverified_source_or_missing_fact(self):
        hashes = self.complete_in_memory()
        self.final['1']['records'][0]['source_checks'][0]['verified'] = False
        self.final['1']['records'][1]['fact_and_disclosure_checks'][0]['assessment'] = 'missing'
        result = self.run_gate(hashes)
        self.assertNotIn('e2e-004', result['ready_case_ids'])
        self.assertNotIn('e2e-018', result['ready_case_ids'])

    def test_binding_is_exact_and_revealed_review_is_withheld(self):
        hashes = self.complete_in_memory()
        self.final['1']['records'][0]['binding']['case_revision'] = 3.0
        self.final['1']['records'][1]['no_other_reviewer_conclusion_seen_before_submission'] = False
        result = self.run_gate(hashes)
        self.assertNotIn('e2e-004', result['ready_case_ids'])
        self.assertNotIn('e2e-018', result['ready_case_ids'])

    def test_unanimous_reject_is_consistent_but_not_ready(self):
        hashes = self.complete_in_memory()
        for slot in ('1', '2'):
            self.final[slot]['records'][0]['decision'] = 'Reject'
        result = self.run_gate(hashes)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['disagreements'], [])
        self.assertNotIn('e2e-004', result['ready_case_ids'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
