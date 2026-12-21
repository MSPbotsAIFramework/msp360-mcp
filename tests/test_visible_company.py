import json
from unittest.mock import AsyncMock

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from msp360_mcp.tools import companies

ID = "12345678-1234-1234-1234-123456789abc"
ITEM = {"Id": ID, "Name": "Company", "StorageLimit": 70, "LicenseSettings": "omit"}


@pytest.fixture
def setup(monkeypatch):
    app = FastMCP()
    client = AsyncMock()
    client.list_companies.return_value = [ITEM]
    client.get.return_value = dict(ITEM, Destinations=["private"])
    monkeypatch.setattr(companies, "client_or_none", lambda: client)
    companies.register(app)
    return app, client


async def check(app, **args):
    result = await app.call_tool("msp360_get_company", {"company_id": ID, **args})
    return json.loads(result[0][0].text)


@pytest.mark.asyncio
async def test_company(setup):
    app, client = setup
    assert await check(app) == {"company_id": ID, "name": "Company", "storage_limit_bytes": 70}
    client.get.assert_awaited_once_with("/api/Companies/" + ID)
    client.get.return_value = dict(ITEM, StorageLimit=True)
    assert "storage_limit_bytes" not in await check(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, {}, dict(ITEM, Name="other"), dict(ITEM, Id="other")])
async def test_other_company(setup, row):
    app, client = setup
    client.get.return_value = row
    assert "error" in await check(app)


@pytest.mark.asyncio
async def test_list_page_bound(setup):
    app, client = setup
    client.list_companies.return_value = [{}] * 50 + [ITEM]
    assert "error" in await check(app)
    client.get.assert_not_called()
    assert (await check(app, offset=50))["company_id"] == ID
    client.list_companies.return_value = [{}] * 3 + [ITEM]
    result = await app.call_tool("msp360_list_companies", {"limit": 3, "name_contains": "Comp"})
    assert json.loads(result[0][0].text) == {"companies": [], "count": 0, "examined": 3, "has_more": True}


@pytest.mark.asyncio
async def test_invalid(setup):
    app, client = setup
    with pytest.raises(ToolError):
        await check(app, company_id="../other")
    client.list_companies.assert_not_called()


@pytest.mark.asyncio
async def test_storage_and_duplicate_visibility(setup):
    app, client = setup
    oversized = dict(ITEM, StorageLimit=2**53 + 1)
    client.list_companies.return_value = [oversized]
    client.get.return_value = oversized
    assert "storage_limit_bytes" not in await check(app)
    client.get.reset_mock()
    for malformed in ([ITEM, ITEM], {}, [None], [{"Id": ID, "Name": ""}]):
        client.list_companies.return_value = malformed
        assert "error" in await check(app)
    client.get.assert_not_called()
