# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""tools/list snapshot + error-envelope mapping + login/token-cache tests.

No real network calls: tool enumeration goes through FastMCP's in-process
list_tools()/call_tool(), and vendor responses are mocked with respx against
the real base URL (msp360_mcp.client.BASE_URL). Per-request credentials are
supplied by setting the same ContextVar the credential middleware sets
(msp360_mcp.middleware._credentials_var), the same technique
test_middleware.py uses to verify the middleware itself.

Each test uses its own unique username so the process-lifetime token cache
in client.py never leaks a cached token from one test into another.
"""

import asyncio
import json

import httpx
import pytest
import respx
from httpx import Response

from msp360_mcp.client import BASE_URL, _fingerprint, _token_cache
from msp360_mcp.middleware import Credentials, _credentials_var
from msp360_mcp.server import create_mcp_server
from msp360_mcp.settings import Settings

# required params + annotation hints expected for each of the 12 tools.
# Any signature change here is a breaking contract change (SOP section 13).
EXPECTED_TOOLS = {
    "msp360_get_package": ({"package_id"}, {"readOnlyHint": True, "destructiveHint": False}),
    "msp360_get_company": ({"company_id"}, {"readOnlyHint": True, "destructiveHint": False}),
    "msp360_provider_login": (set(), {"readOnlyHint": True}),
    "msp360_get_monitoring": (set(), {"readOnlyHint": True}),
    "msp360_list_companies": (set(), {"readOnlyHint": True}),
    "msp360_list_plans": ({"hid"}, {"readOnlyHint": True}),
    "msp360_get_plan_info": ({"hid", "plan_id"}, {"readOnlyHint": True}),
    "msp360_get_plan_history": ({"hid", "plan_id"}, {"readOnlyHint": True}),
    "msp360_start_plan": ({"hid", "plan_id"}, {"destructiveHint": False, "idempotentHint": False}),
    "msp360_stop_plan": ({"hid", "plan_id"}, {"destructiveHint": True, "idempotentHint": True}),
    "msp360_list_users": (set(), {"readOnlyHint": True}),
    "msp360_list_user_computers": ({"user_id"}, {"readOnlyHint": True}),
    "msp360_list_domains": (set(), {"readOnlyHint": True}),
    "msp360_list_packages": (set(), {"readOnlyHint": True}),
}


def _result_text(call_tool_result) -> str:
    """call_tool() returns (content_blocks, {'result': str}); tools always return a string."""
    _, structured = call_tool_result
    return structured["result"]


def _set_creds(username: str, password: str = "pw"):
    return _credentials_var.set(Credentials(username=username, password=password))


@pytest.mark.asyncio
async def test_tools_list_snapshot():
    mcp = create_mcp_server(Settings())
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == set(EXPECTED_TOOLS), f"unexpected tool set: {names}"
    assert len(tools) == 14

    by_name = {t.name: t for t in tools}
    for name, (expected_required, expected_annotations) in EXPECTED_TOOLS.items():
        tool = by_name[name]
        required = set(tool.inputSchema.get("required", []))
        assert required == expected_required, f"{name}: required={required}"

        ann = tool.annotations
        for hint, value in expected_annotations.items():
            actual = getattr(ann, hint, None) if ann is not None else None
            assert actual == value, f"{name}: {hint}={actual}, expected {value}"

        description = tool.description or ""
        first_line = description.strip().splitlines()[0]
        assert len(first_line) <= 100, f"{name}: first line too long ({len(first_line)}): {first_line!r}"
        assert len(description) <= 500, f"{name}: description too long ({len(description)} chars)"


@pytest.mark.asyncio
async def test_service_instructions_present_and_bounded():
    mcp = create_mcp_server(Settings())
    assert mcp.instructions
    assert len(mcp.instructions) <= 1500


@pytest.mark.asyncio
@respx.mock
async def test_login_then_vendor_call_returns_trimmed_plan_fields():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-1", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Computers/H1/Plans").mock(
        return_value=Response(
            200,
            json=[
                {"Id": "P1", "Name": "Daily", "Type": "Image"},
                {"Id": "P2", "Name": "Weekly", "Type": "File"},
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-plans")
    try:
        result = await mcp.call_tool("msp360_list_plans", {"hid": "H1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {
        "plans": [{"id": "P1", "name": "Daily", "type": "Image"}, {"id": "P2", "name": "Weekly", "type": "File"}],
        "count": 2,
    }


@pytest.mark.asyncio
@respx.mock
async def test_cached_token_skips_second_login():
    login_route = respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-2", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Computers/H1/Plans").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-cache-reuse")
    try:
        await mcp.call_tool("msp360_list_plans", {"hid": "H1"})
        await mcp.call_tool("msp360_list_plans", {"hid": "H1"})
    finally:
        _credentials_var.reset(token)
    assert login_route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_bad_credentials_login_401_maps_to_unauthorized_no_infinite_retry():
    login_route = respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-bad-creds")
    try:
        result = await mcp.call_tool("msp360_get_plan_info", {"hid": "H1", "plan_id": "P1"})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False
    assert login_route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_stale_cached_token_relogs_in_once_then_succeeds():
    # Seed the cache directly with a token the vendor will reject, instead of
    # relying on an extra mocked call to get it there — deterministic and
    # avoids depending on unrelated routing behavior.
    _token_cache.set(_fingerprint("user-relogin-once", "pw"), "stale-tok", 3600)

    login_route = respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "fresh-tok", "expires_in": 3600})
    )
    plan_route = respx.get(f"{BASE_URL}/api/Computers/H1/Plans/P1/info").mock(
        side_effect=[
            Response(401, json={"message": "token expired"}),
            Response(200, json={"Status": "Idle", "LastStart": "t1", "NextStart": "t2", "ErrorMessage": None}),
        ]
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-relogin-once")
    try:
        result = await mcp.call_tool("msp360_get_plan_info", {"hid": "H1", "plan_id": "P1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["status"] == "Idle"
    assert plan_route.call_count == 2
    assert login_route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_vendor_404_maps_to_not_found_envelope():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-404", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Computers/H1/Plans/missing/info").mock(
        return_value=Response(404, json={"message": "plan not found"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-404")
    try:
        result = await mcp.call_tool("msp360_get_plan_info", {"hid": "H1", "plan_id": "missing"})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "not_found"
    assert "plan not found" in envelope["error"]["message"]


@pytest.mark.asyncio
@respx.mock
async def test_get_plan_info_surfaces_error_status():
    """TC-MSP-005 (AC4): a plan-info response with Status: "Error" must surface
    both the error status and the populated error_message, not just the
    happy-path Idle/None fields covered by test_stale_cached_token_relogs_in_once_then_succeeds.
    """
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-plan-error", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Computers/H1/Plans/P1/info").mock(
        return_value=Response(
            200,
            json={
                "Status": "Error",
                "LastStart": "t1",
                "NextStart": "t2",
                "ErrorMessage": "backup failed: disk full",
            },
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-plan-error")
    try:
        result = await mcp.call_tool("msp360_get_plan_info", {"hid": "H1", "plan_id": "P1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["status"] == "Error"
    assert body["error_message"] == "backup failed: disk full"


@pytest.mark.asyncio
@respx.mock
async def test_429_triggers_bounded_retry_then_rate_limited_envelope():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-429", "expires_in": 3600})
    )
    route = respx.get(f"{BASE_URL}/api/Monitoring").mock(
        side_effect=[
            Response(429, headers={"Retry-After": "0"}, json={"message": "rate limited"}),
            Response(429, headers={"Retry-After": "0"}, json={"message": "rate limited"}),
            Response(429, headers={"Retry-After": "0"}, json={"message": "rate limited"}),
            Response(429, headers={"Retry-After": "0"}, json={"message": "rate limited"}),
        ]
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-429")
    try:
        result = await mcp.call_tool("msp360_get_monitoring", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "rate_limited"
    assert envelope["error"]["retryable"] is True
    # 1 initial attempt + 3 retries = 4 calls total, then it gives up.
    assert route.call_count == 4


@pytest.mark.asyncio
@respx.mock
async def test_monitoring_filters_by_user_id_and_trims_fields():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-mon", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Monitoring/U1").mock(
        return_value=Response(
            200,
            json=[
                {
                    "PlanName": "Daily",
                    "CompanyName": "Acme",
                    "ComputerName": "PC1",
                    "UserID": "U1",
                    "Status": "Success",
                    "LastStart": "t1",
                    "NextStart": "t2",
                    "ErrorMessage": None,
                    "PlanId": "P1",
                    "DataCopied": 100,
                    "TotalData": 500,
                }
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-monitoring-filter")
    try:
        result = await mcp.call_tool("msp360_get_monitoring", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["count"] == 1
    assert body["runs"][0]["company_name"] == "Acme"
    assert body["runs"][0]["computer_name"] == "PC1"
    assert body["has_more"] is False


@pytest.mark.asyncio
@respx.mock
async def test_monitoring_caps_result_size_and_sets_has_more():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-cap", "expires_in": 3600})
    )
    records = [
        {
            "PlanId": f"P{i}",
            "PlanName": f"Plan {i}",
            "CompanyName": "Acme",
            "ComputerName": f"PC{i}",
            "UserID": "U1",
            "Status": "Success",
        }
        for i in range(300)
    ]
    respx.get(f"{BASE_URL}/api/Monitoring").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-cap")
    try:
        # Ask for more than the hard cap: the cap must still win over the caller's limit.
        result = await mcp.call_tool("msp360_get_monitoring", {"limit": 1000})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    # The 200-record hard cap and the 20,000-char serialization cap both apply
    # (SOP section 2.5, "whichever bound is hit first wins"): with this
    # fixture's record shape, the char cap bites first and trims below 200.
    assert len(body["runs"]) <= 200
    assert body["has_more"] is True
    assert len(_result_text(result)) < 20_000


@pytest.mark.asyncio
@respx.mock
async def test_start_plan_reports_started():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-start", "expires_in": 3600})
    )
    route = respx.post(f"{BASE_URL}/api/Computers/H1/Plans/P1/start").mock(
        return_value=Response(200, json={"Status": "started"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-start")
    try:
        result = await mcp.call_tool("msp360_start_plan", {"hid": "H1", "plan_id": "P1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"id": "P1", "status": "started"}
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_stop_plan_reports_stopped():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-stop", "expires_in": 3600})
    )
    respx.post(f"{BASE_URL}/api/Computers/H1/Plans/P1/stop").mock(
        return_value=Response(200, json={"Status": "stopped"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-stop")
    try:
        result = await mcp.call_tool("msp360_stop_plan", {"hid": "H1", "plan_id": "P1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"id": "P1", "status": "stopped"}


@pytest.mark.asyncio
@respx.mock
async def test_plan_history_returns_filtered_runs():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-hist", "expires_in": 3600})
    )
    route = respx.get(f"{BASE_URL}/api/Computers/H1/Plans/P1/history").mock(
        return_value=Response(
            200,
            json=[
                {"StartTime": "t1", "Duration": 60, "Status": "Success", "DataCopied": 100},
                {"StartTime": "t2", "Duration": 30, "Status": "Error", "DataCopied": 0},
                {"StartTime": "t3", "Duration": 90, "Status": "Success", "DataCopied": 200},
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-history")
    try:
        result = await mcp.call_tool(
            "msp360_get_plan_history", {"hid": "H1", "plan_id": "P1", "year": 2026, "month": 10}
        )
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["count"] == 3
    assert body["runs"][1] == {
        "start_time": "t2",
        "duration_seconds": 30,
        "status": "Error",
        "data_copied_bytes": 0,
    }
    assert route.calls.last.request.url.params["date.year"] == "2026"
    assert route.calls.last.request.url.params["date.month"] == "10"


@pytest.mark.asyncio
@respx.mock
async def test_not_found_404_on_start_and_stop_maps_cleanly():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-nf", "expires_in": 3600})
    )
    respx.post(f"{BASE_URL}/api/Computers/H1/Plans/missing/start").mock(
        return_value=Response(404, json={"message": "plan not found"})
    )
    respx.post(f"{BASE_URL}/api/Computers/H1/Plans/missing/stop").mock(
        return_value=Response(404, json={"message": "plan not found"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-404-start-stop")
    try:
        start_result = await mcp.call_tool("msp360_start_plan", {"hid": "H1", "plan_id": "missing"})
        stop_result = await mcp.call_tool("msp360_stop_plan", {"hid": "H1", "plan_id": "missing"})
    finally:
        _credentials_var.reset(token)
    for result in (start_result, stop_result):
        envelope = json.loads(_result_text(result))
        assert envelope["error"]["code"] == "not_found"


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_returns_authenticated_without_token():
    """TC1 (AC1): valid credentials -> {authenticated: true, expires_in: <int>}, no access_token key."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "secret-tok-1", "expires_in": 1800})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-ok")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"authenticated": True, "expires_in": 1800}
    assert "access_token" not in body


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_missing_expires_in_returns_null():
    """TC2 (AC1): vendor response omits expires_in -> expires_in: null, no raise."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "secret-tok-2"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-no-expiry")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"authenticated": True, "expires_in": None}


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_rejected_credentials_returns_unauthorized():
    """TC3 (AC2): vendor 401 on the login call -> unauthorized/retryable:false envelope."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-401")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_forbidden_returns_unauthorized():
    """TC4 (AC2): vendor 403 on the login call -> same unauthorized/retryable:false envelope as 401."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(403, json={"message": "invalid username or password"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-403")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_never_exposes_raw_token_or_password():
    """TC7 (AC5): a distinctive access_token string from a mocked 200 response must not appear
    anywhere in the tool's returned JSON text."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "secret-tok-leak-check", "expires_in": 1800})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-leak-check")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    assert "secret-tok-leak-check" not in _result_text(result)


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_does_not_use_or_populate_token_cache():
    """verify_login() is a fresh-login-every-time connectivity check (PRD-21604 non-functional):
    it must not read a pre-existing cached token for this credential pair, and must not leave a
    new cache entry behind for other tools to pick up."""
    _token_cache.invalidate(_fingerprint("user-login-nocache", "pw"))
    login_route = respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-nocache", "expires_in": 60})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-nocache")
    try:
        await mcp.call_tool("msp360_provider_login", {})
        await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    # Two calls -> two fresh vendor logins, unlike the other tools' cached-token path.
    assert login_route.call_count == 2
    assert _token_cache.get(_fingerprint("user-login-nocache", "pw")) is None


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_upstream_error_on_5xx_or_timeout():
    """TC8 (AC6): vendor 5xx and a connection timeout on the login call both map to the
    upstream_error/retryable:true envelope, not an unhandled exception."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(return_value=Response(503, json={"message": "down"}))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-login-5xx")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=httpx.ConnectTimeout("timed out"))
    token = _set_creds("user-login-timeout")
    try:
        result = await mcp.call_tool("msp360_provider_login", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True


@pytest.mark.asyncio
@respx.mock
async def test_provider_login_isolates_concurrent_tenant_credentials():
    """TC6 (AC4): two tenants calling msp360_provider_login concurrently, one with valid
    credentials and one invalid, never see each other's outcome."""

    def login_side_effect(request):
        body = json.loads(request.content)
        if body["UserName"] == "good-account":
            return Response(200, json={"access_token": "tokGood", "expires_in": 900})
        return Response(401, json={"message": "invalid username or password"})

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_provider_login", {})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    result_good, result_bad = await asyncio.gather(call_as("good-account"), call_as("bad-account"))

    assert result_good == {"authenticated": True, "expires_in": 900}
    assert result_bad["error"]["code"] == "unauthorized"


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_requests_with_different_credentials_never_cross_talk():
    """TC-MSP-012 (AC10): no real second MSP360 account was available at build
    time, so this exercises the same isolation guarantee the design doc
    proposed as a local-harness substitute — two mocked vendor backends
    behind the shared base URL, driven by two concurrent asyncio Tasks (each
    Task gets its own copy of the credential ContextVar, the same isolation
    the ASGI middleware relies on per-request in production).
    """

    def login_side_effect(request):
        body = json.loads(request.content)
        token = "tokA" if body["UserName"] == "accountA" else "tokB"
        return Response(200, json={"access_token": token, "expires_in": 3600})

    def monitoring_side_effect(request):
        auth = request.headers["Authorization"]
        company = "CompanyA" if auth == "Bearer tokA" else "CompanyB"
        return Response(200, json=[{"PlanId": "P1", "CompanyName": company, "ComputerName": "PC1"}])

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    respx.get(f"{BASE_URL}/api/Monitoring").mock(side_effect=monitoring_side_effect)

    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_get_monitoring", {})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    # asyncio.gather schedules each coroutine as its own Task, and each Task
    # captures its own copy of the contextvars context at creation time — the
    # same mechanism CredentialMiddleware relies on per ASGI request.
    result_a, result_b = await asyncio.gather(call_as("accountA"), call_as("accountB"))

    assert result_a["runs"][0]["company_name"] == "CompanyA"
    assert result_b["runs"][0]["company_name"] == "CompanyB"

    fp_a = _fingerprint("accountA", "pw-accountA")
    fp_b = _fingerprint("accountB", "pw-accountB")
    assert _token_cache.get(fp_a) == "tokA"
    assert _token_cache.get(fp_b) == "tokB"


