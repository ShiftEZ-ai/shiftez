import type {AbsenceCategory} from './published_changes_api.js';
import {ABSENCE_CATEGORY_LABELS} from './generated.js';

const en={
  choose:'Choose before assigning',none:'Not absent',away:'Away',reported:'Reported absent',
  yes:'Absence will be recorded',no:'No new absence will be recorded',changes:'What changes',
  happened:'What happened',worked:'Worked duty',covered:'covered for',confirm:'I confirm',
  scope:'Corrects who worked the whole duty. No absence, pay change or new consent is recorded.',
  reload:'Reload rota',unavailable:'Duty details are incomplete. Reload the rota before approving.',
  pending:(done:number,total:number)=>`Confirm worked duties · ${done} of ${total}`,
  corrections:(n:number)=>n===1?'1 worked duty':`${n} worked duties`,
  categories:ABSENCE_CATEGORY_LABELS
};
const ar={
  choose:'اختر قبل الإسناد',none:'غير غائب',away:'غائب',reported:'أُبلغ عن الغياب',
  yes:'سيُسجّل الغياب',no:'لن يُسجّل غياب جديد',changes:'ما الذي سيتغيّر؟',
  happened:'ما الذي حدث؟',worked:'مناوبة سابقة',covered:'غطّى مناوبة',confirm:'أؤكد أن',
  scope:'يصحّح اسم من عمل المناوبة كاملة. لا يُسجّل غياب أو تغيير في الأجر أو موافقة جديدة.',
  reload:'إعادة تحميل الجدول',unavailable:'تفاصيل المناوبة غير مكتملة. أعد تحميل الجدول قبل الموافقة.',
  pending:(done:number,total:number)=>`تأكيد المناوبات السابقة · ${done} من ${total}`,
  corrections:(n:number)=>`المناوبات السابقة · ${n}`,
  categories:{sick:'مرض',leave:'إجازة',emergency:'حالة طارئة',other:'سبب آخر'} satisfies Record<AbsenceCategory,string>
};
export const replacementWords=(lang=typeof document!=='undefined'?document.documentElement?.lang||'':'')=>/^ar(?:-|$)/i.test(lang)?ar:en;
