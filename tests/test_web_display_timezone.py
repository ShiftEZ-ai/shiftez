"""The display preference boundary has no DOM, database or scheduling dependencies."""
import json
import subprocess
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "apps/web/src/timezone_setting.ts"


def run(script):
    result = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e",
         "import {readableScopes,checkSetting,timezoneActions,timezoneInput} from " + json.dumps(SOURCE.as_uri()) + ";\n" + script],
        text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_missing_scope_discovery_is_distinct_from_denied_and_from_a_personal_account():
    assert run("""
const scopes=xs=>readableScopes({display_timezone_read_scopes:xs,can_edit_organisation_settings:true})??'unresolved';
console.log(JSON.stringify([scopes(),scopes([]),scopes(['team','site','system']),
  scopes(['user']),scopes(['department','user','location']),scopes(['organisation'])]));
""") == ["unresolved", [], [], ["user"], ["user", "department", "location"], ["organisation"]]


def test_requested_revision_and_state_are_independent_of_the_winner_and_lock():
    assert run("""
const row={requested_scope_type:'department',requested_scope_id:'d',requested_state:null,revision:7,
 setting_key:'timezone',source:'organisation:o',scope_type:'organisation',scope_id:'o',state:'override',
 inherited_from:'organisation:o',legacy_fallback:true,value:'UTC',floor:null,allowed_actions:['override','inherit']};
const checked=checkSetting(row,'department','d');
const denied=patch=>{
  try{timezoneInput({...row,...patch},'override','Test change','UTC');return false;}catch{return true;}
};
const rejects=patch=>{
  try{checkSetting({...row,...patch},'department','d');return false;}catch{return true;}
};
const reader={...row,allowed_actions:[]};
console.log(JSON.stringify([
 timezoneInput(checked,'override','Test change','Europe/London'),
 timezoneInput(checked,'inherit','Use parent','UTC'),
 timezoneActions(checkSetting(reader,'department','d')),reader.state,
 [denied({allowed_actions:[]}),denied({locked_by:row.source}),denied({state:'locked'}),denied({floor:{active:true}})],
 timezoneActions({...row,requested_state:'locked',floor:{active:false}}),
 [{requested_scope_id:'elsewhere'},{requested_scope_type:'user'},{revision:0},{value:''},{source:''},
  {allowed_actions:undefined},{requested_state:undefined},{legacy_fallback:undefined}].map(rejects)
]));
""") == [
        {"scope_type": "department", "scope_id": "d", "state": "override", "reason": "Test change", "value": "Europe/London"},
        {"scope_type": "department", "scope_id": "d", "state": "inherit", "reason": "Use parent"},
        [], "override", [True] * 4, ["override", "inherit"], [True] * 8,
    ]
