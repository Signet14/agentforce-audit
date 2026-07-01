# Salesforce AI Audit - Signal & Source Analysis

_A review of every signal the discovery tooling collects, the mechanism it is collected from today, the ideal source for that signal, and notes on the gap._

This document is intentionally plain Markdown (headings, a single wide table, and an image) so it converts cleanly to a Google Doc: open Google Docs, then File > Import (or paste the rendered HTML), and the table and diagram come across intact.

---

## 1. Purpose

The discovery tooling (`scripts/discover_one_org.py`) answers four questions about an org's Agentforce / Einstein footprint:

1. **Is it on, and what can it use?** - platform toggle and available model providers.
2. **What has been built?** - prompt templates, agents, planners, and evaluations.
3. **Is it being used safely?** - observability, trust-layer scoring, feedback, and the audit trail.
4. **Who is provisioned, and at what cost?** - license seats, consumption capacity, and per-feature user counts.

Those answers are assembled from **six different access mechanisms**, because no single Salesforce API exposes all of them. This analysis maps each signal to the mechanism currently used and to the mechanism that would be ideal if we were starting clean.

---

## 2. The six collection mechanisms

| Mechanism | How we call it | What it is best at |
|---|---|---|
| **Salesforce CLI** (`sf org display`, `sf project retrieve`) | Local shell, JWT/web session | Bootstrapping the connection and pulling metadata bundles |
| **Metadata API** (via `sf project retrieve`) | File-based retrieve of typed components | Authoritative configuration and asset definitions |
| **Tooling API** (REST `/tooling/query`) | SOQL over the Bearer token | Setup/dev objects like `SetupAuditTrail`, queryable metadata |
| **REST Query API** (`/services/data/vXX/query`) | Standard SOQL | Live records: licenses, permission sets, mirrored DLM objects |
| **Data Cloud Query API** (`/ssot/query-sql`) | SQL after a CDP token exchange | The Gen AI audit lake - gateway, trust, feedback |
| **Testing / Connect API** (`/einstein/ai-evaluations`) | REST start/poll/results | Running and reading agent test evaluations |

---

## 3. Signal-to-Source grid

Legend: **Same** = the source we use is already the right one. **Upgrade** = the current source works but a better-fit source exists.

| # | Signal | Current source | Ideal source | Gap | Notes |
|---|---|---|---|---|---|
| 1 | Agentforce platform on/off (early gate) | Metadata API - `EinsteinGpt.enableEinsteinGptPlatform` | Metadata API | Same | Drives the On/Off tile and short-circuits the whole run when off. |
| 2 | Default model availability (AWS Bedrock, Azure OpenAI, OpenAI, Vertex Gemini) | Metadata API - `EinsteinGpt.disableAIProv*` | Metadata API | Same | Stored as inverse booleans; tooling flips them to enabled/disabled. |
| 3 | AI settings (EinsteinGpt / EinsteinAI) | Metadata API - settings retrieve | Metadata API | Same | Authoritative config; feeds observability "configured" signal. |
| 4 | Metadata type retrievability (prompts, agents, planners, evaluations, external models) | Metadata API - manifest retrieve | Metadata API (`describeMetadata`) | Same | Presence/typing check; a `describe` call would avoid downloading files just to test support. |
| 5 | AI asset inventory (prompt templates, bots, planners) | Metadata API - file retrieve + XML parse | Tooling API - `GenAiPromptTemplate` and related | **Upgrade** | Querying is faster and returns activation state / fields that file XML omits. |
| 6 | Agent test definitions (Testing Center exists) | Metadata API - `AiEvaluationDefinition` count | Metadata API | Same | Confirms tests are defined. |
| 7 | Testing Center usage (are tests actually run?) | Testing API - one live run probe | Testing Center API - run **history** | **Upgrade** | Today we trigger a single run to prove the API answers; historical run/scoring data is the real usage signal. |
| 8 | Observability configured | Metadata API - `EinsteinAI` flags (`enableAIFeedbackWithDC`, `enableAgentHealthMonitoring*`, `enablePBPromptPerformanceMetrics`) | Metadata API | Same | "Configured" half of the observability signal. |
| 9 | Observability in use (live gateway activity) | Data Cloud Query API + CDP token exchange | Data Cloud Query API | Same | Right source; blocked only when the connected app lacks `cdp_query_api` scope or Data Cloud isn't provisioned. |
| 10 | AI audit trail - last 50 prompt/response entries | REST Query API - SOQL on `GenAIGatewayRequest__dlm` (3 fallback strategies) | Data Cloud Query API - SQL on the gateway DLMs | **Upgrade** | The `*_dlm` objects live in Data Cloud; SOQL works only where they're SOQL-exposed. Native Data Cloud SQL is the durable path. |
| 11 | Toxicity / content-quality scores | Data Cloud Query API - `GenAIContentQuality__dlm` | Data Cloud Query API | Same | Trust-layer output; depends on toxicity scoring being enabled. |
| 12 | Content category / violence scores | Data Cloud Query API - `GenAIContentCategory__dlm` | Data Cloud Query API | Same | Same dependency as toxicity. |
| 13 | User feedback (thumbs up/down) | Data Cloud Query API - `GenAIFeedback__dlm` | Data Cloud Query API | Same | Requires feedback capture to be enabled in the experience. |
| 14 | Setup audit trail (who changed which AI setting) | Tooling API - `SetupAuditTrail` | Tooling API | Same | Authoritative; approx 6 months retention, so export regularly for long-term history. |
| 15 | License inventory - seats total/used/idle | REST Query API - `PermissionSetLicense` | REST Query API | Same | `UsedLicenses` is the deduped provisioned-seat count. |
| 16 | Consumption entitlements (capacity caps) | REST Query API - `TenantUsageEntitlement` | REST Query API (+ Digital Wallet for trend) | Same | `AmountUsed` is not metered for every entitlement; Digital Wallet adds consumption-over-time. |
| 17 | Provisioning cross-check (active users per feature) | REST Query API - `PermissionSet.LicenseId` then `PermissionSetGroupComponent` then `COUNT_DISTINCT` on `PermissionSetAssignment` | REST Query API | Same | Name-proof: enumerates enabling permission sets by license linkage, expands groups, dedupes active assignees. |
| 18 | Org / connection context (instance URL, API version) | Salesforce CLI - `sf org display` | CLI / OAuth | Same | Used to version every subsequent API call to the org's own API version. |

