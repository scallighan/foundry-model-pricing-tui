#!/usr/bin/env python3
"""Look up Azure AI Foundry model availability and pricing.

Prices are resolved entirely from the public Azure Retail Prices API -- no API
key is required:

1. The Azure Resource Manager *models* API
   (``Microsoft.CognitiveServices/locations/{location}/models``) lists every
   model available in a region.  Each model SKU exposes a list of ``costs``,
   and every cost carries a ``unit`` such as ``1M Tokens``.  The dollar amount
   is *not* included here.

2. The public Azure *Retail Prices* API (``prices.azure.com/api``, no auth) is
   queried for ``serviceName eq 'Foundry Models'`` in the region.  Each ARM
   cost (model + deployment SKU + token type) is matched to a retail row by
   decoding its ``meterName``.  Prices are normalised to a per-1,000,000-token
   basis for display.

Auth:
  * The ARM token is taken from the Azure CLI (``az account get-access-token``),
    so just run ``az login`` first.  The retail pricing path needs no other
    credentials.

Examples:
  # List models in eastus2
  python foundry_pricing.py list --location eastus2

  # List a model's costs together with resolved retail prices
  # Also shows per-deployment quota usage in the current subscription/region.
  python foundry_pricing.py model --location eastus2 --model OpenAI.gpt-5.4-mini.2026-03-17

  # Skip the quota lookup (pricing only)
  python foundry_pricing.py model --location eastus2 --model OpenAI.gpt-5.4-mini.2026-03-17 --no-quota

  # Interactive TUI: pick a region, then a model, then see pricing (needs `textual`)
  # Selecting a deployment row reveals that deployment's quota usage.
  python foundry_pricing.py tui
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
ARM_ENDPOINT = "https://management.azure.com"
ARM_API_VERSION = "2025-06-01"
PROVIDER_API_VERSION = "2021-04-01"
# Control-plane API that reports the subscription's assigned quota tier.
QUOTA_TIERS_API_VERSION = "2025-10-01-preview"

# Azure OpenAI quota tiers & limits documentation (not model-specific).
QUOTA_TIER_URL = (
    "https://learn.microsoft.com/en-us/azure/foundry/openai/"
    "quotas-limits?tabs=python%2Ctier1"
)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def _http_request(url: str, headers: dict[str, str], method: str = "GET", body: Any = None,
                  retries: int = 0, retry_statuses: tuple[int, ...] = (403, 429, 500, 502, 503)) -> Any:
    import random
    import time

    data = None
    headers = dict(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
    attempt = 0
    while True:
        req = urllib.request.Request(url, headers=headers, method=method, data=data)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:  # pragma: no cover - network dependent
            body_txt = exc.read().decode("utf-8", "replace")
            if attempt < retries and exc.code in retry_statuses:
                # Gentle, jittered backoff for transient throttling responses.
                time.sleep(min(1.5 * (attempt + 1), 6.0) + random.uniform(0, 0.5))
                attempt += 1
                continue
            raise SystemExit(f"HTTP {exc.code} for {method} {url}\n{body_txt}") from exc


def _http_get_json(url: str, headers: dict[str, str]) -> Any:
    return _http_request(url, headers, method="GET")


def get_arm_token() -> str:
    """Get an ARM bearer token from the Azure CLI."""
    try:
        out = subprocess.run(
            [
                "az",
                "account",
                "get-access-token",
                "--resource",
                ARM_ENDPOINT,
                "--query",
                "accessToken",
                "-o",
                "tsv",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise SystemExit("Azure CLI ('az') not found. Install it and run 'az login'.")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Failed to get ARM token via az: {exc.stderr.strip()}")
    return out.stdout.strip()


def get_default_subscription() -> str:
    """Resolve the subscription id from the environment or the Azure CLI.

    Order of precedence:
      1. ``AZURE_SUBSCRIPTION_ID`` environment variable.
      2. The Azure CLI's currently active subscription (``az account show``).

    No subscription id is hardcoded so nothing subscription-specific is
    committed to source control.
    """
    env = os.environ.get("AZURE_SUBSCRIPTION_ID")
    if env:
        return env.strip()
    try:
        out = subprocess.run(
            ["az", "account", "show", "--query", "id", "-o", "tsv"],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise SystemExit("Azure CLI ('az') not found. Install it and run 'az login'.")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(
            "No subscription id provided and none could be resolved from the "
            "Azure CLI. Pass --subscription or set AZURE_SUBSCRIPTION_ID.\n"
            f"az error: {exc.stderr.strip()}"
        )
    sub = out.stdout.strip()
    if not sub:
        raise SystemExit(
            "No active Azure subscription. Run 'az login' or pass --subscription."
        )
    return sub

def fetch_models(subscription: str, location: str, token: str) -> list[dict[str, Any]]:
    """Return all models available in a region (handles paging)."""
    url = (
        f"{ARM_ENDPOINT}/subscriptions/{subscription}/providers/"
        f"Microsoft.CognitiveServices/locations/{location}/models"
        f"?api-version={ARM_API_VERSION}"
    )
    headers = {"Authorization": f"Bearer {token}"}
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    while url:
        page = _http_get_json(url, headers)
        for m in page.get("value", []):
            key = (m.get("id", ""), m.get("kind", ""))
            if key in seen:
                continue  # ARM can return duplicate model entries
            seen.add(key)
            items.append(m)
        url = page.get("nextLink")
    return items


def _location_name_map() -> dict[str, str]:
    """Map Azure region display names ('East US 2') to ARM names ('eastus2')."""
    try:
        raw = subprocess.check_output(
            ["az", "account", "list-locations",
             "--query", "[].{name:name,display:displayName}", "-o", "json"],
            text=True, stderr=subprocess.DEVNULL,
        )
        return {item["display"]: item["name"] for item in json.loads(raw)}
    except Exception:
        return {}


def fetch_model_locations(subscription: str, token: str) -> list[tuple[str, str]]:
    """Return [(arm_region, display_name)] for regions that offer Foundry models."""
    url = (
        f"{ARM_ENDPOINT}/subscriptions/{subscription}/providers/"
        f"Microsoft.CognitiveServices?api-version={PROVIDER_API_VERSION}"
    )
    data = _http_get_json(url, {"Authorization": f"Bearer {token}"})
    displays: list[str] = []
    for rt in data.get("resourceTypes", []) or []:
        if rt.get("resourceType") == "locations/models":
            displays = rt.get("locations", []) or []
            break
    name_map = _location_name_map()
    out: list[tuple[str, str]] = []
    for disp in displays:
        if disp == "Global":
            continue
        arm = name_map.get(disp) or disp.lower().replace(" ", "")
        out.append((arm, disp))
    out.sort(key=lambda t: t[1])
    return out


# ---------------------------------------------------------------------------
# Quota / usage: how much of a model+deployment's capacity is used in the sub
# ---------------------------------------------------------------------------

_USAGES_CACHE: dict[tuple[str, str], list[dict[str, Any]]] = {}


def fetch_usages(subscription: str, location: str, token: str) -> list[dict[str, Any]]:
    """Return the CognitiveServices quota/usage entries for a region (cached).

    Each entry looks like::

        {"name": {"value": "OpenAI.GlobalStandard.gpt-5.4-mini",
                  "localizedValue": "Tokens Per Minute (thousands) - ..."},
         "currentValue": 4830, "limit": 8000, "unit": "Count"}
    """
    ck = (subscription, location)
    if ck in _USAGES_CACHE:
        return _USAGES_CACHE[ck]
    url = (
        f"{ARM_ENDPOINT}/subscriptions/{subscription}/providers/"
        f"Microsoft.CognitiveServices/locations/{location}/usages"
        f"?api-version={ARM_API_VERSION}"
    )
    data = _http_get_json(url, {"Authorization": f"Bearer {token}"})
    vals = data.get("value", []) or []
    _USAGES_CACHE[ck] = vals
    return vals


def _norm_quota(s: str) -> str:
    """Normalize a name for tolerant matching (drop case, '-', '.', spaces)."""
    return re.sub(r"[-.\s]", "", (s or "").lower())


def _quota_unit_label(metric: str | None) -> str:
    """Short capacity unit derived from a usage entry's localizedValue."""
    m = (metric or "").lower()
    if "tokens per minute" in m and "thousand" in m:
        return "K TPM"
    if "tokens per minute" in m:
        return "TPM"
    if "enqueued tokens" in m and "thousand" in m:
        return "K enqueued tokens"
    if "enqueued tokens" in m:
        return "enqueued tokens"
    if "throughput unit" in m:
        return "PTU"
    if "requests per minute" in m:
        return "RPM"
    return "count"


