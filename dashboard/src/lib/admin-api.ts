import { z } from "zod"

export const executionProfileSchema = z.enum(["full_market"])

const isoDateTime = z.string().datetime({ offset: true })
const nullableDateTime = isoDateTime.nullable()

const paginationSchema = z.object({
  page: z.number().int().positive(),
  page_size: z.number().int().positive(),
  total_records: z.number().int().nonnegative(),
  total_pages: z.number().int().nonnegative(),
})

const hkT3Schema = z.object({
  active: z.boolean(),
  pending_t3_count: z.number().int().nonnegative(),
  actionable_gap_count: z.number().int().nonnegative(),
  retry_at: isoDateTime,
  expires_at: isoDateTime,
  evaluated_at: isoDateTime,
  phase: z.string(),
  request_status: z.string().nullish(),
  dispatch_wait_scans: z.number().int().nonnegative().optional(),
})
export type HkT3 = z.infer<typeof hkT3Schema>

export const GAP_STATUSES = [
  "missing",
  "blocked",
  "unavailable",
  "pending_t3",
  "actionable",
] as const
export type GapStatus = (typeof GAP_STATUSES)[number]
// Gap details are the one read that classifies a plan; they load on demand, paged.
export const deliveryPlanSummaryRequestSchema = z.object({
  planId: z.uuid(),
  gapStatus: z.array(z.enum(GAP_STATUSES)).max(GAP_STATUSES.length).default([]),
  gapPage: z.number().int().positive().default(1),
  gapPageSize: z.number().int().min(1).max(1000).default(1000),
})
export type DeliveryPlanSummaryRequest = z.infer<
  typeof deliveryPlanSummaryRequestSchema
>

// The plan list carries counts only; `gaps` is filled by the per-plan summary read.
export const deliveryPlanSummarySchema = z.object({
  expected: z.number().int().nonnegative(),
  data: z.number().int().nonnegative(),
  no_data: z.number().int().nonnegative(),
  missing: z.number().int().nonnegative(),
  blocked: z.number().int().nonnegative(),
  // Known cases the provider cannot serve; a plan is complete without them.
  unavailable: z.number().int().nonnegative().default(0),
  // Unavailable members whose provider mapping is missing.
  mapping_gap: z.number().int().nonnegative().default(0),
  deadline_at: isoDateTime,
  is_late: z.boolean(),
  hk_t3: hkT3Schema.nullish(),
  complement_at: nullableDateTime.optional(),
  gaps: z.array(
    z.object({
      member_key: z.string(),
      t3_pending: z.boolean().optional(),
      t3_reason: z.string().optional(),
      status: z.string(),
      reason: z.string().nullable().optional(),
    })
  ),
  // Served symbols outside the frozen list that the plan wrote; never in `expected`.
  unlisted_data: z.number().int().nonnegative().default(0),
  unlisted: z.array(z.string()).default([]),
  // Gaps matching the status filter; older servers omit it.
  gaps_total: z.number().int().nonnegative().optional(),
})
export type DeliveryPlanSummary = z.infer<typeof deliveryPlanSummarySchema>

export const auditFiltersSchema = z.object({
  datasetKey: z.string().trim().max(100).default(""),
  runId: z.union([z.uuid(), z.literal("")]).default(""),
  dateFrom: z.union([z.iso.date(), z.literal("")]).default(""),
  dateTo: z.union([z.iso.date(), z.literal("")]).default(""),
  page: z.number().int().positive().default(1),
  pageSize: z.number().int().min(1).max(100).default(25),
})

export const dashboardRequestSchema = z.object({
  view: z.enum(["overview", "quality", "corrections", "rawPayloads"]),
  audit: auditFiltersSchema,
})

export type DashboardRequest = z.infer<typeof dashboardRequestSchema>
export type OperationsView = DashboardRequest["view"]

export const queueHealthSchema = z.object({
  counts: z.record(z.string(), z.number().int().nonnegative()),
  oldest_queued_at: nullableDateTime,
  oldest_queued_age_seconds: z.number().nonnegative().nullable(),
  unpublished_outbox: z.number().int().nonnegative(),
  oldest_unpublished_outbox_at: nullableDateTime,
  oldest_unpublished_outbox_age_seconds: z.number().nonnegative().nullable(),
  expired_leases: z.number().int().nonnegative(),
  retry_exhausted: z.number().int().nonnegative(),
  last_worker_heartbeat_at: nullableDateTime,
  worker_heartbeat_age_seconds: z.number().nonnegative().nullable(),
  missing_deliveries: z.number().int().nonnegative(),
  oldest_missing_delivery_at: nullableDateTime,
  oldest_missing_delivery_age_seconds: z.number().nonnegative().nullable(),
})

