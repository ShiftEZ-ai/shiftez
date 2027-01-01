"""Real client reads held across a live change, a refresh or cancellation."""
import json

from .test_client_autoschedule_live import node
from .test_client_fairness_reads import DIST


def read_race(client_modules, body):
    return node(client_modules, 'api.js', f"""
        globalThis.localStorage={{getItem:()=>null,setItem(){{}},removeItem(){{}}}};
        const fair=await import({json.dumps((client_modules / 'fairness.js').as_uri())});
        const path={json.dumps(DIST)}, options={{scopes:['publication'],cap:3}};
        const held=Promise.withResolvers(), sent=[];
        globalThis.fetch=async url=>{{
            const version=sent.push(url);
            if(version===1)await held.promise;
            return Response.json({{version}});
        }};
        const publish=()=>m.forgetReads(new Set(['publication']));
        const read=()=>m.keptRead('rota|'+path,()=>m.get(path),options);
        const early=()=>{{globalThis.rotaEarly={{cookies:'',taken:false,replies:new Map([
            [path,{{reply:fetch(path),at:Date.now(),answered:0,stop:new AbortController()}}]
        ])}};}};
        const result=p=>p.then(data=>data.version,error=>error.code);
        {body}
    """)


def test_publication_refresh_finishes_first_and_answers_every_fairness_reader(client_modules):
    got = read_race(client_modules, """
        const ask=()=>result(fair.fairnessRead(path));
        const first=ask(), joined=ask();publish();
        const refresh=await ask();held.resolve();
        console.log(JSON.stringify([await first,await joined,refresh,await ask(),sent.length]));
    """)
    assert got == [2, 2, 2, 2, 2]


def test_shared_get_refresh_cannot_join_the_invalidated_request_under_a_composite_key(client_modules):
    got = read_race(client_modules, """
        const first=read(),joined=read();publish();
        const refresh=read(),before=sent.length;
        held.resolve();
        const values=await Promise.all([first,joined,refresh,read()].map(entry=>result(entry.p)));
        console.log(JSON.stringify({before,values,sent,first:first.data.version}));
    """)
    assert got == {'before': 2, 'values': [2, 2, 2, 2], 'sent': [DIST, DIST], 'first': 2}


def test_invalidated_read_stays_pending_until_the_replacement_lands(client_modules):
    got = read_race(client_modules, """
        const second=Promise.withResolvers(),started=Promise.withResolvers();
        const first=read();publish();
        globalThis.fetch=async url=>{sent.push(url);started.resolve();await second.promise;return Response.json({version:2});};
        held.resolve();await started.promise;
        const before=[first.done,first.data];second.resolve();
        const value=await result(first.p);
        console.log(JSON.stringify({before,value,after:[first.done,first.data.version],next:await result(read().p),sent}));
    """)
    assert got == {'before': [False, None], 'value': 2, 'after': [True, 2], 'next': 2, 'sent': [DIST, DIST]}


def test_repeated_invalidation_is_bounded_and_never_caches_an_invalidated_answer(client_modules):
    got = read_race(client_modules, """
        const first=read();publish();
        globalThis.fetch=async url=>{
            const version=sent.push(url);if(version===2)publish();else if(version===3)queueMicrotask(publish);
            return Response.json({version});
        };
        held.resolve();
        const refused=await result(first.p),count=sent.length;
        console.log(JSON.stringify([refused,count,first.done,await result(read().p)]));
    """)
    assert got == ['READ_UNAVAILABLE', 3, False, 4]


def test_queued_refresh_coalesces_changes_before_it_starts(client_modules):
    got = read_race(client_modules, """
        options.queueBehindInFlight=true;
        const first=read();publish();const next=read();publish();const joined=read();
        const before=sent.length;held.resolve();
        console.log(JSON.stringify([before,await result(first.p),await result(next.p),await result(joined.p),sent.length]));
    """)
    assert got == [1, 2, 2, 2, 2]


