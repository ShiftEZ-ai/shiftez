/** The account both billing pages show: what is owed, the invoices and the payments, and the forms behind them. */
import {area,badge,button,check,el,field,formButton,formDialog,formatDate,notify,phoneQuery,ruleFacts,select,table,type Child} from './dom.js';
import {command,request} from './api.js';
import {dateValue} from './date_picker.js';
import {digits,money} from './money.js';
import {dockPanel} from './side_panel.js';
import {INVOICE_LIMITS,PAYMENT_PROVIDERS,type BillingAccount,type BillingDetails,type CheckoutRefresh,type CheckoutReply,type InvoiceSettingsReply,type Invoice,type InvoiceSettings,type PaymentInput} from './generated.js';

const STATUS:Record<Invoice['status'],[string,'ok'|'info'|'err'|'neutral']>={open:['To pay','info'],overdue:['Overdue','err'],paid:['Paid','ok'],credit:['Credit','neutral']};
/** The last day of a period; the server keeps the first day after it. */
export const lastDay=(after:string)=>{const d=new Date(after+'T00:00:00Z');d.setUTCDate(d.getUTCDate()-1);return d.toISOString().slice(0,10);};
const percent=(bp:number)=>`${bp/100}%`;
type BillingRecord=Record<string,unknown>;
const recordOf=(value:unknown):BillingRecord=>value&&typeof value==='object'&&!Array.isArray(value)?value as BillingRecord:{};
const optionalString=(value:unknown)=>typeof value==='string'&&value.trim()?value.trim():null;
const safeExternalUrl=(value:unknown)=>{
  const url=optionalString(value);if(!url)return null;
  try{return /^https?:$/i.test(new URL(url).protocol)?url:null;}catch{return null;}
};


/** To the provider's own page: the card is typed there, never here. */
async function pay(){location.assign((await request<CheckoutReply>('/api/billing/checkout',{method:'POST'})).url);}
/** Ask the provider about a page that was opened and has not reported back. True when money arrived. */
export const checkoutArrived=async()=>(await request<CheckoutRefresh>('/api/billing/checkout/refresh',{method:'POST'})).received>0;

/** Keep the same rows, labels and actions on a phone, without the desktop column grips and wrapping menus. */
export function billingRows(headings:string[],rows:Child[][]):HTMLElement{
  if(!phoneQuery.matches)return table(headings,rows);
  return el('div',{class:'dt-cards'},...rows.map(row=>{
    const actions=headings.at(-1)===''?row.at(-1):null;
    return el('article',{class:'dt-card'},
      el('dl',{class:'dt-card-props'},...headings.flatMap((label,i)=>label?[el('dt',{},label),el('dd',{},row[i])]:[])),
      actions instanceof HTMLElement&&actions.childElementCount?el('div',{class:'dt-card-actions'},actions):null);
  }));
}

export function accountParts(a:BillingAccount,payer=false):HTMLElement[]{
  const extra=recordOf(a),portal=safeExternalUrl(extra.portal_url),dunning=recordOf(extra.dunning),recoveryUrl=safeExternalUrl(dunning.recovery_url);
  if(!a.currency||(!a.invoices.length&&!portal&&!recoveryUrl))return [];
  const currency=a.currency,owed=a.balance_minor,rows=payer?billingRows:table;
  const paymentActions=payer&&(a.pay_online||portal||recoveryUrl)?[el('div',{class:'actions'},a.pay_online?button(`Pay ${money(owed,currency)}`,pay,'primary'):null,a.pay_online==='test'?badge('Test payments','warn'):null,
    portal?el('a',{href:portal,target:'_blank',rel:'noopener noreferrer',class:'button secondary'},'Billing portal'):null,
    recoveryUrl?el('a',{href:recoveryUrl,target:'_blank',rel:'noopener noreferrer',class:'button secondary'},'Resolve payment'):null)]:[];
  return [el('h3',{},'Invoices'),
    ruleFacts([[owed<0?'In credit':'To pay',el('strong',{},money(Math.abs(owed),currency))]]),
    ...paymentActions,
    ...a.invoices.length?[rows(['Invoice','Issued','Due','Total','Status',''],a.invoices.map(i=>[el('strong',{},i.number),formatDate(i.issued_on),formatDate(i.due_on),
      money(i.total_minor,i.currency),el('span',{class:'plan-name'},badge(...STATUS[i.status]),i.paid_minor&&i.status!=='paid'?el('span',{class:'muted'},`${money(i.paid_minor,i.currency)} paid`):null),
      el('div',{class:'actions'},formButton(payer&&phoneQuery.matches?'View invoice':'View',()=>openInvoice(i),'small',{'aria-label':`View invoice ${i.number}`}))]))]:[],
    ...a.payments.length?[el('h3',{},'Payments'),rows(['Received','Reference','Amount'],a.payments.map(p=>[formatDate(p.received_on),p.reference,money(p.amount_minor,currency)]))]:[]];
}

