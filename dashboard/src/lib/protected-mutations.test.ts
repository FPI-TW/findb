import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

const session = vi.hoisted(() => ({ require: vi.fn() }))
vi.mock("@tanstack/react-start", () => ({
  createServerFn: () => {
    const builder = {
      validator: () => builder,
      handler: (handler: unknown) => handler,
    }
    return builder
  },
}))
vi.mock("./auth.server", () => ({
  requireDashboardSession: session.require,
  assertSameOrigin: () => {},
  getDashboardConfig: () => ({ apiBaseUrl: "http://fixture.internal" }),
  markPrivateResponse: () => {},
  withDashboardAuthentication: (action: () => Promise<unknown>) => action(),
}))
import { createUser } from "./admin-governance.functions"
import { calendarJsonRequest } from "./calendar.server"
import { confirmSymbolChangeCandidate } from "./symbol-change.functions"
import { DashboardAuthenticationError } from "./auth-errors"

beforeEach(() => {
  session.require.mockResolvedValue({
    token: "fixture-session",
    user: { role: "owner" },
  })
})
afterEach(() => vi.unstubAllGlobals())

describe("governance and calendar protected mutation transport", () => {
  const actions = [
    () =>
      createUser({
        data: {
          username: "fixture",
          display_name: "Fixture",
          role: "viewer",
          must_change_password: true,
        },
      }),
    () =>
      calendarJsonRequest(
        "/api/v1/admin/calendars/TW/2026/publish",
        { expected_revision: 1 },
        ["owner"]
      ),
    () =>
      confirmSymbolChangeCandidate({
        data: {
          candidateId: "019565d2-f838-7c91-85c1-72d4d7bbbe90",
          evidence: "https://example.com/notice",
        },
      }),
  ]
  it.each(actions)(
    "signals local rejected sessions before attempting upstream writes",
    async action => {
      session.require.mockRejectedValue(new DashboardAuthenticationError())
      const transport = vi.fn()
      vi.stubGlobal("fetch", transport)
      await expect(action()).rejects.toThrow(
        "Dashboard authentication required"
      )
      expect(transport).not.toHaveBeenCalled()
    }
  )
  it.each(actions)(
    "normalizes upstream 401 while preserving permission and domain errors",
    async action => {
      const transport = vi
        .fn()
        .mockResolvedValue(
          Response.json({ detail: "Expired" }, { status: 401 })
        )
      vi.stubGlobal("fetch", transport)
      await expect(action()).rejects.toThrow(
        "Dashboard authentication required"
      )
      expect(transport.mock.calls[0]?.[1]).toMatchObject({
        cache: "no-store",
        headers: expect.objectContaining({
          Authorization: "Bearer fixture-session",
        }),
      })
      transport.mockResolvedValue(
        Response.json({ detail: "Insufficient admin role" }, { status: 403 })
      )
      await expect(action()).rejects.toThrow("沒有執行此操作的權限。")
      transport.mockResolvedValue(
        Response.json({ detail: "Domain conflict" }, { status: 409 })
      )
      await expect(action()).rejects.not.toThrow(
        "Dashboard authentication required"
      )
    }
  )
})

describe("symbol change candidate decisions", () => {
  it("are refused locally for a non-owner and keep the API's conflict reason", async () => {
    const transport = vi.fn()
    vi.stubGlobal("fetch", transport)
    const decide = () =>
      confirmSymbolChangeCandidate({
        data: {
          candidateId: "019565d2-f838-7c91-85c1-72d4d7bbbe90",
          evidence: "https://example.com/notice",
        },
      })
    session.require.mockResolvedValue({
      token: "fixture-session",
      user: { role: "operator" },
    })
    await expect(decide()).rejects.toThrow("沒有執行此操作的權限。")
    expect(transport).not.toHaveBeenCalled()

    session.require.mockResolvedValue({
      token: "fixture-session",
      user: { role: "owner" },
    })
    transport.mockResolvedValue(
      Response.json(
        { detail: "Symbol change candidate is already decided" },
        { status: 409 }
      )
    )
    await expect(decide()).rejects.toThrow(
      "Symbol change candidate is already decided"
    )
    expect(transport.mock.calls[0]?.[0].toString()).toBe(
      "http://fixture.internal/api/v1/admin/symbol-change-candidates/019565d2-f838-7c91-85c1-72d4d7bbbe90/confirm"
    )
    expect(JSON.parse(transport.mock.calls[0]?.[1].body as string)).toEqual({
      evidence: "https://example.com/notice",
    })
  })
})
