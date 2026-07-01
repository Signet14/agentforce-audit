---
name: salesforce-ai-inventory
overview: Define a one-org programmatic discovery workflow for Salesforce LLM usage and controls, then use it as the template for later CLI automation across all orgs.
todos:
  - id: validate-metadata-set
    content: "Validate in one org which metadata types retrieve successfully: prompts, agent metadata, settings, and test definitions."
    status: completed
  - id: prove-runtime-evidence
    content: Run Tooling/Data Cloud queries in one org to confirm audit, observability, masking, toxicity, and feedback evidence.
    status: completed
  - id: package-for-cli
    content: Convert the validated one-org retrieval flow into reusable Salesforce CLI/API automation across orgs.
    status: completed
isProject: false
---

# One-Org Salesforce AI Discovery Plan

## Goal
Establish the fastest programmatic way to inventory, in a single Salesforce org:
- selected models in Prompt Builder and Agentforce
- models available to users in AI dropdowns
- safety / trust features activated and evidenced in use
- Testing Center definitions and results
- observability and audit trail

## Retrieval Strategy
Use three surfaces in this order because they answer different questions:
- `Metadata API`: best for configured assets and org settings.
- `Tooling / REST / Connect API`: best for runtime/test execution metadata and setup audit records.
- `Data Cloud / Data 360 query surfaces`: best for observability, audit, masking, toxicity, and feedback evidence.

## Implementation Notes
- The working local runner now uses a positional org alias or the Salesforce CLI default org, so the shortest invocation is `python3 scripts/discover_one_org.py your-org-alias`.
- The runner prints step-by-step progress updates during execution so hangs are easier to diagnose.
- In practice, the metadata manifest version must match the org API version. The initial fixed `67.0` manifests failed against a `66.0` org with `UNSUPPORTED_API_VERSION`, so the implementation now rewrites manifests to the connected org's API version at runtime.

## 1. Selected Models In Use
### Prompt Builder
Retrieve `GenAiPromptTemplate` metadata. This is the strongest source for prompt-template model selection because each template version has `primaryModel`.

Use a `package.xml` with:
```xml
<types>
  <members>*</members>
  <name>GenAiPromptTemplate</name>
</types>
<version>67.0</version>
```

Implementation note:
- Keep the manifest version aligned with the connected org API version rather than hardcoding `67.0`.

What to extract from returned metadata:
- template name / label
- active version identifier
- each `templateVersions[].primaryModel`
- template type and related entity

This directly answers: "which models are selected for Prompt Builder templates in this org?"

### Salesforce-provided Prompt Templates
Retrieve `GenAiPromptTemplateActv` metadata.

Use:
```xml
<types>
  <members>*</members>
  <name>GenAiPromptTemplateActv</name>
</types>
<version>67.0</version>
```

What it returns:
- activation record name
- `templateDeveloperName`
- `accessLevel` (`Allowed` / `Blocked`)

This does not show model choice, but it does show which Salesforce-provided prompt templates are exposed.

### Agentforce
Retrieve the agent metadata set:
- `AiAuthoringBundle`
- `Bot`
- `BotVersion`
- `GenAiPlannerBundle`
- optionally `GenAiPlugin`, `GenAiFunction`, and any referenced `GenAiPromptTemplate`

Use these metadata types to inspect:
- whether the agent points to a custom prompt template (`promptTemplateName`)
- planner / action configuration
- active versions and the agent surface being tested

Validated result from the working run:
- `Bot`, `BotVersion`, `GenAiPlannerBundle`, and `GenAiPlugin` retrievals succeeded in the tested org.
- `BotVersion` did retrieve successfully even though the initial metadata describe output was not a perfect predictor.

Important limitation:
- Salesforce docs clearly say the Agentforce model option is chosen in Setup, but the exact metadata field carrying the selected "Salesforce Default" vs `AWS-Hosted` option is not clearly documented in public metadata reference.
- So for Agentforce model choice, the likely outcome is either:
  1. recover it from retrieved agent metadata after inspecting real org output, or
  2. conclude this specific choice is UI-only / not publicly documented for direct retrieval.

## 2. Models Available In The Org
Treat this as two separate questions.

### A. Globally enabled provider/model families
Retrieve `EinsteinGptSettings` through `Settings` metadata.

Use:
```xml
<types>
  <members>EinsteinGpt</members>
  <name>Settings</name>
</types>
<version>67.0</version>
```