const party=(label:string,p:Invoice['seller'],taxName:string)=>el('div',{},el('span',{class:'muted'},label),el('strong',{},p.name),
  p.address?el('span',{},p.address):null,p.tax_number?el('span',{},`${taxName} number ${p.tax_number}`):null);

function invoiceSheet(i:Invoice,phone=false):HTMLElement{
  const of=(minor:number)=>money(minor,i.currency),row=(cells:Child[],cls='')=>el('tr',{class:cls},...cells.map((c,n)=>el('td',{class:n?'num':''},c)));
  const headings=['Item','Quantity','Price','Amount'];
  const lines=i.lines.map(l=>[l.description,l.quantity.toLocaleString('en-GB'),of(l.unit_minor),of(l.amount_minor)]);
  const totals=[['Before '+i.tax_name,of(i.subtotal_minor)],...i.taxes.map(t=>[`${i.tax_name} ${percent(t.rate_bp)}`,of(t.amount_minor)])];
  const total=of(i.total_minor);
  const sheet=el('article',{class:'invoice'},
    el('div',{class:'invoice-parties'},party('From',i.seller,i.tax_name),party('To',i.buyer,i.tax_name)),
    ruleFacts([['Issued',formatDate(i.issued_on)],['Due',formatDate(i.due_on)],['Period',`${formatDate(i.period_starts_on)} to ${formatDate(lastDay(i.period_ends_on))}`]]));
  if(phone){
    sheet.append(billingRows(headings,lines),el('dl',{class:'dt-card-props'},
      ...totals.flatMap(([label,amount])=>[el('dt',{},label),el('dd',{},amount)]),
      el('dt',{},'Total'),el('dd',{},el('strong',{},total))));
  }else{
    sheet.append(el('table',{class:'plain-table'},el('thead',{},el('tr',{},...headings.map((h,n)=>el('th',{scope:'col',class:n?'num':''},h)))),
      el('tbody',{},...lines.map(line=>row(line))),
      el('tfoot',{},...totals.map(([label,amount])=>row([label,'','',amount])),row(['Total','','',total],'invoice-total'))));
  }
  return sheet;
}
/** Print the invoice and nothing else of the page. The host's id and the body class are the export's (app.css), whose
 *  print rules hide everything around it. */
function printInvoice(i:Invoice){
  const root=document.documentElement,theme=root.getAttribute('data-theme');root.setAttribute('data-theme','light');
  const host=el('div',{id:'export-print'},el('div',{class:'invoice-print'},el('h1',{},`Invoice ${i.number}`),invoiceSheet(i)));
  const done=()=>{host.remove();document.body.classList.remove('exporting');
    if(theme===null)root.removeAttribute('data-theme');else root.setAttribute('data-theme',theme);};
  document.body.append(host);document.body.classList.add('exporting');
  window.addEventListener('afterprint',done,{once:true});
  try{window.print();}catch(error){done();throw error;}
}
function openInvoice(i:Invoice){
  dockPanel({key:'invoice',item:i.number,title:`Invoice ${i.number}`,width:620,build:({body})=>body.append(invoiceSheet(i,phoneQuery.matches),
    el('div',{class:'form-actions'},button('Print or save as PDF',()=>printInvoice(i),'primary')))});
}

/** The three fields printed for either side of an invoice. */
function partyFields(p:BillingDetails|InvoiceSettings|null,name=''){
  const who=field('Name on the invoice','text',p?.name??name,{required:true,maxLength:160}),tax=field('Tax number','text',p?.tax_number||'',{maxLength:INVOICE_LIMITS.tax_number}),
    address=area('Address',p?.address||'',3),reason=area('Reason','',2);
  address.input.maxLength=INVOICE_LIMITS.address;reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
  return {wraps:[who.wrap,tax.wrap,address.wrap],reason,value:()=>({name:who.input.value,tax_number:tax.input.value.trim(),address:address.input.value.trim(),reason:reason.input.value.trim()})};
}

