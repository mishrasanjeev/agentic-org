// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import React, { useState } from "react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import api, { extractApiError } from "@/lib/api";
import {
  formatBytes,
  type ChatArtifactItem,
  type ChatAttachmentItem,
  type ChatCitationItem,
  type ChatToolCallItem,
} from "@/lib/chatStream";

const CHART_PALETTE = ["#14b8a6", "#38bdf8", "#f59e0b", "#10b981", "#f43f5e"];

function sanitizeHref(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.startsWith("//")) return null;
  try {
    const sameOriginBase =
      trimmed.startsWith("/")
        ? (typeof window !== "undefined" && window.location?.origin
            ? window.location.origin
            : "https://app.agenticorg.ai")
        : undefined;
    const parsed = sameOriginBase ? new URL(trimmed, sameOriginBase) : new URL(trimmed);
    if (
      parsed.protocol === "https:" ||
      parsed.protocol === "http:" ||
      parsed.protocol === "mailto:"
    ) {
      return parsed.href;
    }
  } catch {
    return null;
  }
  return null;
}

function renderInlineMarkdown(text: string, keyPrefix: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const tokenPattern = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\)|\*[^*\n]+\*)/g;
  let lastIndex = 0;
  let idx = 0;
  let match: RegExpExecArray | null;

  while ((match = tokenPattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(
        <strong key={`${keyPrefix}-b-${idx}`} className="font-semibold text-slate-100">
          {token.slice(2, -2)}
        </strong>,
      );
    } else if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(
        <code
          key={`${keyPrefix}-c-${idx}`}
          className="rounded bg-slate-900/90 px-1.5 py-0.5 font-mono text-xs text-teal-300 border border-slate-700/70"
        >
          {token.slice(1, -1)}
        </code>,
      );
    } else if (token.startsWith("[") && token.includes("](") && token.endsWith(")")) {
      const splitIdx = token.indexOf("](");
      const label = token.slice(1, splitIdx);
      const rawUrl = token.slice(splitIdx + 2, -1);
      const safeUrl = sanitizeHref(rawUrl);
      const isInternal = rawUrl.trim().startsWith("/") && !rawUrl.trim().startsWith("//");
      if (safeUrl) {
        nodes.push(
          <a
            key={`${keyPrefix}-a-${idx}`}
            href={safeUrl}
            target={isInternal ? undefined : "_blank"}
            rel={isInternal ? undefined : "noopener noreferrer"}
            className="text-sky-300 underline decoration-sky-400/60 underline-offset-2 hover:text-sky-200"
          >
            {label}
          </a>,
        );
      } else {
        nodes.push(label);
      }
    } else if (token.startsWith("*") && token.endsWith("*")) {
      nodes.push(
        <em key={`${keyPrefix}-i-${idx}`} className="italic text-slate-200">
          {token.slice(1, -1)}
        </em>,
      );
    }
    lastIndex = match.index + token.length;
    idx += 1;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

function CodeBlock({ language, code }: { language: string; code: string }) {
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    if (typeof navigator !== "undefined" && navigator.clipboard) {
      void navigator.clipboard.writeText(code).then(() => {
        setCopied(true);
        setTimeout(() => setCopied(false), 1800);
      });
    }
  };

  return (
    <div className="my-2 overflow-hidden rounded-lg border border-slate-700/80 bg-slate-950">
      <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900/90 px-3 py-1.5 text-xs text-slate-400">
        <span className="font-mono uppercase tracking-wider">{language || "code"}</span>
        <button
          type="button"
          onClick={handleCopy}
          className="min-h-[28px] rounded px-2 py-0.5 text-xs font-medium text-slate-300 hover:bg-slate-800 hover:text-white transition-colors"
        >
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-xs leading-relaxed text-slate-200">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function parsePipeRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line: string): boolean {
  const trimmed = line.trim();
  if (!trimmed.includes("|") && !trimmed.includes("-")) return false;
  const cells = parsePipeRow(trimmed);
  return cells.length > 0 && cells.every((c) => /^:?-{2,}:?$/.test(c));
}

