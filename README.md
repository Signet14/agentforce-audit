# Salesforce AI Inventory

This project implements the one-org discovery workflow for Salesforce generative AI usage and controls.

## What it does

- retrieves prompt, agent, settings, and testing metadata
- parses selected models from `GenAiPromptTemplate.primaryModel`
- checks org-level AI settings such as `EinsteinGptSettings`
- queries `SetupAuditTrail` through Tooling API
- attempts Data Cloud SQL queries for audit, feedback, request tags, and toxicity evidence
- probes the Testing API if `AiEvaluationDefinition` metadata exists

## Project layout

- `manifests/`: metadata retrieval manifests
- `queries/tooling/`: SOQL for Tooling API
- `queries/data-cloud/`: Data Cloud SQL queries
- `scripts/discover_one_org.py`: end-to-end runner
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

The script prints the path to the generated markdown summary. Raw command and API outputs are written under `artifacts/<timestamp>/`.

## Notes

- The runner uses the local Salesforce CLI session for core org access.
- Data Cloud queries require Data Cloud provisioning plus token exchange support for the authenticated org.
- Agentforce model-option discovery is still best-effort because Salesforce does not clearly document the exact metadata field for the Setup-selected model option.