export const schedulerDesiredStateSchema = z.enum(["running", "stopped"])
export type SchedulerDesiredState = z.infer<typeof schedulerDesiredStateSchema>

export const canonicalSlotIdSchema = z.enum([
  "western_markets_window",
  "global_markets_window",
  "taiwan_market_window",
  "asia_pacific_markets_window",
])
export type CanonicalSlotId = z.infer<typeof canonicalSlotIdSchema>

export const feedScheduleSchema = z.object({
  provider: z.string(),
  dataset_key: z.string(),
  market: z.string(),
  scheduled_time: z.string(),
  source_timezone: z.string(),
  target_date_lag_days: z.number().int(),
  next_scheduled_at: isoDateTime,
  completion_deadline: z.object({
    timezone: z.string(),
    local_time: z.string(),
    trade_date_day_offset: z.number().int(),
  }),
})

export const schedulerSchema = z.object({
  feed_schedules: z.array(feedScheduleSchema).optional(),
  execution_profile: executionProfileSchema.optional(),
  environment: z.string().nullable().optional(),
  admission_id: z.string().nullable().optional(),
  admitted_dataset_keys: z.array(z.string()).optional(),
  first_start_dates: z.record(z.string(), z.string().nullable()).optional(),
  feed_readiness: z
    .array(
      z.object({
        dataset_key: z.string(),
        ready: z.boolean(),
        blockers: z.array(z.string()),
        first_start_date: z.string().nullable(),
      })
    )
    .optional(),
  capacity: z
    .object({
      required_requests: z.number().optional(),
      required_bytes: z.number().optional(),
      required_seconds: z.number().optional(),
    })
    .optional(),
  start_allowed: z.boolean().optional(),
  start_blockers: z.array(z.string()).optional(),
  acquisition_allowed: z.boolean().nullable().optional(),
  acquisition_blockers: z.array(z.string()).optional(),
  // Older Backends omit these; the card falls back to a 30-second interval.
  expected_cycle_interval_seconds: z
    .number()
    .int()
    .positive()
    .nullable()
    .optional(),
  running_since: nullableDateTime.optional(),
  scheduler_key: z.string().trim().min(1).max(200),
  provider: z.string().trim().min(1).max(100),
  dataset_keys: z.array(z.string().trim().min(1).max(200)),
  slot_id: canonicalSlotIdSchema,
  scheduled_local_time: z.string().trim().min(1).max(32),
  timezone: z.string().trim().min(1).max(100),
  desired_state: schedulerDesiredStateSchema,
  observed_state: schedulerDesiredStateSchema,
  revision: z.number().int().nonnegative(),
  last_heartbeat_at: nullableDateTime,
  last_cycle_started_at: nullableDateTime,
  last_cycle_completed_at: nullableDateTime,
  last_error: z.string().nullable(),
  created_at: isoDateTime,
  updated_at: isoDateTime,
  heartbeat_age_seconds: z.number().nonnegative().nullable(),
})
export type Scheduler = z.infer<typeof schedulerSchema>

export const schedulersResponseSchema = z.object({
  success: z.literal(true),
  data: z.array(schedulerSchema),
})
export type SchedulersResponse = z.infer<typeof schedulersResponseSchema>

export const schedulerMutationRequestSchema = z.object({
  schedulerKey: z.string().trim().min(1).max(200),
  desiredState: schedulerDesiredStateSchema,
  expectedRevision: z.number().int().nonnegative(),
})
export type SchedulerMutationRequest = z.infer<
  typeof schedulerMutationRequestSchema
>

export const schedulerMutationResponseSchema = z.object({
  success: z.literal(true),
  data: schedulerSchema,
})
export type SchedulerMutationResponse = z.infer<
  typeof schedulerMutationResponseSchema
>

export const freshnessStatusSchema = z.enum([
  "pending_complement",
  "not_due",
  "fresh",
  "partial",
  "late",
  "failed",
  "never_received",
])

