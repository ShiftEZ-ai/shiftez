"""Background work skips a paused organisation: its jobs and notices wait, unchanged, until it is reactivated.

Sign-ins, sessions, agents and calendar feeds are refused where they are authorised (apps/api/auth.py,
agent_tokens.py, calendar_feeds.py).
"""
from sqlalchemy import select

from apps.api import models as m


def not_paused(department_id):
    """A condition on a department id column. Few organisations are ever paused, so the subquery is nearly empty."""
    return department_id.not_in(select(m.Department.id).join(
        m.Organisation, m.Organisation.id == m.Department.organisation_id).where(m.Organisation.paused_at.is_not(None)))
