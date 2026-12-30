import { useState } from 'react'
import { Bdi, Button, StatusBadge } from '../../ui/primitives'
import { RuleSimulator } from './catalogue/Simulator'
import { RulesCatalogue } from './catalogue/rulesCatalogue'
import { RuleLineEditor } from './editor/RuleLineEditor'
import { blueprintDrift } from './model/ruleModel'
import type { Rule } from './model/ruleModel'

export default function RulesWorkbench() {
  const [selected, setSelected] = useState<Rule>()
  const [lineId, setLineId] = useState<string>()
  const drift = selected ? blueprintDrift(selected) : null
  return <div className="space-y-6"><RulesCatalogue onSelect={rule => { setSelected(rule); setLineId(undefined) }} />{selected ? <section className="space-y-3" aria-label="Selected rule"><div className="flex flex-wrap items-center justify-between gap-2"><div><h2 className="text-lg font-semibold"><Bdi>{selected.name ?? selected.kind}</Bdi></h2><p className="text-sm text-muted"><Bdi>{selected.kind}</Bdi></p></div><Button variant="ghost" onClick={() => setSelected(undefined)}>Close</Button></div>{drift?.drifted ? <div className="rounded-panel border border-warn-line bg-warn-soft px-3 py-2" role="status"><StatusBadge status="warn">Blueprint drift</StatusBadge><span className="ml-2 text-sm">This rule differs from the organisation blueprint. Review before proposing changes.</span></div> : null}<div className="flex flex-wrap gap-2">{selected.lines.map(line => <Button variant={lineId === line.id ? 'secondary' : 'outline'} key={line.id} onClick={() => setLineId(line.id)}>{line.id}</Button>)}</div>{lineId ? <RuleLineEditor rule={selected} line={selected.lines.find(line => line.id === lineId)!} /> : <p className="text-muted">Choose a line to review its conditions and proposal diff.</p>}</section> : null}<RuleSimulator rules={selected ? [selected] : []} /></div>
}
