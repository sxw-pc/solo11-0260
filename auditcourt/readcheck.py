"""Issue release-check receipts for observed presentation and routing values.

``contract``
    Sign a release contract.  A ``site`` contract is the full-site publication
    contract: both clients share one blue-to-green switch, the actual fence
    ``f`` is only known to lie inside an allowed window, and a client reading at
    tick ``t`` is served blue when ``t < f`` and green otherwise.  A ``trial``
    contract is the separate isolated-trial contract: each client's route is
    pinned before its read request and the pin serves only the named trial
    reads.

``assess``
    Re-evaluate a signed contract from observations recorded for that
    rehearsal.  For a site contract the result must hold for every permitted
    switch axis, not merely one axis that happens to work for all clients.  For
    a trial contract only the pre-signed pins on the named reads are checked.
    A passing assessment persists its tickets: one site ticket, or one
    restricted ticket per named trial read.

``receipt``
    Re-read a ticket or assessment by event id.  It returns the decision and
    evidence exactly as they stood when it was issued; later observations are
    realised only by a new assessment with a new event id.

``assess_display``
    The original display-only check, preserved unchanged.  It asks only whether
    every required client saw the expected display, makes no route-identity
    claim, and issues no publication ticket.  An ``assess`` call without a
    ``contract`` also keeps this old behaviour.

Decision values
    ``read_check_pending``   not enough shared-axis evidence to underwrite yet
    ``read_check_passed``    contract underwritten; ticket(s) persisted
    ``read_check_blocked``   recorded evidence contradicts the contract
"""
import json

from .store import act, many, one


def _seq(db):
    return one(db, 'SELECT COALESCE(MAX(seq),0)+1 n FROM events')['n']


def _ticket(row):
    return {'ticket': row['id'], 'contract': row['contract_id'], 'kind': row['kind'],
            'scope': row['scope'], 'client': row['client'], 'route': row['route'],
            'revision': row['revision'], 'observation': row['observation'],
            'decision': row['decision'], 'observations': json.loads(row['evidence'])}


def _client_reads(db, rehearsal, clients):
    """Actual display reads of this rehearsal, deduplicated by seat and read."""
    rows = many(db, "SELECT * FROM published_reads WHERE rehearsal=? AND scope='display' ORDER BY tick,id",
                (rehearsal,))
    unique = {}
    for row in rows:
        if row['client'] not in clients:
            continue
        key = (row['client'], row['tick'], row['display'], row['versions'])
        unique.setdefault(key, row)
    return sorted(unique.values(), key=lambda row: (row['tick'], row['id']))


def _shared_rows(db, contract):
    """Captured shared-axis routing receipts for this rehearsal and axis."""
    return many(db, "SELECT * FROM published_reads WHERE rehearsal=? AND scope='shared' AND axis=? ORDER BY tick,id",
                (contract['rehearsal'], contract['axis']))


def _fence_window(db, contract):
    """Narrow the contract window using captured shared-axis routing receipts.

    A blue receipt at tick ``t`` proves ``f > t``; a green receipt proves
    ``f <= t``.  Receipts on the same axis are mutually exclusive when a blue
    receipt sits at or after a green receipt: no single fence can satisfy both.
    Trial pins are isolated from the shared axis and never narrow this window.
    """
    lo, hi = contract['window_lo'], contract['window_hi']
    rows = _shared_rows(db, contract)
    contradictions = []
    green = [row for row in rows if row['route'] == 'green']
    blue = [row for row in rows if row['route'] == 'blue']
    for b in blue:
        for g in green:
            if g['tick'] <= b['tick']:
                contradictions.append(sorted([b['id'], g['id']]))
    for row in blue:
        lo = max(lo, row['tick'] + 1)
    for row in green:
        hi = min(hi, row['tick'])
    return lo, hi, rows, contradictions


def _read_conflict(reads, clients, fences, target):
    """Name a recorded read that fails the target revision on a permitted axis."""
    for fence in fences:
        for client in clients:
            for row in reads:
                if row['client'] != client:
                    continue
                served = 'green' if row['tick'] >= fence else 'blue'
                versions = json.loads(row['versions'])
                if versions.get(served) != target:
                    return {'read': row['id'], 'client': client, 'tick': row['tick'],
                            'display': row['display'], 'fence': fence, 'served_route': served,
                            'served_revision': versions.get(served), 'target_revision': target}
    return None


