"""An empty settings page is its title and its one action: what the kind is for waits behind the "?" beside its name."""
from tests.test_client_read_recovery import run as run_dom


def test_only_a_name_that_does_not_say_what_it_is_keeps_a_line(client_modules):
    run_dom(client_modules, r"""
const {CONFIG_KINDS,emptyLineOf,helpOf,purposeOf}=await mod('config_kinds.js');
const lists=Object.keys(CONFIG_KINDS).filter(k=>CONFIG_KINDS[k].purpose);
assert.deepEqual(lists.filter(k=>CONFIG_KINDS[k].line).sort(),['contact_types','mentorships','resource_pools','scheduling_groups','tags']);
// What a kind changes in scheduling stays in view, with or without records.
assert.equal(emptyLineOf('programme_calendar_entries'),'They inform planning but never create leave.');
assert.equal(emptyLineOf('locations'),'');
for(const kind of lists){
  assert.ok(helpOf(kind,true).includes(CONFIG_KINDS[kind].purpose),kind);
  // Nothing is lost: the line and the help together say the purpose and the effect.
  assert.ok((helpOf(kind,true)+' '+emptyLineOf(kind)).includes(CONFIG_KINDS[kind].effect||''),kind);
  assert.equal(helpOf(kind,false),CONFIG_KINDS[kind].purpose);
}
assert.equal(helpOf('mentorships',true),purposeOf('mentorships'));
""")


def test_an_empty_tag_list_shows_its_line_its_action_and_its_help(client_modules):
    run_dom(client_modules, r"""
const {tagsPage}=await mod('tags.js'),{CONFIG_KINDS}=await mod('config_kinds.js');
ctx.catalogues.tags=[];ctx.catalogues.tag_members=[];
tagsPage(main,ctx,true);
const state=main.querySelector('.empty-state');
assert.equal(state.querySelector('h2').textContent,'No tags yet');
assert.equal(state.querySelector('p').textContent,CONFIG_KINDS.tags.line);
assert.equal(state.querySelectorAll('button').length,1);
const head=main.querySelector('.section-head'),help=head.querySelector('[data-help]');
assert.equal(help.getAttribute('aria-label'),'About Tags');assert.equal(help.getAttribute('data-tip'),CONFIG_KINDS.tags.purpose);
assert.equal(head.querySelector('h2').textContent,'Tags');
""")
