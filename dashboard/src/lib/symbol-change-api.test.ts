import { describe, expect, it } from "vitest"

import {
  candidateConfirmRequestSchema,
  candidateDismissRequestSchema,
  symbolChangeCandidateListSchema,
  symbolChangesPath,
} from "./symbol-change-api"

// Every field SymbolChangeCandidateResponse sends, and no other.
const listedCandidate = {
  candidate_id: "019565d2-f838-7c91-85c1-72d4d7bbbe90",
  market: "US",
  asset_class: "equity",
  exchange: "XNAS",
  old_symbol: "TCBI",
  new_symbol: "TXCP",
  old_name: "Texas Capital Bancshares, Inc. - Common Stock",
  new_name: "Texas Capital Bancshares, Inc. - Common Stock",
  effective_date: "2026-12-01",
  provider: "fmp",
  dataset_key: "us_equity_fmp_eod",
  detected_at: "2026-12-01T22:30:30.159889Z",
  status: "open",
  decided_by: null,
  decided_at: null,
  decision_note: null,
  change_id: null,
  old_instrument_id: "019565d2-f838-7c91-85c1-72d4d7bbbe93",
  new_instrument_id: null,
  recorded_change_id: null,
  suggested_evidence:
    "fmp us_equity_fmp_eod universe 2026-12-01: TCBI left and TXCP joined XNAS",
}

describe("symbol change API helpers", () => {
  it("reads a candidate list the way the Admin API sends it", () => {
    const parsed = symbolChangeCandidateListSchema.parse({
      data: [listedCandidate],
    })
    expect(parsed.data[0]?.new_symbol).toBe("TXCP")
  })

  it("asks for the records of one symbol, retired ones only on request", () => {
    expect(symbolChangesPath({ symbol: "", includeRetired: false })).toBe(
      "/api/v1/admin/symbol-changes"
    )
    expect(symbolChangesPath({ symbol: " dcm ", includeRetired: true })).toBe(
      "/api/v1/admin/symbol-changes?symbol=DCM&include_retired=true"
    )
    expect(symbolChangesPath({ symbol: "a&b", includeRetired: false })).toBe(
      "/api/v1/admin/symbol-changes?symbol=A%26B"
    )
  })

  it("requires a candidate id and a note for a decision", () => {
    const candidateId = "019565d2-f838-7c91-85c1-72d4d7bbbe90"
    expect(
      candidateConfirmRequestSchema.parse({
        candidateId,
        evidence: "  https://example.com  ",
      }).evidence
    ).toBe("https://example.com")
    expect(
      candidateConfirmRequestSchema.safeParse({ candidateId, evidence: " " })
        .success
    ).toBe(false)
    expect(
      candidateDismissRequestSchema.safeParse({
        candidateId: "../users",
        reason: "Different funds.",
      }).success
    ).toBe(false)
    expect(
      candidateDismissRequestSchema.safeParse({
        candidateId,
        reason: "x".repeat(2001),
      }).success
    ).toBe(false)
  })
})
