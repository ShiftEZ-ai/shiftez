"""Self-serve SaaS client contracts stay typed, lazy, and fail closed."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web/src"


def test_public_self_serve_routes_and_endpoint_gap_contract_are_explicit():
    source = (WEB / "self_serve.ts").read_text(encoding="utf-8")
    assert "SELF_SERVE_ENDPOINTS" in source
    for endpoint in (
        "/api/signup",
        "/api/signup/verify",
        "/auth/onboarding/complete",
        "/api/context",
        "/api/context/switch",
    ):
        assert endpoint in source
    assert "endpointGap" in source
    assert "publicSelfServePage" in source
    assert "clearSessionState()" in source
    assert "request<unknown>(SELF_SERVE_ENDPOINTS.signup" in source
    assert "request<unknown>(SELF_SERVE_ENDPOINTS.verify" in source
    assert "parseSignupAccepted" in source
    assert "parseSignupVerification" in source
    assert "admin_name" not in source.split("const payload:SignupPayload", 1)[1].split("const result", 1)[0]
    assert "password" not in source.split("function signupPage", 1)[1].split("function tokenPage", 1)[0]


def test_signup_shell_routes_are_explicit_and_share_the_csp_shell():
    main = (ROOT / "apps/api/main.py").read_text(encoding="utf-8")
    assert '@app.get("/signup")' in main
    assert '@app.get("/verify-email")' in main
    assert '@app.get("/verify-email/{token}")' in main
    assert '@app.get("/onboarding")' in main
    assert "return await index()" in main


def test_public_routes_bypass_authenticated_app_and_context_switcher_is_lazy():
    start = (WEB / "start.ts").read_text(encoding="utf-8")
    page_code = (WEB / "page_code.ts").read_text(encoding="utf-8")
    app = (WEB / "app.ts").read_text(encoding="utf-8")
    assert "const publicPage=/^\\/(?:signup|verify-email(?:\\/|$)|onboarding(?:\\/|$))/" in start
    assert "publicSelfServe.load()" in start
    assert "selfServeCode=lazy(()=>import('./self_serve.js'))" in page_code
    assert "selfServeCode.opens('contextSwitcher')" in page_code
    assert "Switch organisation or department" in app
    assert "href:'/signup'" in (WEB / "sign_in.ts").read_text(encoding="utf-8")


def test_context_normalisation_drops_inaccessible_or_malformed_rows():
    source = (WEB / "self_serve.ts").read_text(encoding="utf-8")
    # The implementation only accepts server rows with both ids and display names.
    assert "if(!id||!name||!Array.isArray(departments))continue;" in source
    assert "if(departmentId&&departmentName)safeDepartments.push" in source


def test_security_essentials_are_phone_capable_and_context_is_not_a_name_fallback():
    source = (WEB / "self_serve.ts").read_text(encoding="utf-8")
    assert "'data-route-scope':'phone'" in source
    assert "me.department.name" not in source
    assert "me.organisation.name" not in source
