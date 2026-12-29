"""A merge preview asked for again reads the rota's revision and nothing else (drafts.ts mergePanel)."""
from .test_client_app_fragments import cut, node


def test_a_new_merge_preview_reads_only_the_rotas_revision(client_modules):
    """The rota moved on while its merge preview failed: Try again asks the summary's small view for the revision, and
    previews against that one. The full summary carries every session and finding of the rota."""
    source = (client_modules / 'drafts.js').read_text(encoding='utf-8')
    got = node(r"""
const reads=[],previews=[],buttons=[];let ready;const previewed=()=>new Promise(r=>{ready=r;});
const get=async path=>{reads.push(path);return {workspace_id:'rota',revision:8,worker_liveness:'alive',worker_heartbeat_max_age_seconds:60};};
const mergeJob=async(kind,_payload,rota,revision)=>{previews.push([kind,rota.revision,revision]);queueMicrotask(()=>setImmediate(ready));
  if(previews.length===1)throw new Error('The draft or the rota changed meanwhile. Preview the merge again.');return null;};
const body={isConnected:true,append(){},replaceChildren(){}},dockPanel=o=>o.build({body,close(){}});
const working=()=>null,note=()=>null,el=()=>null,bidi=s=>s,labelOf=r=>r?.name||'',sessionChanged=()=>false,button=(label,run)=>buttons.push([label,run]);
""" + cut(source, r'\n(?:export )?(async function mergePanel\(.*?\n\})\n') + r"""
let done=previewed();await mergePanel({id:'draft',name:'Synthetic draft'},{rota:{id:'rota',name:'Synthetic rota',revision:7}});await done;
const before=[...reads],[label,again]=buttons.at(-1);
done=previewed();await again();await done;
console.log(JSON.stringify({before,label,reads,previews}));
""")
    assert got == {'before': [], 'label': 'Try again', 'reads': ['/api/workspaces/rota/summary?view=worker'],
                   'previews': [['workspace.merge.preview', 7, 7], ['workspace.merge.preview', 8, 8]]}
