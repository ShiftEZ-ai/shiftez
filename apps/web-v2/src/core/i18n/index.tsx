import {createContext,useContext,useEffect,useState,type ReactNode} from 'react'
const messages:Record<string,string>={optional:'optional',required:'required',
  rotaPrint: 'Print',
  rotaExports: 'Exports',
  rotaExport: 'Export to Excel',
  rotaClose: 'Close',
  rotaSource: 'Rota version',
  rotaChoose: 'Choose a rota version',
  rotaDraft: 'Draft, not published',
  rotaRevision: 'Draft, not published · revision {version}',
  rotaPublished: 'Published · version {version}',
  rotaPrevious: 'Previously published · version {version}',
  rotaScope: 'Reporting copy · Whole rota, all dates and people. View filters do not apply.',
  rotaDownload: 'Download Excel report (.xlsx)',
  rotaMore: 'Load more rotas',
  rotaLoading: 'Loading rotas…',
  rotaEmpty: 'No rotas are available to download.',
  rotaDenied: 'You do not have access to rota reports.',
  rotaLoadFailed: 'Some rotas could not be loaded. Reload the list to try again.',
  rotaReload: 'Reload rotas',
  rotaBusy: 'Preparing Excel report…',
  rotaSent: 'Download started.',
  rotaChanged: 'This rota changed. Reload the list and choose a version again.',
  rotaMissing: 'This rota is unavailable. Reload the list and choose another rota.',
  rotaSignIn: 'Your session expired. Sign in again.',
  rotaTooLarge: 'This rota is too large for a single report. Choose a smaller rota.',
  rotaLimit: 'Too many downloads. Try again in a moment.',
  rotaFailed: 'Could not download the report. Try again.',
}
export function t(key:string, vars:Record<string,string|number>={}){return (messages[key]??key).replace(/\{(\w+)\}/g,(_,k)=>String(vars[k]??''))}
export function formatDateTime(value:Date|string, timeZone='UTC'){return new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'short',timeZone}).format(new Date(value))}
const DirectionContext=createContext<'ltr'|'rtl'>('ltr')
export function DirectionProvider({dir='ltr',children}:{dir?:'ltr'|'rtl';children:ReactNode}){const [current,setCurrent]=useState(dir); useEffect(()=>{document.documentElement.dir=current},[current]); return <DirectionContext.Provider value={current}>{children}</DirectionContext.Provider>}
export const useDirection=()=>useContext(DirectionContext)