def _quota_row(u: dict[str, Any]) -> dict[str, Any]:
    name = u.get("name") or {}
    cur = u.get("currentValue") or 0
    lim = u.get("limit") or 0
    metric = name.get("localizedValue")
    return {
        "name": name.get("value"),
        "metric": metric,
        "unit_label": _quota_unit_label(metric),
        "current": cur,
        "limit": lim,
        "available": (lim - cur) if lim else None,
    }


def match_quota(usages: list[dict[str, Any]], model_format: str | None,
                model_name: str | None, sku_name: str | None) -> dict[str, Any] | None:
    """Find the quota entry for a model+deployment as ``{format}.{sku}.{model}``.

    Deployment (SKU) names contain no dots, so a usage name splits as
    ``publisher.sku.model`` where the model may itself contain dots.  We try an
    exact case-insensitive match first, then a normalized match that tolerates
    ``-``/``.`` differences (e.g. quota ``gpt4.1`` vs model ``gpt-4.1``).
    """
    if not (model_format and model_name and sku_name):
        return None
    exact = f"{model_format}.{sku_name}.{model_name}".lower()
    want = (_norm_quota(model_format), _norm_quota(sku_name), _norm_quota(model_name))
    fallback: dict[str, Any] | None = None
    for u in usages:
        name = (u.get("name") or {}).get("value") or ""
        if name.lower() == exact:
            return _quota_row(u)
        parts = name.split(".")
        if len(parts) < 3:
            continue
        pub, sku, mdl = parts[0], parts[1], ".".join(parts[2:])
        if (_norm_quota(pub), _norm_quota(sku), _norm_quota(mdl)) == want:
            fallback = u
    return _quota_row(fallback) if fallback else None


