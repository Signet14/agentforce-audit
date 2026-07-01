#!/usr/bin/env python3
"""Run one-org Salesforce AI discovery and write artifacts."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_DIR = ROOT / "manifests"
QUERY_DIR = ROOT / "queries"
ARTIFACTS_DIR = ROOT / "artifacts"

TARGET_METADATA_TYPES = {
    "GenAiPromptTemplate",
    "GenAiPromptTemplateActv",
    "AiAuthoringBundle",
    "Bot",
    "BotVersion",
    "GenAiPlannerBundle",
    "GenAiPlugin",
    "GenAiFunction",
    "AiEvaluationDefinition",
    "ExternalAIModel",
    "Settings",
}

DATA_CLOUD_QUERY_API_VERSION = "v64.0"
TESTING_API_VERSION = "v63.0"
INSECURE_SSL_CONTEXT = ssl._create_unverified_context()
AI_AUDIT_SOQL_CANDIDATES = [
    (
        "created_date",
        "SELECT CreatedDate__c, gatewayRequestId__c, prompt__c "
        "FROM GenAIGatewayRequest__dlm ORDER BY CreatedDate__c DESC LIMIT 50",
    ),
    (
        "system_modstamp",
        "SELECT SystemModstamp__c, gatewayRequestId__c, prompt__c "
        "FROM GenAIGatewayRequest__dlm ORDER BY SystemModstamp__c DESC LIMIT 50",
    ),
    (
        "fallback",
        "SELECT gatewayRequestId__c, prompt__c FROM GenAIGatewayRequest__dlm LIMIT 50",
    ),
]

# Permission set licenses we treat as AI/Einstein-related (seat-based licenses).
EINSTEIN_LICENSE_KEYWORDS = re.compile(
    r"einstein|agentforce|copilot|genai|gpt|prompt|data ?cloud|tableau", re.I
)
# Within the Einstein/AI license family, these are the genuinely Agentforce
# licenses (agent / copilot / prompt builder). Everything else Einstein-matched
# falls into the "Einstein" peer subsection.
AGENTFORCE_LICENSE_KEYWORDS = re.compile(r"agentforce|copilot|\bagent\b|prompt", re.I)

# Marquee features where we cross-check "provisioned via permission set" against
# the license's UsedLicenses count. Enabling permission sets are derived at runtime
# from PermissionSet.LicenseId (name-proof: catches custom/oddly-named permission
# sets tied to the same license), not from hard-coded names.
AGENTFORCE_PROVISIONING_DRILLDOWN = [
    {"feature": "Agentforce Default Agent", "licenseKey": "EinsteinGPTCopilotPsl"},
    {"feature": "Prompt Builder", "licenseKey": "EinsteinGPTPromptTemplatesPsl"},
]

# Permission set licenses that describe cloud / platform footprint (not the
# Einstein add-ons handled above). Used to surface Service/Sales/Platform seats.
CLOUD_LICENSE_KEYWORDS = re.compile(
    r"service cloud|sales|console|platform|community|communities|customer |partner |"
    r"field service|knowledge|cpq|commerce|experience|chat|messaging|voice|"
    r"identity|external apps|guest",
    re.I,
)

# Classic "feature licenses" exposed as boolean flags on the User object. Their
# purchased totals live only in Setup > Company Information, but the used count
# is queryable by counting active users with the flag set.
USER_FEATURE_LICENSES = [
    {"label": "Service Cloud User", "field": "UserPermissionsSupportUser"},
    {"label": "Knowledge User", "field": "UserPermissionsKnowledgeUser"},
    {"label": "Marketing User", "field": "UserPermissionsMarketingUser"},
    {"label": "Salesforce CRM Content User", "field": "UserPermissionsSFContentUser"},
    {"label": "Offline User", "field": "UserPermissionsOfflineUser"},
]

# Usage-based / Digital Wallet entitlements (consumption credits & capacity), read
# from TenantUsageEntitlement. Superset of the old Einstein consumption keywords so
# every consumption entitlement now lands in the standalone Usage section, plus the
# wallet-native items (Data Cloud / Flex credits, messaging, personalization).
USAGE_WALLET_KEYWORDS = re.compile(
    r"credit|flex|data ?cloud|genie|segment|profile|ingest|"
    r"einstein|agentforce|copilot|genai|gpt|prompt|chatbot|\bbot\b|"
    r"conversation|message|messaging|personalization|"
    r"article ai|dynamic q|next best action|usage|consumption|unified",
    re.I,
)
# Marquee wallet cards pinned to the front of the Usage tiles.
USAGE_WALLET_MARQUEE = re.compile(r"flex|data ?cloud", re.I)


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log_step(message: str) -> None:
    print(f"[salesforce-ai-inventory] {message}", flush=True)


class Spinner:
    def __init__(self, message: str) -> None:
        self.message = message
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        def run() -> None:
            chars = ["/", "-", "\\", "|"]
            idx = 0
            while not self._stop.is_set():
                print(f"\r[salesforce-ai-inventory] {self.message} {chars[idx % len(chars)]}", end="", flush=True)
                idx += 1
                time.sleep(0.12)
            print("\r" + (" " * (len(self.message) + 40)) + "\r", end="", flush=True)

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)


def run_command(
    args: list[str],
    *,
    cwd: Path = ROOT,
    check: bool = True,
    spinner_message: str | None = None,
) -> subprocess.CompletedProcess[str]:
    spinner = Spinner(spinner_message) if spinner_message else None
    process = subprocess.Popen(
        args,
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if spinner:
        spinner.start()
    stdout, stderr = process.communicate()
    if spinner:
        spinner.stop()
    completed = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
    if check and process.returncode != 0:
        raise subprocess.CalledProcessError(process.returncode, args, output=stdout, stderr=stderr)
    return completed


def run_json(args: list[str], *, cwd: Path = ROOT, spinner_message: str | None = None) -> dict[str, Any]:
    completed = run_command(args + ["--json"], cwd=cwd, spinner_message=spinner_message)
    return json.loads(completed.stdout)


def sf_target_args(target_org: str | None) -> list[str]:
    return ["--target-org", target_org] if target_org else []


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def bool_setting(value: str | None) -> bool:
    return str(value).strip().lower() == "true"


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1]


def first_child_text(node: ET.Element, child_name: str) -> str | None:
    for child in node:
        if local_name(child.tag) == child_name:
            return (child.text or "").strip() or None
    return None


def parse_xml_file(path: Path) -> ET.Element:
    return ET.parse(path).getroot()


def parse_prompt_templates(retrieve_dir: Path) -> list[dict[str, Any]]:
    templates: list[dict[str, Any]] = []
    for path in sorted(retrieve_dir.rglob("*.genAiPromptTemplate-meta.xml")):
        root = parse_xml_file(path)
        template: dict[str, Any] = {
            "file": str(path.relative_to(retrieve_dir)),
            "masterLabel": first_child_text(root, "masterLabel"),
            "relatedEntity": first_child_text(root, "relatedEntity"),
            "relatedField": first_child_text(root, "relatedField"),
            "activeVersionIdentifier": first_child_text(root, "activeVersionIdentifier"),
            "type": first_child_text(root, "type"),
            "visibility": first_child_text(root, "visibility"),
            "templateVersions": [],
        }
        for child in root:
            if local_name(child.tag) != "templateVersions":
                continue
            version = {
                "primaryModel": first_child_text(child, "primaryModel"),
                "status": first_child_text(child, "status"),
                "versionIdentifier": first_child_text(child, "versionIdentifier"),
                "description": first_child_text(child, "description"),
            }
            template["templateVersions"].append(version)
        templates.append(template)
    return templates


def parse_prompt_activations(retrieve_dir: Path) -> list[dict[str, Any]]:
    activations: list[dict[str, Any]] = []
    for path in sorted(retrieve_dir.rglob("*.genAiPromptTemplateActivation-meta.xml")):
        root = parse_xml_file(path)
        activations.append(
            {
                "file": str(path.relative_to(retrieve_dir)),
                "masterLabel": first_child_text(root, "MasterLabel") or first_child_text(root, "masterLabel"),
                "developerName": first_child_text(root, "DeveloperName") or first_child_text(root, "developerName"),
                "templateDeveloperName": first_child_text(root, "PromptTemplateDeveloperName")
                or first_child_text(root, "templateDeveloperName"),
                "accessLevel": first_child_text(root, "AccessLevel") or first_child_text(root, "accessLevel"),
            }
        )
    return activations


def parse_settings(retrieve_dir: Path) -> dict[str, dict[str, str]]:
    settings: dict[str, dict[str, str]] = {}
    for path in sorted(retrieve_dir.rglob("*.settings-meta.xml")):
        root = parse_xml_file(path)
        values: dict[str, str] = {}
        for child in root:
            value = (child.text or "").strip()
            if value:
                values[local_name(child.tag)] = value
        settings[path.stem.replace(".settings", "").replace("-meta", "")] = values
    return settings


def summarize_agent_metadata(retrieve_dir: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "bundles": [],
        "bots": [],
        "botVersions": [],
        "plannerBundles": [],
        "promptTemplateReferences": [],
    }
    prompt_refs: set[str] = set()
    for path in sorted(retrieve_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(retrieve_dir))
        if path.suffix == ".agent":
            summary["bundles"].append(rel)
        elif path.name.endswith(".bot-meta.xml"):
            summary["bots"].append(rel)
        elif path.name.endswith(".botVersion-meta.xml"):
            summary["botVersions"].append(rel)
        elif path.name.endswith(".genAiPlannerBundle-meta.xml") or path.name.endswith(".genAiPlannerBundle"):
            summary["plannerBundles"].append(rel)

        if path.suffix in {".xml", ".agent", ".genAiPlannerBundle"} or path.name.endswith(".genAiPlannerBundle"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            for match in re.findall(r"promptTemplateName[:>]\s*([A-Za-z0-9_]+)", text):
                prompt_refs.add(match)
    summary["promptTemplateReferences"] = sorted(prompt_refs)
    return summary


def parse_ai_evaluations(retrieve_dir: Path) -> list[dict[str, Any]]:
    tests: list[dict[str, Any]] = []
    for path in sorted(retrieve_dir.rglob("*.aiEvaluationDefinition-meta.xml")):
        root = parse_xml_file(path)
        test_cases = [child for child in root if local_name(child.tag) == "testCase"]
        tests.append(
            {
                "file": str(path.relative_to(retrieve_dir)),
                "name": first_child_text(root, "name"),
                "description": first_child_text(root, "description"),
                "subjectName": first_child_text(root, "subjectName"),
                "subjectVersion": first_child_text(root, "subjectVersion"),
                "testCaseCount": len(test_cases),
            }
        )
    return tests


def metadata_type_map(metadata_result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    objects = metadata_result.get("result", {}).get("metadataObjects", [])
    return {item.get("xmlName"): item for item in objects if item.get("xmlName")}


def retrieve_manifest(
    org: str | None,
    manifest: Path,
    output_dir: Path,
    api_version: str,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    manifest_text = manifest.read_text(encoding="utf-8")
    temp_manifest = output_dir.parent / f"{manifest.parent.name}-{manifest.stem}-v{api_version}.xml"
    temp_manifest.parent.mkdir(parents=True, exist_ok=True)
    temp_manifest.write_text(
        re.sub(r"<version>[^<]+</version>", f"<version>{api_version}</version>", manifest_text),
        encoding="utf-8",
    )
    args = [
        "sf",
        "project",
        "retrieve",
        "start",
        "--manifest",
        str(temp_manifest),
        "--output-dir",
        str(output_dir),
        "--api-version",
        api_version,
        "--ignore-conflicts",
        "--wait",
        "10",
    ] + sf_target_args(org)
    try:
        result = run_json(args, spinner_message=spinner_message)
        retrieve_result = result.get("result", {})
        return {"success": bool(retrieve_result.get("success")), "result": result}
    except subprocess.CalledProcessError as exc:
        return {
            "success": False,
            "returncode": exc.returncode,
            "stdout": exc.stdout,
            "stderr": exc.stderr,
        }


def query_setup_audit(
    core_instance_url: str,
    core_token: str,
    api_version: str,
    output_file: Path,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    query = (QUERY_DIR / "tooling" / "setup-audit.soql").read_text(encoding="utf-8").strip()
    encoded = urllib.parse.quote(query, safe="")
    url = f"{core_instance_url}/services/data/v{api_version}/tooling/query/?q={encoded}"
    try:
        response = get_json(url, core_token, spinner_message=spinner_message)
        write_json(output_file, response)
        return {"success": True, "recordCount": response.get("totalSize", 0)}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        write_text(output_file.with_suffix(".error.txt"), body)
        return {"success": False, "error": body, "statusCode": exc.code}


def post_json(
    url: str,
    payload: dict[str, Any],
    token: str,
    extra_headers: dict[str, str] | None = None,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    spinner = Spinner(spinner_message or "Waiting for API response")
    spinner.start()
    try:
        with urllib.request.urlopen(req, timeout=60, context=INSECURE_SSL_CONTEXT) as response:
            return json.loads(response.read().decode("utf-8"))
    finally:
        spinner.stop()


def get_json(url: str, token: str, *, spinner_message: str | None = None) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
    spinner = Spinner(spinner_message or "Waiting for API response")
    spinner.start()
    try:
        with urllib.request.urlopen(req, timeout=60, context=INSECURE_SSL_CONTEXT) as response:
            return json.loads(response.read().decode("utf-8"))
    finally:
        spinner.stop()


def query_core_soql(
    core_instance_url: str,
    core_token: str,
    api_version: str,
    soql: str,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    encoded = urllib.parse.quote(soql, safe="")
    url = f"{core_instance_url}/services/data/v{api_version}/query/?q={encoded}"
    return get_json(url, core_token, spinner_message=spinner_message)


def exchange_data_cloud_token(
    core_instance_url: str,
    core_access_token: str,
    dataspace: str | None,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    form = {
        "grant_type": "urn:salesforce:grant-type:external:cdp",
        "subject_token": core_access_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
    }
    if dataspace:
        form["dataspace"] = dataspace
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        f"{core_instance_url}/services/a360/token",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    spinner = Spinner(spinner_message or "Exchanging Data Cloud token")
    spinner.start()
    try:
        with urllib.request.urlopen(req, timeout=60, context=INSECURE_SSL_CONTEXT) as response:
            return json.loads(response.read().decode("utf-8"))
    finally:
        spinner.stop()


def run_data_cloud_query(
    dc_instance_url: str,
    dc_token: str,
    sql: str,
    dataspace: str | None,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    url = f"{dc_instance_url}/services/data/{DATA_CLOUD_QUERY_API_VERSION}/ssot/query-sql"
    if dataspace:
        url = f"{url}?dataspace={urllib.parse.quote(dataspace)}"
    return post_json(url, {"sql": sql}, dc_token, spinner_message=spinner_message)


def parse_data_cloud_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize a query-sql response into a list of row dicts. The endpoint returns
    `data` as a list of arrays plus a `metadata` map (column -> {placeInOrder,...});
    handle both that shape and the already-dict shape defensively."""
    data = result.get("data")
    if not isinstance(data, list):
        return []
    if data and isinstance(data[0], dict):
        return data
    metadata = result.get("metadata")
    columns: list[str] = []
    if isinstance(metadata, dict) and metadata:
        try:
            columns = [
                name
                for name, meta in sorted(
                    metadata.items(),
                    key=lambda kv: (kv[1] or {}).get("placeInOrder", 0),
                )
            ]
        except Exception:  # noqa: BLE001
            columns = list(metadata.keys())
    rows: list[dict[str, Any]] = []
    for row in data:
        if isinstance(row, dict):
            rows.append(row)
        elif isinstance(row, list):
            if columns and len(columns) == len(row):
                rows.append(dict(zip(columns, row)))
            else:
                rows.append({f"col{i}": value for i, value in enumerate(row)})
    return rows


