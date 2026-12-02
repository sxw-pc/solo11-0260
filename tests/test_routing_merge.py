"""Tests for signed merge enablement of the ordered routing desk.

Covers:
* the two signed contracts (safety emergency-priority vs heat override) driving
  REAL triage tickets through the published merged tables;
* unlisted dimension values represented by the residual grid bucket and the
  real first-match matcher boundary;
* the incompatible two-row conflict with a recomputable minimal proof and the
  old table remaining live after rejection;
* identical application redelivery (event idempotency) and full replay;
* wiring through ``auditcourt.routing`` and ``auditcourt.triage``.
"""
import copy
import itertools
import json
import unittest
from contextlib import closing
from pathlib import Path
import tempfile

from auditcourt import routing, routing_merge, triage
from auditcourt.store import connect, many, replay

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'fixtures' / 'routing_merge.json'

OLD_RULES = [
    {"site": "west", "severity": "critical", "signal": "*", "destination": "pager"},
    {"site": "*", "severity": "*", "signal": "heat", "destination": "manual"},
]
PROPOSED_RULES = [
    {"site": "*", "severity": "*", "signal": "heat", "destination": "manual"},
    {"site": "west", "severity": "critical", "signal": "*", "destination": "pager"},
]

CONFLICT_OLD = [
    {"site": "west", "severity": "*", "signal": "*", "destination": "pager"},
    {"site": "east", "severity": "*", "signal": "*", "destination": "manual"},
]
CONFLICT_PROPOSED = [
    {"site": "west", "severity": "critical", "signal": "*", "destination": "desk"},
]

SAFETY_GRANTS = [
    {"id": "warehouse_west_critical", "party": "warehouse_team", "priority": 20,
     "region": {"site": ["west"], "severity": ["critical"]}, "source": "old"},
    {"id": "heat_coverage", "party": "heat_alarm_team", "priority": 10,
     "region": {"signal": ["heat"]}, "source": "proposed"},
]
HEAT_GRANTS = [
    {"id": "heat_coverage", "party": "heat_alarm_team", "priority": 20,
     "region": {"signal": ["heat"]}, "source": "proposed"},
    {"id": "warehouse_west_critical", "party": "warehouse_team", "priority": 10,
     "region": {"site": ["west"], "severity": ["critical"]}, "source": "old"},
]


def merge_command(event_id, scope, grants, signer, kind, old=None, proposed=None,
                 max_rules=2, probes=None):
    return {
        "subsystem": "routing_merge", "op": "merge_enable", "scope": scope,
        "id": event_id, "event_id": event_id, "max_rules": max_rules,
        "old": {"version": 1, "rules": copy.deepcopy(old if old is not None else OLD_RULES)},
        "proposed": {"version": 2,
                     "rules": copy.deepcopy(proposed if proposed is not None else PROPOSED_RULES)},
        "contract": {"signer": signer, "kind": kind, "fallback": "old",
                     "grants": copy.deepcopy(grants)},
        **({"probes": probes} if probes is not None else {}),
    }


def publish_command(event_id, scope, version, rules):
    return {"subsystem": "routing", "op": "publish", "scope": scope,
            "id": event_id, "event_id": event_id, "version": version,
            "rules": copy.deepcopy(rules)}


def open_command(ticket_id, scope, site, severity, signal):
    return {"subsystem": "triage", "op": "open", "scope": scope,
            "id": ticket_id, "event_id": ticket_id,
            "site": site, "severity": severity, "signal": signal}


def ticket_map(db):
    return {row['id']: dict(row) for row in
            many(db, 'SELECT * FROM routing_tickets ORDER BY rowid')}


