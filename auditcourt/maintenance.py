"""Approve individual local maintenance actions against received observations."""
from .store import act, one


def fresh_reading(db, reading_event, change_id, object_id, expected_value, at):
    """A field reading can only evidence the state observed after its own change.

    The observation must exist, name the same object, have been received after
    the change was actually applied, and be new enough to be used at ``at``.
    It must not be a replayed ledger record substituted for a fresh observation.
    """
    event = one(db, 'SELECT * FROM audit_events WHERE id=?', (reading_event,))
    change = one(db, 'SELECT * FROM control_changes WHERE id=?', (change_id,))
    if not event or not change or event['object_uid'] != object_id:
        return None
    if event['received_at'] <= change['at'] or event['received_at'] > at:
        return None
    if expected_value != change['after_value']:
        return None
    return {'event': event, 'change': change}


def record_outcome(db, x):
    """Record one independent inspector reading against one actual change."""
    change = one(db, 'SELECT * FROM control_changes WHERE id=?', (x['change'],))
    if not change or change['at'] > x['at'] or x['value'] != change['after_value'] or not x['inspector'] or change['operator'] == x['inspector']:
        return {'decision': 'maintenance_outcome_denied'}
    if one(db, 'SELECT 1 FROM maintenance_outcomes WHERE id=? OR change_id=?', (x['id'], x['change'])):
        return {'decision': 'maintenance_outcome_exists'}
    db.execute('INSERT INTO maintenance_outcomes VALUES(?,?,?,?)', (x['id'], x['change'], x['inspector'], x['at']))
    return {'decision': 'maintenance_verified', 'value': x['value']}


def handle(db, x):
    op, key = x['op'], x['id']
    if op == 'approve':
        evidence = one(db, 'SELECT * FROM audit_events WHERE id=?', (x['evidence'],))
        control = one(db, 'SELECT * FROM control_objects WHERE id=?', (x['object'],))
        if not control or not evidence or evidence['object_uid'] != x['object'] or evidence['received_at'] > x['at']:
            return {'decision': 'maintenance_evidence_denied'}
        if not x['operator'] or x['at'] >= x['until'] or one(db, 'SELECT 1 FROM maintenance_approvals WHERE id=?', (key,)):
            return {'decision': 'maintenance_approval_denied'}
        db.execute('INSERT INTO maintenance_approvals VALUES(?,?,?,?,?,?,NULL)', (key, x['object'], x['operator'], evidence['id'], x['at'], x['until']))
        return {'decision': 'maintenance_approved', 'evidence': evidence['id']}
    if op == 'outcome':
        return record_outcome(db, x)
    return {'decision': 'unknown_operation'}


def run(db, command):
    return act(db, 'maintenance', command, handle)
