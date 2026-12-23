"""Count the SQL statements of a request without the two writes that the product makes at most once a minute.

    once_a_minute.listen(engine, count)     # instead of event.listen(engine, 'before_cursor_execute', count)
    ...
    once_a_minute.remove(engine, count)

Which request makes them depends on when the test runs, so a test that counts statements would fail by chance:

- the request limiter's `DELETE FROM rate_limits`: the first counted command of each clock minute (apps/api/rate_limit.py)
- the session's activity, once it is a minute old (_admit_activity and _fold_session_activity in apps/api/auth.py). It has
  two parts. The first takes a lock, repeats the request's sign-in check, stores the activity and repeats the check once
  more. The second copies the activity to the session after the response.

`count` never sees one of each for a request, and sees everything else: a second one in the same request, a part with any
other statement in it or missing, and every statement outside a request."""
import re

from sqlalchemy import event

from apps.api.db import request_database

VALUE = r'(?:\?|%\(\w+\)s(?:::[A-Z]+(?: WITH TIME ZONE)?)?)'  # A parameter, on SQLite or PostgreSQL
LIMITER = re.compile(rf'DELETE FROM rate_limits WHERE rate_limits\.expires_at < {VALUE}$')
SIGN_IN = re.compile(r'SELECT sessions\.identity_id, sessions\.department_id, sessions\.token_hash, ')
POLICY_CHANGED = re.compile(r'SELECT EXISTS \(SELECT definition_history\.id ')  # Only when the activity is newer than the session
POLICY = re.compile(r'SELECT max\(definition_history\.object_revision\) ')
LOCK = [
    [re.compile(r'PRAGMA activity_store\.synchronous=FULL$'), re.compile(r'UPDATE activity_store\.session_activity SET policy_revision=\S+ WHERE \S+ IS NULL$')],
    [re.compile(r'SELECT pg_advisory_xact_lock_shared\('), re.compile(r'SELECT pg_advisory_xact_lock\(')],
]
STORE = re.compile(r'INSERT INTO (?:activity_store\.)?session_activity \(session_id, policy_revision, last_active_at, expires_at\) ')
SESSION_LOCK = re.compile(rf'SELECT sessions\.id FROM sessions WHERE sessions\.id = {VALUE} FOR UPDATE SKIP LOCKED$')
SNAPSHOT = re.compile(r'BEGIN$')  # A read on one SQLite snapshot starts it again after the write.
COPY = [
    [re.compile(r'BEGIN IMMEDIATE$')],
    [re.compile(r"SET LOCAL lock_timeout = '1ms'$"), SESSION_LOCK],
    [SESSION_LOCK],
]
COPIED = [re.compile(r'SELECT sessions\.id, sessions\.created_at, sessions\.expires_at, '), POLICY,
          re.compile(rf'UPDATE sessions SET expires_at={VALUE}, expiry_unlimited={VALUE}, last_active_at={VALUE} WHERE sessions\.id = {VALUE}$')]


def _matches(expected, statement):
    return expected == statement if isinstance(expected, str) else bool(expected.match(statement))


class _Request:
    """What one request has sent so far. A write that may be the one to leave out is held back until it is complete."""

    def __init__(self):
        self.signed_in, self.held, self.scripts = [], [], []
        self.limiter = self.stored = self.copied = False

    def _start(self, statement):
        if not self.stored:
            check = [self.signed_in, self.signed_in[:1] + [POLICY_CHANGED] + self.signed_in[1:]]
            scripts = [[*lock, *first, POLICY, STORE, *again, *second] for lock in LOCK for first in check
                       for again in ([], [SNAPSHOT]) for second in check] if self.signed_in else []
        else:
            scripts = [] if self.copied else [[*begin, *COPIED] for begin in COPY]
        self.scripts = [script[1:] for script in scripts if _matches(script[0], statement)]
        return bool(self.scripts)

    def take(self, statement, call):
        """The calls that can be counted now."""
        if self.held:
            self.scripts = [script[1:] for script in self.scripts if script and _matches(script[0], statement)]
            if self.scripts:
                self.held.append(call)
                if any(not script for script in self.scripts):
                    self.stored, self.copied, self.held = True, self.stored, []
                return []
            return [*self.release(), *self.take(statement, call)]
        if self._start(statement):
            self.held.append(call)
            return []
        if SIGN_IN.match(statement):
            self.signed_in = [statement]
        elif self.signed_in and not self.stored:
            self.signed_in.append(statement)
        if not self.limiter and LIMITER.match(statement):
            self.limiter = True
            return []
        return [call]

    def release(self):
        held, self.held = self.held, []
        return held


class Filter:
    def __init__(self, count):
        self.count, self.requests = count, {}

    def __call__(self, *call):
        request = request_database.get()
        if request is None:
            return self.count(*call)
        _, state = self.requests.setdefault(id(request), (request, _Request()))  # The request is kept, so its id is not used again.
        for ready in state.take(' '.join(call[2].split()), call):
            self.count(*ready)

    def finish(self):
        for _, state in self.requests.values():
            for held in state.release():
                self.count(*held)


_active = {}


def listen(engine, count):
    _active[id(engine), id(count)] = seen = Filter(count)
    event.listen(engine, 'before_cursor_execute', seen)


def remove(engine, count):
    seen = _active.pop((id(engine), id(count)))
    event.remove(engine, 'before_cursor_execute', seen)
    seen.finish()
