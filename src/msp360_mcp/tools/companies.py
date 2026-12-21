# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Customer-company listing (PRD-21605)."""

import json
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ..client import Msp360ApiError
from ..errors import classify_status, dump_json, error_envelope, to_envelope
from ._common import NO_CREDENTIALS, cap_records, client_or_none


def _as_items(result: Any) -> list:
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        for key in ("Records", "records", "Items", "items"):
            value = result.get(key)
            if isinstance(value, list):
                return value
    return []


def _company_record(raw: dict) -> dict:
    # Vendor's `Id` is the ticket's "CompanyID" under a different name (design
    # doc OQ1) — only the four fields the ticket names are kept;
    # Destinations/DefaultLicense/AllowedLicenses are dropped (SOP section 2.5).
    return {
        "company_id": raw.get("Id", raw.get("company_id")),
        "name": raw.get("Name", raw.get("name")),
        "storage_limit_bytes": raw.get("StorageLimit", raw.get("storage_limit_bytes")),
        "license_settings": raw.get("LicenseSettings", raw.get("license_settings")),
    }


def _visible_page(result, limit, offset):
    records = [_company_record(item) for item in _as_items(result)]
    page, more = cap_records(records, limit, offset)
    return dump_json({"companies": page, "count": len(page), "has_more": more})


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def msp360_list_companies(
        limit: Annotated[
            int | None, Field(description="Max companies to return (default 50, hard max 200).")
        ] = None,
        offset: Annotated[int | None, Field(description="Companies to skip, for paging past limit.")] = None,
        name_contains: Annotated[str | None, Field(strict=True, pattern=r"\S", max_length=200)] = None,
    ) -> str:
        """List companies, optionally filtering by name within the original page.

        When filtered, advance the offset by examined. has_more describes the underlying list.
        """
        client = client_or_none()
        if client is None:
            return NO_CREDENTIALS
        try:
            result = await client.list_companies()
        except Msp360ApiError as exc:
            return to_envelope(exc)
        text = _visible_page(result, limit, offset)
        if name_contains is None:
            return text
        data = json.loads(text)
        term = name_contains.strip().casefold()
        page = data["companies"]
        matches = [row for row in page if isinstance(row["name"], str) and term in row["name"].casefold()]
        return dump_json(
            {"companies": matches, "count": len(matches), "examined": len(page), "has_more": data["has_more"]}
        )

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
        meta={"category": "companies", "tags": ["msp360", "customers"], "requiresExplicitGrant": False},
    )
    async def msp360_get_company(
        company_id: Annotated[
            str, Field(strict=True, pattern=r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
        ],
        offset: Annotated[int, Field(strict=True, ge=0, le=2147483647)] = 0,
    ) -> str:
        """Confirm a company on the selected company page and return its name and storage limit.

        Use the company ID from msp360_list_companies. Visibility is checked on up to 50 rows.
        """
        client = client_or_none()
        if client is None:
            return NO_CREDENTIALS
        inconsistent = error_envelope("upstream_error", "Company could not be confirmed", False)
        try:
            result = await client.list_companies()
            if not isinstance(result, list) and not (
                isinstance(result, dict)
                and any(isinstance(result.get(k), list) for k in ("Records", "records", "Items", "items"))
            ):
                return inconsistent
            page = json.loads(_visible_page(result, 50, offset))["companies"]
            candidates = [row for row in page if row["company_id"] == company_id]
            if len(candidates) != 1:
                return error_envelope("not_found", "Company not on this page", False)
            current = candidates[0]
            name = current["name"]
            if not isinstance(name, str) or not name.strip():
                return inconsistent
            raw = await client.get("/api/Companies/" + company_id)
            if not isinstance(raw, dict) or raw.get("Id") != company_id or raw.get("Name") != name:
                return inconsistent
            response = {"company_id": company_id, "name": name}
            storage = current["storage_limit_bytes"]
            if (
                type(storage) is int
                and 0 <= storage <= 9007199254740991
                and type(raw.get("StorageLimit")) is int
                and storage == raw["StorageLimit"]
            ):
                response["storage_limit_bytes"] = storage
            return dump_json(response)
        except Msp360ApiError as exc:
            code, retryable = classify_status(exc.status_code)
            return error_envelope(code, "Company confirmation failed", retryable)
        except (AttributeError, ValueError, TypeError, KeyError):
            return inconsistent
