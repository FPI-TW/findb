import { describe, expect, it } from "vitest"

import {
  candidateConfirmRequestSchema,
  candidateDismissRequestSchema,
  symbolChangesPath,
} from "./symbol-change-api"

describe("symbol change API helpers", () => {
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
