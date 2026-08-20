# Foundry Models — Pricing, Availability & Quota

A zero‑dependency (stdlib + Azure CLI) tool for looking up **Azure AI Foundry**
model **availability**, **pricing**, and **subscription quota usage** — from a
plain CLI or an interactive TUI.

Pricing is resolved entirely from the public **Azure Retail Prices API** — no
API key required.

---

## Contents

- [Requirements](#requirements)
- [Setup](#setup)
- [Quick start](#quick-start)
- [Commands](#commands)
  - [`model` — prices + quota for one model](#model--prices--quota-for-one-model)
  - [`list` — models in a region](#list--models-in-a-region)
  - [`tui` — interactive browser](#tui--interactive-browser)
- [How it works](#how-it-works)
- [Common options](#common-options)
- [Troubleshooting](#troubleshooting)

---

## Requirements

- **Python 3.10+** (uses modern type‑hint syntax; developed on 3.12).
- **Azure CLI** (`az`), logged in — the tool reads your ARM token via
  `az account get-access-token`.
- **Textual** — only for the `tui` command (`pip install -r requirements.txt`).
  The core CLI has no third‑party dependencies.

## Setup

```bash
az login                      # authenticate the Azure CLI
az account set --subscription <your-subscription-id>   # optional

# Only needed for the TUI:
pip install -r requirements.txt
```

By default the tool uses the `AZURE_SUBSCRIPTION_ID` environment variable, or
falls back to the Azure CLI's currently active subscription (`az account show`).
Override per‑invocation with `--subscription <id>`.

## Quick start

```bash
# Prices + your quota usage for a model in a region (no API key needed)
python foundry_pricing.py model --location eastus2 \
    --model OpenAI.gpt-5.4-mini.2026-03-17

# Browse interactively: pick region -> model -> deployment
python foundry_pricing.py tui
```

Example `model` output:

```
OpenAI.gpt-5.4-mini.2026-03-17  (eastus2)

GlobalStandard
  Input: $0.750
  Cached Input: $0.075
  Output: $4.500
  Quota: 4,830 / 8,000 K TPM  (60% used, 3,170 available)

DataZoneStandard
  Input: $0.825
  Cached Input: $0.083
  Output: $4.950
  Quota: 0 / 1,000 K TPM  (0% used, 1,000 available)

Price source: retail
Subscription quota tier: Tier 1  (assigned 2025-10-18, upgrade policy: OnceUpgradeIsAvailable)
Quota tier & limits: https://learn.microsoft.com/en-us/azure/foundry/openai/quotas-limits?tabs=python%2Ctier1
```

The **subscription quota tier** (Free Tier or Tier 1–6) is read from the
CognitiveServices `quotaTiers` control-plane API — it's subscription-scoped, so
it's the same across all regions and models. It's skipped with `--no-quota`, and
shown as unavailable if the preview API isn't reachable or you lack permission.

Prices are shown **per 1,000,000 tokens**. Quota units come from Azure
(`K TPM` = thousands of tokens/minute, `K enqueued tokens` for batch, `PTU`,
`RPM`, etc.).

---

## Commands

Run `python foundry_pricing.py <command> --help` for the full option list.

### `model` — prices + quota for one model

Shows every deployment SKU (GlobalStandard, DataZoneStandard, GlobalBatch, …)
with its Input / Cached Input / Output price and your current quota usage in the
selected region.

```bash
python foundry_pricing.py model --location eastus2 \
    --model OpenAI.gpt-5.4-mini.2026-03-17
```

Useful flags:

| Flag | Effect |
|------|--------|
| `--location <region>` | Region to query (default `eastus2`). |
| `--priority` | Also show Priority‑tier token prices. |
| `--no-quota` | Skip the subscription quota lookup (pricing only). |
| `--json` | Emit raw rows as JSON instead of the summary. |

Find the exact `--model` value with the `list` command below.

### `list` — models in a region

Lists every model available in a region along with its costs.

```bash
python foundry_pricing.py list --location eastus2
python foundry_pricing.py list --location eastus2 --json
```

### `tui` — interactive browser

A four‑step Textual UI: **Region → Model → Pricing → Deployment detail**. Type
to filter each list; press <kbd>Enter</kbd> to drill in, <kbd>Esc</kbd> to go
back, <kbd>q</kbd> to quit.

```bash
python foundry_pricing.py tui
```

On the pricing screen, **select a deployment (press <kbd>Enter</kbd> or click)
to drill into a detail view** showing that deployment's prices, its **quota
usage**, a **direct Azure Retail Prices API link** for that model +
deployment (a `meterId`-filtered `prices.azure.com/api` URL that returns the raw
price rows), and the **subscription quota tier** (Tier 1–6) plus a **quota tier
& limits** link to the Azure OpenAI quotas/limits documentation. Flags
`--priority` and `--no-quota` behave as in `model`.

---

## How it works

1. **Availability** — the ARM *models* API
   (`Microsoft.CognitiveServices/locations/{region}/models`) lists every model
   in a region. Each SKU exposes `costs` carrying a unit (e.g. `1M Tokens`) —
   but **not** the dollar amount.
2. **Pricing (no key)** — the public **Azure Retail Prices** API
   (`prices.azure.com/api`) is queried for `serviceName eq 'Foundry Models'`.
   Each ARM cost (model + deployment + token type) is matched to a retail row by
   decoding its `meterName`, and normalized to a **per‑1M‑token** basis.
3. **Quota** — the ARM *usages* API
   (`Microsoft.CognitiveServices/locations/{region}/usages`) reports current vs
   limit for each `publisher.deployment.model` (e.g.
   `OpenAI.GlobalStandard.gpt-5.4-mini`). Matched per deployment SKU and shown
   as `used / limit UNIT (NN% used, AVAIL available)`. Uses your ARM token — no
   extra credentials.
4. **Quota tier** — the ARM *quotaTiers* control-plane API
   (`Microsoft.CognitiveServices/quotaTiers`, preview) reports the
   subscription's assigned tier (Free Tier or Tier 1–6), which governs the
   RPM/TPM ceilings each model+deployment type can scale up to. It's
   subscription-scoped (not per region) and best-effort — unavailable tiers are
   silently omitted.

## Common options

These apply to every command:

| Option | Description |
|--------|-------------|
| `--subscription <id>` | Azure subscription (default: `$AZURE_SUBSCRIPTION_ID` or the CLI's active subscription). |

## Troubleshooting

- **`az` auth errors** — run `az login` and confirm the right subscription with
  `az account show`.
- **`Model '...' not found`** — the `--model` value must be the full ARM id
  (e.g. `OpenAI.gpt-5.4-mini.2026-03-17`). Use `list` to find it.
- **No quota shown** — quota is skipped with `--no-quota`; also, some models
  (media/audio/image/realtime) aren't token‑based and won't have TPM quota.
- **TUI won't start** — install Textual: `pip install -r requirements.txt`.
