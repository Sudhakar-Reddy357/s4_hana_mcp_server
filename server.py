"""
SAP S/4 HANA MCP Server
========================
A Model Context Protocol (MCP) server for SAP S/4 HANA operations.
Communicates with S/4 HANA via OData REST APIs using the ``requests`` library.
Provides tools for business partner management, sales orders, purchase orders,
material master, financial postings, system info, and custom OData queries.

Transport: Server-Sent Events (SSE) via Starlette + Uvicorn.
"""

import os
import logging
from typing import Annotated

import requests
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.requests import Request

from mcp.server.fastmcp import FastMCP
from mcp.server.sse import SseServerTransport

from pydantic import Field

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
)
logger = logging.getLogger("s4_hana_mcp_server")

# ---------------------------------------------------------------------------
# MCP Server Instance
# ---------------------------------------------------------------------------
mcp = FastMCP(
    "s4_hana_mcp_server",
    description="SAP S/4 HANA MCP Server – OData API tools for S/4 HANA",
)

# ---------------------------------------------------------------------------
# Connection State
# ---------------------------------------------------------------------------
_systems: dict[str, dict] = {}      # alias -> {base_url, client, user, password}
_active_system: str | None = None
_session: requests.Session | None = None
_base_url: str | None = None
_client: str | None = None


def _load_systems_from_env() -> None:
    """
    Populate ``_systems`` from environment variables.

    Expected pattern (comma-separated, pipe-delimited):
        S4_SYSTEMS = "DEV|https://dev-host|100|user|pass,QA|https://qa-host|200|user|pass"

    Falls back to single system from S4_BASE_URL / S4_CLIENT / S4_USER / S4_PASSWORD.
    """
    global _systems
    raw = os.environ.get("S4_SYSTEMS", "")
    if raw:
        for entry in raw.split(","):
            parts = entry.strip().split("|")
            if len(parts) == 5:
                alias, base_url, client, user, password = parts
                _systems[alias.strip()] = {
                    "base_url": base_url.strip().rstrip("/"),
                    "client": client.strip(),
                    "user": user.strip(),
                    "password": password.strip(),
                }
    else:
        _systems["DEFAULT"] = {
            "base_url": os.environ.get("S4_BASE_URL", "https://localhost").rstrip("/"),
            "client": os.environ.get("S4_CLIENT", "100"),
            "user": os.environ.get("S4_USER", ""),
            "password": os.environ.get("S4_PASSWORD", ""),
        }


def _get_session() -> requests.Session:
    """Return the active requests session or raise."""
    if _session is None:
        raise RuntimeError(
            "No active S/4 HANA connection. Use 'connect_system' or "
            "'switch_system' first."
        )
    return _session


def _connect(alias: str) -> str:
    """Connect to the S/4 HANA system identified by *alias*."""
    global _session, _active_system, _base_url, _client
    if alias not in _systems:
        return f"Unknown system alias '{alias}'. Available: {list(_systems.keys())}"
    cfg = _systems[alias]
    try:
        if _session is not None:
            _session.close()
        session = requests.Session()
        session.auth = (cfg["user"], cfg["password"])
        session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
            "sap-client": cfg["client"],
        })
        session.verify = False  # Set True in production with proper certs

        # Test connectivity by fetching the service catalog
        test_url = f"{cfg['base_url']}/sap/opu/odata/sap/"
        resp = session.get(test_url, timeout=15)

        _session = session
        _active_system = alias
        _base_url = cfg["base_url"]
        _client = cfg["client"]
        logger.info("Connected to %s (%s, client %s)", alias, cfg["base_url"], cfg["client"])
        return (
            f"Connected to S/4 HANA system '{alias}' at {cfg['base_url']} "
            f"(client {cfg['client']}). HTTP status: {resp.status_code}"
        )
    except Exception as exc:
        _session = None
        _active_system = None
        return f"Failed to connect to '{alias}': {exc}"


