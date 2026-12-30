"""Regression coverage for the owner-console endpoint and support contracts."""
import json
from pathlib import Path

from .test_client_app_fragments import node


def test_missing_owner_routes_are_classified_as_unavailable(client_modules):
    got = node(
        f"const c=await import({json.dumps((client_modules / 'owner_console_contracts.js').as_uri())});"
        "console.log(JSON.stringify({missing:[404,405].map(status=>c.isMissingOwnerEndpoint({status})),"
        "typed:c.isMissingOwnerEndpoint({code:'NOT_FOUND',status:403}),"
        "healthy:c.isMissingOwnerEndpoint({status:200}),"
        "routes:c.OWNER_CONSOLE_ENDPOINTS}));"
    )
    assert got["missing"] == [True, True]
    assert got["typed"] is True
    assert got["healthy"] is False
    assert got["routes"] == {
        "overview": "/api/console/overview",
        "usage": "/api/platform/organisations/usage",
        "residency": "/api/platform/organisations/residency",
        "entitlementOverride": "/api/platform/organisations/{organisation_id}/entitlements/override",
        "stepUp": "/api/auth/step-up",
    }


def test_support_request_body_matches_existing_api_and_binds_ticket(client_modules):
    got = node(
        f"const c=await import({json.dumps((client_modules / 'owner_console_contracts.js').as_uri())});"
        "const body=c.supportRequestBody({departmentId:' dep-1 ',hours:4,ticket:' CASE-42 ',justification:' Review access'});"
        "const invalid=[];for(const fields of ["
        "{departmentId:'',hours:4,ticket:'CASE',justification:'why'},"
        "{departmentId:'dep',hours:2,ticket:'CASE',justification:'why'},"
        "{departmentId:'dep',hours:4,ticket:'',justification:'why'},"
        "{departmentId:'dep',hours:4,ticket:'CASE',justification:''},"
        "])try{c.supportRequestBody(fields)}catch(error){invalid.push(error.message)}"
        "let tooLong='';try{c.supportRequestBody({departmentId:'dep',hours:4,ticket:'CASE',justification:'x'.repeat(500)})}catch(error){tooLong=error.message}"
        "console.log(JSON.stringify({body,invalid,tooLong}));"
    )
    assert got["body"] == {
        "department_id": "dep-1",
        "hours": 4,
        "reason": "Ticket: CASE-42\nJustification: Review access",
    }
    assert got["invalid"] == [
        "Choose a department for support access.",
        "Choose a supported support duration.",
        "Enter a ticket or case reference.",
        "Enter a justification for support access.",
    ]
    assert got["tooLong"] == "Keep the ticket and justification within 500 characters."


def test_owner_console_has_no_enabled_controls_for_missing_write_contracts():
    source = (Path(__file__).resolve().parents[1] / "apps/web/src/owner_console.ts").read_text(encoding="utf-8")
    assert "OWNER_ENDPOINTS" not in source
    assert "formButton('Override'" not in source
    assert "api('/api/auth/step-up'" not in source
    assert "endpointGap('Deployment health'" in source
    assert "Entitlement override controls stay disabled" in source
    assert "duration_minutes" not in source
    assert "/api/platform/organisations/${encodeURIComponent(organisationId)}/support" in source
    assert "supportRequestBody" in source