def attach_quota(rows: list[dict[str, Any]], subscription: str, location: str,
                 token: str) -> None:
    """Attach ``row['quota']`` for each cost row from the region's usage data.

    Failures are non-fatal: on any error the rows simply carry no quota.
    """
    try:
        usages = fetch_usages(subscription, location, token)
    except Exception as exc:  # quota is a best-effort enhancement
        for row in rows:
            row["quota_error"] = str(exc).splitlines()[0]
        return
    cache: dict[tuple[str | None, str | None, str | None], dict[str, Any] | None] = {}
    for row in rows:
        key = (row.get("format"), row.get("model"), row.get("sku"))
        if key not in cache:
            cache[key] = match_quota(usages, *key)
        if cache[key] is not None:
            row["quota"] = cache[key]


def _fmt_quota(q: dict[str, Any]) -> str:
    """One-line 'used / limit UNIT  (NN% used, AVAIL available)' string."""
    unit = q["unit_label"]
    cur, lim, avail = q["current"], q["limit"], q["available"]
    if not lim:
        return f"{cur:,} / 0 {unit}  (no quota allocated)"
    pct = cur / lim * 100
    return (f"{cur:,} / {lim:,} {unit}  "
            f"({pct:.0f}% used, {avail:,} available)")


def fetch_quota_tier(subscription: str, token: str) -> dict[str, Any] | None:
    """Return the subscription's assigned quota-tier properties, or ``None``.

    Uses the CognitiveServices control-plane ``quotaTiers`` API, which is
    scoped per subscription (not per region). The returned dict looks like::

        {"currentTierName": "Tier 1",
         "assignmentDate": "2025-10-18T05:09:05Z",
         "tierUpgradePolicy": "OnceUpgradeIsAvailable"}

    Failures (missing preview API, insufficient permissions, etc.) are
    non-fatal and simply yield ``None``.
    """
    url = (
        f"{ARM_ENDPOINT}/subscriptions/{subscription}/providers/"
        f"Microsoft.CognitiveServices/quotaTiers"
        f"?api-version={QUOTA_TIERS_API_VERSION}"
    )
    try:
        data = _http_get_json(url, {"Authorization": f"Bearer {token}"})
    except (Exception, SystemExit):  # tier is a best-effort enhancement
        return None
    for item in data.get("value", []) or []:
        props = item.get("properties") or {}
        if props.get("currentTierName"):
            return props
    return None


