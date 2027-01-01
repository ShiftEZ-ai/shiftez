import type {AbsenceCategory} from './published_changes_api.js';
import {ABSENCE_CATEGORY_LABELS} from './generated.js';

const en={
  choose:'Choose before assigning',none:'Not absent',away:'Away',reported:'Reported absent',
  yes:'Absence will be recorded',no:'No new absence will be recorded',changes:'What changes',
  timing:{ended:'What happened',future:'Upcoming',in_progress:'In progress'},
  scheduled:'Scheduled',worker:'Reported',
  confirmWorked:(row:number,name:string)=>`Row ${row} · I confirm ${name} worked the entire duty`,
  categories:ABSENCE_CATEGORY_LABELS
};
const ar={
  choose:'اختر قبل الإسناد',none:'غير غائب',away:'غائب',reported:'أُبلغ عن الغياب',
  yes:'سيُسجّل الغياب',no:'لن يُسجّل غياب جديد',changes:'ما الذي سيتغيّر؟',
  timing:{ended:'ما حدث',future:'المناوبات القادمة',in_progress:'جارٍ الآن'},
  scheduled:'حسب الجدول',worker:'حسب البلاغ',
  confirmWorked:(row:number,name:string)=>`الصف ${row} · أؤكد أن ${name} تولّى المناوبة بأكملها`,
  categories:{sick:'مرض',leave:'إجازة',emergency:'حالة طارئة',other:'سبب آخر'} satisfies Record<AbsenceCategory,string>
};
export const replacementWords=(lang=typeof document!=='undefined'?document.documentElement?.lang||'':'')=>/^ar(?:-|$)/i.test(lang)?ar:en;
