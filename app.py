import hashlib
import os
from datetime import datetime, timezone
import flask
from flask import Flask, jsonify

# --- Monkey patch Flask to support older Flasgger ---
import markupsafe
flask.Markup = markupsafe.Markup
# ----------------------------------------------------

from flasgger import Swagger
import psycopg2
import requests
from azure.identity import DefaultAzureCredential
from azure.ai.projects import AIProjectClient
from azure.mgmt.resourcegraph import ResourceGraphClient
from azure.mgmt.resourcegraph.models import QueryRequest, QueryRequestOptions

app = Flask(__name__)
swagger = Swagger(app)

AZURE_SUBSCRIPTION_ID = os.environ.get("AZURE_SUBSCRIPTION_ID", "").strip()
AZURE_TENANT_ID = os.environ.get("AZURE_TENANT_ID", "azure-tenant").strip()
AZURE_REGION = os.environ.get("AZURE_REGION", "global").strip()
ENABLE_GRAPH_COPILOT = os.environ.get("ENABLE_GRAPH_COPILOT_CATALOG", "false").lower() == "true"

MANUAL_FOUNDRY_ENDPOINTS = [
    ep.strip().rstrip("/")
    for ep in os.environ.get("AZURE_FOUNDRY_PROJECT_ENDPOINTS", "").split(",")
    if ep.strip()
]

