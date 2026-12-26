"""Who may do what, written out by role name for the authorisation sweep (Refs #109).

These sets are reviewed by hand and never read from PERMISSIONS or command_roles(): a permission that is widened in
the product must fail the sweep until somebody also decides so here."""
from packages.contracts import schemas as s

ALL = frozenset({'staff', 'coordinator', 'approver', 'credentialer', 'admin', 'auditor', 'programme_lead', 'operator',
                 'installation_admin', 'billing'})
assert ALL == set(s.ROLE_NAMES), 'review what the new role may do'


def roles(*names):
    """An administrator also holds every department role; operator, auditor, installation_admin and billing are held apart."""
    assert set(names) <= ALL
    return frozenset(names) | ({'admin'} if set(names) - {'operator', 'auditor', 'installation_admin', 'billing'} else set())


ADMIN = frozenset({'admin'})
COORD = roles('coordinator')
APPROVER = roles('approver')
CRED = roles('credentialer')
OPERATOR = frozenset({'operator'})
AUDITOR = frozenset({'auditor'})
BILLING = frozenset({'billing'})
INST_ADMIN = frozenset({'installation_admin', 'operator'})
TEAM = roles('coordinator', 'approver', 'programme_lead', 'auditor')
RULE_READ = PLAN_READ = TEAM
CAT_READ = TEAM | {'credentialer'}
PUB_TEAM = roles('coordinator', 'approver', 'auditor')
SCHEDULE = TEAM | {'staff'}
# An organisation reads its own history without asking the installation operator. Reading is all: no one edits an event.
AUDIT_READ = frozenset({'admin', 'operator', 'auditor'})
