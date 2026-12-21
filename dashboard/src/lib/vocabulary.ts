import datasetNames from "./generated/dataset-names.json"

/**
 * Display names for the stable keys the API returns. Every page shows a key as
 * `中文名(key)` through these helpers, so a name is defined once; filters,
 * URLs, requests and exports keep the bare key.
 */

/** Canonical asset classes (`backend/app/vocabulary.py` KNOWN_ASSET_CLASSES). */
export const ASSET_CLASS_NAMES: Readonly<Record<string, string>> = {
  bond: "債券",
  crypto: "加密貨幣",
  equity: "股票",
  etf: "ETF",
  future: "期貨",
  fx: "外匯",
  index: "指數",
  macro: "總經",
  mixed: "綜合",
}

/** Includes retired keys that still appear in historical records. */
export const DATASET_NAMES: Readonly<Record<string, string>> = datasetNames

/** `中文名(key)`; a key without a name is shown as is. */
export function withName(
  names: Readonly<Record<string, string>>,
  key: string
): string {
  const name = Object.hasOwn(names, key) ? names[key] : undefined
  return name ? `${name}(${key})` : key
}

export const assetClassLabel = (key: string) => withName(ASSET_CLASS_NAMES, key)

export const datasetLabel = (key: string) => withName(DATASET_NAMES, key)
