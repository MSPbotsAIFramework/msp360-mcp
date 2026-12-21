# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Storage/license package listing (PRD-21608)."""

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


def _package_record(raw: dict) -> dict:
    # Only the fields the ticket's own ask plus AC9 (enabled flag) name are
    # kept; Description, isGlacierRestoreLimit, UseRestoreLimit, and
    # GlacierRestoreType are backup-engine-internal fields unrelated to "list
    # packages" and are dropped per SOP section 2.5 field trimming (design doc
    # PRD-21608 "Data & API contract"). StorageLimit/RestoreLimit are
    # vendor-confirmed GB values for this endpoint, so they are named
    # accordingly instead of assumed as bytes.
    return {
        "package_id": raw.get("ID", raw.get("package_id")),
        "name": raw.get("Name", raw.get("name")),
        "cost": raw.get("Cost", raw.get("cost")),
        "storage_limit_gb": raw.get("StorageLimit", raw.get("storage_limit_gb")),
        "restore_limit_gb": raw.get("RestoreLimit", raw.get("restore_limit_gb")),
        "enabled": raw.get("Enabled", raw.get("enabled")),
    }


def _visible_page(result, limit, offset):
    records = [_package_record(item) for item in _as_items(result)]
    page, more = cap_records(records, limit, offset)
    return dump_json({"packages": page, "count": len(page), "has_more": more})


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def msp360_list_packages(
        limit: Annotated[
            int | None, Field(description="Max packages to return (default 50, hard max 200).")
        ] = None,
        offset: Annotated[int | None, Field(description="Packages to skip, for paging past limit.")] = None,
        enabled: Annotated[bool | None, Field(strict=True)] = None,
    ) -> str:
        """List storage/license packages. Optionally filter by enabled flag within the visible page.

        When filtered, advance by examined. has_more describes the unfiltered source page.
        """
        client = client_or_none()
        if client is None:
            return NO_CREDENTIALS
        try:
            result = await client.list_packages()
        except Msp360ApiError as exc:
            return to_envelope(exc)
        text = _visible_page(result, limit, offset)
        if enabled is None:
            return text
        data = json.loads(text)
        page = data["packages"]
        rows = [row for row in page if row["enabled"] is enabled]
        return dump_json(
            {"packages": rows, "count": len(rows), "examined": len(page), "has_more": data["has_more"]}
        )

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True),
        meta={
            "category": "packages",
            "tags": ["msp360", "storage", "licenses"],
            "requiresExplicitGrant": False,
        },
    )
    async def msp360_get_package(
        package_id: Annotated[int, Field(strict=True, ge=0, le=2147483647)],
        offset: Annotated[int, Field(strict=True, ge=0, le=2147483647)] = 0,
    ) -> str:
        """Confirm storage and restore limits of a package visible on the selected 50-row page."""
        client = client_or_none()
        if client is None:
            return NO_CREDENTIALS
        invalid = error_envelope("upstream_error", "Package could not be confirmed", False)
        try:
            response = await client.list_packages()
            if not isinstance(response, list) and not (
                isinstance(response, dict)
                and any(isinstance(response.get(k), list) for k in ("Records", "records", "Items", "items"))
            ):
                return invalid
            rows = json.loads(_visible_page(response, 50, offset))["packages"]
            matches = [r for r in rows if type(r["package_id"]) is int and r["package_id"] == package_id]
            if len(matches) != 1:
                return error_envelope("not_found", "Package not on this page", False)
            row = matches[0]
            if not isinstance(row["name"], str) or not row["name"].strip():
                return invalid
            detail = await client.get(f"/api/Packages/{package_id}")
            if not isinstance(detail, dict) or type(detail.get("ID")) is not int:
                return invalid
            if detail["ID"] != package_id or detail.get("Name") != row["name"]:
                return invalid
            result = {"package_id": package_id, "name": row["name"]}
            if type(row["enabled"]) is bool and detail.get("Enabled") is row["enabled"]:
                result["enabled"] = row["enabled"]
            for key, src in (("storage_limit_gb", "StorageLimit"), ("restore_limit_gb", "RestoreLimit")):
                if (
                    type(row[key]) is int
                    and 0 <= row[key] <= 9007199254740991
                    and type(detail.get(src)) is int
                    and detail[src] == row[key]
                ):
                    result[key] = row[key]
            return dump_json(result)
        except Msp360ApiError as exc:
            code, retryable = classify_status(exc.status_code)
            return error_envelope(code, "Package confirmation failed", retryable)
        except (AttributeError, ValueError, TypeError, KeyError):
            return invalid
