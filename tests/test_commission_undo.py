import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from auditcourt import capture, commission, controls, maintenance, undo
from auditcourt.store import connect, many, one, replay

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'commission_timeline.json'
MODULES = {
    'capture': capture, 'commission': commission, 'controls': controls,
    'maintenance': maintenance, 'undo': undo,
}


def base_commands():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


def observe(event_id, seq, obj, at, digest=None):
    return {'subsystem': 'capture', 'op': 'receive', 'id': event_id, 'event_id': event_id,
            'source': 'local', 'generation': 1, 'seq': seq, 'request_id': 'r-' + event_id,
            'actor': 'rig', 'object_uid': obj, 'at': at, 'digest': digest or event_id}


def approve(permit_id, obj, evidence, at=8, until=30):
    return {'subsystem': 'maintenance', 'op': 'approve', 'id': permit_id,
            'event_id': permit_id, 'evidence': evidence, 'object': obj,
            'operator': 'tech', 'at': at, 'until': until}


def file_case(case_id, contract, x_permit, y_permit=None, at=9,
              upstream_revision=2, target_revision=3):
    return {'subsystem': 'undo', 'op': 'file', 'id': case_id, 'event_id': case_id,
            'upstream': 'x', 'target': 'y', 'push': 'push',
            'upstream_revision': upstream_revision, 'target_revision': target_revision,
            'contract': contract, 'upstream_permit': x_permit,
            'target_permit': y_permit, 'operator': 'tech', 'at': at}