export const marketFreshnessSchema = z.object({
  success: z.literal(true),
  data: z.array(
    z.object({
      market: z.string(),
      // Every market the control covers; older Backends send only ``market``.
      markets: z.array(z.string()).default([]),
      execution_profile: executionProfileSchema.optional(),
      scheduler_key: z.string().trim().min(1).max(200),
      provider: z.string().trim().min(1).max(100),
      dataset_keys: z.array(z.string().trim().min(1).max(200)),
      slot_id: canonicalSlotIdSchema,
      scheduled_local_time: z.string().trim().min(1).max(32),
      timezone: z.string().trim().min(1).max(100),
      desired_state: schedulerDesiredStateSchema,
      observed_state: schedulerDesiredStateSchema,
      revision: z.number().int().nonnegative(),
      last_heartbeat_at: nullableDateTime,
      last_cycle_started_at: nullableDateTime,
      last_cycle_completed_at: nullableDateTime,
      last_error: z.string().nullable(),
      heartbeat_age_seconds: z.number().nonnegative().nullable(),
      configuration_status: z.enum(["ready", "error"]),
      configuration_errors: z.array(z.string()),
      monitor_kind: z.enum(["bounded", "full_market"]).default("bounded"),
      activation_state: z
        .enum(["not_activated", "activated", "deactivated"])
        .nullable()
        .default(null),
      active_dataset_keys: z.array(z.string()).default([]),
      pending_feeds: z
        .array(
          z.object({ dataset_key: z.string(), blockers: z.array(z.string()) })
        )
        .default([]),
      status: freshnessStatusSchema,
      expected_data_date: z.iso.date().nullable(),
      coverage_data_date: z.iso.date().nullable(),
      last_fetched_at: nullableDateTime,
      last_successful_update_at: nullableDateTime,
      last_complete_at: nullableDateTime,
      next_scheduled_at: nullableDateTime,
      feed_count: z.number().int().nonnegative(),
      fresh_feed_count: z.number().int().nonnegative(),
      late_feed_count: z.number().int().nonnegative(),
      feeds: z
        .array(
          z.object({
            schedule: feedScheduleSchema.nullable().optional(),
            hk_t3: hkT3Schema.nullish(),
            complement_at: nullableDateTime.optional(),
            dataset_key: z.string(),
            source: z.string(),
            schema_id: z.string().nullable(),
            schema_version: z.number().int().positive().nullable(),
            expected_data_date: z.iso.date().nullable(),
            latest_successful_data_date: z.iso.date().nullable(),
            last_fetched_at: nullableDateTime,
            last_completed_at: nullableDateTime,
            last_run_id: z.uuid().nullable(),
            total_records: z.number().int().nonnegative().nullable(),
            success_records: z.number().int().nonnegative().nullable(),
            failed_records: z.number().int().nonnegative().nullable(),
            policy_outcome: z.string().nullable(),
            open_missing_delivery_alert: z.boolean(),
            last_failure_code: z.string().nullable(),
            configuration_error: z.string().nullable(),
            runtime_eligible: z.boolean().default(true),
            activation_blockers: z.array(z.string()).default([]),
            status: freshnessStatusSchema,
          })
        )
        .default([]),
    })
  ),
})
export type MarketFreshnessResponse = z.infer<typeof marketFreshnessSchema>
export type MarketFreshness = MarketFreshnessResponse["data"][number]

export const missingDeliveriesSchema = z.object({
  data: z.array(
    z.object({
      alert_id: z.uuid(),
      dataset_key: z.string(),
      source: z.string(),
      schema_id: z.string(),
      schema_version: z.number().int(),
      execution_profile: executionProfileSchema.optional(),
      expected_data_date: z.iso.date(),
      status: z.string(),
      first_detected_at: isoDateTime,
      last_detected_at: isoDateTime,
      resolved_at: nullableDateTime,
      details: z
        .object({
          code: z.string(),
          severity: z.string().optional(),
          hk_t3: hkT3Schema.nullish(),
          candidate_count: z.number().int().nonnegative().optional(),
          candidate_release_ids: z.array(z.uuid()).optional(),
          wait_age_seconds: z.number().nonnegative().optional(),
          candidate_age_seconds: z.number().nonnegative().optional(),
          completion_deadline_at: isoDateTime.optional(),
          oldest_candidate_at: isoDateTime.optional(),
          latest_candidate: z
            .object({
              release_id: z.uuid(),
              change_count: z.number().int().nonnegative(),
              change_ratio: z.number().nonnegative(),
              created_at: isoDateTime,
            })
            .optional(),
        })
        .nullable()
        .optional(),
    })
  ),
  pagination: paginationSchema,
})
export type MissingDelivery = z.infer<
  typeof missingDeliveriesSchema