def _fmt_quota_tier(props: dict[str, Any]) -> str:
    """One-line 'Tier N  (assigned YYYY-MM-DD, upgrade policy: ...)' string."""
    name = props.get("currentTierName") or "Unknown"
    extra: list[str] = []
    date = props.get("assignmentDate")
    if date:
        extra.append(f"assigned {str(date)[:10]}")
    policy = props.get("tierUpgradePolicy")
    if policy:
        extra.append(f"upgrade policy: {policy}")
    return name + (f"  ({', '.join(extra)})" if extra else "")


def iter_costs(model_entry: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """Yield flattened cost rows for a single model list entry."""
    model = model_entry.get("model", {})
    for sku in model.get("skus", []) or []:
        for cost in sku.get("costs", []) or []:
            yield {
                "model_name": model_entry.get("name"),
                "kind": model_entry.get("kind"),
                "format": model.get("format"),
                "model": model.get("name"),
                "version": model.get("version"),
                "lifecycle": model.get("lifecycleStatus"),
                "sku": sku.get("name"),
                "cost_name": cost.get("name"),
                "unit": cost.get("unit"),
                "meter_id": cost.get("meterId") or None,
                "offering_id": cost.get("offeringId"),
            }


# ---------------------------------------------------------------------------
# Azure Retail Prices: match a model's costs by name (NO API key required)
# ---------------------------------------------------------------------------
# Region-code vocabulary seen in retail meterNames (all the ways Azure spells
# "Global" / "Data Zone" / "Regional").
_RETAIL_REGION = {
    "gl": "Global", "glbl": "Global", "glb": "Global", "global": "Global",
    "dz": "DataZone", "dzone": "DataZone", "datazone": "DataZone", "dzn": "DataZone",
    "regnl": "Regional", "rgnl": "Regional", "regional": "Regional", "regn": "Regional",
}
# Tokens that describe the meter (not the model identity); stripped to form a
# model "signature" for matching against the ARM model name.
_RETAIL_QUALIFIERS = ({
    "gpt", "az", "1m", "tokens", "token", "batch", "pp", "cd", "cached", "cchd",
    "ccchd", "inp", "input", "inpt", "opt", "outp", "out", "output", "in", "ft",
    "instruct",
} | set(_RETAIL_REGION))

_RETAIL_CACHE: dict[str, list[dict[str, Any]]] = {}
_RETAIL_INDEX_CACHE: dict[str, dict[tuple[str, ...], list[dict[str, Any]]]] = {}


def fetch_retail_foundry(region: str) -> list[dict[str, Any]]:
    """Fetch (and cache) all 'Foundry Models' retail price rows for a region."""
    if region in _RETAIL_CACHE:
        return _RETAIL_CACHE[region]
    filter_expr = f"serviceName eq 'Foundry Models' and armRegionName eq '{region}'"
    url = ("https://prices.azure.com/api/retail/prices"
           f"?$filter={urllib.parse.quote(filter_expr)}")
    items: list[dict[str, Any]] = []
    while url:
        page = _http_get_json(url, {"Accept": "application/json"})
        items.extend(page.get("Items", []))
        url = page.get("NextPageLink")
    _RETAIL_CACHE[region] = items
    return items


def _retail_tokens(meter_name: str) -> list[str]:
    s = meter_name.lower()
    s = re.sub(r"\s*1m tokens$", "", s)
    s = re.sub(r"\s*tokens$", "", s)
    return [t for t in re.split(r"[ \-]+", s) if t]


def _retail_core(meter_name: str) -> tuple[str, ...]:
    """Model-identity signature of a retail meter (qualifiers removed)."""
    return tuple(t for t in _retail_tokens(meter_name) if t not in _RETAIL_QUALIFIERS)


def _classify_retail_meter(meter_name: str) -> tuple[str | None, bool, bool, str | None]:
    """Return (region_kind, is_batch, is_priority, token_category) for a meter."""
    tk = _retail_tokens(meter_name)
    region = None
    for t in reversed(tk):
        if t in _RETAIL_REGION:
            region = _RETAIL_REGION[t]
            break
    is_batch = "batch" in tk
    is_priority = "pp" in tk
    cached = any(t in ("cd", "cached", "cchd", "ccchd") for t in tk)
    if any(t in ("opt", "outp", "out", "output") for t in tk):
        category = "Output"
    elif cached:
        category = "Cached Input"
    elif any(t in ("inp", "input", "inpt") for t in tk):
        category = "Input"
    else:
        category = None
    return region, is_batch, is_priority, category


def build_retail_index(region: str) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    """Index a region's retail rows by their model-identity signature."""
    if region in _RETAIL_INDEX_CACHE:
        return _RETAIL_INDEX_CACHE[region]
    index: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for it in fetch_retail_foundry(region):
        index.setdefault(_retail_core(it.get("meterName", "")), []).append(it)
    _RETAIL_INDEX_CACHE[region] = index
    return index


def _arm_model_signature(model_entry: dict[str, Any]) -> tuple[tuple[str, ...], str]:
    """(identity tokens, MMDD version-date) used to match retail meters."""
    model = model_entry.get("model", {})
    name = (model.get("name") or "").lower()
    name = re.sub(r"[ \-]+", " ", name)  # keep dots (e.g. '5.4')
    base = tuple(t for t in name.split() if t and t not in _RETAIL_QUALIFIERS)
    date = ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", model.get("version") or "")
    if m:
        date = m.group(2) + m.group(3)
    return base, date


def _deployment_kind(sku_name: str) -> tuple[str | None, bool, bool]:
    """Return (region_kind, is_batch, is_provisioned) for an ARM SKU name."""
    s = sku_name or ""
    provisioned = "Provisioned" in s
    is_batch = "Batch" in s
    if "Global" in s:
        region_kind = "Global"
    elif "DataZone" in s:
        region_kind = "DataZone"
    elif "Standard" in s:
        region_kind = "Regional"
    else:
        region_kind = None
    return region_kind, is_batch, provisioned


def match_retail_price(model_entry: dict[str, Any], sku_name: str, cost_name: str,
                       index: dict[tuple[str, ...], list[dict[str, Any]]]) -> dict[str, Any] | None:
    """Match one ARM cost (model + SKU + meter) to a retail row, key-free.

    Returns a retail-price dict (with ``retail_price``, ``unit_of_measure``,
    ``currency``, ``meter_name`` etc.) or None if no confident match exists.
    """
    region_kind, is_batch, provisioned = _deployment_kind(sku_name)
    if provisioned or region_kind is None:
        return None
    category, is_priority = classify_meter(cost_name)
    if category is None:
        return None
    base, date = _arm_model_signature(model_entry)
    candidates = list(index.get(base, []))
    if date:
        candidates += index.get(base + (date,), [])
    for it in candidates:
        r_region, r_batch, r_priority, r_cat = _classify_retail_meter(it.get("meterName", ""))
        if (r_region == region_kind and r_batch == is_batch
                and r_priority == is_priority and r_cat == category):
            return {
                "retail_price": it.get("retailPrice"),
                "unit_of_measure": it.get("unitOfMeasure"),
                "currency": it.get("currencyCode"),
                "meter_name": it.get("meterName"),
                "sku_name": it.get("skuName"),
                "product_name": it.get("productName"),
                "arm_region": it.get("armRegionName"),
                "meter_id": it.get("meterId"),
                "effective_start_date": it.get("effectiveStartDate"),
            }
    return None


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------
# Cost meter names (from the ARM models API) mapped to friendly token categories.
METER_CATEGORY = {
    "NoCachedContextToken": "Input",
    "CachedContextToken": "Cached Input",
    "GeneratedToken": "Output",
}
CATEGORY_ORDER = ["Input", "Cached Input", "Output"]


def classify_meter(cost_name: str | None) -> tuple[str | None, bool]:
    """Map a cost meter name to (friendly category, is_priority).

    e.g. 'NoCachedContextToken' -> ('Input', False),
         'GeneratedToken.Priority' -> ('Output', True).
    Returns (None, ...) for non-token meters such as 'Hosting'.
    """
    if not cost_name:
        return None, False
    priority = cost_name.endswith(".Priority")
    base = cost_name[: -len(".Priority")] if priority else cost_name
    return METER_CATEGORY.get(base), priority


def _units_per_measure(uom: str | None) -> float:
    """Number of tokens in a retail unitOfMeasure, e.g. '1K'->1000, '1M'->1e6."""
    if not uom:
        return 1.0
    m = re.match(r"\s*([\d.]+)\s*([KMB]?)", uom.upper())
    if not m:
        return 1.0
    mult = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]
    return float(m.group(1)) * mult