class RoutingMergeFixtureTest(unittest.TestCase):
    """The delivered fixture is a complete, replayable end-to-end stream."""

    def test_fixture_two_contracts_conflict_redelivery_and_replay(self):
        commands = json.loads(FIXTURE.read_text(encoding='utf-8'))
        modules = {'routing': routing, 'triage': triage, 'routing_merge': routing_merge}
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'routing_merge.sqlite'
            with closing(connect(database)) as db:
                outcomes = [modules[x['subsystem']].run(db, x) for x in commands]
                by_event = {cmd['event_id']: result
                            for cmd, result in zip(commands, outcomes)}

                safety = by_event['merge-safety']
                self.assertEqual(safety['decision'], 'merge_enabled')
                self.assertEqual(safety['version'], 2)
                self.assertEqual(
                    [(r['site'], r['severity'], r['signal'], r['destination'])
                     for r in safety['rules']],
                    [('west', 'critical', '*', 'pager'),
                     ('*', '*', 'heat', 'manual')])
                self.assertTrue(safety['verification']['all_grid_points_verified'])
                self.assertTrue(all(p['live_matches_merge'] for p in safety['probes']))

                heat = by_event['merge-heat']
                self.assertEqual(heat['decision'], 'merge_enabled')
                self.assertEqual(heat['version'], 3)
                self.assertEqual(
                    [(r['site'], r['severity'], r['signal'], r['destination'])
                     for r in heat['rules']],
                    [('*', '*', 'heat', 'manual'),
                     ('west', 'critical', '*', 'pager')])

                conflict = by_event['merge-conflict']
                self.assertEqual(conflict['decision'], 'merge_undeployable')
                self.assertFalse(conflict['deployed'])
                proof = conflict['proof']
                self.assertEqual(proof['exhaustive_search']['ordered_lists_checked'], 343)
                self.assertEqual(proof['exhaustive_search']['verified_solution_count'], 0)
                self.assertEqual(proof['minimal_projection']['rule_count'], 3)
                self.assertTrue(proof['minimal_projection']['grid_verified_with_real_matcher'])

                tickets = ticket_map(db)
                # Frozen intake under the original version 1.
                self.assertEqual(tickets['ticket-before-merge']['version'], 1)
                self.assertEqual(tickets['ticket-before-merge']['destination'], 'pager')
                # Safety contract: original emergency priority owns the crossing.
                self.assertEqual(tickets['ticket-safety-wch']['destination'], 'pager')
                self.assertEqual(tickets['ticket-safety-wch']['version'], 2)
                self.assertEqual(tickets['ticket-safety-ech']['destination'], 'manual')
                self.assertEqual(tickets['ticket-safety-wcn']['destination'], 'pager')
                # Unlisted signal/severity values still obey the wildcard boundary.
                self.assertEqual(tickets['ticket-safety-wcs']['destination'], 'pager')
                self.assertEqual(tickets['ticket-safety-wan']['destination'], 'desk')
                self.assertEqual(tickets['ticket-safety-ecn']['destination'], 'desk')
                # Heat override contract: all heat to manual; non-heat w/c keeps pager.
                self.assertEqual(tickets['ticket-heat-wch']['destination'], 'manual')
                self.assertEqual(tickets['ticket-heat-wch']['version'], 3)
                self.assertEqual(tickets['ticket-heat-wcn']['destination'], 'pager')
                self.assertEqual(tickets['ticket-heat-wcs']['destination'], 'pager')
                self.assertEqual(tickets['ticket-heat-ech']['destination'], 'manual')
                self.assertEqual(tickets['ticket-heat-ecs']['destination'], 'desk')
                self.assertEqual(tickets['ticket-heat-wah']['destination'], 'manual')
                # Rejected merge leaves the old conflict table live for real intake.
                self.assertEqual(tickets['ticket-conflict-before-wc']['version'], 1)
                self.assertEqual(tickets['ticket-conflict-after-wc']['destination'], 'pager')
                self.assertEqual(tickets['ticket-conflict-after-wc']['version'], 1)
                self.assertEqual(tickets['ticket-conflict-after-east']['destination'], 'manual')
                self.assertEqual(tickets['ticket-conflict-after-east']['version'], 1)

                versions = many(db,
                    'SELECT scope, version FROM routing_versions ORDER BY scope, version')
                self.assertEqual([(v['scope'], v['version']) for v in versions],
                                 [('conflict_desk', 1),
                                  ('joint_desk', 1), ('joint_desk', 2), ('joint_desk', 3)])
                merge_events = many(db,
                    "SELECT event_id FROM events WHERE subsystem='routing_merge' ORDER BY seq")
                self.assertEqual([e['event_id'] for e in merge_events],
                                 ['merge-safety', 'merge-heat', 'merge-conflict'])

            replayed = replay(database)
            self.assertEqual(replayed, {'events': 22, 'verified': True, 'differences': []})


