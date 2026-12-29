"""Location labels stay hierarchical and descendant counts remain safe on malformed trees."""
from .test_client_read_recovery import run


def test_location_path_and_descendant_count(client_modules):
    script = r"""
const {locationPath,locationDescendantCount,locationHint}=await mod('location_paths.js');
const rows=[{id:'h',name:'Hospital'},{id:'f',name:'Floor 2',parent_id:'h'},{id:'r',name:'Room 4',parent_id:'f'},{id:'x',name:'Cycle',parent_id:'x'}];
assert.equal(locationPath(rows,'r'),'Hospital → Floor 2 → Room 4');
assert.equal(locationDescendantCount(rows,'h'),2);
assert.equal(locationHint(rows,'h'),'includes 2 child locations');
assert.equal(locationPath(rows,'x'),'Cycle');
"""
    run(client_modules, script)
