import { describe, expect, it } from "vitest"

import { SOURCE_PROVIDER_DATASETS } from "./generated/provider-catalog"
import {
  assetClassLabel,
  DATASET_NAMES,
  datasetLabel,
  withName,
} from "./vocabulary"

describe("display names", () => {
  it("keeps asset class keys and uses short dataset names", () => {
    expect(assetClassLabel("index")).toBe("指數(index)")
    expect(datasetLabel("tw_equity_eod")).toBe("台股日K")
  })

  it("distinguishes US providers and marks retired minute bars", () => {
    expect(DATASET_NAMES.us_equity_eod).toBe("美股日K（Twelve Data 補缺）")
    expect(DATASET_NAMES.us_equity_fmp_eod).toBe("美股日K（FMP）")
    expect(DATASET_NAMES.tw_equity_minute).toBe("台股分鐘 K（已退役）")
    expect(DATASET_NAMES.tw_etf_minute).toBe("台股 ETF 分鐘 K（已退役）")
  })

  it("shows a key without a name as is", () => {
    expect(assetClassLabel("warrant")).toBe("warrant")
    expect(datasetLabel("new_dataset")).toBe("new_dataset")
    expect(datasetLabel("toString")).toBe("toString")
    expect(withName({}, "toString")).toBe("toString")
  })

  it("names every dataset in the provider catalog", () => {
    const unnamed = Object.values(SOURCE_PROVIDER_DATASETS)
      .flat()
      .filter(key => !Object.hasOwn(DATASET_NAMES, key))
    expect(unnamed).toEqual([])
  })
})
