"""Synthetic webhook failures for route and permissions tests."""
from datetime import UTC, datetime

from apps.api import models as m

STAMP = datetime(2026, 10, 4, 12, 30, tzinfo=UTC)


def dead_letters(db, scope, name, count=1):
    db.add(m.PublicEventCatalog(event_type=name, version=1, schema_json={"type": "object"}))
    endpoint = m.WebhookEndpoint(**scope, name=name, url="https://sink.example.test/private-path")
    db.add(endpoint)
    db.flush()
    sub = m.WebhookSubscription(**scope, endpoint_id=endpoint.id, event_type=name, created_at=STAMP)
    db.add(sub)
    events = [m.Outbox(department_id=scope["department_id"], event_key=f"{name}:{index}", kind=name,
                       state="sent", created_at=STAMP, payload={"raw": "private-event"}) for index in range(count)]
    db.add_all(events)
    db.flush()
    rows = [m.WebhookDelivery(**scope, endpoint_id=endpoint.id, subscription_id=sub.id, event_id=event.id,
                              delivery_key=f"{event.id}:{sub.id}", payload={"version": 1, "data": "private-payload"},
                              created_at=STAMP, state="dlq", attempts=1, last_status=400, last_error="private-error")
            for event in events]
    db.add_all(rows)
    db.flush()
    db.add_all([m.WebhookAttempt(**scope, delivery_id=row.id, attempt=1, outcome="rejected", status=400)
                for row in rows])
    return rows