# -- msp360_list_companies (PRD-21605) ------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_returns_trimmed_fields():
    """TC1 (AC1)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-companies-1", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Companies").mock(
        return_value=Response(
            200,
            json=[
                {
                    "Id": "C1",
                    "Name": "Acme",
                    "StorageLimit": 1000,
                    "LicenseSettings": 0,
                    "Destinations": ["d1"],
                    "DefaultLicense": 1,
                    "AllowedLicenses": [1, 2],
                },
                {"Id": "C2", "Name": "Contoso", "StorageLimit": 2000, "LicenseSettings": 1},
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-basic")
    try:
        result = await mcp.call_tool("msp360_list_companies", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {
        "companies": [
            {"company_id": "C1", "name": "Acme", "storage_limit_bytes": 1000, "license_settings": 0},
            {"company_id": "C2", "name": "Contoso", "storage_limit_bytes": 2000, "license_settings": 1},
        ],
        "count": 2,
        "has_more": False,
    }


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_empty_result_is_not_an_error():
    """TC2 (AC2)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-companies-empty", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Companies").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-empty")
    try:
        result = await mcp.call_tool("msp360_list_companies", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"companies": [], "count": 0, "has_more": False}
    assert "error" not in body


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_login_rejected_returns_unauthorized_without_calling_list():
    """TC3 (AC3)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    list_route = respx.get(f"{BASE_URL}/api/Companies").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-bad-creds")
    try:
        result = await mcp.call_tool("msp360_list_companies", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False
    assert list_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_isolates_concurrent_tenant_results():
    """TC5 (AC5)."""

    def login_side_effect(request):
        body = json.loads(request.content)
        token = "tokCompaniesA" if body["UserName"] == "companiesAccountA" else "tokCompaniesB"
        return Response(200, json={"access_token": token, "expires_in": 3600})

    def companies_side_effect(request):
        auth = request.headers["Authorization"]
        if auth == "Bearer tokCompaniesA":
            return Response(200, json=[{"Id": "C1", "Name": "Acme", "StorageLimit": 1, "LicenseSettings": 0}])
        return Response(200, json=[{"Id": "C2", "Name": "Contoso", "StorageLimit": 2, "LicenseSettings": 0}])

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    respx.get(f"{BASE_URL}/api/Companies").mock(side_effect=companies_side_effect)

    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_list_companies", {})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    result_a, result_b = await asyncio.gather(
        call_as("companiesAccountA"), call_as("companiesAccountB")
    )

    assert result_a["companies"] == [{"company_id": "C1", "name": "Acme", "storage_limit_bytes": 1, "license_settings": 0}]
    assert result_b["companies"] == [{"company_id": "C2", "name": "Contoso", "storage_limit_bytes": 2, "license_settings": 0}]


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_never_exposes_raw_token_or_password(caplog):
    """TC6 (AC6)."""
    distinctive_token = "SECRET-TOKEN-xyz789-do-not-leak"
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": distinctive_token, "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Companies").mock(
        return_value=Response(200, json=[{"Id": "C1", "Name": "Acme", "StorageLimit": 1, "LicenseSettings": 0}])
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-token-leak", password="SuperSecretPassword123")
    try:
        with caplog.at_level("DEBUG"):
            result = await mcp.call_tool("msp360_list_companies", {})
    finally:
        _credentials_var.reset(token)
    response_text = _result_text(result)
    assert distinctive_token not in response_text
    assert "SuperSecretPassword123" not in response_text
    for record in caplog.records:
        assert distinctive_token not in record.getMessage()
        assert "SuperSecretPassword123" not in record.getMessage()


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_default_limit_is_50():
    """TC7a (AC7)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-companies-limit50", "expires_in": 3600})
    )
    records = [{"Id": f"C{i}", "Name": f"Company {i}", "StorageLimit": i, "LicenseSettings": 0} for i in range(60)]
    respx.get(f"{BASE_URL}/api/Companies").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-limit50")
    try:
        result = await mcp.call_tool("msp360_list_companies", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["companies"]) == 50
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_limit_above_count_returns_all():
    """TC7b (AC7)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-companies-limit200", "expires_in": 3600})
    )
    records = [{"Id": f"C{i}", "Name": f"Company {i}", "StorageLimit": i, "LicenseSettings": 0} for i in range(60)]
    respx.get(f"{BASE_URL}/api/Companies").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-limit200")
    try:
        result = await mcp.call_tool("msp360_list_companies", {"limit": 200})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["companies"]) == 60
    assert body["has_more"] is False


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_hard_cap_wins_over_requested_limit():
    """TC7c (AC7)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-companies-hardcap", "expires_in": 3600})
    )
    records = [{"Id": f"C{i}", "Name": f"Company {i}", "StorageLimit": i, "LicenseSettings": 0} for i in range(250)]
    respx.get(f"{BASE_URL}/api/Companies").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-hardcap")
    try:
        result = await mcp.call_tool("msp360_list_companies", {"limit": 500})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["companies"]) <= 200
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_companies_upstream_error_on_5xx_or_timeout():
    """TC8 (AC8)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-companies-5xx", "expires_in": 3600})
    )
    route = respx.get(f"{BASE_URL}/api/Companies").mock(
        side_effect=[
            Response(500, headers={"Retry-After": "0"}, json={"message": "internal error"}),
            Response(500, headers={"Retry-After": "0"}, json={"message": "internal error"}),
            Response(500, headers={"Retry-After": "0"}, json={"message": "internal error"}),
            Response(500, headers={"Retry-After": "0"}, json={"message": "internal error"}),
        ]
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-companies-5xx")
    try:
        result = await mcp.call_tool("msp360_list_companies", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True
    assert route.call_count == 4


# -- msp360_list_user_computers (PRD-21607) --------------------------------
#
# Joins GET /api/Users/{userid}/Computers (inventory: name + policy id only)
# with GET /api/Monitoring/{userId} (per-plan status) by ComputerName. See
# docs/tickets/PRD-21607.md "Tech design" for why neither vendor endpoint
# alone satisfies the ticket.


def _computers_route(user_id: str = "U1"):
    return respx.get(f"{BASE_URL}/api/Users/{user_id}/Computers")


def _monitoring_route(user_id: str = "U1"):
    return respx.get(f"{BASE_URL}/api/Monitoring/{user_id}")


def _mock_login(token: str = "tok-uc"):
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": token, "expires_in": 3600})
    )


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_joins_inventory_and_monitoring():
    _mock_login()
    _computers_route().mock(
        return_value=Response(
            200,
            json=[
                {"DestinationId": "D1", "ComputerName": "PC1"},
                {"DestinationId": "D2", "ComputerName": "PC2"},
            ],
        )
    )
    _monitoring_route().mock(
        return_value=Response(
            200,
            json=[
                {
                    "ComputerName": "PC1",
                    "PlanId": "P1",
                    "PlanName": "Daily",
                    "Status": 0,
                    "LastStart": "2026-11-01T00:00:00Z",
                    "ErrorMessage": None,
                },
                {
                    "ComputerName": "PC2",
                    "PlanId": "P2",
                    "PlanName": "Weekly",
                    "Status": 0,
                    "LastStart": "2026-11-02T00:00:00Z",
                    "ErrorMessage": None,
                },
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-join")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["count"] == 2
    assert body["has_more"] is False
    for entry in body["computers"]:
        assert set(entry) == {"destination_id", "computer_name", "status", "last_backup_date", "plans"}
        assert entry["plans"]
        for plan in entry["plans"]:
            assert set(plan) == {"plan_id", "plan_name", "status", "last_start", "error_message"}


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_empty_result_is_not_an_error():
    _mock_login()
    _computers_route().mock(return_value=Response(200, json=[]))
    _monitoring_route().mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-empty")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"computers": [], "count": 0, "has_more": False}


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_no_monitoring_data_is_no_data_status():
    _mock_login()
    _computers_route().mock(
        return_value=Response(200, json=[{"DestinationId": "D1", "ComputerName": "NEW-PC"}])
    )
    _monitoring_route().mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-nodata")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["count"] == 1
    entry = body["computers"][0]
    assert entry["status"] == "no_data"
    assert entry["last_backup_date"] is None
    assert entry["plans"] == []


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_aggregates_most_severe_status_and_latest_backup_date():
    _mock_login()
    _computers_route().mock(
        return_value=Response(200, json=[{"DestinationId": "D1", "ComputerName": "PC1"}])
    )
    _monitoring_route().mock(
        return_value=Response(
            200,
            json=[
                {
                    "ComputerName": "PC1",
                    "PlanId": "P1",
                    "PlanName": "Daily",
                    "Status": 0,  # Success
                    "LastStart": "2026-11-01T00:00:00Z",
                    "ErrorMessage": None,
                },
                {
                    "ComputerName": "PC1",
                    "PlanId": "P2",
                    "PlanName": "Weekly",
                    "Status": 2,  # Error
                    "LastStart": "2026-11-03T00:00:00Z",
                    "ErrorMessage": "disk full",
                },
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-severity")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    entry = body["computers"][0]
    assert entry["status"] == "error"
    assert entry["last_backup_date"] == "2026-11-03T00:00:00Z"


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_maps_all_status_codes_to_labels():
    _mock_login()
    labels = [
        "success",
        "overdue",
        "error",
        "running",
        "unknown",
        "interrupted",
        "unexpectedly_closed",
        "warning",
    ]
    _computers_route().mock(
        return_value=Response(
            200,
            json=[{"DestinationId": f"D{i}", "ComputerName": f"PC{i}"} for i in range(8)],
        )
    )
    _monitoring_route().mock(
        return_value=Response(
            200,
            json=[
                {
                    "ComputerName": f"PC{i}",
                    "PlanId": f"P{i}",
                    "PlanName": "Daily",
                    "Status": i,
                    "LastStart": "2026-11-01T00:00:00Z",
                    "ErrorMessage": None,
                }
                for i in range(8)
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-labels")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    by_name = {c["computer_name"]: c for c in body["computers"]}
    for i, label in enumerate(labels):
        assert by_name[f"PC{i}"]["status"] == label
        assert by_name[f"PC{i}"]["plans"][0]["status"] == label


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_login_rejected_returns_unauthorized_without_calling_vendor():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    computers_route = _computers_route()
    monitoring_route = _monitoring_route()
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-badcreds")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False
    assert not computers_route.called
    assert not monitoring_route.called


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_isolates_concurrent_tenant_results():
    """TC8 (AC8): two tenants, two mocked backends behind the same base URL,
    driven by concurrent asyncio Tasks — same technique as
    test_concurrent_requests_with_different_credentials_never_cross_talk.
    """

    def login_side_effect(request):
        body = json.loads(request.content)
        token = "tokA" if body["UserName"] == "accountA-uc" else "tokB"
        return Response(200, json={"access_token": token, "expires_in": 3600})

    def computers_side_effect(request):
        auth = request.headers["Authorization"]
        name = "ALICE-PC" if auth == "Bearer tokA" else "BOB-PC"
        return Response(200, json=[{"DestinationId": "D1", "ComputerName": name}])

    def monitoring_side_effect(request):
        auth = request.headers["Authorization"]
        name = "ALICE-PC" if auth == "Bearer tokA" else "BOB-PC"
        return Response(
            200,
            json=[
                {
                    "ComputerName": name,
                    "PlanId": "P1",
                    "PlanName": "Daily",
                    "Status": 0,
                    "LastStart": "2026-11-01T00:00:00Z",
                }
            ],
        )

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    _computers_route().mock(side_effect=computers_side_effect)
    _monitoring_route().mock(side_effect=monitoring_side_effect)

    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    result_a, result_b = await asyncio.gather(call_as("accountA-uc"), call_as("accountB-uc"))

    assert result_a["computers"][0]["computer_name"] == "ALICE-PC"
    assert result_b["computers"][0]["computer_name"] == "BOB-PC"

    fp_a = _fingerprint("accountA-uc", "pw-accountA-uc")
    fp_b = _fingerprint("accountB-uc", "pw-accountB-uc")
    assert _token_cache.get(fp_a) == "tokA"
    assert _token_cache.get(fp_b) == "tokB"


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_never_exposes_raw_token_or_password(caplog):
    secret_token = "sekret-access-token-value-xyz"
    secret_password = "my-s3cret-password"
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": secret_token, "expires_in": 3600})
    )
    _computers_route().mock(
        return_value=Response(200, json=[{"DestinationId": "D1", "ComputerName": "PC1"}])
    )
    _monitoring_route().mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-nosecret", password=secret_password)
    try:
        with caplog.at_level("DEBUG"):
            result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    text = _result_text(result)
    assert secret_token not in text
    assert secret_password not in text
    log_text = caplog.text
    assert secret_token not in log_text
    assert secret_password not in log_text


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_default_limit_caps_at_50():
    _mock_login()
    _computers_route().mock(
        return_value=Response(
            200, json=[{"DestinationId": f"D{i}", "ComputerName": f"PC{i}"} for i in range(60)]
        )
    )
    _monitoring_route().mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-cap50")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["computers"]) == 50
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_limit_above_actual_count_returns_all():
    _mock_login()
    _computers_route().mock(
        return_value=Response(
            200, json=[{"DestinationId": f"D{i}", "ComputerName": f"PC{i}"} for i in range(60)]
        )
    )
    _monitoring_route().mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-cap200")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1", "limit": 200})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["computers"]) == 60
    assert body["has_more"] is False


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_hard_cap_wins_over_requested_limit():
    _mock_login()
    _computers_route().mock(
        return_value=Response(
            200, json=[{"DestinationId": f"D{i}", "ComputerName": f"PC{i}"} for i in range(60)]
        )
    )
    _monitoring_route().mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-hardcap")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1", "limit": 500})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["computers"]) <= 200


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_monitoring_upstream_error_maps_to_upstream_error():
    _mock_login()
    _computers_route().mock(
        return_value=Response(200, json=[{"DestinationId": "D1", "ComputerName": "PC1"}])
    )
    _monitoring_route().mock(return_value=Response(503, json={"message": "backend unavailable"}))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-upstream")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "U1"})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_user_computers_unrecognized_user_id_maps_to_not_found():
    _mock_login()
    _computers_route(user_id="missing").mock(
        return_value=Response(404, json={"message": "user not found"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-uc-notfound")
    try:
        result = await mcp.call_tool("msp360_list_user_computers", {"user_id": "missing"})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "not_found"
    assert envelope["error"]["retryable"] is False


# -- msp360_list_domains (PRD-21609) --------------------------------------


# -- msp360_list_domains (PRD-21609) --------------------------------------


def _domain_raw(domain: str, **overrides) -> dict:
    record = {
        "Domain": domain,
        "Storage": "12.3 GB",
        "StorageLimit": {"TotalLimit": 100, "CommandDriveLimit": 50, "OtherServicesLimit": 50},
        "StorageUsage": {"Total": 12.3},
        "ActivatedLicenses": 3,
    }
    record.update(overrides)
    return record


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_returns_renamed_fields():
    """TC1 (AC1)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-domains-1", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/apps/domains").mock(
        return_value=Response(200, json=[_domain_raw("acme.local"), _domain_raw("beta.local", ActivatedLicenses=5)])
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-list")
    try:
        result = await mcp.call_tool("msp360_list_domains", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body["count"] == 2
    assert body["has_more"] is False
    for entry in body["domains"]:
        assert set(entry) == {"domain", "storage", "storage_limit", "storage_usage_total", "activated_licenses"}
        assert set(entry["storage_limit"]) == {"total_limit", "command_drive_limit", "other_services_limit"}
    assert body["domains"][0]["domain"] == "acme.local"
    assert body["domains"][1]["activated_licenses"] == 5


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_empty_result_is_not_an_error():
    """TC2 (AC2)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-domains-empty", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/apps/domains").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-empty")
    try:
        result = await mcp.call_tool("msp360_list_domains", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"domains": [], "count": 0, "has_more": False}
    assert "error" not in body


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_login_rejected_returns_unauthorized_without_calling_list():
    """TC3 (AC3): login 401 must short-circuit before the list call."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    list_route = respx.get(f"{BASE_URL}/api/apps/domains").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-bad-creds")
    try:
        result = await mcp.call_tool("msp360_list_domains", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False
    assert list_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_isolates_concurrent_tenant_results():
    """TC5 (AC5)."""

    def login_side_effect(request):
        body = json.loads(request.content)
        token = "tokA" if body["UserName"] == "accountA-domains" else "tokB"
        return Response(200, json={"access_token": token, "expires_in": 3600})

    def domains_side_effect(request):
        auth = request.headers["Authorization"]
        domain = "acme.local" if auth == "Bearer tokA" else "contoso.local"
        return Response(200, json=[_domain_raw(domain)])

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    respx.get(f"{BASE_URL}/api/apps/domains").mock(side_effect=domains_side_effect)

    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_list_domains", {})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    result_a, result_b = await asyncio.gather(
        call_as("accountA-domains"), call_as("accountB-domains")
    )

    assert result_a["domains"][0]["domain"] == "acme.local"
    assert result_b["domains"][0]["domain"] == "contoso.local"


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_never_exposes_raw_token_or_password(caplog):
    """TC6 (AC6): the vendor access_token must not appear in the tool's
    response body or in any log output captured during the call.
    """
    secret_token = "SECRET-ACCESS-TOKEN-xyz123"
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": secret_token, "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/apps/domains").mock(return_value=Response(200, json=[_domain_raw("acme.local")]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-token-leak")
    try:
        with caplog.at_level("DEBUG"):
            result = await mcp.call_tool("msp360_list_domains", {})
    finally:
        _credentials_var.reset(token)
    response_text = _result_text(result)
    assert secret_token not in response_text
    assert all(secret_token not in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_default_limit_is_50():
    """TC7a (AC7)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-domains-page-a", "expires_in": 3600})
    )
    records = [_domain_raw(f"domain{i}.local") for i in range(60)]
    respx.get(f"{BASE_URL}/api/apps/domains").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-page-a")
    try:
        result = await mcp.call_tool("msp360_list_domains", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["domains"]) == 50
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_limit_above_count_returns_all():
    """TC7b (AC7)."""
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-domains-page-b", "expires_in": 3600})
    )
    records = [_domain_raw(f"domain{i}.local") for i in range(60)]
    respx.get(f"{BASE_URL}/api/apps/domains").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-page-b")
    try:
        result = await mcp.call_tool("msp360_list_domains", {"limit": 200})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["domains"]) == 60
    assert body["has_more"] is False


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_hard_cap_wins_over_requested_limit():
    """TC7c (AC7): 250 domains (above the 200 hard cap) so the cap actually
    binds, distinct from TC7b where the record count itself is under 200.

    Domain records carry a nested storage_limit object, so (like
    test_monitoring_caps_result_size_and_sets_has_more's 300-record case) the
    20,000-character serialization backstop in errors.dump_json binds before
    the 200-record cap does -- AC7's own "whichever bound is hit first"
    clause, so the assertion is <= 200 (an upper bound), not == 200.
    """
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-domains-page-c", "expires_in": 3600})
    )
    records = [_domain_raw(f"domain{i}.local") for i in range(250)]
    respx.get(f"{BASE_URL}/api/apps/domains").mock(return_value=Response(200, json=records))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-page-c")
    try:
        result = await mcp.call_tool("msp360_list_domains", {"limit": 500})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["domains"]) <= 200
    assert body["has_more"] is True
    assert len(_result_text(result)) < 20_000


@pytest.mark.asyncio
@respx.mock
async def test_list_domains_upstream_error_on_5xx_or_timeout():
    """TC8 (AC8): a 5xx (or timeout, same code path via Msp360ApiError) from
    /api/apps/domains must map to upstream_error/retryable, never an
    unhandled exception. Uses repeated 5xx responses with Retry-After: 0
    rather than a real network timeout, matching
    test_429_triggers_bounded_retry_then_rate_limited_envelope's technique for
    a deterministic, fast test of the same bounded-retry-then-envelope path.
    """
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-domains-5xx", "expires_in": 3600})
    )
    route = respx.get(f"{BASE_URL}/api/apps/domains").mock(
        side_effect=[
            Response(503, headers={"Retry-After": "0"}, json={"message": "unavailable"}),
            Response(503, headers={"Retry-After": "0"}, json={"message": "unavailable"}),
            Response(503, headers={"Retry-After": "0"}, json={"message": "unavailable"}),
            Response(503, headers={"Retry-After": "0"}, json={"message": "unavailable"}),
        ]
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-domains-5xx")
    try:
        result = await mcp.call_tool("msp360_list_domains", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True
    assert route.call_count == 4


# -- msp360_list_users (PRD-21606) -----------------------------------------
#
# AC4 (missing-header -> 401, no vendor call) is already covered generically
# by the shared credential middleware -- see
# tests/test_middleware.py::test_mcp_without_credentials_returns_401_with_required_headers,
# which runs before any tool dispatch and therefore applies to this tool too.


@pytest.mark.asyncio
@respx.mock
async def test_list_users_returns_trimmed_fields():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-1", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Users").mock(
        return_value=Response(
            200,
            json=[
                {
                    "ID": "U1",
                    "Email": "alice@acme.test",
                    "FirstName": "Alice",
                    "LastName": "Anderson",
                    "NotificationEmails": ["alice@acme.test"],
                    "Company": "Acme",
                    "Enabled": True,
                    "LicenseManagmentMode": 0,
                    "SpaceUsed": 1024,
                    "DestinationList": [{"ID": "D1"}],
                },
                {
                    "ID": "U2",
                    "Email": "bob@acme.test",
                    "FirstName": "Bob",
                    "LastName": "Brown",
                    "NotificationEmails": [],
                    "Company": "Acme",
                    "Enabled": True,
                    "LicenseManagmentMode": 1,
                    "SpaceUsed": 2048,
                    "DestinationList": [],
                },
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-1")
    try:
        result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {
        "users": [
            {"user_id": "U1", "email": "alice@acme.test", "company": "Acme", "enabled": True, "space_used_kb": 1024},
            {"user_id": "U2", "email": "bob@acme.test", "company": "Acme", "enabled": True, "space_used_kb": 2048},
        ],
        "count": 2,
        "has_more": False,
    }
    for user in body["users"]:
        assert set(user) == {"user_id", "email", "company", "enabled", "space_used_kb"}


@pytest.mark.asyncio
@respx.mock
async def test_list_users_empty_result_is_not_an_error():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-empty", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Users").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-empty")
    try:
        result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"users": [], "count": 0, "has_more": False}
    assert "error" not in body


@pytest.mark.asyncio
@respx.mock
async def test_list_users_login_rejected_returns_unauthorized_without_calling_list():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    list_route = respx.get(f"{BASE_URL}/api/Users").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-bad-creds")
    try:
        result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False
    assert list_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_list_users_isolates_concurrent_tenant_results():
    def login_side_effect(request):
        body = json.loads(request.content)
        token = "tokUsersA" if body["UserName"] == "tenantA" else "tokUsersB"
        return Response(200, json={"access_token": token, "expires_in": 3600})

    def users_side_effect(request):
        auth = request.headers["Authorization"]
        if auth == "Bearer tokUsersA":
            email = "alice@acme.test"
        else:
            email = "bob@contoso.test"
        return Response(
            200,
            json=[{"ID": "U1", "Email": email, "Company": "C", "Enabled": True, "SpaceUsed": 1}],
        )

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    respx.get(f"{BASE_URL}/api/Users").mock(side_effect=users_side_effect)

    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_list_users", {})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    result_a, result_b = await asyncio.gather(call_as("tenantA"), call_as("tenantB"))

    assert result_a["users"][0]["email"] == "alice@acme.test"
    assert result_b["users"][0]["email"] == "bob@contoso.test"
    assert len(result_a["users"]) == 1
    assert len(result_b["users"]) == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_users_never_exposes_raw_token_or_password(caplog):
    distinctive_token = "distinctive-secret-token-xyz-987"
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": distinctive_token, "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Users").mock(
        return_value=Response(
            200, json=[{"ID": "U1", "Email": "alice@acme.test", "Company": "C", "Enabled": True, "SpaceUsed": 1}]
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-no-leak", password="s3cret-pw")
    try:
        with caplog.at_level("DEBUG"):
            result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    result_text = _result_text(result)
    assert distinctive_token not in result_text
    assert "s3cret-pw" not in result_text
    log_text = caplog.text
    assert distinctive_token not in log_text
    assert "s3cret-pw" not in log_text


@pytest.mark.asyncio
@respx.mock
async def test_list_users_default_limit_caps_at_50():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-60", "expires_in": 3600})
    )
    users = [
        {"ID": f"U{i}", "Email": f"user{i}@acme.test", "Company": "Acme", "Enabled": True, "SpaceUsed": i}
        for i in range(60)
    ]
    respx.get(f"{BASE_URL}/api/Users").mock(return_value=Response(200, json=users))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-default-limit")
    try:
        result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["users"]) == 50
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_users_limit_above_actual_count_returns_all():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-60b", "expires_in": 3600})
    )
    users = [
        {"ID": f"U{i}", "Email": f"user{i}@acme.test", "Company": "Acme", "Enabled": True, "SpaceUsed": i}
        for i in range(60)
    ]
    respx.get(f"{BASE_URL}/api/Users").mock(return_value=Response(200, json=users))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-limit-200")
    try:
        result = await mcp.call_tool("msp360_list_users", {"limit": 200})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["users"]) == 60
    assert body["has_more"] is False


@pytest.mark.asyncio
@respx.mock
async def test_list_users_hard_cap_wins_over_requested_limit():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-250c", "expires_in": 3600})
    )
    users = [
        {"ID": f"U{i}", "Email": f"user{i}@acme.test", "Company": "Acme", "Enabled": True, "SpaceUsed": i}
        for i in range(250)
    ]
    respx.get(f"{BASE_URL}/api/Users").mock(return_value=Response(200, json=users))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-hard-cap")
    try:
        result = await mcp.call_tool("msp360_list_users", {"limit": 500})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    # 250 upstream users, requested limit 500: the 200-item hard cap must win.
    assert len(body["users"]) == 200
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_users_upstream_timeout_or_5xx_maps_to_upstream_error():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-5xx", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Users").mock(
        return_value=Response(500, json={"message": "internal server error"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-5xx")
    try:
        result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_users_does_not_filter_disabled_users():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-users-disabled", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Users").mock(
        return_value=Response(
            200,
            json=[
                {"ID": "U1", "Email": "active@acme.test", "Company": "Acme", "Enabled": True, "SpaceUsed": 10},
                {"ID": "U2", "Email": "inactive@acme.test", "Company": "Acme", "Enabled": False, "SpaceUsed": 20},
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-users-disabled")
    try:
        result = await mcp.call_tool("msp360_list_users", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["users"]) == 2
    by_id = {u["user_id"]: u["enabled"] for u in body["users"]}
    assert by_id == {"U1": True, "U2": False}


# -- msp360_list_packages (PRD-21608) ---------------------------------------
#
# AC4 (missing-header -> 401, no vendor call) is already covered generically
# by the shared credential middleware -- see
# tests/test_middleware.py::test_mcp_without_credentials_returns_401_with_required_headers,
# which runs before any tool dispatch and therefore applies to this tool too.


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_returns_trimmed_fields():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-1", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Packages").mock(
        return_value=Response(
            200,
            json=[
                {
                    "ID": 1,
                    "Name": "Starter",
                    "Cost": 9.99,
                    "StorageLimit": 100.0,
                    "RestoreLimit": 50.0,
                    "Description": "Entry tier",
                    "Enabled": True,
                    "isGlacierRestoreLimit": False,
                    "UseRestoreLimit": True,
                    "GlacierRestoreType": 0,
                },
                {
                    "ID": 2,
                    "Name": "Enterprise",
                    "Cost": 99.99,
                    "StorageLimit": 1000.0,
                    "RestoreLimit": 500.0,
                    "Description": "Top tier",
                    "Enabled": True,
                    "isGlacierRestoreLimit": True,
                    "UseRestoreLimit": True,
                    "GlacierRestoreType": 1,
                },
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-1")
    try:
        result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {
        "packages": [
            {
                "package_id": 1,
                "name": "Starter",
                "cost": 9.99,
                "storage_limit_gb": 100.0,
                "restore_limit_gb": 50.0,
                "enabled": True,
            },
            {
                "package_id": 2,
                "name": "Enterprise",
                "cost": 99.99,
                "storage_limit_gb": 1000.0,
                "restore_limit_gb": 500.0,
                "enabled": True,
            },
        ],
        "count": 2,
        "has_more": False,
    }
    for package in body["packages"]:
        assert set(package) == {
            "package_id",
            "name",
            "cost",
            "storage_limit_gb",
            "restore_limit_gb",
            "enabled",
        }


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_empty_result_is_not_an_error():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-empty", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Packages").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-empty")
    try:
        result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert body == {"packages": [], "count": 0, "has_more": False}
    assert "error" not in body


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_login_rejected_returns_unauthorized_without_calling_list():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(401, json={"message": "invalid username or password"})
    )
    list_route = respx.get(f"{BASE_URL}/api/Packages").mock(return_value=Response(200, json=[]))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-bad-creds")
    try:
        result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "unauthorized"
    assert envelope["error"]["retryable"] is False
    assert list_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_isolates_concurrent_tenant_results():
    def login_side_effect(request):
        body = json.loads(request.content)
        token = "tokPackagesA" if body["UserName"] == "tenantA-packages" else "tokPackagesB"
        return Response(200, json={"access_token": token, "expires_in": 3600})

    def packages_side_effect(request):
        auth = request.headers["Authorization"]
        if auth == "Bearer tokPackagesA":
            name = "Starter"
        else:
            name = "Enterprise"
        return Response(
            200,
            json=[
                {
                    "ID": 1,
                    "Name": name,
                    "Cost": 1.0,
                    "StorageLimit": 1.0,
                    "RestoreLimit": 1.0,
                    "Enabled": True,
                }
            ],
        )

    respx.post(f"{BASE_URL}/api/Provider/Login").mock(side_effect=login_side_effect)
    respx.get(f"{BASE_URL}/api/Packages").mock(side_effect=packages_side_effect)

    mcp = create_mcp_server(Settings())

    async def call_as(username: str) -> dict:
        token = _set_creds(username, password="pw-" + username)
        try:
            result = await mcp.call_tool("msp360_list_packages", {})
        finally:
            _credentials_var.reset(token)
        return json.loads(_result_text(result))

    result_a, result_b = await asyncio.gather(
        call_as("tenantA-packages"), call_as("tenantB-packages")
    )

    assert result_a["packages"][0]["name"] == "Starter"
    assert result_b["packages"][0]["name"] == "Enterprise"
    assert len(result_a["packages"]) == 1
    assert len(result_b["packages"]) == 1


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_never_exposes_raw_token_or_password(caplog):
    distinctive_token = "distinctive-secret-token-packages-456"
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": distinctive_token, "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Packages").mock(
        return_value=Response(
            200,
            json=[{"ID": 1, "Name": "Starter", "Cost": 1.0, "StorageLimit": 1.0, "RestoreLimit": 1.0, "Enabled": True}],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-no-leak", password="s3cret-pw-packages")
    try:
        with caplog.at_level("DEBUG"):
            result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    result_text = _result_text(result)
    assert distinctive_token not in result_text
    assert "s3cret-pw-packages" not in result_text
    log_text = caplog.text
    assert distinctive_token not in log_text
    assert "s3cret-pw-packages" not in log_text


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_default_limit_caps_at_50():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-60", "expires_in": 3600})
    )
    packages = [
        {"ID": i, "Name": f"Pkg{i}", "Cost": 1.0, "StorageLimit": 1.0, "RestoreLimit": 1.0, "Enabled": True}
        for i in range(60)
    ]
    respx.get(f"{BASE_URL}/api/Packages").mock(return_value=Response(200, json=packages))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-default-limit")
    try:
        result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["packages"]) == 50
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_limit_above_count_returns_all():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-60b", "expires_in": 3600})
    )
    packages = [
        {"ID": i, "Name": f"Pkg{i}", "Cost": 1.0, "StorageLimit": 1.0, "RestoreLimit": 1.0, "Enabled": True}
        for i in range(60)
    ]
    respx.get(f"{BASE_URL}/api/Packages").mock(return_value=Response(200, json=packages))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-limit-200")
    try:
        result = await mcp.call_tool("msp360_list_packages", {"limit": 200})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["packages"]) == 60
    assert body["has_more"] is False


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_hard_cap_wins_over_requested_limit():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-250c", "expires_in": 3600})
    )
    packages = [
        {"ID": i, "Name": f"Pkg{i}", "Cost": 1.0, "StorageLimit": 1.0, "RestoreLimit": 1.0, "Enabled": True}
        for i in range(250)
    ]
    respx.get(f"{BASE_URL}/api/Packages").mock(return_value=Response(200, json=packages))
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-hard-cap")
    try:
        result = await mcp.call_tool("msp360_list_packages", {"limit": 500})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    # 250 upstream packages, requested limit 500: the 200-item hard cap (or the
    # 20,000-character backstop, whichever binds first per AC7) must win.
    assert len(body["packages"]) <= 200
    assert body["has_more"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_upstream_error_on_5xx_or_timeout():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-5xx", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Packages").mock(
        return_value=Response(500, json={"message": "internal server error"})
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-5xx")
    try:
        result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    envelope = json.loads(_result_text(result))
    assert envelope["error"]["code"] == "upstream_error"
    assert envelope["error"]["retryable"] is True


@pytest.mark.asyncio
@respx.mock
async def test_list_packages_does_not_filter_disabled_packages():
    respx.post(f"{BASE_URL}/api/Provider/Login").mock(
        return_value=Response(200, json={"access_token": "tok-packages-disabled", "expires_in": 3600})
    )
    respx.get(f"{BASE_URL}/api/Packages").mock(
        return_value=Response(
            200,
            json=[
                {"ID": 1, "Name": "Active", "Cost": 1.0, "StorageLimit": 1.0, "RestoreLimit": 1.0, "Enabled": True},
                {"ID": 2, "Name": "Retired", "Cost": 1.0, "StorageLimit": 1.0, "RestoreLimit": 1.0, "Enabled": False},
            ],
        )
    )
    mcp = create_mcp_server(Settings())
    token = _set_creds("user-list-packages-disabled")
    try:
        result = await mcp.call_tool("msp360_list_packages", {})
    finally:
        _credentials_var.reset(token)
    body = json.loads(_result_text(result))
    assert len(body["packages"]) == 2
    by_id = {p["package_id"]: p["enabled"] for p in body["packages"]}
    assert by_id == {1: True, 2: False}
