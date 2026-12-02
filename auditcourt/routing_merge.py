"""Merge two co-managed ordered routing tables under signed region grants.

The duty desk used to accept one whole ordered rule version
(:mod:`auditcourt.routing`): first matching ``site/severity/signal`` row wins
and the implicit default queue is ``desk``.  Two teams (the warehouse and the
heat-alarm班) circle overlapping field regions on that same table, so a plain
replacement lets one ordering silently decide the shared intersection.

This module adds *merge enablement*.  A merge application carries:

* ``old``      -- the table currently in force (the 旧版);
* ``proposed`` -- the candidate replacement table (提议版);
* ``contract.grants`` -- the two parties' signed field regions, the version
  each region adopts (``old``/``proposed``) and an explicit priority table that
  decides overlapping cells (the cross-region intersection).

The pipeline is deliberately split between a logical grid decision and a
deployable table:

1. signed regions are normalized onto a finite grid built from every declared
   explicit value per dimension plus one residual bucket (``OTHER``) standing
   for all unlisted values; each dimension has at most three explicit values;
2. every grid point gets a required destination from the priority-resolved
   grants, evaluated with the real :func:`auditcourt.routing.select` matcher;
3. an exhaustive search over the finite deployable alphabet (each field is a
   known constant or ``'*'``) finds an ordered list of at most ``max_rules``
   rows that reproduces the whole grid under first-match semantics;
4. the verified rows are atomically published as the next routing version and
   :mod:`auditcourt.triage` opens real tickets against them unchanged.

If no within-budget table exists -- the terminal accepts at most two explicit
rows -- the whole enablement is blocked: no routing version is written and a
recomputable conflict certificate with counterexamples is returned.
"""
import itertools
import json

from . import routing, triage
from .store import act

#: Sentinel grid coordinate for the residual "any other value" bucket.  It is
#: never emitted as a rule constant; ``'*'`` patterns are what cover a whole
#: residual class under the real matcher.
OTHER = '__other__'
#: The shift terminal's hard row budget (besides the implicit desk default).
TERMINAL_MAX_RULES = 2
#: Maximum number of explicit enumerated values allowed per dimension.
MAX_EXPLICIT_VALUES = 3
SOURCES = ('old', 'proposed')


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------

def rule_canonical(rule):
    """Stable JSON identity for a rule regardless of key insertion order."""
    return json.dumps(rule, sort_keys=True, ensure_ascii=False)


def cell_key(cell):
    return tuple(cell[field] for field in routing.FIELDS)


def rule_matches(rule, cell):
    """Mirror of ``routing.select``'s per-row predicate (same boundary)."""
    return all(rule[field] == '*' or rule[field] == cell[field] for field in routing.FIELDS)


def region_covers(region, cell):
    """Whether a normalized grant region covers a grid cell.

    A missing/empty dimension or an explicit ``'*'`` entry is unrestricted and
    therefore covers the residual bucket as well.
    """
    for field in routing.FIELDS:
        allowed = region.get(field)
        if not allowed or '*' in allowed:
            continue
        if cell[field] not in allowed:
            return False
    return True


def build_universe(old_rules, proposed_rules, grants):
    """Explicit value universe per dimension: rule constants + region values.

    Wildcards are not explicit values.  The grid appends one ``OTHER`` bucket
    per dimension so unlisted concrete values are represented.
    """
    universe = {field: set() for field in routing.FIELDS}
    for rules in (old_rules, proposed_rules):
        for rule in rules:
            for field in routing.FIELDS:
                value = rule[field]
                if value != '*':
                    universe[field].add(value)
    for grant in grants:
        for field, values in grant['region'].items():
            for value in values:
                if value != '*':
                    universe[field].add(value)
    return {field: sorted(universe[field]) for field in routing.FIELDS}


def build_grid(universe):
    """All grid cells: Cartesian product of explicit values plus OTHER."""
    choices = {field: list(universe[field]) + [OTHER] for field in routing.FIELDS}
    cells = []
    for values in itertools.product(*(choices[field] for field in routing.FIELDS)):
        cells.append(dict(zip(routing.FIELDS, values)))
    return cells


