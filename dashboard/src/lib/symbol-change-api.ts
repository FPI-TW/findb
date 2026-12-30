import { z } from "zod"

/** Admin symbol change records and the candidates universe releases suggest (#919). */

export const symbolChangeSchema = z.object({
  change_id: z.string(),
  market: z.string(),
  asset_class: z.string(),
  old_symbol: z.string(),
  old_instrument_id: z.string(),
  new_symbol: z.string(),
  new_instrument_id: z.string(),
  effective_date: z.string(),
  evidence: z.string(),
  created_by: z.string(),
  created_at: z.string(),
  retired_by: z.string().nullable().optional(),
  retired_at: z.string().nullable().optional(),
  retired_reason: z.string().nullable().optional(),
})
export type SymbolChange = z.infer<typeof symbolChangeSchema>

export const symbolChangeListSchema = z.object({
  data: z.array(symbolChangeSchema),
})

export const candidateStatusSchema = z.enum(["open", "confirmed", "dismissed"])
export type CandidateStatus = z.infer<typeof candidateStatusSchema>

// Mirrors the Admin API response field for field: a field it does not send
// fails every list that has a candidate.
export const symbolChangeCandidateSchema = z.object({
  candidate_id: z.string(),
  market: z.string(),
  asset_class: z.string(),
  exchange: z.string(),
  old_symbol: z.string(),
  new_symbol: z.string(),
  old_name: z.string(),
  new_name: z.string(),
  effective_date: z.string(),
  provider: z.string(),
  dataset_key: z.string(),
  detected_at: z.string(),
  status: candidateStatusSchema,
  decided_by: z.string().nullable().optional(),
  decided_at: z.string().nullable().optional(),
  decision_note: z.string().nullable().optional(),
  change_id: z.string().nullable().optional(),
  old_instrument_id: z.string().nullable().optional(),
  new_instrument_id: z.string().nullable().optional(),
  recorded_change_id: z.string().nullable().optional(),
  suggested_evidence: z.string(),
})
export type SymbolChangeCandidate = z.infer<typeof symbolChangeCandidateSchema>

export const symbolChangeCandidateListSchema = z.object({
  data: z.array(symbolChangeCandidateSchema),
})

export const symbolChangeConfirmResponseSchema = z.object({
  candidate: symbolChangeCandidateSchema,
  change: symbolChangeSchema,
})

export const symbolChangesRequestSchema = z.object({
  symbol: z
    .string()
    .trim()
    .max(50)
    .transform(value => value.toUpperCase()),
  includeRetired: z.boolean(),
})
export type SymbolChangesRequest = z.input<typeof symbolChangesRequestSchema>

export const candidatesRequestSchema = z.object({
  status: candidateStatusSchema,
})

export const NOTE_MAX_LENGTH = 2000

const note = z.string().trim().min(1).max(NOTE_MAX_LENGTH)

export const candidateConfirmRequestSchema = z.object({
  candidateId: z.uuid(),
  evidence: note,
})

export const candidateDismissRequestSchema = z.object({
  candidateId: z.uuid(),
  reason: note,
})

export function symbolChangesPath(request: SymbolChangesRequest) {
  const parsed = symbolChangesRequestSchema.parse(request)
  const query = new URLSearchParams()
  if (parsed.symbol) query.set("symbol", parsed.symbol)
  if (parsed.includeRetired) query.set("include_retired", "true")
  const suffix = query.toString()
  return `/api/v1/admin/symbol-changes${suffix ? `?${suffix}` : ""}`
}
