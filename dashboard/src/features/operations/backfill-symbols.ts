import {
  HISTORICAL_BACKFILL_MAX_SYMBOLS,
  HISTORICAL_BACKFILL_SYMBOL_PATTERN,
} from "../../lib/admin-api"

export interface ParsedBackfillSymbols {
  // Valid symbols in the order first pasted; a repeat counts once.
  symbols: string[]
  invalid: string[]
  tooMany: boolean
}

/**
 * An intraday backfill's pasted symbol list: one per line, or separated by
 * spaces, commas, semicolons or 、.
 */
export function parseBackfillSymbols(text: string): ParsedBackfillSymbols {
  const unique = [...new Set(text.split(/[\s,，、;；]+/).filter(Boolean))]
  const symbols = unique.filter(token =>
    HISTORICAL_BACKFILL_SYMBOL_PATTERN.test(token)
  )
  return {
    symbols,
    invalid: unique.filter(
      token => !HISTORICAL_BACKFILL_SYMBOL_PATTERN.test(token)
    ),
    tooMany: symbols.length > HISTORICAL_BACKFILL_MAX_SYMBOLS,
  }
}

/** Why the pasted list cannot be sent, or "" when it can. */
export function backfillSymbolsError(parsed: ParsedBackfillSymbols): string {
  if (parsed.invalid.length > 0)
    return `代號格式不正確：${parsed.invalid.slice(0, 5).join("、")}${
      parsed.invalid.length > 5 ? ` 等 ${parsed.invalid.length} 個` : ""
    }。`
  if (parsed.tooMany)
    return `代號最多 ${HISTORICAL_BACKFILL_MAX_SYMBOLS} 個，目前 ${parsed.symbols.length} 個。`
  return ""
}
