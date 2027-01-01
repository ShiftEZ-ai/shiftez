import {createContext,useContext,useEffect,useState,type ReactNode} from 'react'
const messages:Record<string,string>={
  optional:'optional', required:'required',
  supportAccess: 'Support access',
  supportReadOnly: 'Read only',
  supportUntil: 'Until',
  supportLeave: 'Leave',
  supportLeaving: 'Leaving…',
  supportRefused: 'Leave was refused. Reload to check your session.',
  supportUnconfirmed: 'Couldn’t confirm whether you left support access.',
  supportCheck: 'Check session',
  supportChecking: 'Checking session…',
}
export function t(key:string, vars:Record<string,string|number>={}){return (messages[key]??key).replace(/\{(\w+)\}/g,(_,k)=>String(vars[k]??''))}
export function formatDateTime(value:Date|string, timeZone='UTC'){return new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'short',timeZone}).format(new Date(value))}
const DirectionContext=createContext<'ltr'|'rtl'>('ltr')
export function DirectionProvider({dir='ltr',children}:{dir?:'ltr'|'rtl';children:ReactNode}){const [current,setCurrent]=useState(dir); useEffect(()=>{document.documentElement.dir=current},[current]); return <DirectionContext.Provider value={current}>{children}</DirectionContext.Provider>}
export const useDirection=()=>useContext(DirectionContext)