def _odata_get(service: str, entity_set: str, params: dict | None = None) -> dict:
    """Helper: perform an OData GET request and return the JSON response."""
    session = _get_session()
    url = f"{_base_url}/sap/opu/odata/sap/{service}/{entity_set}"
    query_params = {"$format": "json", "sap-client": _client}
    if params:
        query_params.update(params)
    resp = session.get(url, params=query_params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _odata_post(service: str, entity_set: str, payload: dict) -> dict:
    """Helper: perform an OData POST (create) and return the JSON response."""
    session = _get_session()
    url = f"{_base_url}/sap/opu/odata/sap/{service}/{entity_set}"

    # Fetch CSRF token first
    csrf_resp = session.get(
        f"{_base_url}/sap/opu/odata/sap/{service}/",
        headers={"X-CSRF-Token": "Fetch", "sap-client": _client},
        timeout=15,
    )
    csrf_token = csrf_resp.headers.get("X-CSRF-Token", "")
    cookies = csrf_resp.cookies

    headers = {
        "X-CSRF-Token": csrf_token,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "sap-client": _client,
    }
    resp = session.post(url, json=payload, headers=headers, cookies=cookies, timeout=30)
    resp.raise_for_status()
    return resp.json() if resp.text else {"status": resp.status_code, "message": "Created"}


def _odata_patch(service: str, entity_path: str, payload: dict) -> dict:
    """Helper: perform an OData PATCH (update) and return the response."""
    session = _get_session()
    url = f"{_base_url}/sap/opu/odata/sap/{service}/{entity_path}"

    # Fetch CSRF token
    csrf_resp = session.get(
        f"{_base_url}/sap/opu/odata/sap/{service}/",
        headers={"X-CSRF-Token": "Fetch", "sap-client": _client},
        timeout=15,
    )
    csrf_token = csrf_resp.headers.get("X-CSRF-Token", "")
    cookies = csrf_resp.cookies

    headers = {
        "X-CSRF-Token": csrf_token,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "sap-client": _client,
    }
    resp = session.patch(url, json=payload, headers=headers, cookies=cookies, timeout=30)
    resp.raise_for_status()
    return resp.json() if resp.text else {"status": resp.status_code, "message": "Updated"}


def _format_odata_results(data: dict) -> str:
    """Format OData JSON response into a readable markdown table."""
    results = data.get("d", data)
    if isinstance(results, dict) and "results" in results:
        rows = results["results"]
    elif isinstance(results, list):
        rows = results
    elif isinstance(results, dict):
        # Single entity
        lines = ["| Field | Value |", "|-------|-------|"]
        for k, v in results.items():
            if k.startswith("__"):
                continue
            lines.append(f"| {k} | {v} |")
        return "\n".join(lines)
    else:
        return str(data)

    if not rows:
        return "_No results returned._"

    # Collect column names (skip __metadata etc.)
    columns = [k for k in rows[0].keys() if not k.startswith("__")]
    if not columns:
        return str(rows)

    col_widths = [len(c) for c in columns]
    str_rows = []
    for row in rows:
        str_row = []
        for i, c in enumerate(columns):
            val = str(row.get(c, "")) if row.get(c) is not None else "NULL"
            col_widths[i] = max(col_widths[i], len(val))
            str_row.append(val)
        str_rows.append(str_row)

    header = "| " + " | ".join(c.ljust(col_widths[i]) for i, c in enumerate(columns)) + " |"
    sep = "|-" + "-|-".join("-" * col_widths[i] for i in range(len(columns))) + "-|"
    body = []
    for sr in str_rows:
        line = "| " + " | ".join(sr[i].ljust(col_widths[i]) for i in range(len(columns))) + " |"
        body.append(line)
    return "\n".join([header, sep] + body)


# ===================================================================
# TOOL DEFINITIONS
# ===================================================================

# -------------------------------------------------------------------
# 1. System / Connection Management
# -------------------------------------------------------------------

@mcp.tool()
async def list_systems() -> str:
    """List all configured SAP S/4 HANA systems available for connection."""
    if not _systems:
        return "No systems configured. Set S4_SYSTEMS or S4_BASE_URL env vars."
    lines = [f"**Configured S/4 HANA Systems** (active → `{_active_system or 'none'}`):\n"]
    for alias, cfg in _systems.items():
        marker = " ✅" if alias == _active_system else ""
        lines.append(f"- **{alias}**{marker} — `{cfg['base_url']}` (client: `{cfg['client']}`, user: `{cfg['user']}`)")
    return "\n".join(lines)


@mcp.tool()
async def connect_system(
    alias: Annotated[str, Field(description="Alias of the S/4 HANA system to connect to")]
) -> str:
    """Connect to a specific SAP S/4 HANA system by its alias."""
    return _connect(alias)


@mcp.tool()
async def switch_system(
    alias: Annotated[str, Field(description="Alias of the target S/4 HANA system to switch to")]
) -> str:
    """Disconnect from the current S/4 HANA system and connect to another one."""
    return _connect(alias)


@mcp.tool()
async def get_current_system() -> str:
    """Return details about the currently active S/4 HANA connection."""
    if _active_system is None:
        return "No system is currently connected."
    cfg = _systems[_active_system]
    return (
        f"**Active System:** `{_active_system}`\n"
        f"- Base URL: `{cfg['base_url']}`\n"
        f"- Client: `{cfg['client']}`\n"
        f"- User: `{cfg['user']}`"
    )


@mcp.tool()
async def test_connection() -> str:
    """Test the current S/4 HANA connection by pinging the OData catalog."""
    session = _get_session()
    try:
        resp = session.get(
            f"{_base_url}/sap/opu/odata/sap/",
            params={"sap-client": _client},
            timeout=15,
        )
        return (
            f"Connection test: **HTTP {resp.status_code}**\n"
            f"- URL: `{_base_url}`\n"
            f"- Response length: {len(resp.text)} bytes"
        )
    except Exception as exc:
        return f"Connection test failed: {exc}"


# -------------------------------------------------------------------
# 2. OData Service Discovery
# -------------------------------------------------------------------

@mcp.tool()
async def list_odata_services(
    filter_text: Annotated[str | None, Field(description="Optional text to filter service names")] = None,
) -> str:
    """List available OData services on the S/4 HANA system."""
    session = _get_session()
    try:
        url = f"{_base_url}/sap/opu/odata/IWFND/CATALOGSERVICE;v=2/ServiceCollection"
        params = {"$format": "json", "sap-client": _client}
        if filter_text:
            params["$filter"] = f"substringof('{filter_text}', Title)"
        resp = session.get(url, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        return _format_odata_results(data)
    except Exception as exc:
        return f"Error listing services: {exc}"


@mcp.tool()
async def get_service_metadata(
    service_name: Annotated[str, Field(description="OData service name, e.g. 'API_BUSINESS_PARTNER'")]
) -> str:
    """Fetch the $metadata (entity types, properties) for an OData service."""
    session = _get_session()
    try:
        url = f"{_base_url}/sap/opu/odata/sap/{service_name}/$metadata"
        resp = session.get(url, params={"sap-client": _client}, timeout=30)
        resp.raise_for_status()
        # Return raw XML truncated for readability
        metadata_text = resp.text
        if len(metadata_text) > 5000:
            metadata_text = metadata_text[:5000] + "\n\n... (truncated, full metadata is very large)"
        return f"**Metadata for `{service_name}`:**\n\n```xml\n{metadata_text}\n```"
    except Exception as exc:
        return f"Error fetching metadata: {exc}"


@mcp.tool()
async def get_entity_sets(
    service_name: Annotated[str, Field(description="OData service name, e.g. 'API_BUSINESS_PARTNER'")]
) -> str:
    """List all entity sets (collections) available in an OData service."""
    session = _get_session()
    try:
        url = f"{_base_url}/sap/opu/odata/sap/{service_name}/"
        resp = session.get(url, params={"$format": "json", "sap-client": _client}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        # Parse the service document
        collections = data.get("d", {}).get("EntitySets", [])
        if collections:
            lines = [f"**Entity Sets in `{service_name}`:**\n"]
            for c in collections:
                lines.append(f"- `{c}`")
            return "\n".join(lines)
        return f"No entity sets found or unexpected format for `{service_name}`."
    except Exception as exc:
        return f"Error fetching entity sets: {exc}"


# -------------------------------------------------------------------
# 3. Business Partner
# -------------------------------------------------------------------

@mcp.tool()
async def list_business_partners(
    top: Annotated[int, Field(description="Number of records to fetch (default 20, max 100)")] = 20,
    filter_expr: Annotated[str | None, Field(description="OData $filter expression, e.g. \"BusinessPartnerCategory eq '1'\"")] = None,
    search: Annotated[str | None, Field(description="Free-text search term for business partner name")] = None,
) -> str:
    """List business partners from S/4 HANA (API_BUSINESS_PARTNER)."""
    try:
        params: dict = {"$top": str(min(top, 100))}
        if filter_expr:
            params["$filter"] = filter_expr
        if search:
            params["$filter"] = (
                f"(substringof('{search}', BusinessPartnerFullName))"
                if not filter_expr
                else f"{filter_expr} and substringof('{search}', BusinessPartnerFullName)"
            )
        params["$select"] = "BusinessPartner,BusinessPartnerFullName,BusinessPartnerCategory,CreationDate"
        data = _odata_get("API_BUSINESS_PARTNER", "A_BusinessPartner", params)
        return "**Business Partners:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing business partners: {exc}"


@mcp.tool()
async def get_business_partner(
    bp_number: Annotated[str, Field(description="Business Partner number, e.g. '0000001000'")]
) -> str:
    """Get details of a specific business partner."""
    try:
        data = _odata_get(
            "API_BUSINESS_PARTNER",
            f"A_BusinessPartner('{bp_number}')",
            {"$format": "json"},
        )
        return f"**Business Partner {bp_number}:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error fetching business partner {bp_number}: {exc}"


@mcp.tool()
async def create_business_partner(
    category: Annotated[str, Field(description="Business partner category: '1' = Person, '2' = Organization")],
    full_name: Annotated[str, Field(description="Full name of the business partner")],
    additional_fields: Annotated[str | None, Field(description="Optional JSON string with extra fields, e.g. '{\"SearchTerm1\": \"ACME\"}'")] = None,
) -> str:
    """Create a new business partner in S/4 HANA."""
    try:
        import json
        payload = {
            "BusinessPartnerCategory": category,
            "BusinessPartnerFullName": full_name,
        }
        if additional_fields:
            payload.update(json.loads(additional_fields))
        result = _odata_post("API_BUSINESS_PARTNER", "A_BusinessPartner", payload)
        return f"**Business Partner Created:**\n\n" + _format_odata_results(result)
    except Exception as exc:
        return f"Error creating business partner: {exc}"


# -------------------------------------------------------------------
# 4. Sales Orders
# -------------------------------------------------------------------

@mcp.tool()
async def list_sales_orders(
    top: Annotated[int, Field(description="Number of records (default 20, max 100)")] = 20,
    filter_expr: Annotated[str | None, Field(description="OData $filter, e.g. \"SalesOrderType eq 'OR'\"")] = None,
) -> str:
    """List sales orders from S/4 HANA (API_SALES_ORDER_SRV)."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$select": "SalesOrder,SalesOrderType,SoldToParty,CreationDate,TotalNetAmount,TransactionCurrency",
        }
        if filter_expr:
            params["$filter"] = filter_expr
        data = _odata_get("API_SALES_ORDER_SRV", "A_SalesOrder", params)
        return "**Sales Orders:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing sales orders: {exc}"


@mcp.tool()
async def get_sales_order(
    sales_order: Annotated[str, Field(description="Sales order number, e.g. '0000000001'")]
) -> str:
    """Get details of a specific sales order including its items."""
    try:
        data = _odata_get(
            "API_SALES_ORDER_SRV",
            f"A_SalesOrder('{sales_order}')",
            {"$expand": "to_Item"},
        )
        return f"**Sales Order {sales_order}:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error fetching sales order {sales_order}: {exc}"


@mcp.tool()
async def create_sales_order(
    order_type: Annotated[str, Field(description="Sales order type, e.g. 'OR' for Standard Order")],
    sales_org: Annotated[str, Field(description="Sales organization, e.g. '1000'")],
    dist_channel: Annotated[str, Field(description="Distribution channel, e.g. '10'")],
    division: Annotated[str, Field(description="Division, e.g. '00'")],
    sold_to_party: Annotated[str, Field(description="Sold-to party (customer number)")],
    items_json: Annotated[str | None, Field(description="JSON array of order items, e.g. '[{\"Material\": \"MAT001\", \"RequestedQuantity\": \"10\", \"RequestedQuantityUnit\": \"EA\"}]'")] = None,
) -> str:
    """Create a new sales order in S/4 HANA."""
    try:
        import json
        payload = {
            "SalesOrderType": order_type,
            "SalesOrganization": sales_org,
            "DistributionChannel": dist_channel,
            "OrganizationDivision": division,
            "SoldToParty": sold_to_party,
        }
        if items_json:
            payload["to_Item"] = json.loads(items_json)
        result = _odata_post("API_SALES_ORDER_SRV", "A_SalesOrder", payload)
        return "**Sales Order Created:**\n\n" + _format_odata_results(result)
    except Exception as exc:
        return f"Error creating sales order: {exc}"


# -------------------------------------------------------------------
# 5. Purchase Orders
# -------------------------------------------------------------------

@mcp.tool()
async def list_purchase_orders(
    top: Annotated[int, Field(description="Number of records (default 20, max 100)")] = 20,
    filter_expr: Annotated[str | None, Field(description="OData $filter expression")] = None,
) -> str:
    """List purchase orders from S/4 HANA (API_PURCHASEORDER_PROCESS_SRV)."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$select": "PurchaseOrder,PurchaseOrderType,Supplier,CreationDate,PurchasingOrganization",
        }
        if filter_expr:
            params["$filter"] = filter_expr
        data = _odata_get("API_PURCHASEORDER_PROCESS_SRV", "A_PurchaseOrder", params)
        return "**Purchase Orders:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing purchase orders: {exc}"


@mcp.tool()
async def get_purchase_order(
    po_number: Annotated[str, Field(description="Purchase order number, e.g. '4500000001'")]
) -> str:
    """Get details of a specific purchase order including items."""
    try:
        data = _odata_get(
            "API_PURCHASEORDER_PROCESS_SRV",
            f"A_PurchaseOrder('{po_number}')",
            {"$expand": "to_PurchaseOrderItem"},
        )
        return f"**Purchase Order {po_number}:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error fetching purchase order {po_number}: {exc}"


@mcp.tool()
async def create_purchase_order(
    po_type: Annotated[str, Field(description="Purchase order type, e.g. 'NB' for Standard PO")],
    supplier: Annotated[str, Field(description="Supplier (vendor) number")],
    purch_org: Annotated[str, Field(description="Purchasing organization, e.g. '1000'")],
    purch_group: Annotated[str, Field(description="Purchasing group, e.g. '001'")],
    company_code: Annotated[str, Field(description="Company code, e.g. '1000'")],
    items_json: Annotated[str | None, Field(description="JSON array of PO items")] = None,
) -> str:
    """Create a new purchase order in S/4 HANA."""
    try:
        import json
        payload = {
            "PurchaseOrderType": po_type,
            "Supplier": supplier,
            "PurchasingOrganization": purch_org,
            "PurchasingGroup": purch_group,
            "CompanyCode": company_code,
        }
        if items_json:
            payload["to_PurchaseOrderItem"] = json.loads(items_json)
        result = _odata_post("API_PURCHASEORDER_PROCESS_SRV", "A_PurchaseOrder", payload)
        return "**Purchase Order Created:**\n\n" + _format_odata_results(result)
    except Exception as exc:
        return f"Error creating purchase order: {exc}"


# -------------------------------------------------------------------
# 6. Material / Product Master
# -------------------------------------------------------------------

@mcp.tool()
async def list_materials(
    top: Annotated[int, Field(description="Number of records (default 20, max 100)")] = 20,
    filter_expr: Annotated[str | None, Field(description="OData $filter, e.g. \"MaterialType eq 'FERT'\"")] = None,
    search: Annotated[str | None, Field(description="Search term for material description")] = None,
) -> str:
    """List materials/products from S/4 HANA (API_PRODUCT_SRV)."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$select": "Product,ProductType,ProductGroup,CreationDate",
        }
        if filter_expr:
            params["$filter"] = filter_expr
        if search:
            search_filter = f"substringof('{search}', Product)"
            params["$filter"] = (
                f"{params['$filter']} and {search_filter}" if "$filter" in params and params.get("$filter")
                else search_filter
            )
        data = _odata_get("API_PRODUCT_SRV", "A_Product", params)
        return "**Materials / Products:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing materials: {exc}"


@mcp.tool()
async def get_material(
    material_number: Annotated[str, Field(description="Material number, e.g. 'MAT-001'")]
) -> str:
    """Get details of a specific material/product."""
    try:
        data = _odata_get(
            "API_PRODUCT_SRV",
            f"A_Product('{material_number}')",
        )
        return f"**Material {material_number}:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error fetching material {material_number}: {exc}"


# -------------------------------------------------------------------
# 7. Financial — GL Accounts & Journal Entries
# -------------------------------------------------------------------

@mcp.tool()
async def list_gl_accounts(
    company_code: Annotated[str, Field(description="Company code, e.g. '1000'")],
    top: Annotated[int, Field(description="Number of records (default 20)")] = 20,
) -> str:
    """List General Ledger accounts for a company code."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$filter": f"CompanyCode eq '{company_code}'",
            "$select": "GLAccount,CompanyCode,GLAccountLongName,GLAccountType",
        }
        data = _odata_get("API_GLACCOUNTINCHARTOFACCOUNTS_SRV", "A_GLAccountInChartOfAccounts", params)
        return f"**GL Accounts (Company Code {company_code}):**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing GL accounts: {exc}"


@mcp.tool()
async def list_journal_entries(
    company_code: Annotated[str, Field(description="Company code, e.g. '1000'")],
    fiscal_year: Annotated[str, Field(description="Fiscal year, e.g. '2025'")],
    top: Annotated[int, Field(description="Number of records (default 20)")] = 20,
) -> str:
    """List journal entries for a company code and fiscal year."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$filter": f"CompanyCode eq '{company_code}' and FiscalYear eq '{fiscal_year}'",
            "$select": "AccountingDocument,CompanyCode,FiscalYear,DocumentDate,PostingDate,AmountInTransactionCurrency,TransactionCurrency",
        }
        data = _odata_get("API_JOURNALENTRYITEMBASIC_SRV", "A_JournalEntryItemBasic", params)
        return f"**Journal Entries ({company_code}, FY {fiscal_year}):**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing journal entries: {exc}"


# -------------------------------------------------------------------
# 8. Plant & Warehouse
# -------------------------------------------------------------------

@mcp.tool()
async def list_plants(
    top: Annotated[int, Field(description="Number of records (default 50)")] = 50,
) -> str:
    """List manufacturing/distribution plants."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$select": "Plant,PlantName,CompanyCode,Country",
        }
        data = _odata_get("API_PLANT_SRV", "A_Plant", params)
        return "**Plants:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing plants: {exc}"


