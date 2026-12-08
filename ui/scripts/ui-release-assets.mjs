// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { chmod, lstat, mkdir, open, readdir, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const maxFiles = 10_000;
const maxFileBytes = 64 * 1024 * 1024;
const maxTotalBytes = 256 * 1024 * 1024;
const sha256 = (bytes) => createHash('sha256').update(bytes).digest('hex');

function immutableImage(value) {
  if (typeof value !== 'string'
      || value !== value.trim()
      || !/^[a-z0-9][a-z0-9.:/_-]*\/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$/.test(value)
      || value.includes('//')) {
    throw new Error('Every UI input must be a repository image pinned by SHA-256 digest');
  }
  return value;
}

async function inventory(root) {
  const rootStat = await lstat(root);
  if (!rootStat.isDirectory() || rootStat.isSymbolicLink()) {
    throw new Error('Asset roots must be real directories');
  }
  const files = [];
  let visited = 0;
  async function walk(directory, prefix) {
    if (prefix.split('/').length > 32) throw new Error('Asset directory nesting exceeds the release limit');
    const entries = await readdir(directory, { withFileTypes: true });
    entries.sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0);
    for (const entry of entries) {
      if (++visited > maxFiles * 2) throw new Error('The asset entry count exceeds the release limit');
      if (entry.name.startsWith('.') || /[\u0000-\u001f\u007f\\]/.test(entry.name)) {
        throw new Error('Hidden or unsafe asset names are not allowed');
      }
      const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
      const absolute = path.join(directory, entry.name);
      const stat = await lstat(absolute);
      if (stat.isSymbolicLink()) throw new Error('Asset symlinks are not allowed');
      if (stat.isDirectory()) {
        await walk(absolute, relative);
      } else if (stat.isFile()) {
        if (stat.size > maxFileBytes) throw new Error('An asset exceeds the per-file byte limit');
        files.push({ relative, absolute, stat });
        if (files.length > maxFiles) throw new Error('The asset count exceeds the release limit');
      } else {
        throw new Error('Only regular asset files and directories are allowed');
      }
    }
  }
  await walk(root, '');
  if (!files.length) throw new Error('An empty asset cohort cannot qualify a release');
  return files;
}

async function bytesFor(file) {
  const handle = await open(file.absolute, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
  try {
    const before = await handle.stat();
    if (!before.isFile() || before.dev !== file.stat.dev || before.ino !== file.stat.ino
        || before.size !== file.stat.size || before.mtimeMs !== file.stat.mtimeMs) {
      throw new Error('An asset changed after inventory');
    }
    const bytes = await handle.readFile();
    const after = await handle.stat();
    if (bytes.length !== before.size || after.size !== before.size || after.mtimeMs !== before.mtimeMs) {
      throw new Error('An asset changed while being read');
    }
    return bytes;
  } finally {
    await handle.close();
  }
}

function contains(parent, child) {
  const relative = path.relative(parent, child);
  return relative === '' || (!relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative));
}

function recipe(runtime, primary, manifestHash, role) {
  return `FROM ${runtime} AS runtime
FROM ${primary} AS primary
FROM runtime AS release
# Keep the primary document and its CSP together, on the validated runtime.
RUN rm -rf /usr/share/nginx/html && mkdir -p /usr/share/nginx/html
COPY --from=primary /usr/share/nginx/html/ /usr/share/nginx/html/
COPY --from=primary /etc/nginx/templates/default.conf.template /etc/nginx/templates/default.conf.template
COPY assets/ /usr/share/nginx/html/assets/
LABEL ai.agenticorg.ui.asset-contract="1" \\
      ai.agenticorg.ui.asset-manifest="${manifestHash}" \\
      ai.agenticorg.ui.asset-role="${role}" \\
      ai.agenticorg.ui.primary-image="${primary}"
`;
}