export function SafeMarkdown({ text }: { text: string }) {
  if (!text) return null;

  const segments: React.ReactNode[] = [];
  const fenceRegex = /```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g;
  let cursor = 0;
  let segIdx = 0;
  let match: RegExpExecArray | null;

  const renderProseBlock = (chunk: string, baseKey: string) => {
    const lines = chunk.replace(/\r\n/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) {
        i += 1;
        continue;
      }

      // GFM pipe table detection
      if (line.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        const headers = parsePipeRow(line);
        i += 2;
        const rows: string[][] = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim() !== "") {
          rows.push(parsePipeRow(lines[i]));
          i += 1;
        }
        segments.push(
          <div key={`${baseKey}-tbl-${i}`} className="my-2 overflow-x-auto rounded-lg border border-slate-700/80">
            <table className="min-w-full divide-y divide-slate-700/80 text-left text-xs">
              <thead className="bg-slate-900/90 text-slate-200">
                <tr>
                  {headers.map((h, hIdx) => (
                    <th key={hIdx} className="px-3 py-2 font-semibold whitespace-nowrap">
                      {renderInlineMarkdown(h, `${baseKey}-th-${i}-${hIdx}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800 bg-slate-900/40 text-slate-300">
                {rows.map((row, rIdx) => (
                  <tr key={rIdx}>
                    {headers.map((_, cIdx) => (
                      <td key={cIdx} className="px-3 py-1.5 align-top">
                        {renderInlineMarkdown(row[cIdx] ?? "", `${baseKey}-td-${i}-${rIdx}-${cIdx}`)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>,
        );
        continue;
      }

      // Headings
      const headingMatch = line.match(/^(#{1,3})\s+(.+)$/);
      if (headingMatch) {
        const level = headingMatch[1].length;
        const content = renderInlineMarkdown(headingMatch[2], `${baseKey}-h-${i}`);
        const cls =
          level === 1
            ? "mt-3 mb-1.5 text-base font-semibold text-slate-100"
            : level === 2
              ? "mt-2.5 mb-1 text-sm font-semibold text-slate-100"
              : "mt-2 mb-1 text-xs font-semibold uppercase tracking-wide text-slate-300";
        segments.push(
          <div key={`${baseKey}-hd-${i}`} className={cls}>
            {content}
          </div>,
        );
        i += 1;
        continue;
      }

      // Unordered list
      if (/^\s*[-*]\s+/.test(line)) {
        const items: string[] = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*]\s+/, ""));
          i += 1;
        }
        segments.push(
          <ul key={`${baseKey}-ul-${i}`} className="my-1.5 list-disc space-y-1 pl-5 text-sm text-slate-200">
            {items.map((item, idx) => (
              <li key={idx} className="leading-relaxed break-words">
                {renderInlineMarkdown(item, `${baseKey}-li-${i}-${idx}`)}
              </li>
            ))}
          </ul>,
        );
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        const items: string[] = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ""));
          i += 1;
        }
        segments.push(
          <ol key={`${baseKey}-ol-${i}`} className="my-1.5 list-decimal space-y-1 pl-5 text-sm text-slate-200">
            {items.map((item, idx) => (
              <li key={idx} className="leading-relaxed break-words">
                {renderInlineMarkdown(item, `${baseKey}-oli-${i}-${idx}`)}
              </li>
            ))}
          </ol>,
        );
        continue;
      }

      // Blockquote
      if (line.trim().startsWith(">")) {
        const quoteLines: string[] = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          quoteLines.push(lines[i].trim().replace(/^>\s?/, ""));
          i += 1;
        }
        segments.push(
          <blockquote
            key={`${baseKey}-bq-${i}`}
            className="my-2 border-l-2 border-teal-500/70 pl-3 text-sm italic text-slate-300"
          >
            {renderInlineMarkdown(quoteLines.join(" "), `${baseKey}-bqi-${i}`)}
          </blockquote>,
        );
        continue;
      }

      // Paragraph
      const paraLines: string[] = [line];
      i += 1;
      while (
        i < lines.length &&
        lines[i].trim() !== "" &&
        !lines[i].startsWith("#") &&
        !/^\s*[-*]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !lines[i].trim().startsWith(">") &&
        !(lines[i].includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
      ) {
        paraLines.push(lines[i]);
        i += 1;
      }
      segments.push(
        <p
          key={`${baseKey}-p-${i}`}
          className="text-sm leading-relaxed text-slate-200 whitespace-pre-wrap break-words"
        >
          {renderInlineMarkdown(paraLines.join("\n"), `${baseKey}-pi-${i}`)}
        </p>,
      );
    }
  };

  while ((match = fenceRegex.exec(text)) !== null) {
    if (match.index > cursor) {
      renderProseBlock(text.slice(cursor, match.index), `seg-${segIdx}`);
      segIdx += 1;
    }
    segments.push(<CodeBlock key={`code-${segIdx}`} language={match[1]} code={match[2].replace(/\n$/, "")} />);
    segIdx += 1;
    cursor = match.index + match[0].length;
  }

  if (cursor < text.length) {
    renderProseBlock(text.slice(cursor), `seg-${segIdx}`);
  }

  return <div className="space-y-2">{segments}</div>;
}