@mcp.tool()
async def list_storage_locations(
    plant: Annotated[str, Field(description="Plant code, e.g. '1000'")],
) -> str:
    """List storage locations for a given plant."""
    try:
        params: dict = {
            "$filter": f"Plant eq '{plant}'",
        }
        data = _odata_get("API_PLANT_SRV", "A_StorageLocation", params)
        return f"**Storage Locations (Plant {plant}):**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing storage locations: {exc}"


# -------------------------------------------------------------------
# 9. Material Documents / Inventory
# -------------------------------------------------------------------

@mcp.tool()
async def list_material_documents(
    top: Annotated[int, Field(description="Number of records (default 20)")] = 20,
    filter_expr: Annotated[str | None, Field(description="OData $filter expression")] = None,
) -> str:
    """List material documents (goods receipts, goods issues, transfers)."""
    try:
        params: dict = {
            "$top": str(min(top, 100)),
            "$select": "MaterialDocument,MaterialDocumentYear,DocumentDate,PostingDate,MaterialDocumentHeaderText",
        }
        if filter_expr:
            params["$filter"] = filter_expr
        data = _odata_get("API_MATERIAL_DOCUMENT_SRV", "A_MaterialDocumentHeader", params)
        return "**Material Documents:**\n\n" + _format_odata_results(data)
    except Exception as exc:
        return f"Error listing material documents: {exc}"


