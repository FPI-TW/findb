import { createServerFn } from "@tanstack/react-start"

import { adminRequest } from "./admin-request.server"
import { assertSameOrigin } from "./auth.server"
import {
  candidateConfirmRequestSchema,
  candidateDismissRequestSchema,
  candidatesRequestSchema,
  symbolChangeCandidateListSchema,
  symbolChangeCandidateSchema,
  symbolChangeConfirmResponseSchema,
  symbolChangeListSchema,
  symbolChangesPath,
  symbolChangesRequestSchema,
} from "./symbol-change-api"

const CANDIDATES = "/api/v1/admin/symbol-change-candidates"

function postJson(path: string, body: unknown) {
  return adminRequest(
    path,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    ["owner"]
  )
}

export const loadSymbolChanges = createServerFn({ method: "GET" })
  .validator(symbolChangesRequestSchema)
  .handler(async ({ data }) =>
    symbolChangeListSchema.parse(
      await adminRequest(symbolChangesPath(data), { method: "GET" })
    )
  )

export const loadSymbolChangeCandidates = createServerFn({ method: "GET" })
  .validator(candidatesRequestSchema)
  .handler(async ({ data }) =>
    symbolChangeCandidateListSchema.parse(
      await adminRequest(`${CANDIDATES}?status=${data.status}`, {
        method: "GET",
      })
    )
  )

export const confirmSymbolChangeCandidate = createServerFn({ method: "POST" })
  .validator(candidateConfirmRequestSchema)
  .handler(async ({ data }) => {
    assertSameOrigin()
    return symbolChangeConfirmResponseSchema.parse(
      await postJson(`${CANDIDATES}/${data.candidateId}/confirm`, {
        evidence: data.evidence,
      })
    )
  })

export const dismissSymbolChangeCandidate = createServerFn({ method: "POST" })
  .validator(candidateDismissRequestSchema)
  .handler(async ({ data }) => {
    assertSameOrigin()
    return symbolChangeCandidateSchema.parse(
      await postJson(`${CANDIDATES}/${data.candidateId}/dismiss`, {
        reason: data.reason,
      })
    )
  })