def _normalize_per_1m(price: float | None, uom: str | None) -> float | None:
    """Normalise a retail price to a per-1,000,000-token basis."""
    if price is None:
        return None
    units = _units_per_measure(uom)
    return price * 1_000_000.0 / units if units else price


def fmt_price(price: float | None) -> str:
    """Format a per-1M price as USD, keeping precision for tiny values."""
    if price is None:
        return "n/a"
    s = f"${price:,.3f}"
    if price != 0 and s in ("$0.000", "-$0.000"):
        s = f"${price:,.5f}"
    return s


def _row_price(row: dict[str, Any], region: str | None = None) -> float | None:
    """Pull the resolved retail price for a cost row, normalised to per-1M tokens."""
    retail = row.get("retail") or {}
    if retail.get("retail_price") is not None:
        return _normalize_per_1m(retail.get("retail_price"), retail.get("unit_of_measure"))
    return None


def retail_price_url(meter_ids: Iterable[str], region: str | None = None) -> str | None:
    """Build a direct Azure Retail Prices API URL for a set of meter ids.

    The returned URL, when opened, returns the raw retail price rows the tool
    used to resolve those meters. Returns None if there are no meter ids.
    """
    ids = [m for m in dict.fromkeys(meter_ids) if m]
    if not ids:
        return None
    clause = "(" + " or ".join(f"meterId eq '{m}'" for m in ids) + ")"
    if region:
        clause = f"armRegionName eq '{region}' and {clause}"
    return ("https://prices.azure.com/api/retail/prices"
            f"?$filter={urllib.parse.quote(clause)}")


