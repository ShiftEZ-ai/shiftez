"""The People timeline's area ordering uses a stable, precomputed lookup for every rendered area key."""
import json
import subprocess


def test_area_order_keeps_sorted_fractional_positions(client_modules):
    timeline = (client_modules / 'person_timeline.js').as_uri()
    people = {
        'people': [
            {'id': 'p1', 'segments': [{'kind': 'work', 'areas': [{'short_name': 'ZZ'}, {'short_name': 'AA'}]}]},
            {'id': 'p2', 'segments': [{'kind': 'work', 'areas': [{'short_name': 'MM'}]}]},
        ]
    }
    script = (
        f"const m=await import({json.dumps(timeline)});"
        f"const order=m.areaOrder({json.dumps(people['people'])});"
        "console.log(JSON.stringify([order('AA'),order('MM'),order('ZZ'),order('missing')]));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [0.25, 0.5, 0.75, 0]