>["data"][number]

export const universeCandidatesRequestSchema = z.object({
  datasetKey: z.string().trim().max(50).default(""),
  provider: z.string().trim().max(50).default(""),
  effectiveDate: z.union([z.iso.date(), z.literal("")]).default(""),
  page: z.number().int().positive().default(1),
  pageSize: z.number().int().min(1).max(100).default(25),
})
export type UniverseCandidatesRequest = z.infer<
  typeof universeCandidatesRequestSchema
>

export const universeReleaseSchema = z.object({
  release_id: z.uuid(),
  dataset_key: z.string(),
  provider: z.string(),
  effective_date: z.iso.date(),
  observed_at: isoDateTime,
  status: z.enum(["candidate", "published"]),
  member_count: z.number().int().positive(),
  member_sha256: z.string(),
  semantic_member_sha256: z.string(),
  change_count: z.number().int().nonnegative(),
  change_ratio: z.number().nonnegative(),
  created_at: isoDateTime,
  published_at: nullableDateTime,
  published_by: z.string().nullable(),
  approval_note: z.string().nullable(),
  comparison_release_id: z.uuid().nullable(),
})

export const universeCandidatesSchema = z.object({
  data: z.array(universeReleaseSchema),
  pagination: paginationSchema,
})
export type UniverseCandidate = z.infer<
  typeof universeCandidatesSchema
>["data"][number]

export const universeRefreshSchema = z.object({
  work_id: z.uuid(),
  provider: z.string(),
  dataset_key: z.string(),
  state: z.string(),
  requested_by: z.string(),
  requested_at: isoDateTime,
  note: z.string(),
  completed_at: nullableDateTime,
  failure_code: z.string().nullable(),
})
export type UniverseRefresh = z.infer<typeof universeRefreshSchema>

export const universeFeedsSchema = z.object({
  data: z.array(
    z.object({
      provider: z.string(),
      dataset_key: z.string(),
      published: universeReleaseSchema.nullable(),
      candidate: universeReleaseSchema.nullable(),
      refresh: universeRefreshSchema.nullable(),
    })
  ),
})
export type UniverseFeed = z.infer<typeof universeFeedsSchema>["data"][number]

export const universeRefreshRequestSchema = z.object({
  provider: z.string().trim().min(1).max(50),
  datasetKey: z.string().trim().min(1).max(50),
  note: z.string().trim().min(5).max(500),
})
export type UniverseRefreshRequest = z.infer<
  typeof universeRefreshRequestSchema
>

export const universeDiffRequestSchema = z.object({ releaseId: z.uuid() })
export type UniverseDiffRequest = z.infer<typeof universeDiffRequestSchema>

export const universeMemberSchema = z.object({
  member_key: z.string(),
  symbol: z.string(),
  provider_symbol: z.string(),
  exchange: z.string(),
  currency: z.string(),
  asset_class: z.string(),
  classification: z.string().nullable(),
  contract_code: z.string().nullable(),
  product_code: z.string().nullable(),
  contract_month: z.string().nullable(),
  session: z.string().nullable(),
  mapping_status: z.string(),
})

export const universeDiffSchema = z.object({
  release: universeReleaseSchema,
  comparison_release: universeReleaseSchema.nullable(),
  added: z.array(universeMemberSchema),
  removed: z.array(universeMemberSchema),
  changed: z.array(
    z.object({
      member_key: z.string(),
      changed_fields: z.array(z.string()),
      before: universeMemberSchema,
      after: universeMemberSchema,
    })
  ),
  unchanged_count: z.number().int().nonnegative(),
})
export type UniverseDiff = z.infer<typeof universeDiffSchema>

