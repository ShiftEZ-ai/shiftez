/** Money as the server stores it: whole numbers of the currency's smallest unit. */
export const digits=(currency:string)=>new Intl.NumberFormat(undefined,{style:'currency',currency}).resolvedOptions().maximumFractionDigits??2;
/** "SAR 1,250.00": the code, never a symbol that several currencies share. */
export const money=(minor:number,currency:string)=>new Intl.NumberFormat(undefined,{style:'currency',currency,currencyDisplay:'code'}).format(minor/10**digits(currency)).replace(/\u00a0/g,' ');
