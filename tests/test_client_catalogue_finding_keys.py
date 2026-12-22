"""The real client keeps catalogue notices distinct using the server's issue identity."""
from packages.domain.rota_summary import issue_key
from .test_client_proposal_since import run


def test_catalogue_finding_keys_match_the_server_without_changing_existing_keys(client_modules):
    findings = [{"code": "LOCATION_INACTIVE", "shift_id": "session", "detail": {"record_id": "ignored"}},
                *[{"code": "CATALOGUE_VALIDITY_CHANGED", "detail": {"catalogue": source, "record_id": ident}}
                  for source, ident in (("locations", "one"), ("locations", "two"), ("types", "one"))]]
    keys = run(client_modules, "console.log(JSON.stringify(i.map(m.issueKey)));", findings)
    assert keys == ["LOCATION_INACTIVE||session||", "CATALOGUE_VALIDITY_CHANGED|||||locations|one",
                    "CATALOGUE_VALIDITY_CHANGED|||||locations|two", "CATALOGUE_VALIDITY_CHANGED|||||types|one"]
    assert keys == [issue_key(finding) for finding in findings]


def test_a_quota_issue_keeps_one_key_whichever_duties_it_cites(client_modules):
    """An accepted or selected quota issue stays the same issue while its person's counted duties change."""
    from packages.domain.quotas import QUOTA_DEVIATION_CODES
    window = {"rule_id": "rule", "person_id": "person", "start": "2026-10-01"}
    for code in QUOTA_DEVIATION_CODES.values():
        findings = [{"code": code, "shift_id": shift, **window} for shift in (None, "one", "two")]
        keys = run(client_modules, "console.log(JSON.stringify(i.map(m.issueKey)));", findings)
        assert keys == [issue_key(finding) for finding in findings] == [f"{code}|rule||person|2026-10-01"] * 3
    limit = {"code": "MAX_DUTIES", "shift_id": "one", **window}
    assert issue_key(limit) == "MAX_DUTIES|rule|one|person|2026-10-01"
    assert run(client_modules, "console.log(JSON.stringify(i.map(m.issueKey)));", [limit]) == [issue_key(limit)]
