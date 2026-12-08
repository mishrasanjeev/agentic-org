// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
import { expect, test } from '@playwright/test';
import { createServer } from 'node:http';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { prepareAssetContexts } from '../scripts/ui-release-assets.mjs';

const previousImage = `registry.example/ui@sha256:${'1'.repeat(64)}`;
const currentImage = `registry.example/ui@sha256:${'2'.repeat(64)}`;
type Cohort = 'previous' | 'current';

function documentFor(cohort: Cohort): string {
  return `<!doctype html><html><body><main>Loading UI</main><button>Open details</button><output></output>
<script type="module" src="/assets/${cohort}-entry.js"></script></body></html>`;
}

async function fixture() {
  const root = await mkdtemp(path.join(os.tmpdir(), 'ui-asset-browser-'));
  const directories = { previous: path.join(root, 'previous'), current: path.join(root, 'current') };
  for (const cohort of ['previous', 'current'] as const) {
    await mkdir(directories[cohort]);
    await writeFile(path.join(directories[cohort], `${cohort}-entry.js`),
      `document.querySelector('main').textContent = '${cohort} UI ready';
document.querySelector('button').onclick = async () => {
  const details = await import('./${cohort}-lazy.js');
  document.querySelector('output').textContent = details.text;
};`);
    await writeFile(path.join(directories[cohort], `${cohort}-lazy.js`), `export const text = '${cohort} details';`);
  }
  const output = path.join(root, 'prepared');
  const contract = await prepareAssetContexts({ previousAssets: directories.previous,
    currentAssets: directories.current, previousImage, currentImage, output });
  let cohort: Cohort = 'previous';
  let assetDirectory = directories.current;
  const server = createServer((request, response) => {
    const pathname = new URL(request.url ?? '/', 'http://127.0.0.1').pathname;
    if (pathname === '/') {
      response.writeHead(200, { 'content-type': 'text/html', 'cache-control': 'no-store' });
      response.end(documentFor(cohort));
      return;
    }
    const asset = /^\/assets\/((?:previous|current)-(?:entry|lazy)\.js)$/.exec(pathname)?.[1];
    if (!asset) { response.writeHead(404); response.end(); return; }
    void readFile(path.join(assetDirectory, asset)).then((bytes) => {
      response.writeHead(200, { 'content-type': 'text/javascript', 'cache-control': 'no-store' });
      response.end(bytes);
    }, () => { response.writeHead(404); response.end(); });
  });
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject); server.listen(0, '127.0.0.1', resolve);
  });
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Missing owned fixture listener');
  return {
    url: `http://127.0.0.1:${address.port}`,
    contract,
    select(document: Cohort, assets: 'previous' | 'current' | 'candidate' | 'rollback') {
      cohort = document;
      assetDirectory = assets === 'previous' || assets === 'current'
        ? directories[assets] : path.join(output, assets, 'assets');
    },
    async close() {
      const closed = new Promise<void>((resolve) => server.close(() => resolve()));
      server.closeAllConnections(); await closed;
      if (path.dirname(path.resolve(root)) !== path.resolve(os.tmpdir())
          || !path.basename(root).startsWith('ui-asset-browser-')) throw new Error('Unexpected fixture cleanup path');
      await rm(root, { recursive: true, force: true });
    },
  };
}

for (const cohort of ['previous', 'current'] as const) {
  test(`unprepared ${cohort} page reproduces the missing JavaScript response`, async ({ page }) => {
    const site = await fixture();
    try {
      site.select(cohort, cohort === 'previous' ? 'current' : 'previous');
      const missing = page.waitForResponse((response) => response.url().endsWith(`/assets/${cohort}-entry.js`));
      await page.goto(site.url);
      expect((await missing).status()).toBe(404);
      await expect(page.locator('main')).toHaveText('Loading UI');
    } finally { await site.close(); }
  });
}

for (const cohort of ['previous', 'current'] as const) {
  test(`${cohort} page and lazy import survive a revision switch`, async ({ page }) => {
    const site = await fixture();
    const failedAssets: string[] = [];
    page.on('response', (response) => {
      if (response.url().includes('/assets/') && response.status() !== 200) failedAssets.push(response.url());
    });
    try {
      site.select(cohort, cohort === 'previous' ? 'candidate' : 'rollback');
      await page.goto(site.url);
      await expect(page.locator('main')).toHaveText(`${cohort} UI ready`);
      site.select(cohort === 'previous' ? 'current' : 'previous', cohort === 'previous' ? 'rollback' : 'candidate');
      await page.getByRole('button', { name: 'Open details' }).click();
      await expect(page.locator('output')).toHaveText(`${cohort} details`);
      expect(failedAssets).toEqual([]);
    } finally { await site.close(); }
  });
}
