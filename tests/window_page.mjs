// A small page for Node with real event order (capture, bubble, stopPropagation), a real selector reader and radio groups.
// For whole windows of the client (review_windows.mjs), which need more of a page than the small fakes of the other tests.
export const failures=[];process.on('unhandledRejection',e=>failures.push(String(e?.stack||e)));
const camel=k=>k.replace(/-([a-z])/g,(_,c)=>c.toUpperCase()),kebab=k=>k.replace(/[A-Z]/g,c=>'-'+c.toLowerCase());
function split(s,by){const out=[];let d=0,q='',cur='';for(const c of s){if(q){cur+=c;if(c===q)q='';continue;}if(c==='"'||c==="'"){q=c;cur+=c;continue;}
  if('(['.includes(c))d++;if(')]'.includes(c))d--;if(!d&&by.includes(c)){out.push(cur);cur='';if(c==='>')out.push('>');continue;}cur+=c;}out.push(cur);return out.map(x=>x.trim()).filter(Boolean);}
function one(n,sel,scope){let s=sel;while(s){let m;
  if(m=s.match(/^\*/)){}else if(m=s.match(/^[a-zA-Z][\w-]*/)){if(n.tagName!==m[0].toUpperCase())return false;}
  else if(m=s.match(/^\.([\w-]+)/)){if(!n.classList.contains(m[1]))return false;}
  else if(m=s.match(/^#([\w-]+)/)){if(n.id!==m[1])return false;}
  else if(m=s.match(/^\[([\w-]+)(?:([~^$*|]?=)(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/)){const v=n.getAttribute(m[1]),w=m[3]??m[4]??m[5];
    if(v===null)return false;if(m[2]==='='&&v!==w||m[2]==='^='&&!v.startsWith(w)||m[2]==='*='&&!v.includes(w)||m[2]==='$='&&!v.endsWith(w)||m[2]==='~='&&!v.split(' ').includes(w))return false;}
  else if(m=s.match(/^:(is|where|not|has)\(/)){let d=0,i=m[0].length-1;for(;i<s.length;i++){if(s[i]==='(')d++;if(s[i]===')'&&!--d)break;}
    const inner=s.slice(m[0].length,i),hit=m[1]==='has'?n.all().some(x=>match(x,inner.replace(/^:scope/,''),scope)):match(n,inner,scope);if(m[1]==='not'?hit:!hit)return false;m=[s.slice(0,i+1)];}
  else if(m=s.match(/^:scope/)){if(n!==scope)return false;}
  else if(m=s.match(/^:disabled/)){if(!n.disabled)return false;}
  else if(m=s.match(/^:checked/)){if(!n.checked)return false;}
  else if(m=s.match(/^:[\w-]+(\([^)]*\))?/))return false;
  else throw new Error('selector '+sel);
  s=s.slice(m[0].length);}return true;}
function match(n,list,scope){return split(list,',').some(chain=>{const parts=split(chain,' >');let i=parts.length-1;if(!one(n,parts[i],scope))return false;
  const up=(node,i)=>{if(i<0)return true;if(parts[i]==='>'){const p=node.parentElement;return !!p&&one(p,parts[i-1],scope)&&up(p,i-2);}
    for(let p=node.parentElement;p;p=p.parentElement)if(one(p,parts[i],scope)&&up(p,i-1))return true;return false;};return up(n,i-1);});}
const stop=Symbol(),stopNow=Symbol();
class T{constructor(){this.ls=[];}
  addEventListener(t,f,o){const capture=o===true||!!o?.capture;if(!f||this.ls.some(l=>l.t===t&&l.f===f&&l.capture===capture))return;const l={t,f,capture,once:!!o?.once};this.ls.push(l);o?.signal?.addEventListener('abort',()=>{this.ls=this.ls.filter(x=>x!==l);});}
  removeEventListener(t,f,o){const capture=o===true||!!o?.capture;this.ls=this.ls.filter(l=>!(l.t===t&&l.f===f&&l.capture===capture));}
  run(ev,capture){for(const l of [...this.ls])if(l.t===ev.type&&(capture===null||l.capture===capture)&&this.ls.includes(l)){if(l.once)this.ls=this.ls.filter(x=>x!==l);
    Object.defineProperty(ev,'currentTarget',{value:this,configurable:true});(l.f.handleEvent||l.f).call(this,ev);if(ev[stopNow])return;}}
  dispatchEvent(ev){const path=[];for(let n=this;n;n=n.parentElement)path.push(n);if(this!==document&&this!==window&&path.at(-1)===document.documentElement)path.push(document,window);
    ev[stop]=ev[stopNow]=false;for(const [k,v] of Object.entries({target:this,composedPath:()=>path,stopPropagation(){ev[stop]=true;},stopImmediatePropagation(){ev[stop]=ev[stopNow]=true;}}))Object.defineProperty(ev,k,{value:v,configurable:true});
    for(const n of path.slice(1).reverse()){n.run(ev,true);if(ev[stop])return !ev.defaultPrevented;}
    this.run(ev,null);if(ev[stop]||!ev.bubbles)return !ev.defaultPrevented;
    for(const n of path.slice(1)){n.run(ev,false);if(ev[stop])break;}return !ev.defaultPrevented;}}
class N extends T{constructor(tag='#text',text=''){super();this.tagName=tag.toUpperCase();this.nodeName=this.tagName;this.kids=[];this.parentElement=null;this.attrs={};this._t=text;
    this.dataset=new Proxy({},{get:(_,k)=>typeof k==='string'?this.attrs['data-'+kebab(k)]:undefined,set:(_,k,v)=>{this.attrs['data-'+kebab(k)]=String(v);return true;},has:(_,k)=>'data-'+kebab(String(k)) in this.attrs,deleteProperty:(_,k)=>{delete this.attrs['data-'+kebab(k)];return true;}});
    this.style={setProperty(){},removeProperty(){},getPropertyValue(){return '';}};const cls=()=>(this.attrs.class||'').split(/\s+/).filter(Boolean);
    this.classList={add:(...c)=>{this.attrs.class=[...new Set([...cls(),...c])].join(' ');},remove:(...c)=>{this.attrs.class=cls().filter(x=>!c.includes(x)).join(' ');},contains:c=>cls().includes(c),toggle:(c,on)=>{const w=on??!cls().includes(c);w?this.classList.add(c):this.classList.remove(c);return w;}};}
  get className(){return this.attrs.class||'';}set className(v){this.attrs.class=String(v);}
  get id(){return this.attrs.id||'';}set id(v){this.attrs.id=String(v);}
  setAttribute(k,v){this.attrs[k]=String(v);}getAttribute(k){return k in this.attrs?this.attrs[k]:null;}hasAttribute(k){return k in this.attrs;}removeAttribute(k){delete this.attrs[k];}
  toggleAttribute(k,on){const w=on??!(k in this.attrs);if(w)this.attrs[k]='';else delete this.attrs[k];return w;}
  get textContent(){return this.tagName==='#TEXT'?this._t:this.kids.map(k=>k.textContent).join('');}set textContent(v){for(const k of this.kids)k.parentElement=null;this.kids=[];if(v!=='')this.append(String(v));}
  take(n){if(!(n instanceof N))n=new N('#text',String(n));n.remove();n.parentElement=this;return n;}
  append(...ns){for(const n of ns.flat())if(n!==null&&n!==undefined)this.kids.push(this.take(n));}appendChild(n){this.append(n);return n;}
  prepend(...ns){for(const n of ns.reverse())this.kids.unshift(this.take(n));}
  remove(){const p=this.parentElement;if(p){p.kids.splice(p.kids.indexOf(this),1);this.parentElement=null;}}
  before(...ns){const p=this.parentElement;if(p)for(const n of ns){const x=p.take(n);p.kids.splice(p.kids.indexOf(this),0,x);}}
  after(...ns){const p=this.parentElement;if(p)for(const n of ns.reverse()){const x=p.take(n);p.kids.splice(p.kids.indexOf(this)+1,0,x);}}
  replaceWith(...ns){this.before(...ns);this.remove();}insertBefore(n,r){if(r)r.before(n);else this.append(n);return n;}
  replaceChildren(...ns){this.textContent='';this.append(...ns);}
  get children(){return this.kids.filter(k=>k.tagName!=='#TEXT');}get childNodes(){return [...this.kids];}get firstChild(){return this.kids[0]||null;}get lastChild(){return this.kids.at(-1)||null;}
  get firstElementChild(){return this.children[0]||null;}get lastElementChild(){return this.children.at(-1)||null;}get parentNode(){return this.parentElement;}
  get nextElementSibling(){const c=this.parentElement?.children||[];return c[c.indexOf(this)+1]||null;}get previousElementSibling(){const c=this.parentElement?.children||[];return c[c.indexOf(this)-1]||null;}
  get isConnected(){let n=this;while(n.parentElement)n=n.parentElement;return n===document.documentElement;}
  contains(n){for(;n;n=n.parentElement)if(n===this)return true;return false;}
  all(){return this.children.flatMap(k=>[k,...k.all()]);}
  matches(s){return this.tagName!=='#TEXT'&&match(this,s,this);}closest(s){for(let n=this;n;n=n.parentElement)if(n.matches(s))return n;return null;}
  querySelectorAll(s){return this.all().filter(n=>match(n,s,this));}querySelector(s){return this.querySelectorAll(s)[0]||null;}
  get hidden(){return 'hidden' in this.attrs;}set hidden(v){this.toggleAttribute('hidden',!!v);}
  get disabled(){return 'disabled' in this.attrs;}set disabled(v){this.toggleAttribute('disabled',!!v);}
  get required(){return 'required' in this.attrs;}set required(v){this.toggleAttribute('required',!!v);}
  get open(){return 'open' in this.attrs;}set open(v){this.toggleAttribute('open',!!v);}
  get multiple(){return 'multiple' in this.attrs;}set multiple(v){this.toggleAttribute('multiple',!!v);}
  get type(){return this.attrs.type??(this.tagName==='TEXTAREA'?'textarea':this.tagName==='BUTTON'?'submit':this.tagName==='INPUT'?'text':'');}set type(v){this.attrs.type=String(v);}
  get checked(){return !!this._c;}set checked(v){this._c=!!v;if(v&&this.type==='radio'&&this.attrs.name)for(let r=this,p;;r=p){p=r.parentElement;if(p)continue;for(const n of [r,...r.all()])if(n!==this&&n.type==='radio'&&n.attrs.name===this.attrs.name)n._c=false;break;}}
  get options(){return this.querySelectorAll('option');}
  get value(){if(this.tagName==='SELECT'){const o=this.options;return (o.find(x=>x._s)||o.find(x=>!x.disabled)||{attrs:{}}).attrs.value??'';}return this._v??this.attrs.value??'';}
  set value(v){if(this.tagName==='SELECT'){for(const o of this.options)o._s=o.attrs.value===String(v);return;}if(this.tagName==='OPTION')this.attrs.value=String(v);this._v=String(v);}
  get selected(){return !!this._s;}set selected(v){this._s=!!v;}get selectedOptions(){return this.options.filter(o=>o._s);}get selectedIndex(){return this.options.findIndex(o=>o._s);}
  get placeholder(){return this.attrs.placeholder??'';}set placeholder(v){this.attrs.placeholder=String(v);}
  get min(){return this.attrs.min??'';}set min(v){this.attrs.min=v;}get max(){return this.attrs.max??'';}set max(v){this.attrs.max=v;}get form(){return this.closest('form');}
  get offsetWidth(){return 100;}get offsetHeight(){return 20;}get clientWidth(){return 1000;}get clientHeight(){return 800;}get offsetParent(){return this.isConnected?document.body:null;}
  getClientRects(){return this.isConnected&&!this.closest('[hidden]')?[{}]:[];}getBoundingClientRect(){return {left:0,top:0,right:100,bottom:20,width:100,height:20};}
  // An element under an open modal window is inert: it takes no focus.
  focus(){const top=document.querySelectorAll('dialog[open]').at(-1);if(this.disabled||!this.isConnected||top&&!top.contains(this))return;document.activeElement=this;this.dispatchEvent(new Event('focusin',{bubbles:true}));}
  blur(){document.activeElement=document.body;}select(){}scrollIntoView(){}setSelectionRange(){}setCustomValidity(v){this._cv=v;}checkValidity(){return true;}reportValidity(){return true;}get validity(){return {valid:true};}get validationMessage(){return this._cv||'';}get labels(){return [];}
  click(){if(!this.disabled)this.dispatchEvent(new Event('click',{bubbles:true,cancelable:true}));}showModal(){this.open=true;}close(){this.open=false;}hasPointerCapture(){return false;}animate(){return {finished:Promise.resolve(),cancel(){}};}getAnimations(){return [];}}
const kinds={INPUT:'HTMLInputElement',SELECT:'HTMLSelectElement',TEXTAREA:'HTMLTextAreaElement',BUTTON:'HTMLButtonElement',FORM:'HTMLFormElement',DIALOG:'HTMLDialogElement',FIELDSET:'HTMLFieldSetElement',A:'HTMLAnchorElement',DETAILS:'HTMLDetailsElement',LABEL:'HTMLLabelElement',OPTION:'HTMLOptionElement'};
for(const [tag,k] of Object.entries(kinds))Object.defineProperty(globalThis[k]=class{},Symbol.hasInstance,{value:n=>n instanceof N&&n.tagName===tag});
class FakeDocument extends T{}
const document=new FakeDocument(),window=new FakeDocument();
const html=new N('html'),body=new N('body');html.append(body);
Object.assign(document,{documentElement:html,body,activeElement:body,head:new N('head'),cookie:'rota_csrf=x',hidden:false,visibilityState:'visible',readyState:'complete',title:'',createElement:t=>new N(t),createElementNS:(_,t)=>new N(t),createTextNode:t=>new N('#text',t),createDocumentFragment:()=>new N('fragment'),
  getElementById:id=>html.all().find(n=>n.id===id)||null,querySelector:s=>html.querySelector(s),querySelectorAll:s=>html.querySelectorAll(s),createTreeWalker:()=>({nextNode:()=>null})});
const store=()=>{const m=new Map();return {getItem:k=>m.get(k)??null,setItem:(k,v)=>m.set(k,String(v)),removeItem:k=>m.delete(k),key:()=>null,length:0};};
const frames=[];const g={document,Node:N,Element:N,HTMLElement:N,SVGElement:class{},Text:class{},CSS:{escape:s=>s},location:{hash:'#schedule',pathname:'/',search:'',origin:'http://x',href:'http://x/'},history:{pushState(){},replaceState(){},state:null},
  requestAnimationFrame:f=>frames.push(f),cancelAnimationFrame(){},matchMedia:()=>({matches:false,addEventListener(){},removeEventListener(){}}),innerWidth:1440,innerHeight:900,scrollX:0,scrollY:0,localStorage:store(),sessionStorage:store(),
  ResizeObserver:class{observe(){}unobserve(){}disconnect(){}},MutationObserver:class{observe(){}disconnect(){}takeRecords(){return [];}},IntersectionObserver:class{observe(){}disconnect(){}},getComputedStyle:()=>({getPropertyValue:()=>'',appearance:''}),
  fetch:async p=>new Response('{}',{headers:{'content-type':'application/json'}}),addEventListener:window.addEventListener.bind(window),removeEventListener:window.removeEventListener.bind(window),dispatchEvent:window.dispatchEvent.bind(window)};
for(const [k,v] of Object.entries(g))Object.defineProperty(globalThis,k,{value:v,writable:true,configurable:true});
Object.defineProperty(globalThis,'navigator',{value:{userAgent:'Node',platform:'Linux',maxTouchPoints:0,language:'en'},configurable:true});
globalThis.window=new Proxy(window,{get:(t,k)=>k in t?(typeof t[k]==='function'?t[k].bind(t):t[k]):globalThis[k],set:(t,k,v)=>{globalThis[k]=v;return true;}});
export const settle=async()=>{for(let i=0;i<8;i++){await new Promise(r=>setImmediate(r));for(const f of frames.splice(0,20))f(0);}};
// What a person does.
export const type=(n,words)=>{n.focus();n.value=words;n.dispatchEvent(new Event('input',{bubbles:true}));n.dispatchEvent(new Event('change',{bubbles:true}));};
export const choose=(n,on=true)=>{n.checked=on;for(const t of ['input','change'])n.dispatchEvent(new Event(t,{bubbles:true}));};
export const press=n=>{n.dispatchEvent(Object.assign(new Event('pointerdown',{bubbles:true,cancelable:true}),{clientX:5,clientY:5}));n.click();};
/** Escape as the browser does it: the key goes to the focused element; left alone, it asks the top window to cancel. */
export const escape=()=>{const top=document.querySelectorAll('dialog[open]').at(-1),at=document.activeElement?.isConnected?document.activeElement:top||body;
  if(at.dispatchEvent(Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key:'Escape'}))&&top?.isConnected)top.dispatchEvent(new Event('cancel',{cancelable:true}));};
export {N,body};
