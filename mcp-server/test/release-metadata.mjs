// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => JSON.parse(readFileSync(new URL(path, import.meta.url), "utf8"));

test("npm and registry metadata describe the same installable stdio package", () => {
  const pkg = read("../package.json");
  const lock = read("../package-lock.json");
  const manifest = read("../server.json");
  assert.equal(pkg.name, "agenticorg-mcp-server");
  assert.equal(pkg.mcpName, manifest.name);
  assert.equal(pkg.version, lock.version);
  assert.equal(pkg.version, lock.packages[""].version);
  assert.equal(pkg.version, manifest.version);
  assert.equal(pkg.engines.node, ">=22.12.0");
  assert.deepEqual(pkg.engines, lock.packages[""].engines);
  assert.ok(pkg.files.includes("server.json"));
  assert.ok(pkg.files.includes("CHANGELOG.md"));
  assert.equal(manifest.packages.length, 1);
  const entry = manifest.packages[0];
  assert.equal(entry.registryType, "npm");
  assert.equal(entry.identifier, pkg.name);
  assert.equal(entry.version, pkg.version);
  assert.deepEqual(entry.transport, { type: "stdio" });
});

test("registry configuration handles both runtime authentication choices as secrets", () => {
  const manifest = read("../server.json");
  const env = manifest.packages[0].environmentVariables;
  assert.equal(new Set(env.map((item) => item.name)).size, env.length);
  assert.deepEqual(env.map((item) => item.name), manifest.environmentVariables.map((item) => item.name));
  for (const item of env) {
    assert.equal(item.isRequired, false);
    assert.ok(!("value" in item));
    assert.ok(!("required" in item));
    if (["AGENTICORG_API_KEY", "AGENTICORG_GRANTEX_TOKEN"].includes(item.name)) {
      assert.equal(item.isSecret, true);
      assert.equal(manifest.environmentVariables.find((legacy) => legacy.name === item.name).isSecret, true);
    }
  }
});
