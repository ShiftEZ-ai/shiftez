import {StrictMode} from 'react'
import {createRoot} from 'react-dom/client'
import {QueryClientProvider} from '@tanstack/react-query'
import {queryClient} from './core/query/client'
import {DirectionProvider} from './core/i18n/index'
import {AppShell} from './shell/AppShell'
import {useState} from 'react'
import {Dialog,Popover,Menu,Tooltip,Combobox,Select,Button} from './ui/primitives'
import './styles/app.css'
function CspSpike(){const [dialog,setDialog]=useState(false); return <div data-testid="csp-spike"><Button onClick={()=>setDialog(true)}>Dialog</Button><Dialog open={dialog} onOpenChange={setDialog} title="Dialog"><Button onClick={()=>setDialog(false)}>Close</Button></Dialog><Popover label="Popover">Popover content</Popover><Menu label="Menu" items={[{label:'Item'}]}/><Tooltip label="Tip"><Button>Tooltip</Button></Tooltip><Combobox ariaLabel="Combobox" options={[{value:'a',label:'Alpha'}]}/><Select ariaLabel="Select" options={[{value:'a',label:'Alpha'}]}/></div>}
createRoot(document.getElementById('root')!).render(<StrictMode><QueryClientProvider client={queryClient}><DirectionProvider>{location.search.includes('csp-spike')?<CspSpike/>:<AppShell/>}</DirectionProvider></QueryClientProvider></StrictMode>)
