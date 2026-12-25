import copy, sys
import pytest
from tests.test_blank_strength import *
from tests.test_blank_strength import DATED
from tests.rota_strategies import snapshot, uid
BLOCK={'starts_on':'2027-06-14','ends_on':'2027-06-28','metric':'duties'}
def world(days, placed=True, first='2027-06-14'):
    from datetime import date, timedelta
    duties=[[d,'day'] for d in days]
    data=snapshot({'zone':'Etc/UTC','first':first,'people':1,'duties':duties,'rules':[],'leave':[],'cover':{'day':[0,None]},'placed':[[n,0] for n in range(len(duties))] if placed else []})
    data['workspace']['ends_on']='2027-07-01'
    data['quota_context']={'start':'2027-05-01T00:00:00+00:00','end':'2027-08-01T00:00:00+00:00','complete':True}
    for definition in (*(r['definition'] for r in data['types'].values()),*(s['type_snapshot']['definition'] for s in data['shifts'])): definition['requirements'][0]['target']=1
    return data
def lines(block, dates=(None,'2027-06-21',None), values=(2,3,4), strengths=(MUST,ADVICE,BLANK), kind='block_quota', entry='workload_limit', version=2):
    ls=[{'id':uid(f'line-{n}'),'who':who,'settings':{kind:copy.deepcopy(block)},'starts_on':d or '2027-06-14','ends_on':'2027-06-28','numbers':{'max':{'value':v,'level':MUST}}} for n,(who,d,v) in enumerate(zip((EVERYONE,OF_RANK,ONE),dates,values))]
    d=PolicyDefinition.model_validate({'rule':{'kind':'catalogue','id':entry,'catalogue_version':version,'on':True,'settings':{},'lines':ls}},context={'historical':True}).model_dump(mode='json')
    for l,s in zip(d['rule']['lines'],strengths): l['numbers']['max']['level']=s
    return {'id':uid('blank-rule'),'name':entry,'kind':'catalogue','department_id':DEPARTMENT,'status':'active','active':True,'revision':1,'starts_on':'2020-01-01','ends_on':None,'definition':d}
if __name__=='__main__':
    for name,extra in (('calendar week',{'window_alignment':'calendar_week'}),('fixed seven days',{'window_alignment':'fixed','window_days':7}),('rolling seven',{'window_alignment':'rolling','window_days':7}),('whole block',{})):
        for side,days in (('before',[0,1,2,3,4]),('after',[7,8,9,10,11])):
            p=lines({**BLOCK,**extra})
            try:
                data=world(days); out=[(f['code'],f['severity']) for f in evaluate({**copy.deepcopy(data),'policies':[p]})['findings'] if f['rule_id']==p['id']]
                placed=[(lambda r:(r['status'],len(r.get('additions',()))))(e({**world(days,False),'policies':[p]},5,deterministic=True)) for e in (cp_sat,greedy)]
                print(name,side,out,placed)
            except Exception as e: print(name,side,type(e).__name__,str(e)[:300])