# -------------------------------------------------------------------
# 10. Custom OData Query (AI-driven)
# -------------------------------------------------------------------

@mcp.tool()
async def execute_odata_query(
    service_name: Annotated[str, Field(description="OData service name, e.g. 'API_BUSINESS_PARTNER'")],
    entity_set: Annotated[str, Field(description="Entity set name, e.g. 'A_BusinessPartner' or a specific key like \"A_BusinessPartner('1000')\"")],
    select: Annotated[str | None, Field(description="Comma-separated fields for $select, e.g. 'BusinessPartner,BusinessPartnerFullName'")] = None,
    filter_expr: Annotated[str | None, Field(description="OData $filter expression")] = None,
    expand: Annotated[str | None, Field(description="$expand navigation properties, e.g. 'to_Item'")] = None,
    top: Annotated[int | None, Field(description="$top limit")] = None,
    skip: Annotated[int | None, Field(description="$skip offset")] = None,
    orderby: Annotated[str | None, Field(description="$orderby clause, e.g. 'CreationDate desc'")] = None,
) -> str:
    """
    Execute a custom OData GET query against any S/4 HANA OData service.

    Use this tool when the user asks a question that needs data from a
    specific S/4 HANA OData API. Build the appropriate service name,
    entity set, and query parameters based on the user's request.
    """
    try:
        params: dict = {}
        if select:
            params["$select"] = select
        if filter_expr:
            params["$filter"] = filter_expr
        if expand:
            params["$expand"] = expand
        if top is not None:
            params["$top"] = str(top)
        if skip is not None:
            params["$skip"] = str(skip)
        if orderby:
            params["$orderby"] = orderby
        data = _odata_get(service_name, entity_set, params)
        return (
            f"**OData Query:** `{service_name}/{entity_set}`\n\n"
            + _format_odata_results(data)
        )
    except Exception as exc:
        return f"**OData Query Error:** {exc}"