def run_testing_api(
    core_instance_url: str,
    core_token: str,
    test_name: str,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    start_url = f"{core_instance_url}/services/data/{TESTING_API_VERSION}/einstein/ai-evaluations/runs"
    start = post_json(
        start_url,
        {"aiEvaluationDefinitionName": test_name},
        core_token,
        spinner_message=spinner_message or f"Starting Testing API run for {test_name}",
    )
    run_id = start.get("runId")
    if not run_id:
        return {"start": start, "status": None, "results": None}

    status_url = f"{start_url}/{run_id}"
    results_url = f"{status_url}/results"
    status = None
    for _ in range(6):
        status = get_json(
            status_url,
            core_token,
            spinner_message=spinner_message or f"Polling Testing API for {test_name}",
        )
        if status.get("status") in {"COMPLETED", "ERROR"}:
            break
        time.sleep(5)
    results = None
    if status and status.get("status") == "COMPLETED":
        results = get_json(
            results_url,
            core_token,
            spinner_message=spinner_message or f"Fetching Testing API results for {test_name}",
        )
    return {"start": start, "status": status, "results": results}


def query_ai_audit_trail(
    core_instance_url: str,
    core_token: str,
    api_version: str,
    output_dir: Path,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    errors: list[dict[str, str | int]] = []
    for label, soql in AI_AUDIT_SOQL_CANDIDATES:
        try:
            response = query_core_soql(
                core_instance_url,
                core_token,
                api_version,
                soql,
                spinner_message=spinner_message or "Querying last 50 AI audit trail entries",
            )
            write_json(output_dir / f"ai-audit-trail-{label}.json", response)
            return {
                "success": True,
                "strategy": label,
                "recordCount": response.get("totalSize", 0),
                "records": response.get("records", []),
            }
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")
            write_text(output_dir / f"ai-audit-trail-{label}.error.txt", body)
            errors.append({"strategy": label, "statusCode": exc.code, "error": body})
    return {"success": False, "errors": errors}


def _soql_in_list(values: list[str]) -> str:
    return ", ".join("'" + value.replace("'", "\\'") + "'" for value in values)


def _aggregate_count(response: dict[str, Any], alias: str) -> int:
    records = response.get("records") or []
    if not records:
        return 0
    record = records[0]
    for key in (alias, "expr0", "expr_0"):
        if key in record and record[key] is not None:
            return int(record[key])
    for value in record.values():
        if isinstance(value, int):
            return value
    return 0


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def gather_license_usage(
    core_instance_url: str,
    core_token: str,
    api_version: str,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    """Collect Einstein/Agentforce license inventory, consumption entitlements,
    and a permission-set provisioning cross-check for marquee features."""
    result: dict[str, Any] = {
        "status": "success",
        "permissionSetLicenses": [],
        "provisioningCrossCheck": [],
        "totals": {},
    }

    # 1) Seat-based licenses: TotalLicenses vs UsedLicenses (UsedLicenses is the
    #    deduped provisioned-user count, since assigning the enabling permission
    #    set/group auto-consumes the license).
    try:
        psl_response = query_core_soql(
            core_instance_url,
            core_token,
            api_version,
            "SELECT Id, MasterLabel, DeveloperName, PermissionSetLicenseKey, Status, "
            "TotalLicenses, UsedLicenses, ExpirationDate FROM PermissionSetLicense "
            "ORDER BY MasterLabel",
            spinner_message=spinner_message or "Querying permission set licenses",
        )
        features = []
        psl_by_key: dict[str, dict[str, Any]] = {}
        for record in psl_response.get("records", []):
            psl_key = record.get("PermissionSetLicenseKey")
            if psl_key:
                psl_by_key[psl_key] = {
                    "id": record.get("Id"),
                    "used": _as_int(record.get("UsedLicenses")),
                }
            haystack = " ".join(
                str(record.get(field) or "")
                for field in ("MasterLabel", "DeveloperName", "PermissionSetLicenseKey")
            )
            if not EINSTEIN_LICENSE_KEYWORDS.search(haystack):
                continue
            total = _as_int(record.get("TotalLicenses"))
            used = _as_int(record.get("UsedLicenses"))
            idle = total - used if (total is not None and used is not None) else None
            group = "agentforce" if AGENTFORCE_LICENSE_KEYWORDS.search(haystack) else "einstein"
            features.append(
                {
                    "label": record.get("MasterLabel"),
                    "key": record.get("PermissionSetLicenseKey"),
                    "status": record.get("Status"),
                    "group": group,
                    "totalLicenses": total,
                    "usedLicenses": used,
                    "idleLicenses": idle,
                    "expirationDate": record.get("ExpirationDate"),
                }
            )
        features.sort(key=lambda f: (f["idleLicenses"] is None, -(f["idleLicenses"] or 0)))
        result["permissionSetLicenses"] = features
        result["totals"] = {
            "featureCount": len(features),
            "totalLicenses": sum(f["totalLicenses"] or 0 for f in features),
            "usedLicenses": sum(f["usedLicenses"] or 0 for f in features),
            "idleLicenses": sum(f["idleLicenses"] or 0 for f in features),
        }
    except Exception as exc:  # noqa: BLE001
        result["status"] = f"error: {exc}"
        return result

    # 2) Provisioning cross-check for marquee features. We derive the enabling
    #    permission sets from PermissionSet.LicenseId (name-proof: catches custom or
    #    oddly-named permission sets tied to the same license), expand any permission
    #    set groups that contain them, then COUNT_DISTINCT active assignees across
    #    both paths (deduped) and compare to UsedLicenses.
    for cfg in AGENTFORCE_PROVISIONING_DRILLDOWN:
        license_key = cfg["licenseKey"]
        psl_info = psl_by_key.get(license_key, {})
        entry: dict[str, Any] = {
            "feature": cfg["feature"],
            "licenseKey": license_key,
            "usedLicenses": psl_info.get("used"),
            "enablingPermissionSets": [],
        }
        psl_id = psl_info.get("id")
        if not psl_id:
            entry["status"] = "license_not_present"
            entry["provisionedViaPermissionSet"] = None
            result["provisioningCrossCheck"].append(entry)
            continue
        try:
            # Enumerate enabling permission sets by license linkage (name-proof).
            ps_response = query_core_soql(
                core_instance_url,
                core_token,
                api_version,
                f"SELECT Id, Name FROM PermissionSet WHERE LicenseId = '{psl_id}'",
                spinner_message=spinner_message or f"Finding enabling permission sets for {cfg['feature']}",
            )
            ps_records = ps_response.get("records", [])
            ps_ids = [r["Id"] for r in ps_records if r.get("Id")]
            entry["enablingPermissionSets"] = sorted(r.get("Name") for r in ps_records if r.get("Name"))

            # Expand permission set groups that contain any enabling permission set.
            group_ids: list[str] = []
            if ps_ids:
                try:
                    psg_response = query_core_soql(
                        core_instance_url,
                        core_token,
                        api_version,
                        "SELECT PermissionSetGroupId FROM PermissionSetGroupComponent "
                        f"WHERE PermissionSetId IN ({_soql_in_list(ps_ids)})",
                        spinner_message=spinner_message or f"Expanding permission set groups for {cfg['feature']}",
                    )
                    group_ids = sorted(
                        {
                            r.get("PermissionSetGroupId")
                            for r in psg_response.get("records", [])
                            if r.get("PermissionSetGroupId")
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    result.setdefault("warnings", []).append(
                        f"{cfg['feature']} group expansion: {exc}"
                    )

            # Count distinct active users across direct PS and PSG assignment.
            clauses = []
            if ps_ids:
                clauses.append(f"PermissionSetId IN ({_soql_in_list(ps_ids)})")
            if group_ids:
                clauses.append(f"PermissionSetGroupId IN ({_soql_in_list(group_ids)})")
            if clauses:
                count_response = query_core_soql(
                    core_instance_url,
                    core_token,
                    api_version,
                    "SELECT COUNT_DISTINCT(AssigneeId) provisioned FROM PermissionSetAssignment "
                    "WHERE Assignee.IsActive = true AND (" + " OR ".join(clauses) + ")",
                    spinner_message=spinner_message or f"Counting provisioned users for {cfg['feature']}",
                )
                provisioned = _aggregate_count(count_response, "provisioned")
            else:
                provisioned = 0
            entry["provisionedViaPermissionSet"] = provisioned
            used = entry["usedLicenses"]
            entry["diverges"] = used is not None and provisioned != used
        except Exception as exc:  # noqa: BLE001
            entry["provisionedViaPermissionSet"] = None
            entry["error"] = str(exc)
        result["provisioningCrossCheck"].append(entry)

    return result


def gather_usage_wallet(
    core_instance_url: str,
    core_token: str,
    api_version: str,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    """Collect usage-based / Digital Wallet entitlements (consumption credits and
    capacity) from TenantUsageEntitlement. This is the SOQL-queryable system of
    record for entitlement amounts (purchased vs used). Near-real-time credit burn
    for Data Cloud / Flex credits lives in Data Cloud usage DLOs (Tier 2, not yet
    collected)."""
    result: dict[str, Any] = {"status": "success", "entitlements": [], "totals": {}}
    try:
        response = query_core_soql(
            core_instance_url,
            core_token,
            api_version,
            "SELECT MasterLabel, Setting, AmountUsed, CurrentAmountAllowed, Frequency, "
            "StartDate, EndDate, HasRollover, OverageGrace FROM TenantUsageEntitlement "
            "ORDER BY Setting",  # MasterLabel is not sortable on this object.
            spinner_message=spinner_message or "Querying usage entitlements",
        )
        entitlements: list[dict[str, Any]] = []
        for record in response.get("records", []):
            haystack = " ".join(
                str(record.get(key) or "") for key in ("MasterLabel", "Setting")
            )
            if not USAGE_WALLET_KEYWORDS.search(haystack):
                continue
            entitlements.append(
                {
                    "label": record.get("MasterLabel"),
                    "setting": record.get("Setting"),
                    "amountUsed": _as_int(record.get("AmountUsed")),
                    "amountAllowed": _as_int(record.get("CurrentAmountAllowed")),
                    "frequency": record.get("Frequency"),
                    "startDate": record.get("StartDate"),
                    "endDate": record.get("EndDate"),
                    "hasRollover": record.get("HasRollover"),
                    "overageGrace": record.get("OverageGrace"),
                }
            )
        result["entitlements"] = entitlements
        in_use = sum(1 for e in entitlements if (_as_int(e.get("amountUsed")) or 0) > 0)
        near_capacity = 0
        for e in entitlements:
            allowed = _as_int(e.get("amountAllowed"))
            used = _as_int(e.get("amountUsed"))
            if allowed and used is not None and (used / allowed) >= 0.8:
                near_capacity += 1
        result["totals"] = {
            "entitlementCount": len(entitlements),
            "inUseCount": in_use,
            "nearCapacityCount": near_capacity,
        }
    except Exception as exc:  # noqa: BLE001
        result["status"] = f"error: {exc}"
    return result


def gather_cloud_licenses(
    core_instance_url: str,
    core_token: str,
    api_version: str,
    *,
    spinner_message: str | None = None,
) -> dict[str, Any]:
    """Collect org-level cloud/platform license footprint: base user-license seats,
    cloud-relevant permission set licenses, and classic User feature-license usage."""
    result: dict[str, Any] = {
        "status": "success",
        "userLicenses": [],
        "cloudPermissionSetLicenses": [],
        "featureLicenses": [],
        "totals": {},
    }

    # 1) Base user licenses (seats purchased vs used). This is the authoritative
    #    "Salesforce" CRM pool; Sales and Service Cloud users usually share it.
    try:
        ul_response = query_core_soql(
            core_instance_url,
            core_token,
            api_version,
            "SELECT Name, LicenseDefinitionKey, TotalLicenses, UsedLicenses, Status "
            "FROM UserLicense ORDER BY Name",
            spinner_message=spinner_message or "Querying user licenses",
        )
        for record in ul_response.get("records", []):
            total = _as_int(record.get("TotalLicenses"))
            used = _as_int(record.get("UsedLicenses"))
            idle = total - used if (total is not None and used is not None) else None
            result["userLicenses"].append(
                {
                    "label": record.get("Name"),
                    "key": record.get("LicenseDefinitionKey"),
                    "status": record.get("Status"),
                    "totalLicenses": total,
                    "usedLicenses": used,
                    "idleLicenses": idle,
                }
            )
        result["userLicenses"].sort(key=lambda f: -(f["usedLicenses"] or 0))
        result["totals"] = {
            "userLicenseCount": len(result["userLicenses"]),
            "totalSeats": sum(f["totalLicenses"] or 0 for f in result["userLicenses"]),
            "usedSeats": sum(f["usedLicenses"] or 0 for f in result["userLicenses"]),
        }
    except Exception as exc:  # noqa: BLE001
        result["status"] = f"error: {exc}"
        return result

    # 2) Cloud / platform permission set licenses (Service Cloud, Sales Console,
    #    Platform, Communities, etc.) - same object as the Einstein module.
    try:
        psl_response = query_core_soql(
            core_instance_url,
            core_token,
            api_version,
            "SELECT MasterLabel, DeveloperName, PermissionSetLicenseKey, Status, "
            "TotalLicenses, UsedLicenses, ExpirationDate FROM PermissionSetLicense "
            "ORDER BY MasterLabel",
            spinner_message=spinner_message or "Querying cloud permission set licenses",
        )
        for record in psl_response.get("records", []):
            haystack = " ".join(
                str(record.get(field) or "")
                for field in ("MasterLabel", "DeveloperName", "PermissionSetLicenseKey")
            )
            if not CLOUD_LICENSE_KEYWORDS.search(haystack):
                continue
            if EINSTEIN_LICENSE_KEYWORDS.search(haystack):
                continue  # already covered by the Einstein license section
            total = _as_int(record.get("TotalLicenses"))
            used = _as_int(record.get("UsedLicenses"))
            idle = total - used if (total is not None and used is not None) else None
            result["cloudPermissionSetLicenses"].append(
                {
                    "label": record.get("MasterLabel"),
                    "key": record.get("PermissionSetLicenseKey"),
                    "status": record.get("Status"),
                    "totalLicenses": total,
                    "usedLicenses": used,
                    "idleLicenses": idle,
                    "expirationDate": record.get("ExpirationDate"),
                }
            )
        result["cloudPermissionSetLicenses"].sort(
            key=lambda f: (f["idleLicenses"] is None, -(f["idleLicenses"] or 0))
        )
    except Exception as exc:  # noqa: BLE001
        result.setdefault("warnings", []).append(f"cloud PSLs: {exc}")

    # 3) Classic feature licenses (Service Cloud User, etc.). Purchased totals are
    #    not SOQL-exposed; we report the active-user count for each flag.
    for feature in USER_FEATURE_LICENSES:
        try:
            count_response = query_core_soql(
                core_instance_url,
                core_token,
                api_version,
                f"SELECT COUNT(Id) total FROM User WHERE {feature['field']} = true AND IsActive = true",
                spinner_message=spinner_message or f"Counting {feature['label']} users",
            )
            result["featureLicenses"].append(
                {
                    "label": feature["label"],
                    "field": feature["field"],
                    "activeUsers": _aggregate_count(count_response, "total"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            result["featureLicenses"].append(
                {"label": feature["label"], "field": feature["field"], "activeUsers": None, "error": str(exc)}
            )

    return result


def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text)


def markdown_to_html(markdown_text: str) -> str:
    lines = markdown_text.splitlines()
    parts: list[str] = []
    in_list = False
    in_code = False
    code_lines: list[str] = []
    paragraph: list[str] = []

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            text = " ".join(item.strip() for item in paragraph)
            parts.append(f"<p>{html.escape(text)}</p>")
            paragraph = []

    def flush_list() -> None:
        nonlocal in_list
        if in_list:
            parts.append("</ul>")
            in_list = False

    for raw_line in lines:
        line = raw_line.rstrip("\n")
        if line.startswith("```"):
            flush_paragraph()
            flush_list()
            if in_code:
                parts.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
                code_lines = []
                in_code = False
            else:
                in_code = True
            continue

        if in_code:
            code_lines.append(line)
            continue

        if not line.strip():
            flush_paragraph()
            flush_list()
            continue

        if line.startswith("### "):
            flush_paragraph()
            flush_list()
            parts.append(f"<h3>{html.escape(line[4:].strip())}</h3>")
            continue
        if line.startswith("## "):
            flush_paragraph()
            flush_list()
            parts.append(f"<h2>{html.escape(line[3:].strip())}</h2>")
            continue
        if line.startswith("# "):
            flush_paragraph()
            flush_list()
            parts.append(f"<h1>{html.escape(line[2:].strip())}</h1>")
            continue

        if line.startswith("- "):
            flush_paragraph()
            if not in_list:
                parts.append("<ul>")
                in_list = True
            parts.append(f"<li>{html.escape(line[2:].strip())}</li>")
            continue

        paragraph.append(line)

    flush_paragraph()
    flush_list()
    if in_code:
        parts.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")

    title_match = re.search(r"^#\s+(.+)$", markdown_text, flags=re.MULTILINE)
    title = title_match.group(1).strip() if title_match else "Salesforce AI Inventory"
    return "\n".join(parts) + "\n"


def assessment_color_class(label: str) -> str:
    return {
        "Strong": "status-green",
        "Partial": "status-yellow",
        "Low": "status-red",
    }.get(label, "status-gray")


def count_color_class(count: int, total: int) -> str:
    if total and count == total:
        return "status-green"
    if count > 0:
        return "status-yellow"
    return "status-red"


def provider_model_cards(settings: dict[str, str]) -> list[dict[str, str | bool]]:
    providers = [
        ("AWS Bedrock", "disableAIProvAWSBedrock"),
        ("Azure OpenAI", "disableAIProvAzureOpenAI"),
        ("OpenAI", "disableAIProvOpenAI"),
        ("Vertex Gemini", "disableAIProvVertexGemini"),
    ]
    cards: list[dict[str, str | bool]] = []
    for label, field_name in providers:
        disabled = bool_setting(settings.get(field_name))
        enabled = not disabled
        cards.append(
            {
                "label": label,
                "enabled": enabled,
                "statusLabel": "Enabled" if enabled else "Disabled",
                "className": "status-green" if enabled else "status-red",
            }
        )
    return cards


def utilization_meta(used: Any, total: Any) -> tuple[str, str]:
    """Return (cssClass, note) for a used/total pair. The 80% rule: when usage is
    at or above 80% of the allowance we flag it (yellow), at/over 100% is red."""
    used_int = _as_int(used)
    total_int = _as_int(total)
    if total_int in (None, 0) or used_int is None:
        return "status-gray", "capacity n/a"
    pct = used_int / total_int
    pct_label = f"{round(pct * 100)}% used"
    if pct >= 1.0:
        return "status-red", f"At capacity — {pct_label}"
    if pct >= 0.8:
        return "status-yellow", f"Within 80% of limit — {pct_label}"
    return "status-green", pct_label


def select_license_tiles(
    features: list[dict[str, Any]], pin_keys: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """Pick up to 4 feature licenses for tiles: pinned marquee keys first, then the
    most-utilized remaining licenses."""
    by_key = {f.get("key"): f for f in features}

    def utilization(feature: dict[str, Any]) -> float:
        total = _as_int(feature.get("totalLicenses")) or 0
        used = _as_int(feature.get("usedLicenses")) or 0
        return (used / total) if total else 0.0

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in pin_keys:
        feature = by_key.get(key)
        if feature:
            selected.append(feature)
            seen.add(key)

    remaining = [f for f in features if f.get("key") not in seen]
    remaining.sort(key=lambda f: (utilization(f), _as_int(f.get("usedLicenses")) or 0), reverse=True)
    for feature in remaining:
        if len(selected) >= 4:
            break
        selected.append(feature)
    return selected[:4]


def select_usage_tiles(entitlements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pick up to 4 usage entitlements for tiles: marquee wallet cards (Data Cloud
    and Flex credits) pinned first, then the most-utilized remaining items."""

    def utilization(ent: dict[str, Any]) -> float:
        allowed = _as_int(ent.get("amountAllowed")) or 0
        used = _as_int(ent.get("amountUsed"))
        if used is None or not allowed:
            return -1.0
        return used / allowed

    def is_marquee(ent: dict[str, Any]) -> bool:
        haystack = " ".join(str(ent.get(k) or "") for k in ("label", "setting"))
        return bool(USAGE_WALLET_MARQUEE.search(haystack))

    marquee = sorted(
        (e for e in entitlements if is_marquee(e)),
        key=lambda e: (utilization(e), _as_int(e.get("amountAllowed")) or 0),
        reverse=True,
    )
    rest = sorted(
        (e for e in entitlements if not is_marquee(e)),
        key=lambda e: (utilization(e), _as_int(e.get("amountAllowed")) or 0),
        reverse=True,
    )
    return (marquee + rest)[:4]


def _tile(css_class: str, label: str, value: str, subvalue: str) -> str:
    return "\n".join(
        [
            f"      <div class=\"card {css_class}\">",
            f"        <div class=\"card-label\">{html.escape(label)}</div>",
            f"        <div class=\"card-value\">{html.escape(value)}</div>",
            f"        <div class=\"card-subvalue\">{html.escape(subvalue)}</div>",
            "      </div>",
        ]
    )


def build_license_group(
    title: str,
    features: list[dict[str, Any]],
    *,
    pin_keys: tuple[str, ...] = (),
    cross_check: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Render one seat-based license subsection (an h2 peer) with tiles, a meta line
    of counts (not seat sums, which are meaningless across heterogeneous licenses),
    and a collapsible evidence block."""
    total_count = len(features)
    active_count = sum(1 for f in features if (f.get("status") or "").lower() == "active")
    in_use_count = sum(1 for f in features if (_as_int(f.get("usedLicenses")) or 0) > 0)
    near_capacity_count = 0
    for f in features:
        total = _as_int(f.get("totalLicenses"))
        used = _as_int(f.get("usedLicenses"))
        if total and used is not None and (used / total) >= 0.8:
            near_capacity_count += 1
    lines: list[str] = [
        f"    <h2 class=\"signal-title\">{html.escape(title)}</h2>",
        "    <p class=\"report-meta\">"
        f"<code>{total_count}</code> feature licenses — "
        f"<code>{active_count}</code> active · "
        f"<code>{in_use_count} of {total_count}</code> have seats assigned · "
        f"<code>{near_capacity_count}</code> within 80% of capacity.</p>",
    ]

    license_tiles = select_license_tiles(features, pin_keys)
    if license_tiles:
        lines.append("    <h3>Seat-based licenses (top signals)</h3>")
        ordering = "marquee features first, then highest utilization" if pin_keys else "highest utilization first"
        lines.append(
            f"    <p class=\"tile-caption\">Showing top {len(license_tiles)} of {in_use_count} licenses in use "
            f"({ordering}). Full list in the evidence below.</p>"
        )
        lines.append("    <div class=\"cards\">")
        for feature in license_tiles:
            total = feature.get("totalLicenses")
            used = feature.get("usedLicenses")
            css, note = utilization_meta(used, total)
            value = f"{used if used is not None else '?'} / {total if total is not None else '?'} used"
            lines.append(_tile(css, str(feature.get("label") or "License"), value, note))
        lines.append("    </div>")

    lines.append("    <details>")
    summary_text = (
        "License evidence — all feature licenses &amp; provisioning cross-check"
        if cross_check
        else "License evidence — all feature licenses"
    )
    lines.append(f"      <summary>{summary_text}</summary>")
    if features:
        lines.append("      <h4>Feature licenses (sorted by idle seats)</h4>")
        lines.append("      <ul>")
        for feature in features:
            idle = feature.get("idleLicenses")
            idle_text = f"<code>{idle}</code> idle" if idle is not None else "idle n/a"
            exp = feature.get("expirationDate")
            exp_text = f", expires <code>{html.escape(str(exp))}</code>" if exp else ""
            lines.append(
                f"        <li><code>{html.escape(str(feature.get('label')))}</code> "
                f"({html.escape(str(feature.get('status')))}): "
                f"<code>{feature.get('totalLicenses')}</code> total, "
                f"<code>{feature.get('usedLicenses')}</code> used, {idle_text}{exp_text}</li>"
            )
        lines.append("      </ul>")
    if cross_check:
        lines.append("      <h4>Provisioning cross-check (active users via permission set vs licenses used)</h4>")
        lines.append("      <ul>")
        for entry in cross_check:
            feature_name = html.escape(str(entry.get("feature")))
            if entry.get("error"):
                lines.append(f"        <li><code>{feature_name}</code>: cross-check error: <code>{html.escape(str(entry['error']))}</code></li>")
                continue
            if entry.get("status") == "license_not_present":
                lines.append(f"        <li><code>{feature_name}</code>: license not present in this org</li>")
                continue
            provisioned = entry.get("provisionedViaPermissionSet")
            used = entry.get("usedLicenses")
            flag = "match" if not entry.get("diverges") else "DIVERGES"
            lines.append(
                f"        <li><code>{feature_name}</code>: provisioned via permission set = "
                f"<code>{provisioned}</code> vs licenses used = <code>{used}</code> ({flag})</li>"
            )
            enabling = entry.get("enablingPermissionSets") or []
            if enabling:
                names = ", ".join(f"<code>{html.escape(name)}</code>" for name in enabling)
                lines.append(f"        <li>↳ {feature_name} enabling permission sets ({len(enabling)}): {names}</li>")
            else:
                lines.append(f"        <li>↳ {feature_name}: no permission set is tied to this license (license-only assignment)</li>")
        lines.append("      </ul>")
    lines.append("    </details>")
    return lines


def build_license_section(license_usage: dict[str, Any]) -> list[str]:
    features = license_usage.get("permissionSetLicenses", [])
    cross_check = license_usage.get("provisioningCrossCheck", [])
    agentforce_features = [f for f in features if f.get("group") == "agentforce"]
    einstein_features = [f for f in features if f.get("group") != "agentforce"]
    pin_keys = tuple(cfg["licenseKey"] for cfg in AGENTFORCE_PROVISIONING_DRILLDOWN)

    lines: list[str] = []
    if agentforce_features:
        lines.extend(
            build_license_group(
                "Agentforce", agentforce_features, pin_keys=pin_keys, cross_check=cross_check
            )
        )
    if einstein_features:
        lines.extend(build_license_group("Einstein", einstein_features))
    return lines


def build_cloud_license_section(cloud_licenses: dict[str, Any]) -> list[str]:
    totals = cloud_licenses.get("totals", {})
    user_licenses = cloud_licenses.get("userLicenses", [])
    cloud_psls = cloud_licenses.get("cloudPermissionSetLicenses", [])
    feature_licenses = cloud_licenses.get("featureLicenses", [])

    lines: list[str] = [
        "    <h2 class=\"signal-title\">Cloud &amp; Platform Licenses</h2>",
        "    <p class=\"report-meta\">"
        f"<code>{totals.get('userLicenseCount', 0)}</code> user license types &middot; "
        f"<code>{totals.get('usedSeats', 0)}</code> of <code>{totals.get('totalSeats', 0)}</code> CRM seats used. "
        "Sales and Service Cloud users typically share the base Salesforce user license.</p>",
    ]

    # User-license tiles: top types by seats used, with 80% capacity coloring.
    user_tiles = user_licenses[:4]
    if user_tiles:
        lines.append("    <h3>User licenses (top signals)</h3>")
        lines.append(
            f"    <p class=\"tile-caption\">Showing top {len(user_tiles)} of {len(user_licenses)} user license types "
            "(by seats used). Full list in the evidence below.</p>"
        )
        lines.append("    <div class=\"cards\">")
        for ul in user_tiles:
            total = ul.get("totalLicenses")
            used = ul.get("usedLicenses")
            css, note = utilization_meta(used, total)
            value = f"{used if used is not None else '?'} / {total if total is not None else '?'} used"
            lines.append(_tile(css, str(ul.get("label") or "User license"), value, note))
        lines.append("    </div>")

    # Feature-license tiles (Service Cloud User, etc.): active-user counts. Service
    # Cloud is pinned first because it is the most common cloud question.
    def feature_rank(item: dict[str, Any]) -> tuple[int, int]:
        is_service = 1 if item.get("field") == "UserPermissionsSupportUser" else 0
        return (is_service, item.get("activeUsers") or 0)

    feature_tiles = sorted(feature_licenses, key=feature_rank, reverse=True)[:4]
    if feature_tiles:
        lines.append("    <h3>Feature license usage (top signals)</h3>")
        lines.append(
            "    <p class=\"tile-caption\">Active users per classic feature license. Purchased totals are not "
            "queryable - see Setup &gt; Company Information. Full list in the evidence below.</p>"
        )
        lines.append("    <div class=\"cards\">")
        for fl in feature_tiles:
            users = fl.get("activeUsers")
            value = "n/a" if users is None else f"{users} active"
            lines.append(_tile("status-blue", str(fl.get("label") or "Feature"), value, "feature license users"))
        lines.append("    </div>")

    # Single collapsible evidence block for everything.
    lines.append("    <details>")
    lines.append("      <summary>Cloud &amp; platform license evidence — user licenses, cloud permission set licenses &amp; feature flags</summary>")
    if user_licenses:
        lines.append("      <h4>User licenses (seats purchased vs used)</h4>")
        lines.append("      <ul>")
        for ul in user_licenses:
            idle = ul.get("idleLicenses")
            idle_text = f"<code>{idle}</code> idle" if idle is not None else "idle n/a"
            lines.append(
                f"        <li><code>{html.escape(str(ul.get('label')))}</code> "
                f"({html.escape(str(ul.get('status')))}): "
                f"<code>{ul.get('totalLicenses')}</code> total, "
                f"<code>{ul.get('usedLicenses')}</code> used, {idle_text}</li>"
            )
        lines.append("      </ul>")
    if cloud_psls:
        lines.append("      <h4>Cloud permission set licenses (sorted by idle seats)</h4>")
        lines.append("      <ul>")
        for psl in cloud_psls:
            idle = psl.get("idleLicenses")
            idle_text = f"<code>{idle}</code> idle" if idle is not None else "idle n/a"
            exp = psl.get("expirationDate")
            exp_text = f", expires <code>{html.escape(str(exp))}</code>" if exp else ""
            lines.append(
                f"        <li><code>{html.escape(str(psl.get('label')))}</code> "
                f"({html.escape(str(psl.get('status')))}): "
                f"<code>{psl.get('totalLicenses')}</code> total, "
                f"<code>{psl.get('usedLicenses')}</code> used, {idle_text}{exp_text}</li>"
            )
        lines.append("      </ul>")
    if feature_licenses:
        lines.append("      <h4>Feature licenses (active users; purchased totals in Company Information)</h4>")
        lines.append("      <ul>")
        for fl in feature_licenses:
            if fl.get("error"):
                lines.append(f"        <li><code>{html.escape(str(fl.get('label')))}</code>: query error: <code>{html.escape(str(fl['error']))}</code></li>")
                continue
            lines.append(
                f"        <li><code>{html.escape(str(fl.get('label')))}</code>: "
                f"<code>{fl.get('activeUsers')}</code> active users "
                f"(<code>{html.escape(str(fl.get('field')))}</code>)</li>"
            )
        lines.append("      </ul>")
    lines.append("    </details>")
    return lines


def _consumption_label_units(row: dict[str, Any]) -> tuple[str, str]:
    """Derive a (label, units) pair from a Data Cloud usage-event row, defensively
    handling column-name variation across orgs/API versions."""
    rtype = row.get("ResourceType")
    rname = row.get("ResourceAPIName")
    units = row.get("UnitsConsumed")
    if units is None:
        for key, value in row.items():
            if "unit" in key.lower():
                units = value
                break
    label_parts = [str(x) for x in (rtype, rname) if x not in (None, "")]
    if not label_parts:
        label_parts = [f"{k}={v}" for k, v in row.items() if "unit" not in k.lower()]
    label = " · ".join(label_parts) or "usage"
    units_int = _as_int(units)
    units_text = f"{units_int:,}" if units_int is not None else str(units)
    return label, units_text


def build_usage_section(usage_wallet: dict[str, Any]) -> list[str]:
    """Render the standalone 'Usage & Digital Wallet' top-level section: tiles for
    the top usage-based credit buckets (Data Cloud / Flex first), a near-real-time
    Data Cloud consumption block (Tier 2), plus a collapsible entitlement evidence
    block."""
    entitlements = usage_wallet.get("entitlements", [])
    totals = usage_wallet.get("totals", {})
    count = totals.get("entitlementCount", len(entitlements))
    in_use = totals.get("inUseCount", 0)
    near_capacity = totals.get("nearCapacityCount", 0)

    lines: list[str] = [
        "    <h1 class=\"licensing-title\">Usage &amp; Digital Wallet</h1>",
        "    <p class=\"report-meta\">"
        f"<code>{count}</code> usage-based entitlements &middot; "
        f"<code>{in_use}</code> in use &middot; "
        f"<code>{near_capacity}</code> within 80% of capacity. "
        "Buckets reset per their frequency; near-real-time credit burn (Data Cloud / "
        "Flex) from the Data Cloud usage DLO is shown below when available.</p>",
    ]

    usage_tiles = select_usage_tiles(entitlements)
    if usage_tiles:
        lines.append("    <h3>Usage credits &amp; capacity (top signals)</h3>")
        lines.append(
            f"    <p class=\"tile-caption\">Showing top {len(usage_tiles)} of {count} usage entitlements "
            "(Data Cloud and Flex credits first, then highest utilization). Full list in the evidence below.</p>"
        )
        lines.append("    <div class=\"cards\">")
        for ent in usage_tiles:
            label = str(ent.get("label") or ent.get("setting") or "Entitlement")
            allowed = ent.get("amountAllowed")
            used = ent.get("amountUsed")
            frequency = ent.get("frequency") or ""
            if used is not None:
                css, note = utilization_meta(used, allowed)
                value = f"{used} / {allowed if allowed is not None else '?'} used"
                subvalue = f"{note} · {frequency}".strip(" ·")
            else:
                css = "status-blue"
                value = f"{allowed if allowed is not None else '?'} capacity"
                subvalue = f"not metered · {frequency}".strip(" ·")
            lines.append(_tile(css, label, value, subvalue))
        lines.append("    </div>")

    # --- Tier 2: near-real-time consumption from the Data Cloud usage DLO ---
    consumption = usage_wallet.get("dataCloudConsumption") or {}
    c_status = consumption.get("status")
    if c_status and c_status != "not_attempted":
        lines.append("    <h3>Near-real-time consumption (Data Cloud)</h3>")
        if c_status == "success":
            rows = consumption.get("rows", [])
            if rows:
                lines.append(
                    f"    <p class=\"tile-caption\">Pending usage from <code>TenantEnrichedUsageEvent</code> "
                    f"(top {min(len(rows), 15)} of {len(rows)} resources by units consumed). "
                    "Pending data may differ from the settled monthly statement.</p>"
                )
                lines.append("    <details>")
                lines.append("      <summary>Consumption by resource (Data Cloud usage events)</summary>")
                lines.append("      <ul>")
                for row in rows[:15]:
                    label, units = _consumption_label_units(row)
                    lines.append(
                        f"        <li><code>{html.escape(label)}</code>: "
                        f"<code>{html.escape(units)}</code> units consumed</li>"
                    )
                lines.append("      </ul>")
                lines.append("    </details>")
            else:
                lines.append("    <p class=\"tile-caption\">Data Cloud usage query returned no rows.</p>")
        else:
            lines.append(
                f"    <p class=\"tile-caption\">Not available (<code>{html.escape(str(c_status))}</code>). "
                "Add the <code>TenantEnrichedUsageEvent</code> DLO to a Data Space (Setup &gt; Data Cloud &gt; "
                "Data Spaces) to enable near-real-time credit burn.</p>"
            )

    lines.append("    <details>")
    lines.append("      <summary>Usage &amp; Digital Wallet evidence — all usage entitlements</summary>")
    lines.append("      <ul>")
    for ent in entitlements:
        used = ent.get("amountUsed")
        used_text = "not metered" if used is None else f"<code>{used}</code> used"
        frequency = html.escape(str(ent.get("frequency") or "n/a"))
        period = ""
        if ent.get("startDate") or ent.get("endDate"):
            period = f", period <code>{html.escape(str(ent.get('startDate')))}</code>&ndash;<code>{html.escape(str(ent.get('endDate')))}</code>"
        rollover = " · rollover" if ent.get("hasRollover") else ""
        lines.append(
            f"        <li><code>{html.escape(str(ent.get('label') or ent.get('setting')))}</code>: "
            f"{used_text} of <code>{ent.get('amountAllowed')}</code> ({frequency}{rollover}){period}</li>"
        )
    lines.append("      </ul>")
    lines.append("    </details>")
    return lines


def build_html_report(summary: dict[str, Any], markdown_text: str) -> str:
    assessment = usage_assessment(summary["featureSignals"])
    title_match = re.search(r"^#\s+(.+)$", markdown_text, flags=re.MULTILINE)
    title = title_match.group(1).strip() if title_match else "Salesforce AI Inventory"
    body_markdown = markdown_text.split("## Metadata validation", 1)
    body_markdown_text = "## Metadata validation" + body_markdown[1] if len(body_markdown) == 2 else markdown_text
    body_markdown_text = re.sub(r"\n## Settings\n.*?(?=\n## Runtime evidence\n)", "\n", body_markdown_text, flags=re.DOTALL)
    license_usage = summary.get("licenseUsage")
    license_enabled = bool(license_usage and license_usage.get("status") == "success")
    cloud_licenses = summary.get("cloudLicenses")
    cloud_enabled = bool(cloud_licenses and cloud_licenses.get("status") == "success")
    usage_wallet = summary.get("usageWallet")
    usage_enabled = bool(usage_wallet and usage_wallet.get("status") == "success")

    # Carve the body markdown into groups so each renders inside its own
    # collapsible/tiled section: collection (metadata + retrieved + runtime),
    # AI audit trail, license & provisioning, cloud & platform licenses, and the
    # standalone usage & digital wallet section (last in document order).
    usage_split = body_markdown_text.split("\n# Usage & Digital Wallet", 1)
    pre_usage_md = usage_split[0]
    usage_leftover_md = ("# Usage & Digital Wallet" + usage_split[1]) if len(usage_split) == 2 else ""

    cloud_split = pre_usage_md.split("\n## Cloud & Platform Licenses", 1)
    pre_cloud_md = cloud_split[0]
    cloud_leftover_md = ("## Cloud & Platform Licenses" + cloud_split[1]) if len(cloud_split) == 2 else ""

    lic_split = pre_cloud_md.split("\n# Licensing & Provisioning", 1)
    pre_license_md = lic_split[0]
    license_leftover_md = ("# Licensing & Provisioning" + lic_split[1]) if len(lic_split) == 2 else ""

    audit_split = pre_license_md.split("\n## AI Audit Trail", 1)
    collection_md = audit_split[0]
    audit_md = ("## AI Audit Trail" + audit_split[1]) if len(audit_split) == 2 else ""

    collection_html = markdown_to_html(collection_md) if collection_md.strip() else ""
    audit_html = markdown_to_html(audit_md) if audit_md.strip() else ""
    agentforce = summary.get("agentforce", {})
    agentforce_on = bool(agentforce.get("enabled"))
    agentforce_tile_class = "status-green" if agentforce_on else "status-red"
    agentforce_tile_text = "Agentforce On" if agentforce_on else "Agentforce Off"
    all_settings = summary["retrieved"].get("settings", {})
    einstein_gpt_settings = all_settings.get("EinsteinGpt", {})
    einstein_ai_settings = all_settings.get("EinsteinAI", {})

    executive_bullets = [
        f"<li>Overall usage rating: {html.escape(assessment['color'])} <code>{html.escape(assessment['label'])}</code> at "
        f"<code>{assessment['percentage']}%</code> (<code>{assessment['inUseCount']}</code> of <code>{assessment['totalCount']}</code> monitored capabilities currently in use)</li>",
        f"<li>Features configured: <code>{assessment['configuredCount']}</code> of <code>{assessment['totalCount']}</code></li>",
        f"<li>Summary: {html.escape(assessment['color'])} The org is currently using <code>{assessment['inUseCount']}</code> of "
        f"<code>{assessment['totalCount']}</code> AI observability/testing capabilities that this audit looked for.</li>",
    ]

    signal_cards: list[str] = []
    signal_bullets: list[str] = []
    for feature_name, signal in summary["featureSignals"].items():
        card_class = "status-green" if signal["inUse"] else ("status-yellow" if signal["configured"] else "status-red")
        signal_bullets.append(
            f"<li><code>{html.escape(feature_name)}</code> configured {signal_icon(signal['configured'])} ; "
            f"in use {signal_icon(signal['inUse'])} ; evidence: {html.escape(signal['evidence'])}</li>"
        )
        signal_cards.append(
            "\n".join(
                [
                    f"<div class=\"card signal-card {card_class}\">",
                    f"  <div class=\"card-label\">{html.escape(feature_name)}</div>",
                    f"  <div class=\"card-value\">configured {signal_icon(signal['configured'])}</div>",
                    f"  <div class=\"card-subvalue\">in use {signal_icon(signal['inUse'])}</div>",
                    "</div>",
                ]
            )
        )

    exec_cards = [
        "\n".join(
            [
                f"<div class=\"card hero-card {assessment_color_class(assessment['label'])}\">",
                "  <div class=\"card-label\">Overall usage rating</div>",
                f"  <div class=\"card-value\">{html.escape(assessment['color'])} {html.escape(assessment['label'])}</div>",
                f"  <div class=\"card-subvalue\">{assessment['percentage']}% ({assessment['inUseCount']} of {assessment['totalCount']} in use)</div>",
                "</div>",
            ]
        ),
        "\n".join(
            [
                f"<div class=\"card {count_color_class(assessment['configuredCount'], assessment['totalCount'])}\">",
                "  <div class=\"card-label\">Features configured</div>",
                f"  <div class=\"card-value\">{assessment['configuredCount']} / {assessment['totalCount']}</div>",
                "  <div class=\"card-subvalue\">Configuration signals found in the org</div>",
                "</div>",
            ]
        ),
        "\n".join(
            [
                f"<div class=\"card {count_color_class(assessment['inUseCount'], assessment['totalCount'])}\">",
                "  <div class=\"card-label\">Features in use</div>",
                f"  <div class=\"card-value\">{assessment['inUseCount']} / {assessment['totalCount']}</div>",
                "  <div class=\"card-subvalue\">Capabilities with runtime or usage evidence</div>",
                "</div>",
            ]
        ),
    ]

    provider_cards_html = []
    for card in provider_model_cards(einstein_gpt_settings):
        provider_cards_html.append(
            "\n".join(
                [
                    f"<div class=\"card model-card {card['className']}\">",
                    f"  <div class=\"card-label\">{html.escape(str(card['label']))}</div>",
                    f"  <div class=\"card-value\">{html.escape(str(card['statusLabel']))}</div>",
                    f"  <div class=\"card-subvalue\">{'✅ available for use' if card['enabled'] else '❌ disabled in EinsteinGpt settings'}</div>",
                    "</div>",
                ]
            )
        )
    settings_bullets: list[str] = []
    for key, value in sorted(einstein_gpt_settings.items()):
        settings_bullets.append(f"<li><code>EinsteinGpt.{html.escape(key)}</code> = <code>{html.escape(value)}</code></li>")
    for key, value in sorted(einstein_ai_settings.items()):
        settings_bullets.append(f"<li><code>EinsteinAI.{html.escape(key)}</code> = <code>{html.escape(value)}</code></li>")

    exec_section: list[str] = []
    model_section: list[str] = []
    if agentforce_on:
        exec_section = [
            "    <h2>Executive Summary</h2>",
            "    <div class=\"cards\">",
            *exec_cards,
            "    </div>",
            "    <details>",
            "      <summary>Executive Summary details</summary>",
            "      <ul>",
            *executive_bullets,
            "      </ul>",
            "    </details>",
        ]
        model_section = [
            "    <details class=\"model-section\">",
            "      <summary><span class=\"model-title\">Default Model Availability</span></summary>",
            "      <div class=\"model-cards\">",
            *provider_cards_html,
            "      </div>",
            "      <details>",
            "        <summary>Default Model Availability details</summary>",
            "        <ul>",
            *settings_bullets,
            "        </ul>",
            "      </details>",
            "    </details>",
        ]

    collection_section: list[str] = []
    if collection_html:
        collection_section = [
            "    <details>",
            "      <summary>Collection details — metadata validation, retrieved findings &amp; runtime evidence</summary>",
            collection_html,
            "    </details>",
        ]

    audit_section: list[str] = []
    if audit_html:
        audit_section = [
            "    <details>",
            "      <summary>AI Audit Trail</summary>",
            audit_html,
            "    </details>",
        ]

    license_section: list[str] = []
    if license_enabled:
        license_section = build_license_section(license_usage)
    elif license_leftover_md.strip():
        license_section = [markdown_to_html(license_leftover_md)]

    cloud_section: list[str] = []
    if cloud_enabled:
        cloud_section = build_cloud_license_section(cloud_licenses)
    elif cloud_leftover_md.strip():
        cloud_section = [markdown_to_html(cloud_leftover_md)]

    usage_section: list[str] = []
    if usage_enabled:
        usage_section = build_usage_section(usage_wallet)
    elif usage_leftover_md.strip():
        usage_section = [markdown_to_html(usage_leftover_md)]

    # One top-level header grouping the Agentforce and Cloud & Platform peers.
    licensing_header: list[str] = []
    if license_section or cloud_section:
        licensing_header = ["    <h1 class=\"licensing-title\">Licensing &amp; Provisioning</h1>"]

    return "\n".join(
        [
            "<!doctype html>",
            "<html lang=\"en\">",
            "<head>",
            "  <meta charset=\"utf-8\">",
            f"  <title>{html.escape(title)}</title>",
            "  <style>",
            "    body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 40px auto; max-width: 1120px; line-height: 1.5; color: #1f2937; padding: 0 20px; background: #f8fafc; }",
            "    .page { background: #ffffff; border-radius: 18px; padding: 28px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08); }",
            "    pre { background: #f3f4f6; padding: 12px; overflow-x: auto; border-radius: 8px; }",
            "    code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }",
            "    h1, h2, h3 { color: #111827; }",
            "    ul { padding-left: 22px; }",
            "    .report-meta { margin-bottom: 20px; color: #334155; }",
            "    .report-meta code { color: #0f172a; }",
            "    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; margin: 20px 0 28px; }",
            "    .model-cards { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; margin: 20px 0 28px; }",
            "    .card { border-radius: 14px; padding: 18px; border: 1px solid transparent; }",
            "    .card-label { font-size: 0.92rem; font-weight: 600; color: #475569; margin-bottom: 6px; }",
            "    .card-value { font-size: 1.55rem; font-weight: 700; color: #0f172a; }",
            "    .card-subvalue { font-size: 0.95rem; color: #334155; margin-top: 6px; }",
            "    .hero-card { grid-column: span 1; }",
            "    .agentforce-tile { text-align: center; font-size: 1.4rem; font-weight: 700; padding: 16px; border-radius: 14px; border: 1px solid transparent; margin: 8px 0 24px; }",
            "    .tile-caption { font-size: 0.85rem; color: #64748b; margin: 4px 0 12px; }",
            "    .licensing-title { margin-top: 36px; padding-bottom: 6px; border-bottom: 2px solid #e2e8f0; }",
            "    .signal-title { margin-top: 10px; margin-bottom: 8px; }",
            "    .model-title { margin-top: 10px; margin-bottom: 8px; }",
            "    details { margin: 8px 0 24px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 10px 14px; }",
            "    details summary { cursor: pointer; font-weight: 600; color: #334155; }",
            "    details ul { margin-top: 10px; }",
            "    .status-green { background: #ecfdf5; border-color: #86efac; }",
            "    .status-yellow { background: #fffbeb; border-color: #fcd34d; }",
            "    .status-red { background: #fef2f2; border-color: #fca5a5; }",
            "    .status-blue { background: #eff6ff; border-color: #93c5fd; }",
            "    .status-gray { background: #f8fafc; border-color: #cbd5e1; }",
            "    .body-content { margin-top: 28px; }",
            "    @media (max-width: 980px) { .model-cards { grid-template-columns: repeat(2, minmax(0, 1fr)); } }",
            "    @media (max-width: 640px) { .model-cards { grid-template-columns: 1fr; } }",
            "  </style>",
            "</head>",
            "<body>",
            "  <div class=\"page\">",
            f"    <h1>{html.escape(title)}</h1>",
            "    <div class=\"report-meta\">",
            f"      <div>Target org: <code>{html.escape(str(summary['targetOrg']))}</code></div>",
            f"      <div>Generated at: <code>{html.escape(str(summary['generatedAt']))}</code></div>",
            "    </div>",
            f"    <div class=\"agentforce-tile {agentforce_tile_class}\">{html.escape(agentforce_tile_text)}</div>",
            *exec_section,
            "    <h2 class=\"signal-title\">Feature Signals</h2>",
            "    <div class=\"cards\">",
            *signal_cards,
            "    </div>",
            "    <details>",
            "      <summary>Feature Signal details</summary>",
            "      <ul>",
            *signal_bullets,
            "      </ul>",
            "    </details>",
            *model_section,
            "    <div class=\"body-content\">",
            *collection_section,
            *audit_section,
            *licensing_header,
            *license_section,
            *cloud_section,
            *usage_section,
            "    </div>",
            "  </div>",
            "</body>",
            "</html>",
        ]
    ) + "\n"


def write_html_report(summary: dict[str, Any], markdown_path: Path, html_path: Path) -> None:
    markdown_text = markdown_path.read_text(encoding="utf-8")
    html_text = build_html_report(summary, markdown_text)
    write_text(html_path, html_text)


# --- Minimal, dependency-free .xlsx writer (stdlib zipfile + Office XML) --------
# Excel workbooks are just a zip of XML parts. Writing them by hand (rather than
# depending on openpyxl/xlsxwriter) keeps the tool runnable on any machine with
# only the Python standard library, matching how the rest of this project avoids
# external dependencies. Text is written as inline strings; numbers as numeric
# cells; booleans as Yes/No so the sheet reads cleanly.
def _xlsx_col_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _xlsx_escape(value: Any) -> str:
    text = "".join(ch for ch in str(value) if ch in "\t\n\r" or ord(ch) >= 32)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _xlsx_attr(value: Any) -> str:
    return _xlsx_escape(value).replace('"', "&quot;")


def _xlsx_cell(ref: str, value: Any) -> str:
    if value is None or value == "":
        return f'<c r="{ref}"/>'
    if isinstance(value, bool):
        return f'<c r="{ref}" t="inlineStr"><is><t>{"Yes" if value else "No"}</t></is></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"><v>{value}</v></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{_xlsx_escape(value)}</t></is></c>'


def _xlsx_sheet_xml(rows: list[list[Any]]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
    ]
    for r_idx, row in enumerate(rows, start=1):
        cells = "".join(
            _xlsx_cell(f"{_xlsx_col_letter(c_idx)}{r_idx}", value)
            for c_idx, value in enumerate(row)
        )
        parts.append(f'<row r="{r_idx}">{cells}</row>')
    parts.append("</sheetData></worksheet>")
    return "".join(parts)


def _xlsx_sheet_name(name: str, used: set[str]) -> str:
    clean = re.sub(r"[\[\]:\*\?/\\]", " ", str(name)).strip() or "Sheet"
    clean = clean[:31]
    base = clean
    counter = 2
    while clean.lower() in used:
        suffix = f" {counter}"
        clean = base[: 31 - len(suffix)] + suffix
        counter += 1
    used.add(clean.lower())
    return clean


def write_xlsx(path: Path, sheets: list[tuple[str, list[list[Any]]]]) -> None:
    import zipfile

    path.parent.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    norm_sheets = [(_xlsx_sheet_name(name, used_names), rows) for name, rows in sheets] or [
        ("Sheet1", [[]])
    ]

    content_types = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    for i in range(1, len(norm_sheets) + 1):
        content_types.append(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    content_types.append("</Types>")

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )

    wb_sheets = "".join(
        f'<sheet name="{_xlsx_attr(name)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (name, _rows) in enumerate(norm_sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )

    wb_rels_items = "".join(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(norm_sheets) + 1)
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{wb_rels_items}</Relationships>"
    )

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "".join(content_types))
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        for i, (_name, rows) in enumerate(norm_sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", _xlsx_sheet_xml(rows))


def _pct_used(used: Any, total: Any) -> Any:
    used_int = _as_int(used)
    total_int = _as_int(total)
    if total_int in (None, 0) or used_int is None:
        return None
    return round(used_int / total_int * 100)


def build_workbook(summary: dict[str, Any]) -> list[tuple[str, list[list[Any]]]]:
    """Turn the audit summary into a list of (sheet name, rows) for the workbook.
    Mirrors the report sections so the spreadsheet is analysis-ready."""
    sheets: list[tuple[str, list[list[Any]]]] = []
    agentforce = summary.get("agentforce", {})

    summ_rows: list[list[Any]] = [["Field", "Value"]]
    summ_rows.append(["Target org", summary.get("targetOrg")])
    summ_rows.append(["Generated at", summary.get("generatedAt")])
    summ_rows.append(["Agentforce enabled", bool(agentforce.get("enabled"))])
    summ_rows.append(["EinsteinGpt.enableEinsteinGptPlatform", agentforce.get("value")])
    feature_signals = summary.get("featureSignals") or {}
    if feature_signals:
        assessment = usage_assessment(feature_signals)
        summ_rows.append(["Overall usage rating", assessment["label"]])
        summ_rows.append(["Usage percentage", assessment["percentage"]])
        summ_rows.append(["Features configured", f"{assessment['configuredCount']} of {assessment['totalCount']}"])
        summ_rows.append(["Features in use", f"{assessment['inUseCount']} of {assessment['totalCount']}"])
    if summary.get("status"):
        summ_rows.append(["Run status", summary.get("status")])
    sheets.append(("Summary", summ_rows))

    if feature_signals:
        rows: list[list[Any]] = [["Feature", "Configured", "In use", "Evidence"]]
        for name, signal in feature_signals.items():
            rows.append([name, bool(signal.get("configured")), bool(signal.get("inUse")), signal.get("evidence")])
        sheets.append(("Feature Signals", rows))

    license_usage = summary.get("licenseUsage") or {}
    features = license_usage.get("permissionSetLicenses") or []

    def license_rows(group: str) -> list[list[Any]]:
        rows = [["License", "Key", "Status", "Total", "Used", "Idle", "% Used", "Expiration"]]
        for feature in features:
            is_agentforce = feature.get("group") == "agentforce"
            if group == "agentforce" and not is_agentforce:
                continue
            if group == "einstein" and is_agentforce:
                continue
            rows.append(
                [
                    feature.get("label"), feature.get("key"), feature.get("status"),
                    feature.get("totalLicenses"), feature.get("usedLicenses"), feature.get("idleLicenses"),
                    _pct_used(feature.get("usedLicenses"), feature.get("totalLicenses")),
                    feature.get("expirationDate"),
                ]
            )
        return rows

    if any(f.get("group") == "agentforce" for f in features):
        sheets.append(("Agentforce Licenses", license_rows("agentforce")))
    if any(f.get("group") != "agentforce" for f in features):
        sheets.append(("Einstein Licenses", license_rows("einstein")))

    cross_check = license_usage.get("provisioningCrossCheck") or []
    if cross_check:
        rows = [["Feature", "License Key", "Licenses Used", "Provisioned via PS", "Match?", "Enabling Permission Sets"]]
        for entry in cross_check:
            if entry.get("status") == "license_not_present":
                match = "license not present"
            elif entry.get("error"):
                match = f"error: {entry.get('error')}"
            else:
                match = "match" if not entry.get("diverges") else "DIVERGES"
            rows.append(
                [
                    entry.get("feature"), entry.get("licenseKey"), entry.get("usedLicenses"),
                    entry.get("provisionedViaPermissionSet"), match,
                    ", ".join(entry.get("enablingPermissionSets") or []),
                ]
            )
        sheets.append(("Provisioning", rows))

    cloud = summary.get("cloudLicenses") or {}
    user_licenses = cloud.get("userLicenses") or []
    if user_licenses:
        rows = [["License", "Status", "Total", "Used", "Idle", "% Used"]]
        for ul in user_licenses:
            rows.append(
                [
                    ul.get("label"), ul.get("status"), ul.get("totalLicenses"), ul.get("usedLicenses"),
                    ul.get("idleLicenses"), _pct_used(ul.get("usedLicenses"), ul.get("totalLicenses")),
                ]
            )
        sheets.append(("Cloud User Licenses", rows))

    cloud_psls = cloud.get("cloudPermissionSetLicenses") or []
    if cloud_psls:
        rows = [["License", "Status", "Total", "Used", "Idle", "% Used", "Expiration"]]
        for psl in cloud_psls:
            rows.append(
                [
                    psl.get("label"), psl.get("status"), psl.get("totalLicenses"), psl.get("usedLicenses"),
                    psl.get("idleLicenses"), _pct_used(psl.get("usedLicenses"), psl.get("totalLicenses")),
                    psl.get("expirationDate"),
                ]
            )
        sheets.append(("Cloud PSLs", rows))

    feature_licenses = cloud.get("featureLicenses") or []
    if feature_licenses:
        rows = [["Feature", "Field", "Active Users"]]
        for fl in feature_licenses:
            rows.append([fl.get("label"), fl.get("field"), fl.get("error") or fl.get("activeUsers")])
        sheets.append(("Cloud Feature Licenses", rows))

    usage = summary.get("usageWallet") or {}
    entitlements = usage.get("entitlements") or []
    if entitlements:
        rows = [["Entitlement", "Setting", "Used", "Allowed", "% Used", "Frequency", "Rollover", "Start", "End"]]
        for ent in entitlements:
            rows.append(
                [
                    ent.get("label"), ent.get("setting"), ent.get("amountUsed"), ent.get("amountAllowed"),
                    _pct_used(ent.get("amountUsed"), ent.get("amountAllowed")), ent.get("frequency"),
                    bool(ent.get("hasRollover")), ent.get("startDate"), ent.get("endDate"),
                ]
            )
        sheets.append(("Usage and Wallet", rows))

    consumption = usage.get("dataCloudConsumption") or {}
    if consumption.get("status") == "success" and consumption.get("rows"):
        dc_rows = consumption["rows"]
        columns: list[str] = []
        for row in dc_rows:
            for key in row.keys():
                if key not in columns:
                    columns.append(key)
        rows = [columns]
        for row in dc_rows:
            rows.append([row.get(col) for col in columns])
        sheets.append(("Wallet Consumption DC", rows))

    audit = (summary.get("runtimeEvidence") or {}).get("aiAuditTrail") or {}
    records = audit.get("records") or []
    if records:
        rows = [["Timestamp", "Request Id", "Prompt"]]
        for record in records[:50]:
            timestamp = record.get("CreatedDate__c") or record.get("SystemModstamp__c")
            prompt = strip_html(str(record.get("prompt__c", ""))).replace("\n", " ").strip()
            rows.append([timestamp, record.get("gatewayRequestId__c"), prompt])
        sheets.append(("AI Audit Trail", rows))

    return sheets


def write_xlsx_report(summary: dict[str, Any], xlsx_path: Path) -> None:
    write_xlsx(xlsx_path, build_workbook(summary))


def build_agentforce_off_markdown(summary: dict[str, Any]) -> str:
    agentforce = summary.get("agentforce", {})
    return (
        "\n".join(
            [
                "# Salesforce AI Audit Report",
                "",
                f"- Target org: `{summary['targetOrg']}`",
                f"- Generated at: `{summary['generatedAt']}`",
                f"- Platform status: **Agentforce Off** (`EinsteinGpt.enableEinsteinGptPlatform` = `{agentforce.get('value')}`)",
                "",
                "Agentforce is turned off in this org, so AI signals are not present. "
                "No further data was collected.",
            ]
        )
        + "\n"
    )


def build_agentforce_off_html(summary: dict[str, Any]) -> str:
    agentforce = summary.get("agentforce", {})
    title = "Salesforce AI Audit Report"
    return (
        "\n".join(
            [
                "<!doctype html>",
                "<html lang=\"en\">",
                "<head>",
                "  <meta charset=\"utf-8\">",
                f"  <title>{html.escape(title)}</title>",
                "  <style>",
                "    body { font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 40px auto; max-width: 1120px; line-height: 1.5; color: #1f2937; padding: 0 20px; background: #f8fafc; }",
                "    .page { background: #ffffff; border-radius: 18px; padding: 28px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.08); }",
                "    code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }",
                "    h1 { color: #111827; }",
                "    .report-meta { margin-bottom: 20px; color: #334155; }",
                "    .report-meta code { color: #0f172a; }",
                "    .agentforce-tile { text-align: center; font-size: 1.4rem; font-weight: 700; padding: 16px; border-radius: 14px; border: 1px solid transparent; margin: 8px 0 24px; }",
                "    .status-red { background: #fef2f2; border-color: #fca5a5; }",
                "    .note { color: #334155; }",
                "  </style>",
                "</head>",
                "<body>",
                "  <div class=\"page\">",
                f"    <h1>{html.escape(title)}</h1>",
                "    <div class=\"report-meta\">",
                f"      <div>Target org: <code>{html.escape(str(summary['targetOrg']))}</code></div>",
                f"      <div>Generated at: <code>{html.escape(str(summary['generatedAt']))}</code></div>",
                "    </div>",
                "    <div class=\"agentforce-tile status-red\">Agentforce Off</div>",
                "    <p class=\"note\">Agentforce is turned off in this org "
                f"(<code>EinsteinGpt.enableEinsteinGptPlatform = {html.escape(str(agentforce.get('value')))}</code>). "
                "AI signals are not present, so no further data was collected.</p>",
                "  </div>",
                "</body>",
                "</html>",
            ]
        )
        + "\n"
    )


def open_report(path: Path) -> None:
    skip = os.environ.get("AI_AUDIT_SKIP_OPEN", "").strip()
    if skip and skip not in ("0", "false", "False"):
        log_step("Skipping auto-open (AI_AUDIT_SKIP_OPEN set)")
        return
    log_step("Opening HTML report")
    open_error = open_file(path)
    if open_error:
        log_step(f"Could not open HTML report automatically: {open_error}")


def open_file(path: Path) -> str | None:
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        elif os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc)


def feature_signals(summary: dict[str, Any], ai_audit: dict[str, Any]) -> dict[str, dict[str, Any]]:
    settings = summary["retrieved"].get("settings", {})
    einstein_ai = settings.get("EinsteinAI", {})
    observability_configured = any(
        bool_setting(einstein_ai.get(key))
        for key in (
            "enableAIFeedbackWithDC",
            "enableAgentHealthMonitoring",
            "enableAgentHealthMonitoringGA",
            "enablePBPromptPerformanceMetrics",
        )
    )
    testing_available = summary["metadataValidation"]["supportedTypes"].get("AiEvaluationDefinition", False)
    testing_in_use = summary["retrieved"].get("aiEvaluationCount", 0) > 0 or summary["runtimeEvidence"]["testingApi"].get("status") == "success"
    ai_audit_active = bool(ai_audit.get("success") and ai_audit.get("recordCount", 0) > 0)

    return {
        "observability": {
            "configured": observability_configured,
            "inUse": ai_audit_active or summary["runtimeEvidence"]["dataCloud"].get("tokenExchangeStatus") == "success",
            "evidence": "EinsteinAI observability/trust settings and AI audit evidence",
        },
        "testingCenter": {
            "configured": testing_available,
            "inUse": testing_in_use,
            "evidence": "AiEvaluationDefinition metadata availability and discovered tests",
        },
        "aiAuditTrail": {
            "configured": bool_setting(einstein_ai.get("enableAIFeedbackWithDC")),
            "inUse": ai_audit_active,
            "evidence": "Queryable GenAIGatewayRequest__dlm records",
        },
    }


def signal_icon(value: bool) -> str:
    return "✅" if value else "❌"


def usage_assessment(feature_signals: dict[str, dict[str, Any]]) -> dict[str, Any]:
    total = len(feature_signals)
    in_use = sum(1 for signal in feature_signals.values() if signal.get("inUse"))
    configured = sum(1 for signal in feature_signals.values() if signal.get("configured"))
    percentage = int(round((in_use / total) * 100)) if total else 0

    if total and in_use == total:
        color = "🟢"
        label = "Strong"
    elif in_use > 0:
        color = "🟡"
        label = "Partial"
    else:
        color = "🔴"
        label = "Low"

    return {
        "inUseCount": in_use,
        "configuredCount": configured,
        "totalCount": total,
        "percentage": percentage,
        "color": color,
        "label": label,
    }


def build_summary_markdown(summary: dict[str, Any]) -> str:
    assessment = usage_assessment(summary["featureSignals"])
    agentforce = summary.get("agentforce", {})
    agentforce_on = bool(agentforce.get("enabled"))
    agentforce_status = "Agentforce On" if agentforce_on else "Agentforce Off"
    lines = [
        "# Salesforce AI Audit Report",
        "",
        f"- Target org: `{summary['targetOrg']}`",
        f"- Generated at: `{summary['generatedAt']}`",
        f"- Platform status: **{agentforce_status}** (`EinsteinGpt.enableEinsteinGptPlatform` = `{agentforce.get('value')}`)",
        "",
    ]

    if agentforce_on:
        lines.extend(
            [
                "## Executive Summary",
                "",
                f"- Overall usage rating: {assessment['color']} `{assessment['label']}` at `{assessment['percentage']}%` "
                f"(`{assessment['inUseCount']}` of `{assessment['totalCount']}` monitored capabilities currently in use)",
                f"- Features configured: `{assessment['configuredCount']}` of `{assessment['totalCount']}`",
                f"- Summary: {assessment['color']} The org is currently using `{assessment['inUseCount']}` of "
                f"`{assessment['totalCount']}` AI observability/testing capabilities that this audit looked for.",
                "",
            ]
        )

    lines.extend(
        [
            "## Feature Signals",
            "",
        ]
    )

    for feature_name, signal in summary["featureSignals"].items():
        lines.append(
            f"- `{feature_name}` configured {signal_icon(signal['configured'])} ; "
            f"in use {signal_icon(signal['inUse'])} ; evidence: {signal['evidence']}"
        )

    lines.extend(
        [
            "",
        "## Metadata validation",
        "",
        ]
    )

    supported = summary["metadataValidation"]["supportedTypes"]
    lines.extend(f"- `{name}`: {'supported' if is_supported else 'not supported'}" for name, is_supported in sorted(supported.items()))

    lines.extend(
        [
            "",
            "## Retrieved findings",
            "",
            f"- Prompt templates retrieved: `{summary['retrieved']['promptTemplateCount']}`",
            f"- Prompt template activations retrieved: `{summary['retrieved']['promptActivationCount']}`",
            f"- Agent test definitions retrieved: `{summary['retrieved']['aiEvaluationCount']}`",
            f"- Agent prompt template references found: `{len(summary['retrieved']['agentMetadata']['promptTemplateReferences'])}`",
        ]
    )

    if agentforce_on:
        lines.extend(
            [
                "",
                "## Settings",
                "",
            ]
        )
        einstein_gpt = summary["retrieved"]["settings"].get("EinsteinGpt", {})
        einstein_ai = summary["retrieved"]["settings"].get("EinsteinAI", {})
        if einstein_gpt:
            for key, value in sorted(einstein_gpt.items()):
                lines.append(f"- `EinsteinGpt.{key}` = `{value}`")
        else:
            lines.append("- `EinsteinGpt` settings not retrieved")
        if einstein_ai:
            for key, value in sorted(einstein_ai.items()):
                lines.append(f"- `EinsteinAI.{key}` = `{value}`")
        else:
            lines.append("- `EinsteinAI` settings not retrieved or no fields returned")

    setup_audit = summary["runtimeEvidence"]["setupAudit"]
    lines.extend(
        [
            "",
            "## Runtime evidence",
            "",
            f"- Setup audit query: `{setup_audit['status']}`",
            f"- Data Cloud token exchange: `{summary['runtimeEvidence']['dataCloud']['tokenExchangeStatus']}`",
            f"- Testing API probe: `{summary['runtimeEvidence']['testingApi']['status']}`",
        ]
    )

    if summary["runtimeEvidence"]["dataCloud"]["queries"]:
        lines.append("- Data Cloud query results:")
        for query_name, query_status in sorted(summary["runtimeEvidence"]["dataCloud"]["queries"].items()):
            lines.append(f"  - `{query_name}`: `{query_status}`")

    ai_audit = summary["runtimeEvidence"].get("aiAuditTrail", {})
    lines.extend(["", "## AI Audit Trail", ""])
    lines.append(f"- Last 50 query: `{ai_audit.get('status', 'not_attempted')}`")
    if ai_audit.get("recordCount") is not None:
        lines.append(f"- Records returned: `{ai_audit.get('recordCount')}`")
    if ai_audit.get("records"):
        lines.append("")
        for record in ai_audit["records"][:50]:
            timestamp = record.get("CreatedDate__c") or record.get("SystemModstamp__c") or "unknown-time"
            prompt = strip_html(str(record.get("prompt__c", ""))).replace("\n", " ").strip()
            prompt = prompt[:180] + ("..." if len(prompt) > 180 else "")
            request_id = record.get("gatewayRequestId__c", "unknown-id")
            lines.append(f"- `{timestamp}` `{request_id}` {prompt}")
    elif ai_audit.get("error"):
        lines.append(f"- Error: `{ai_audit['error']}`")

    def _emit_license_subsection(
        title: str,
        feature_list: list[dict[str, Any]],
        cross_check: list[dict[str, Any]] | None,
    ) -> None:
        active_count = sum(1 for f in feature_list if (f.get("status") or "").lower() == "active")
        in_use_count = sum(1 for f in feature_list if (_as_int(f.get("usedLicenses")) or 0) > 0)
        near_capacity_count = sum(
            1
            for f in feature_list
            if _as_int(f.get("totalLicenses"))
            and _as_int(f.get("usedLicenses")) is not None
            and (_as_int(f.get("usedLicenses")) / _as_int(f.get("totalLicenses"))) >= 0.8
        )
        lines.extend(["", f"## {title}", ""])
        lines.append(
            f"- {title} feature licenses: `{len(feature_list)}` "
            f"(`{active_count}` active, `{in_use_count} of {len(feature_list)}` have seats assigned, "
            f"`{near_capacity_count}` within 80% of capacity)"
        )

        if cross_check:
            lines.extend(["", "### Provisioning cross-check (active users via permission set vs licenses used)", ""])
            for entry in cross_check:
                provisioned = entry.get("provisionedViaPermissionSet")
                used = entry.get("usedLicenses")
                if entry.get("error"):
                    lines.append(f"- `{entry['feature']}`: cross-check error: `{entry['error']}`")
                    continue
                if entry.get("status") == "license_not_present":
                    lines.append(f"- `{entry['feature']}`: license not present in this org")
                    continue
                flag = "match" if not entry.get("diverges") else "DIVERGES"
                lines.append(
                    f"- `{entry['feature']}`: provisioned via permission set = `{provisioned}` "
                    f"vs licenses used = `{used}` ({flag})"
                )
                enabling = entry.get("enablingPermissionSets") or []
                if enabling:
                    names = ", ".join("`" + name + "`" for name in enabling)
                    lines.append(f"- ↳ {entry['feature']} enabling permission sets ({len(enabling)}): {names}")
                else:
                    lines.append(f"- ↳ {entry['feature']}: no permission set is tied to this license (license-only assignment)")

        if feature_list:
            lines.extend(["", "### Feature licenses (sorted by idle seats)", ""])
            for feature in feature_list:
                idle = feature.get("idleLicenses")
                idle_text = f"`{idle}` idle" if idle is not None else "idle n/a"
                exp = feature.get("expirationDate")
                exp_text = f", expires `{exp}`" if exp else ""
                lines.append(
                    f"- `{feature.get('label')}` ({feature.get('status')}): "
                    f"`{feature.get('totalLicenses')}` total, `{feature.get('usedLicenses')}` used, "
                    f"{idle_text}{exp_text}"
                )

    license_usage = summary.get("licenseUsage")
    if license_usage:
        lines.extend(["", "# Licensing & Provisioning", ""])
        status = license_usage.get("status", "unknown")
        if status != "success":
            lines.extend(["", "## Agentforce", ""])
            lines.append(f"- License query status: `{status}`")
        else:
            all_features = license_usage.get("permissionSetLicenses", [])
            cross_check = license_usage.get("provisioningCrossCheck", [])
            agentforce_features = [f for f in all_features if f.get("group") == "agentforce"]
            einstein_features = [f for f in all_features if f.get("group") != "agentforce"]
            if agentforce_features:
                _emit_license_subsection("Agentforce", agentforce_features, cross_check)
            if einstein_features:
                _emit_license_subsection("Einstein", einstein_features, None)

    cloud_licenses = summary.get("cloudLicenses")
    if cloud_licenses:
        if not license_usage:
            lines.extend(["", "# Licensing & Provisioning", ""])
        lines.extend(["", "## Cloud & Platform Licenses", ""])
        status = cloud_licenses.get("status", "unknown")
        if status != "success":
            lines.append(f"- Cloud license query status: `{status}`")
        else:
            totals = cloud_licenses.get("totals", {})
            lines.append(
                f"- User licenses: `{totals.get('userLicenseCount', 0)}` types, "
                f"`{totals.get('usedSeats', 0)}` of `{totals.get('totalSeats', 0)}` seats used"
            )

            user_licenses = cloud_licenses.get("userLicenses", [])
            if user_licenses:
                lines.extend(["", "### User licenses (seats purchased vs used)", ""])
                for ul in user_licenses:
                    idle = ul.get("idleLicenses")
                    idle_text = f"`{idle}` idle" if idle is not None else "idle n/a"
                    lines.append(
                        f"- `{ul.get('label')}` ({ul.get('status')}): "
                        f"`{ul.get('totalLicenses')}` total, `{ul.get('usedLicenses')}` used, {idle_text}"
                    )

            cloud_psls = cloud_licenses.get("cloudPermissionSetLicenses", [])
            if cloud_psls:
                lines.extend(["", "### Cloud permission set licenses (sorted by idle seats)", ""])
                for psl in cloud_psls:
                    idle = psl.get("idleLicenses")
                    idle_text = f"`{idle}` idle" if idle is not None else "idle n/a"
                    exp = psl.get("expirationDate")
                    exp_text = f", expires `{exp}`" if exp else ""
                    lines.append(
                        f"- `{psl.get('label')}` ({psl.get('status')}): "
                        f"`{psl.get('totalLicenses')}` total, `{psl.get('usedLicenses')}` used, "
                        f"{idle_text}{exp_text}"
                    )

            feature_licenses = cloud_licenses.get("featureLicenses", [])
            if feature_licenses:
                lines.extend(["", "### Feature licenses (active users; purchased totals are in Company Information)", ""])
                for fl in feature_licenses:
                    if fl.get("error"):
                        lines.append(f"- `{fl.get('label')}`: query error: `{fl['error']}`")
                        continue
                    lines.append(f"- `{fl.get('label')}`: `{fl.get('activeUsers')}` active users")

    usage_wallet = summary.get("usageWallet")
    if usage_wallet:
        lines.extend(["", "# Usage & Digital Wallet", ""])
        status = usage_wallet.get("status", "unknown")
        if status != "success":
            lines.append(f"- Usage entitlement query status: `{status}`")
        else:
            totals = usage_wallet.get("totals", {})
            entitlements = usage_wallet.get("entitlements", [])
            lines.append(
                f"- Usage-based entitlements: `{totals.get('entitlementCount', len(entitlements))}` "
                f"(`{totals.get('inUseCount', 0)}` in use, "
                f"`{totals.get('nearCapacityCount', 0)}` within 80% of capacity)"
            )
            if entitlements:
                lines.extend(["", "### Usage entitlements (credits & capacity)", ""])
                for ent in entitlements:
                    used = ent.get("amountUsed")
                    used_text = "not metered" if used is None else f"{used} used"
                    rollover = ", rollover" if ent.get("hasRollover") else ""
                    lines.append(
                        f"- `{ent.get('label') or ent.get('setting')}`: "
                        f"{used_text} of `{ent.get('amountAllowed')}` ({ent.get('frequency')}{rollover})"
                    )

            consumption = usage_wallet.get("dataCloudConsumption") or {}
            c_status = consumption.get("status")
            if c_status and c_status != "not_attempted":
                lines.extend(["", "### Near-real-time consumption (Data Cloud)", ""])
                if c_status == "success":
                    rows = consumption.get("rows", [])
                    if rows:
                        lines.append(
                            f"- Source: `TenantEnrichedUsageEvent` (pending usage; top {min(len(rows), 15)} of "
                            f"{len(rows)} resources by units consumed)"
                        )
                        for row in rows[:15]:
                            label, units = _consumption_label_units(row)
                            lines.append(f"- `{label}`: `{units}` units consumed")
                    else:
                        lines.append("- Data Cloud usage query returned no rows")
                else:
                    lines.append(
                        f"- Not available (`{c_status}`). Add the `TenantEnrichedUsageEvent` DLO to a Data Space "
                        "to enable near-real-time credit burn."
                    )

    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one-org Salesforce AI discovery.")
    parser.add_argument(
        "target_org",
        nargs="?",
        default=None,
        help="Salesforce org alias or username. If omitted, use your Salesforce CLI default org.",
    )
    parser.add_argument(
        "--target-org",
        dest="target_org_flag",
        default=None,
        help="Salesforce org alias or username. Overrides the positional value when both are provided.",
    )
    parser.add_argument("--dataspace", default=None, help="Optional Data Cloud dataspace for query-sql calls.")
    args = parser.parse_args()
    target_org = args.target_org_flag or args.target_org

    stamp = utc_stamp()
    run_dir = ARTIFACTS_DIR / stamp
    retrieved_dir = run_dir / "retrieved"
    reports_dir = run_dir / "reports"
    raw_dir = run_dir / "raw"
    run_dir.mkdir(parents=True, exist_ok=True)

    summary: dict[str, Any] = {
        "generatedAt": stamp,
        "targetOrg": target_org or "(default org)",
        "metadataValidation": {},
        "retrieved": {},
        "featureSignals": {},
        "runtimeEvidence": {},
    }

    log_step("Resolving org connection details")
    org_display = run_json(
        ["sf", "org", "display", *sf_target_args(target_org)],
        spinner_message="Resolving org connection details",
    )
    core_instance_url = org_display["result"]["instanceUrl"]
    core_access_token = org_display["result"]["accessToken"]
    core_api_version = org_display["result"]["apiVersion"]
    summary["targetOrg"] = org_display["result"].get("alias") or org_display["result"].get("username") or summary["targetOrg"]

    # Initial validation: confirm the Einstein / Agentforce platform is turned on
    # before doing any further (and signal-dependent) collection.
    log_step("Retrieving AI settings metadata")
    settings_retrieve = retrieve_manifest(
        target_org,
        MANIFEST_DIR / "ai-settings" / "package.xml",
        retrieved_dir / "ai-settings",
        core_api_version,
        spinner_message="Retrieving AI settings metadata",
    )
    write_json(raw_dir / "retrieve-ai-settings.json", settings_retrieve)
    parsed_settings = parse_settings(retrieved_dir / "ai-settings") if settings_retrieve["success"] else {}

    einstein_gpt_settings = parsed_settings.get("EinsteinGpt", {})
    einstein_platform_value = einstein_gpt_settings.get("enableEinsteinGptPlatform")
    einstein_on = bool_setting(einstein_platform_value)
    summary["agentforce"] = {
        "enabled": einstein_on,
        "field": "EinsteinGpt.enableEinsteinGptPlatform",
        "value": einstein_platform_value,
    }

    if not einstein_on:
        log_step("Einstein/Agentforce platform is OFF - stopping; no further collection")
        summary["status"] = "skipped: Agentforce off"
        log_step("Writing summary report")
        write_json(reports_dir / "summary.json", summary)
        markdown_path = reports_dir / "summary.md"
        html_path = reports_dir / "summary.html"
        xlsx_path = reports_dir / "summary.xlsx"
        write_text(markdown_path, build_agentforce_off_markdown(summary))
        log_step("Writing HTML report")
        write_text(html_path, build_agentforce_off_html(summary))
        log_step("Writing Excel workbook")
        write_xlsx_report(summary, xlsx_path)
        open_report(html_path)
        log_step("Done")
        print(str(markdown_path.relative_to(ROOT)))
        print(str(html_path.relative_to(ROOT)))
        print(str(xlsx_path.relative_to(ROOT)))
        return 0

    log_step("Einstein/Agentforce platform is ON - continuing full discovery")
    log_step("Describing available metadata types")
    metadata_types = run_json(
        ["sf", "org", "list", "metadata-types", *sf_target_args(target_org)],
        spinner_message="Describing available metadata types",
    )
    write_json(raw_dir / "metadata-types.json", metadata_types)
    type_lookup = metadata_type_map(metadata_types)
    summary["metadataValidation"]["supportedTypes"] = {
        name: name in type_lookup for name in sorted(TARGET_METADATA_TYPES)
    }

    log_step(f"Retrieving AI assets metadata (API v{core_api_version})")
    assets_retrieve = retrieve_manifest(
        target_org,
        MANIFEST_DIR / "ai-assets" / "package.xml",
        retrieved_dir / "ai-assets",
        core_api_version,
        spinner_message=f"Retrieving AI assets metadata (API v{core_api_version})",
    )
    write_json(raw_dir / "retrieve-ai-assets.json", assets_retrieve)

    log_step("Parsing retrieved metadata")
    parsed_templates = parse_prompt_templates(retrieved_dir / "ai-assets") if assets_retrieve["success"] else []
    parsed_activations = parse_prompt_activations(retrieved_dir / "ai-assets") if assets_retrieve["success"] else []
    parsed_tests = parse_ai_evaluations(retrieved_dir / "ai-assets") if assets_retrieve["success"] else []
    agent_metadata = summarize_agent_metadata(retrieved_dir / "ai-assets") if assets_retrieve["success"] else {
        "bundles": [],
        "bots": [],
        "botVersions": [],
        "plannerBundles": [],
        "promptTemplateReferences": [],
    }

    summary["retrieved"] = {
        "promptTemplateCount": len(parsed_templates),
        "promptActivationCount": len(parsed_activations),
        "aiEvaluationCount": len(parsed_tests),
        "promptTemplates": parsed_templates,
        "promptActivations": parsed_activations,
        "aiEvaluations": parsed_tests,
        "agentMetadata": agent_metadata,
        "settings": parsed_settings,
    }

    if summary["retrieved"]["agentMetadata"]["botVersions"]:
        summary["metadataValidation"]["supportedTypes"]["BotVersion"] = True
    if parsed_tests:
        summary["metadataValidation"]["supportedTypes"]["AiEvaluationDefinition"] = True

    setup_audit_output = raw_dir / "setup-audit.json"
    log_step("Querying setup audit trail")
    setup_audit = query_setup_audit(
        core_instance_url,
        core_access_token,
        core_api_version,
        setup_audit_output,
        spinner_message="Querying setup audit trail",
    )
    setup_status = "success" if setup_audit["success"] else "failed"
    summary["runtimeEvidence"]["setupAudit"] = {"status": setup_status, "file": str(setup_audit_output.relative_to(ROOT))}
    if not setup_audit["success"]:
        summary["runtimeEvidence"]["setupAudit"]["error"] = setup_audit.get("error", "").strip()

    data_cloud_summary: dict[str, Any] = {"tokenExchangeStatus": "not_attempted", "queries": {}}
    # Tier 2 Digital Wallet near-real-time consumption (Data Cloud usage DLO).
    wallet_consumption: dict[str, Any] = {"status": "not_attempted"}
    log_step("Exchanging Data Cloud token")
    try:
        dc_auth = exchange_data_cloud_token(
            core_instance_url,
            core_access_token,
            args.dataspace,
            spinner_message="Exchanging Data Cloud token",
        )
        data_cloud_summary["tokenExchangeStatus"] = "success"
        write_json(raw_dir / "data-cloud-auth.json", {"instance_url": dc_auth.get("instance_url"), "expires_in": dc_auth.get("expires_in")})
        dc_instance_url = dc_auth["instance_url"]
        dc_access_token = dc_auth["access_token"]
        for sql_path in sorted((QUERY_DIR / "data-cloud").glob("*.sql")):
            query_name = sql_path.stem
            log_step(f"Running Data Cloud query: {query_name}")
            try:
                result = run_data_cloud_query(
                    dc_instance_url,
                    dc_access_token,
                    sql_path.read_text(encoding="utf-8"),
                    args.dataspace,
                    spinner_message=f"Running Data Cloud query: {query_name}",
                )
                write_json(raw_dir / "data-cloud" / f"{query_name}.json", result)
                data_cloud_summary["queries"][query_name] = "success"
                if query_name == "digital_wallet_usage":
                    wallet_consumption = {"status": "success", "rows": parse_data_cloud_rows(result)}
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="ignore")
                write_text(raw_dir / "data-cloud" / f"{query_name}.error.txt", body)
                data_cloud_summary["queries"][query_name] = f"http_{exc.code}"
                if query_name == "digital_wallet_usage":
                    wallet_consumption = {"status": f"http_{exc.code}"}
            except Exception as exc:  # noqa: BLE001
                data_cloud_summary["queries"][query_name] = f"error: {exc}"
                if query_name == "digital_wallet_usage":
                    wallet_consumption = {"status": f"error: {exc}"}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        write_text(raw_dir / "data-cloud-auth.error.txt", body)
        data_cloud_summary["tokenExchangeStatus"] = f"http_{exc.code}"
    except Exception as exc:  # noqa: BLE001
        data_cloud_summary["tokenExchangeStatus"] = f"error: {exc}"

    # If Data Cloud wasn't reachable at all, reflect that on the wallet consumption.
    if wallet_consumption["status"] == "not_attempted" and data_cloud_summary["tokenExchangeStatus"] != "success":
        wallet_consumption = {"status": f"data_cloud_unavailable ({data_cloud_summary['tokenExchangeStatus']})"}

    summary["runtimeEvidence"]["dataCloud"] = data_cloud_summary

    log_step("Querying last 50 AI audit trail entries")
    ai_audit_result = query_ai_audit_trail(
        core_instance_url,
        core_access_token,
        core_api_version,
        raw_dir,
        spinner_message="Querying last 50 AI audit trail entries",
    )
    summary["runtimeEvidence"]["aiAuditTrail"] = {
        "status": "success" if ai_audit_result.get("success") else "failed",
        "recordCount": ai_audit_result.get("recordCount"),
        "strategy": ai_audit_result.get("strategy"),
        "records": ai_audit_result.get("records", []),
    }
    if not ai_audit_result.get("success"):
        errors = ai_audit_result.get("errors", [])
        if errors:
            summary["runtimeEvidence"]["aiAuditTrail"]["error"] = str(errors[0].get("error", "unknown error"))

    testing_summary: dict[str, Any] = {"status": "not_attempted"}
    if parsed_tests:
        first_test = parsed_tests[0]["name"]
        log_step(f"Running Testing API probe for: {first_test}")
        try:
            testing_result = run_testing_api(
                core_instance_url,
                core_access_token,
                first_test,
                spinner_message=f"Running Testing API probe for: {first_test}",
            )
            write_json(raw_dir / "testing-api.json", testing_result)
            testing_summary = {"status": "success", "testName": first_test}
            if testing_result.get("status"):
                testing_summary["runStatus"] = testing_result["status"].get("status")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="ignore")
            write_text(raw_dir / "testing-api.error.txt", body)
            testing_summary = {"status": f"http_{exc.code}", "testName": first_test}
        except Exception as exc:  # noqa: BLE001
            testing_summary = {"status": f"error: {exc}", "testName": first_test}
    else:
        log_step("Skipping Testing API probe because no tests were found")
        testing_summary = {"status": "no_tests_found"}

    summary["runtimeEvidence"]["testingApi"] = testing_summary
    summary["featureSignals"] = feature_signals(summary, summary["runtimeEvidence"]["aiAuditTrail"])

    log_step("Gathering license and permission-set usage")
    license_usage = gather_license_usage(
        core_instance_url,
        core_access_token,
        core_api_version,
        spinner_message="Gathering license and permission-set usage",
    )
    write_json(raw_dir / "license-usage.json", license_usage)
    summary["licenseUsage"] = license_usage

    log_step("Gathering cloud and platform license footprint")
    cloud_licenses = gather_cloud_licenses(
        core_instance_url,
        core_access_token,
        core_api_version,
        spinner_message="Gathering cloud and platform licenses",
    )
    write_json(raw_dir / "cloud-licenses.json", cloud_licenses)
    summary["cloudLicenses"] = cloud_licenses

    log_step("Gathering usage-based and Digital Wallet entitlements")
    usage_wallet = gather_usage_wallet(
        core_instance_url,
        core_access_token,
        core_api_version,
        spinner_message="Gathering usage-based and Digital Wallet entitlements",
    )
    # Tier 2: attach the Data Cloud near-real-time consumption captured earlier.
    usage_wallet["dataCloudConsumption"] = wallet_consumption
    write_json(raw_dir / "usage-wallet.json", usage_wallet)
    summary["usageWallet"] = usage_wallet

    log_step("Writing summary report")
    write_json(reports_dir / "summary.json", summary)
    markdown_path = reports_dir / "summary.md"
    html_path = reports_dir / "summary.html"
    xlsx_path = reports_dir / "summary.xlsx"
    write_text(markdown_path, build_summary_markdown(summary))
    log_step("Writing HTML report")
    write_html_report(summary, markdown_path, html_path)
    log_step("Writing Excel workbook")
    write_xlsx_report(summary, xlsx_path)
    open_report(html_path)
    log_step("Done")
    print(str(markdown_path.relative_to(ROOT)))
    print(str(html_path.relative_to(ROOT)))
    print(str(xlsx_path.relative_to(ROOT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
