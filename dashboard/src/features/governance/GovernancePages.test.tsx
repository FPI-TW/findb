import { DashboardAuthenticationError } from "../../lib/auth-errors"
import { OperationsRefreshProvider } from "../../components/OperationsRefresh"
import "@testing-library/jest-dom/vitest"

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  cleanup,
  fireEvent,
  render as rtlRender,
  screen,
  waitFor,
} from "@testing-library/react"
import type { ReactNode } from "react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { toast, Toaster } from "../../components/ui/toast"

const mocks = vi.hoisted(() => ({
  loadCredentials: vi.fn(),
  loadCredentialsOverview: vi.fn(),
  issueCredential: vi.fn(),
  rotateCredential: vi.fn(),
  revokeCredential: vi.fn(),
  loadUsers: vi.fn(),
  createUser: vi.fn(),
  updateUser: vi.fn(),
  resetUserPassword: vi.fn(),
}))

vi.mock("@tanstack/react-start", () => ({
  useServerFn: (serverFn: unknown) => serverFn,
}))

vi.mock("../../lib/admin-governance.functions", () => mocks)

import {
  chooseSelectOption,
  closeSelect,
  openSelect,
} from "../../test-utils/select"
import { CredentialsPage } from "./CredentialsPage"
import { UsersPage } from "./UsersPage"

function render(ui: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return rtlRender(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>
  )
}

const timestamp = "2026-07-28T02:00:00Z"
const credential = {
  credential_ref: "serve:019565d2-f838-7c91-85c1-72d4d7bbbe98",
  id: "019565d2-f838-7c91-85c1-72d4d7bbbe98",
  kind: "serve" as const,
  name: "lookup",
  owner: "web",
  description: null,
  status: "active" as const,
  fingerprint: "sha256:abcd",
  role: null,
  scopes: ["eod:read"],
  policies: {},
  created_at: timestamp,
  expires_at: null,
  revoked_at: null,
  last_used_at: timestamp,
  usage_count: 42,
  rotated_from_id: null,
}
const user = {
  user_id: "019565d2-f838-7c91-85c1-72d4d7bbbe97",
  username: "owner",
  display_name: "Primary Owner",
  role: "owner" as const,
  is_active: true,
  must_change_password: false,
  last_login_at: timestamp,
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.loadCredentials.mockResolvedValue({ data: [credential] })
  mocks.loadCredentialsOverview.mockResolvedValue({
    auth_mode: "db_only",
    serve_require_auth: true,
    counts: {
      active: 1,
      expiring: 0,
      expired: 0,
      revoked: 0,
    },
    usage_updated_at: timestamp,
  })
  mocks.loadUsers.mockResolvedValue({ data: [user] })
})

afterEach(() => {
  toast.dismiss()
  cleanup()
  vi.restoreAllMocks()
})