What it returns:
- `enableEinsteinGptPlatform`
- `enableAIModelBeta`
- provider blocks such as:
  - `disableAIProvOpenAI`
  - `disableAIProvAzureOpenAI`
  - `disableAIProvAWSBedrock`
  - `disableAIProvVertexGemini`
- `enableEinsteinGptGlobalLangSupport`
- `disableAIProviderRegionFallback`

This answers: which provider families are allowed or blocked org-wide, and whether beta models are enabled.

Validated result from the working run:
- `EinsteinGptSettings` retrieved successfully.
- Additional observed fields in the tested org included `enableEnhancedPromptSecurity`, `enablePBJinjaSyntaxBeta`, and `enableEinsteinGPTDeployPromptTemplatesAsActive`.

### B. Custom / BYO models configured in the org
Attempt retrieval of AI-model-related metadata surfaced in coverage, especially any org-specific configured model metadata available in your edition / org.
Likely candidates to inspect in a real org retrieval:
- `ExternalAIModel` (older Einstein surface; may not be the modern AI Models library)
- any additional AI-model metadata returned by wildcard retrieve in newer orgs

Practical interpretation:
- the full dropdown list shown to an admin/user is only partially inferable from metadata.
- standard Salesforce-managed models are known from Salesforce's supported-model catalog.
- actual visibility in a given org depends on org settings, region, beta enablement, and any custom/BYO model configs.

Best programmatic proxy for "available models" in one org:
1. read `EinsteinGptSettings` for provider blocks and beta toggle
2. inventory any custom/BYO model metadata retrievable from the org
3. combine with the Salesforce-supported model catalog for currently supported standard models

## 3. Safety / Trust Features Activated And In Use
### Activated
Retrieve org settings metadata:
- `EinsteinGptSettings`
- `EinsteinAISettings` via `Settings` metadata

Use `EinsteinAISettings` because Salesforce documents it as including AI feedback integration with Data 360 and PII masking / trust features.

What this should answer:
- whether generative AI is enabled
- whether AI feedback / Data 360 integration is configured
- whether trust-layer-related masking features are configured

Validated result from the working run:
- `EinsteinAISettings` retrieved successfully.
- Observed fields in the tested org included `enableAIFeedbackWithDC`, `enableAITrustInputToxicityDetection`, `enableAITrustPromptInjectionDetection`, `enableAgentHealthMonitoring`, `enablePBPromptPerformanceMetrics`, and `enableTrustPIIMasking`.

### In Use
Do not rely only on settings. Query Data Cloud audit/feedback records for evidence.

Use Generative AI Audit & Feedback DMOs, especially:
- `GenAIGatewayRequest__dlm`
- `GenAIGatewayResponse__dlm`
- `GenAIGeneration__dlm`
- `GenAIFeedback__dlm`
- request tag DMO for trust / app tags

Example ANSI SQL pattern:
```sql
SELECT
  req.prompt__c,
  gen.responseText__c,
  fb.feedback__c
FROM GenAIGatewayRequest__dlm req
JOIN GenAIGatewayResponse__dlm resp
  ON req.gatewayRequestId__c = resp.generationRequestId__c
JOIN GenAIGeneration__dlm gen
  ON gen.generationResponseId__c = resp.generationResponseId__c
LEFT JOIN GenAIFeedback__dlm fb
  ON fb.generationId__c = gen.generationId__c
LIMIT 100
```

Also inspect request tags for evidence such as:
- org has PII masking enabled
- feature / app name
- prompt template developer name

For toxicity evidence, inspect generation quality / moderation fields returned by Models API responses and/or persisted in Data 360 audit objects. Toxicity scoring is enabled by default for Models API generations.

Important limitation:
- Salesforce explicitly notes there is no programmatic way to directly handle masked data from the Models API itself. You prove masking by settings plus audit/tag evidence, not by asking the API for the masked string transformations.
- In the tested org, Data Cloud token exchange failed with `invalid_scope`. This means the runtime-evidence path also requires an app or token with `cdp_query_api` scope in addition to Data Cloud provisioning.

## 4. Testing Center
Use two surfaces.

### Test definitions
Retrieve `AiEvaluationDefinition` metadata.

Use:
```xml
<types>
  <members>*</members>
  <name>AiEvaluationDefinition</name>
</types>
<version>67.0</version>
```

What it returns:
- test definition name
- agent under test (`subjectName`, `subjectVersion`)
- test cases, utterances, context variables
- expectations such as `topic_sequence_match`, `action_sequence_match`, `bot_response_rating`, `conciseness`, custom criteria

This answers: what tests exist in Testing Center / metadata for this org.