export function detailsForm(a:BillingAccount,saved:()=>Promise<void>){
  formDialog('Billing details','Used on invoices from now on.',form=>{
    const p=partyFields(a.details,a.organisation_name);form.append(...p.wraps,p.reason.wrap);
    return async()=>{await command('billing.details.save',p.value(),undefined,a.details?.revision);notify('Billing details saved.');await saved();};
  },'Save details');
}

export function invoiceSettingsForm(s:InvoiceSettings|null,saved:()=>Promise<void>){
  formDialog('Invoice settings','For every organisation, from the next invoice on.',form=>{
    const p=partyFields(s),taxName=field('Tax name','text',s?.tax_name||'VAT',{required:true,maxLength:INVOICE_LIMITS.tax_name}),
      rate=field('Tax rate (%)','number',s?s.tax_rate_bp/100:'',{required:true,min:0,max:100,step:.01}),
      due=field('Days to pay','number',s?.due_days??'',{required:true,min:0,max:INVOICE_LIMITS.due_days,step:1}),
      prefix=field('Invoice number starts with','text',s?.number_prefix||'',{maxLength:INVOICE_LIMITS.number_prefix,pattern:'[A-Za-z0-9\\/\\-]*'}),
      paused=check('Bill organisations for the days they are paused',s?.bill_paused??false);
    form.append(...p.wraps,taxName.wrap,rate.wrap,due.wrap,prefix.wrap,paused.wrap,p.reason.wrap);
    return async()=>{await command('billing.settings.save',{...p.value(),tax_name:taxName.input.value,tax_rate_bp:Math.round(Number(rate.input.value)*100),
      due_days:Number(due.input.value),number_prefix:prefix.input.value,bill_paused:(paused.input as HTMLInputElement).checked},undefined,s?.revision);notify('Invoice settings saved.');await saved();};
  },'Save settings');
}

export function onlinePaymentForm({provider:p,key_storage,test_keys}:InvoiceSettingsReply,saved:()=>Promise<void>){
  formDialog('Online payment',key_storage?`Cards are typed on the provider’s own page.${test_keys?' With a test key, payments are not real money but settle invoices here.':''}`:'This server cannot store a key yet: its ROTA_DATA_KEY is not set.',form=>{
    const provider=select('Provider',Object.entries(PAYMENT_PROVIDERS).map(([value,label])=>({value,label})),p?.provider||Object.keys(PAYMENT_PROVIDERS)[0]),
      key=field('Secret key','password','',{required:!p,autocomplete:'off',placeholder:p?`Saved, ends in ${p.key_hint}`:test_keys?'sk_live_… or sk_test_…':'sk_live_…',pattern:test_keys?'sk_(test|live)_\\S+':'sk_live_\\S+'}),
      on=check('Organisations can pay online',p?.enabled??true),reason=area('Reason','',2);
    reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(provider.wrap,key.wrap,on.wrap,reason.wrap);
    return async()=>{await command('billing.provider.save',{provider:provider.input.value,...key.input.value?{secret_key:key.input.value.trim()}:{},
      enabled:(on.input as HTMLInputElement).checked,reason:reason.input.value.trim()},undefined,p?.revision);notify('Online payment saved.');await saved();};
  },'Save');
}

/** Money the organisation paid outside the app, recorded by the side that received it (Console › Organisations). */
export function recordPayment(a:BillingAccount,path:string,saved:(account:BillingAccount)=>void){
  const currency=a.currency!,unit=10**digits(currency);
  formDialog('Record payment',`From ${a.organisation_name}.`,form=>{
    const amount=field(`Amount (${currency})`,'number',a.balance_minor>0?(a.balance_minor/unit).toFixed(digits(currency)):'',{required:true,min:0,step:'any'}),
      day=field('Received on','date',a.today,{required:true,max:a.today}),reference=field('Bank reference','text','',{required:true,maxLength:INVOICE_LIMITS.reference}),
      refund=check('Money paid back',false),reason=area('Reason','',2);
    reason.input.required=true;reason.input.minLength=3;reason.input.maxLength=500;
    form.append(amount.wrap,day.wrap,reference.wrap,refund.wrap,reason.wrap);
    return async()=>{const minor=Math.round(Number(amount.input.value)*unit);
      const value:PaymentInput={amount_minor:(refund.input as HTMLInputElement).checked?-minor:minor,received_on:dateValue(day.input),
        reference:reference.input.value.trim(),reason:reason.input.value.trim()};
      const next=await request<BillingAccount>(path,{method:'POST',body:JSON.stringify(value)});notify('Payment recorded.');saved(next);};
  },'Record payment');
}