DB_CONFIG = {
    "dbname": os.environ.get("DB_NAME", "agent_catalog"),
    "user": os.environ.get("DB_USER", "catalogadmin"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "host": os.environ.get("DB_HOST", ""),
    "port": os.environ.get("DB_PORT", "5432"),
    "sslmode": "require",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stable_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _get_attr_or_key(obj, *keys, default=None):
    for key in keys:
        if isinstance(obj, dict) and key in obj and obj[key] is not None:
            return obj[key]
        val = getattr(obj, key, None)
        if val is not None:
            return val
    return default


def _build_agent_record(
    agent_id: str,
    agent_name: str,
    description: str,
    cloud_service: str,
    account_id: str,
    project_id: str,
    region: str,
    resource_arn: str,
    resource_uri: str,
    agent_version: str = "v1.0.0",
    deployment_alias: str = "production",
    deployment_status: str = "ACTIVE",
    environment: str = "production",
) -> dict:
    now = _now_iso()
    return {
        "agent_id": agent_id,
        "agent_name": agent_name,
        "description": description,
        "cloud_provider": "Azure",
        "cloud_service": cloud_service,
        "account_id": account_id,
        "project_id": project_id,
        "region": region,
        "resource_arn": resource_arn,
        "resource_uri": resource_uri,
        "agent_version": agent_version,
        "deployment_alias": deployment_alias,
        "deployment_status": deployment_status,
        "environment": environment,
        "creation_date": now,
        "last_modified": now,
        "last_discovered": now,
    }


def _query_resource_graph_all_pages(
    rg_client: ResourceGraphClient,
    kql: str,
    subscriptions: list[str] | None = None,
) -> list[dict]:
    rows: list[dict] = []
    skip_token = None

    while True:
        options = QueryRequestOptions(skip_token=skip_token) if skip_token else None
        req = QueryRequest(query=kql, subscriptions=subscriptions, options=options)
        resp = rg_client.resources(req)
        if resp.data:
            rows.extend(resp.data)
        skip_token = getattr(resp, "skip_token", None)
        if not skip_token:
            break

    return rows


def _discover_foundry_project_endpoints(
    rg_client: ResourceGraphClient,
    subscriptions: list[str] | None,
) -> list[str]:
    endpoints = set(MANUAL_FOUNDRY_ENDPOINTS)
    try:
        kql = """
        Resources
        | where type =~ 'microsoft.cognitiveservices/accounts/projects'
        | extend p = parse_json(properties)
        | project endpoint = tostring(p.endpoints['AI Foundry API']), name, resourceGroup, subscriptionId
        """
        for row in _query_resource_graph_all_pages(rg_client, kql, subscriptions):
            ep = (row.get("endpoint") or "").strip().rstrip("/")
            if ep:
                endpoints.add(ep)
    except Exception as e:
        print(f"Warning: Error auto-discovering Foundry project endpoints: {e}")
    return sorted(endpoints)


def discover_azure_agents() -> list[dict]:
    discovered: list[dict] = []
    credential = DefaultAzureCredential()
    rg_client = ResourceGraphClient(credential=credential)
    subscriptions = [AZURE_SUBSCRIPTION_ID] if AZURE_SUBSCRIPTION_ID else None

    foundry_endpoints = _discover_foundry_project_endpoints(rg_client, subscriptions)
    for endpoint in foundry_endpoints:
        try:
            with AIProjectClient(endpoint=endpoint, credential=credential) as client:
                for agent in client.agents.list_agents():
                    raw_id = str(_get_attr_or_key(agent, "id", "name", default="unknown"))
                    safe_id = raw_id.replace("/", "-")
                    name = str(
                        _get_attr_or_key(agent, "display_name", "name", "id", default=f"FoundryAgent-{safe_id}")
                    )
                    description = str(
                        _get_attr_or_key(agent, "description", default="Microsoft Foundry Agent")
                    )
                    agent_kind = str(
                        _get_attr_or_key(agent, "kind", "type", default="foundry-agent")
                    )
                    model_version = str(
                        _get_attr_or_key(agent, "model", "version", default="v1.0.0")
                    )

                    discovered.append(
                        _build_agent_record(
                            agent_id=f"agt-azure-foundry-{safe_id}-{_stable_hash(endpoint + raw_id)}",
                            agent_name=name,
                            description=f"{description} (kind={agent_kind})",
                            cloud_service=f"Microsoft Foundry ({agent_kind})",
                            account_id=AZURE_SUBSCRIPTION_ID or AZURE_TENANT_ID,
                            project_id=endpoint,
                            region=AZURE_REGION,
                            resource_arn=raw_id,
                            resource_uri=f"{endpoint}/agents/{raw_id}",
                            agent_version=model_version,
                            deployment_alias=agent_kind,
                        )
                    )
        except Exception as e:
            print(f"Warning: Error fetching Foundry agents from {endpoint}: {e}")

    try:
        pp_kql = """
        PowerPlatformResources
        | where type in~ ('microsoft.copilotstudio/agents', 'microsoft.powerautomate/agentflows')
        | extend p = parse_json(properties)
        | project
            resourceId = id,
            agentId = name,
            resType = type,
            agentName = tostring(p.displayName),
            environmentId = tostring(p.environmentId),
            entraAgentId = tostring(p.entraAgentId)
        """
        for row in _query_resource_graph_all_pages(rg_client, pp_kql):
            raw_id = row.get("agentId") or "unknown-pp-agent"
            res_type = row.get("resType") or "microsoft.copilotstudio/agents"
            display_name = row.get("agentName") or raw_id
            env_id = row.get("environmentId") or "default-env"
            entra_id = row.get("entraAgentId") or raw_id
            is_flow = "agentflows" in res_type.lower()

            discovered.append(
                _build_agent_record(
                    agent_id=f"agt-azure-pp-{raw_id}-{_stable_hash(env_id + raw_id)}",
                    agent_name=display_name,
                    description=f"{'Copilot Studio Agent Flow' if is_flow else 'Copilot Studio Agent'} (env={env_id})",
                    cloud_service="Microsoft Copilot Studio Agent Flow" if is_flow else "Microsoft Copilot Studio",
                    account_id=AZURE_TENANT_ID,
                    project_id=env_id,
                    region="global",
                    resource_arn=entra_id,
                    resource_uri="https://copilotstudio.microsoft.com/",
                    deployment_alias="agent-flow" if is_flow else "copilot-studio",
                    environment=env_id,
                )
            )
    except Exception as e:
        print(f"Warning: Error querying Copilot Studio / PowerPlatform agents: {e}")

    try:
        arm_kql = """
        Resources
        | where type in~ (
            'microsoft.cognitiveservices/accounts',
            'microsoft.cognitiveservices/accounts/projects',
            'microsoft.machinelearningservices/workspaces'
        )
        or (
            type in~ (
                'microsoft.app/containerapps',
                'microsoft.containerservice/managedclusters',
                'microsoft.web/sites'
            )
            and (
                isnotnull(tags['ai-agent'])
                or isnotnull(tags['agent'])
                or tostring(tags) contains_cs 'agent'
            )
        )
        | project id, name, type, location, subscriptionId, resourceGroup, kind
        """
        for row in _query_resource_graph_all_pages(rg_client, arm_kql, subscriptions):
            res_id = row.get("id", "")
            res_name = row.get("name", "unknown-resource")
            res_type = row.get("type", "")
            location = row.get("location", "global")
            sub_id = row.get("subscriptionId") or AZURE_SUBSCRIPTION_ID or "azure-default"
            kind = row.get("kind") or res_type

            discovered.append(
                _build_agent_record(
                    agent_id=f"agt-azure-res-{res_name}-{_stable_hash(res_id)}",
                    agent_name=res_name,
                    description=f"Azure {res_type} (kind={kind})",
                    cloud_service="Azure Resource Graph",
                    account_id=sub_id,
                    project_id=row.get("resourceGroup", ""),
                    region=location,
                    resource_arn=res_id,
                    resource_uri=f"https://portal.azure.com/#resource{res_id}",
                )
            )
    except Exception as e:
        print(f"Warning: Error querying Azure Resources in Resource Graph: {e}")

    if ENABLE_GRAPH_COPILOT:
        try:
            token = credential.get_token("https://graph.microsoft.com/.default").token
            headers = {"Authorization": f"Bearer {token}"}
            url = "https://graph.microsoft.com/v1.0/copilot/admin/catalog/packages"

            while url:
                resp = requests.get(url, headers=headers, timeout=20)
                resp.raise_for_status()
                payload = resp.json()

                for pkg in payload.get("value", []):
                    pkg_id = str(pkg.get("id") or "unknown-pkg")
                    pkg_name = pkg.get("displayName") or pkg.get("name") or pkg_id
                    pkg_desc = pkg.get("description") or "Microsoft Graph Copilot Catalog Agent Package"
                    state = str(pkg.get("state") or pkg.get("deploymentState") or "ACTIVE")

                    discovered.append(
                        _build_agent_record(
                            agent_id=f"agt-m365-copilot-{pkg_id}-{_stable_hash(pkg_id)}",
                            agent_name=pkg_name,
                            description=pkg_desc,
                            cloud_service="Microsoft Graph Copilot Catalog",
                            account_id=AZURE_TENANT_ID,
                            project_id="m365-copilot-catalog",
                            region="global",
                            resource_arn=pkg_id,
                            resource_uri="https://admin.microsoft.com/",
                            deployment_alias="copilot-catalog",
                            deployment_status=state,
                        )
                    )

                url = payload.get("@odata.nextLink")
        except Exception as e:
            print(f"Warning: Error querying Microsoft Graph Copilot catalog packages: {e}")

    return discovered


@app.route("/", methods=["GET"])
def health_check():
    """
    Health check endpoint
    ---
    responses:
      200:
        description: API health status
    """
    return jsonify({"status": "active", "message": "Azure, Copilot Studio & M365 Agent Catalog API is running!"})


@app.route("/sync-agents", methods=["POST"])
def sync_agents():
    """
    Discover all Azure, Copilot Studio, and M365 catalog AI agents and upsert into PostgreSQL
    ---
    responses:
      200:
        description: Agents discovered and stored in PostgreSQL
        schema:
          type: object
          properties:
            status:
              type: string
            synced_count:
              type: integer
      500:
        description: Database or discovery failure
    """
    try:
        retrieved_agents = discover_azure_agents()

        conn = psycopg2.connect(**DB_CONFIG)
        cursor = conn.cursor()

        upsert_query = """
            INSERT INTO agents (
                agent_id, agent_name, description, cloud_provider, cloud_service,
                account_id, project_id, region, resource_arn, resource_uri,
                agent_version, deployment_alias, deployment_status, environment,
                creation_date, last_modified, last_discovered
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (agent_id) DO UPDATE SET
                agent_name = EXCLUDED.agent_name,
                description = EXCLUDED.description,
                deployment_status = EXCLUDED.deployment_status,
                last_modified = EXCLUDED.last_modified,
                last_discovered = EXCLUDED.last_discovered;
        """

        for agent in retrieved_agents:
            cursor.execute(
                upsert_query,
                (
                    agent["agent_id"],
                    agent["agent_name"],
                    agent["description"],
                    agent["cloud_provider"],
                    agent["cloud_service"],
                    agent["account_id"],
                    agent["project_id"],
                    agent["region"],
                    agent["resource_arn"],
                    agent["resource_uri"],
                    agent["agent_version"],
                    agent["deployment_alias"],
                    agent["deployment_status"],
                    agent["environment"],
                    agent["creation_date"],
                    agent["last_modified"],
                    agent["last_discovered"],
                ),
            )

        conn.commit()
        cursor.close()
        conn.close()

        return jsonify(
            {
                "status": "success",
                "synced_count": len(retrieved_agents),
                "agents": retrieved_agents,
            }
        ), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
