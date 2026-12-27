## Choose an integration surface

Use REST/OpenAPI for application contracts, the repository SDKs for client access, MCP for compatible tool clients, and A2A v1 HTTP+JSON for agent-to-agent exchanges after merchant or tenant authorization. Older AgenticOrg A2A-shaped card/task routes are proprietary; they are not the v1 wire contract. The authenticated **A2A / MCP** screen shows integration material. Public discovery does not grant access to business data or actions. See [external A2A buyer access](/docs/seller-a2a-commerce-journey).

| Surface | Suitable first task | Boundary |
| --- | --- | --- |
| REST/OpenAPI & SSE | Inspect a resource or stream a bounded run (`run:stream`, `messages:stream`) | Deployed API/schema is the contract |
| Python/TypeScript SDK | Company-scoped read, async SSE streaming (`AsyncAgenticOrg` / TS SDK), media, voice, memory or spend calls | Installed client version may differ from repository source |
| MCP stdio & Streamable HTTP | List or call tools via local stdio adapter or opt-in `POST /api/v1/mcp/stream` (MCP `2025-03-26`) | Client transport support, opt-in flag and scopes are required |
| A2A v1 HTTP+JSON & SSE | Read generic card, obtain scoped credential, send synchronous or opt-in `POST /api/v1/a2a/message:stream` SSE messages | Merchant buyer credential permits non-binding seller Q&A only |
| Commerce bridges | Read merchant artifacts and prepare handoffs | Channel approval and provider execution remain separate |

## Authenticate and preserve context

Use a credential issued for the reviewed deployment and minimum scopes. Keep it in environment/secret storage. Supply authorized company context for execution paths that require it. Never accept a company ID from untrusted model content without server-side authorization.

Route scope checks apply to every credential, Grantex agent tokens included, on the route families that have a scope mapping (`SCOPE_FAMILIES` in `api/route_enforcement.py`), such as agents, chat, media, workflows, approvals, audit, connectors, documents, speech, transactions, lineage, spend and content; the A2A and MCP families join them only while their switch is on (see below). On a mapped family an agent token needs the family's scope (for example `agents:read` or `audit:read`) or `agenticorg:admin`, or it gets `403`. Other route families, knowledge among them, have no scope mapping yet: there, any authenticated credential of the tenant passes the scope check, API keys and agent tokens are not limited to a domain, and only the route's own checks, such as an administrator requirement, apply. Issue machine credentials with that boundary in mind. A tenant administrator signed in as a person grants an agent route scopes with `PATCH /api/v1/agents/{id}` and `{"route_scopes": [...]}`, on a shared agent registered on Grantex. Only canonical route-family scopes are accepted there, never `agenticorg:admin` (`422`). Administrator access is the exact scope `agenticorg:admin`; a look-alike such as `agenticorg:admin:full` is not an administrator.

### Obtain a workspace API key

An authorized administrator opens **Settings > API Keys**. Enter a meaningful
**Key Name**, choose **Expires In**, then select **Generate Key**. A short-lived
key is preferable for a first integration exercise. The secret is displayed
only once; place it in approved secret storage rather than a shared document.
The key table shows its prefix, status, last-used time and creation time. Use
**Revoke** for an unused or compromised key and confirm the client can no longer
authenticate.

The current form does not offer a custom per-key scope editor. A named key is
not inherently a narrowly scoped business grant. Review server-side credential
permissions and use the appropriate delegated-grant path when action-level
authority is required. Human case decisions require the named approver's
authenticated session; an admin key must not substitute for it.

The Python SDK supports an API key or delegated grant, with both synchronous (`AgenticOrg`) and asynchronous (`AsyncAgenticOrg`) clients. Example of a read-oriented client:

```python
import os
from agenticorg import AgenticOrg

client = AgenticOrg(
    api_key=os.environ["AGENTICORG_API_KEY"],
    base_url=os.environ["AGENTICORG_BASE_URL"],
)
agents = client.agents.list()
```