def _site(db, contract):
    target = contract['target_revision']
    clients = json.loads(contract['clients'])
    reads = _client_reads(db, contract['rehearsal'], clients)
    reads_by_client = {client: [r['id'] for r in reads if r['client'] == client] for client in clients}
    observations = {
        'contract': contract['id'], 'kind': 'site', 'claim': 'site_release',
        'target_revision': target, 'expected_display': contract['expected_display'],
        'reads': [r['id'] for r in reads], 'reads_by_client': reads_by_client,
        'missing_clients': sorted(set(clients) - {r['client'] for r in reads}),
        'window': {'lo': contract['window_lo'], 'hi': contract['window_hi']},
    }
    if observations['missing_clients']:
        return 'read_check_pending', observations, None
    malformed = [r['id'] for r in reads if r['display'] != contract['expected_display']]
    if malformed:
        observations['failure'] = {'kind': 'presentation_mismatch', 'reads': malformed}
        return 'read_check_blocked', observations, None
    lo, hi, shared, contradictions = _fence_window(db, contract)
    observations['window'] = {'lo': lo, 'hi': hi}
    observations['shared_receipts'] = [r['id'] for r in shared]
    if contradictions:
        observations['contradictory_receipts'] = contradictions
        observations['failure'] = {'kind': 'contradictory_shared_axis', 'reads': contradictions[0]}
        return 'read_check_blocked', observations, None
    if lo > hi:
        observations['failure'] = {'kind': 'empty_permitted_window', 'window': {'lo': lo, 'hi': hi}}
        return 'read_check_blocked', observations, None
    # Rebuild every fence at which each seat's actual reads serve the target
    # revision, then intersect the seats.  A non-empty intersection is not
    # enough: the contract must hold on every permitted axis.
    permitted = list(range(lo, hi + 1))
    feasible = {}
    for client in clients:
        ok = []
        for fence in permitted:
            if all(json.loads(r['versions']).get('green' if r['tick'] >= fence else 'blue') == target
                   for r in reads if r['client'] == client):
                ok.append(fence)
        feasible[client] = ok
    observations['per_client_axes'] = feasible
    common = sorted(set.intersection(*(set(axes) for axes in feasible.values())))
    observations['common_axes'] = common
    uncovered = sorted(set(permitted) - set(common))
    if uncovered:
        failure = {'kind': 'permitted_axes_uncovered', 'permitted_fences': uncovered,
                   'conflict': _read_conflict(reads, sorted(clients), uncovered, target)}
        if not common:
            failure['kind'] = 'no_common_successful_axis'
        observations['failed_fences'] = [{'fence': f, 'clients': [c for c in clients
                                                                   if f not in feasible[c]]}
                                         for f in uncovered]
        observations['failure'] = failure
        # If some common axis exists, further shared-axis receipts may still
        # narrow the window to it.  Without one, no narrowing can help.
        return ('read_check_pending' if common else 'read_check_blocked'), observations, None
    observations['window'] = {'lo': lo, 'hi': hi, 'axes': permitted}
    return 'read_check_passed', observations, None


def _trial(db, contract):
    target = contract['target_revision']
    pins = json.loads(contract['pins'])
    reads = many(db, "SELECT * FROM published_reads WHERE rehearsal=? AND scope='trial' AND contract_id=? ORDER BY id",
                 (contract['rehearsal'], contract['id']))
    observations = {
        'contract': contract['id'], 'kind': 'trial', 'claim': 'isolated_trial',
        'target_revision': target, 'expected_display': contract['expected_display'],
        'reads': [r['id'] for r in reads],
        'missing_clients': sorted(set(pins) - {r['client'] for r in reads}),
        'pins': pins,
    }
    if observations['missing_clients']:
        return 'read_check_pending', observations, None
    tickets = []
    for client in sorted(pins):
        pin = pins[client]
        matching = [r for r in reads if r['client'] == client and r['tick'] == pin['tick']
                    and r['route'] == pin['route'] and r['revision'] == target]
        if not matching:
            actual = next(({'read': r['id'], 'tick': r['tick'], 'route': r['route'],
                            'revision': r['revision']} for r in reads if r['client'] == client), None)
            observations['failure'] = {'kind': 'trial_read_off_target', 'client': client,
                                       'pin': pin, 'actual': actual}
            return 'read_check_blocked', observations, None
        pinned = {'read': matching[0]['id'], 'client': client, 'tick': pin['tick'],
                  'route': pin['route'], 'revision': target, 'pin_fixed_before_read': True}
        tickets.append({'id': f"{contract['id']}:{client}", 'scope': 'trial',
                        'client': client, 'route': pin['route'], 'revision': target,
                        'observation': matching[0]['id'], 'pinned': pinned})
    observations['tickets'] = [{'client': t['client'], 'route': t['route'],
                                'revision': t['revision'], 'observation': t['observation']}
                               for t in tickets]
    return 'read_check_passed', observations, tickets


def _display_only(db, event):
    rows = many(db, 'SELECT * FROM published_reads WHERE rehearsal=? AND scope=? ORDER BY tick,id',
                (event['rehearsal'], 'display'))
    matches = [row for row in rows
               if row['client'] in event['required_clients'] and row['display'] == event['expected_display']]
    covered = {row['client'] for row in matches}
    missing = sorted(set(event['required_clients']) - covered)
    result = {'reads': [row['id'] for row in matches], 'missing_clients': missing}
    decision = 'read_check_passed' if event['required_clients'] and not missing else 'read_check_pending'
    db.execute('INSERT INTO read_decisions VALUES(?,?,?,?)', (
        event['event_id'], event['rehearsal'], decision, json.dumps(result, sort_keys=True)))
    return {'decision': decision, 'observations': result}


