"""The JSON tables of apps/web/src/generated_tables.ts, with every value written once there put back in its place."""
import json
import re

from scripts.generate_contracts import render_tables

STRING_OR_NAME = re.compile(r'"(?:[^"\\]|\\.)*"|\$s\d+')


def generated_table(name, source=None):
    source = source if source is not None else render_tables()
    shared = dict(re.findall(r'^const (\$s\d+) = (.*) as const;$', source, re.M))

    def spelled(text):
        return STRING_OR_NAME.sub(lambda m: m[0] if m[0].startswith('"') else spelled(shared[m[0]]), text)

    body = source.split(f'export const {name} = {{\n', 1)[1].split('\n} as const;', 1)[0]
    return json.loads('{' + spelled(body).rstrip().removesuffix(',') + '}')
