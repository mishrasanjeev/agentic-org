"""AgenticOrg Python SDK - run agents, generate agents/workflows, use KB and MCP.

Quickstart:
    from agenticorg import AgenticOrg

    client = AgenticOrg(api_key="your-key")
    agents = client.agents.list()
    result = client.agents.run(
        "ap_processor", inputs={"invoice_id": "INV-001"},
        company_id="00000000-0000-0000-0000-000000000001",
    )
    workflow = client.workflows.generate("Review vendor renewal risk")
"""

from .async_client import AsyncAgenticOrg
from .client import AgenticOrg, AgentRunResult

__all__ = ["AgenticOrg", "AgentRunResult", "AsyncAgenticOrg"]
__version__ = "0.5.0"
