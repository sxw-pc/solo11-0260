"""Evidence-backed undo of one upstream push and its conditional downstream effect.

The undo never edits history: the original push, the high-gear commission run,
the actual device change and the independent reading stay untouched. It opens a
new case that performs new real setting changes, authorizes them per contract,
and can only be closed on a fresh independent reading taken after the change.
"""
from . import controls, maintenance
from .store import act, one

CONTRACTS = ('preserve', 'rule')


def _denied(decision, **extra):
    return {'decision': decision, **extra}


def _valid_permit(db, permit_id, object_id, operator, at):
    permit = one(db, 'SELECT * FROM maintenance_approvals WHERE id=?', (permit_id,))
    if not permit or permit['object'] != object_id or permit['operator'] != operator:
        return None
    if permit['used'] is not None or not permit['at'] <= at < permit['until_at']:
        return None
    return permit


def _locate_high_run(db, case):
    """The established fact: the later commission issuance driven by the push."""
    push = one(db, 'SELECT * FROM control_changes WHERE id=? AND object=?',
               (case['push'], case['upstream']))
    if not push:
        return None
    run = one(
        db,
        'SELECT * FROM commission_runs WHERE input_object=? AND target_object=? '
        'AND input_revision=? AND branch=? ORDER BY id DESC LIMIT 1',
        (case['upstream'], case['target'], push['revision'] + 1, 'high'),
    )
    if not run:
        return None
    outcome = one(db, 'SELECT * FROM maintenance_outcomes WHERE change_id=?', (run['id'],))
    if not outcome:
        return None
    return push, run, outcome


def _frozen(db, object_id, expected_revision):
    obj = one(db, 'SELECT * FROM control_objects WHERE id=?', (object_id,))
    return obj if obj and obj['revision'] == expected_revision else None


def _file(db, x):
    if x['contract'] not in CONTRACTS:
        return _denied('undo_contract_denied')
    if one(db, 'SELECT 1 FROM undo_cases WHERE id=?', (x['id'],)):
        return _denied('undo_case_exists')
    upstream = one(db, 'SELECT * FROM control_objects WHERE id=?', (x['upstream'],))
    target = one(db, 'SELECT * FROM control_objects WHERE id=?', (x['target'],))
    if not upstream or not target or upstream['id'] == target['id']:
        return _denied('undo_scope_denied')
    located = _locate_high_run(db, {'push': x['push'], 'upstream': x['upstream'], 'target': x['target']})
    if not located:
        return _denied('undo_fact_denied')
    push, run, outcome = located
    # Only the original conditional device, still on the push's last effective
    # revision, may be the target of this undo case.
    high_change = one(db, 'SELECT * FROM control_changes WHERE id=?', (run['id'],))
    if not high_change or high_change['after_value'] != run['on_high'] or \
            target['revision'] != high_change['revision'] + 1 or \
            one(db, 'SELECT 1 FROM control_changes WHERE object=? AND revision>=? AND id!=?',
                (target['id'], high_change['revision'] + 1, run['id'])):
        return _denied('undo_target_drifted')
    if upstream['revision'] != x['upstream_revision'] or target['revision'] != x['target_revision']:
        return _denied('undo_revision_denied')
    if not _valid_permit(db, x['upstream_permit'], upstream['id'], x['operator'], x['at']):
        return _denied('undo_permit_denied')
    target_permit = None
    if x['contract'] == 'rule':
        target_permit = _valid_permit(db, x['target_permit'], target['id'], x['operator'], x['at'])
        if not target_permit:
            return _denied('undo_permit_denied')
    db.execute(
        'INSERT INTO undo_cases VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (x['id'], upstream['id'], push['id'], target['id'], upstream['revision'],
         target['revision'], x['contract'], x['upstream_permit'], x.get('target_permit'),
         x['operator'], 'filed', run['id'], None, x['at'], None, None, None),
    )
    return {'decision': 'undo_filed', 'case': x['id'], 'contract': x['contract'],
            'high_run': run['id'], 'upstream_revision': upstream['revision'],
            'target_revision': target['revision']}


def _approve(db, x):
    case = one(db, 'SELECT * FROM undo_cases WHERE id=?', (x['id'],))
    if not case:
        return _denied('undo_case_unknown')
    if case['state'] != 'filed':
        return _denied('undo_state_denied')
    # Re-validate frozen revisions against the current device state at approval.
    if not _frozen(db, case['upstream_object'], case['upstream_revision']) or \
            not _frozen(db, case['target_object'], case['target_revision']):
        db.execute("UPDATE undo_cases SET state='rereview_required' WHERE id=?", (case['id'],))
        return _denied('undo_rereview_required')
    if not _valid_permit(db, case['upstream_permit'], case['upstream_object'], case['operator'], x['at']):
        return _denied('undo_permit_denied')
    if case['contract'] == 'rule' and \
            not _valid_permit(db, case['target_permit'], case['target_object'], case['operator'], x['at']):
        return _denied('undo_permit_denied')
    db.execute('UPDATE undo_cases SET state=?, approved_at=? WHERE id=?',
               ('approved', x['at'], case['id']))
    return {'decision': 'undo_approved', 'case': case['id']}


def _guard_execution(db, case, at, planned):
    """Every affected item must still be at its frozen revision and authorized,
    and every planned new setting must be within the object's bounded range.
    Checked before any write so a blocked case never writes a single item."""
    upstream = _frozen(db, case['upstream_object'], case['upstream_revision'])
    target = _frozen(db, case['target_object'], case['target_revision'])
    if not upstream or not target:
        return None
    if not _valid_permit(db, case['upstream_permit'], upstream['id'], case['operator'], at):
        return None
    if case['contract'] == 'rule' and \
            not _valid_permit(db, case['target_permit'], target['id'], case['operator'], at):
        return None
    for obj, value in ((upstream, planned[0]), (target, planned[1])):
        if value is not None and not 0 <= value <= obj['limit_value']:
            return None
    return upstream, target