describe("governance pages", () => {
  it("keeps credential mutation controls hidden from viewers", async () => {
    render(<CredentialsPage role="viewer" />)

    expect(await screen.findByText("lookup")).toBeInTheDocument()
    expect(screen.queryByText("簽發 credential")).not.toBeInTheDocument()
    expect(screen.queryByLabelText("輪替 lookup")).not.toBeInTheDocument()
    expect(screen.queryByLabelText("撤銷 lookup")).not.toBeInTheDocument()
  })

  it("maps credential filters to URL search and hydrates them on navigation", async () => {
    const updateSearch = vi.fn()
    const search = { kind: "", status: "", owner: "" } as const
    const { rerender } = render(
      <CredentialsPage
        role="owner"
        search={search}
        updateSearch={updateSearch}
      />
    )

    await screen.findByText("lookup")
    chooseSelectOption(screen.getByLabelText("Credential 類型"), "Serve")
    chooseSelectOption(screen.getByLabelText("Credential 狀態"), "Active")
    fireEvent.change(screen.getByLabelText("Credential owner"), {
      target: { value: "  web  " },
    })
    fireEvent.click(screen.getByRole("button", { name: "查詢" }))

    expect(updateSearch).toHaveBeenCalledWith({
      kind: "serve",
      status: "active",
      owner: "web",
    })

    rerender(
      <QueryClientProvider
        client={
          new QueryClient({
            defaultOptions: { queries: { retry: false, gcTime: 0 } },
          })
        }
      >
        <CredentialsPage
          role="owner"
          search={{ kind: "admin", status: "revoked", owner: "platform" }}
          updateSearch={updateSearch}
        />
      </QueryClientProvider>
    )
    await waitFor(() => {
      expect(screen.getByLabelText("Credential 類型")).toHaveTextContent(
        "Admin"
      )
      expect(screen.getByLabelText("Credential 狀態")).toHaveTextContent(
        "Revoked"
      )
      expect(screen.getByLabelText("Credential owner")).toHaveValue("platform")
    })
  })

  it("surfaces credential query loading, error, and empty states through DataTable", async () => {
    mocks.loadCredentials.mockRejectedValueOnce(
      new Error("credential 讀取失敗")
    )
    render(<CredentialsPage role="viewer" />)

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "credential 讀取失敗"
    )

    cleanup()
    mocks.loadCredentials.mockResolvedValueOnce({ data: [] })
    render(<CredentialsPage role="viewer" />)
    expect(
      await screen.findByText("沒有符合條件的 credential。")
    ).toBeInTheDocument()
  })

  it("issues a source credential and displays its secret once", async () => {
    mocks.issueCredential.mockResolvedValue({
      api_key: "findb_src_one_time",
      data: { ...credential, kind: "source", name: "fetcher" },
    })
    render(<CredentialsPage role="owner" />)

    await screen.findByText("lookup")
    fireEvent.change(screen.getByLabelText("名稱"), {
      target: { value: "fetcher" },
    })
    fireEvent.change(screen.getByLabelText("Owner"), {
      target: { value: "data-platform" },
    })
    chooseSelectOption(screen.getByLabelText("Source name"), "twelve_data")
    fireEvent.click(screen.getByRole("button", { name: "簽發" }))

    expect(await screen.findByText("findb_src_one_time")).toBeInTheDocument()
    expect(screen.getByText("此密鑰只會顯示一次")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "下載 JSON" })
    ).toBeInTheDocument()
    expect(mocks.issueCredential).toHaveBeenCalledWith({
      data: expect.objectContaining({
        kind: "source",
        name: "fetcher",
        owner: "data-platform",
        source_name: "twelve_data",
        allowed_datasets: ["us_equity_eod"],
      }),
    })
    fireEvent.click(screen.getByRole("button", { name: "關閉" }))
    expect(screen.queryByText("findb_src_one_time")).not.toBeInTheDocument()
  })

  it("shows the exact provider governance datasets", async () => {
    render(<CredentialsPage role="owner" />)

    await screen.findByText("lookup")
    expect(
      screen.getByText("美股日K（Twelve Data 補缺）(us_equity_eod)")
    ).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "簽發" })).toBeEnabled()

    chooseSelectOption(screen.getByLabelText("Source name"), "finlab")
    expect(
      screen.queryByText("美股日K（Twelve Data 補缺）(us_equity_eod)")
    ).not.toBeInTheDocument()
    expect(screen.getByText("台股日K(tw_equity_eod)")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "簽發" })).toBeEnabled()

    // Retired provider: Shioaji must not be offered for new credentials.
    const sourceOptions = openSelect(screen.getByLabelText("Source name"))
    expect(sourceOptions).toContain("taifex")
    expect(sourceOptions).not.toContain("shioaji")
    closeSelect()
    expect(screen.getByText("台股 ETF 日K(tw_etf_eod)")).toBeInTheDocument()
    chooseSelectOption(screen.getByLabelText("Source name"), "taifex")
    expect(screen.getByText("台灣期貨日K(tw_futures_eod)")).toBeInTheDocument()
    expect(
      screen.queryByText("台股分鐘 K（已退役）(tw_equity_minute)")
    ).not.toBeInTheDocument()
  })

  it("issues a source credential with the provider's exact governed datasets", async () => {
    mocks.issueCredential.mockResolvedValue({
      api_key: "findb_src_finlab",
      data: {
        ...credential,
        kind: "source",
        name: "finlab-fetcher",
        scopes: ["tw_equity_eod"],
        policies: {
          source_name: "finlab",
          allowed_datasets: [
            "tw_equity_bar_1m",
            "tw_equity_eod",
            "tw_equity_tick",
            "tw_etf_bar_1m",
            "tw_etf_eod",
            "tw_etf_tick",
            "tw_market_panel_early",
            "tw_market_panel_late",
          ],
        },
      },
    })
    render(<CredentialsPage role="owner" />)

    await screen.findByText("lookup")
    fireEvent.change(screen.getByLabelText("名稱"), {
      target: { value: "finlab-fetcher" },
    })
    fireEvent.change(screen.getByLabelText("Owner"), {
      target: { value: "data-platform" },
    })
    chooseSelectOption(screen.getByLabelText("Source name"), "finlab")
    expect(screen.getByRole("button", { name: "簽發" })).toBeEnabled()
    fireEvent.click(screen.getByRole("button", { name: "簽發" }))

    await waitFor(() =>
      expect(mocks.issueCredential).toHaveBeenCalledWith({
        data: expect.objectContaining({
          kind: "source",
          source_name: "finlab",
          allowed_datasets: [
            "tw_equity_bar_1m",
            "tw_equity_eod",
            "tw_equity_tick",
            "tw_etf_bar_1m",
            "tw_etf_eod",
            "tw_etf_tick",
            "tw_market_panel_early",
            "tw_market_panel_late",
          ],
        }),
      })
    )
  })

  it("rotates with one-time display and confirms immediate revocation", async () => {
    mocks.rotateCredential.mockResolvedValue({
      api_key: "findb_srv_rotated_once",
      data: credential,
    })
    mocks.revokeCredential.mockResolvedValue({
      ...credential,
      status: "revoked",
    })
    vi.spyOn(window, "confirm").mockReturnValue(true)
    render(<CredentialsPage role="owner" />)

    await screen.findByText("lookup")
    fireEvent.click(screen.getByLabelText("輪替 lookup"))
    expect(
      await screen.findByText("findb_srv_rotated_once")
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "關閉" }))
    fireEvent.click(screen.getByLabelText("撤銷 lookup"))

    await waitFor(() =>
      expect(mocks.revokeCredential).toHaveBeenCalledWith({
        data: { kind: "serve", id: credential.id },
      })
    )
    expect(window.confirm).toHaveBeenCalledWith(
      expect.stringContaining("下一個請求即失效")
    )
  })

  it("creates a user and displays the temporary password once", async () => {
    mocks.createUser.mockResolvedValue({
      data: { ...user, username: "viewer", role: "viewer" },
      temporary_password: "temporary-once",
    })
    render(<UsersPage />)

    await screen.findByText("Primary Owner")
    fireEvent.change(screen.getByLabelText("Username"), {
      target: { value: "viewer" },
    })
    fireEvent.change(screen.getByLabelText("顯示名稱"), {
      target: { value: "Read Only" },
    })
    fireEvent.click(screen.getByRole("button", { name: "建立" }))

    expect(await screen.findByText("temporary-once")).toBeInTheDocument()
    await waitFor(() =>
      expect(mocks.createUser).toHaveBeenCalledWith({
        data: expect.objectContaining({
          username: "viewer",
          display_name: "Read Only",
          role: "viewer",
          must_change_password: true,
        }),
      })
    )
  })

  it("uses non-login autocomplete tokens and omits an empty password", async () => {
    mocks.createUser.mockResolvedValue({
      data: { ...user, username: "viewer", role: "viewer" },
      temporary_password: "generated-once",
    })
    render(<UsersPage />)

    await screen.findByText("Primary Owner")
    const usernameInput = screen.getByLabelText("Username")
    const passwordInput = screen.getByLabelText("指定密碼（留空自動產生）")
    expect(usernameInput).toHaveAttribute("autocomplete", "off")
    expect(passwordInput).toHaveAttribute("autocomplete", "new-password")
    expect(usernameInput.closest("form")).toHaveAttribute("autocomplete", "off")

    fireEvent.change(usernameInput, { target: { value: "viewer" } })
    fireEvent.change(screen.getByLabelText("顯示名稱"), {
      target: { value: "Read Only" },
    })
    fireEvent.click(screen.getByRole("button", { name: "建立" }))

    await waitFor(() =>
      expect(mocks.createUser).toHaveBeenCalledWith({
        data: expect.objectContaining({
          username: "viewer",
          display_name: "Read Only",
          role: "viewer",
          must_change_password: true,
        }),
      })
    )
    const request = mocks.createUser.mock.calls.at(-1)?.[0] as {
      data?: { password?: string }
    }
    expect(request.data).not.toHaveProperty("password")
  })

  it("confirms password reset and shows the returned temporary password", async () => {
    mocks.resetUserPassword.mockResolvedValue({
      data: { ...user, must_change_password: true },
      temporary_password: "reset-once",
    })
    vi.spyOn(window, "confirm").mockReturnValue(true)
    render(<UsersPage />)

    await screen.findByText("Primary Owner")
    fireEvent.click(screen.getByLabelText("重設 owner 的密碼"))

    expect(await screen.findByText("reset-once")).toBeInTheDocument()
    expect(mocks.resetUserPassword).toHaveBeenCalledWith({
      data: { userId: user.user_id },
    })
  })

  it("shows mutation failures near the action as a toast", async () => {
    mocks.updateUser.mockRejectedValue(new Error("角色不可變更。"))
    render(
      <>
        <UsersPage />
        <Toaster />
      </>
    )

    await screen.findByText("Primary Owner")
    chooseSelectOption(screen.getByLabelText("owner 的角色"), "Viewer")

    expect(await screen.findByRole("alert")).toHaveTextContent("角色更新失敗")
    expect(screen.getByRole("alert")).toHaveTextContent("角色不可變更。")
    expect(screen.queryByText("操作失敗")).not.toBeInTheDocument()
  })
})

it("governance mutation expiry hides credentials and removes protected caches immediately", async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const navigate = vi.fn()
  mocks.rotateCredential.mockRejectedValue(new DashboardAuthenticationError())
  rtlRender(
    <QueryClientProvider client={client}>
      <OperationsRefreshProvider onAuthenticationFailure={navigate}>
        <CredentialsPage role="owner" />
      </OperationsRefreshProvider>
    </QueryClientProvider>
  )
  await screen.findByText("lookup")
  client.setQueryData(["calendar", "cached"], "private")
  fireEvent.click(screen.getByLabelText("輪替 lookup"))
  await screen.findByText("登入已失效，正在返回登入頁…")
  expect(screen.queryByText("lookup")).toBeNull()
  expect(client.getQueryCache().findAll()).toHaveLength(0)
  expect(navigate).toHaveBeenCalledTimes(1)
})
