"""The module-scoped scenario pools give each test the state it would have with an app and a database of its own."""
import pytest

from tests.unit_seed import SqliteScenarioPool, restore_scenario


@pytest.fixture
def pool(tmp_path, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path, template_path, seed, base_setup=lambda h: h.client('admin'))
    try:
        yield pool
    finally:
        pool.close()


def add_calendar(h, name):
    """One configuration write, so every caller reaches the same catalogue revision."""
    h.configure('operating_calendars', {'name': name, 'starts_on': '2020-01-01',
                                        'definition': {'timezone': 'Etc/GMT-2', 'week': []}})


def calendars(h):
    """The names `add_calendar` gave, not the demo seed's own calendars."""
    names = (row['name'] for row in h.get('admin', '/api/catalogues')['operating_calendars'])
    return [name for name in names if name.startswith('Pool test')]


def test_a_rewound_database_is_never_answered_from_what_the_previous_test_read(pool):
    # The catalogue cache holds each list's last read. Here the next test's first read is at that same revision.
    for name in ('Pool test first', 'Pool test second'):
        h = pool.prepare_test()
        add_calendar(h, name)
        assert calendars(h) == [name]


def test_a_restored_scenario_is_never_answered_from_what_the_previous_test_read(pool):
    for name in ('Pool test first', 'Pool test second'):  # the scenario is built, then restored
        h = pool.prepare_test()
        add_calendar(h, name)
        assert calendars(h) == [name]
        h = pool.prepare_test()
        restore_scenario(h, 'scenario', lambda built: add_calendar(built, 'Pool test scenario'))
        assert calendars(h) == ['Pool test scenario']


def test_each_test_has_its_own_engine(pool):
    # Process-local caches elsewhere are keyed by engine, so a new one leaves them behind too.
    first = pool.prepare_test().app.state.engine
    assert pool.prepare_test().app.state.engine is not first
