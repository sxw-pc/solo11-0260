"""Merge recorded desk signoffs into center boards under a signed contract.

A center acceptance application may only cite signoffs that actually exist
in desk_signoffs together with the read values they recorded; the recorded
preconditions are never rewritten while importing.  The approving authority
picks the contract and the priority order before issuance:

- shared: every cited disposition acts on the one center board.  Each
  accepted disposition needs a complete legal serial witness that replays
  its recorded read value and keeps the order already signed on the same
  desk.  When the whole batch cannot be honored, the largest fulfillable
  sub-batch is accepted; ties are broken by the signed priority order and
  the rest are filed as named objections.
- isolated: each desk is replayed inside its own center namespace, so
  same-named flags of different desks never mix on one public board.
"""
import json
from itertools import combinations

from . import flags, signoff
from .store import act, one

FLAGS = ('x', 'y', 'z')
MAX_BATCH = 8
SHARED_BOARD = 'center'
ISOLATED_PREFIX = 'center:'
OVERRIDE_FIELDS = ('expected', 'observed', 'prerequisite', 'disposition', 'overrides')


def _simulate(ordered):
    """Replay ordered signoffs from an all-zero board; None if a read fails."""
    board = {}
    for s in ordered:
        if board.get(s['prerequisite'], 0) != s['observed']:
            return None
        board[s['disposition']] = 1
    return board


def _witness(subset, rank):
    """One serial witness for the subset, or (None, None) if none exists.

    The witness replays every recorded read value one by one and keeps the
    order already signed on the same desk.  Candidate orders are tried in
    priority order so the result is deterministic.
    """
    n = len(subset)
    preds = [set() for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if subset[j]['desk'] == subset[i]['desk'] and subset[j]['seq'] < subset[i]['seq']:
                preds[i].add(j)
    order = sorted(range(n), key=lambda i: rank[subset[i]['id']])
    memo = set()

    def dfs(remaining, board):
        if not remaining:
            return []
        key = (remaining, board)
        if key in memo:
            return None
        state = dict(board)
        for i in order:
            if i not in remaining or preds[i] & remaining:
                continue
            s = subset[i]
            if state.get(s['prerequisite'], 0) != s['observed']:
                continue
            follow = dict(state)
            follow[s['disposition']] = 1
            rest = dfs(remaining - {i}, tuple(sorted(follow.items())))
            if rest is not None:
                return [i] + rest
        memo.add(key)
        return None

    picked = dfs(frozenset(range(n)), ())
    if picked is None:
        return None, None
    ordered = [subset[i] for i in picked]
    return ordered, _simulate(ordered)


def _shared_plan(members, priority):
    """Largest sub-batch with a legal serial witness; priority breaks ties."""
    rank = {sid: i for i, sid in enumerate(priority)}
    for size in range(len(members), 0, -1):
        best = None
        for combo in combinations(range(len(members)), size):
            subset = [members[i] for i in combo]
            ordered, board = _witness(subset, rank)
            if ordered is None:
                continue
            key = tuple(sorted(rank[s['id']] for s in subset))
            if best is None or key < best[0]:
                best = (key, ordered, board)
        if best is not None:
            return best[1], best[2]
    return [], {}


def _isolated_plan(members, priority):
    """Replay each desk in its own center namespace, local order first."""
    rank = {sid: i for i, sid in enumerate(priority)}
    desks = {}
    for s in members:
        desks.setdefault(s['desk'], []).append(s)
    witness, objected, boards = [], [], {}
    for desk in sorted(desks, key=lambda d: min(rank[s['id']] for s in desks[d])):
        board, kept = {}, []
        for s in sorted(desks[desk], key=lambda s: s['seq']):
            if board.get(s['prerequisite'], 0) != s['observed']:
                objected.append(s)
                continue
            board[s['disposition']] = 1
            kept.append(s)
            witness.append((ISOLATED_PREFIX + desk, s))
        if kept:
            boards[ISOLATED_PREFIX + desk] = (board, kept)
    return witness, objected, boards


def handle(db, command):
    if command['op'] != 'apply':
        return {'decision': 'unknown_operation'}
    contract = command.get('contract')
    if contract not in ('shared', 'isolated'):
        return {'decision': 'merge_invalid_contract'}
    if any(field in command for field in OVERRIDE_FIELDS):
        return {'decision': 'merge_precondition_override'}
    key = command['id']
    if one(db, 'SELECT id FROM merge_batches WHERE id=?', (key,)):
        return {'decision': 'merge_exists'}
    ids = command.get('signoffs')
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BATCH or not all(isinstance(i, str) for i in ids):
        return {'decision': 'merge_batch_size'}
    if len(set(ids)) != len(ids):
        return {'decision': 'merge_duplicate_signoff'}
    members = []
    for sid in ids:
        row = signoff.stored(db, sid)
        if row is None:
            return {'decision': 'merge_unknown_signoff', 'signoff': sid}
        members.append(row)
    if any(s['prerequisite'] not in FLAGS or s['disposition'] not in FLAGS for s in members):
        return {'decision': 'merge_flag_unknown'}
    priority = command.get('priority')
    if not isinstance(priority, list) or not all(isinstance(p, str) for p in priority) or sorted(priority) != sorted(ids):
        return {'decision': 'merge_priority_mismatch'}
    if contract == 'shared':
        ordered, board = _shared_plan(members, priority)
        kept = {s['id'] for s in ordered}
        witness = [(SHARED_BOARD, s) for s in ordered]
        objections = [(s, 'no_serial_witness') for s in members if s['id'] not in kept]
        boards = {SHARED_BOARD: (board, ordered)} if ordered else {}
    else:
        witness, objected, boards = _isolated_plan(members, priority)
        objections = [(s, 'isolated_witness_failed') for s in objected]
    objections.sort(key=lambda pair: priority.index(pair[0]['id']))
    db.execute('INSERT INTO merge_batches VALUES(?,?,?,?)', (
        key, contract, json.dumps(priority), json.dumps(ids),
    ))
    for position, (board_name, s) in enumerate(witness):
        db.execute('INSERT INTO merge_accepted VALUES(?,?,?,?)', (key, s['id'], position, board_name))
    for s, reason in objections:
        db.execute('INSERT INTO merge_objections VALUES(?,?,?)', (key, s['id'], reason))
    published = {}
    for board_name, (board, kept) in boards.items():
        involved = sorted({f for s in kept for f in (s['prerequisite'], s['disposition'])})
        published[board_name] = {f: board.get(f, 0) for f in involved}
        for f in involved:
            flags.update(db, board_name, f, published[board_name][f])
    return {
        'decision': 'merge_applied',
        'contract': contract,
        'accepted': [s['id'] for _, s in witness],
        'objections': [{'signoff': s['id'], 'reason': reason} for s, reason in objections],
        'boards': published,
        'witness': [
            {'position': position, 'signoff': s['id'], 'board': board_name,
             'prerequisite': s['prerequisite'], 'observed': s['observed'],
             'disposition': s['disposition']}
            for position, (board_name, s) in enumerate(witness)
        ],
    }


def run(db, command):
    return act(db, 'desk_merge', command, handle)