class TwoContractsRealDispatchTest(unittest.TestCase):
    """Same old table + proposal + regions, different signed priority."""

    def _run_scope(self, db, scope, grants, signer, kind, event_id):
        self.assertEqual(routing.run(db, publish_command(f'{scope}-base', scope, 1, OLD_RULES))
                         ['decision'], 'routing_published')
        cmd = merge_command(event_id, scope, grants, signer, kind,
                             probes=[
                                 {"site": "west", "severity": "critical", "signal": "heat"},
                                 {"site": "east", "severity": "critical", "signal": "heat"},
                                 {"site": "west", "severity": "critical", "signal": "noise"},
                                 {"site": "west", "severity": "critical", "signal": "storm"},
                                 {"site": "west", "severity": "advisory", "signal": "noise"},
                             ])
        result = routing_merge.run(db, cmd)
        self.assertEqual(result['decision'], 'merge_enabled', result)
        return cmd, result

    def test_safety_and_heat_contracts_route_the_crossing_differently(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'contracts.sqlite'
            with closing(connect(database)) as db:
                _, safety = self._run_scope(
                    db, 'safety_scope', SAFETY_GRANTS, 'safety_duty_group',
                    'preserve_original_emergency_priority', 'safety-merge')
                self.assertEqual(safety['version'], 2)
                for tid, dims, expected in [
                    ('s-wch', ('west', 'critical', 'heat'), 'pager'),
                    ('s-ech', ('east', 'critical', 'heat'), 'manual'),
                    ('s-wcn', ('west', 'critical', 'noise'), 'pager'),
                    ('s-wcs', ('west', 'critical', 'storm'), 'pager'),
                    ('s-wan', ('west', 'advisory', 'noise'), 'desk'),
                ]:
                    res = triage.run(db, open_command(tid, 'safety_scope', *dims))
                    self.assertEqual(res['decision'], 'triage_opened')
                    self.assertEqual(res['destination'], expected, (tid, dims))

                _, heat = self._run_scope(
                    db, 'heat_scope', HEAT_GRANTS, 'heat_alarm_team',
                    'special_heat_override_contract', 'heat-merge')
                self.assertEqual(heat['version'], 2)
                for tid, dims, expected in [
                    ('h-wch', ('west', 'critical', 'heat'), 'manual'),
                    ('h-wcn', ('west', 'critical', 'noise'), 'pager'),
                    ('h-wcs', ('west', 'critical', 'storm'), 'pager'),
                    ('h-ech', ('east', 'critical', 'heat'), 'manual'),
                    ('h-ecs', ('east', 'critical', 'storm'), 'desk'),
                    ('h-wah', ('west', 'advisory', 'heat'), 'manual'),
                ]:
                    res = triage.run(db, open_command(tid, 'heat_scope', *dims))
                    self.assertEqual(res['destination'], expected, (tid, dims))

                # The merge module is also reachable through routing.run op dispatch.
                wired = merge_command('wired-merge', 'wired_scope', SAFETY_GRANTS,
                                      'safety_duty_group', 'preserve_original_emergency_priority')
                wired_result = routing.run(db, wired)
                self.assertEqual(wired_result['decision'], 'merge_enabled')
                self.assertEqual(wired_result['version'], 1)
                live = triage.route(db, 'wired_scope',
                                    {"site": "west", "severity": "critical", "signal": "heat"})
                self.assertEqual(live['destination'], 'pager')

            self.assertTrue(replay(database)['verified'])

    def test_identical_application_redelivery_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'redelivery.sqlite'
            with closing(connect(database)) as db:
                cmd = merge_command('same-application', 'idem_scope', SAFETY_GRANTS,
                                    'safety_duty_group', 'preserve_original_emergency_priority')
                first = routing_merge.run(db, cmd)
                second = routing_merge.run(db, copy.deepcopy(cmd))
                self.assertEqual(first['decision'], 'merge_enabled')
                self.assertEqual(second, first)  # ledger replays the stored result
                versions = many(db, 'SELECT version FROM routing_versions WHERE scope=?',
                                ('idem_scope',))
                self.assertEqual([v['version'] for v in versions], [1])
                events = many(db, 'SELECT event_id FROM events WHERE event_id=?',
                              ('same-application',))
                self.assertEqual(len(events), 1)
                # A changed payload under the same event id is a conflict, not a new publish.
                tampered = copy.deepcopy(cmd)
                tampered['contract']['signer'] = 'someone_else'
                self.assertEqual(routing_merge.run(db, tampered)['decision'],
                                 'event_identity_conflict')
            self.assertTrue(replay(database)['verified'])


class ConflictProofTest(unittest.TestCase):
    """The three-region two-row impossibility must be recomputable."""

    def _conflict_app(self):
        cmd = merge_command('conflict-proof', 'conflict_scope',
                             [
                                 {"id": "change_wc", "party": "proposer", "priority": 30,
                                  "region": {"site": ["west"], "severity": ["critical"]},
                                  "source": "proposed"},
                                 {"id": "keep_west", "party": "warehouse", "priority": 20,
                                  "region": {"site": ["west"]}, "source": "old"},
                                 {"id": "keep_east", "party": "warehouse", "priority": 20,
                                  "region": {"site": ["east"]}, "source": "old"},
                             ],
                             'configuration_merge_board',
                             'west_critical_desk_carveout',
                             old=CONFLICT_OLD, proposed=CONFLICT_PROPOSED)
        app, error = routing_merge.parse_merge_command(cmd)
        self.assertIsNone(error)
        return cmd, app

    def test_exhaustive_two_row_search_has_zero_solutions(self):
        cmd, app = self._conflict_app()
        plan = routing_merge.plan_merge(cmd)
        self.assertEqual(plan['decision'], 'merge_undeployable')
        proof = plan['proof']

        universe, cells, wanted, _, _, _, _ = routing_merge.resolve_grid(app)
        report = routing_merge.exhaustive_report(universe, cells, wanted, 2)
        self.assertEqual(report['ordered_lists_checked'], 343)
        self.assertEqual(report['verified_solution_count'], 0)
        self.assertEqual(proof['exhaustive_search']['ordered_lists_checked'],
                         report['ordered_lists_checked'])

        # Independent recomputation of the same finite proof with the real matcher.
        patterns = list(itertools.product(
            *[list(universe[field]) + ['*'] for field in routing.FIELDS]))
        candidates = []
        for pattern in patterns:
            for destination in sorted(routing.DESTINATIONS):
                rule = dict(zip(routing.FIELDS, pattern))
                rule['destination'] = destination
                candidates.append(rule)
        checked = 0
        solutions = []
        for length in range(3):
            for combo in itertools.product(candidates, repeat=length):
                checked += 1
                rules = list(combo)
                if all(routing.select(rules, cell) == wanted[routing_merge.cell_key(cell)]
                       for cell in cells):
                    solutions.append(rules)
        self.assertEqual(checked, 343)
        self.assertEqual(solutions, [])

    def test_prompt_three_row_projection_and_each_shortcut_fails(self):
        cmd, app = self._conflict_app()
        plan = routing_merge.plan_merge(cmd)
        cells = plan['grid']  # serialized grid rows
        wanted = {row['cell'] and routing_merge.cell_key(row['cell']): row['destination']
                  for row in cells}
        cell_list = [row['cell'] for row in cells]

        # The recomputable minimal projection needs exactly the three named rows.
        minimal = plan['proof']['minimal_projection']['rules']
        signatures = {routing_merge.rule_canonical(r) for r in minimal}
        expected_three = [
            {"site": "west", "severity": "critical", "signal": "*", "destination": "desk"},
            {"site": "west", "severity": "*", "signal": "*", "destination": "pager"},
            {"site": "east", "severity": "*", "signal": "*", "destination": "manual"},
        ]
        for rule in expected_three:
            self.assertIn(routing_merge.rule_canonical(rule), signatures)
        self.assertTrue(plan['proof']['minimal_projection']['grid_verified_with_real_matcher'])

        # The exact ordering from the task (priority isolate first, then west/east)
        # realizes all three regions on the real matcher, including residual values.
        cell_list = [row['cell'] for row in plan['grid']]
        wanted = {routing_merge.cell_key(row['cell']): row['destination']
                  for row in plan['grid']}
        three_ordered = [expected_three[0], expected_three[1], expected_three[2]]
        self.assertEqual(routing_merge.check_mismatches(three_ordered, cell_list, wanted), [])
        self.assertEqual(routing.select(three_ordered,
            {"site": "west", "severity": "critical", "signal": "heat"}), 'desk')
        self.assertEqual(routing.select(three_ordered,
            {"site": "west", "severity": "advisory", "signal": "noise"}), 'pager')
        self.assertEqual(routing.select(three_ordered,
            {"site": "east", "severity": "critical", "signal": "heat"}), 'manual')
        self.assertEqual(routing.select(three_ordered,
            {"site": "north", "severity": "critical", "signal": "noise"}), 'desk')

        # Shortcut 1: drop the desk isolation row and rely on the default ->
        # the west catch-all swallows west/critical into pager.
        without_isolate = [expected_three[1], expected_three[2]]
        self.assertNotEqual(routing.select(without_isolate,
            {"site": "west", "severity": "critical", "signal": "noise"}), 'desk')
        self.assertEqual(routing.select(without_isolate,
            {"site": "west", "severity": "critical", "signal": "noise"}), 'pager')

        # Shortcut 2: narrow the west row to one SEEN severity constant ->
        # other unlisted non-critical severities cannot reach pager.
        narrowed_west = [
            expected_three[0],
            {"site": "west", "severity": "warning", "signal": "*", "destination": "pager"},
        ]
        self.assertEqual(routing.select(narrowed_west,
            {"site": "west", "severity": "advisory", "signal": "noise"}), 'desk')

        # Shortcut 3: keep the isolate + west but drop the east row ->
        # the whole east slice falls through to desk.
        without_east = [expected_three[0], expected_three[1]]
        self.assertEqual(routing.select(without_east,
            {"site": "east", "severity": "critical", "signal": "heat"}), 'desk')

        # The certificate's row-deletion counterexamples name these failures.
        removals = {(c['removed_rule']['site'], c['removed_rule']['destination']): c
                    for c in plan['proof']['row_deletion_counterexamples']}
        self.assertIn(('west', 'desk'), removals)
        self.assertIn(('east', 'manual'), removals)
        self.assertIn(('west', 'pager'), removals)

    def test_rejected_enablement_keeps_old_table_live_and_redelivers(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'conflict.sqlite'
            with closing(connect(database)) as db:
                self.assertEqual(routing.run(db, publish_command(
                    'conflict-base', 'conflict_desk', 1, CONFLICT_OLD))['decision'],
                    'routing_published')
                before = triage.run(db, open_command(
                    'c-before', 'conflict_desk', 'west', 'critical', 'noise'))
                self.assertEqual(before['destination'], 'pager')

                cmd = merge_command('merge-conflict-live', 'conflict_desk',
                                    [
                                        {"id": "change_wc", "party": "proposer", "priority": 30,
                                         "region": {"site": ["west"], "severity": ["critical"]},
                                         "source": "proposed"},
                                        {"id": "keep_west", "party": "warehouse", "priority": 20,
                                         "region": {"site": ["west"]}, "source": "old"},
                                        {"id": "keep_east", "party": "warehouse", "priority": 20,
                                         "region": {"site": ["east"]}, "source": "old"},
                                    ],
                                    'board', 'carveout',
                                    old=CONFLICT_OLD, proposed=CONFLICT_PROPOSED)
                rejected = routing_merge.run(db, cmd)
                self.assertEqual(rejected['decision'], 'merge_undeployable')
                # No new version: the old table is still the active one.
                active = routing.active(db, 'conflict_desk')
                self.assertEqual(active['version'], 1)
                self.assertEqual(active['rules'], CONFLICT_OLD)
                # Real intake after the blocked enablement still uses the old table.
                after_wc = triage.run(db, open_command(
                    'c-after-wc', 'conflict_desk', 'west', 'critical', 'noise'))
                after_east = triage.run(db, open_command(
                    'c-after-east', 'conflict_desk', 'east', 'critical', 'heat'))
                self.assertEqual((after_wc['destination'], after_wc['version']), ('pager', 1))
                self.assertEqual((after_east['destination'], after_east['version']),
                                 ('manual', 1))
                # Re-delivery of the same rejected application replays the denial.
                redelivered = routing_merge.run(db, copy.deepcopy(cmd))
                self.assertEqual(redelivered, rejected)
                self.assertEqual(
                    [v['version'] for v in many(
                        db, 'SELECT version FROM routing_versions WHERE scope=?',
                        ('conflict_desk',))], [1])
            self.assertTrue(replay(database)['verified'])

    def test_explicit_value_limit_and_malformed_application_are_denied(self):
        too_many = merge_command('too-many-values', 'limit_scope', SAFETY_GRANTS,
                                 'group', 'kind')
        too_many['contract']['grants'][0]['region']['severity'] = [
            'critical', 'warning', 'minor', 'info']
        self.assertEqual(routing_merge.plan_merge(too_many)['decision'],
                         'merge_application_denied')
        self.assertEqual(routing_merge.plan_merge(too_many)['reason'],
                         'region_explicit_value_limit')

        bad = merge_command('bad-app', 'bad_scope', SAFETY_GRANTS, 'group', 'kind')
        bad['old']['rules'] = [{"site": "west", "severity": "critical",
                                "signal": "*", "destination": "queue-x"}]
        self.assertEqual(routing_merge.plan_merge(bad)['decision'],
                         'merge_application_denied')

        no_contract = merge_command('no-contract', 'bad_scope', SAFETY_GRANTS,
                                    'group', 'kind')
        del no_contract['contract']
        self.assertEqual(routing_merge.plan_merge(no_contract)['decision'],
                         'merge_application_denied')

        wrong_op = dict(merge_command('wrong-op', 'bad_scope', SAFETY_GRANTS,
                                      'group', 'kind'))
        wrong_op['op'] = 'explode'
        self.assertEqual(routing_merge.plan_merge(wrong_op)['decision'],
                         'unknown_operation')


class FiniteRegionGridTest(unittest.TestCase):
    """Up to three explicit values per dimension normalize to a 64-cell grid."""

    def test_three_explicit_values_per_dimension_deploys_with_two_rows(self):
        old_rules = [
            {"site": "*", "severity": "critical", "signal": "*", "destination": "pager"},
            {"site": "*", "severity": "*", "signal": "heat", "destination": "manual"},
        ]
        grants = [
            {"id": "critical_priority", "party": "safety", "priority": 20,
             "region": {"severity": ["critical"]}, "source": "old"},
            {"id": "heat_coverage", "party": "heat_team", "priority": 10,
             "region": {"signal": ["heat"]}, "source": "proposed"},
            {"id": "catalog_regions", "party": "warehouse", "priority": 5,
             "region": {"site": ["west", "east", "north"],
                        "severity": ["critical", "warning", "info"],
                        "signal": ["heat", "noise", "storm"]}, "source": "old"},
        ]
        cmd = merge_command('three-values', 'finite_scope', grants, 'finite',
                            'three_explicit_values_each_dimension',
                            old=old_rules, proposed=copy.deepcopy(old_rules),
                            probes=[
                                {"site": "north", "severity": "info", "signal": "storm"},
                                {"site": "east", "severity": "warning", "signal": "heat"},
                                {"site": "west", "severity": "critical", "signal": "heat"},
                            ])
        app, error = routing_merge.parse_merge_command(cmd)
        self.assertIsNone(error)
        universe, cells, wanted, _, _, _, over = routing_merge.resolve_grid(app)
        self.assertEqual(over, {})
        self.assertEqual({f: len(v) for f, v in universe.items()},
                         {'site': 3, 'severity': 3, 'signal': 3})
        self.assertEqual(len(cells), 4 ** 3)

        plan = routing_merge.plan_merge(cmd)
        self.assertEqual(plan['decision'], 'merge_enabled', plan)
        self.assertEqual(len(plan['rules']), 2)
        self.assertTrue(plan['verification']['all_grid_points_verified'])
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'finite.sqlite'
            with closing(connect(database)) as db:
                self.assertEqual(routing.run(db, publish_command(
                    'finite-base', 'finite_scope', 1, old_rules))['decision'],
                    'routing_published')
                result = routing_merge.run(db, cmd)
                self.assertEqual(result['decision'], 'merge_enabled')
                self.assertEqual(result['version'], 2)
                self.assertEqual(
                    triage.run(db, open_command('f1', 'finite_scope',
                                                'north', 'info', 'storm'))['destination'],
                    'desk')
                self.assertEqual(
                    triage.run(db, open_command('f2', 'finite_scope',
                                                'east', 'warning', 'heat'))['destination'],
                    'manual')
                self.assertEqual(
                    triage.run(db, open_command('f3', 'finite_scope',
                                                'west', 'critical', 'heat'))['destination'],
                    'pager')
            self.assertTrue(replay(database)['verified'])


if __name__ == '__main__':
    unittest.main()