export const historicalBackfillItemSchema = z.object({
  item_id: z.uuid(),
  trade_date: z.iso.date(),
  status: z.string(),
  run_id: z.uuid().nullable(),
  failure_code: z.string().nullable(),
  failure_message: z.string().nullable(),
  unlisted_symbols: z.array(z.string()).nullable().default(null),
  member_reasons: z
    .record(z.string(), z.number().int().nonnegative())
    .nullable()
    .default(null),
})
export const historicalBackfillSchema = z.object({
  request_id: z.uuid(),
  request_key: z.string(),
  provider: z.string(),
  dataset_key: z.string(),
  market: z.string(),
  start_date: z.iso.date(),
  end_date: z.iso.date(),
  status: z.enum([
    "queued",
    "running",
    "completed",
    "partial",
    "failed",
    "cancelled",
  ]),
  created_by: z.string(),
  // `month`: each item is one calendar month of an intraday feed (#731).
  granularity: z.enum(["date", "month"]).default("date"),
  cancelled_by: z.string().nullable(),
  cancelled_at: nullableDateTime,
  started_at: nullableDateTime,
  completed_at: nullableDateTime,
  failure_code: z.string().nullable(),
  failure_message: z.string().nullable(),
  created_at: isoDateTime,
  updated_at: isoDateTime,
  // The list asks for counts only; one request's items load when its row opens.
  items: z.array(historicalBackfillItemSchema).default([]),
  item_counts: z.record(z.string(), z.number().int().nonnegative()).default({}),
})
export const historicalBackfillsSchema = z.object({
  data: z.array(historicalBackfillSchema),
  pagination: paginationSchema,
})
export const historicalBackfillItemsRequestSchema = z.object({
  requestId: z.uuid(),
  page: z.number().int().positive().default(1),
  pageSize: z.number().int().min(1).max(500).default(500),
})
export type HistoricalBackfillItemsRequest = z.infer<
  typeof historicalBackfillItemsRequestSchema
>
export const historicalBackfillItemsSchema = z.object({
  data: z.array(historicalBackfillItemSchema),
  pagination: paginationSchema,
})
export const historicalBackfillScopesSchema = z.object({
  data: z.array(
    z.object({
      provider: z.string(),
      dataset_key: z.string(),
      market: z.string(),
      executable: z.boolean(),
    })
  ),
})
export type HistoricalBackfill = z.infer<typeof historicalBackfillSchema>
// The symbols a member-selecting backfill fetches instead of each date's gaps;
// the Backend's own symbol rule and limit.
export const HISTORICAL_BACKFILL_SYMBOL_PATTERN =
  /^\^?[A-Za-z0-9][A-Za-z0-9._-]{0,49}$/
export const HISTORICAL_BACKFILL_MAX_SYMBOLS = 200
const historicalBackfillSymbolsSchema = z
  .array(z.string().regex(HISTORICAL_BACKFILL_SYMBOL_PATTERN))
  .min(1)
  .max(HISTORICAL_BACKFILL_MAX_SYMBOLS)
  .optional()
// A daily feed's request may fetch every member instead of its gaps (#827);
// a symbol list implies the symbols scope, so only `all` is ever sent.
const historicalBackfillMemberScopeSchema = z.enum(["all"]).optional()
// A month backfill of an intraday feed (#731); without it each date is backfilled.
const historicalBackfillGranularitySchema = z.enum(["month"]).optional()
export const historicalBackfillCreateSchema = z.object({
  provider: z.string().regex(/^[a-z0-9_]+$/),
  datasetKey: z.string().min(1).max(50),
  startDate: z.iso.date(),
  endDate: z.iso.date(),
  requestKey: z.string().min(8).max(100),
  symbols: historicalBackfillSymbolsSchema,
  memberScope: historicalBackfillMemberScopeSchema,
  granularity: historicalBackfillGranularitySchema,
})
export const historicalBackfillCancelSchema = z.object({ requestId: z.uuid() })
export const historicalBackfillPreviewSchema = z.object({
  provider: z.string().regex(/^[a-z0-9_]+$/),
  datasetKey: z.string().min(1).max(50),
  startDate: z.iso.date(),
  endDate: z.iso.date(),
  symbols: historicalBackfillSymbolsSchema,
  memberScope: historicalBackfillMemberScopeSchema,
  granularity: historicalBackfillGranularitySchema,
})
export const historicalBackfillPreviewResponseSchema = z.object({
  provider: z.string(),
  dataset_key: z.string(),
  market: z.string().nullable(),
  scope_valid: z.boolean(),
  scope_reason: z.string().nullable(),
  days: z.array(
    z.object({
      trade_date: z.iso.date(),
      valid: z.boolean(),
      reason: z.string().nullable(),
      // Members the date would freeze (for an intraday feed, the ones it would
      // fetch); absent from an older Backend.
      members: z.number().int().nonnegative().nullable().optional(),
    })
  ),
  // A month backfill's preview: each month's days to fetch and its members.
  months: z
    .array(
      z.object({
        month: z.iso.date(),
        days: z.number().int().nonnegative(),
        members: z.number().int().nonnegative().nullable(),
      })
    )
    .default([]),
})

