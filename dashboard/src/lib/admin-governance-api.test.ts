import { describe, expect, it } from "vitest"

import {
  adminLoginResponseSchema,
  createCredentialSchema,
  credentialMutationResponseSchema,
  credentialsOverviewSchema,
  credentialsResponseSchema,
  credentialFiltersSchema,
  SOURCE_PROVIDERS,
  SOURCE_PROVIDER_DATASETS,
  userMutationResponseSchema,
} from "./admin-governance-api"

const timestamp = "2026-07-28T02:00:00Z"
const user = {
  user_id: "019565d2-f838-7c91-85c1-72d4d7bbbe97",
  username: "owner",
  display_name: "Primary Owner",
  role: "owner",
  is_active: true,
  must_change_password: false,
}
const credential = {
  credential_ref: "serve:019565d2-f838-7c91-85c1-72d4d7bbbe98",
  id: "019565d2-f838-7c91-85c1-72d4d7bbbe98",
  kind: "serve",
  name: "lookup",
  owner: "web",
  description: null,
  status: "active",
  fingerprint: "sha256:abcd",
  role: null,
  scopes: ["eod:read"],
  policies: { page_size_limit: 100 },
  created_at: timestamp,
  expires_at: null,
  revoked_at: null,
  last_used_at: timestamp,
  usage_count: 42,
  rotated_from_id: null,
}