def _adjust(db, x):
    case = one(db, 'SELECT * FROM undo_cases WHERE id=?', (x['id'],))
    if not case:
        return _denied('undo_case_unknown')
    if case['state'] != 'approved':
        return _denied('undo_state_denied')
    push, run, _ = _locate_high_run(db, {'push': case['upstream_push'],
                                         'upstream': case['upstream_object'],
                                         'target': case['target_object']})
    if not push or not run:
        return _denied('undo_fact_denied')
    # New real setting change: compensate x back to the push's original before value.
    x_value = push['before_value']
    y_value = None
    if case['contract'] == 'rule':
        # Re-apply the confirmed conditional rule to the compensated x value.
        y_value = run['on_low'] if x_value < run['threshold'] else run['on_high']
    # All affected items must be frozen, authorized and in range before any write.
    guarded = _guard_execution(db, case, x['at'], (x_value, y_value))
    if not guarded:
        # A real move on any affected item blocks the whole case: no item writes.
        db.execute("UPDATE undo_cases SET state='rereview_required' WHERE id=?", (case['id'],))
        return _denied('undo_rereview_required')
    upstream, target = guarded
    x_change = x['id'] + ':x'
    x_result = controls.handle(db, {
        'op': 'set', 'id': x_change, 'object': upstream['id'],
        'permit': case['upstream_permit'], 'operator': case['operator'],
        'at': x['at'], 'revision': upstream['revision'], 'value': x_value,
    })
    if x_result['decision'] != 'control_changed':
        return _denied('undo_adjust_denied', reason=x_result['decision'])
    db.execute('INSERT INTO undo_adjustments VALUES(?,?,?,?,?,?)',
               (case['id'], upstream['id'], x_change, x['at'],
                upstream['value'], x_result['value']))
    y_change = None
    if case['contract'] == 'rule':
        y_change = x['id'] + ':y'
        y_result = controls.handle(db, {
            'op': 'set', 'id': y_change, 'object': target['id'],
            'permit': case['target_permit'], 'operator': case['operator'],
            'at': x['at'], 'revision': target['revision'], 'value': y_value,
        })
        if y_result['decision'] != 'control_changed':
            # Cannot happen after the preflight; fail closed and roll everything back.
            raise RuntimeError('undo target change failed after upstream compensation')
        db.execute('INSERT INTO undo_adjustments VALUES(?,?,?,?,?,?)',
                   (case['id'], target['id'], y_change, x['at'],
                    target['value'], y_result['value']))
    else:
        # Preserve contract: y stays at its verified value. Keep the old reading
        # and mark that it came from the original x revision.
        old_outcome = one(db, 'SELECT * FROM maintenance_outcomes WHERE change_id=?',
                          (case['high_run'],))
        db.execute('INSERT INTO undo_retained_readings VALUES(?,?,?,?,?)',
                   (case['id'], target['id'], old_outcome['id'],
                    case['target_revision'], x['at']))
    db.execute("UPDATE undo_cases SET state='adjusted', adjusted_at=? WHERE id=?",
               (x['at'], case['id']))
    return {'decision': 'undo_adjusted', 'case': case['id'],
            'upstream_value': x_result['value'],
            'target_value': y_result['value'] if y_change else target['value'],
            'target_change': y_change}


def _verify(db, x):
    case = one(db, 'SELECT * FROM undo_cases WHERE id=?', (x['id'],))
    if not case:
        return _denied('undo_case_unknown')
    if case['state'] != 'adjusted':
        return _denied('undo_state_denied')
    if case['contract'] == 'rule':
        target_change = one(
            db, 'SELECT * FROM undo_adjustments WHERE case_id=? AND object=?',
            (case['id'], case['target_object']))
        if not target_change:
            return _denied('undo_adjust_denied')
        change_id, object_id, expected = (target_change['change_id'],
                                          case['target_object'],
                                          target_change['after_value'])
    else:
        change = one(db, 'SELECT * FROM undo_adjustments WHERE case_id=? AND object=?',
                     (case['id'], case['upstream_object']))
        change_id, object_id, expected = (change['change_id'],
                                          case['upstream_object'],
                                          change['after_value'])
    # The reading must be a fresh observation that arrived after this change.
    reading = maintenance.fresh_reading(db, x['reading'], change_id, object_id, expected, x['at'])
    if not reading:
        return _denied('undo_reading_denied')
    outcome = maintenance.record_outcome(db, {
        'op': 'outcome', 'id': x['id'] + ':outcome', 'change': change_id,
        'value': expected, 'inspector': x['inspector'], 'at': x['at'],
    })
    if outcome['decision'] != 'maintenance_verified':
        return _denied('undo_reading_denied', reason=outcome['decision'])
    db.execute('UPDATE undo_cases SET state=?, verified_at=?, target_outcome=? WHERE id=?',
               ('verified', x['at'], x['id'] + ':outcome', case['id']))
    return {'decision': 'undo_verified', 'case': case['id'], 'change': change_id,
            'reading': x['reading'], 'value': expected}


def handle(db, x):
    op = x['op']
    if op == 'file':
        return _file(db, x)
    if op == 'approve':
        return _approve(db, x)
    if op == 'adjust':
        return _adjust(db, x)
    if op == 'verify':
        return _verify(db, x)
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'undo', command, handle)
