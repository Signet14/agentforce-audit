#!/usr/bin/env python3
"""Run one-org Salesforce AI discovery and write artifacts."""

from __future__ import annotations

import argparse
import json
import re
import ssl
import subprocess
import sys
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


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log_step(message: str) -> None:
    print(f"[salesforce-ai-inventory] {message}", flush=True)


def run_command(
    args: list[str],
    *,
    cwd: Path = ROOT,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        check=check,
        text=True,
        capture_output=True,
    )


def run_json(args: list[str], *, cwd: Path = ROOT) -> dict[str, Any]:
    completed = run_command(args + ["--json"], cwd=cwd)
    return json.loads(completed.stdout)


def sf_target_args(target_org: str | None) -> list[str]:
    return ["--target-org", target_org] if target_org else []


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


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


def retrieve_manifest(org: str | None, manifest: Path, output_dir: Path, api_version: str) -> dict[str, Any]:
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
        result = run_json(args)
        retrieve_result = result.get("result", {})
        return {"success": bool(retrieve_result.get("success")), "result": result}
    except subprocess.CalledProcessError as exc:
        return {
            "success": False,
            "returncode": exc.returncode,
            "stdout": exc.stdout,
            "stderr": exc.stderr,
        }


def query_setup_audit(core_instance_url: str, core_token: str, api_version: str, output_file: Path) -> dict[str, Any]:
    query = (QUERY_DIR / "tooling" / "setup-audit.soql").read_text(encoding="utf-8").strip()
    encoded = urllib.parse.quote(query, safe="")
    url = f"{core_instance_url}/services/data/v{api_version}/tooling/query/?q={encoded}"
    try:
        response = get_json(url, core_token)
        write_json(output_file, response)
        return {"success": True, "recordCount": response.get("totalSize", 0)}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        write_text(output_file.with_suffix(".error.txt"), body)
        return {"success": False, "error": body, "statusCode": exc.code}


def post_json(url: str, payload: dict[str, Any], token: str, extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=60, context=INSECURE_SSL_CONTEXT) as response:
        return json.loads(response.read().decode("utf-8"))


