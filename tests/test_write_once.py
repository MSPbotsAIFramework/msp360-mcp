"""Changes are sent once; the outcome is reported as it is known (generated tools and the hand-written start/stop plan tools).
Secrets: only msp360_provider_login_user returns the token, every other tool withholds secret-looking fields."""
import json
import uuid

import httpx
import pytest
import respx
from httpx import Response

from msp360_mcp.client import BASE_URL
from msp360_mcp.middleware import Credentials, _credentials_var
from msp360_mcp.server import create_mcp_server
from msp360_mcp.settings import Settings
from msp360_mcp.tools import generated_notes

PLAN = "/api/Computers/H1/Plans/P1"
GEN = ("msp360_computers_start_plan", {"hid": "H1", "id": "P1", "body": {}}, PLAN + "/start")
OLD = ("msp360_start_plan", {"hid": "H1", "plan_id": "P1"}, PLAN + "/start")
OLD_STOP = ("msp360_stop_plan", {"hid": "H1", "plan_id": "P1"}, PLAN + "/stop")
DELETE = ("msp360_packages_delete", {"id": "5"}, "/api/Packages/5")


def _server():
    return create_mcp_server(Settings(), check_grant=lambda n: True)


async def _run(case, route_kwargs, login=True):
    name, args, path = case
    user = "u" + uuid.uuid4().hex
    tok = _credentials_var.set(Credentials(username=user, password="p"))
    try:
        with respx.mock(assert_all_called=False) as m:
            m.post(f"{BASE_URL}/api/Provider/Login").mock(return_value=Response(200, json={"access_token": "t", "expires_in": 3600}))
            method = "DELETE" if name == DELETE[0] else "POST"
            route = m.route(method=method, url=f"{BASE_URL}{path}").mock(**route_kwargs)
            res = await _server().call_tool(name, args)
            n = route.call_count
    finally:
        _credentials_var.reset(tok)
    text = res[1]["result"] if isinstance(res, tuple) else res[0].text
    return json.loads(text), n


CASES = [GEN, OLD, OLD_STOP, DELETE]
UNKNOWN_ANSWERS = {
    "500": dict(return_value=Response(500, json={"message": "x"})),
    "502": dict(return_value=Response(502, text="bad gateway")),
    "timeout": dict(side_effect=httpx.ReadTimeout("t")),
    "disconnect": dict(side_effect=httpx.RemoteProtocolError("gone")),
    "redirect": dict(return_value=Response(302, headers={"location": "https://example.com/x"})),
    "empty200": dict(return_value=Response(200, content=b"")),
    "html200": dict(return_value=Response(200, text="<html>ok</html>", headers={"content-type": "text/html"})),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
@pytest.mark.parametrize("kind", sorted(UNKNOWN_ANSWERS))
async def test_unclear_outcome_is_unknown_and_sent_once(case, kind):
    data, n = await _run(case, UNKNOWN_ANSWERS[kind])
    assert n == 1
    err = data["error"]
    assert err["retryable"] is False
    assert "may already have been carried out" in err["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
async def test_429_was_not_run_and_can_be_retried(case):
    data, n = await _run(case, dict(return_value=Response(429, json={"message": "slow"})))
    assert n == 1 and data["error"]["retryable"] is True and "Not carried out" in data["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
async def test_4xx_gives_the_vendor_reason(case):
    data, n = await _run(case, dict(return_value=Response(422, json={"message": "Plan is locked"})))
    assert n == 1 and data["error"]["retryable"] is False and "Plan is locked" in data["error"]["message"]


@pytest.mark.asyncio
async def test_204_is_success():
    data, n = await _run(DELETE, dict(return_value=Response(204)))
    assert n == 1 and "error" not in data


@pytest.mark.asyncio
async def test_old_start_still_reports_started_on_json_answer():
    data, n = await _run(OLD, dict(return_value=Response(200, json={"ok": 1})))
    assert n == 1 and data == {"id": "P1", "status": "started"}


@pytest.mark.asyncio
async def test_expired_token_is_refreshed_once_and_the_write_sent_again():
    """A 401 means nothing was applied, so one re-login and one more send is safe."""
    user = "u" + uuid.uuid4().hex
    tok = _credentials_var.set(Credentials(username=user, password="p"))
    try:
        with respx.mock(assert_all_called=False) as m:
            m.post(f"{BASE_URL}/api/Provider/Login").mock(return_value=Response(200, json={"access_token": "t", "expires_in": 3600}))
            route = m.route(method="DELETE", url=f"{BASE_URL}/api/Packages/5").mock(side_effect=[Response(401, json={}), Response(200, json={"ok": 1})])
            res = await _server().call_tool("msp360_packages_delete", {"id": "5"})
            assert route.call_count == 2
    finally:
        _credentials_var.reset(tok)
    assert "error" not in json.loads(res[1]["result"])


@pytest.mark.asyncio
async def test_secrets_only_in_the_login_tool():
    body = {"access_token": "SECRET-TOKEN", "token_type": "bearer", "expires_in": 3600,
            "Items": [{"Name": "a", "Password": "pw", "SecretKey": "sk", "AccessKey": "ak", "SharedKey": "sh", "Pass": "x"}]}
    user = "u" + uuid.uuid4().hex
    tok = _credentials_var.set(Credentials(username=user, password="p"))
    try:
        with respx.mock(assert_all_called=False) as m:
            m.post(f"{BASE_URL}/api/Provider/Login").mock(return_value=Response(200, json=body))
            m.get(f"{BASE_URL}/api/Accounts").mock(return_value=Response(200, json=body))
            srv = _server()
            login = (await srv.call_tool("msp360_provider_login_user", {"body": {"UserName": "a", "Password": "b"}}))[1]["result"]
            other = (await srv.call_tool("msp360_accounts_get", {}))[1]["result"]
    finally:
        _credentials_var.reset(tok)
    assert "SECRET-TOKEN" in login
    for leaked in ("SECRET-TOKEN", "pw", "sk", "ak", "sh"):
        assert f'"{leaked}"' not in other and leaked not in other.replace("Items", "")
    desc = next(t for t in await srv.list_tools() if t.name == "msp360_provider_login_user").description
    assert desc.startswith("Returns a password / secret in plain text.")
    assert generated_notes.SECRET_TOOLS.keys() == {"msp360_provider_login_user"}