class CommissionUndoTest(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.path = Path(self.folder.name) / 'case.sqlite'
        self.db = connect(self.path)

    def tearDown(self):
        self.db.close()
        self.folder.cleanup()

    def execute(self, commands):
        return [MODULES[x['subsystem']].run(self.db, x) for x in commands]

    def test_preserve_contract_compensates_x_and_keeps_verified_y(self):
        outcomes = self.execute(base_commands() + [
            observe('ux-src', 3, 'x', 7), observe('uy-src', 4, 'y', 7),
            approve('ux-permit', 'x', 'ux-src'), approve('uy-permit', 'y', 'uy-src'),
            file_case('u1', 'preserve', 'ux-permit'),
            {'subsystem': 'undo', 'op': 'approve', 'id': 'u1', 'event_id': 'u1-ok', 'at': 10},
            {'subsystem': 'undo', 'op': 'adjust', 'id': 'u1', 'event_id': 'u1-adj', 'at': 11},
            observe('ux-after', 5, 'x', 12),
            {'subsystem': 'undo', 'op': 'verify', 'id': 'u1', 'event_id': 'u1-verify',
             'reading': 'ux-after', 'inspector': 'reviewer', 'at': 13},
        ])
        self.assertEqual([o['decision'] for o in outcomes[-5:]],
                         ['undo_filed', 'undo_approved', 'undo_adjusted',
                          'accepted', 'undo_verified'])
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='x'")['value'], 2)
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='y'")['value'], 6)
        # History is fully retained.
        self.assertEqual(one(self.db, "SELECT after_value FROM control_changes WHERE id='push'")['after_value'], 5)
        self.assertEqual(one(self.db, "SELECT after_value FROM control_changes WHERE id='late'")['after_value'], 6)
        self.assertEqual(one(self.db, "SELECT inspector FROM maintenance_outcomes WHERE change_id='late'")['inspector'],
                         'reviewer')
        retained = one(self.db, "SELECT * FROM undo_retained_readings WHERE case_id='u1'")
        self.assertEqual((retained['object'], retained['outcome_id'], retained['source_revision']),
                         ('y', 'read-late', 3))
        case = one(self.db, "SELECT * FROM undo_cases WHERE id='u1'")
        self.assertEqual((case['state'], case['target_outcome']), ('verified', 'u1:outcome'))
        # Only x got a new setting change; the y permit stays unused.
        self.assertIsNone(one(self.db, "SELECT used FROM maintenance_approvals WHERE id='uy-permit'")['used'])
        self.assertTrue(replay(self.path)['verified'])

    def test_rule_contract_reapplies_condition_and_requires_fresh_reading(self):
        outcomes = self.execute(base_commands() + [
            observe('rx-src', 3, 'x', 7), observe('ry-src', 4, 'y', 7),
            approve('rx-permit', 'x', 'rx-src'), approve('ry-permit', 'y', 'ry-src'),
            file_case('u2', 'rule', 'rx-permit', 'ry-permit'),
            {'subsystem': 'undo', 'op': 'approve', 'id': 'u2', 'event_id': 'u2-ok', 'at': 10},
            {'subsystem': 'undo', 'op': 'adjust', 'id': 'u2', 'event_id': 'u2-adj', 'at': 11},
        ])
        self.assertEqual([o['decision'] for o in outcomes[-3:]],
                         ['undo_filed', 'undo_approved', 'undo_adjusted'])
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='x'")['value'], 2)
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='y'")['value'], 3)
        case = one(self.db, "SELECT state FROM undo_cases WHERE id='u2'")
        self.assertEqual(case['state'], 'adjusted')
        # Old y=6 reading cannot evidence the new y=3 state.
        stale = self.execute([
            {'subsystem': 'undo', 'op': 'verify', 'id': 'u2', 'event_id': 'u2-stale',
             'reading': 'source-y', 'inspector': 'reviewer', 'at': 12},
        ])[0]
        self.assertEqual(stale['decision'], 'undo_reading_denied')
        self.assertEqual(one(self.db, "SELECT state FROM undo_cases WHERE id='u2'")['state'], 'adjusted')
        # A replay record is not a new observation: the shadow only projects logic.
        shadow = commission.run(self.db, {
            'subsystem': 'commission', 'op': 'shadow', 'id': 'sh1', 'event_id': 'sh1',
            'run': 'late', 'upstream_value': 2})
        self.assertEqual(shadow, {'decision': 'shadow_projection', 'run': 'late',
                                  'upstream_value': 2, 'branch': 'low', 'value': 3})
        self.assertEqual(one(self.db, "SELECT COUNT(*) n FROM maintenance_outcomes")['n'], 1)
        # A genuine fresh reading by an independent inspector closes the case.
        closed = self.execute([
            observe('ry-after', 5, 'y', 12),
            {'subsystem': 'undo', 'op': 'verify', 'id': 'u2', 'event_id': 'u2-verify',
             'reading': 'ry-after', 'inspector': 'reviewer', 'at': 13},
        ])
        self.assertEqual(closed[1]['decision'], 'undo_verified')
        self.assertEqual(one(self.db, "SELECT state FROM undo_cases WHERE id='u2'")['state'], 'verified')
        self.assertEqual(one(self.db, "SELECT COUNT(*) n FROM maintenance_outcomes")['n'], 2)
        self.assertTrue(replay(self.path)['verified'])

    def test_delayed_execution_with_real_drift_writes_nothing_and_requires_rereview(self):
        self.execute(base_commands() + [
            observe('dx-src', 3, 'x', 7), observe('dy-src', 4, 'y', 7),
            observe('dy-drift-src', 5, 'y', 8),
            approve('dx-permit', 'x', 'dx-src'), approve('dy-permit', 'y', 'dy-src'),
            approve('dy-drift-permit', 'y', 'dy-drift-src', at=9),
            file_case('u3', 'rule', 'dx-permit', 'dy-permit', at=10),
            {'subsystem': 'undo', 'op': 'approve', 'id': 'u3', 'event_id': 'u3-ok', 'at': 11},
        ])
        # A real new manual setting moves y to 7 while the case waits to execute.
        drift = controls.run(self.db, {
            'subsystem': 'controls', 'op': 'set', 'id': 'drift-y', 'event_id': 'drift-y',
            'object': 'y', 'permit': 'dy-drift-permit', 'operator': 'tech',
            'revision': 3, 'value': 7, 'at': 12})
        self.assertEqual(drift['decision'], 'control_changed')
        blocked = undo.run(self.db, {
            'subsystem': 'undo', 'op': 'adjust', 'id': 'u3', 'event_id': 'u3-adj', 'at': 13})
        self.assertEqual(blocked['decision'], 'undo_rereview_required')
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='x'")['value'], 5)
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='y'")['value'], 7)
        self.assertEqual(one(self.db, "SELECT revision FROM control_objects WHERE id='y'")['revision'], 4)
        self.assertEqual(many(self.db, "SELECT * FROM undo_adjustments"), [])
        self.assertIsNone(one(self.db, "SELECT used FROM maintenance_approvals WHERE id='dx-permit'")['used'])
        self.assertIsNone(one(self.db, "SELECT used FROM maintenance_approvals WHERE id='dy-permit'")['used'])
        self.assertEqual(one(self.db, "SELECT state FROM undo_cases WHERE id='u3'")['state'],
                         'rereview_required')
        # The stale approval cannot overwrite 7 with 6 or 3: re-approval is refused.
        again = undo.run(self.db, {
            'subsystem': 'undo', 'op': 'approve', 'id': 'u3', 'event_id': 'u3-ok2', 'at': 14})
        self.assertEqual(again['decision'], 'undo_state_denied')
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='y'")['value'], 7)
        self.assertTrue(replay(self.path)['verified'])

    def test_rule_contract_without_target_authorization_is_denied(self):
        outcomes = self.execute(base_commands() + [
            observe('ax-src', 3, 'x', 7),
            approve('ax-permit', 'x', 'ax-src'),
            file_case('u4', 'rule', 'ax-permit', None),
        ])
        self.assertEqual(outcomes[-1]['decision'], 'undo_permit_denied')
        self.assertIsNone(one(self.db, "SELECT * FROM undo_cases WHERE id='u4'"))

    def test_missing_independent_permit_blocks_whole_case_at_execution(self):
        self.execute(base_commands() + [
            observe('bx-src', 3, 'x', 7), observe('by-src', 4, 'y', 7),
            approve('bx-permit', 'x', 'bx-src'), approve('by-permit', 'y', 'by-src'),
            file_case('u5', 'rule', 'bx-permit', 'by-permit'),
            {'subsystem': 'undo', 'op': 'approve', 'id': 'u5', 'event_id': 'u5-ok', 'at': 10},
        ])
        # Consume the target permit on an unrelated ordinary change, then attempt
        # execution: no affected item may be written.
        used = controls.run(self.db, {
            'subsystem': 'controls', 'op': 'set', 'id': 'ordinary-y', 'event_id': 'ordinary-y',
            'object': 'y', 'permit': 'by-permit', 'operator': 'tech',
            'revision': 3, 'value': 4, 'at': 11})
        self.assertEqual(used['decision'], 'control_changed')
        blocked = undo.run(self.db, {
            'subsystem': 'undo', 'op': 'adjust', 'id': 'u5', 'event_id': 'u5-adj', 'at': 12})
        self.assertEqual(blocked['decision'], 'undo_rereview_required')
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='x'")['value'], 5)
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='y'")['value'], 4)
        self.assertEqual(many(self.db, "SELECT * FROM undo_adjustments"), [])
        self.assertTrue(replay(self.path)['verified'])

    def test_filed_case_only_allowed_while_target_still_holds_last_effective_revision(self):
        self.execute(base_commands() + [
            observe('cx-src', 3, 'x', 7), observe('cy-src', 4, 'y', 7),
            observe('cy2-src', 5, 'y', 8),
            approve('cx-permit', 'x', 'cx-src'), approve('cy-permit', 'y', 'cy-src'),
            approve('cy2-permit', 'y', 'cy2-src', at=9),
        ])
        controls.run(self.db, {
            'subsystem': 'controls', 'op': 'set', 'id': 'move-y', 'event_id': 'move-y',
            'object': 'y', 'permit': 'cy2-permit', 'operator': 'tech',
            'revision': 3, 'value': 7, 'at': 10})
        denied = undo.run(self.db, file_case('u6', 'preserve', 'cx-permit', at=11))
        self.assertEqual(denied['decision'], 'undo_target_drifted')

    def test_inspector_must_be_independent_of_executor(self):
        self.execute(base_commands() + [
            observe('ix-src', 3, 'x', 7),
            approve('ix-permit', 'x', 'ix-src'),
            file_case('u7', 'preserve', 'ix-permit'),
            {'subsystem': 'undo', 'op': 'approve', 'id': 'u7', 'event_id': 'u7-ok', 'at': 10},
            {'subsystem': 'undo', 'op': 'adjust', 'id': 'u7', 'event_id': 'u7-adj', 'at': 11},
            observe('ix-after', 4, 'x', 12),
        ])
        denied = undo.run(self.db, {
            'subsystem': 'undo', 'op': 'verify', 'id': 'u7', 'event_id': 'u7-bad',
            'reading': 'ix-after', 'inspector': 'tech', 'at': 13})
        self.assertEqual(denied['decision'], 'undo_reading_denied')
        self.assertEqual(one(self.db, "SELECT state FROM undo_cases WHERE id='u7'")['state'], 'adjusted')

    def test_ordinary_set_change_remains_independently_usable(self):
        self.execute(base_commands() + [
            observe('sx-src', 3, 'x', 7),
            approve('sx-permit', 'x', 'sx-src'),
        ])
        result = controls.run(self.db, {
            'subsystem': 'controls', 'op': 'set', 'id': 'manual-x', 'event_id': 'manual-x',
            'object': 'x', 'permit': 'sx-permit', 'operator': 'tech',
            'revision': 2, 'value': 1, 'at': 9})
        self.assertEqual(result, {'decision': 'control_changed', 'revision': 3, 'value': 1})
        self.assertEqual(one(self.db, "SELECT value FROM control_objects WHERE id='x'")['value'], 1)
        self.assertTrue(replay(self.path)['verified'])


if __name__ == '__main__':
    unittest.main()