def build_price_links(rows: list[dict[str, Any]], region: str | None = None) -> dict[str, str]:
    """Map each deployment SKU to a direct Retail Prices API URL.

    Groups every matched retail meter for a deployment SKU into a single
    ``meterId``-filtered link, so opening it returns that model+deployment's
    token prices. SKUs with no retail match are omitted.
    """
    by_sku: dict[str, list[str]] = {}
    for r in rows:
        mid = (r.get("retail") or {}).get("meter_id")
        if mid:
            by_sku.setdefault(r.get("sku") or "(unknown)", []).append(mid)
    links: dict[str, str] = {}
    for sku, mids in by_sku.items():
        url = retail_price_url(mids, region)
        if url:
            links[sku] = url
    return links


def cmd_list(args: argparse.Namespace) -> None:
    token = get_arm_token()
    models = fetch_models(args.subscription, args.location, token)
    rows = [row for m in models for row in iter_costs(m)]
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print(f"{len(models)} models, {len(rows)} cost entries in {args.location}\n")
    print(f"{'MODEL':<40} {'SKU':<20} {'COST':<28} {'UNIT':<12} OFFERING_ID")
    for r in rows:
        print(
            f"{(r['model_name'] or ''):<40} {(r['sku'] or ''):<20} "
            f"{(r['cost_name'] or ''):<28} {(r['unit'] or ''):<12} {r['offering_id']}"
        )


