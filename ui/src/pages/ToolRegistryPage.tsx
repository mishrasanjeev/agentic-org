// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { useCallback, useEffect, useState, type FormEvent } from "react";
import { RefreshCw, ShieldCheck, Webhook, FileJson2, Play } from "lucide-react";
import { Button } from "@/components/ui/button";
import api, { extractApiError } from "@/lib/api";

export interface ToolRegistrationItem {
  id: string;
  name: string;
  description: string;
  input_schema: Record<string, unknown>;
  output_schema?: Record<string, unknown> | null;
  risk: string;
  timeout_seconds: number;
  max_output_bytes: number;
  untrusted_output: boolean;
  enabled: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

type ActivePanel = "catalog" | "http" | "openapi";

const DEFAULT_INPUT_SCHEMA = JSON.stringify(
  {
    type: "object",
    properties: {
      order_id: { type: "string", description: "Unique order reference" },
    },
    required: ["order_id"],
    additionalProperties: false,
  },
  null,
  2,
);

const DEFAULT_OPENAPI_SPEC = JSON.stringify(
  {
    openapi: "3.1.0",
    info: { title: "Merchant Operations API", version: "1.0.0" },
    servers: [{ url: "https://api.merchant.example/v1" }],
    paths: {
      "/orders/lookup": {
        post: {
          operationId: "lookup_order",
          summary: "Look up an order status by identifier",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  properties: { order_id: { type: "string" } },
                  required: ["order_id"],
                },
              },
            },
          },
        },
      },
    },
  },
  null,
  2,
);