export const dqIssuesSchema = z.object({
  data: z.array(
    z.object({
      id: z.uuid(),
      run_id: z.uuid().nullable(),
      instrument_id: z.uuid().nullable(),
      trade_date: z.iso.date().nullable(),
      issue_type: z.string(),
      severity: z.string(),
      description: z.string().nullable(),
      source: z.string().nullable().optional().default(null),
      provider: z.string().nullable().optional().default(null),
      dataset_key: z.string().nullable().optional().default(null),
      schema_id: z.string().nullable().optional().default(null),
      schema_version: z
        .number()
        .int()
        .positive()
        .nullable()
        .optional()
        .default(null),
      raw_payload_id: z.uuid().nullable().optional().default(null),
      raw_available: z.boolean().default(false),
      fetched_at: nullableDateTime.optional().default(null),
      request_key: z.string().nullable().optional().default(null),
      batch_data_date: z.iso.date().nullable().optional().default(null),
      policy_detail: z
        .record(z.string(), z.json())
        .nullable()
        .optional()
        .default(null),
      resolved: z.boolean(),
      created_at: isoDateTime,
    })
  ),
  pagination: paginationSchema,
})
export type DQIssue = z.infer<typeof dqIssuesSchema>["data"][number]

export const correctionsSchema = z.object({
  data: z.array(
    z.object({
      id: z.uuid(),
      table_name: z.string(),
      record_id: z.uuid(),
      instrument_id: z.uuid().nullable(),
      trade_date: z.iso.date().nullable(),
      corrected_by: z.string(),
      correction_reason: z.string(),
      created_at: isoDateTime,
    })
  ),
  pagination: paginationSchema,
})
export type Correction = z.infer<typeof correctionsSchema>["data"][number]

export const rawPayloadSchema = z.object({
  raw_payload_id: z.uuid(),
  idempotency_key: z.string(),
  run_id: z.uuid(),
  dataset_key: z.string(),
  source: z.string(),
  schema_id: z.string().nullable(),
  schema_version: z.number().int().nullable(),
  request_key: z.string(),
  payload: z.unknown().pipe(z.json()).nullable(),
  fetched_at: isoDateTime,
  expire_at: isoDateTime,
  created_at: isoDateTime,
})

export const rawPayloadsSchema = z.object({
  data: z.array(
    rawPayloadSchema.extend({
      payload: z.null(),
    })
  ),
  pagination: paginationSchema,
})
export type RawPayloadListItem = z.infer<
  typeof rawPayloadsSchema
>["data"][number]

export const rawPayloadDetailRequestSchema = z.object({
  rawPayloadId: z.uuid(),
})
export type RawPayloadDetailRequest = z.infer<
  typeof rawPayloadDetailRequestSchema
>
export type RawPayload = z.infer<typeof rawPayloadSchema>

const panelErrorSchema = z.object({
  ok: z.literal(false),
  error: z.string(),
})

function panelResultSchema<T extends z.ZodType>(schema: T) {
  return z.union([
    z.object({ ok: z.literal(true), data: schema }),
    panelErrorSchema,
  ])
}

const responseMetadataSchema = z.object({ fetchedAt: isoDateTime })

