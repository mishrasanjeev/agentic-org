// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import { accessSync, constants, existsSync, readFileSync, readdirSync } from "node:fs";
import { delimiter } from "node:path";

const packages = new Map();
function readStatus(text, controlFile = false) {
  for (const stanza of text.split(/\n\s*\n/)) {
    if (!stanza.trim()) continue;
    const name = /^Package: (.+)$/m.exec(stanza)?.[1];
    const version = /^Version: (.+)$/m.exec(stanza)?.[1];
    // Distroless keeps installed .deb control fields without a dpkg Status field.
    const status = /^Status: (.+)$/m.exec(stanza)?.[1] ?? (controlFile ? "install ok installed" : undefined);
    assert.ok(name && version && status, "Complete Debian package metadata is required");
    if (status !== "install ok installed") continue;
    if (packages.has(name)) assert.equal(packages.get(name), version);
    packages.set(name, version);
  }
}
if (existsSync("/var/lib/dpkg/status")) readStatus(readFileSync("/var/lib/dpkg/status", "utf8"));
if (existsSync("/var/lib/dpkg/status.d")) {
  for (const file of readdirSync("/var/lib/dpkg/status.d").sort()) {
    if (!file.endsWith(".md5sums")) readStatus(readFileSync(`/var/lib/dpkg/status.d/${file}`, "utf8"), true);
  }
}
assert.ok(packages.size > 0, "Do not remove scanner package metadata");

const excludedPackages = [
  "apt", "libapt-pkg7.0", "openssl-provider-legacy",
  "bsdutils", "libacl1", "libblkid1", "liblastlog2-2", "libmount1",
  "libsmartcols1", "libsqlite3-0", "libsystemd0", "libtinfo6", "libudev1",
  "libuuid1", "login", "mount", "ncurses-base", "ncurses-bin", "perl-base", "util-linux",
];
for (const name of excludedPackages) assert.equal(packages.has(name), false, `Unneeded runtime package: ${name}`);

// These are the reviewed versions in the immutable base, not a scanner exception.
const fixedLibraries = new Map([
  ["zlib1g", "1:1.3.dfsg+really1.3.1-1+deb13u1"],
  ["libzstd1", "1.5.7+dfsg-1+deb13u1"],
  ["libssl3t64", "3.5.10-1~deb13u1"],
]);
for (const [name, version] of fixedLibraries) assert.equal(packages.get(name), version, `Unreviewed ${name} version`);
assert.equal(process.platform, "linux");
assert.equal(process.version, "v26.14.0");
assert.equal(process.getuid(), 1000);
assert.equal(process.getgid(), 1000);
assert.equal(process.execPath, "/nodejs/bin/node");
assert.ok(process.env.PATH.split(delimiter).includes("/nodejs/bin"));
accessSync("/etc/ssl/certs/ca-certificates.crt", constants.R_OK);
for (const path of [
  "/bin/sh", "/bin/bash", "/usr/bin/apt", "/usr/bin/apt-get", "/usr/bin/dpkg",
  "/usr/local/bin/npm", "/usr/local/bin/npx", "/usr/local/bin/yarn",
  "/nodejs/bin/npm", "/nodejs/bin/npx",
]) assert.equal(existsSync(path), false, `Unexpected runtime executable: ${path}`);
console.log(JSON.stringify({ node: process.version, uid: process.getuid(), gid: process.getgid(),
  packageMetadataPreserved: true, packages: Object.fromEntries([...packages].sort()), excludedPackages }));
