"""Run the public input guards against synthetic replies without starting the app."""
import json
from pathlib import Path
import subprocess

from packages.contracts.schemas import OrganisationSignupAccepted
from .test_signup_policy import PUBLISHED

CHECKS = Path(__file__).resolve().parents[1] / "apps/web/src/signup_policy.ts"


def check(script):
    code = (f"import * as client from {json.dumps(CHECKS.as_uri())};"
            "import assert from 'node:assert/strict';" + script)
    result = subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", code],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_only_a_complete_published_policy_is_usable():
    check(f"const policy={json.dumps(PUBLISHED)};" + r"""
const valid=client.publishedPolicy;
assert.equal(valid(policy),true);
assert.equal(valid({...policy,week_start:6,verification_hours:168}),true);
assert.equal(valid({...policy,verification_hours:1}),true);
for(const key of Object.keys(policy)){
  const copy={...policy};delete copy[key];
  assert.equal(valid(copy),false,key);
  assert.equal(valid({...policy,[key]:null}),false,key);
}
for(const value of [null,{},false,{available:false},{...policy,available:'true'},{...policy,available:1}])
  assert.equal(valid(value),false);
for(const key of ['terms','privacy']){
  for(const item of [false,4,'','new version','x'.repeat(81),'bad\x00'])
    assert.equal(valid({...policy,[key+'_version']:item}),false);
  for(const item of [false,4,'','/relative','http://a.test','https:///x','https://a.test:0','https://a.test:65536',
                     'https://a.test?q','https://x@y.test','https://a.test/#a','javascript:alert(1)','https://a.test/a b'])
    assert.equal(valid({...policy,[key+'_url']:item}),false,item);
}
for(const week_start of [-1,7,1.5,'0',false])assert.equal(valid({...policy,week_start}),false);
for(const verification_hours of [0,169,0.5,'12',true])assert.equal(valid({...policy,verification_hours}),false);
""")


def test_only_policy_conflicts_restart_signup():
    check(r"""
const conflict=client.signupConflict;
const settings=conflict(409,'SETTING_LOCKED');
assert.match(settings,/accept both policies again/);
assert.equal(conflict(409,'TRIAL_UNAVAILABLE'),settings);
assert.match(conflict(409,'SIGNUP_CONSENT_STALE'),/Review and accept both again/);
for(const code of ['SIGNUP_TOKEN_USED','SIGNUP_DISABLED','SIGNUP_DELIVERY_UNAVAILABLE','UNKNOWN'])
  assert.equal(conflict(409,code),null);
for(const code of ['SETTING_LOCKED','TRIAL_UNAVAILABLE','SIGNUP_CONSENT_STALE'])
  for(const status of [0,403,422,429,503])assert.equal(conflict(status,code),null);
""")


def test_only_exact_local_invites_can_follow_promotion():
    check(r"""
const origin='https://local.test',spent='s'.repeat(43),path='/invite/'+'a'.repeat(43);
const id='00000000-0000-4000-8000-000000000001';
const result={status:'promoted',organisation_id:id,department_id:id};
const invite=(admin_invite_link,extra)=>client.adminInvitation({...result,admin_invite_link,...extra},origin,spent);
assert.equal(invite(origin+path),path);
assert.equal(invite(path),path);
for(const link of [null,42,undefined,'',origin+'/reset/'+spent,'/invite/'+spent,origin+'.evil.test'+path,
                   origin+'@evil.test'+path,'//local.test'+path,'http://local.test'+path,origin+path+'/',
                   path+'#',path+'?',origin+'/bad/..'+path,origin+'\\'+path,path+'%2f',path.slice(0,-1)])
  assert.equal(invite(link),null,link);
for(const bad of [{organisation_id:null},{department_id:'test'},{status:'pending'}])assert.equal(invite(path,bad),null);
""")


def test_only_the_public_signup_receipt_is_accepted():
    receipt = OrganisationSignupAccepted(status="accepted").model_dump_json()
    check(f"const receipt={receipt};" + r"""
assert.deepEqual(receipt,{status:'accepted'});
assert.equal(client.accepted(receipt),true);
const reservation={signup_id:'00000000-0000-4000-8000-000000000001',expires_at:'2027-01-01T00:00:00Z'};
for(const status of ['pending','already_pending'])
  assert.equal(client.accepted({...reservation,status}),false);
for(const bad of [null,undefined,{},'accepted',{status:['accepted']},{status:true},
                  {...receipt,signup_id:reservation.signup_id},{...receipt,expires_at:reservation.expires_at},
                  {...receipt,extra:null}])
  assert.equal(client.accepted(bad),false);
""")
