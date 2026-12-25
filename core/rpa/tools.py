"""LangChain tool wrapper for Browser RPA execution.

Registers ``browser_rpa_execute`` as a tool that agents can call,
and hooks it into the ConnectorRegistry as the ``rpa`` connector.
"""

from __future__ import annotations

from typing import Any

import structlog
from langchain_core.tools import StructuredTool

from core.rpa.agentic_browser import (
    browser_act,
    browser_download,
    browser_extract,
    browser_navigate,
    browser_snapshot_dom,
)

logger = structlog.get_logger()


async def _browser_rpa_execute(
    script_name: str,
    params: dict[str, Any] | None = None,
    timeout_s: int = 60,
) -> dict[str, Any]:
    """Execute a browser RPA script and return structured results.

    Parameters
    ----------
    script_name : str
        Name of the RPA script module (e.g., ``epfo_ecr_download``).
    params : dict | None
        Parameters to pass to the script.
    timeout_s : int
        Maximum execution time in seconds.
    """
    from core.rpa.executor import execute_rpa_script

    clamped_timeout = max(1, min(int(timeout_s), 300))
    result = await execute_rpa_script(
        script_name=script_name,
        params=params or {},
        timeout_s=clamped_timeout,
    )
    return result


# LangChain StructuredTool that agents can invoke
browser_rpa_execute = StructuredTool.from_function(
    coroutine=_browser_rpa_execute,
    name="browser_rpa_execute",
    description=(
        "Execute a browser RPA (Robotic Process Automation) script in a headless "
        "Playwright browser. Used for automating government portal interactions "
        "(EPFO, MCA, GST), downloading reports, and scraping legacy web applications. "
        "Provide the script_name (e.g., 'epfo_ecr_download', 'mca_company_search') "
        "and any required params as a dict."
    ),
)

RPA_TOOL_HANDLERS: dict[str, Any] = {
    "browser_rpa_execute": _browser_rpa_execute,
    "browser_navigate": browser_navigate,
    "browser_snapshot_dom": browser_snapshot_dom,
    "browser_act": browser_act,
    "browser_extract": browser_extract,
    "browser_download": browser_download,
}


def register_rpa_connector() -> None:
    """Ensure the built-in ``rpa`` tool handlers are registered cleanly.

    Removes any legacy ``browser_rpa_execute`` entry from
    ``ConnectorRegistry._composio_tools`` so ``tool_adapter`` routes RPA
    execution to the native ``rpa`` handler rather than ``ComposioConnectorAdapter``.
    """
    try:
        from connectors.registry import ConnectorRegistry

        ConnectorRegistry._composio_tools.pop("browser_rpa_execute", None)
        logger.info("rpa_connector_registered", tools=sorted(RPA_TOOL_HANDLERS.keys()))
    except ImportError:
        logger.debug("rpa_connector_registry_unavailable")