def get_json(url: str, token: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
    with urllib.request.urlopen(req, timeout=60, context=INSECURE_SSL_CONTEXT) as response:
        return json.loads(response.read().decode("utf-8"))


def exchange_data_cloud_token(core_instance_url: str, core_access_token: str, dataspace: str | None) -> dict[str, Any]:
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
    with urllib.request.urlopen(req, timeout=60, context=INSECURE_SSL_CONTEXT) as response:
        return json.loads(response.read().decode("utf-8"))


def run_data_cloud_query(dc_instance_url: str, dc_token: str, sql: str, dataspace: str | None) -> dict[str, Any]:
    url = f"{dc_instance_url}/services/data/{DATA_CLOUD_QUERY_API_VERSION}/ssot/query-sql"
    if dataspace:
        url = f"{url}?dataspace={urllib.parse.quote(dataspace)}"
    return post_json(url, {"sql": sql}, dc_token)


def run_testing_api(core_instance_url: str, core_token: str, test_name: str) -> dict[str, Any]:
    start_url = f"{core_instance_url}/services/data/{TESTING_API_VERSION}/einstein/ai-evaluations/runs"
    start = post_json(start_url, {"aiEvaluationDefinitionName": test_name}, core_token)
    run_id = start.get("runId")
    if not run_id:
        return {"start": start, "status": None, "results": None}

    status_url = f"{start_url}/{run_id}"
    results_url = f"{status_url}/results"
    status = None
    for _ in range(6):
        status = get_json(status_url, core_token)
        if status.get("status") in {"COMPLETED", "ERROR"}:
            break
        time.sleep(5)
    results = None
    if status and status.get("status") == "COMPLETED":
        results = get_json(results_url, core_token)
    return {"start": start, "status": status, "results": results}


def build_summary_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# One-org discovery summary",
        "",
        f"- Target org: `{summary['targetOrg']}`",
        f"- Generated at: `{summary['generatedAt']}`",
        "",
        "## Metadata validation",
        "",
    ]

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
        "runtimeEvidence": {},
    }

    log_step("Describing available metadata types")
    metadata_types = run_json(["sf", "org", "list", "metadata-types", *sf_target_args(target_org)])
    write_json(raw_dir / "metadata-types.json", metadata_types)
    type_lookup = metadata_type_map(metadata_types)
    summary["metadataValidation"]["supportedTypes"] = {
        name: name in type_lookup for name in sorted(TARGET_METADATA_TYPES)
    }

    log_step("Resolving org connection details")
    org_display = run_json(["sf", "org", "display", *sf_target_args(target_org)])
    core_instance_url = org_display["result"]["instanceUrl"]
    core_access_token = org_display["result"]["accessToken"]
    core_api_version = org_display["result"]["apiVersion"]
    summary["targetOrg"] = org_display["result"].get("alias") or org_display["result"].get("username") or summary["targetOrg"]

    log_step(f"Retrieving AI assets metadata (API v{core_api_version})")
    assets_retrieve = retrieve_manifest(
        target_org,
        MANIFEST_DIR / "ai-assets" / "package.xml",
        retrieved_dir / "ai-assets",
        core_api_version,
    )
    log_step("Retrieving AI settings metadata")
    settings_retrieve = retrieve_manifest(
        target_org,
        MANIFEST_DIR / "ai-settings" / "package.xml",
        retrieved_dir / "ai-settings",
        core_api_version,
    )
    write_json(raw_dir / "retrieve-ai-assets.json", assets_retrieve)
    write_json(raw_dir / "retrieve-ai-settings.json", settings_retrieve)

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
    parsed_settings = parse_settings(retrieved_dir / "ai-settings") if settings_retrieve["success"] else {}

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
    setup_audit = query_setup_audit(core_instance_url, core_access_token, core_api_version, setup_audit_output)
    setup_status = "success" if setup_audit["success"] else "failed"
    summary["runtimeEvidence"]["setupAudit"] = {"status": setup_status, "file": str(setup_audit_output.relative_to(ROOT))}
    if not setup_audit["success"]:
        summary["runtimeEvidence"]["setupAudit"]["error"] = setup_audit.get("error", "").strip()

    data_cloud_summary: dict[str, Any] = {"tokenExchangeStatus": "not_attempted", "queries": {}}
    log_step("Exchanging Data Cloud token")
    try:
        dc_auth = exchange_data_cloud_token(core_instance_url, core_access_token, args.dataspace)
        data_cloud_summary["tokenExchangeStatus"] = "success"
        write_json(raw_dir / "data-cloud-auth.json", {"instance_url": dc_auth.get("instance_url"), "expires_in": dc_auth.get("expires_in")})
        dc_instance_url = dc_auth["instance_url"]
        dc_access_token = dc_auth["access_token"]
        for sql_path in sorted((QUERY_DIR / "data-cloud").glob("*.sql")):
            query_name = sql_path.stem
            log_step(f"Running Data Cloud query: {query_name}")
            try:
                result = run_data_cloud_query(dc_instance_url, dc_access_token, sql_path.read_text(encoding="utf-8"), args.dataspace)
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

    testing_summary: dict[str, Any] = {"status": "not_attempted"}
    if parsed_tests:
        first_test = parsed_tests[0]["name"]
        log_step(f"Running Testing API probe for: {first_test}")
        try:
            testing_result = run_testing_api(core_instance_url, core_access_token, first_test)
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

    log_step("Writing summary report")
    write_json(reports_dir / "summary.json", summary)
    write_text(reports_dir / "summary.md", build_summary_markdown(summary))
    log_step("Done")
    print(str((reports_dir / "summary.md").relative_to(ROOT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