def cmd_model(args: argparse.Namespace) -> None:
    token = get_arm_token()
    models = fetch_models(args.subscription, args.location, token)
    match = [m for m in models if m.get("name") == args.model]
    if not match:
        raise SystemExit(f"Model '{args.model}' not found in {args.location}")
    region = args.location
    rows = attach_model_prices(match, region)
    # Quota is region-specific; only meaningful for a single location.
    tier = None
    if not getattr(args, "no_quota", False):
        attach_quota(rows, args.subscription, args.location, token)
        tier = fetch_quota_tier(args.subscription, token)
    if args.json:
        out: Any = rows
        if tier is not None:
            out = {"quota_tier": tier, "rows": rows}
        print(json.dumps(out, indent=2))
        return
    _print_model_summary(rows, region, args.priority, tier)


def build_price_summary(rows: list[dict[str, Any]], region: str | None,
                        show_priority: bool) -> list[tuple[str, list[tuple[str, float]]]]:
    """Group resolved cost rows into [(sku, [(label, price), ...]), ...].

    Labels are ordered Input, Cached Input, Output (then their Priority variants).
    """
    skus: dict[str, dict[str, float]] = {}
    order: list[str] = []
    for r in rows:
        category, is_priority = classify_meter(r.get("cost_name"))
        if category is None or (is_priority and not show_priority):
            continue
        price = _row_price(r, region)
        if price is None:
            continue
        sku = r.get("sku") or "(unknown)"
        label = f"{category} (Priority)" if is_priority else category
        if sku not in skus:
            skus[sku] = {}
            order.append(sku)
        skus[sku][label] = price

    def _labels(prices: dict[str, float]) -> list[str]:
        ordered: list[str] = []
        for c in CATEGORY_ORDER:
            if c in prices:
                ordered.append(c)
        for c in CATEGORY_ORDER:
            p = f"{c} (Priority)"
            if p in prices:
                ordered.append(p)
        for k in prices:
            if k not in ordered:
                ordered.append(k)
        return ordered

    return [(sku, [(lbl, skus[sku][lbl]) for lbl in _labels(skus[sku])]) for sku in order]


def _print_model_summary(rows: list[dict[str, Any]], region: str | None,
                         show_priority: bool,
                         tier: dict[str, Any] | None = None) -> None:
    """Print a per-SKU Input / Cached Input / Output price block."""
    scope = region or "all regions"
    header = f"{rows[0]['model_name']}  ({scope})" if rows else "(no costs)"
    print(header)
    summary = build_price_summary(rows, region, show_priority)
    if not summary:
        print("  No token prices found.")
    quota_by_sku = {r.get("sku"): r["quota"] for r in rows if r.get("quota")}
    for sku, prices in summary:
        print(f"\n{sku}")
        for label, price in prices:
            print(f"  {label}: {fmt_price(price)}")
        q = quota_by_sku.get(sku)
        if q:
            print(f"  Quota: {_fmt_quota(q)}")
    sources = {r.get("price_source") for r in rows if r.get("price_source")}
    if sources:
        print(f"\nPrice source: {', '.join(sorted(sources))}")
    if tier:
        print(f"Subscription quota tier: {_fmt_quota_tier(tier)}")
    if quota_by_sku or tier:
        print(f"Quota tier & limits: {QUOTA_TIER_URL}")
    # Note token deployments we couldn't price (no retail match).
    unpriced = sorted({
        r.get("sku") for r in rows
        if classify_meter(r.get("cost_name"))[0] is not None
        and not r.get("price_source")
    })
    if unpriced:
        print(f"Unpriced deployments (no retail match): {', '.join(unpriced)}")


