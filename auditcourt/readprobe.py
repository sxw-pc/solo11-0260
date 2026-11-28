"""Ingest observations from the local publication-read simulator.

Three observation kinds share this entry point:

* ``display`` reads are the original simulator samples.  They record what a
  named client displayed at a tick together with the route version map that
  was instrumented at that read.
* ``shared`` reads are shared-axis routing receipts: one sample of the single
  blue-to-green switch that is not attributed to any client.  A receipt carries
  the route the axis actually served, the revision that route carried, and the
  tick.  Only these receipts can narrow the unknown fence.
* ``trial`` reads are named-client reads taken under a route pin that the
  client authorized in advance.  They serve only the named trial reads and
  never narrow the shared fence.

Every write needs its captured evidence event, must match its digest and
object, and the payload itself binds the rehearsal and (for client reads) the
client.  A display that happens to match is not evidence that the target
revision was served; the recorded route map or routing receipt is.  A route
map records the revision each route carried at that read: a ``ready`` display
over blue r1 and green r2 is not evidence that the target revision r2 was
served at a tick that actually read blue.
"""
import hashlib
import json

from .store import act, one


def _captured(db, event, payload):
    versions = payload.get('versions')
    if not isinstance(versions, dict) or not versions:
        return None
    if not all(isinstance(k, str) and k and isinstance(v, str) and v
               for k, v in versions.items()):
        return None
    if payload.get('route') is not None and versions.get(payload['route']) != payload.get('revision'):
        return None
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    model_digest = hashlib.sha256(encoded.encode()).hexdigest()
    pulled = one(db, "SELECT * FROM audit_events WHERE id=? AND state='accepted'", (event['evidence'],))
    if not pulled or (pulled['digest'], pulled['object_uid']) != (model_digest, event['id']):
        return None
    if event.get('rehearsal') not in (None, payload.get('rehearsal')):
        return None
    return pulled


def _signed_contract(db, contract_id, rehearsal, seq):
    contract = one(db, 'SELECT * FROM read_contracts WHERE id=?', (contract_id,))
    if not contract or contract['rehearsal'] != rehearsal or contract['signed_seq'] is None:
        return None
    # The pin must have been fixed before this read request.
    if contract['signed_seq'] >= seq:
        return None
    return contract


def _named_trial(db, payload, contract):
    named = json.loads(contract['named_reads'])
    return payload.get('revision') == contract['target_revision'] and any(
        payload.get('client') == n.get('client')
        and payload.get('tick') == n.get('tick')
        and payload.get('route') == n.get('route')
        for n in named)


def handle(db, event):
    if event['op'] != 'record':
        return {'decision': 'unknown_operation'}
    payload = event['payload']
    rehearsal = payload.get('rehearsal')
    scope = payload.get('scope', 'display')
    if scope not in ('display', 'shared', 'trial') or not rehearsal:
        return {'decision': 'invalid_read'}
    captured = _captured(db, event, payload)
    if not captured:
        return {'decision': 'read_evidence_missing'}
    if type(payload.get('tick')) is not int or payload['tick'] < 0:
        return {'decision': 'invalid_read'}
    if captured['at'] < payload['tick']:
        return {'decision': 'invalid_read'}
    if scope == 'display':
        if not payload.get('client') or not payload.get('display') or payload.get('route') is not None:
            return {'decision': 'invalid_read'}
        # One seat, one read: repeated evidence for the same display read is
        # the same observation, not a fresh sample.
        prior = one(db, 'SELECT * FROM published_reads WHERE rehearsal=? AND client=? AND tick=? AND scope=?',
                    (rehearsal, payload['client'], payload['tick'], scope))
        if prior:
            if (prior['display'], json.loads(prior['versions'])) == (payload['display'], payload['versions']):
                return {'decision': 'read_already_recorded', 'client': payload['client'],
                        'tick': payload['tick'], 'read': prior['id']}
            return {'decision': 'read_conflict'}
    elif scope == 'shared':
        if not payload.get('axis') or payload.get('route') not in ('blue', 'green') \
                or not payload.get('revision') or any(k in payload for k in ('client', 'contract', 'pin')):
            return {'decision': 'invalid_read'}
        # Two receipts for one axis and tick are the same observation; repeating
        # them identically adds nothing, and a different route contradicts.
        prior = one(db, 'SELECT * FROM published_reads WHERE rehearsal=? AND scope=? AND axis=? AND tick=?',
                    (rehearsal, scope, payload['axis'], payload['tick']))
        if prior:
            if (prior['route'], prior['revision']) == (payload['route'], payload['revision']):
                return {'decision': 'read_already_recorded', 'read': prior['id'],
                        'tick': payload['tick'], 'route': payload['route']}
            return {'decision': 'read_conflict'}
    else:
        if not payload.get('client') or not payload.get('axis') or not payload.get('revision') \
                or payload.get('route') not in ('blue', 'green') or not payload.get('contract'):
            return {'decision': 'invalid_read'}
        contract = _signed_contract(db, payload['contract'], rehearsal,
                                    one(db, 'SELECT COALESCE(MAX(seq),0)+1 n FROM events')['n'])
        if not contract or contract['kind'] != 'trial' or not _named_trial(db, payload, contract):
            return {'decision': 'trial_not_authorized'}
    if one(db, 'SELECT 1 FROM published_reads WHERE id=?', (event['id'],)):
        return {'decision': 'read_already_recorded'}
    db.execute('INSERT INTO published_reads VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (
        event['id'], rehearsal, payload.get('client', ''), payload['tick'],
        payload.get('display', ''), json.dumps(payload['versions'], sort_keys=True),
        event['evidence'], scope, payload.get('contract'), payload.get('route'),
        payload.get('revision'), payload.get('axis')))
    result = {'decision': 'read_recorded', 'tick': payload['tick'], 'scope': scope}
    if payload.get('client'):
        result['client'] = payload['client']
    if payload.get('route'):
        result['route'] = payload['route']
        result['revision'] = payload['revision']
    return result


def run(db, event):
    return act(db, 'readprobe', event, handle)