def check_mismatches(rules, cells, wanted):
    """Run the REAL first-match matcher on every grid cell.

    Returns the list of mismatches (empty means the table realizes the whole
    contract grid).  Each mismatch carries the concrete grid coordinates and
    the expected/actual queues.
    """
    mismatches = []
    for cell in cells:
        key = cell_key(cell)
        actual = routing.select(rules, cell)
        expected = wanted[key]
        if actual != expected:
            mismatches.append({'cell': dict(cell), 'expected': expected, 'actual': actual})
    return mismatches


def candidate_rules(universe):
    """Every deployable rule shape: per-field known constant or ``'*'``.

    Returns ``(rule_dict, pattern_tuple, destination)`` tuples in a stable
    enumeration order.  Destinations are enumerated lexicographically.
    """
    pattern_choices = [list(universe[field]) + ['*'] for field in routing.FIELDS]
    candidates = []
    for pattern in itertools.product(*pattern_choices):
        for destination in sorted(routing.DESTINATIONS):
            rule = {routing.FIELDS[i]: pattern[i] for i in range(3)}
            rule['destination'] = destination
            candidates.append((rule, pattern, destination))
    return candidates


def exhaustive_report(universe, cells, wanted, budget):
    """Enumerate every ordered rule list of length 0..budget and verify it.

    This is the recomputable completeness certificate for the row limit: the
    search alphabet is exactly the terminal's legal rule language over the
    finite grid universe, and verification uses the production matcher.
    """
    candidates = candidate_rules(universe)
    count_candidates = len(candidates)
    lists_checked = 0
    solutions = []
    for length in range(0, budget + 1):
        for combo in itertools.product(candidates, repeat=length):
            lists_checked += 1
            rules = [item[0] for item in combo]
            if not check_mismatches(rules, cells, wanted):
                solutions.append(rules)
    return {
        'budget': budget,
        'pattern_alphabet_per_dimension': {
            field: list(universe[field]) + ['*'] for field in routing.FIELDS},
        'candidate_rule_count': count_candidates,
        'ordered_lists_checked': lists_checked,
        'verified_solution_count': len(solutions),
        'solutions': solutions[:5],
    }


def find_rule_list(universe, cells, wanted, budget, authorized_keys=None,
                   source_rule_keys=None):
    """Find the smallest ordered list satisfying the grid within ``budget``.

    Among solutions at the minimum length, prefer rows literally taken from
    the application's old/proposed tables (auditable provenance), then the
    lexicographically smallest canonical list so replay results are stable.
    If ``authorized_keys`` is given, every generated row's grid box must stay
    inside the union of signed regions (no rule may absorb unauthorized
    grid points).
    """
    candidates = candidate_rules(universe)
    for length in range(0, budget + 1):
        best = None
        best_key = None
        for combo in itertools.product(candidates, repeat=length):
            rules = [item[0] for item in combo]
            if check_mismatches(rules, cells, wanted):
                continue
            if authorized_keys is not None:
                if any(not _box_within_authorization(rule, cells, authorized_keys)
                       for rule in rules):
                    continue
            reuse_penalty = 0
            if source_rule_keys is not None:
                reuse_penalty = sum(
                    1 for rule in rules if rule_canonical(rule) not in source_rule_keys)
            key = (reuse_penalty, tuple(rule_canonical(rule) for rule in rules))
            if best_key is None or key < best_key:
                best_key, best = key, rules
        if best is not None:
            return best
    return None


def _box_within_authorization(rule, cells, authorized_keys):
    for cell in cells:
        if rule_matches(rule, cell) and cell_key(cell) not in authorized_keys:
            return False
    return True


# ---------------------------------------------------------------------------
# Command parsing / normalization
# ---------------------------------------------------------------------------

def _denied(reason, **extra):
    result = {'decision': 'merge_application_denied', 'reason': reason}
    result.update(extra)
    return result


