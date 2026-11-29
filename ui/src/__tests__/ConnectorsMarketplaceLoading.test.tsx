// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.fn();
vi.mock("@/lib/api", () => ({
  default: { get: (...args: unknown[]) => get(...args) },
  extractApiError: (_err: unknown, fallback: string) => fallback,
}));
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { role: "admin", user_id: "admin-1" } }),
}));

import Connectors from "@/pages/Connectors";

type Pending = { search: string; resolve: (data: unknown) => void };

const LOADING = "Loading marketplace apps...";
const app = (key: string) => ({ key, name: key, description: `${key} app`, categories: ["crm"] });

let pending: Pending[] = [];
let emptySeen = false;
let observer: MutationObserver;

// Records the empty state even when it is committed once and replaced before
// any assertion runs. The loading and empty messages are both <p> elements in
// the same slot, so React reuses one node and only swaps its data-testid: the
// old attribute value is the evidence.
function watchForEmptyState() {
  const check = (records: MutationRecord[]) => {
    for (const record of records) {
      if (record.type === "attributes" && record.oldValue === "marketplace-empty") emptySeen = true;
      for (const node of Array.from(record.removedNodes)) {
        if (node instanceof Element && node.getAttribute("data-testid") === "marketplace-empty") emptySeen = true;
      }
    }
  };
  observer = new MutationObserver(check);
  observer.observe(document.body, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ["data-testid"],
    attributeOldValue: true,
  });
  return () => {
    check(observer.takeRecords());
    if (document.querySelector('[data-testid="marketplace-empty"]')) emptySeen = true;
    return emptySeen;
  };
}

function answer(search: string, apps: unknown[]) {
  const request = pending.find((p) => p.search === search);
  if (!request) throw new Error(`no marketplace request for search '${search}'`);
  pending = pending.filter((p) => p !== request);
  return act(async () => {
    request.resolve({ data: { apps, total: apps.length } });
  });
}

describe("Connectors marketplace loading state", () => {
  beforeEach(() => {
    pending = [];
    emptySeen = false;
    get.mockReset();
    get.mockImplementation((url: string, config?: { params?: { search?: string } }) => {
      if (url === "/composio/apps") {
        return new Promise((resolve) => {
          pending.push({ search: config?.params?.search ?? "", resolve });
        });
      }
      if (url === "/composio/categories") return Promise.resolve({ data: ["crm"] });
      if (url === "/connectors/registry") return Promise.resolve({ data: { items: [], total: 0 } });
      return Promise.resolve({ data: { items: [], total: 0 } });
    });
  });

  afterEach(() => observer?.disconnect());

  it("shows the loading message, never the empty state, until the catalog answers", async () => {
    render(<MemoryRouter><Connectors /></MemoryRouter>);
    const sawEmpty = watchForEmptyState();

    fireEvent.click(screen.getByTestId("tab-marketplace"));

    expect(screen.getByText(LOADING)).toBeInTheDocument();
    expect(sawEmpty()).toBe(false);

    await answer("", []);
    expect(screen.queryByText(LOADING)).not.toBeInTheDocument();
    expect(screen.getByTestId("marketplace-empty")).toBeInTheDocument();
  });

  it("keeps loading until the newest search answers and ignores an older answer", async () => {
    render(<MemoryRouter><Connectors /></MemoryRouter>);
    fireEvent.click(screen.getByTestId("tab-marketplace"));
    await answer("", [app("hubspot")]);

    const search = screen.getByTestId("marketplace-search");
    fireEvent.change(search, { target: { value: "s" } });
    fireEvent.change(search, { target: { value: "sl" } });
    const sawEmpty = watchForEmptyState();

    // The older search answers first, with nothing.
    await answer("s", []);
    expect(screen.getByText(LOADING)).toBeInTheDocument();
    expect(sawEmpty()).toBe(false);

    await answer("sl", [app("slack")]);
    expect(screen.queryByText(LOADING)).not.toBeInTheDocument();
    expect(screen.getByTestId("marketplace-connect-slack")).toBeInTheDocument();
    expect(screen.queryByTestId("marketplace-connect-hubspot")).not.toBeInTheDocument();
    expect(sawEmpty()).toBe(false);
  });
});
