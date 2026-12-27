# SPDX-License-Identifier: Apache-2.0
"""AgenticOrg CLI - launch agents, manage durable runs, discover A2A/MCP, use KB, and run workflows.

Usage:
    agenticorg agents list
    agenticorg agents run commerce_sales_agent --action buyer_discovery_preview \
        --input '{"merchant_id": "merchant_demo"}' --company-id <company-uuid>
    agenticorg agents run <agent-uuid> --async --idempotency-key run-001
    agenticorg runs get <run-id>
    agenticorg runs stream <run-id>
    agenticorg runs wait <run-id>
    agenticorg runs cancel <run-id>
    agenticorg companies list
    agenticorg chat query "Summarize pending approvals"
    agenticorg approvals list
    agenticorg audit list
    agenticorg operator-overrides status
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="agenticorg",
        description="AgenticOrg CLI - launch agents, manage durable runs, discover tools, and run workflows",
    )
    parser.add_argument("--api-key", help="API key (or set AGENTICORG_API_KEY env var)")
    parser.add_argument(
        "--grantex-token",
        help="Grantex grant token (or set AGENTICORG_GRANTEX_TOKEN env var)",
    )
    parser.add_argument("--base-url", help="Base URL (default: https://app.agenticorg.ai)")

    subparsers = parser.add_subparsers(dest="command")

    # agents
    agents_parser = subparsers.add_parser("agents", help="Manage agents")
    agents_sub = agents_parser.add_subparsers(dest="agents_action")

    list_p = agents_sub.add_parser("list", help="List agents")
    list_p.add_argument("--domain", help="Filter by domain")

    get_p = agents_sub.add_parser("get", help="Get agent details")
    get_p.add_argument("agent_id", help="Agent UUID")

    run_p = agents_sub.add_parser("run", help="Run an agent")
    run_p.add_argument("agent_type", help="Agent type or UUID")
    run_p.add_argument("--input", dest="input_json", help="JSON input data")
    run_p.add_argument("--action", dest="run_action", default="process", help="Action (default: process)")
    run_p.add_argument("--company-id", help="Company UUID (required when running by agent type)")
    run_p.add_argument(
        "--async",
        dest="prefer_async",
        action="store_true",
        help="Send Prefer: respond-async to return a durable run handle immediately",
    )
    run_p.add_argument(
        "--no-wait",
        dest="no_wait",
        action="store_true",
        help="Return immediately if server replies 202 Accepted without waiting for completion",
    )
    run_p.add_argument("--idempotency-key", help="Idempotency-Key header for safe retries")

    gen_p = agents_sub.add_parser("generate", help="Generate an agent from a description")
    gen_p.add_argument("description", help="Plain-English agent description")
    gen_p.add_argument("--deploy", action="store_true", help="Deploy top suggestion as a shadow agent")
    gen_p.add_argument("--company-id", help="Company UUID for deployment")

    # runs
    runs_parser = subparsers.add_parser("runs", help="Inspect, stream, wait, or cancel durable runs")
    runs_sub = runs_parser.add_subparsers(dest="runs_action")

    runs_get_p = runs_sub.add_parser("get", help="Get durable run status")
    runs_get_p.add_argument("run_id", help="Run ID")

    runs_stream_p = runs_sub.add_parser("stream", help="Stream durable run SSE events")
    runs_stream_p.add_argument("run_id", help="Run ID")
    runs_stream_p.add_argument("--after", help="Replay events after cursor")
    runs_stream_p.add_argument("--last-event-id", help="Last-Event-ID header for resumption")

    runs_wait_p = runs_sub.add_parser("wait", help="Wait for a durable run to reach terminal status")
    runs_wait_p.add_argument("run_id", help="Run ID")
    runs_wait_p.add_argument("--timeout", type=float, default=300.0, help="Wait timeout in seconds")
    runs_wait_p.add_argument("--poll-interval", type=float, default=1.0, help="Poll interval in seconds")

    runs_cancel_p = runs_sub.add_parser("cancel", help="Cancel a durable run")
    runs_cancel_p.add_argument("run_id", help="Run ID")

    # companies
    companies_parser = subparsers.add_parser("companies", help="Manage tenant companies")
    companies_sub = companies_parser.add_subparsers(dest="companies_action")
    companies_list_p = companies_sub.add_parser("list", help="List companies")
    companies_list_p.add_argument("--page", type=int, default=1)
    companies_list_p.add_argument("--per-page", type=int, default=20)
    companies_list_p.add_argument("--search", help="Search filter")
    companies_get_p = companies_sub.add_parser("get", help="Get company details")
    companies_get_p.add_argument("company_id", help="Company UUID")

    # chat
    chat_parser = subparsers.add_parser("chat", help="Run conversational chat queries")
    chat_sub = chat_parser.add_subparsers(dest="chat_action")
    chat_query_p = chat_sub.add_parser("query", help="Send a chat query")
    chat_query_p.add_argument("query", help="Prompt text")
    chat_query_p.add_argument("--company-id", default="", help="Company UUID")
    chat_query_p.add_argument("--agent-id", default="", help="Agent UUID")
    chat_query_p.add_argument("--async", dest="prefer_async", action="store_true")
    chat_query_p.add_argument("--no-wait", dest="no_wait", action="store_true")
    chat_query_p.add_argument("--idempotency-key", help="Idempotency-Key header")

    # approvals
    approvals_parser = subparsers.add_parser("approvals", help="Review and decide HITL approvals")
    approvals_sub = approvals_parser.add_subparsers(dest="approvals_action")
    approvals_list_p = approvals_sub.add_parser("list", help="List approvals")
    approvals_list_p.add_argument("--status", help="Filter by status (e.g. pending)")
    approvals_decide_p = approvals_sub.add_parser("decide", help="Approve or reject a pending request")
    approvals_decide_p.add_argument("approval_id", help="Approval ID")
    approvals_decide_p.add_argument("--decision", required=True, choices=["approved", "rejected"])
    approvals_decide_p.add_argument("--notes", help="Optional reviewer notes")

    # audit
    audit_parser = subparsers.add_parser("audit", help="Inspect tenant audit trail and chain integrity")
    audit_sub = audit_parser.add_subparsers(dest="audit_action")
    audit_list_p = audit_sub.add_parser("list", help="List audit events")
    audit_list_p.add_argument("--event-type", help="Filter by event type")
    audit_list_p.add_argument("--agent-id", help="Filter by agent UUID")
    audit_list_p.add_argument("--page", type=int, default=1)
    audit_list_p.add_argument("--per-page", type=int, default=50)
    audit_sub.add_parser("verify-chain", help="Verify audit hash chain")

    # operator-overrides
    overrides_parser = subparsers.add_parser("operator-overrides", help="Inspect operator overrides")
    overrides_sub = overrides_parser.add_subparsers(dest="overrides_action")
    overrides_list_p = overrides_sub.add_parser("list", help="List operator overrides")
    overrides_list_p.add_argument("--include-released", action="store_true")
    overrides_sub.add_parser("status", help="Get active operator override status")

    # connectors
    connectors_parser = subparsers.add_parser("connectors", help="Manage connectors")
    connectors_sub = connectors_parser.add_subparsers(dest="connectors_action")
    connectors_list = connectors_sub.add_parser("list", help="List connectors")
    connectors_list.add_argument("--category", help="Filter by category")
    connectors_get = connectors_sub.add_parser("get", help="Get connector details")
    connectors_get.add_argument("connector_id", help="Connector ID")

    # sop
    sop_parser = subparsers.add_parser("sop", help="Create agent from SOP")
    sop_sub = sop_parser.add_subparsers(dest="sop_action")

    parse_p = sop_sub.add_parser("parse", help="Parse SOP document")
    parse_p.add_argument("--file", help="Path to PDF/markdown file")
    parse_p.add_argument("--text", help="SOP text (inline)")
    parse_p.add_argument("--domain", help="Domain hint")

    # workflows
    workflows_parser = subparsers.add_parser("workflows", help="Generate and run workflows")
    workflows_sub = workflows_parser.add_subparsers(dest="workflows_action")

    templates_p = workflows_sub.add_parser("templates", help="List workflow templates")
    templates_p.add_argument("--domain", help="Filter by domain")

    workflows_sub.add_parser("list", help="List workflows")

    wf_get_p = workflows_sub.add_parser("get", help="Get workflow details")
    wf_get_p.add_argument("workflow_id", help="Workflow ID")

    wf_gen_p = workflows_sub.add_parser("generate", help="Generate workflow from description")
    wf_gen_p.add_argument("description", help="Plain-English workflow description")
    wf_gen_p.add_argument("--deploy", action="store_true", help="Create active workflow from generated definition")

    wf_create_p = workflows_sub.add_parser("create", help="Create workflow from JSON definition")
    wf_create_p.add_argument("--name", required=True, help="Workflow name")
    wf_create_p.add_argument("--definition", help="Workflow definition JSON")
    wf_create_p.add_argument("--definition-file", help="Path to workflow definition JSON")
    wf_create_p.add_argument("--domain", help="Workflow domain")
    wf_create_p.add_argument("--description", help="Workflow description")
    wf_create_p.add_argument("--trigger-type", help="Trigger type")
    wf_create_p.add_argument("--company-id", help="Company UUID")

    wf_run_p = workflows_sub.add_parser("run", help="Run a workflow")
    wf_run_p.add_argument("workflow_id", help="Workflow ID")
    wf_run_p.add_argument("--input", dest="input_json", help="JSON trigger payload")

    wf_run_get_p = workflows_sub.add_parser("get-run", help="Get workflow run status")
    wf_run_get_p.add_argument("run_id", help="Workflow run ID")

    # knowledge
    knowledge_parser = subparsers.add_parser("knowledge", help="Search tenant knowledge base")
    knowledge_sub = knowledge_parser.add_subparsers(dest="knowledge_action")
    knowledge_search = knowledge_sub.add_parser("search", help="Search tenant knowledge base")
    knowledge_search.add_argument("query", help="Search query")
    knowledge_search.add_argument("--top-k", type=int, default=5, help="Number of results")

    # a2a
    a2a_parser = subparsers.add_parser("a2a", help="A2A protocol")
    a2a_sub = a2a_parser.add_subparsers(dest="a2a_action")
    a2a_sub.add_parser("card", help="Get agent discovery card")
    a2a_sub.add_parser("agents", help="List A2A agents")

    # mcp
    mcp_parser = subparsers.add_parser("mcp", help="MCP protocol")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_action")
    mcp_sub.add_parser("tools", help="List MCP tools")

    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return

    from agenticorg import AgenticOrg

    try:
        client_kwargs: dict[str, Any] = {
            "api_key": args.api_key or os.getenv("AGENTICORG_API_KEY"),
            "base_url": args.base_url,
        }
        grantex_token = args.grantex_token or os.getenv("AGENTICORG_GRANTEX_TOKEN")
        if grantex_token:
            client_kwargs["grantex_token"] = grantex_token
        client = AgenticOrg(**client_kwargs)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        if args.command == "agents":
            _handle_agents(client, args)
        elif args.command == "runs":
            _handle_runs(client, args)
        elif args.command == "companies":
            _handle_companies(client, args)
        elif args.command == "chat":
            _handle_chat(client, args)
        elif args.command == "approvals":
            _handle_approvals(client, args)
        elif args.command == "audit":
            _handle_audit(client, args)
        elif args.command == "operator-overrides":
            _handle_operator_overrides(client, args)
        elif args.command == "connectors":
            _handle_connectors(client, args)
        elif args.command == "sop":
            _handle_sop(client, args)
        elif args.command == "workflows":
            _handle_workflows(client, args)
        elif args.command == "knowledge":
            _handle_knowledge(client, args)
        elif args.command == "a2a":
            _handle_a2a(client, args)
        elif args.command == "mcp":
            _handle_mcp(client, args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        client.close()


def _handle_agents(client: Any, args: argparse.Namespace) -> None:
    if args.agents_action == "list":
        agents = client.agents.list(domain=args.domain)
        for agent in agents:
            name = agent.get("employee_name") or agent.get("name", "")
            agent_type = agent.get("agent_type", "")
            status = agent.get("status", "")
            agent_id_short = str(agent.get("id", ""))[:8]
            print(f"  {agent_id_short + '...':<12} {name:<25} {agent_type:<20} {status}")
        print(f"\n{len(agents)} agents")
    elif args.agents_action == "get":
        _print_json(client.agents.get(args.agent_id))
    elif args.agents_action == "run":
        inputs = _load_json(args.input_json, default={})
        run_kwargs: dict[str, Any] = {
            "action": args.run_action,
            "inputs": inputs,
            "company_id": args.company_id,
        }
        if args.prefer_async:
            run_kwargs["prefer_async"] = True
        if args.no_wait:
            run_kwargs["wait"] = False
        if args.idempotency_key:
            run_kwargs["idempotency_key"] = args.idempotency_key
        result = client.agents.run(args.agent_type, **run_kwargs)
        _print_json(result)
    elif args.agents_action == "generate":
        _print_json(
            client.agents.generate(
                args.description,
                deploy=args.deploy,
                company_id=args.company_id,
            )
        )
    else:
        raise ValueError("Unknown agents action")


def _handle_runs(client: Any, args: argparse.Namespace) -> None:
    if args.runs_action == "get":
        _print_json(client.runs.get(args.run_id))
    elif args.runs_action == "stream":
        for ev in client.runs.stream(
            args.run_id,
            after=args.after,
            last_event_id=args.last_event_id,
        ):
            _print_json({"event": ev.event, "id": ev.id, "data": ev.data})
    elif args.runs_action == "wait":
        _print_json(
            client.runs.wait(
                args.run_id,
                timeout=args.timeout,
                poll_interval=args.poll_interval,
            )
        )
    elif args.runs_action == "cancel":
        _print_json(client.runs.cancel(args.run_id))
    else:
        raise ValueError("Unknown runs action")


def _handle_companies(client: Any, args: argparse.Namespace) -> None:
    if args.companies_action == "list":
        _print_json(
            client.companies.list(
                page=args.page,
                per_page=args.per_page,
                search=args.search,
            )
        )
    elif args.companies_action == "get":
        _print_json(client.companies.get(args.company_id))
    else:
        raise ValueError("Unknown companies action")


def _handle_chat(client: Any, args: argparse.Namespace) -> None:
    if args.chat_action == "query":
        wait = False if args.no_wait else None
        _print_json(
            client.chat.query(
                args.query,
                company_id=args.company_id,
                agent_id=args.agent_id,
                prefer_async=bool(args.prefer_async),
                wait=wait,
                idempotency_key=args.idempotency_key,
            )
        )
    else:
        raise ValueError("Unknown chat action")


def _handle_approvals(client: Any, args: argparse.Namespace) -> None:
    if args.approvals_action == "list":
        _print_json(client.approvals.list(status=args.status))
    elif args.approvals_action == "decide":
        _print_json(
            client.approvals.decide(
                args.approval_id,
                decision=args.decision,
                notes=args.notes,
            )
        )
    else:
        raise ValueError("Unknown approvals action")


def _handle_audit(client: Any, args: argparse.Namespace) -> None:
    if args.audit_action == "list":
        _print_json(
            client.audit.list(
                event_type=args.event_type,
                agent_id=args.agent_id,
                page=args.page,
                per_page=args.per_page,
            )
        )
    elif args.audit_action == "verify-chain":
        _print_json(client.audit.verify_chain())
    else:
        raise ValueError("Unknown audit action")


def _handle_operator_overrides(client: Any, args: argparse.Namespace) -> None:
    if args.overrides_action == "list":
        _print_json(client.operator_overrides.list(include_released=bool(args.include_released)))
    elif args.overrides_action == "status":
        _print_json(client.operator_overrides.status())
    else:
        raise ValueError("Unknown operator-overrides action")


def _handle_connectors(client: Any, args: argparse.Namespace) -> None:
    if args.connectors_action == "list":
        _print_json(client.connectors.list(category=args.category))
    elif args.connectors_action == "get":
        _print_json(client.connectors.get(args.connector_id))
    else:
        raise ValueError("Unknown connectors action")


def _handle_sop(client: Any, args: argparse.Namespace) -> None:
    if args.sop_action == "parse":
        if args.file:
            result = client.sop.upload(args.file, domain_hint=args.domain or "")
        elif args.text:
            result = client.sop.parse_text(args.text, domain_hint=args.domain or "")
        else:
            print("Error: --file or --text required", file=sys.stderr)
            sys.exit(1)
        _print_json(result)
    else:
        raise ValueError("Unknown SOP action")


def _handle_workflows(client: Any, args: argparse.Namespace) -> None:
    if args.workflows_action == "templates":
        _print_json(client.workflows.templates(domain=args.domain))
    elif args.workflows_action == "list":
        _print_json(client.workflows.list())
    elif args.workflows_action == "get":
        _print_json(client.workflows.get(args.workflow_id))
    elif args.workflows_action == "generate":
        _print_json(client.workflows.generate(args.description, deploy=args.deploy))
    elif args.workflows_action == "create":
        definition = _load_workflow_definition(args.definition, args.definition_file)
        _print_json(
            client.workflows.create(
                name=args.name,
                definition=definition,
                domain=args.domain,
                description=args.description,
                trigger_type=args.trigger_type,
                company_id=args.company_id,
            )
        )
    elif args.workflows_action == "run":
        _print_json(
            client.workflows.run(
                args.workflow_id,
                payload=_load_json(args.input_json, default={}),
            )
        )
    elif args.workflows_action == "get-run":
        _print_json(client.workflows.get_run(args.run_id))
    else:
        raise ValueError("Unknown workflows action")


def _handle_knowledge(client: Any, args: argparse.Namespace) -> None:
    if args.knowledge_action == "search":
        _print_json(client.knowledge.search(args.query, top_k=args.top_k))
    else:
        raise ValueError("Unknown knowledge action")


def _handle_a2a(client: Any, args: argparse.Namespace) -> None:
    if args.a2a_action == "card":
        _print_json(client.a2a.agent_card())
    elif args.a2a_action == "agents":
        agents = client.a2a.agents()
        for agent in agents:
            print(f"  {agent['id']:<25} {agent['name']:<25} {agent['domain']}")
    else:
        raise ValueError("Unknown A2A action")


def _handle_mcp(client: Any, args: argparse.Namespace) -> None:
    if args.mcp_action == "tools":
        tools = client.mcp.tools()
        for tool in tools:
            print(f"  {tool['name']:<35} {tool['description'][:60]}")
        print(f"\n{len(tools)} tools")
    else:
        raise ValueError("Unknown MCP action")


def _load_json(raw: str | None, *, default: dict[str, Any]) -> dict[str, Any]:
    if not raw:
        return default
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("JSON input must be an object")
    return data


def _load_workflow_definition(raw: str | None, file_path: str | None) -> dict[str, Any]:
    if raw and file_path:
        raise ValueError("Use only one of --definition or --definition-file")
    if file_path:
        raw = Path(file_path).read_text(encoding="utf-8")
    if not raw:
        raise ValueError("--definition or --definition-file is required")
    return _load_json(raw, default={})


def _print_json(value: Any) -> None:
    if is_dataclass(value):
        value = asdict(value)
    print(json.dumps(value, indent=2, default=str))


if __name__ == "__main__":
    main()
