"""A running auto-schedule run whose worker stopped says so, and only then (issue 4259). The page watches two signs in each
status answer (the job's heartbeat, the last sign of the worker that holds it) and counts by its own clock how long neither
changes: no time from another machine is compared with it. Real compiled client modules in Node."""
import json

import pytest

from .test_client_autoschedule_live import node

RESUMES = ('The run stopped. It is taken up again by itself, unless the scheduler or something else it depends on has changed. '
           'In that case, run auto-schedule again.')


def watch(client_modules, body):
    """`answer(at, beat, seen)`: a status answer at that second of the page's clock; `at` says what the page shows then."""
    return node(client_modules, 'generation_options.js', f"""
const r=await import({json.dumps((client_modules / 'run_watch.js').as_uri())});
const run={{id:'j1',kind:'generation',status:'running',attempts:1,if_worker_lost:'resumes',progress:{{stage:'summarizing'}}}};
const says=job=>r.runStopped(job)?r.runStoppedWords(job):m.generationLiveness(job).label;
const answer=(at,beat,seen,more={{}})=>{{const job={{...run,heartbeat_at:beat,worker_seen_at:seen,...more}};r.noteRunAnswer(job,at*1000);return says(job);}};
// Every 3 s, as the page reads a run: the seconds at which it says something.
const said=(from,to,sign,more)=>{{const out=[];for(let at=from;at<=to;at+=3){{const words=answer(at,...sign(at),more);if(words)out.push([at,words]);}}return out;}};
{body}""")


def test_a_run_is_said_to_have_stopped_after_90_seconds_without_either_sign_until_one_changes(client_modules):
    out = watch(client_modules, """
const silent=said(0,99,()=>['b0','s0']);
console.log(JSON.stringify({silent,back:answer(102,'b0','s1'),after:said(105,189,()=>['b0','s1']),again:answer(192,'b0','s1'),
  taken:answer(195,'b1','s1',{attempts:2})}));""")
    assert out['silent'] == [[at, RESUMES] for at in (90, 93, 96, 99)]
    assert out['back'] == '' and out['after'] == []  # the first changed sign ends it, and the 90 s start again
    assert out['again'] == RESUMES
    assert out['taken'] == 'Restarted · attempt 2'


@pytest.mark.parametrize(('name', 'sign'), [
    # Measured on a large department on a busy machine: one sign silent for 154 s, both at once for 47 s.
    ('its heartbeat waits for the save', "at=>['b0','s'+Math.floor(at/47)]"),
    ('its own sign is late', "at=>['b'+Math.floor(at/47),'s0']"),
    ('both pause together', "at=>['b'+Math.floor(at/48),'s'+Math.floor(at/48)]"),
    ('one full memory clean-up', "at=>['b'+Math.floor(at/9),'s'+Math.floor(at/18)]"),
])
def test_a_slow_but_living_worker_is_never_said_to_have_stopped(client_modules, name, sign):
    assert watch(client_modules, f"console.log(JSON.stringify(said(0,600,{sign})));") == [], name


@pytest.mark.parametrize('hours', [-10 / 60, 10 / 60, 5])
def test_a_worker_whose_clock_is_wrong_is_not_said_to_have_stopped(client_modules, hours):
    """The signs carry the worker's clock, which may differ from the server's and the page's."""
    out = watch(client_modules, f"""
const clock=at=>new Date(Date.now()+{hours}*3600e3+at*1000).toISOString();
const worker={{worker_liveness:'not_responding',worker_heartbeat_max_age_seconds:180}};  // as the server's clock would judge it
console.log(JSON.stringify([said(0,300,at=>[clock(at),clock(at-at%10)]),
  m.generationLiveness({{...run,heartbeat_at:clock(300),worker_seen_at:clock(300)}},worker).label]));""")
    assert out == [[], '']


def test_only_time_in_which_the_server_answered_counts(client_modules):
    """A sleeping laptop, a background tab or a lost connection: the 90 s start again with the first new answer."""
    out = watch(client_modules, """
const before=said(0,87,()=>['b0','s0']),woke=answer(687,'b0','s0'),later=said(690,774,()=>['b0','s0']),then=answer(777,'b0','s0');
// Background: one answer each 30 s for ten minutes says nothing either.
const slow=[];for(let at=1000;at<=1600;at+=30)slow.push(answer(at,'b9','s9'));
console.log(JSON.stringify({before,woke,later,then,slow:slow.filter(Boolean)}));""")
    assert out == {'before': [], 'woke': '', 'later': [], 'then': RESUMES, 'slow': []}


def test_the_words_promise_no_new_attempt_that_may_not_come(client_modules):
    out = watch(client_modules, """
const stopped=loss=>{said(0,87,()=>['b','s'],{id:loss});return answer(90,'b','s',{id:loss,if_worker_lost:loss});};
const queued={...run,status:'queued',error_code:'WORKER_LEASE_EXPIRED'},up={worker_liveness:'running',worker_heartbeat_max_age_seconds:180};
console.log(JSON.stringify([...['resumes','last_attempt','time_used','unknown'].map(stopped),r.runStoppedWords(queued),
  m.generationAnnouncement(queued,false,up)]));""")
    assert out == [RESUMES, 'The run stopped. This was its last attempt, so it will not be taken up again.',
                   'The run stopped. Its search time is used up, so it will not be taken up again.', 'The run stopped.',
                   RESUMES, 'Waiting for the scheduler to restart. ' + RESUMES[:-1] + '. Restarted · attempt 2']


def test_an_answer_without_the_workers_sign_says_nothing(client_modules):
    """The rota's job list, and an older server: the watch neither counts such an answer nor forgets what it knows."""
    out = watch(client_modules, """
said(0,87,()=>['b','s']);const listed={...run,heartbeat_at:'b'};r.noteRunAnswer(listed,88_000);
console.log(JSON.stringify([says(listed),answer(90,'b','s'),says(listed),r.runStopped({...listed,id:'other'}),r.runStopped({...listed,status:'succeeded'})]));""")
    assert out == ['', RESUMES, RESUMES, False, False]