Repository source for both the Python (`AgenticOrg` / `AsyncAgenticOrg`) and TypeScript (`agenticorg-sdk`) SDKs exposes all 29 resources, including Wave 4 durable hybrid runs (`client.runs`, transparent HTTP `202` auto-follow, `Prefer: respond-async`, `Idempotency-Key`), streaming agent runs (`agents.stream`), companies, IDP, audit, operator overrides, webhooks, prompt templates, media, voice session, cognitive memory, eval dataset, guardrail evaluation, approval, tool-registry and spend helpers. Pin the reviewed Python `agenticorg==0.6.0` or TypeScript `agenticorg-sdk@0.6.0` release after checking registry availability. The MCP adapter release target is `agenticorg-mcp-server@5.3.0` (adding `get_run_status` and `cancel_run`); its execution and SOP submission tools require `company_id`. Verify publication, installed version and backend deployment separately; a repository merge alone does not update an installed client.

## Connect MCP and streaming A2A

There are two MCP directions. The repository MCP adapter exposes AgenticOrg to external clients over stdio, and operators can also turn on the native Streamable HTTP server endpoint at `POST /api/v1/mcp/stream` (`AGENTICORG_MCP_STREAMABLE_HTTP_ENABLED=true`, off by default, MCP `2025-03-26` JSON-RPC 2.0 / SSE). **Connectors > Remote MCP** instead lets an AgenticOrg agent consume a tenant-owned external server through authenticated Streamable HTTP (including OAuth 2.1 PKCE S256 token refresh where configured). Follow the [remote connector setup and verification workflow](/docs/connectors); generic connector registration does not discover remote tools. The incoming path supports bearer authentication and reviewed read execution, not arbitrary write execution.

Use the repository MCP adapter with a client that supports its stdio transport. Configure `AGENTICORG_BASE_URL` and one accepted authentication value: `AGENTICORG_API_KEY` or `AGENTICORG_GRANTEX_TOKEN`. Use the client's secure configuration mechanism instead of committing a key in JSON.

The adapter's execution/SOP-submission tools require `company_id`. Its `run_agent` path goes through A2A. Scope checks on the A2A and MCP routes are off by default (`AGENTICORG_ROUTE_SCOPE_A2A_MCP`). While the setting is off, any authenticated credential reaches `POST /api/v1/a2a/tasks`, `GET /api/v1/a2a/tasks/{id}` and `POST /api/v1/mcp/call`; when it is on, those routes need `a2a:read`, `a2a:write` or `mcp:write` (or `agenticorg:admin`). Administrators must evaluate and configure it, not assume every discovery route is protected identically.

For A2A v1.0 streaming, turning on `AGENTICORG_A2A_STREAMING_ENABLED=true` (off by default) advertises streaming on the Agent Card and enables `POST /api/v1/a2a/message:stream` with SSE updates, `FilePart`/`DataPart` attachments and `taskId` continuation under RFC 9421 verification. `OutboundA2AClient` lets AgenticOrg call external A2A peers under the platform's SSRF egress guard.

The `seller.*` tools read cached commerce artifacts; they do not authorize payment, orders or holds. Governed-case human decisions have no shortcut through the machine-authenticated MCP adapter.

## Integration acceptance test

1. Pin a reviewed SDK/adapter version and endpoint.
2. Make a bounded permitted read.
3. Test missing/expired credentials and an insufficient scope.
4. Test cross-company access refusal.
5. Inspect error shapes, retry behavior and rate limits.
6. Prove any external action separately with authoritative confirmation.

A generic MCP bridge is not a universal buyer plugin or marketplace approval. Check the current client/provider documentation before enabling a production surface.

An external A2A buyer agent needs a credential issued by the merchant's tenant
admin. This is a bearer capability, not proof that the client belongs to a
named third-party vendor. Revocation, artifact freshness, and tenant/merchant
binding are checked by the server on each request. No purchase is executed by
the synchronous or streaming A2A message paths.

For a working external client and a temporary synthetic seller catalog, follow
the [local A2A demo](/docs/external-buyer-a2a-demo). The buyer process imports
no AgenticOrg runtime code and exercises discovery, sourced questions, purchase
refusal, and revocation over HTTP.
