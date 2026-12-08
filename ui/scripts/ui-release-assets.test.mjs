// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, mkdir, readFile, rm, stat, symlink, truncate, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { prepareAssetContexts } from './ui-release-assets.mjs';

const previousImage = `registry.example/ui@sha256:${'1'.repeat(64)}`;
const currentImage = `registry.example/ui@sha256:${'2'.repeat(64)}`;

async function fixture(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), 'ui-assets-test-'));
  t.after(async () => {
    assert.equal(path.dirname(path.resolve(root)), path.resolve(os.tmpdir()));
    assert.ok(path.basename(root).startsWith('ui-assets-test-'));
    await rm(root, { recursive: true, force: true });
  });
  const previousAssets = path.join(root, 'previous');
  const currentAssets = path.join(root, 'current');
  await mkdir(previousAssets); await mkdir(currentAssets);
  await writeFile(path.join(previousAssets, 'previous-123.js'), 'previous module');
  await writeFile(path.join(currentAssets, 'current-456.js'), 'current module');
  return { previousAssets, currentAssets, previousImage, currentImage, output: path.join(root, 'prepared') };
}

test('candidate and rollback retain both exact asset cohorts on the current runtime', async (t) => {
  const input = await fixture(t);
  const receipt = await prepareAssetContexts(input);
  assert.equal(receipt.complete, true); assert.equal(receipt.assets.length, 2);
  for (const role of ['candidate', 'rollback']) {
    for (const asset of receipt.assets) {
      const bytes = await readFile(path.join(input.output, role, 'assets', asset.path));
      assert.equal(bytes.length, asset.bytes);
      assert.equal(createHash('sha256').update(bytes).digest('hex'), asset.sha256);
    }
    const dockerfile = await readFile(path.join(input.output, role, 'Dockerfile'), 'utf8');
    assert.ok(dockerfile.startsWith(`FROM ${currentImage} AS runtime\n`));
    assert.ok(dockerfile.includes(`FROM ${role === 'rollback' ? previousImage : currentImage} AS primary`));
    assert.ok(dockerfile.includes('COPY --from=primary /etc/nginx/templates/default.conf.template'));
    assert.ok(dockerfile.includes(receipt.contractSha256));
    assert.ok(dockerfile.includes(`ai.agenticorg.ui.asset-role="${role}"`));
    assert.ok(dockerfile.includes(`ai.agenticorg.ui.primary-image="${role === 'rollback' ? previousImage : currentImage}"`));
    const manifest = await readFile(path.join(input.output, role, 'asset-manifest.json'));
    assert.equal(createHash('sha256').update(manifest).digest('hex'), receipt.contractSha256);
  }
  assert.deepEqual(JSON.parse(await readFile(path.join(input.output, 'prepared.json'), 'utf8')), receipt);
});

test('identical common files are deduplicated and nested paths are preserved', async (t) => {
  const input = await fixture(t);
  for (const directory of [input.previousAssets, input.currentAssets]) {
    await mkdir(path.join(directory, 'fonts'));
    await writeFile(path.join(directory, 'fonts', 'common.woff2'), 'same bytes');
  }
  const receipt = await prepareAssetContexts(input);
  assert.equal(receipt.assets.length, 3);
  assert.equal(await readFile(path.join(input.output, 'rollback', 'assets', 'fonts', 'common.woff2'), 'utf8'), 'same bytes');
});

test('different bytes at a shared URL refuse preparation before output is created', async (t) => {
  const input = await fixture(t);
  await writeFile(path.join(input.currentAssets, 'previous-123.js'), 'different module');
  await assert.rejects(prepareAssetContexts(input), /different bytes/);
  await assert.rejects(stat(input.output), { code: 'ENOENT' });
});