@mcp.tool()
async def execute_odata_post(
    service_name: Annotated[str, Field(description="OData service name")],
    entity_set: Annotated[str, Field(description="Entity set to POST to")],
    payload_json: Annotated[str, Field(description="JSON string payload for the POST body")],
) -> str:
    """
    Execute a custom OData POST (create) against any S/4 HANA OData service.

    Use this when the user wants to create a record in a service that
    doesn't have a dedicated tool.
    """
    try:
        import json
        payload = json.loads(payload_json)
        result = _odata_post(service_name, entity_set, payload)
        return (
            f"**OData POST:** `{service_name}/{entity_set}`\n\n"
            + _format_odata_results(result)
        )
    except Exception as exc:
        return f"**OData POST Error:** {exc}"


@mcp.tool()
async def execute_odata_update(
    service_name: Annotated[str, Field(description="OData service name")],
    entity_path: Annotated[str, Field(description="Entity path with key, e.g. \"A_BusinessPartner('1000')\"")],
    payload_json: Annotated[str, Field(description="JSON string payload for the PATCH body")],
) -> str:
    """
    Execute a custom OData PATCH (update) against any S/4 HANA OData service.

    Use this when the user wants to update a record in a service that
    doesn't have a dedicated tool.
    """
    try:
        import json
        payload = json.loads(payload_json)
        result = _odata_patch(service_name, entity_path, payload)
        return (
            f"**OData PATCH:** `{service_name}/{entity_path}`\n\n"
            + _format_odata_results(result)
        )
    except Exception as exc:
        return f"**OData PATCH Error:** {exc}"


