"""A running auto-schedule run without a sign of its worker says so, and only then (issue 4259). The page watches two signs in each
status answer (the job's heartbeat, the last sign of the worker that holds it) and counts by its own clock how long neither
changes: no time from another machine is compared with it. Real compiled client modules in Node."""
import json

import pytest

from .test_client_autoschedule_live import node

SILENT = ('No sign of life from the scheduler for over a minute. If it has stopped, the run is taken up again, or you see here '
          'how it ended.')
LAST = ('No sign of life from the scheduler for over a minute. If it has stopped, this was the run’s last attempt, so it is not '
        'started again.')


def watch(client_modules, body):
    """`answer(at, beat, seen)`: a status answer at that second of the page's clock; `at` says what the page shows then."""
    return node(client_modules, 'generation_options.js', f"""
const r=await import({json.dumps((client_modules / 'run_watch.js').as_uri())});
const run={{id:'j1',kind:'generation',status:'running',attempts:1,last_attempt:false,progress:{{stage:'summarizing'}}}};
const says=job=>r.runSilent(job)?r.runSilentWords(job):m.generationLiveness(job).label;
const answer=(at,beat,seen,more={{}})=>{{const job={{...run,heartbeat_at:beat,worker_seen_at:seen,...more}};r.noteRunAnswer(job,at*1000);return says(job);}};
// Every 3 s, as the page reads a run: the seconds at which it says something.
const said=(from,to,sign,more)=>{{const out=[];for(let at=from;at<=to;at+=3){{const words=answer(at,...sign(at),more);if(words)out.push([at,words]);}}return out;}};
{body}""")


def test_a_run_is_said_to_have_stopped_after_90_seconds_without_either_sign_until_one_changes(client_modules):
    out = watch(client_modules, """
const silent=said(0,99,()=>['b0','s0']);
console.log(JSON.stringify({silent,back:answer(102,'b0','s1'),after:said(105,189,()=>['b0','s1']),again:answer(192,'b0','s1'),
  taken:answer(195,'b1','s1',{attempts:2})}));""")
    assert out['silent'] == [[at, SILENT] for at in (90, 93, 96, 99)]
    assert out['back'] == '' and out['after'] == []  # the first changed sign ends it, and the 90 s start again
    assert out['again'] == SILENT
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
    assert out == {'before': [], 'woke': '', 'later': [], 'then': SILENT, 'slow': []}


def test_the_words_say_only_what_the_page_knows_and_a_screen_reader_hears_all_of_them(client_modules):
    """No answer foretells what the next worker does with the run; sure is only that a last attempt is the last."""
    out = watch(client_modules, """
said(0,87,()=>['b','s']);const first=answer(90,'b','s'),last=answer(91,'b','s',{last_attempt:true});
const up={worker_liveness:'running',worker_heartbeat_max_age_seconds:180};
const heard=job=>[m.generationAnnouncement(job,false,up),m.generationLiveness(job,up).said];
const queued={...run,status:'queued',error_code:'WORKER_LEASE_EXPIRED'};
console.log(JSON.stringify({first,last,silent:heard(run),label:m.generationLiveness(run,up).label,queued:heard(queued)}));""")
    waits = 'The run was interrupted and waits for the scheduler to take it up again. Restarted · attempt 2'
    assert out == {'first': SILENT, 'last': LAST, 'label': 'No sign of life', 'silent': ['4/5 Checking result. ' + SILENT[:-1], SILENT],
                   'queued': ['Waiting for the scheduler to restart. ' + waits, waits]}


