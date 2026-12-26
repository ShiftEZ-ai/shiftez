"""Shared notification audience definitions.

The definitions are protocol data, not UI copy owned by a client.  Delivery code
uses the same reason names when it computes a recipient set.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class NotificationAudienceDefinition:
    description: str


COVER_ALERT_EVENT_ID = 'cover_shortfall'
DUTY_REMINDER_EVENT_ID = 'duty_reminder'
# ponytail: reader-first release (DELIVERY.md § Rollback-safe stored formats). Readers accept reminder settings,
# outbox rows and Inbox rows; writes keep the predecessor's stored format, the opt-in stays hidden and no worker
# produces reminders. A separate activation issue flips this code constant after rollback-target and retained-record
# proof. Operators cannot change it.
DUTY_REMINDERS_ACTIVE = False
# A tab that can project reminders safely names the kind in this request header. Predecessor tabs never see them.
NOTICE_KINDS_HEADER = 'X-Rota-Notice-Kinds'


def duty_reminders_active():
    """Read at call time so one constant governs API, worker and tests."""
    return DUTY_REMINDERS_ACTIVE
# Time-sensitive alerts must not replay an attempt with an unknown provider outcome.
TIMED_DUTY_UNCONFIRMED = {
    COVER_ALERT_EVENT_ID: 'COVER_ALERT_DELIVERY_UNCONFIRMED',
    DUTY_REMINDER_EVENT_ID: 'DUTY_REMINDER_DELIVERY_UNCONFIRMED',
}


NOTIFICATION_AUDIENCES = {
    DUTY_REMINDER_EVENT_ID: NotificationAudienceDefinition('Staff who choose a reminder for their own published duties'),
    'duty_changed': NotificationAudienceDefinition('The affected person'),
    'absence_reported': NotificationAudienceDefinition('People with the Coordinator role'),
    'publication': NotificationAudienceDefinition(
        'People on the published rota (only changed duties for amendments), active coordinators and approvers, and people with a wish in the period',
    ),
    'review': NotificationAudienceDefinition('Current reviewers and people with the Coordinator role'),
    'swap': NotificationAudienceDefinition('The people involved and current reviewers'),
    'request': NotificationAudienceDefinition('The requester and current decision makers'),
    'availability': NotificationAudienceDefinition('The affected person and people with the Coordinator role'),
    'rule': NotificationAudienceDefinition('Rule coordinators and approvers'),
    'announcement': NotificationAudienceDefinition('The announcement audience'),
    'event': NotificationAudienceDefinition('The event audience'),
    'feedback': NotificationAudienceDefinition('The reporter and authorised operators'),
    'generation_finished': NotificationAudienceDefinition('The person who started the auto-schedule run'),
    'credential_impact': NotificationAudienceDefinition('The affected person and authorised reviewers'),
    COVER_ALERT_EVENT_ID: NotificationAudienceDefinition('People with the Coordinator role in the duty’s department'),
    'bulk_review': NotificationAudienceDefinition('Independent reviewers'),
    'self_approval': NotificationAudienceDefinition('Authorised governance recipients'),
}

# Parent outbox kinds that the notification worker knows how to render. Child
# transport rows are claimed by their own workers. An older worker therefore
# has an explicit allow-list when it sees a row from a newer release.
KNOWN_NOTIFICATION_KINDS = frozenset({
    'announcement', 'event', 'availability', 'request', 'swap', 'feedback',
    'publication', 'review', 'self_approval', 'rule', 'generation_finished',
    'credential_impact', 'bulk_review', 'cover_shortfall', 'duty_reminder',
    'returned', 'absence_approved',
})


def audience_definition(kind: str) -> NotificationAudienceDefinition:
    return NOTIFICATION_AUDIENCES[kind]