describe("admin governance wire contracts", () => {
  it("exposes governed provider credential scopes including inactive staged feeds", () => {
    expect(SOURCE_PROVIDERS).toEqual([
      "factset",
      "finlab",
      "fmp",
      "hkex",
      "taifex",
      "tpex",
      "twelve_data",
      "twse",
    ])
    expect(SOURCE_PROVIDER_DATASETS).toEqual({
      twelve_data: ["us_equity_eod"],
      finlab: [
        "tw_equity_bar_1m",
        "tw_equity_eod",
        "tw_equity_tick",
        "tw_etf_bar_1m",
        "tw_etf_eod",
        "tw_etf_tick",
        "tw_market_panel_early",
        "tw_market_panel_late",
      ],
      taifex: ["tw_futures_eod"],
      factset: ["hk_equity_eod"],
      hkex: [
        "hk_equity_official_eod",
        "hk_index_changes",
        "hk_index_constituents",
      ],
      fmp: [
        "hk_equity_fmp_eod",
        "hk_index_eod",
        "us_corporate_action",
        "us_dollar_index_eod",
        "us_equity_fmp_eod",
        "us_index_eod",
      ],
      twse: [
        "tw_twse_index_eod",
        "tw_twse_institutional_stock",
        "tw_twse_institutional_summary",
      ],
      tpex: [
        "tw_tpex_index_eod",
        "tw_tpex_institutional_stock",
        "tw_tpex_institutional_summary",
      ],
    })
  })

  it("accepts FactSet HK source credentials and rejects unrelated datasets", () => {
    const input = {
      kind: "source",
      name: "factset-fetcher",
      owner: "data-platform",
      source_name: "factset",
      allowed_datasets: ["hk_equity_eod"],
    }
    expect(createCredentialSchema.parse(input)).toMatchObject(input)
    expect(
      createCredentialSchema.safeParse({
        ...input,
        allowed_datasets: ["us_equity_eod"],
      }).success
    ).toBe(false)
  })

  it("parses backend login and keeps opaque secrets out of the user object", () => {
    const result = adminLoginResponseSchema.parse({
      access_token: "opaque-token",
      token_type: "bearer",
      expires_at: timestamp,
      user,
    })
    expect(result.access_token).toBe("opaque-token")
    expect(result.user).not.toHaveProperty("access_token")
  })

  it("parses credential list and overview status", () => {
    expect(
      credentialsResponseSchema.parse({ data: [credential] }).data[0]
    ).toMatchObject({
      kind: "serve",
      usage_count: 42,
    })
    expect(
      credentialsOverviewSchema.parse({
        auth_mode: "db_only",
        serve_require_auth: true,
        counts: {
          active: 1,
          expiring: 0,
          expired: 0,
          revoked: 0,
        },
        usage_updated_at: timestamp,
      }).auth_mode
    ).toBe("db_only")
  })

  it("canonicalizes credential URL filters for deep links and back navigation", () => {
    expect(
      credentialFiltersSchema.parse({
        kind: "serve",
        status: "active",
        owner: "  web  ",
      })
    ).toEqual({ kind: "serve", status: "active", owner: "web" })
    expect(credentialFiltersSchema.parse({})).toEqual({
      kind: "",
      status: "",
      owner: "",
    })
    expect(
      credentialFiltersSchema.parse({
        kind: "unknown",
        status: "unknown",
        owner: 42,
      })
    ).toEqual({ kind: "", status: "", owner: "" })
  })

  it("validates discriminated source, serve, and admin issue inputs", () => {
    expect(
      createCredentialSchema.parse({
        kind: "source",
        name: "fetcher",
        owner: "data-platform",
        source_name: "twelve_data",
        allowed_datasets: ["us_equity_eod"],
      }).kind
    ).toBe("source")
    expect(() =>
      createCredentialSchema.parse({
        kind: "source",
        name: "blocked-fetcher",
        owner: "data-platform",
        source_name: "twelve_data",
        allowed_datasets: [],
      })
    ).toThrow()
    expect(
      createCredentialSchema.parse({
        kind: "source",
        name: "finlab-fetcher",
        owner: "data-platform",
        source_name: "finlab",
        allowed_datasets: ["tw_equity_eod"],
      })
    ).toMatchObject({
      kind: "source",
      source_name: "finlab",
      allowed_datasets: ["tw_equity_eod"],
    })
    expect(
      createCredentialSchema.safeParse({
        kind: "source",
        name: "legacy-null-scope-fetcher",
        owner: "data-platform",
        source_name: "finlab",
        allowed_datasets: null,
      }).success
    ).toBe(false)
    // Retired provider: Shioaji credentials can no longer be issued.
    expect(
      createCredentialSchema.safeParse({
        kind: "source",
        name: "retired",
        owner: "data-platform",
        source_name: "shioaji",
        allowed_datasets: ["tw_equity_minute"],
      }).success
    ).toBe(false)
    expect(() =>
      createCredentialSchema.parse({
        kind: "source",
        name: "shioaji-duplicate",
        owner: "data-platform",
        source_name: "shioaji",
        allowed_datasets: ["tw_equity_minute", "tw_equity_minute"],
      })
    ).toThrow()
    expect(() =>
      createCredentialSchema.parse({
        kind: "source",
        name: "cross-provider",
        owner: "data-platform",
        source_name: "twelve_data",
        allowed_datasets: ["tw_equity_eod"],
      })
    ).toThrow()
    expect(() =>
      createCredentialSchema.parse({
        kind: "source",
        name: "retired-dataset",
        owner: "data-platform",
        source_name: "finlab",
        allowed_datasets: ["retired_dataset"],
      })
    ).toThrow()
    expect(
      createCredentialSchema.parse({
        kind: "serve",
        name: "lookup",
        owner: "web",
      }).kind
    ).toBe("serve")
    expect(
      createCredentialSchema.parse({
        kind: "admin",
        name: "automation",
        owner: "platform",
        role: "viewer",
      }).kind
    ).toBe("admin")
    expect(
      createCredentialSchema.safeParse({
        kind: "admin",
        owner: "",
        role: "root",
      }).success
    ).toBe(false)
  })

  it("parses one-time credential and temporary-password responses", () => {
    expect(
      credentialMutationResponseSchema.parse({
        api_key: "findb_srv_once",
        data: credential,
      }).api_key
    ).toBe("findb_srv_once")
    expect(
      userMutationResponseSchema.parse({
        data: { ...user, must_change_password: true },
        temporary_password: "one-time-password",
      }).temporary_password
    ).toBe("one-time-password")
  })
})
