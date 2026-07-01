# Salesforce AI Inventory

This project implements the one-org discovery workflow for Salesforce generative AI usage and controls.

## What it does

- retrieves prompt, agent, settings, and testing metadata
- parses selected models from `GenAiPromptTemplate.primaryModel`
- checks org-level AI settings such as `EinsteinGptSettings`
- queries `SetupAuditTrail` through Tooling API
- attempts a core-org AI audit trail query and exports the latest 50 entries when available
- attempts Data Cloud SQL queries for audit, feedback, request tags, and toxicity evidence
- probes the Testing API if `AiEvaluationDefinition` metadata exists
- reports whether observability, Testing Center, and AI audit trail signals look configured and in use
- inventories Einstein/Agentforce permission set licenses (total vs used vs idle seats), consumption entitlements, and cross-checks provisioned-via-permission-set users against licenses used for Agentforce and Prompt Builder
- summarizes cloud & platform licenses: base `UserLicense` seats (purchased vs used), cloud-relevant permission set licenses (Service Cloud, Sales Console, Platform, Communities), and classic feature-license usage (e.g. Service Cloud User active-user count)
- reports usage-based / Digital Wallet entitlements (Data Cloud & Flex credits) from `TenantUsageEntitlement`, plus near-real-time consumption from the `TenantEnrichedUsageEvent` Data Cloud DLO when it is available
- writes Markdown, HTML, JSON, and an Excel (`.xlsx`) workbook, and opens the HTML report automatically at the end of the run. The `.xlsx` is produced with the Python standard library only (no `openpyxl`/`xlsxwriter` needed), with a tab per section (Summary, Feature Signals, Agentforce/Einstein/Cloud licenses, Usage & Wallet, AI Audit Trail).

## Documentation

- [`Signal Source Analysis.md`](Signal%20Source%20Analysis.md): a review of every signal collected, its current source, the ideal source, and the gaps — with a summary diagram. Open `Signal Source Analysis.html` for the styled, self-contained version (Google-Doc friendly).

![Signal to source map](assets/signal-source-map.png)

Regenerate the diagram PNG (after editing `assets/signal-source-map.svg`) with:

```bash
.venv-png/bin/python scripts/render_diagram_png.py
```

## Project layout

- `manifests/`: metadata retrieval manifests
- `queries/tooling/`: SOQL for Tooling API
- `queries/data-cloud/`: Data Cloud SQL queries
- `scripts/discover_one_org.py`: end-to-end runner
- `scripts/render_diagram_png.py`: rasterizes the signal-source diagram to PNG
- `Signal Source Analysis.md` / `.html`: signal-to-source analysis and diagram
- `artifacts/`: generated outputs, reports, and raw API responses

## Quick start

Fastest copy-paste option when you already know the org alias:

```bash
python3 scripts/discover_one_org.py your-org-alias
```

If your Salesforce CLI default org is already set, this is enough:

```bash
python3 scripts/discover_one_org.py
```

## Run it

```bash
python3 scripts/discover_one_org.py agentforce
```

Optional Data Cloud dataspace:

```bash
python3 scripts/discover_one_org.py agentforce --dataspace default
```

The old flag form still works:

```bash
python3 scripts/discover_one_org.py --target-org agentforce
```

The script prints the paths to the generated Markdown, HTML, and Excel (`.xlsx`) summaries. Raw command and API outputs are written under `artifacts/<timestamp>/`.

## Run across multiple orgs

`scripts/discover_orgs.py` is a thin loop that runs the single-org audit once per org. It does not change the single-org logic.

Audit specific orgs:

```bash
python3 scripts/discover_orgs.py prod uat agentforce
```

Audit every connected org the Salesforce CLI knows about:

```bash
python3 scripts/discover_orgs.py
```

Before processing, a splash screen describes the run plan (which orgs, and the parameters in effect) and asks you to confirm. Enter `y`/`yes` to continue, or `n`/`no` (or just press Enter) to abort without processing anything.

Parameters:

- `--limit N`: process at most `N` orgs this run (applied after the org list is resolved).
- `--open`: open each org's HTML report as it finishes (default: suppressed, so a fleet run does not spawn many browser tabs).
- `--dataspace`: optional Data Cloud dataspace passed through to every org run.
- `-y` / `--yes`: skip the confirmation splash screen and proceed immediately (useful for non-interactive/scheduled runs).

```bash
# Audit only the first 3 connected orgs, after confirming at the splash screen
python3 scripts/discover_orgs.py --limit 3
```

A summary table of each org's status and report path is printed at the end.

## Notes

- The runner uses the local Salesforce CLI session for core org access.
- Data Cloud queries require Data Cloud provisioning plus token exchange support for the authenticated org.
- Agentforce model-option discovery is still best-effort because Salesforce does not clearly document the exact metadata field for the Setup-selected model option.