def parse_merge_command(command):
    """Validate a merge application and return ``(app, error_result)``."""
    if not isinstance(command, dict) or command.get('op') != 'merge_enable':
        return None, {'decision': 'unknown_operation'}
    scope = command.get('scope')
    if not isinstance(scope, str) or not scope:
        return None, _denied('scope_required')

    old = command.get('old')
    proposed = command.get('proposed')
    if not isinstance(old, dict) or not routing.valid_rules(old.get('rules')):
        return None, _denied('old_rules_invalid')
    if not isinstance(proposed, dict) or not routing.valid_rules(proposed.get('rules')):
        return None, _denied('proposed_rules_invalid')
    old_rules, proposed_rules = old['rules'], proposed['rules']

    contract = command.get('contract')
    if not isinstance(contract, dict):
        return None, _denied('contract_required')
    raw_grants = contract.get('grants')
    if not isinstance(raw_grants, list) or not raw_grants:
        return None, _denied('grants_required')

    grants = []
    seen_ids = set()
    for index, raw in enumerate(raw_grants):
        if not isinstance(raw, dict):
            return None, _denied('grant_invalid', index=index)
        grant_id = raw.get('id')
        party = raw.get('party')
        if not isinstance(grant_id, str) or not grant_id or grant_id in seen_ids:
            return None, _denied('grant_id_required_or_unique', index=index)
        if not isinstance(party, str) or not party:
            return None, _denied('grant_party_required', grant=grant_id)
        source = raw.get('source')
        if source not in SOURCES:
            return None, _denied('grant_source_required', grant=grant_id,
                                 allowed=list(SOURCES))
        priority = raw.get('priority', 0)
        if type(priority) is not int:
            return None, _denied('grant_priority_required_int', grant=grant_id)
        region = raw.get('region', {})
        if region is None:
            region = {}
        if not isinstance(region, dict) or any(field not in routing.FIELDS
                                               for field in region):
            return None, _denied('grant_region_fields_invalid', grant=grant_id)
        normalized_region = {}
        for field, values in region.items():
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list) or any(
                    not isinstance(value, str) or not value for value in values):
                return None, _denied('grant_region_values_invalid', grant=grant_id,
                                     field=field)
            explicit = {value for value in values if value != '*'}
            if len(explicit) > MAX_EXPLICIT_VALUES:
                return None, _denied('region_explicit_value_limit', grant=grant_id,
                                     field=field, limit=MAX_EXPLICIT_VALUES,
                                     observed=sorted(explicit))
            normalized_region[field] = list(values)
        seen_ids.add(grant_id)
        grants.append({
            'id': grant_id, 'party': party, 'priority': priority,
            'region': normalized_region, 'source': source, 'order': index,
        })

    fallback = contract.get('fallback', 'old')
    if fallback not in SOURCES:
        return None, _denied('contract_fallback_invalid', allowed=list(SOURCES))

    max_rules = command.get('max_rules', TERMINAL_MAX_RULES)
    if type(max_rules) is not int or not (1 <= max_rules <= TERMINAL_MAX_RULES):
        return None, _denied('max_rules_must_be_terminal_limit',
                             terminal_limit=TERMINAL_MAX_RULES)

    probes = command.get('probes', [])
    if probes is None:
        probes = []
    if not isinstance(probes, list):
        return None, _denied('probes_invalid')
    normalized_probes = []
    for index, probe in enumerate(probes):
        if not isinstance(probe, dict) or set(probe) != set(routing.FIELDS) or any(
                not isinstance(probe[field], str) or not probe[field]
                or probe[field] == '*' for field in routing.FIELDS):
            return None, _denied('probe_dimensions_invalid', index=index)
        normalized_probes.append({field: probe[field] for field in routing.FIELDS})

    app = {
        'scope': scope,
        'max_rules': max_rules,
        'old_rules': old_rules,
        'proposed_rules': proposed_rules,
        'contract': contract,
        'signer': contract.get('signer'),
        'kind': contract.get('kind'),
        'fallback': fallback,
        'grants': grants,
        'probes': normalized_probes,
    }
    return app, None


# ---------------------------------------------------------------------------
# Grid decision and conflict certificate
# ---------------------------------------------------------------------------