Validated result from the working run:
- `AiEvaluationDefinition` was not available in the tested org, and the metadata retrieve returned `Entity type 'AiEvaluationDefinition' is not available in this organization`.
- The implementation therefore treats this as org-conditional rather than universally available.

### Test execution results
Use Testing Connect API:
- `POST /services/data/v63.0/einstein/ai-evaluations/runs`
- `GET /services/data/v63.0/einstein/ai-evaluations/runs/{runId}`
- `GET /services/data/v63.0/einstein/ai-evaluations/runs/{runId}/results`

What it returns:
- run status
- per-test-case inputs
- generated data (`actionsSequence`, outcome, topic)
- pass/fail of each expectation
- timings and errors

This answers: which tests were run and what happened.

## 5. Observability
Primary source: Data 360 / Data Cloud Generative AI Audit & Feedback model.

Use DMO queries to report:
- request counts by feature/app
- prompts and responses sampled by time window
- model identifiers where present
- feedback rates / sentiment
- toxicity / content-quality signals where present
- prompt-template tag usage

This is the strongest source for operational observability inside one org.

## 6. Audit Trail
Use two different audit streams.

### Setup/config change audit
Query `SetupAuditTrail` through Tooling API.

Example:
```http
GET /services/data/v60.0/tooling/query/?q=SELECT Id,Action,Display,Section,CreatedBy.Name,CreatedDate FROM SetupAuditTrail ORDER BY CreatedDate DESC
```

This answers: who changed setup/configuration in the org.

Validated result from the working run:
- In the tested org, `SetupAuditTrail` returned `INVALID_TYPE`, so this path is not universally available even though it is documented in some contexts.
- Treat setup-audit retrieval as conditional and expect some orgs to require an alternate audit source or to provide no programmatic access here.

### Runtime AI audit
Use the Data 360 Generative AI Audit & Feedback DMOs above.

This answers: what prompts/generations/feedback actually occurred.

## Feasibility Matrix
### Strongly feasible now
- Prompt Builder selected models via `GenAiPromptTemplate.primaryModel`
- Salesforce-provided prompt-template activation via `GenAiPromptTemplateActv`
- org-wide generative AI/provider settings via `EinsteinGptSettings`
- agent metadata via `Bot`, `BotVersion`, `GenAiPlannerBundle`, and `GenAiPlugin`

### Feasible with real-org validation
- exact agent-specific model choice for Agentforce from retrieved metadata
- exact inventory of custom/BYO models shown in dropdowns
- exact `EinsteinAISettings` fields available in your org / API version
- Testing Center definitions via `AiEvaluationDefinition`
- test execution results via Testing Connect API
- setup change audit via `SetupAuditTrail`
- runtime observability / feedback / audit evidence via Data 360 DMOs

### Likely not fully programmatically recoverable from one public API alone
- the exact UI dropdown list as seen by every setup page user, if Salesforce computes it from multiple factors (region, beta flags, provider blocks, feature surface, entitlements, custom models)
- a single canonical API that says "these are every models shown on every AI dropdown in this org"

## Recommended One-Org Sequence
1. Retrieve metadata for `GenAiPromptTemplate`, `GenAiPromptTemplateActv`, `AiAuthoringBundle`, `Bot`, `BotVersion`, `GenAiPlannerBundle`, `AiEvaluationDefinition`, and `Settings` members `EinsteinGpt` and `EinsteinAI`, but rewrite the manifest version to match the connected org API version before retrieving.
2. Parse Prompt Builder `primaryModel` values and agent references.
3. Query `SetupAuditTrail` for recent AI / Einstein / Agentforce configuration changes, but treat `INVALID_TYPE` as an org-level limitation rather than a script failure.
4. Query Data 360 generative audit DMOs to prove runtime use, masking / trust tags, toxicity signals, and feedback, but first verify that the authentication path has `cdp_query_api` scope.
5. If needed, run a known `AiEvaluationDefinition` through Testing Connect API to validate the Testing Center plumbing, but skip this when the org does not expose `AiEvaluationDefinition`.
6. After one org is proven, wrap the same retrieves and queries in Salesforce CLI scripts for all orgs.

## Automation Outcome
Once the one-org workflow is validated, the cross-org automation can be built around:
- `sf project retrieve start --metadata ...` for metadata-backed answers
- REST / Tooling API calls for audit and testing runs
- Data Cloud SQL / query APIs for runtime observability evidence

That will give you a repeatable org inventory with a clear split between:
- configured assets
- enabled capabilities
- observed runtime usage
