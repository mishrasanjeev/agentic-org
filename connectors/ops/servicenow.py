"""ServiceNow connector — ops.

Integrates with ServiceNow Table API for incident management,
change requests, CMDB, and service catalog fulfillment.
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from connectors.framework.base_connector import BaseConnector
from connectors.framework.url_security import require_dns_label

logger = structlog.get_logger()


class ServicenowConnector(BaseConnector):
    name = "servicenow"
    category = "ops"
    auth_type = "rest_oauth2"
    base_url = "https://org.service-now.com/api/now"
    rate_limit_rpm = 100

    def __init__(self, config: dict[str, Any] | None = None):
        safe_config = dict(config or {})
        instance = require_dns_label(safe_config.get("instance", "org"), "ServiceNow instance")
        safe_config["instance"] = instance
        safe_config["base_url"] = f"https://{instance}.service-now.com/api/now"
        super().__init__(safe_config)

    def _register_tools(self):
        self._tool_registry["create_incident"] = self.create_incident
        self._tool_registry["update_incident"] = self.update_incident
        self._tool_registry["submit_change_request"] = self.submit_change_request
        self._tool_registry["get_cmdb_ci"] = self.get_cmdb_ci
        self._tool_registry["check_sla_status"] = self.check_sla_status
        self._tool_registry["get_kb_article"] = self.get_kb_article

    async def _authenticate(self):
        client_id = self._get_secret("client_id")
        client_secret = self._get_secret("client_secret")
        username = self.config.get("username", "")
        password = self.config.get("password", "")

        instance = require_dns_label(self.config.get("instance", "org"), "ServiceNow instance")
        token_origin = f"https://{instance}.service-now.com"

        async with httpx.AsyncClient(
            base_url=token_origin,
            timeout=self.timeout_ms / 1000,
        ) as client:
            resp = await client.post(
                "/oauth_token.do",
                data={
                    "grant_type": "password",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "username": username,
                    "password": password,
                },
            )
            resp.raise_for_status()
            token = resp.json()["access_token"]

        self._auth_headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def execute_tool(self, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        """Execute tool with automatic 401 retry (re-authenticates and retries once).

        The connector instance is cached per tenant, so a token obtained in
        ``_authenticate`` eventually expires mid-session. Re-auth + rebuild the
        HTTP client so fresh headers are used, then retry exactly once.
        """
        try:
            return await super().execute_tool(tool_name, params)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                raise
            logger.info("servicenow_401_retry", tool=tool_name)
            await self._authenticate()
            await self._rebuild_http_client()
            return await super().execute_tool(tool_name, params)

    async def health_check(self) -> dict[str, Any]:
        try:
            await self._get("/table/incident", {"sysparm_limit": "1"})
            return {"status": "healthy"}
        # enterprise-gate: broad-except-ok reason=connector-health-boundary-reports-unhealthy
        except Exception as e:
            return {"status": "unhealthy", "error": str(e)}

    async def create_incident(self, **params) -> dict[str, Any]:
        """Create an incident.

        Params: short_description (required), description, urgency (1/2/3),
                impact (1/2/3), category, assignment_group, caller_id.
        """
        return await self._post("/table/incident", params)

    async def update_incident(self, **params) -> dict[str, Any]:
        """Update an incident.

        Params: sys_id (required), state, work_notes, close_notes,
                assigned_to, resolution_code.
        """
        sys_id = params.pop("sys_id")
        return await self._patch(f"/table/incident/{sys_id}", params)

    async def submit_change_request(self, **params) -> dict[str, Any]:
        """Submit a change request.

        Params: short_description (required), description, type (normal/emergency/standard),
                risk (high/moderate/low), impact, assignment_group,
                start_date, end_date.
        """
        return await self._post("/table/change_request", params)

    async def get_cmdb_ci(self, **params) -> dict[str, Any]:
        """Get a CMDB configuration item.

        Params: sys_id (required) or name (for search).
        """
        if params.get("sys_id"):
            return await self._get(f"/table/cmdb_ci/{params['sys_id']}")
        return await self._get(
            "/table/cmdb_ci",
            {"sysparm_query": f"name={params.get('name', '')}", "sysparm_limit": "10"},
        )

    async def check_sla_status(self, **params) -> dict[str, Any]:
        """Check SLA status for a task.

        Params: task_sys_id (required).
        """
        task_id = params["task_sys_id"]
        return await self._get("/table/task_sla", {"sysparm_query": f"task={task_id}"})

    async def get_kb_article(self, **params) -> dict[str, Any]:
        """Search knowledge base articles.

        Params: query (required — search text), limit (default 10).
        """
        return await self._get("/table/kb_knowledge", {
            "sysparm_query": f"textLIKE{params.get('query', '')}",
            "sysparm_limit": str(params.get("limit", 10)),
        })