---

## 4. Diagram

The diagram below condenses the grid into the seven signal groups, showing the current source and the ideal source. Solid arrows mean "already ideal"; amber dashed arrows mark the three upgrade opportunities (asset inventory, testing usage, audit trail).

![Signal to source map](assets/signal-source-map.png)

> The diagram is also available as a vector at `assets/signal-source-map.svg`. The PNG above embeds cleanly into Google Docs and Slides.

<details>
<summary>Mermaid version (renders in GitHub / Markdown viewers that support Mermaid)</summary>

```mermaid
flowchart LR
  classDef same fill:#ecfdf5,stroke:#86efac,color:#166534;
  classDef upgrade fill:#fffbeb,stroke:#fcd34d,color:#92400e;
  classDef sig fill:#eef2ff,stroke:#c7d2fe,color:#1e293b;

  S1[Platform and model config]:::sig --> C1[Metadata API]
  C1 --> I1[Metadata API]:::same

  S2[AI asset inventory]:::sig --> C2[Metadata API file retrieve]
  C2 -. upgrade .-> I2[Tooling API queryable]:::upgrade

  S3[Testing Center usage]:::sig --> C3[Metadata plus Testing probe]
  C3 -. upgrade .-> I3[Testing Center API history]:::upgrade

  S4[Observability and trust]:::sig --> C4[Data Cloud Query API]
  C4 --> I4[Data Cloud Query API]:::same

  S5[AI audit trail last 50]:::sig --> C5[REST SOQL on dlm]
  C5 -. upgrade .-> I5[Data Cloud Query API]:::upgrade

  S6[Setup audit changes]:::sig --> C6[Tooling API]
  C6 --> I6[Tooling API]:::same

  S7[Licensing and provisioning]:::sig --> C7[REST SOQL]
  C7 --> I7[REST SOQL]:::same
```

</details>

---

## 5. Takeaways

- **Most signals are already sourced ideally.** Configuration (Metadata API), setup audit (Tooling API), and licensing/provisioning (REST SOQL) all read from their authoritative system of record. No change recommended.
- **Three upgrade opportunities exist**, all about *depth* rather than correctness:
  1. **AI asset inventory** -> move from file retrieve to **Tooling API** queries for activation state and richer fields without downloading XML.
  2. **Testing Center usage** -> read **historical run/score data** instead of triggering a single probe run.
  3. **AI audit trail** -> standardize on the **Data Cloud Query API** (SQL) as the durable home of the gateway/trust lake, with REST SOQL on the mirrored DLMs as the fallback.
- **The Data Cloud signals are the highest-value and the most fragile.** Toxicity, content categories, feedback, and the audit trail all depend on (a) Data Cloud being provisioned and (b) the connected app holding the `cdp_query_api` scope. When either is missing, those rows degrade gracefully to a reported status rather than failing the run.
- **Retention matters for evidence.** `SetupAuditTrail` keeps roughly six months; the value of this tooling compounds if its exports are archived on a schedule so historical AI-governance evidence survives past the org's retention window.
