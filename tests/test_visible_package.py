import json
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from msp360_mcp.tools import packages

ITEM = {"ID": 1, "Name": "Plan", "Enabled": False, "StorageLimit": 40, "RestoreLimit": 30, "Cost": 20}


@pytest.fixture
def app(monkeypatch):
    server = FastMCP()
    client = AsyncMock()
    client.list_packages.return_value = [ITEM]
    client.get.return_value = dict(ITEM, Description="hidden")
    monkeypatch.setattr(packages, "client_or_none", lambda: client)
    packages.register(server)
    return server, client


async def call(app, **args):
    value = await app.call_tool("msp360_get_package", {"package_id": 1, **args})
    return json.loads(value[0][0].text)


@pytest.mark.asyncio
async def test_package_access(app):
    server, client = app
    assert await call(server) == {
        "package_id": 1,
        "name": "Plan",
        "storage_limit_gb": 40,
        "restore_limit_gb": 30,
        "enabled": False,
    }
    client.get.assert_awaited_once_with("/api/Packages/1")
    client.get.reset_mock()
    client.list_packages.return_value = [dict(ITEM, ID=True)] * 50 + [ITEM]
    assert "error" in await call(server)
    client.get.assert_not_called()
    assert (await call(server, offset=50))["name"] == "Plan"
    client.list_packages.return_value = [dict(ITEM, Enabled=0), ITEM, dict(ITEM, Enabled=True)]
    value = await server.call_tool("msp360_list_packages", {"enabled": False})
    data = json.loads(value[0][0].text)
    assert data["examined"] == 3 and len(data["packages"]) == 1
    assert data["packages"][0]["enabled"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail", [None, {}, dict(ITEM, ID=True), dict(ITEM, ID=2), dict(ITEM, Name="Other")]
)
async def test_detail_mismatch(app, detail):
    server, client = app
    client.get.return_value = detail
    assert "error" in await call(server)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [True, "1", -1, 2147483648])
async def test_id(app, bad):
    server, client = app
    with pytest.raises(ToolError):
        await call(server, package_id=bad)
    client.list_packages.assert_not_called()