def test_healthy_unrelated_and_projection_changes_preserve_a_single_get(client_modules):
    got = read_race(client_modules, """
        const first=read(),same=read();
        m.forgetReads(new Set(['workspace']));const unrelated=read();
        m.forgetReads(new Set(['publication']),null,true);const projection=read();
        held.resolve();
        console.log(JSON.stringify([same===first,unrelated===first,projection===first,await result(first.p),sent.length]));
    """)
    assert got == [True, True, True, 1, 1]


def test_save_invalidates_a_taken_fairness_reply_only_once(client_modules):
    got = read_race(client_modules, """
        early();const first=fair.fairnessRead(path);
        dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'people.update'}}));
        const second=fair.fairnessRead(path);held.resolve();
        console.log(JSON.stringify([await result(first),await result(second),sent.length]));
    """)
    assert got == [2, 2, 2]


def test_taken_startup_reply_without_a_kept_reader_is_replaced_after_publication(client_modules):
    got = read_race(client_modules, """
        early();const first=m.request(path);publish();held.resolve();
        console.log(JSON.stringify([await result(first),sent.length]));
    """)
    assert got == [2, 2]


def test_no_startup_replacement_after_page_leave(client_modules):
    got = read_race(client_modules, """
        early();const first=m.get(path);m.leavePage();publish();held.resolve();
        console.log(JSON.stringify([await result(first),sent.length]));
    """)
    assert got == ['PAGE_LEFT', 1]


def test_explicit_drop_of_an_invalidated_read_does_not_restart_it(client_modules):
    got = read_race(client_modules, """
        const first=read();publish();m.forgetRead('rota|'+path,options);held.resolve();
        console.log(JSON.stringify([await result(first.p),sent.length]));
    """)
    assert got == ['PAGE_LEFT', 1]


def test_page_leave_cancels_queued_replacement_even_if_the_original_ignores_abort(client_modules):
    got = read_race(client_modules, """
        options.queueBehindInFlight=true;
        const ask=()=>result(m.keptRead(path,()=>m.request(path),options).p);
        const first=ask();publish();const second=ask();m.leavePage();held.resolve();
        console.log(JSON.stringify([await first,await second,sent.length]));
    """)
    assert got == ['PAGE_LEFT', 'PAGE_LEFT', 1]


def test_logout_prevents_queued_refresh_from_reading_in_another_session(client_modules):
    got = read_race(client_modules, """
        options.queueBehindInFlight=true;
        const first=result(read().p);publish();const second=result(read().p);
        m.clearSessionState();held.resolve();
        console.log(JSON.stringify([await first,await second,sent.length]));
    """)
    assert got == ['SESSION_CHANGED', 'SESSION_CHANGED', 1]


def test_logout_detaches_a_queued_refresh_even_when_the_old_fetch_succeeds(client_modules):
    got = read_race(client_modules, """
        options.queueBehindInFlight=true;
        // Bypass get() so the old fetch succeeds despite logout. The queue must guard both callers itself.
        const ask=()=>m.keptRead(path,async()=>(await fetch(path)).json(),options);
        const first=ask();publish();const queued=ask();
        const old=Promise.all([result(first.p),result(queued.p)]);
        const before=[first!==queued,m.keptAnswers(options).get(path)===queued,queued.queued,sent.length];
        m.clearSessionState();
        const cleared=m.keptAnswers(options).size;
        const fresh=ask(),started=sent.length;
        held.resolve();
        const previous=await old,current=await result(fresh.p);
        console.log(JSON.stringify({before,cleared,started,previous,current,
            empty:[first,queued].every(entry=>!entry.done&&entry.data===undefined),
            cached:ask()===fresh,sent}));
    """)
    assert got == {
        'before': [True, True, True, 1], 'cleared': 0, 'started': 2,
        'previous': ['SESSION_CHANGED', 'SESSION_CHANGED'], 'current': 2,
        'empty': True, 'cached': True, 'sent': [DIST, DIST],
    }


def test_eviction_does_not_invalidate_an_in_flight_read(client_modules):
    got = read_race(client_modules, """
        options.cap=1;
        const first=read();await m.keptRead('/other',()=>m.get('/other'),options).p;held.resolve();
        console.log(JSON.stringify([await result(first.p),sent]));
    """)
    assert got == [1, [DIST, '/other']]
