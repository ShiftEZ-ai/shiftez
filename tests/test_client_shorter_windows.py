"""#4685: explanations stand behind "?", what a decision does stays in view."""
from tests.test_client_read_recovery import run as run_dom


def test_only_the_next_setup_step_explains_itself(client_modules):
    run_dom(client_modules, r"""
const {setupGuidePage}=await mod('setup_guide.js');
const step=(id,count)=>({id,title:'Step '+id,why:'Why '+id+'.',icon:'people',count,unit:'items',go(){},goLabel:'Open'});
setupGuidePage(main,[step('a',1),step('b',0),step('c',0)]);
const steps=main.querySelectorAll('.setup-step'),of=name=>steps.find(n=>n.textContent.includes('Step '+name));
assert.ok(of('b').textContent.includes('Why b.'));
assert.ok(!of('c').textContent.includes('Why c.'));
const help=of('c').querySelector('[data-help]');
assert.equal(help.getAttribute('aria-label'),'About Step c');assert.equal(help.getAttribute('data-tip'),'Why c.');
assert.equal(of('a').querySelector('[data-help]').getAttribute('data-tip'),'Why a.');  // a done step keeps it too
assert.equal(of('b').querySelector('[data-help]'),null);
""")


def test_the_calendar_windows_keep_what_decides_and_fold_how_it_works(client_modules):
    run_dom(client_modules, r"""
const {dateSetEntries}=await mod('date_sets.js'),{operatingCalendarFields}=await mod('resource_forms.js');
const entries=dateSetEntries().wrap,said=entries.textContent,tips=n=>n.querySelectorAll('[data-help]').map(b=>b.getAttribute('data-tip')).join(' ');
assert.doesNotMatch(said,/Umm al-Qura calendar;|final day/);assert.match(tips(entries),/Umm al-Qura calendar.*final day of the last day’s month/);
assert.equal(entries.querySelector('h3').textContent,'Entries');
ctx.catalogues.date_sets=[{id:'s1',name:'Fictional holidays',active:true,entries:[]}];
const hours=operatingCalendarFields(ctx,{definition:{schema_version:1,timezone:'UTC',week:[],overrides:[],date_set_rules:[]}}).wrap;
assert.match(hours.textContent,/Days without opening hours are closed\./);
assert.match(hours.textContent,/The first rule that matches a day applies\. A date override comes before every rule\./);
assert.match(tips(hours),/For overnight opening, add hours on both dates/);
""")
