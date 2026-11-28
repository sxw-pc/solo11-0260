"""Release-contract read receipts: display checks, site contract, trial contract."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from auditcourt import capture, readcheck, readprobe
from auditcourt.store import connect, many, one, replay

ROOT = Path(__file__).resolve().parents[1]
MODULES = {'capture': capture, 'readprobe': readprobe, 'readcheck': readcheck}
CONTRACTS = ROOT / 'fixtures/readcheck_contracts.json'
LOCAL = ROOT / 'fixtures/readcheck_local.json'


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(payload):
    body = json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(body).hexdigest()


class Contracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'case.sqlite'
        self.db = connect(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def run_events(self, events):
        return [MODULES[e['subsystem']].run(self.db, e) for e in events]

    def run_fixture(self):
        return self.run_events(load(CONTRACTS))


class FullFlow(Contracts):
    def test_signed_contracts_flow(self):
        got = self.run_fixture()
        expected = {
            2: 'read_recorded',      # north t=4 display ready
            3: 'read_check_pending',  # display-only check preserved, south absent
            4: 'contract_signed',    # site contract
            5: 'read_evidence_missing',  # south evidence absent: probe refuses
            7: 'read_recorded',      # south t=2 display ready
            8: 'contract_signed',    # trial contract
            10: 'read_recorded',     # north trial green r2
            12: 'read_recorded',     # south trial blue r2
            13: 'read_check_passed',  # trial: two restricted receipts
            17: 'read_check_pending',  # site: common axis exists but not all axes
            21: 'read_check_passed',  # site: shared green t=4 narrows to 3..4
            25: 'read_check_blocked',  # contradictory shared receipts block
            26: 'read_check_blocked',
        }
        for index, decision in expected.items():
            self.assertEqual(got[index]['decision'], decision, (index, got[index]))

    def test_display_only_check_is_unchanged(self):
        got = self.run_fixture()
        self.assertEqual(got[3]['observations'], {'reads': ['read-n'], 'missing_clients': ['south']})

    def test_trial_issues_two_restricted_tickets_and_no_site_ticket(self):
        events = load(CONTRACTS)
        got = self.run_events(events[:17])
        trial = got[13]
        self.assertEqual(trial['decision'], 'read_check_passed')
        self.assertEqual([(t['client'], t['route'], t['revision']) for t in trial['tickets']],
                         [('north', 'green', 'r2'), ('south', 'blue', 'r2')])
        self.assertEqual([(t['client'], t['route']) for t in trial['observations']['tickets']],
                         [('north', 'green'), ('south', 'blue')])
        loaded = got[14]
        self.assertEqual(loaded['decision'], 'read_check_passed')
        self.assertEqual({(t['client'], t['route'], t['scope']) for t in loaded['tickets']},
                         {('north', 'green', 'trial'), ('south', 'blue', 'trial')})
        self.assertEqual(many(self.db, "SELECT * FROM read_tickets WHERE kind='site'"), [])
        # Loading a named trial ticket returns just that client's restricted receipt.
        self.assertEqual((got[15]['client'], got[15]['route'], got[15]['scope']),
                         ('north', 'green', 'trial'))
        self.assertEqual((got[16]['client'], got[16]['route'], got[16]['scope']),
                         ('south', 'blue', 'trial'))

    def test_site_pending_until_shared_axis_receipt_narrows_window(self):
        events = load(CONTRACTS)
        got = self.run_events(events[:19])
        pending = got[17]['observations']
        self.assertEqual(pending['window'], {'lo': 3, 'hi': 7})
        self.assertEqual(pending['common_axes'], [3, 4])
        failure = pending['failure']
        self.assertEqual(failure['kind'], 'permitted_axes_uncovered')
        self.assertEqual(failure['permitted_fences'], [5, 6, 7])
        # The named conflicting read is real, in-rehearsal, and north's.
        conflict = failure['conflict']
        self.assertEqual((conflict['read'], conflict['client'], conflict['fence']),
                         ('read-n', 'north', 5))
        self.assertEqual((conflict['served_route'], conflict['served_revision']),
                         ('blue', 'r1'))
        self.assertEqual(conflict['target_revision'], 'r2')
        self.assertEqual(many(self.db, "SELECT * FROM read_tickets WHERE kind='site'"), [])

        full = self.run_events(load(CONTRACTS)[19:])
        self.assertEqual(full[0]['decision'], 'accepted')
        self.assertEqual(full[1]['decision'], 'read_recorded')
        passed = full[2]['observations']
        self.assertEqual(passed['window'], {'lo': 3, 'hi': 4, 'axes': [3, 4]})
        self.assertEqual(passed['shared_receipts'], ['shared-g4'])
        site = full[2]['tickets']
        self.assertEqual([(t['scope'], t['revision']) for t in site], [('site', 'r2')])

    def test_contradictory_shared_receipts_block_signing(self):
        got = self.run_fixture()
        blocked = got[25]['observations']
        self.assertEqual(blocked['failure']['kind'], 'contradictory_shared_axis')
        self.assertEqual(blocked['contradictory_receipts'], [['shared-b5', 'shared-g4']])
        # No new site ticket was issued and later observations are a new evaluation.
        site_tickets = many(self.db, "SELECT * FROM read_tickets WHERE kind='site'")
        self.assertEqual(len(site_tickets), 1)
        self.assertEqual(got[26]['decision'], 'read_check_blocked')

    def test_ticket_receipt_pins_original_conclusion_and_evidence(self):
        got = self.run_fixture()
        self.assertEqual(got[22]['decision'], 'read_check_passed')
        # Loaded again after the contradictory receipt: the old snapshot stands.
        old = got[27]
        self.assertEqual(old['decision'], 'read_check_passed')
        self.assertEqual(old['observations']['decision'], 'read_check_passed')
        self.assertEqual(old['observations']['observations']['shared_receipts'], ['shared-g4'])
        self.assertNotIn('shared-b5', json.dumps(old['observations']))
        self.assertEqual(old['ticket'], 'site-assess-2')

    def test_replay_matches_all_tables(self):
        self.run_fixture()
        self.assertEqual(replay(self.path), {'events': len(load(CONTRACTS)), 'verified': True,
                                             'differences': []})


class DisplayEvidence(Contracts):
    def test_display_match_is_not_target_revision_evidence(self):
        got = self.run_fixture()
        # Both seats show ready; the site is still pending because presentation
        # alone does not prove the target revision.
        site = got[17]
        self.assertEqual(site['decision'], 'read_check_pending')
        read_n = one(self.db, "SELECT * FROM published_reads WHERE id='read-n'")
        self.assertEqual(json.loads(read_n['versions']), {'blue': 'r1', 'green': 'r2'})

    def test_stale_revision_display_read_cannot_cover_target(self):
        # Use only the pre-contradiction slice: two display reads recordings.
        self.run_events(load(CONTRACTS)[:19])
        # A display-ready read whose actual green route carries r1 (an older
        # revision) is not evidence for r2 and must break a formerly good axis.
        stale = {'rehearsal': 'rehearsal-47', 'client': 'north', 'tick': 99, 'display': 'ready',
                 'versions': {'blue': 'r1', 'green': 'r1'}}
        self._capture_and_record('obs-stale', 6, 'read-stale', 99, stale)
        result = readcheck.run(self.db, {'op': 'assess', 'event_id': 'site-stale',
                                         'contract': 'contract-site-47'})
        self.assertEqual(result['decision'], 'read_check_blocked')
        self.assertEqual(result['observations']['per_client_axes']['north'], [])
        self.assertIn({'fence': 3, 'clients': ['north']},
                      result['observations']['failed_fences'])

    def test_reads_from_other_rehearsal_or_client_do_not_count(self):
        self.run_fixture()
        other = {'rehearsal': 'rehearsal-99', 'client': 'north', 'tick': 4, 'display': 'ready',
                 'versions': {'blue': 'r1', 'green': 'r2'}}
        self.assertEqual(self._capture_and_record('obs-other', 7, 'read-other', 4, other)['decision'],
                         'read_recorded')
        result = readcheck.run(self.db, {'op': 'assess', 'event_id': 'site-other',
                                         'contract': 'contract-site-47'})
        self.assertNotIn('read-other', result['observations']['reads'])
        self.assertEqual(result['observations']['missing_clients'], [])

    def _capture_and_record(self, evidence_id, seq, read_id, at, payload):
        captured = {'event_id': evidence_id, 'id': evidence_id, 'source': 'read-simulator',
                    'generation': 1, 'seq': seq, 'object_uid': read_id,
                    'request_id': 'req-' + read_id, 'actor': 'local-lab', 'at': at,
                    'digest': digest(payload)}
        capture.run(self.db, dict(captured, subsystem='capture', op='receive'))
        return readprobe.run(self.db, {'subsystem': 'readprobe', 'op': 'record',
                                       'event_id': read_id, 'id': read_id,
                                       'evidence': evidence_id, 'payload': payload})


class SharedReceiptRecovery(Contracts):
    def test_shared_receipt_after_trial_pins_still_pending(self):
        # With only the trial pins (and no shared receipt), a t=4 green receipt
        # from a trial read does not narrow the shared fence.
        events = load(CONTRACTS)
        got = self.run_events(events[:19])
        self.assertEqual(got[17]['decision'], 'read_check_pending')
        self.assertEqual(got[17]['observations']['shared_receipts'], [])

    def test_shared_receipt_at_t4_can_narrow(self):
        events = load(CONTRACTS)
        got = self.run_events(events[:22])
        self.assertEqual(got[21]['decision'], 'read_check_passed')
        self.assertEqual(got[21]['observations']['window'], {'lo': 3, 'hi': 4, 'axes': [3, 4]})

    def test_blue_t5_after_green_t4_is_exclusive(self):
        got = self.run_fixture()
        self.assertEqual(got[25]['decision'], 'read_check_blocked')
        self.assertEqual(got[25]['observations']['contradictory_receipts'],
                         [['shared-b5', 'shared-g4']])


class OriginalGrid(Contracts):
    """The original fixture grid: north t=4, south t=6, no common successful axis."""

    def _world(self, south_tick):
        north = {'rehearsal': 'rehearsal-grid', 'client': 'north', 'tick': 4, 'display': 'ready',
                 'versions': {'blue': 'r1', 'green': 'r2'}}
        south = {'rehearsal': 'rehearsal-grid', 'client': 'south', 'tick': south_tick,
                 'display': 'ready', 'versions': {'blue': 'r2', 'green': 'r1'}}
        events = [
            {'subsystem': 'capture', 'op': 'source', 'id': 'read-simulator', 'event_id': 'src',
             'generation': 1, 'collector': 'local-lab'},
            {'subsystem': 'capture', 'op': 'receive', 'event_id': 'obs-n', 'id': 'obs-n',
             'source': 'read-simulator', 'generation': 1, 'seq': 1, 'object_uid': 'read-grid-n',
             'request_id': 'req-read-grid-n', 'actor': 'local-lab', 'at': 4, 'digest': digest(north)},
            {'subsystem': 'readprobe', 'op': 'record', 'event_id': 'grid-north',
             'id': 'read-grid-n', 'evidence': 'obs-n', 'payload': north},
            {'subsystem': 'capture', 'op': 'receive', 'event_id': 'obs-s', 'id': 'obs-s',
             'source': 'read-simulator', 'generation': 1, 'seq': 2, 'object_uid': 'read-grid-s',
             'request_id': 'req-read-grid-s', 'actor': 'local-lab', 'at': south_tick,
             'digest': digest(south)},
            {'subsystem': 'readprobe', 'op': 'record', 'event_id': 'grid-south',
             'id': 'read-grid-s', 'evidence': 'obs-s', 'payload': south},
            {'subsystem': 'readcheck', 'op': 'contract', 'event_id': 'grid-contract',
             'kind': 'site', 'rehearsal': 'rehearsal-grid', 'target_revision': 'r2',
             'expected_display': 'ready', 'clients': ['north', 'south'], 'axis': 'blue-green',
             'window_lo': 3, 'window_hi': 7},
        ]
        self.run_events(events)
        return readcheck.run(self.db, {'op': 'assess', 'event_id': 'grid-assess',
                                       'contract': 'grid-contract'})

    def test_north_t4_south_t6_has_seat_wins_but_no_common_axis(self):
        result = self._world(6)
        observations = result['observations']
        self.assertEqual(observations['per_client_axes']['north'], [3, 4])
        self.assertEqual(observations['per_client_axes']['south'], [7])
        self.assertEqual(observations['common_axes'], [])
        self.assertEqual(observations['failure']['kind'], 'no_common_successful_axis')
        self.assertEqual(result['decision'], 'read_check_blocked')
        self.assertEqual(many(self.db, "SELECT * FROM read_tickets WHERE kind='site'"), [])

    def test_north_t4_south_t2_trial_contract_passes_not_site(self):
        result = self._world(2)
        observations = result['observations']
        self.assertEqual(observations['common_axes'], [3, 4])
        self.assertEqual(result['decision'], 'read_check_pending')
        self.assertEqual(observations['failure']['permitted_fences'], [5, 6, 7])

    def test_shared_green_t4_then_site_passes(self):
        self._world(2)
        green = {'rehearsal': 'rehearsal-grid', 'tick': 4, 'route': 'green', 'revision': 'r2',
                 'axis': 'blue-green', 'scope': 'shared', 'versions': {'blue': 'r1', 'green': 'r2'}}
        captured = {'subsystem': 'capture', 'op': 'receive', 'event_id': 'obs-g', 'id': 'obs-g',
                    'source': 'read-simulator', 'generation': 1, 'seq': 3,
                    'object_uid': 'shared-grid-g', 'request_id': 'req-shared-grid-g',
                    'actor': 'local-lab', 'at': 4, 'digest': digest(green)}
        capture.run(self.db, captured)
        readprobe.run(self.db, {'subsystem': 'readprobe', 'op': 'record', 'event_id': 'shared-grid-g',
                                'id': 'shared-grid-g', 'evidence': 'obs-g', 'payload': green})
        result = readcheck.run(self.db, {'op': 'assess', 'event_id': 'grid-assess-2',
                                         'contract': 'grid-contract'})
        self.assertEqual(result['decision'], 'read_check_passed')
        self.assertEqual(result['observations']['window']['axes'], [3, 4])
        self.assertEqual([t['scope'] for t in result['tickets']], ['site'])


class TrialIsolation(Contracts):
    def test_trial_read_requires_contract_named_pin(self):
        events = load(CONTRACTS)
        self.run_events(events[:9])  # site and trial contracts signed, trials not taken
        payload = {'rehearsal': 'rehearsal-47', 'client': 'north', 'tick': 4, 'route': 'green',
                   'revision': 'r2', 'axis': 'blue-green', 'scope': 'trial',
                   'contract': 'contract-trial-47', 'versions': {'blue': 'r1', 'green': 'r2'}}
        captured = {'subsystem': 'capture', 'op': 'receive', 'event_id': 'obs-x', 'id': 'obs-x',
                    'source': 'read-simulator', 'generation': 1, 'seq': 6,
                    'object_uid': 'read-x', 'request_id': 'req-read-x',
                    'actor': 'local-lab', 'at': 4, 'digest': digest(payload)}
        capture.run(self.db, captured)
        self.assertEqual(readprobe.run(self.db, {'subsystem': 'readprobe', 'op': 'record',
                                                 'event_id': 'read-x', 'id': 'read-x',
                                                 'evidence': 'obs-x', 'payload': payload})['decision'],
                         'read_recorded')
        # The same payload for a tick the contract did not name is refused.
        wrong = dict(payload, tick=5)
        self.assertEqual(self._record('obs-y', 7, 'read-y', wrong)['decision'], 'trial_not_authorized')

    def test_trial_tickets_cannot_be_assembled_into_site(self):
        got = self.run_fixture()
        trial_tickets = many(self.db, "SELECT * FROM read_tickets WHERE kind='trial'")
        self.assertEqual(sorted(t['client'] for t in trial_tickets), ['north', 'south'])
        site = [t for t in trial_tickets if t['kind'] == 'site']
        self.assertEqual(site, [])
        # A site assessment with no shared-axis narrowing still cannot pass.
        later = readcheck.run(self.db, {'op': 'assess', 'event_id': 'site-from-trial',
                                        'contract': 'contract-site-47'})
        self.assertNotEqual(later['decision'], 'read_check_passed')

    def _record(self, evidence_id, seq, read_id, payload):
        captured = {'subsystem': 'capture', 'op': 'receive', 'event_id': evidence_id,
                    'id': evidence_id, 'source': 'read-simulator', 'generation': 1,
                    'seq': seq, 'object_uid': read_id, 'request_id': 'req-' + read_id,
                    'actor': 'local-lab', 'at': payload['tick'], 'digest': digest(payload)}
        capture.run(self.db, captured)
        return readprobe.run(self.db, {'subsystem': 'readprobe', 'op': 'record',
                                       'event_id': read_id, 'id': read_id,
                                       'evidence': evidence_id, 'payload': payload})


class LegacyContract(Contracts):
    def test_original_local_fixture_and_display_check(self):
        events = load(LOCAL)
        got = self.run_events(events)
        for index, decision in {3: 'read_check_pending', 4: 'read_evidence_missing',
                                6: 'read_recorded', 7: 'read_check_passed',
                                8: 'read_check_pending', 9: 'read_check_passed'}.items():
            self.assertEqual(got[index]['decision'], decision, (index, got[index]))
        self.assertEqual(replay(self.path), {'events': len(events), 'verified': True,
                                             'differences': []})

    def test_display_only_receipt_still_loads_by_event_id(self):
        self.run_events(load(LOCAL))
        loaded = readcheck.run(self.db, {'op': 'receipt',
                                         'event_id': 'load-after-original',
                                         'id': 'check-after'})
        self.assertEqual(loaded['decision'], 'read_check_passed')
        self.assertEqual(loaded['observations'], {'reads': ['read-n', 'read-s'],
                                                  'missing_clients': []})
        # Reusing an event id with different content is still an identity conflict.
        again = readcheck.run(self.db, {'op': 'receipt', 'event_id': 'load-after',
                                        'id': 'check-before'})
        self.assertEqual(again['decision'], 'event_identity_conflict')
        same = readcheck.run(self.db, {'op': 'receipt', 'event_id': 'load-before-again',
                                       'id': 'check-before'})
        self.assertEqual(same['decision'], 'read_check_pending')


if __name__ == '__main__':
    unittest.main()
