"""Publish and apply ordered rules for local audit follow-up routing."""
import json

from .store import act, one

FIELDS = ('site', 'severity', 'signal')
DESTINATIONS = frozenset(('pager', 'manual', 'desk'))
DEFAULT_DESTINATION = 'desk'


def select(rules, dimensions):
    for rule in rules:
        if all(rule[field] == '*' or rule[field] == dimensions[field] for field in FIELDS):
            return rule['destination']
    return DEFAULT_DESTINATION


def valid_rule(rule):
    return (
        isinstance(rule, dict)
        and set(rule) == set(FIELDS) | {'destination'}
        and all(isinstance(rule[key], str) and rule[key] for key in (*FIELDS, 'destination'))
        and rule['destination'] in DESTINATIONS
    )


def valid_rules(rules):
    return isinstance(rules, list) and all(valid_rule(rule) for rule in rules)


def active(db, scope):
    record = one(db, 'SELECT * FROM routing_versions WHERE scope=? ORDER BY version DESC LIMIT 1', (scope,))
    if record:
        record['rules'] = json.loads(record['rules'])
    return record


def publish_next(db, scope, rules):
    """Validate ``rules`` and append the next monotonic version.

    Shared by the ordinary ``publish`` path and the signed merge enablement
    (:mod:`auditcourt.routing_merge`).  Returns the assigned version or ``None``
    when the rule table is not deployable.  The caller owns the transaction.
    """
    if not valid_rules(rules):
        return None
    old = active(db, scope)
    version = old['version'] + 1 if old else 1
    db.execute('INSERT INTO routing_versions VALUES(?,?,?)', (scope, version, json.dumps(rules, sort_keys=True)))
    return version


def handle(db, command):
    if command.get('op') == 'merge_enable':
        # Merge planning/authorization lives in routing_merge; routing remains
        # the versioned table and first-match matcher it publishes through.
        from . import routing_merge
        return routing_merge.handle(db, command)
    if command['op'] != 'publish':
        return {'decision': 'unknown_operation'}
    scope, version, rules = command['scope'], command['version'], command['rules']
    old = active(db, scope)
    if type(version) is not int or version != (old['version'] + 1 if old else 1):
        return {'decision': 'routing_version_denied'}
    if not valid_rules(rules):
        return {'decision': 'routing_rule_denied'}
    db.execute('INSERT INTO routing_versions VALUES(?,?,?)', (scope, version, json.dumps(rules, sort_keys=True)))
    return {'decision': 'routing_published', 'version': version}


def run(db, command):
    return act(db, 'routing', command, handle)
