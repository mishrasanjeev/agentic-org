// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { useCallback, useEffect, useState } from "react";
import { DollarSign, RefreshCw, ShieldAlert } from "lucide-react";
import { Button } from "@/components/ui/button";
import api, { extractApiError } from "@/lib/api";

interface SpendRollupRow {
  group_key?: string;
  model?: string;
  provider?: string;
  total_cost_inr?: string | number;
  total_cost_usd?: string | number;
  usage_count?: number;
}

export default function SpendOperationsPage() {
  const [enabled, setEnabled] = useState(false);
  const [attributedPct, setAttributedPct] = useState<number | null>(null);
  const [rollups, setRollups] = useState<SpendRollupRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState("");

  const loadSpendData = useCallback(async () => {
    setLoading(true);
    setErrorMsg("");
    try {
      const statusResp = await api.get("/spend/status");
      const isOn = Boolean(statusResp.data?.enabled);
      setEnabled(isOn);
      if (isOn) {
        const [covResp, rollResp] = await Promise.all([
          api.get("/spend/coverage").catch(() => ({ data: {} })),
          api.get("/spend/rollups").catch(() => ({ data: { items: [] } })),
        ]);
        if (covResp.data?.attributed_share != null) {
          setAttributedPct(Math.round(Number(covResp.data.attributed_share) * 1000) / 10);
        }
        const items = rollResp.data?.items ?? rollResp.data?.rollups ?? [];
        setRollups(Array.isArray(items) ? items : []);
      }
    } catch (err: unknown) {
      setErrorMsg(extractApiError(err, "Unable to load AI spend intelligence"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSpendData();
  }, [loadSpendData]);

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-6">
      <header className="flex flex-wrap items-start justify-between gap-4 border-b pb-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">AI Spend Intelligence &amp; Cost Circuit Breakers</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Per-model token, multimodal, STT, and TTS metering, cost-centre attribution coverage, and live per-run spend ceilings.
          </p>
        </div>
        <Button variant="outline" size="sm" disabled={loading} onClick={() => void loadSpendData()}>
          <RefreshCw size={14} className="mr-1.5" />
          Refresh
        </Button>
      </header>

      {errorMsg && (
        <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive">
          {errorMsg}
        </div>
      )}

      <section className="grid gap-4 md:grid-cols-3" aria-label="Spend telemetry summary">
        <div className="rounded-lg border p-4">
          <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
            <DollarSign size={14} />
            Metering Status
          </div>
          <p className="mt-2 text-lg font-semibold">{enabled ? "Active" : "Standby"}</p>
        </div>
        <div className="rounded-lg border p-4">
          <div className="text-xs font-medium text-muted-foreground">Gate 1 Attribution Coverage</div>
          <p className="mt-2 text-lg font-semibold tabular-nums">
            {attributedPct !== null ? `${attributedPct}%` : "—"}
          </p>
        </div>
        <div className="rounded-lg border p-4">
          <div className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
            <ShieldAlert size={14} />
            Per-Run Cost Circuit Breaker
          </div>
          <p className="mt-2 text-sm font-medium">Catalog unit rates + live token/USD guard</p>
        </div>
      </section>

      <section className="space-y-3" aria-label="Spend rollups table">
        <h2 className="text-base font-semibold">Metered Usage Rollups</h2>
        {loading ? (
          <p className="text-sm text-muted-foreground">Loading spend rollups...</p>
        ) : rollups.length === 0 ? (
          <div className="rounded-lg border p-6 text-sm text-muted-foreground">
            {enabled
              ? "No metered usage rollups recorded in the selected window."
              : "Enable AGENTICORG_SPEND_INTELLIGENCE_ENABLED to activate organization-wide cost rollups and invoice reconciliation."}
          </div>
        ) : (
          <div className="overflow-x-auto rounded-lg border">
            <table className="w-full text-left text-sm">
              <thead className="border-b bg-muted/30 text-xs uppercase text-muted-foreground">
                <tr>
                  <th className="px-4 py-2.5">Dimension / Model</th>
                  <th className="px-4 py-2.5">Provider</th>
                  <th className="px-4 py-2.5 text-right">Calls</th>
                  <th className="px-4 py-2.5 text-right">Spend</th>
                </tr>
              </thead>
              <tbody className="divide-y">
                {rollups.map((row, idx) => (
                  <tr key={`${row.group_key || row.model || "row"}-${idx}`}>
                    <td className="px-4 py-2.5 font-mono text-xs">{row.group_key || row.model || "unattributed"}</td>
                    <td className="px-4 py-2.5 text-xs">{row.provider || "—"}</td>
                    <td className="px-4 py-2.5 text-right tabular-nums">{row.usage_count ?? 0}</td>
                    <td className="px-4 py-2.5 text-right font-mono text-xs tabular-nums">
                      {row.total_cost_inr != null ? `₹${row.total_cost_inr}` : `$${row.total_cost_usd ?? "0.00"}`}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