def attach_model_prices(model_entries: list[dict[str, Any]],
                        region: str | None) -> list[dict[str, Any]]:
    """Attach key-free retail prices to a model's cost rows.

    For each cost row we do a retail match against the public Azure Retail
    Prices API (only possible when a single ``region`` is given).
    """
    index = build_retail_index(region) if region else None
    rows: list[dict[str, Any]] = []
    for m in model_entries:
        for row in iter_costs(m):
            row["price_source"] = None
            if index is not None:
                match = match_retail_price(m, row["sku"], row["cost_name"], index)
                if match is not None:
                    row["retail"] = match
                    row["price_source"] = "retail"
            rows.append(row)
    return rows


def resolve_model_pricing(subscription: str, location: str, model_name: str,
                          token: str | None = None,
                          with_quota: bool = False) -> list[dict[str, Any]]:
    """Fetch a model's cost rows and attach key-free retail prices.

    Prices are matched against the public Azure Retail Prices API for
    ``location``.  When ``with_quota`` is set, per-deployment quota usage for
    ``location`` is attached to each row.
    """
    token = token or get_arm_token()
    models = fetch_models(subscription, location, token)
    match = [m for m in models if m.get("name") == model_name]
    rows = attach_model_prices(match, location)
    if with_quota:
        attach_quota(rows, subscription, location, token)
    return rows


def cmd_tui(args: argparse.Namespace) -> None:
    try:
        from foundry_tui import run_tui
    except ImportError as exc:
        raise SystemExit(
            "The TUI requires Textual. Install it with:  pip install textual\n"
            f"(import error: {exc})"
        )
    run_tui(args)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--subscription",
        default=None,
        help="Azure subscription id (defaults to $AZURE_SUBSCRIPTION_ID or the "
             "Azure CLI's active subscription)",
    )

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                parents=[common])
    sub = p.add_subparsers(dest="command", required=True)

    lp = sub.add_parser("list", parents=[common], help="List models and their costs in a region")
    lp.add_argument("--location", default="eastus2")
    lp.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    lp.set_defaults(func=cmd_list)

    mp = sub.add_parser("model", parents=[common], help="Show one model's costs with resolved retail prices")
    mp.add_argument("--location", default="eastus2")
    mp.add_argument("--model", required=True, help="Model name, e.g. OpenAI.gpt-5.4-mini.2026-03-17")
    mp.add_argument("--priority", action="store_true",
                    help="Also show Priority-tier token prices")
    mp.add_argument("--no-quota", action="store_true",
                    help="Skip looking up subscription quota usage for each deployment")
    mp.add_argument("--json", action="store_true", help="Emit raw JSON instead of the summary")
    mp.set_defaults(func=cmd_model)

    tp = sub.add_parser("tui", parents=[common],
                        help="Interactive TUI: pick a region, then a model, then see pricing")
    tp.add_argument("--priority", action="store_true",
                    help="Also show Priority-tier token prices")
    tp.add_argument("--no-quota", action="store_true",
                    help="Skip looking up subscription quota usage for each deployment")
    tp.set_defaults(func=cmd_tui)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if not getattr(args, "subscription", None):
        args.subscription = get_default_subscription()
    args.func(args)


if __name__ == "__main__":
    main()
