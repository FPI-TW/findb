import { describe, expect, it } from "vitest"

import { backfillSymbolsError, parseBackfillSymbols } from "./backfill-symbols"

describe("intraday backfill symbol list", () => {
  it("splits on lines, spaces, commas and 、 and keeps each symbol once", () => {
    expect(parseBackfillSymbols("7869, 2330\n0050、7869；00631L")).toEqual({
      symbols: ["7869", "2330", "0050", "00631L"],
      invalid: [],
      tooMany: false,
    })
    expect(backfillSymbolsError(parseBackfillSymbols("  \n"))).toBe("")
  })

  it("names malformed symbols and refuses more than 200", () => {
    const parsed = parseBackfillSymbols("2330 -bad 台積電")
    expect(parsed.symbols).toEqual(["2330"])
    expect(backfillSymbolsError(parsed)).toBe("代號格式不正確：-bad、台積電。")
    const many = parseBackfillSymbols(
      Array.from({ length: 201 }, (_, index) => `S${index}`).join(" ")
    )
    expect(many.tooMany).toBe(true)
    expect(backfillSymbolsError(many)).toBe("代號最多 200 個，目前 201 個。")
  })
})