export function AttachmentChipList({
  attachments,
  onRemove,
  compact = false,
}: {
  attachments: ChatAttachmentItem[];
  onRemove?: (assetId: string) => void;
  compact?: boolean;
}) {
  if (!attachments || attachments.length === 0) return null;

  return (
    <div className="flex flex-wrap gap-2">
      {attachments.map((att) => {
        const isImage = att.modality === "image" || att.mime_type.startsWith("image/");
        const isAudio = att.modality === "audio" || att.mime_type.startsWith("audio/");
        const isVideo = att.modality === "video" || att.mime_type.startsWith("video/");

        return (
          <div
            key={att.asset_id}
            className="flex max-w-full items-center gap-2.5 rounded-lg border border-slate-700/80 bg-slate-900/90 px-2.5 py-1.5 text-xs text-slate-200"
          >
            {isImage && !compact ? (
              <img
                src={att.content_url}
                alt={att.filename}
                className="h-10 w-10 rounded object-cover border border-slate-700"
              />
            ) : (
              <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded bg-teal-500/15 font-mono text-[10px] font-semibold uppercase text-teal-300">
                {att.modality.slice(0, 3)}
              </span>
            )}
            <div className="min-w-0 flex-1">
              <p className="truncate font-medium text-slate-200" title={att.filename}>
                {att.filename}
              </p>
              <p className="text-[11px] text-slate-400">
                {att.mime_type} · {formatBytes(att.size_bytes)}
              </p>
              {isAudio && !compact && (
                <audio controls preload="metadata" src={att.content_url} className="mt-1 h-8 max-w-[220px]" />
              )}
              {isVideo && !compact && (
                <video controls preload="metadata" src={att.content_url} className="mt-1 max-h-36 rounded" />
              )}
            </div>
            {onRemove ? (
              <button
                type="button"
                onClick={() => onRemove(att.asset_id)}
                aria-label={`Remove ${att.filename}`}
                className="min-h-[28px] min-w-[28px] rounded p-1 text-slate-400 hover:bg-slate-800 hover:text-slate-100"
              >
                ×
              </button>
            ) : sanitizeHref(att.content_url) ? (
              <a
                href={sanitizeHref(att.content_url) ?? undefined}
                download={att.filename}
                className="rounded px-2 py-1 text-[11px] font-medium text-sky-300 hover:bg-slate-800 hover:text-sky-200"
              >
                Open
              </a>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

export function ToolCallsAccordion({ toolCalls }: { toolCalls: ChatToolCallItem[] }) {
  const [expanded, setExpanded] = useState(false);
  if (!toolCalls || toolCalls.length === 0) return null;

  const runningCount = toolCalls.filter((t) => t.status === "running").length;

  return (
    <div className="mt-2 rounded-lg border border-slate-700/80 bg-slate-900/70 text-xs">
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        className="flex min-h-[36px] w-full items-center justify-between px-3 py-1.5 text-left text-slate-300 hover:bg-slate-800/60 transition-colors"
      >
        <span className="flex items-center gap-2 font-medium">
          <span
            className={`h-2 w-2 rounded-full ${
              runningCount > 0 ? "bg-sky-400 animate-pulse" : "bg-emerald-400"
            }`}
          />
          {runningCount > 0
            ? `Running ${runningCount} tool${runningCount > 1 ? "s" : ""}…`
            : `${toolCalls.length} tool invocation${toolCalls.length > 1 ? "s" : ""}`}
        </span>
        <span className="font-mono text-[11px] text-slate-400">{expanded ? "Hide" : "Inspect"}</span>
      </button>
      {expanded && (
        <div className="divide-y divide-slate-800 border-t border-slate-800 px-3 py-1.5">
          {toolCalls.map((tc, idx) => {
            const name = tc.tool_name || tc.tool || "tool";
            const status = tc.status || "completed";
            return (
              <div key={`${name}-${idx}`} className="flex items-center justify-between py-1.5 gap-2">
                <div className="min-w-0">
                  <span className="font-mono text-slate-200">{name}</span>
                  {tc.connector && (
                    <span className="ml-2 rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-400">
                      {tc.connector}
                    </span>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {typeof tc.latency_ms === "number" && (
                    <span className="font-mono text-[11px] text-slate-400">{Math.round(tc.latency_ms)}ms</span>
                  )}
                  <span
                    className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                      status === "error" || status === "failed"
                        ? "bg-rose-500/15 text-rose-300"
                        : status === "running"
                          ? "bg-sky-500/15 text-sky-300"
                          : "bg-emerald-500/15 text-emerald-300"
                    }`}
                  >
                    {status}
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function ArtifactCardList({ artifacts }: { artifacts: ChatArtifactItem[] }) {
  if (!artifacts || artifacts.length === 0) return null;

  return (
    <div className="mt-2.5 space-y-2.5">
      {artifacts.map((art) => {
        if (art.artifact_type === "chart" && art.spec && Array.isArray(art.spec.data)) {
          const kind = String(art.spec.kind || "bar");
          const xKey = String(art.spec.x_key || "label");
          const rawSeries = Array.isArray(art.spec.series)
            ? (art.spec.series as Array<{ key?: string; label?: string }>)
            : [{ key: "value", label: "Value" }];
          const data = art.spec.data as Array<Record<string, unknown>>;

          return (
            <div key={art.id} className="rounded-lg border border-slate-700/80 bg-slate-950/90 p-3">
              <p className="mb-2 text-xs font-semibold text-slate-200">{art.title || "Interactive Chart"}</p>
              <div className="h-52 w-full">
                <ResponsiveContainer width="100%" height="100%">
                  {kind === "line" ? (
                    <LineChart data={data}>
                      <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                      <XAxis dataKey={xKey} stroke="#94a3b8" fontSize={11} />
                      <YAxis stroke="#94a3b8" fontSize={11} />
                      <Tooltip
                        contentStyle={{ backgroundColor: "#0f172a", borderColor: "#334155", fontSize: 12 }}
                      />
                      {rawSeries.map((s, idx) => (
                        <Line
                          key={s.key || idx}
                          type="monotone"
                          dataKey={s.key || "value"}
                          name={s.label || s.key || "Value"}
                          stroke={CHART_PALETTE[idx % CHART_PALETTE.length]}
                          strokeWidth={2}
                          dot={false}
                        />
                      ))}
                    </LineChart>
                  ) : kind === "area" ? (
                    <AreaChart data={data}>
                      <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                      <XAxis dataKey={xKey} stroke="#94a3b8" fontSize={11} />
                      <YAxis stroke="#94a3b8" fontSize={11} />
                      <Tooltip
                        contentStyle={{ backgroundColor: "#0f172a", borderColor: "#334155", fontSize: 12 }}
                      />
                      {rawSeries.map((s, idx) => (
                        <Area
                          key={s.key || idx}
                          type="monotone"
                          dataKey={s.key || "value"}
                          name={s.label || s.key || "Value"}
                          stroke={CHART_PALETTE[idx % CHART_PALETTE.length]}
                          fill={CHART_PALETTE[idx % CHART_PALETTE.length]}
                          fillOpacity={0.2}
                        />
                      ))}
                    </AreaChart>
                  ) : (
                    <BarChart data={data}>
                      <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                      <XAxis dataKey={xKey} stroke="#94a3b8" fontSize={11} />
                      <YAxis stroke="#94a3b8" fontSize={11} />
                      <Tooltip
                        contentStyle={{ backgroundColor: "#0f172a", borderColor: "#334155", fontSize: 12 }}
                      />
                      {rawSeries.map((s, idx) => (
                        <Bar
                          key={s.key || idx}
                          dataKey={s.key || "value"}
                          name={s.label || s.key || "Value"}
                          fill={CHART_PALETTE[idx % CHART_PALETTE.length]}
                          radius={[4, 4, 0, 0]}
                        />
                      ))}
                    </BarChart>
                  )}
                </ResponsiveContainer>
              </div>
            </div>
          );
        }

        if (
          art.artifact_type === "table" &&
          art.spec &&
          Array.isArray(art.spec.columns) &&
          Array.isArray(art.spec.rows)
        ) {
          const cols = art.spec.columns as string[];
          const rows = art.spec.rows as Array<unknown[] | Record<string, unknown>>;
          return (
            <div key={art.id} className="overflow-hidden rounded-lg border border-slate-700/80 bg-slate-950/90">
              <div className="flex items-center justify-between border-b border-slate-800 px-3 py-2 text-xs">
                <span className="font-semibold text-slate-200">{art.title || "Structured Table"}</span>
                <span className="text-slate-400">{rows.length} rows</span>
              </div>
              <div className="overflow-x-auto">
                <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
                  <thead className="bg-slate-900/90 text-slate-300">
                    <tr>
                      {cols.map((col, idx) => (
                        <th key={idx} className="px-3 py-2 font-semibold whitespace-nowrap">
                          {String(col)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-800/80 text-slate-300">
                    {rows.slice(0, 50).map((row, rIdx) => (
                      <tr key={rIdx}>
                        {cols.map((col, cIdx) => {
                          const cell = Array.isArray(row)
                            ? row[cIdx]
                            : (row as Record<string, unknown>)[col];
                          return (
                            <td key={cIdx} className="px-3 py-1.5 whitespace-nowrap">
                              {cell == null ? "—" : String(cell)}
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          );
        }

        const downloadHref = sanitizeHref(
          art.content_url || (art.asset_id ? `/api/v1/media/${encodeURIComponent(art.asset_id)}/content` : null),
        );
        return (
          <div
            key={art.id}
            className="flex items-center justify-between gap-3 rounded-lg border border-slate-700/80 bg-slate-900/90 px-3 py-2.5 text-xs"
          >
            <div className="min-w-0">
              <p className="truncate font-medium text-slate-100">
                {art.filename || art.title || "Generated artifact"}
              </p>
              <p className="text-[11px] text-slate-400">
                {art.mime_type || art.artifact_type}
                {typeof art.size_bytes === "number" && art.size_bytes > 0
                  ? ` · ${formatBytes(art.size_bytes)}`
                  : ""}
              </p>
            </div>
            {downloadHref && (
              <a
                href={downloadHref}
                download={art.filename || art.title || "artifact"}
                className="inline-flex min-h-[34px] shrink-0 items-center rounded-md bg-teal-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-teal-500 transition-colors"
              >
                Download
              </a>
            )}
          </div>
        );
      })}
    </div>
  );
}

export function CitationPills({
  citations,
  onSelect,
}: {
  citations: ChatCitationItem[];
  onSelect: (citation: ChatCitationItem) => void;
}) {
  if (!citations || citations.length === 0) return null;

  return (
    <div className="mt-2 flex flex-wrap gap-1.5">
      {citations.map((cit, idx) => (
        <button
          key={cit.id || idx}
          type="button"
          onClick={() => onSelect(cit)}
          className="inline-flex min-h-[28px] items-center gap-1.5 rounded-full border border-teal-500/35 bg-teal-500/10 px-2.5 py-0.5 text-[11px] font-medium text-teal-200 hover:bg-teal-500/20 transition-colors"
        >
          <span className="font-mono text-[10px] text-teal-300">[{idx + 1}]</span>
          <span className="max-w-[180px] truncate">{cit.title}</span>
          {typeof cit.page === "number" && <span className="text-teal-300/80">p.{cit.page}</span>}
        </button>
      ))}
    </div>
  );
}

export function HitlInlineCard({
  trigger,
  hitlItemId,
  canDecide = false,
}: {
  trigger: string;
  hitlItemId?: string | null;
  canDecide?: boolean;
}) {
  const [decisionState, setDecisionState] = useState<"idle" | "submitting" | "approved" | "rejected">("idle");
  const [decisionError, setDecisionError] = useState<string | null>(null);

  const submitDecision = async (decision: "approve" | "reject") => {
    if (!hitlItemId || decisionState !== "idle") return;
    setDecisionState("submitting");
    setDecisionError(null);
    try {
      await api.post(`/approvals/${hitlItemId}/decide`, {
        decision,
        notes: `Decided inline from Chat Workspace (${decision})`,
      });
      setDecisionState(decision === "approve" ? "approved" : "rejected");
    } catch (err) {
      setDecisionError(extractApiError(err, "Could not record approval decision."));
      setDecisionState("idle");
    }
  };

  return (
    <div className="mt-2.5 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-100">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="font-semibold text-amber-200">Human Review Queued</p>
          <p className="mt-0.5 text-amber-100/90">Trigger: {trigger}</p>
        </div>
        <a
          href="/dashboard/approvals"
          className="inline-flex min-h-[32px] items-center rounded-md border border-amber-400/50 bg-amber-500/15 px-2.5 py-1 font-medium text-amber-100 hover:bg-amber-500/25 transition-colors"
        >
          Open Approvals Queue
        </a>
      </div>
      {canDecide && hitlItemId && (
        <div className="mt-2.5 flex flex-wrap items-center gap-2 border-t border-amber-500/25 pt-2">
          {decisionState === "approved" || decisionState === "rejected" ? (
            <span className="font-medium text-emerald-300">
              Decision recorded: {decisionState}
            </span>
          ) : (
            <>
              <button
                type="button"
                disabled={decisionState === "submitting"}
                onClick={() => void submitDecision("approve")}
                className="min-h-[34px] rounded-md bg-emerald-600 px-3 py-1 font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
              >
                Approve
              </button>
              <button
                type="button"
                disabled={decisionState === "submitting"}
                onClick={() => void submitDecision("reject")}
                className="min-h-[34px] rounded-md bg-rose-600 px-3 py-1 font-medium text-white hover:bg-rose-500 disabled:opacity-50"
              >
                Reject
              </button>
            </>
          )}
          {decisionError && <span className="text-rose-300">{decisionError}</span>}
        </div>
      )}
    </div>
  );
}

export function CitationPreviewDrawer({
  citation,
  onClose,
}: {
  citation: ChatCitationItem | null;
  onClose: () => void;
}) {
  if (!citation) return null;
  const safeUrl = citation.url ? sanitizeHref(citation.url) : null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/50" onClick={onClose}>
      <div
        role="dialog"
        aria-label={`Source preview: ${citation.title}`}
        onClick={(e) => e.stopPropagation()}
        className="flex h-full w-full max-w-md flex-col border-l border-slate-700 bg-slate-900 p-5 text-slate-100 shadow-2xl"
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-800 pb-3">
          <div className="min-w-0">
            <p className="text-xs font-mono uppercase tracking-wider text-teal-400">Verified Citation</p>
            <h3 className="mt-1 truncate text-base font-semibold text-white">{citation.title}</h3>
            <div className="mt-1 flex items-center gap-3 text-xs text-slate-400">
              {typeof citation.page === "number" && <span>Page {citation.page}</span>}
              {typeof citation.score === "number" && (
                <span>Match {Math.round(citation.score * 100)}%</span>
              )}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close source preview"
            className="min-h-[36px] min-w-[36px] rounded-lg border border-slate-700 px-2.5 text-slate-300 hover:bg-slate-800"
          >
            ×
          </button>
        </div>
        <div className="mt-4 flex-1 overflow-y-auto rounded-lg border border-slate-800 bg-slate-950/80 p-4 text-sm leading-relaxed text-slate-200 whitespace-pre-wrap">
          {citation.excerpt || "No excerpt available for this source."}
        </div>
        {safeUrl && (
          <div className="mt-4 border-t border-slate-800 pt-3">
            <a
              href={safeUrl}
              target={safeUrl.startsWith("/") ? undefined : "_blank"}
              rel={safeUrl.startsWith("/") ? undefined : "noopener noreferrer"}
              className="inline-flex min-h-[40px] w-full items-center justify-center rounded-lg bg-teal-600 px-4 py-2 text-sm font-medium text-white hover:bg-teal-500 transition-colors"
            >
              Open Full Document
            </a>
          </div>
        )}
      </div>
    </div>
  );
}