def _persist_tickets(db, event, contract, decision, observations, passed):
    if contract['kind'] == 'site':
        passed = [{'id': event['event_id'], 'scope': 'site', 'client': None, 'route': None,
                   'revision': contract['target_revision'], 'observation': None}]
    issued = []
    for t in passed:
        evidence = json.dumps({'assessment': event['event_id'], 'decision': decision,
                               'contract': contract['id'], 'observations': observations,
                               'pinned': t.get('pinned')}, sort_keys=True)
        ticket_id = t['id'] if t['scope'] == 'site' else f"{event['event_id']}:{t['client']}"
        db.execute('INSERT INTO read_tickets VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            ticket_id, event['event_id'], contract['id'], contract['rehearsal'], contract['kind'],
            t['scope'], t['client'], t['route'], t['revision'], t['observation'],
            decision, evidence, _seq(db)))
        issued.append({'id': ticket_id, 'scope': t['scope'], 'client': t['client'],
                       'route': t['route'], 'revision': t['revision'],
                       'observation': t['observation']})
    return issued


def handle(db, event):
    op = {'sign': 'contract', 'sign_contract': 'contract', 'load': 'receipt',
          'get_receipt': 'receipt', 'evaluate': 'assess'}.get(event['op'], event['op'])
    contract_id = event.get('id') or event['event_id']

    if op == 'receipt':
        # A site ticket is keyed by the assessment event id; trial tickets are
        # grouped by it.  Either way the stored evidence is an immutable
        # snapshot from issue time.
        ticket = one(db, 'SELECT * FROM read_tickets WHERE id=?', (event['id'],))
        if ticket:
            return _ticket(ticket)
        group = many(db, 'SELECT * FROM read_tickets WHERE assessment=? ORDER BY id', (event['id'],))
        if group:
            return {'decision': group[0]['decision'], 'assessment': event['id'],
                    'tickets': [_ticket(row) for row in group],
                    'observations': json.loads(group[0]['evidence'])}
        receipt = one(db, 'SELECT * FROM read_decisions WHERE id=?', (event['id'],))
        if not receipt:
            return {'decision': 'receipt_missing'}
        return {'decision': receipt['decision'], 'observations': json.loads(receipt['observations'])}

    if op == 'contract':
        if one(db, 'SELECT 1 FROM read_contracts WHERE id=?', (contract_id,)):
            return {'decision': 'contract_already_signed'}
        if one(db, 'SELECT 1 FROM read_contracts WHERE rehearsal=? AND kind=?',
               (event.get('rehearsal'), event.get('kind'))):
            return {'decision': 'contract_already_signed'}
        kind = event.get('kind')
        clients = event.get('clients') or []
        if kind not in ('site', 'trial') or not event.get('rehearsal') \
                or not event.get('target_revision') or len(clients) < 2:
            return {'decision': 'invalid_contract'}
        pins = event.get('pins') or {}
        named = event.get('named_reads') or []
        if kind == 'site':
            if pins or not event.get('axis') or not isinstance(event.get('window_lo'), int) \
                    or not isinstance(event.get('window_hi'), int) \
                    or event['window_lo'] > event['window_hi']:
                return {'decision': 'invalid_contract'}
        else:
            if set(pins) != set(clients) \
                    or any(not isinstance(p.get('tick'), int) or p['tick'] < 0
                           or p.get('route') not in ('blue', 'green') for p in pins.values()):
                return {'decision': 'invalid_contract'}
            if len(named) != len(clients) or {n.get('client') for n in named} != set(clients) \
                    or any(n.get('route') not in ('blue', 'green') or not isinstance(n.get('tick'), int)
                           or pins[n['client']].get('route') != n['route']
                           or pins[n['client']].get('tick') != n['tick'] for n in named):
                return {'decision': 'invalid_contract'}
        db.execute('INSERT INTO read_contracts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (
            contract_id, event['rehearsal'], kind, event['target_revision'],
            event.get('expected_display', 'ready'), json.dumps(sorted(clients)),
            event.get('window_lo'), event.get('window_hi'), event.get('axis'),
            json.dumps(pins, sort_keys=True), json.dumps(named, sort_keys=True), _seq(db)))
        return {'decision': 'contract_signed', 'contract': contract_id, 'kind': kind}

    if op == 'assess':
        if 'contract' not in event:
            return _display_only(db, event)
        contract = one(db, 'SELECT * FROM read_contracts WHERE id=?', (event['contract'],))
        if not contract:
            return {'decision': 'contract_missing'}
        if contract['signed_seq'] >= _seq(db):
            return {'decision': 'contract_not_yet_signed'}
        if contract['kind'] == 'site':
            decision, observations, passed = _site(db, contract)
        else:
            decision, observations, passed = _trial(db, contract)
        db.execute('INSERT INTO read_decisions VALUES(?,?,?,?)', (
            event['event_id'], contract['rehearsal'], decision,
            json.dumps(observations, sort_keys=True)))
        result = {'decision': decision, 'observations': observations}
        if decision == 'read_check_passed':
            result['tickets'] = _persist_tickets(db, event, contract, decision, observations, passed)
        return result

    if op == 'assess_display':
        return _display_only(db, event)

    return {'decision': 'unknown_operation'}


def run(db, event):
    return act(db, 'readcheck', event, handle)
