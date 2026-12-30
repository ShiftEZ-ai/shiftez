import {lazy,type LazyExoticComponent,type ComponentType} from 'react'
export type RouteEntry={path:string;aliases?:string[];phone?:boolean;capability?:string;component:LazyExoticComponent<ComponentType>}
const Placeholder=()=>null
export const ROUTE_ALIASES:Record<string,string>={'/rota':'/schedule','/duties':'/schedule','/people':'/people'}
export const routeManifest:RouteEntry[]=[
 {path:'/schedule',aliases:['/rota','/duties'],phone:true,component:lazy(async()=>({default:Placeholder}))},
 {path:'/people',phone:true,component:lazy(async()=>({default:Placeholder}))},
 {path:'/rules',phone:false,capability:'rules:read',component:lazy(async()=>({default:Placeholder}))},
 {path:'/settings',phone:false,capability:'settings:read',component:lazy(async()=>({default:Placeholder}))},
]
export function resolveRoute(path:string){const canonical=ROUTE_ALIASES[path]??path; return routeManifest.find(route=>route.path===canonical)}
