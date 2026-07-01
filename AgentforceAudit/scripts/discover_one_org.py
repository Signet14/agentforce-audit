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

# Permission set licenses (and consumption entitlements) we treat as AI/Einstein-related.
EINSTEIN_LICENSE_KEYWORDS = re.compile(
    r"einstein|agentforce|copilot|genai|gpt|prompt|data ?cloud|tableau", re.I
)
EINSTEIN_ENTITLEMENT_KEYWORDS = re.compile(
    r"einstein|agentforce|copilot|genai|gpt|prompt|chatbot|\bbot\b|conversation|"
    r"article ai|dynamic q|next best action",
    re.I,
)

# Marquee features where we cross-check "provisioned via permission set" against
# the license's UsedLicenses count. Enabling permission sets are derived at runtime
# from PermissionSet.LicenseId (name-proof: catches custom/oddly-named permission
# sets tied to the same license), not from hard-coded names.
AGENTFORCE_PROVISIONING_DRILLDOWN = [
    {"feature": "Agentforce Default Agent", "licenseKey": "EinsteinGPTCopilotPsl"},
    {"feature": "Prompt Builder", "licenseKey": "EinsteinGPTPromptTemplatesPsl"},
]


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
        "consumptionEntitlements": [],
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
            features.append(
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

    # 2) Consumption-based capacity (Einstein credits, conversations, etc.).
    try:
        ent_response = query_core_soql(
            core_instance_url,
            core_token,
            api_version,
            "SELECT MasterLabel, Setting, AmountUsed, CurrentAmountAllowed, Frequency "
            "FROM TenantUsageEntitlement ORDER BY Setting",
            spinner_message=spinner_message or "Querying usage entitlements",
        )
        entitlements = []
        for record in ent_response.get("records", []):
            haystack = " ".join(
                str(record.get(key) or "") for key in ("MasterLabel", "Setting")
            )
            if not EINSTEIN_ENTITLEMENT_KEYWORDS.search(haystack):
                continue
            entitlements.append(
                {
                    "label": record.get("MasterLabel"),
                    "setting": record.get("Setting"),
                    "amountUsed": _as_int(record.get("AmountUsed")),
                    "amountAllowed": _as_int(record.get("CurrentAmountAllowed")),
                    "frequency": record.get("Frequency"),
                }
            )
        result["consumptionEntitlements"] = entitlements
    except Exception as exc:  # noqa: BLE001
        result["consumptionEntitlements"] = []
        result.setdefault("warnings", []).append(f"entitlements: {exc}")

    # 3) Provisioning cross-check for marquee features. We derive the enabling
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


def select_license_tiles(license_usage: dict[str, Any]) -> list[dict[str, Any]]:
    """Pick up to 4 feature licenses for tiles: marquee features first
    (Agentforce, Prompt Builder), then the most-utilized remaining licenses."""
    features = license_usage.get("permissionSetLicenses", [])
    by_key = {f.get("key"): f for f in features}

    def utilization(feature: dict[str, Any]) -> float:
        total = _as_int(feature.get("totalLicenses")) or 0
        used = _as_int(feature.get("usedLicenses")) or 0
        return (used / total) if total else 0.0

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cfg in AGENTFORCE_PROVISIONING_DRILLDOWN:
        feature = by_key.get(cfg["licenseKey"])
        if feature:
            selected.append(feature)
            seen.add(cfg["licenseKey"])

    remaining = [f for f in features if f.get("key") not in seen]
    remaining.sort(key=lambda f: (utilization(f), _as_int(f.get("usedLicenses")) or 0), reverse=True)
    for feature in remaining:
        if len(selected) >= 4:
            break
        selected.append(feature)
    return selected[:4]


def select_consumption_tiles(license_usage: dict[str, Any]) -> list[dict[str, Any]]:
    """Pick up to 4 consumption entitlements for tiles: metered ones first, by
    highest utilization, then by largest allowance."""
    entitlements = license_usage.get("consumptionEntitlements", [])

    def utilization(ent: dict[str, Any]) -> float:
        allowed = _as_int(ent.get("amountAllowed")) or 0
        used = _as_int(ent.get("amountUsed"))
        if used is None or not allowed:
            return -1.0
        return used / allowed

    ranked = sorted(
        entitlements,
        key=lambda e: (
            e.get("amountUsed") is not None,
            utilization(e),
            _as_int(e.get("amountAllowed")) or 0,
        ),
        reverse=True,
    )
    return ranked[:4]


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


def build_license_section(license_usage: dict[str, Any]) -> list[str]:
    features = license_usage.get("permissionSetLicenses", [])
    # Counts, not seat sums: seat totals across heterogeneous licenses (seat-based
    # vs huge-cap capacity/community licenses) are meaningless when added together.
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
        "    <h2 class=\"signal-title\">License &amp; Provisioning</h2>",
        "    <p class=\"report-meta\">"
        f"<code>{total_count}</code> feature licenses — "
        f"<code>{active_count}</code> active · "
        f"<code>{in_use_count} of {total_count}</code> have seats assigned · "
        f"<code>{near_capacity_count}</code> within 80% of capacity.</p>",
    ]

    # --- Seat-based license tiles + evidence ---
    license_tiles = select_license_tiles(license_usage)
    features = license_usage.get("permissionSetLicenses", [])
    cross_check = license_usage.get("provisioningCrossCheck", [])
    if license_tiles:
        lines.append("    <h3>Seat-based licenses (top signals)</h3>")
        lines.append(
            f"    <p class=\"tile-caption\">Showing top {len(license_tiles)} of {in_use_count} licenses in use "
            "(marquee features first, then highest utilization). Full list in the evidence below.</p>"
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
        lines.append("      <summary>License evidence — all feature licenses &amp; provisioning cross-check</summary>")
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

    # --- Consumption capacity tiles + evidence ---
    consumption_tiles = select_consumption_tiles(license_usage)
    entitlements = license_usage.get("consumptionEntitlements", [])
    if consumption_tiles:
        lines.append("    <h3>Consumption capacity (top signals)</h3>")
        lines.append(
            f"    <p class=\"tile-caption\">Showing top {len(consumption_tiles)} of {len(entitlements)} entitlements "
            "(metered first, then largest allowance). Full list in the evidence below.</p>"
        )
        lines.append("    <div class=\"cards\">")
        for ent in consumption_tiles:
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

        lines.append("    <details>")
        lines.append("      <summary>Consumption evidence — all entitlements</summary>")
        lines.append("      <ul>")
        for ent in entitlements:
            used = ent.get("amountUsed")
            used_text = "not metered" if used is None else f"<code>{used}</code> used"
            lines.append(
                f"        <li><code>{html.escape(str(ent.get('label') or ent.get('setting')))}</code>: "
                f"{used_text} of <code>{ent.get('amountAllowed')}</code> ({html.escape(str(ent.get('frequency')))})</li>"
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

    # Carve the body markdown into three groups so each renders inside its own
    # collapsible section: (1) collection = metadata validation + retrieved
    # findings + runtime evidence, (2) the AI audit trail, (3) any leftover
    # license markdown (only used when the license tiles aren't rendered).
    lic_split = body_markdown_text.split("\n## License & Provisioning", 1)
    pre_license_md = lic_split[0]
    license_leftover_md = ("## License & Provisioning" + lic_split[1]) if len(lic_split) == 2 else ""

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
        license_section = [
            "    <div class=\"body-content\">",
            markdown_to_html(license_leftover_md),
            "    </div>",
        ]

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
            *license_section,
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

    license_usage = summary.get("licenseUsage")
    if license_usage:
        lines.extend(["", "## License & Provisioning", ""])
        status = license_usage.get("status", "unknown")
        if status != "success":
            lines.append(f"- License query status: `{status}`")
        else:
            feature_list = license_usage.get("permissionSetLicenses", [])
            active_count = sum(1 for f in feature_list if (f.get("status") or "").lower() == "active")
            in_use_count = sum(1 for f in feature_list if (_as_int(f.get("usedLicenses")) or 0) > 0)
            near_capacity_count = sum(
                1
                for f in feature_list
                if _as_int(f.get("totalLicenses"))
                and _as_int(f.get("usedLicenses")) is not None
                and (_as_int(f.get("usedLicenses")) / _as_int(f.get("totalLicenses"))) >= 0.8
            )
            lines.append(
                f"- Einstein/Agentforce feature licenses: `{len(feature_list)}` "
                f"(`{active_count}` active, `{in_use_count} of {len(feature_list)}` have seats assigned, "
                f"`{near_capacity_count}` within 80% of capacity)"
            )

            cross_check = license_usage.get("provisioningCrossCheck", [])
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

            features = license_usage.get("permissionSetLicenses", [])
            if features:
                lines.extend(["", "### Feature licenses (sorted by idle seats)", ""])
                for feature in features:
                    idle = feature.get("idleLicenses")
                    idle_text = f"`{idle}` idle" if idle is not None else "idle n/a"
                    exp = feature.get("expirationDate")
                    exp_text = f", expires `{exp}`" if exp else ""
                    lines.append(
                        f"- `{feature.get('label')}` ({feature.get('status')}): "
                        f"`{feature.get('totalLicenses')}` total, `{feature.get('usedLicenses')}` used, "
                        f"{idle_text}{exp_text}"
                    )

            entitlements = license_usage.get("consumptionEntitlements", [])
            if entitlements:
                lines.extend(["", "### Consumption entitlements (capacity)", ""])
                for ent in entitlements:
                    used = ent.get("amountUsed")
                    used_text = "not metered" if used is None else f"{used} used"
                    lines.append(
                        f"- `{ent.get('label') or ent.get('setting')}`: "
                        f"{used_text} of `{ent.get('amountAllowed')}` ({ent.get('frequency')})"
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
        write_text(markdown_path, build_agentforce_off_markdown(summary))
        log_step("Writing HTML report")
        write_text(html_path, build_agentforce_off_html(summary))
        open_report(html_path)
        log_step("Done")
        print(str(markdown_path.relative_to(ROOT)))
        print(str(html_path.relative_to(ROOT)))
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
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="ignore")
                write_text(raw_dir / "data-cloud" / f"{query_name}.error.txt", body)
                data_cloud_summary["queries"][query_name] = f"http_{exc.code}"
            except Exception as exc:  # noqa: BLE001
                data_cloud_summary["queries"][query_name] = f"error: {exc}"
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        write_text(raw_dir / "data-cloud-auth.error.txt", body)
        data_cloud_summary["tokenExchangeStatus"] = f"http_{exc.code}"
    except Exception as exc:  # noqa: BLE001
        data_cloud_summary["tokenExchangeStatus"] = f"error: {exc}"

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

    log_step("Writing summary report")
    write_json(reports_dir / "summary.json", summary)
    markdown_path = reports_dir / "summary.md"
    html_path = reports_dir / "summary.html"
    write_text(markdown_path, build_summary_markdown(summary))
    log_step("Writing HTML report")
    write_html_report(summary, markdown_path, html_path)
    open_report(html_path)
    log_step("Done")
    print(str(markdown_path.relative_to(ROOT)))
    print(str(html_path.relative_to(ROOT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