# ===================================================================
# SSE TRANSPORT & STARLETTE APP
# ===================================================================

sse_transport = SseServerTransport("/messages/")


async def handle_sse(request: Request):
    """SSE endpoint – MCP clients connect here to receive server events."""
    async with sse_transport.connect_sse(
        request.scope, request.receive, request._send
    ) as streams:
        await mcp._mcp_server.run(
            streams[0], streams[1], mcp._mcp_server.create_initialization_options()
        )


async def handle_messages(request: Request):
    """POST endpoint – MCP clients send JSON-RPC messages here."""
    await sse_transport.handle_post_message(request.scope, request.receive, request._send)


app = Starlette(
    debug=True,
    routes=[
        Route("/sse", endpoint=handle_sse),
        Route("/messages/", endpoint=handle_messages, methods=["POST"]),
    ],
)


# ===================================================================
# MAIN ENTRY POINT
# ===================================================================

def main():
    """Load system configs and start the SSE server."""
    _load_systems_from_env()
    logger.info("Loaded %d S/4 HANA system(s): %s", len(_systems), list(_systems.keys()))
    logger.info("Starting S/4 HANA MCP Server on http://0.0.0.0:8001")
    logger.info("SSE endpoint:      http://0.0.0.0:8001/sse")
    logger.info("Messages endpoint: http://0.0.0.0:8001/messages/")
    uvicorn.run(app, host="0.0.0.0", port=8001)


if __name__ == "__main__":
    main()