export const dashboardResponseSchema = z.discriminatedUnion("view", [
  responseMetadataSchema.extend({
    view: z.literal("overview"),
    freshness: panelResultSchema(marketFreshnessSchema),
    queue: panelResultSchema(queueHealthSchema),
    schedulers: panelResultSchema(schedulersResponseSchema),
  }),
  responseMetadataSchema.extend({
    view: z.literal("quality"),
    issues: panelResultSchema(dqIssuesSchema),
  }),
  responseMetadataSchema.extend({
    view: z.literal("corrections"),
    corrections: panelResultSchema(correctionsSchema),
  }),
  responseMetadataSchema.extend({
    view: z.literal("rawPayloads"),
    rawPayloads: panelResultSchema(rawPayloadsSchema),
  }),
])

export type DashboardResponse = z.infer<typeof dashboardResponseSchema>
export type FreshnessStatus = z.infer<typeof freshnessStatusSchema>
export type PanelResult<T> =
  { ok: true; data: T } | { ok: false; error: string }

function mergePanel<T>(
  current: PanelResult<T> | undefined,
  next: PanelResult<T>
): { panel: PanelResult<T>; error: string } {
  if (next.ok) return { panel: next, error: "" }
  return {
    panel: current?.ok ? current : next,
    error: next.error,
  }
}

export type DashboardPanelName =
  | "freshness"
  | "queue"
  | "schedulers"
  | "issues"
  | "corrections"
  | "rawPayloads"
export type DashboardPanelErrors = Partial<Record<DashboardPanelName, string>>

export function dashboardPanels(
  response: DashboardResponse
): [DashboardPanelName, PanelResult<unknown>][] {
  switch (response.view) {
    case "overview":
      return [
        ["freshness", response.freshness],
        ["queue", response.queue],
        ["schedulers", response.schedulers],
      ]
    case "quality":
      return [["issues", response.issues]]
    case "corrections":
      return [["corrections", response.corrections]]
    case "rawPayloads":
      return [["rawPayloads", response.rawPayloads]]
  }
}

export function mergeDashboardRefresh(
  current: DashboardResponse | null,
  next: DashboardResponse
): { data: DashboardResponse; errors: DashboardPanelErrors } {
  if (next.view === "overview") {
    const previous = current?.view === "overview" ? current : undefined
    const freshness = mergePanel(previous?.freshness, next.freshness)
    const queue = mergePanel(previous?.queue, next.queue)
    const schedulers = mergePanel(previous?.schedulers, next.schedulers)
    return {
      data: {
        ...next,
        freshness: freshness.panel,
        queue: queue.panel,
        schedulers: schedulers.panel,
      },
      errors: {
        freshness: freshness.error,
        queue: queue.error,
        schedulers: schedulers.error,
      },
    }
  }
  if (next.view === "quality") {
    const previous = current?.view === next.view ? current : undefined
    const result = mergePanel(previous?.issues, next.issues)
    return {
      data: { ...next, issues: result.panel },
      errors: { issues: result.error },
    }
  }
  if (next.view === "corrections") {
    const previous = current?.view === next.view ? current : undefined
    const result = mergePanel(previous?.corrections, next.corrections)
    return {
      data: { ...next, corrections: result.panel },
      errors: { corrections: result.error },
    }
  }
  const previous = current?.view === next.view ? current : undefined
  const result = mergePanel(previous?.rawPayloads, next.rawPayloads)
  return {
    data: { ...next, rawPayloads: result.panel },
    errors: { rawPayloads: result.error },
  }
}

export function buildAuditSearch(filters: DashboardRequest["audit"]) {
  const params = new URLSearchParams({
    page: filters.page.toString(),
    page_size: filters.pageSize.toString(),
  })
  if (filters.datasetKey) params.set("dataset_key", filters.datasetKey)
  if (filters.runId) params.set("run_id", filters.runId)
  if (filters.dateFrom) params.set("date_from", filters.dateFrom)
  if (filters.dateTo) params.set("date_to", filters.dateTo)
  return params
}

