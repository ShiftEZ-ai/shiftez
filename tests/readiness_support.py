"""Exact public health response for a migrated synthetic installation without a payment account."""


def assert_readiness(response, *, service=False, worker_reason='never_seen', cold=False):
    fresh = worker_reason is None
    blocked = service and not fresh
    assert response.status_code == (503 if blocked else 200)
    mail = response.json()['dependencies']['mail']['status']
    assert mail in {'tenant_scoped', 'configured', 'degraded'}
    expected = {
        'status': 'unavailable' if blocked else 'ready',
        'dependencies': {
            'database': {'status': 'ready'},
            'migrations': {'status': 'ready'},
            'queue': {'status': 'ready', 'scope': 'storage'},
            'worker': {'status': 'ready' if fresh else 'unavailable' if service else 'degraded',
                       'fresh': fresh, 'reason': worker_reason, 'optional': not service},
            'mail': {'status': mail, 'optional': True, 'scope': 'configuration'},
            'payment': {'status': 'disabled', 'optional': True, 'scope': 'configuration'},
        },
    }
    if cold:
        expected['warm'] = 'failed'
    assert response.json() == expected
