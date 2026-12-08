// SPDX-License-Identifier: LicenseRef-Orchestrum-Personal-Use-1.0
export interface AssetRecord { path: string; sha256: string; bytes: number }
export interface AssetContract {
  complete: true;
  version: number;
  contractSha256: string;
  runtimeImage: string;
  previousImage: string;
  currentImage: string;
  previousAssets: AssetRecord[];
  currentAssets: AssetRecord[];
  assets: AssetRecord[];
}
export function prepareAssetContexts(options: {
  previousAssets: string;
  currentAssets: string;
  previousImage: string;
  currentImage: string;
  output: string;
}): Promise<AssetContract>;