export const COMPLETENESS_STATES = [
  "complete",
  "incomplete",
  "late",
  "pending_complement",
  "not_due",
  "not_planned",
  "closed",
  "not_started",
  "backfilled",
  "backfill_partial",
] as const
export type CompletenessState = (typeof COMPLETENESS_STATES)[number]
export const completenessRequestSchema = z.object({
  dateFrom: z.union([z.iso.date(), z.literal("")]).default(""),
  dateTo: z.union([z.iso.date(), z.literal("")]).default(""),
  datasetKey: z.string().trim().max(100).default(""),
})
export type CompletenessRequest = z.infer<typeof completenessRequestSchema>
const completenessCountsSchema = z.object({
  expected: z.number().int().nonnegative(),
  data: z.number().int().nonnegative(),
  no_data: z.number().int().nonnegative(),
  missing: z.number().int().nonnegative(),
  blocked: z.number().int().nonnegative(),
  unavailable: z.number().int().nonnegative(),
  mapping_gap: z.number().int().nonnegative(),
  unlisted_data: z.number().int().nonnegative(),
})
export const completenessCellSchema = z.object({
  trade_date: z.iso.date(),
  state: z.enum(COMPLETENESS_STATES),
  hk_t3: hkT3Schema.nullish(),
  complement_at: nullableDateTime.optional(),
  plan_id: z.uuid().nullable(),
  deadline_at: nullableDateTime,
  counts: completenessCountsSchema.nullable(),
  counts_synced: z.boolean(),
  open_alert: z.boolean(),
  // A date without a daily plan that a historical backfill settled.
  backfill_completed_at: nullableDateTime.default(null),
})
export const completenessSchema = z.object({
  execution_profile: executionProfileSchema,
  date_from: z.iso.date(),
  date_to: z.iso.date(),
  evaluated_at: isoDateTime,
  rows: z.array(
    z.object({
      dataset_key: z.string(),
      provider: z.string(),
      market: z.string(),
      first_start_date: z.iso.date().nullable(),
      latest_due_date: z.iso.date(),
      cells: z.array(completenessCellSchema),
    })
  ),
})
export type Completeness = z.infer<typeof completenessSchema>
export type CompletenessRow = Completeness["rows"][number]
export type CompletenessCell = z.infer<typeof completenessCellSchema>

export const deliveryResourceRequestSchema = z.object({
  resource: z.enum(["alerts", "backfills", "scopes", "providerWork"]),
  page: z.number().int().positive().default(1),
  pageSize: z.number().int().min(1).max(100).default(25),
})
export type DeliveryResourceRequest = z.infer<
  typeof deliveryResourceRequestSchema
>
export const providerWorkSchema = z.object({
  data: z.array(
    z.object({
      work_id: z.uuid(),
      provider: z.string(),
      dataset_key: z.string(),
      kind: z.string(),
      stable_key: z.string(),
      trade_date: z.string().nullable(),
      execution_profile: z.string().nullable(),
      state: z.string(),
      queue_order: z.number(),
      position: z.number().nullable(),
      active: z.boolean(),
      drain_only: z.boolean(),
      attempt_number: z.number(),
      not_before: isoDateTime,
      started_at: isoDateTime.nullable().optional(),
      heartbeat_at: isoDateTime.nullable(),
      wait_reason: z.string().nullable(),
      daily_runtime_window: z
        .object({
          open: z.boolean(),
          next_open_at: isoDateTime.nullable(),
          closes_at: isoDateTime.nullable(),
        })
        .nullable()
        .optional(),
      last_batch: z
        .object({
          processed: z.number().int().nonnegative().optional(),
          elapsed_seconds: z.number().nonnegative().optional(),
          reason: z.string().optional(),
          counts: z
            .record(z.string(), z.number().int().nonnegative())
            .optional(),
          failures: z
            .array(
              z.object({
                member_key: z.string(),
                reason: z.string(),
                attempts: z.number().int().nonnegative(),
              })
            )
            .optional(),
        })
        .nullable()
        .optional(),
      last_failure_code: z.string().nullable().optional(),
      last_failure_detail: z
        .object({
          reason: z.string(),
          category: z.string().optional(),
          http_status: z.number().int().optional(),
          provider_code: z.number().int().optional(),
          dispatched: z.boolean().optional(),
        })
        .nullable()
        .optional(),
    })
  ),
})
export const deliveryResourceResponseSchema = z.discriminatedUnion("resource", [
  z.object({ resource: z.literal("providerWork"), result: providerWorkSchema }),
  z.object({ resource: z.literal("alerts"), result: missingDeliveriesSchema }),
  z.object({
    resource: z.literal("backfills"),
    result: historicalBackfillsSchema,
  }),
  z.object({
    resource: z.literal("scopes"),
    result: historicalBackfillScopesSchema,
  }),
])
export type DeliveryResourceResponse = z.infer<
  typeof deliveryResourceResponseSchema
>
