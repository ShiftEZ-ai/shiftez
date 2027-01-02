"""The reviewed runtime grants, applied to a disposable test database. Kept apart so that importing it needs no web build."""
from pathlib import Path
import re


def apply_grants(engine, schema, role, *, worker_role=None):
    source=(Path(__file__).resolve().parents[1]/'infra/database-roles.sql').read_text()
    sql='\n'.join(line for line in source.splitlines() if not line.strip().startswith('--'))
    sql=sql.replace('SCHEMA public','SCHEMA '+schema).replace('public.policy_seed_lines',schema+'.policy_seed_lines').replace('rota_app',role)
    sql=sql.replace('rota_worker',worker_role or role+'_worker')
    sql=re.sub(r'^\s*(BEGIN|COMMIT);\s*$', '', sql, flags=re.M)
    with engine.begin() as db:
        db.exec_driver_sql(sql)
