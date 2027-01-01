"""What the window Which rule applies? and the person card say about rules the server could not work out, from the real client."""
import json
import subprocess


def test_open_rules_are_counted_and_all_named(client_modules):
    script = (f"await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});"
              f"const m=await import({json.dumps((client_modules / 'rule_view.js').as_uri())});"
              "console.log(JSON.stringify([[],['Clinic quota'],['Clinic quota','Fair share','Rest']].map(names=>"
              "[m.openRulesWords(names),m.appliesWords(5,names.length),m.appliesWords(1,names.length),m.appliesWords(0,names.length)])));")
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=30)
    assert json.loads(out.stdout) == [
        ['', '5 apply', '1 applies', '0 apply'],
        ['1 rule could not be worked out for this day: Clinic quota', *(f'{n} · 1 could not be worked out' for n in ('5 apply', '1 applies', '0 apply'))],
        ['3 rules could not be worked out for this day: Clinic quota, Fair share, Rest', *(f'{n} · 3 could not be worked out' for n in ('5 apply', '1 applies', '0 apply'))]]