for (const image of ['registry.example/ui:latest', 'registry.example/ui@sha256:bad', `${currentImage}\n`, `${currentImage}\nRUN echo unsafe`]) {
  test(`mutable or malformed image is refused: ${JSON.stringify(image)}`, async (t) => {
    const input = await fixture(t);
    await assert.rejects(prepareAssetContexts({ ...input, currentImage: image }), /pinned by SHA-256/);
    await assert.rejects(stat(input.output), { code: 'ENOENT' });
  });
}

test('existing output is retained unchanged and cannot be replayed', async (t) => {
  const input = await fixture(t);
  await mkdir(input.output); await writeFile(path.join(input.output, 'retained.txt'), 'retain me');
  await assert.rejects(prepareAssetContexts(input), { code: 'EEXIST' });
  assert.equal(await readFile(path.join(input.output, 'retained.txt'), 'utf8'), 'retain me');
});

test('overlapping output cannot modify an input cohort', async (t) => {
  const input = await fixture(t);
  await assert.rejects(prepareAssetContexts({ ...input, output: path.join(input.currentAssets, 'output') }), /must not overlap/);
  assert.equal(await readFile(path.join(input.currentAssets, 'current-456.js'), 'utf8'), 'current module');
});

test('symlinked asset directories and symlinked roots are refused', async (t) => {
  const input = await fixture(t);
  await symlink(input.currentAssets, path.join(input.previousAssets, 'linked'), 'junction');
  await assert.rejects(prepareAssetContexts(input), /symlinks/);
  const linkedRoot = `${input.currentAssets}-link`;
  await symlink(input.currentAssets, linkedRoot, 'junction');
  await assert.rejects(prepareAssetContexts({ ...input, currentAssets: linkedRoot }), /real directories/);
});

test('hidden files are refused instead of being published', async (t) => {
  const input = await fixture(t);
  await writeFile(path.join(input.previousAssets, '.env'), 'synthetic secret');
  await assert.rejects(prepareAssetContexts(input), /Hidden or unsafe/);
});

test('case-colliding URLs are refused on every filesystem', async (t) => {
  const input = await fixture(t);
  await writeFile(path.join(input.currentAssets, 'Previous-123.js'), 'case collision');
  await assert.rejects(prepareAssetContexts(input), /Case-colliding/);
});

test('empty cohorts are refused', async (t) => {
  const input = await fixture(t);
  await rm(path.join(input.previousAssets, 'previous-123.js'));
  await assert.rejects(prepareAssetContexts(input), /empty asset cohort/);
});

test('oversized sparse input is refused before its payload is read', async (t) => {
  const input = await fixture(t);
  await truncate(path.join(input.currentAssets, 'current-456.js'), 64 * 1024 * 1024 + 1);
  await assert.rejects(prepareAssetContexts(input), /per-file byte limit/);
});

test('excessive directory nesting is refused', async (t) => {
  const input = await fixture(t);
  await mkdir(path.join(input.currentAssets, ...Array(34).fill('nested')), { recursive: true });
  await assert.rejects(prepareAssetContexts(input), /nesting exceeds/);
});

test('a restrictive preparer umask cannot make retained assets unreadable to nginx', async (t) => {
  const input = await fixture(t);
  await mkdir(path.join(input.previousAssets, 'fonts'));
  await writeFile(path.join(input.previousAssets, 'fonts', 'font.woff2'), 'font bytes');
  const previousMask = process.umask(0o077);
  try {
    await prepareAssetContexts(input);
    if (process.platform !== 'win32') {
      for (const role of ['candidate', 'rollback']) {
        assert.equal((await stat(path.join(input.output, role, 'assets'))).mode & 0o777, 0o755);
        assert.equal((await stat(path.join(input.output, role, 'assets', 'fonts'))).mode & 0o777, 0o755);
        assert.equal((await stat(path.join(input.output, role, 'assets', 'fonts', 'font.woff2'))).mode & 0o777, 0o644);
      }
    }
  } finally {
    process.umask(previousMask);
  }
});