def test_an_answer_of_an_older_server_starts_the_silence_again_and_says_nothing(client_modules):
    """During an update both versions answer in turn. An older one knows neither the worker's sign nor the last attempt: a
    last attempt never turns into another word, and no earlier warning stays beside a worker that may be alive."""
    out = watch(client_modules, """
const old=at=>{const job={...run,heartbeat_at:'b'};delete job.last_attempt;r.noteRunAnswer(job,at*1000);return says(job);};
const last={last_attempt:true},signs=()=>['b','s'];
const warned=said(0,90,signs,last),between=old(93),after=answer(96,'b','s',last),later=said(99,183,signs,last),again=answer(186,'b','s',last);
// A worker that lives, seen by the new version only: old and new answers in turn, for ten minutes.
const turns=[];for(let at=200;at<=800;at+=6){turns.push(answer(at,'b1','s1'),old(at+3));}
console.log(JSON.stringify({warned,between,after,later,again,turns:turns.filter(Boolean)}));""")
    assert out == {'warned': [[90, LAST]], 'between': '', 'after': '', 'later': [], 'again': LAST, 'turns': []}


def test_only_the_run_followed_is_said_to_be_silent(client_modules):
    out = watch(client_modules, """
said(0,87,()=>['b','s']);const silent=answer(90,'b','s');
console.log(JSON.stringify([silent,r.runSilent({...run,id:'other'}),r.runSilent({...run,status:'succeeded'})]));""")
    assert out == [SILENT, False, False]


def test_a_run_that_waits_for_its_recovery_says_what_is_saved_and_when_it_is_tried_again(client_modules):
    """The server says so itself, so no silence is counted first; a time that has passed is not named."""
    out = watch(client_modules, """
const now=Date.parse('2026-12-24T10:00:00Z'),wait=(next,saved=true)=>({...run,recovery_wait:{next_try_at:next,schedule_saved:saved}});
const words=job=>r.runWaitsWords(job,now,iso=>iso.slice(11,16)),live=m.generationLiveness(wait('2026-12-24T10:15:00Z'),null,now);
console.log(JSON.stringify([words(wait('2026-12-24T10:15:00Z')),words(wait('2026-12-24T10:00:00Z')),words(wait('2026-12-24T10:15:00Z',false)),
  [live.state,live.nonresponding,live.label,live.said],r.runWaits({...run,recovery_wait:null}),
  r.runWaits({...wait('2026-12-24T10:15:00Z'),status:'succeeded'})]));""")
    end = ' You can wait, or cancel and run again.'
    assert out == [
        'Your schedule is saved but not finished yet. Next try about 10:15.' + end,
        'Your schedule is saved but not finished yet. Next try soon.' + end,
        'The run was interrupted and could not be taken up again yet. Next try about 10:15.' + end,
        ['stalled', True, 'Waits for its next try', 'Your schedule is saved but not finished yet. It is tried again.' + end],
        False, False]


def test_a_run_whose_scheduler_was_stopped_for_an_update_says_that_it_goes_on(client_modules):
    """`handed_over` names the attempt that the stopped worker gave back (issue 4562)."""
    out = watch(client_modules, """
const show=more=>{const l=m.generationLiveness({...run,...more});return [l.state,l.nonresponding,l.label,l.said??''];};
const given={attempts:1,handed_over:1},taken={attempts:2,handed_over:1};
const read={given:show(given),queued:show({...given,status:'queued'}),taken:show(taken),later:show({attempts:3,handed_over:null}),
  ended:r.runHandedOver({...run,...taken,status:'succeeded'}),older:r.runHandedOver(run),
  spoken:m.generationAnnouncement({...run,...taken}),
  waits:show({...given,recovery_wait:{next_try_at:'2026-12-24T10:15:00Z',schedule_saved:false}})[2]};
said(0,99,()=>['b0','s0'],given);
console.log(JSON.stringify({...read,silent:show(given)[2]}));""")
    goes_on = 'The scheduler was restarted, your run goes on.'
    assert out['given'] == ['active', False, 'Restarting', 'The scheduler is being restarted. Your run then goes on.']
    assert out['queued'] == ['requeued', False, 'Restarted', goes_on]
    assert out['taken'] == ['active', False, 'Restarted', goes_on]
    assert out['later'] == ['active', False, 'Restarted · attempt 3', '']
    assert not out['ended'] and not out['older']
    assert out['spoken'].endswith(goes_on[:-1])
    # If no worker comes, or the next one cannot take it up, that is said instead.
    assert out['silent'] == 'No sign of life' and out['waits'] == 'Waits for its next try'
