// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { describe, expect, it } from "vitest";

const marketingSource = (
  import.meta.glob("../pages/MarketingOperations.tsx", {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>
)["../pages/MarketingOperations.tsx"];

const appSource = (
  import.meta.glob("../App.tsx", {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>
)["../App.tsx"];

const docsSource = (
  import.meta.glob("../pages/Documentation.tsx", {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>
)["../pages/Documentation.tsx"];

const billingSource = (
  import.meta.glob("../pages/Billing.tsx", {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>
)["../pages/Billing.tsx"];

const viteConfigSource = (
  import.meta.glob("../../vite.config.ts", {
    query: "?raw",
    import: "default",
    eager: true,
  }) as Record<string, string>
)["../../vite.config.ts"];

describe("frontend navigation and bundle hygiene", () => {
  it("MarketingOperations uses React Router navigation instead of window.location.href reloads", () => {
    expect(marketingSource).toContain("useNavigate");
    expect(marketingSource).not.toContain("window.location.href");
  });

  it("documentation.css is loaded lazily with Documentation.tsx instead of eagerly in App.tsx", () => {
    expect(appSource).not.toContain("documentation.css");
    expect(docsSource).toContain('import "./documentation.css"');
  });

  it("vite manualChunks regex groups react, react-dom, and react-router into vendor-react", () => {
    expect(viteConfigSource).toContain("react(?:-dom|-router(?:-dom)?)?");
    const pattern = /[\\/]react(?:-dom|-router(?:-dom)?)?[\\/]/;
    expect(pattern.test("/app/node_modules/react/index.js")).toBe(true);
    expect(pattern.test("/app/node_modules/react-dom/client.js")).toBe(true);
    expect(pattern.test("/app/node_modules/react-router/dist/index.mjs")).toBe(true);
    expect(pattern.test("/app/node_modules/react-router-dom/dist/index.mjs")).toBe(true);
  });

  it("Billing validates checkout redirect URL scheme before assigning window.location.href", () => {
    expect(billingSource).toContain(
      'parsed.protocol === "https:" || parsed.protocol === "http:"',
    );
  });
});