export async function prepareAssetContexts({ previousAssets, currentAssets, previousImage, currentImage, output }) {
  const previous = immutableImage(previousImage);
  const current = immutableImage(currentImage);
  const inputs = [path.resolve(previousAssets), path.resolve(currentAssets)];
  const destination = path.resolve(output);
  if (inputs.some((input) => contains(input, destination) || contains(destination, input))) {
    throw new Error('Output and input directories must not overlap');
  }
  const inventories = await Promise.all(inputs.map(inventory));
  const files = inventories.flat();
  if (files.length > maxFiles || files.reduce((sum, file) => sum + file.stat.size, 0) > maxTotalBytes) {
    throw new Error('The combined asset inventory exceeds the release limit');
  }
  const union = new Map();
  const spelling = new Map();
  const cohorts = [];
  for (const cohort of inventories) {
    const records = [];
    for (const file of cohort) {
      const folded = file.relative.toLowerCase();
      if (spelling.has(folded) && spelling.get(folded) !== file.relative) {
        throw new Error('Case-colliding asset paths cannot be retained safely');
      }
      spelling.set(folded, file.relative);
      const bytes = await bytesFor(file);
      const digest = sha256(bytes);
      const prior = union.get(file.relative);
      if (prior && (prior.sha256 !== digest || !prior.bytes.equals(bytes))) {
        throw new Error('A shared asset path has different bytes across revisions');
      }
      union.set(file.relative, { bytes, sha256: digest });
      records.push({ path: file.relative, sha256: digest, bytes: bytes.length });
    }
    cohorts.push(records);
  }
  const assets = [...union].sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)
    .map(([name, value]) => ({ path: name, sha256: value.sha256, bytes: value.bytes.length }));
  const contract = { version: 1, runtimeImage: current, previousImage: previous, currentImage: current,
    previousAssets: cohorts[0], currentAssets: cohorts[1], assets };
  const manifestBytes = Buffer.from(`${JSON.stringify(contract, null, 2)}\n`);
  const manifestHash = sha256(manifestBytes);
  // Reserve a fresh output. Failed preparation never overwrites or reuses a context.
  await mkdir(destination);
  for (const [role, primary] of [['rollback', previous], ['candidate', current]]) {
    const context = path.join(destination, role);
    await mkdir(path.join(context, 'assets'), { recursive: true });
    await chmod(path.join(context, 'assets'), 0o755);
    for (const [name, { bytes }] of union) {
      const segments = name.split('/');
      let directory = path.join(context, 'assets');
      for (const segment of segments.slice(0, -1)) {
        directory = path.join(directory, segment);
        await mkdir(directory, { recursive: true });
        await chmod(directory, 0o755);
      }
      const target = path.join(directory, segments.at(-1));
      await writeFile(target, bytes, { flag: 'wx', mode: 0o644 });
      await chmod(target, 0o644);
    }
    await writeFile(path.join(context, 'Dockerfile'), recipe(current, primary, manifestHash, role), { flag: 'wx' });
    await writeFile(path.join(context, 'asset-manifest.json'), manifestBytes, { flag: 'wx' });
  }
  const receipt = { complete: true, contractSha256: manifestHash, ...contract };
  await writeFile(path.join(destination, 'prepared.json'), `${JSON.stringify(receipt, null, 2)}\n`, { flag: 'wx' });
  return receipt;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [previousAssets, currentAssets, previousImage, currentImage, output, ...extra] = process.argv.slice(2);
  if (!output || extra.length) {
    throw new Error('Usage: node ui-release-assets.mjs PREVIOUS_ASSETS CURRENT_ASSETS PREVIOUS_IMAGE CURRENT_IMAGE OUTPUT');
  }
  const receipt = await prepareAssetContexts({ previousAssets, currentAssets, previousImage, currentImage, output });
  console.log(JSON.stringify({ complete: true, contractSha256: receipt.contractSha256, assets: receipt.assets.length }));
}