export default function ToolRegistryPage() {
  const [registrations, setRegistrations] = useState<ToolRegistrationItem[]>([]);
  const [registrationRequired, setRegistrationRequired] = useState(false);
  const [risks, setRisks] = useState<string[]>(["read", "write", "destructive"]);
  const [loading, setLoading] = useState(true);
  const [panel, setPanel] = useState<ActivePanel>("catalog");
  const [filterText, setFilterText] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");
  const [busy, setBusy] = useState(false);

  // Custom HTTPS / Webhook form state
  const [toolName, setToolName] = useState("custom_http:lookup_order");
  const [description, setDescription] = useState("");
  const [endpointUrl, setEndpointUrl] = useState("https://api.merchant.example/v1/orders/lookup");
  const [httpMethod, setHttpMethod] = useState<"GET" | "POST" | "PUT" | "PATCH" | "DELETE">("POST");
  const [risk, setRisk] = useState("read");
  const [timeoutSeconds, setTimeoutSeconds] = useState(30);
  const [schemaText, setSchemaText] = useState(DEFAULT_INPUT_SCHEMA);
  const [authHeader, setAuthHeader] = useState("Authorization");
  const [authSecret, setAuthSecret] = useState("");
  const [hmacSecret, setHmacSecret] = useState("");

  // OpenAPI 3.1 import form state
  const [openApiText, setOpenApiText] = useState(DEFAULT_OPENAPI_SPEC);
  const [baseUrlOverride, setBaseUrlOverride] = useState("");
  const [namePrefix, setNamePrefix] = useState("custom_http");
  const [importAuthSecret, setImportAuthSecret] = useState("");
  const [importHmacSecret, setImportHmacSecret] = useState("");

  // Test invoke state
  const [selectedTool, setSelectedTool] = useState("");
  const [invokeParamsText, setInvokeParamsText] = useState('{\n  "order_id": "ORD-1001"\n}');
  const [invokeOutput, setInvokeOutput] = useState("");

  const loadRegistry = useCallback(async () => {
    setLoading(true);
    setErrorMsg("");
    try {
      const resp = await api.get("/tools/registry");
      const data = resp.data ?? {};
      setRegistrations(Array.isArray(data.registrations) ? data.registrations : []);
      setRegistrationRequired(Boolean(data.registration_required));
      if (Array.isArray(data.risks) && data.risks.length > 0) {
        setRisks(data.risks);
      }
    } catch (err: unknown) {
      setErrorMsg(extractApiError(err, "Unable to load tool registry"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadRegistry();
  }, [loadRegistry]);

  async function handleSaveHttpTool(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setErrorMsg("");
    setStatusMsg("");
    try {
      const parsedSchema = JSON.parse(schemaText) as Record<string, unknown>;
      await api.put(`/tools/registry-http/${encodeURIComponent(toolName.trim())}`, {
        description: description.trim(),
        input_schema: parsedSchema,
        risk,
        timeout_seconds: Number(timeoutSeconds) || 30,
        url: endpointUrl.trim(),
        method: httpMethod,
        auth_header: authHeader.trim() || "Authorization",
        auth_secret: authSecret,
        hmac_signing_secret: hmacSecret,
      });
      setAuthSecret("");
      setHmacSecret("");
      setStatusMsg(`Saved custom HTTPS tool ${toolName.trim()}`);
      setPanel("catalog");
      await loadRegistry();
    } catch (err: unknown) {
      if (err instanceof SyntaxError) {
        setErrorMsg("Input schema must be valid JSON");
      } else {
        setErrorMsg(extractApiError(err, "Failed to save custom HTTPS tool"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleImportOpenApi(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setErrorMsg("");
    setStatusMsg("");
    try {
      const parsedSpec = JSON.parse(openApiText) as Record<string, unknown>;
      const resp = await api.post("/tools/registry-openapi/import", {
        spec: parsedSpec,
        base_url_override: baseUrlOverride.trim() || null,
        name_prefix: namePrefix.trim() || "custom_http",
        auth_secret: importAuthSecret,
        hmac_signing_secret: importHmacSecret,
      });
      const count = Number(resp.data?.imported_count ?? resp.data?.imported?.length ?? 0);
      setImportAuthSecret("");
      setImportHmacSecret("");
      setStatusMsg(`Imported ${count} OpenAPI tool operation(s)`);
      setPanel("catalog");
      await loadRegistry();
    } catch (err: unknown) {
      if (err instanceof SyntaxError) {
        setErrorMsg("OpenAPI specification must be valid JSON");
      } else {
        setErrorMsg(extractApiError(err, "Failed to import OpenAPI specification"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleInvokeTool(targetName: string) {
    setBusy(true);
    setErrorMsg("");
    setInvokeOutput("");
    try {
      const parsedParams = JSON.parse(invokeParamsText) as Record<string, unknown>;
      const resp = await api.post(`/tools/registry-http/${encodeURIComponent(targetName)}/invoke`, {
        params: parsedParams,
      });
      setInvokeOutput(JSON.stringify(resp.data, null, 2));
    } catch (err: unknown) {
      if (err instanceof SyntaxError) {
        setErrorMsg("Test arguments must be valid JSON");
      } else {
        setErrorMsg(extractApiError(err, "Tool invocation failed"));
      }
    } finally {
      setBusy(false);
    }
  }

  const filtered = registrations.filter((item) => {
    if (!filterText.trim()) return true;
    const q = filterText.trim().toLowerCase();
    return item.name.toLowerCase().includes(q) || (item.description || "").toLowerCase().includes(q);
  });

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6">
      <header className="flex flex-wrap items-start justify-between gap-4 border-b pb-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Tool Registry &amp; Custom Webhooks</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Governed JSON-Schema tool envelopes, tenant-KEK encrypted HTTPS webhooks, and OpenAPI 3.1 imports.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <span
            className="inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium tabular-nums"
            aria-label="Registry enforcement mode"
          >
            <ShieldCheck size={14} />
            {registrationRequired ? "Strict schema enforcement" : "Schema envelope active"} · {registrations.length} tools
          </span>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void loadRegistry()}
            disabled={loading || busy}
            aria-label="Refresh tool registry"
          >
            <RefreshCw size={14} className="mr-1.5" />
            Refresh
          </Button>
        </div>
      </header>

      <nav className="flex flex-wrap gap-2 border-b pb-3" aria-label="Tool registry sections">
        <Button
          type="button"
          variant={panel === "catalog" ? "default" : "outline"}
          size="sm"
          onClick={() => setPanel("catalog")}
        >
          Registered Tools ({registrations.length})
        </Button>
        <Button
          type="button"
          variant={panel === "http" ? "default" : "outline"}
          size="sm"
          onClick={() => setPanel("http")}
        >
          <Webhook size={14} className="mr-1.5" />
          Register Custom HTTPS Tool
        </Button>
        <Button
          type="button"
          variant={panel === "openapi" ? "default" : "outline"}
          size="sm"
          onClick={() => setPanel("openapi")}
        >
          <FileJson2 size={14} className="mr-1.5" />
          Import OpenAPI 3.1
        </Button>
      </nav>

      {statusMsg && (
        <div role="status" className="rounded-md border px-4 py-3 text-sm font-medium">
          {statusMsg}
        </div>
      )}

      {errorMsg && (
        <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {errorMsg}
        </div>
      )}

      {panel === "catalog" && (
        <section className="space-y-4" aria-label="Registered tools catalog">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <input
              type="search"
              value={filterText}
              onChange={(e) => setFilterText(e.target.value)}
              placeholder="Filter registered tools by name or description..."
              aria-label="Filter registered tools"
              className="w-full max-w-md rounded-md border bg-background px-3 py-2 text-sm"
            />
          </div>

          {loading ? (
            <p className="py-8 text-sm text-muted-foreground">Loading registered tools...</p>
          ) : filtered.length === 0 ? (
            <div className="rounded-lg border p-8 text-center">
              <p className="text-sm font-medium">No registered tools match the current view.</p>
              <p className="mt-1 text-xs text-muted-foreground">
                Register a custom HTTPS webhook tool or import an OpenAPI 3.1 specification to enforce strict JSON Schema contracts.
              </p>
            </div>
          ) : (
            <div className="divide-y rounded-lg border">
              {filtered.map((item) => (
                <div key={item.id} className="space-y-3 p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-sm font-semibold break-all">{item.name}</span>
                        <span className="rounded border px-2 py-0.5 text-xs uppercase">{item.risk}</span>
                        {!item.enabled && (
                          <span className="rounded border px-2 py-0.5 text-xs text-muted-foreground">Disabled</span>
                        )}
                      </div>
                      {item.description && (
                        <p className="mt-1 text-sm text-muted-foreground">{item.description}</p>
                      )}
                      <p className="mt-1 text-xs text-muted-foreground tabular-nums">
                        Timeout: {item.timeout_seconds}s · Max output: {Math.round(item.max_output_bytes / 1024)} KiB ·{" "}
                        {item.untrusted_output ? "Untrusted output guard active" : "Trusted output"}
                      </p>
                    </div>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        setSelectedTool(selectedTool === item.name ? "" : item.name);
                        setInvokeOutput("");
                      }}
                    >
                      <Play size={13} className="mr-1.5" />
                      Test Tool
                    </Button>
                  </div>

                  <details className="text-xs">
                    <summary className="cursor-pointer font-medium text-muted-foreground">View input JSON Schema</summary>
                    <pre className="mt-2 max-h-52 overflow-auto rounded border bg-muted/30 p-3 font-mono text-xs">
                      {JSON.stringify(item.input_schema, null, 2)}
                    </pre>
                  </details>

                  {selectedTool === item.name && (
                    <div className="space-y-3 border-t pt-3">
                      <label className="block text-xs font-medium">
                        Test invocation payload (JSON)
                        <textarea
                          rows={3}
                          aria-label={`Test arguments for ${item.name}`}
                          value={invokeParamsText}
                          onChange={(e) => setInvokeParamsText(e.target.value)}
                          className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-xs"
                        />
                      </label>
                      <div className="flex items-center gap-2">
                        <Button
                          type="button"
                          size="sm"
                          disabled={busy}
                          onClick={() => void handleInvokeTool(item.name)}
                        >
                          Run Governed Invocation
                        </Button>
                      </div>
                      {invokeOutput && (
                        <pre
                          aria-label="Test invocation output"
                          className="max-h-56 overflow-auto rounded border bg-muted/30 p-3 font-mono text-xs"
                        >
                          {invokeOutput}
                        </pre>
                      )}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {panel === "http" && (
        <form onSubmit={(e) => void handleSaveHttpTool(e)} className="space-y-4 rounded-lg border p-5" aria-label="Register custom HTTPS tool form">
          <div className="grid gap-4 md:grid-cols-2">
            <label className="text-sm font-medium">
              Tool name
              <input
                required
                value={toolName}
                onChange={(e) => setToolName(e.target.value)}
                placeholder="custom_http:lookup_order"
                className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-sm"
              />
            </label>
            <label className="text-sm font-medium">
              Risk tier
              <select
                value={risk}
                onChange={(e) => setRisk(e.target.value)}
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
              >
                {risks.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <label className="block text-sm font-medium">
            Description
            <input
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Look up merchant order details over signed HTTPS"
              className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
            />
          </label>

          <div className="grid gap-4 md:grid-cols-4">
            <label className="text-sm font-medium">
              HTTP method
              <select
                value={httpMethod}
                onChange={(e) => setHttpMethod(e.target.value as "GET" | "POST" | "PUT" | "PATCH" | "DELETE")}
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
              >
                <option value="POST">POST</option>
                <option value="GET">GET</option>
                <option value="PUT">PUT</option>
                <option value="PATCH">PATCH</option>
                <option value="DELETE">DELETE</option>
              </select>
            </label>
            <label className="text-sm font-medium md:col-span-2">
              HTTPS endpoint URL
              <input
                required
                type="url"
                value={endpointUrl}
                onChange={(e) => setEndpointUrl(e.target.value)}
                placeholder="https://api.merchant.example/v1/orders/lookup"
                className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-sm"
              />
            </label>
            <label className="text-sm font-medium">
              Timeout (seconds)
              <input
                type="number"
                min={1}
                max={120}
                value={timeoutSeconds}
                onChange={(e) => setTimeoutSeconds(Number(e.target.value))}
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm tabular-nums"
              />
            </label>
          </div>

          <div className="grid gap-4 md:grid-cols-3">
            <label className="text-sm font-medium">
              Auth header name
              <input
                value={authHeader}
                onChange={(e) => setAuthHeader(e.target.value)}
                className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-sm"
              />
            </label>
            <label className="text-sm font-medium">
              Auth secret / bearer token (encrypted at rest)
              <input
                type="password"
                autoComplete="new-password"
                value={authSecret}
                onChange={(e) => setAuthSecret(e.target.value)}
                placeholder="Bearer ..."
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
              />
            </label>
            <label className="text-sm font-medium">
              HMAC-SHA256 signing secret (optional)
              <input
                type="password"
                autoComplete="new-password"
                value={hmacSecret}
                onChange={(e) => setHmacSecret(e.target.value)}
                placeholder="Signs X-AgenticOrg-Signature-256"
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
              />
            </label>
          </div>

          <label className="block text-sm font-medium">
            Input JSON Schema
            <textarea
              rows={8}
              value={schemaText}
              onChange={(e) => setSchemaText(e.target.value)}
              className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-xs"
            />
          </label>

          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setPanel("catalog")}>
              Cancel
            </Button>
            <Button type="submit" disabled={busy}>
              Save Custom HTTPS Tool
            </Button>
          </div>
        </form>
      )}

      {panel === "openapi" && (
        <form onSubmit={(e) => void handleImportOpenApi(e)} className="space-y-4 rounded-lg border p-5" aria-label="Import OpenAPI 3.1 form">
          <div className="grid gap-4 md:grid-cols-2">
            <label className="text-sm font-medium">
              Tool namespace prefix
              <input
                value={namePrefix}
                onChange={(e) => setNamePrefix(e.target.value)}
                placeholder="custom_http"
                className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-sm"
              />
            </label>
            <label className="text-sm font-medium">
              HTTPS server base URL override (optional)
              <input
                value={baseUrlOverride}
                onChange={(e) => setBaseUrlOverride(e.target.value)}
                placeholder="https://api.merchant.example/v1"
                className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-sm"
              />
            </label>
          </div>

          <div className="grid gap-4 md:grid-cols-2">
            <label className="text-sm font-medium">
              Shared auth secret (encrypted at rest, optional)
              <input
                type="password"
                autoComplete="new-password"
                value={importAuthSecret}
                onChange={(e) => setImportAuthSecret(e.target.value)}
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
              />
            </label>
            <label className="text-sm font-medium">
              Shared HMAC-SHA256 signing secret (optional)
              <input
                type="password"
                autoComplete="new-password"
                value={importHmacSecret}
                onChange={(e) => setImportHmacSecret(e.target.value)}
                className="mt-1 w-full rounded border bg-background px-3 py-2 text-sm"
              />
            </label>
          </div>

          <label className="block text-sm font-medium">
            OpenAPI 3.0 / 3.1 JSON Specification
            <textarea
              rows={12}
              value={openApiText}
              onChange={(e) => setOpenApiText(e.target.value)}
              className="mt-1 w-full rounded border bg-background px-3 py-2 font-mono text-xs"
            />
          </label>

          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => setPanel("catalog")}>
              Cancel
            </Button>
            <Button type="submit" disabled={busy}>
              Import OpenAPI Operations
            </Button>
          </div>
        </form>
      )}
    </div>
  );
}
