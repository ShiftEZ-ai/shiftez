"""An orderly stop of the worker (SIGTERM, as an update sends it): its jobs are handed over first, then it ends.

infra/compose.yml leaves the worker 30 s after the signal (stop_grace_period); then it is killed, and the lease of a job that
could not be handed over decides, as after a crash."""
import logging
import os
import signal
import socket
import threading
import time

from apps.api.db import DatabaseCommitUnconfirmed

log = logging.getLogger('rota.worker')

BRIEF_SECONDS = 3  # for a short job, such as a check, to end by itself; a search is broken off at once
STORE_SECONDS = 6  # from the signal on, for a result that is there and only has to be stored
SAVE_SECONDS = 4  # for the best schedule since the last heartbeat; without it the job is handed over all the same
HAND_OVER_SECONDS = 12  # for all jobs, from the signal on
END_SECONDS = 20  # then the process ends, whatever still runs


class HandedOver(DatabaseCommitUnconfirmed):
    """This attempt writes nothing any more: like after an unconfirmed write, what is stored decides."""


class Held:
    """A job this worker works on. `leaving`: it is being handed over, so only the hand-over still writes to it.

    Either its work has ended by itself and the result may be stored, or the stop breaks it off: whichever comes first."""
    def __init__(self, job_id, attempt, organisation_id=None, brief=False):
        self.job_id, self.attempt, self.organisation_id, self.brief = job_id, attempt, organisation_id, brief
        self.stopped, self.leaving, self.handed = threading.Event(), threading.Event(), threading.Event()
        self.save = None  # stores what was found since the last heartbeat, until the time it is given
        self._lock, self._storing, self._said = threading.Lock(), False, False
        self._computed, self._over = threading.Event(), threading.Event()

    def computed(self):
        """The work has ended. Returns whether its result may be stored; not once the job is being handed over."""
        with self._lock:
            if not self.leaving.is_set():
                self._storing = True
            self._computed.set()
            return not self.leaving.is_set()

    def over(self):
        """The pass needs its data no more, unless the job is being handed over (then True)."""
        with self._lock:
            self._computed.set()
            self._over.set()
            return self.leaving.is_set()

    def break_off(self, *, storing=False):
        """End the work; a result that is being stored only with `storing`."""
        with self._lock:
            if not self._over.is_set() and (storing or not self._storing):
                self.leaving.set()  # before the search ends: its end must not be stored as the job's result
                self.stopped.set()

    def say_unfinished(self):
        """Whether this is the first time that somebody asks."""
        with self._lock:
            said, self._said = self._said, True
            return not said

    def finish(self, brief_until, store_until):
        """Wait for work that may still end by itself, then break off what has not."""
        if self.brief and not self.leaving.is_set():
            self._computed.wait(max(0, brief_until - time.monotonic()))
        self.break_off()
        if not self.leaving.is_set():
            self._over.wait(max(0, store_until - time.monotonic()))
            self.break_off(storing=True)


class OrderlyStop:
    """`hand_over(job_id, attempt, organisation_id=…, deadline=…)` writes one hand-over."""
    def __init__(self, hand_over=None):
        self.asked = threading.Event()
        self.sleeping = False  # the main thread only waits for its next pass
        self._write, self._lock = hand_over, threading.Lock()
        self._held, self._begun, self._deadline = set(), [], None

    def hold(self, job_id, attempt, *, organisation_id=None, brief=False):
        held = Held(job_id, attempt, organisation_id, brief)
        with self._lock:
            self._held.add(held)
            if self.asked.is_set():  # claimed at the very moment of the stop: not even a short job begins
                held.brief = False
                self._begin(held)
        return held

    def drop(self, held):
        """The pass is over. Its data is still needed for the last save, so it waits for a hand-over that has begun."""
        if held.over():
            held.handed.wait(HAND_OVER_SECONDS)
        with self._lock:
            self._held.discard(held)
        held.save = None

    def ask(self):
        """Take no new work, end every search and hand the jobs over. A second call changes nothing.

        What is computed is not thrown away: a result that only has to be stored may still be stored (STORE_SECONDS), and
        a short job may end by itself (BRIEF_SECONDS)."""
        with self._lock:
            if self.asked.is_set():
                return
            self._deadline = time.monotonic() + HAND_OVER_SECONDS
            self.asked.set()
            log.info('worker_stop_requested', extra={'jobs': len(self._held)})
            for held in self._held:
                self._begin(held)

    def _begin(self, held):
        if not held.brief:
            held.break_off()
        thread = threading.Thread(target=self._hand_over, args=(held,), name='job-hand-over', daemon=True)
        self._begun.append((held, thread))
        thread.start()

    def _hand_over(self, held):
        asked_at = self._deadline - HAND_OVER_SECONDS
        held.finish(asked_at + BRIEF_SECONDS, asked_at + STORE_SECONDS)
        if held.leaving.is_set() and held.save is not None:
            # Beside the hand-over, never before it: preparing a large schedule cannot be broken off. If it comes too
            # late, it is refused like every late write.
            until = min(time.monotonic() + SAVE_SECONDS, self._deadline)
            saver = threading.Thread(target=held.save, args=(until,), name='job-last-save', daemon=True)
            saver.start()
            saver.join(max(0, until - time.monotonic()))
        try:  # a job that has ended meanwhile is left alone
            self._write(held.job_id, held.attempt, organisation_id=held.organisation_id, deadline=self._deadline)
        finally:
            held.handed.set()

    def wait(self):
        """Until every job is handed over or the time for it is up. The process may end right after, so a hand-over that
        still waits for the database is said here: its own words would come too late."""
        with self._lock:
            begun, until = list(self._begun), self._deadline
        for _, thread in begun:
            thread.join(max(0, until - time.monotonic()))
        for held, _ in begun:
            if not held.handed.is_set() and held.say_unfinished():
                log.warning('job_hand_over_unfinished', extra={'job_id': held.job_id, 'attempt': held.attempt})

    def listen(self, wake):
        """Act on SIGTERM; returns what ends that. Only the main thread may do this.

        Python runs a handler in the main thread, which can be inside the solver for minutes. So the signal also wakes a
        thread of its own, which does the work. A second SIGTERM finds it done."""
        if threading.current_thread() is not threading.main_thread():
            return lambda: None
        reader, writer = socket.socketpair()
        writer.setblocking(False)

        def watch():
            while (number := reader.recv(1)) != bytes([signal.SIGTERM]):
                if not number:
                    reader.close()
                    return
            end = time.monotonic() + END_SECONDS
            self.ask()
            wake()
            self.wait()
            time.sleep(max(0, end - time.monotonic()))
            log.warning('worker_stop_cut_short', extra={'seconds': END_SECONDS})
            os._exit(128 + signal.SIGTERM)

        def in_the_main_thread(_signal, _frame):
            if self.sleeping:
                self.sleeping = False  # once only: another signal must not break off the wait for the hand-over
                self.ask()
                raise SystemExit(0)

        # The wake-up first: with the handler alone, a signal would be taken and wake nobody.
        earlier = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)
        previous = signal.signal(signal.SIGTERM, in_the_main_thread)
        threading.Thread(target=watch, name='orderly-stop', daemon=True).start()

        def end():
            signal.signal(signal.SIGTERM, previous)
            signal.set_wakeup_fd(earlier)
            writer.close()
        return end