def resolve_grid(app):
    """Build the verified grid table and the priority/authorization ledger."""
    universe = build_universe(app['old_rules'], app['proposed_rules'], app['grants'])
    over_limit = {field: values for field, values in universe.items()
                  if len(values) > MAX_EXPLICIT_VALUES}
    cells = build_grid(universe)

    ordered_grants = sorted(app['grants'], key=lambda g: (-g['priority'], g['order']))
    priority_table = [{
        'rank': rank + 1,
        'grant': grant['id'],
        'party': grant['party'],
        'priority': grant['priority'],
        'source': grant['source'],
        'region': grant['region'],
        'covers': 'overlaps resolved by this priority order (higher rank wins)',
    } for rank, grant in enumerate(ordered_grants)]

    wanted = {}
    grid_rows = []
    authorized_keys = set()
    for cell in cells:
        winner = None
        for grant in ordered_grants:  # priority order => first covering wins
            if region_covers(grant['region'], cell):
                winner = grant
                break
        if winner is not None:
            authorized_keys.add(cell_key(cell))
            source_rules = app['old_rules'] if winner['source'] == 'old' \
                else app['proposed_rules']
            destination = routing.select(source_rules, cell)
            governed_by, source = winner['id'], winner['source']
        else:
            source_rules = app['old_rules'] if app['fallback'] == 'old' \
                else app['proposed_rules']
            destination = routing.select(source_rules, cell)
            governed_by, source = None, app['fallback']
        key = cell_key(cell)
        wanted[key] = destination
        grid_rows.append({
            'cell': dict(cell),
            'destination': destination,
            'governed_by': governed_by,
            'source_version': source,
        })
    return universe, cells, wanted, grid_rows, authorized_keys, priority_table, over_limit


def _concrete_counterexample(cell):
    """Render a grid cell as a real traffic tuple (residual -> sample value)."""
    sample = {'site': 'unnamed-site', 'severity': 'unnamed-severity',
              'signal': 'unnamed-signal'}
    return {field: (sample[field] if value == OTHER else value)
            for field, value in cell.items()}


def build_conflict_certificate(app, universe, cells, wanted):
    """Recomputable proof that the terminal budget cannot carry the contract."""
    budget = app['max_rules']
    exhaustive = exhaustive_report(universe, cells, wanted, budget)

    # The smallest table that DOES realize the grid (one extra row of budget)
    # is the minimal projection the contract logically needs.
    minimal = find_rule_list(universe, cells, wanted, budget + 1,
                             source_rule_keys={rule_canonical(r)
                                               for r in app['old_rules'] + app['proposed_rules']})
    minimal_projection = None
    pair_counterexamples = []
    if minimal is not None:
        mismatches = check_mismatches(minimal, cells, wanted)
        minimal_projection = {
            'rules': minimal,
            'rule_count': len(minimal),
            'grid_cells': len(cells),
            'grid_verified_with_real_matcher': not mismatches,
        }
        # Delete each row of the minimal projection in turn: every resulting
        # two-row (or shorter) ordering loses one irreducible region.  Keeping
        # the original order covers the canonical "specific row first" shape;
        # the exhaustive report above covers every other ordering/shape.
        for index, removed in enumerate(minimal):
            remaining = minimal[:index] + minimal[index + 1:]
            failures = check_mismatches(remaining, cells, wanted)
            first = failures[0] if failures else None
            pair_counterexamples.append({
                'removed_rule': removed,
                'remaining_rule_count': len(remaining),
                'first_mismatch': first,
                'concrete_traffic': _concrete_counterexample(first['cell']) if first else None,
                'failure_count': len(failures),
            })

    return {
        'type': 'two_row_limit_conflict' if budget == TERMINAL_MAX_RULES
        else 'rule_budget_conflict',
        'terminal_limit': budget,
        'grid_cells': len(cells),
        'exhaustive_search': exhaustive,
        'minimal_projection': minimal_projection,
        'row_deletion_counterexamples': pair_counterexamples,
        'proof_note': (
            'The exhaustive search enumerates every ordered list of at most '
            f'{budget} legal terminal rules over the explicit-value/'
            'wildcard alphabet and verifies each grid point with '
            'auditcourt.routing.select (first match, desk default). Zero '
            'solutions means no ordering within the row budget can route the '
            'signed regions. The minimal projection shows the extra row the '
            'contract requires; deleting any one row produces the listed '
            'misrouted grid point.'
        ),
    }


def project_probes(app, rules):
    """Pure projection of pending traffic under old/proposed/merged tables."""
    probes = []
    for probe in app['probes']:
        probes.append({
            'dimensions': probe,
            'old_destination': routing.select(app['old_rules'], probe),
            'proposed_destination': routing.select(app['proposed_rules'], probe),
            'merged_destination': routing.select(rules, probe),
        })
    return probes


def plan_merge(command):
    """Pure merge planning: validate, decide the grid, synthesize, verify.

    Returns an auditable result dict.  ``merge_enabled`` results carry the
    deployable ``rules``; the DB handler assigns the version and performs the
    live triage cross-check.  ``merge_undeployable`` results carry the conflict
    certificate and write nothing.
    """
    app, error = parse_merge_command(command)
    if error is not None:
        return error

    universe, cells, wanted, grid_rows, authorized_keys, priority_table, over_limit = resolve_grid(app)
    if over_limit:
        return _denied('region_explicit_value_limit',
                       limit=MAX_EXPLICIT_VALUES, explicit_values=over_limit)

    source_keys = {rule_canonical(rule)
                   for rule in app['old_rules'] + app['proposed_rules']}
    rules = find_rule_list(
        universe, cells, wanted, app['max_rules'],
        authorized_keys=authorized_keys, source_rule_keys=source_keys)

    if rules is None:
        certificate = build_conflict_certificate(app, universe, cells, wanted)
        return {
            'decision': 'merge_undeployable',
            'reason': 'contract_projection_exceeds_terminal_rule_limit',
            'scope': app['scope'],
            'signer': app['signer'],
            'kind': app['kind'],
            'max_rules': app['max_rules'],
            'universe': universe,
            'grid': grid_rows,
            'priority_table': priority_table,
            'proof': certificate,
            'deployed': False,
        }

    mismatches = check_mismatches(rules, cells, wanted)
    contained = all(_box_within_authorization(rule, cells, authorized_keys)
                    for rule in rules)
    if mismatches or not contained:  # defensive: finder already enforced both
        certificate = build_conflict_certificate(app, universe, cells, wanted)
        return {
            'decision': 'merge_undeployable',
            'reason': 'generated_table_failed_grid_verification',
            'scope': app['scope'],
            'max_rules': app['max_rules'],
            'grid': grid_rows,
            'proof': certificate,
            'deployed': False,
        }

    return {
        'decision': 'merge_enabled',
        'scope': app['scope'],
        'signer': app['signer'],
        'kind': app['kind'],
        'max_rules': app['max_rules'],
        'terminal': {
            'matcher': 'auditcourt.routing.select',
            'first_match_wins': True,
            'default_destination': routing.DEFAULT_DESTINATION,
            'max_non_default_rules': app['max_rules'],
        },
        'universe': universe,
        'priority_table': priority_table,
        'grid': grid_rows,
        'rules': rules,
        'verification': {
            'grid_cells': len(cells),
            'all_grid_points_verified': True,
            'mismatches': 0,
            'rule_count': len(rules),
            'within_row_budget': len(rules) <= app['max_rules'],
            'all_rows_within_signed_regions': contained,
            'matcher': 'auditcourt.routing.select',
        },
        'probes': project_probes(app, rules),
        'deployed': False,
    }


# ---------------------------------------------------------------------------
# DB entry point (event-sourced via store.act)
# ---------------------------------------------------------------------------

def handle(db, command):
    planned = plan_merge(command)
    if planned['decision'] != 'merge_enabled':
        return planned

    # Publish through routing's validated version chain in the caller's
    # transaction (store.act opens IMMEDIATE).  Version numbers stay monotonic
    # with ordinary ``routing publish`` events; existing tickets keep their
    # own version binding and are therefore frozen at intake.
    version = routing.publish_next(db, planned['scope'], planned['rules'])
    if version is None:
        return _denied('generated_rules_invalid_for_terminal')

    # Cross-check the stored row through triage's real intake path (the same
    # routing.active + routing.select used when a ticket is opened).
    probes = planned.get('probes', [])
    for probe in probes:
        live = triage.route(db, planned['scope'], probe['dimensions'])
        probe['live_version'] = live['version'] if live else None
        probe['live_destination'] = live['destination'] if live else None
        probe['live_matches_merge'] = bool(
            live and live['destination'] == probe['merged_destination']
            and live['version'] == version)

    planned['version'] = version
    planned['deployed'] = True
    planned['verification']['published_version'] = version
    return planned


def run(db, command):
    return act(db, 'routing_merge', command, handle)
