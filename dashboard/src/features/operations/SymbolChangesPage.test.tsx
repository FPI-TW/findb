import "@testing-library/jest-dom/vitest"

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { toast, Toaster } from "../../components/ui/toast"
import type { AdminRole } from "../../lib/admin-governance-api"

const mocks = vi.hoisted(() => ({
  loadSymbolChanges: vi.fn(),
  loadSymbolChangeCandidates: vi.fn(),
  confirmSymbolChangeCandidate: vi.fn(),
  dismissSymbolChangeCandidate: vi.fn(),
}))

vi.mock("@tanstack/react-start", async importOriginal => ({
  ...(await importOriginal<typeof import("@tanstack/react-start")>()),
  useServerFn: (serverFn: unknown) => serverFn,
}))
vi.mock("../../lib/symbol-change.functions", () => mocks)

import { SymbolChangesPage } from "./operations.symbol-changes"

const candidate = {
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
  previous_release_id: "019565d2-f838-7c91-85c1-72d4d7bbbe91",
  release_id: "019565d2-f838-7c91-85c1-72d4d7bbbe92",
  detected_at: "2026-12-01T11:30:00Z",
  status: "open" as const,
  decided_by: null,
  decided_at: null,
  decision_note: null,
  change_id: null,
  old_instrument_id: "019565d2-f838-7c91-85c1-72d4d7bbbe93",
  new_instrument_id: "019565d2-f838-7c91-85c1-72d4d7bbbe94",
  recorded_change_id: null,
  suggested_evidence:
    "fmp us_equity_fmp_eod universe 2026-12-01: TCBI left and TXCP joined XNAS",
}
const change = {
  change_id: "019565d2-f838-7c91-85c1-72d4d7bbbe95",
  market: "US",
  asset_class: "equity",
  old_symbol: "UUU",
  old_instrument_id: "019565d2-f838-7c91-85c1-72d4d7bbbe96",
  new_symbol: "DCM",
  new_instrument_id: "019565d2-f838-7c91-85c1-72d4d7bbbe97",
  effective_date: "2026-10-20",
  evidence: "https://www.sec.gov/example",
  created_by: "owner",
  created_at: "2026-11-21T02:00:00Z",
  retired_by: null,
  retired_at: null,
  retired_reason: null,
}

function renderPage(role: AdminRole = "owner") {
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <SymbolChangesPage role={role} />
      <Toaster />
    </QueryClientProvider>
  )
}

beforeEach(() => {
  mocks.loadSymbolChangeCandidates.mockResolvedValue({ data: [candidate] })
  mocks.loadSymbolChanges.mockResolvedValue({ data: [change] })
  mocks.confirmSymbolChangeCandidate.mockResolvedValue({
    candidate: { ...candidate, status: "confirmed" },
    change,
  })
  mocks.dismissSymbolChangeCandidate.mockResolvedValue({
    ...candidate,
    status: "dismissed",
  })
})

afterEach(() => {
  toast.dismiss()
  cleanup()
  vi.resetAllMocks()
})

describe("symbol changes", () => {
  it("lists open candidates with both names and the recorded changes", async () => {
    renderPage()

    expect(await screen.findByText("TCBI")).toBeInTheDocument()
    const candidates = screen.getByRole("table", { name: "改代號候選" })
    expect(within(candidates).getByText("TXCP")).toBeInTheDocument()
    expect(
      within(candidates).getAllByText(
        "Texas Capital Bancshares, Inc. - Common Stock"
      )
    ).toHaveLength(2)
    expect(mocks.loadSymbolChangeCandidates).toHaveBeenCalledWith({
      data: { status: "open" },
    })
    expect(await screen.findByText("UUU → DCM")).toBeInTheDocument()
    const records = screen.getByRole("table", { name: "改代號紀錄" })
    expect(within(records).getByText("有效")).toBeInTheDocument()
  })

  it("confirms with the suggested evidence the owner completes", async () => {
    renderPage()

    fireEvent.click(
      await screen.findByRole("button", { name: "確認 TCBI 改為 TXCP" })
    )
    const dialog = await screen.findByRole("alertdialog")
    expect(dialog).toHaveTextContent("自 2026-12-01 起改為 TXCP")
    const evidence = within(dialog).getByLabelText("依據")
    expect(evidence).toHaveValue(candidate.suggested_evidence)
    const submit = within(dialog).getByRole("button", { name: "確認並登記" })
    fireEvent.change(evidence, { target: { value: "   " } })
    expect(submit).toBeDisabled()
    fireEvent.change(evidence, {
      target: { value: "https://ir.example.com/ticker-change" },
    })
    mocks.loadSymbolChangeCandidates.mockResolvedValue({ data: [] })
    fireEvent.click(submit)

    await waitFor(() =>
      expect(mocks.confirmSymbolChangeCandidate).toHaveBeenCalledWith({
        data: {
          candidateId: candidate.candidate_id,
          evidence: "https://ir.example.com/ticker-change",
        },
      })
    )
    // Both the candidates and the records are read again.
    expect(await screen.findByText("沒有待確認的候選。")).toBeInTheDocument()
    expect(mocks.loadSymbolChanges).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole("alertdialog")).toBeNull()
  })

  it("dismisses with a reason", async () => {
    renderPage()

    fireEvent.click(
      await screen.findByRole("button", { name: "駁回 TCBI 改為 TXCP" })
    )
    const dialog = await screen.findByRole("alertdialog")
    const reason = within(dialog).getByLabelText("駁回原因")
    expect(reason).toHaveValue("")
    const submit = within(dialog).getByRole("button", { name: "駁回" })
    expect(submit).toBeDisabled()
    fireEvent.change(reason, { target: { value: "Different funds." } })
    fireEvent.click(submit)

    await waitFor(() =>
      expect(mocks.dismissSymbolChangeCandidate).toHaveBeenCalledWith({
        data: {
          candidateId: candidate.candidate_id,
          reason: "Different funds.",
        },
      })
    )
  })

  it("keeps the dialog open and reports a refused decision", async () => {
    mocks.confirmSymbolChangeCandidate.mockRejectedValue(
      new Error("Symbol change candidate is already decided")
    )
    renderPage()

    fireEvent.click(
      await screen.findByRole("button", { name: "確認 TCBI 改為 TXCP" })
    )
    const dialog = await screen.findByRole("alertdialog")
    fireEvent.click(within(dialog).getByRole("button", { name: "確認並登記" }))

    expect(
      await screen.findByText("Symbol change candidate is already decided")
    ).toBeInTheDocument()
    expect(screen.getByRole("alertdialog")).toBeInTheDocument()
  })

  it("waits for the new symbol's first row before it can be confirmed", async () => {
    mocks.loadSymbolChangeCandidates.mockResolvedValue({
      data: [{ ...candidate, new_instrument_id: null }],
    })
    renderPage()

    expect(
      await screen.findByRole("button", { name: "確認 TCBI 改為 TXCP" })
    ).toBeDisabled()
    expect(screen.getByText("新代號尚無資料")).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: "駁回 TCBI 改為 TXCP" })
    ).not.toBeDisabled()
  })

  it.each(["viewer", "operator"] as const)(
    "is read-only for a %s",
    async role => {
      renderPage(role)

      expect(await screen.findByText("待 Owner 確認")).toBeInTheDocument()
      expect(screen.queryByRole("button", { name: /確認 TCBI/ })).toBeNull()
      expect(screen.queryByRole("button", { name: /駁回 TCBI/ })).toBeNull()
    }
  )

  it("searches records by symbol and can include retired ones", async () => {
    renderPage()
    await screen.findByText("UUU → DCM")

    fireEvent.change(screen.getByLabelText("代號"), {
      target: { value: " dcm " },
    })
    fireEvent.click(screen.getByRole("button", { name: "查詢" }))
    await waitFor(() =>
      expect(mocks.loadSymbolChanges).toHaveBeenLastCalledWith({
        data: { symbol: "DCM", includeRetired: false },
      })
    )
    mocks.loadSymbolChanges.mockResolvedValue({
      data: [
        {
          ...change,
          retired_by: "owner",
          retired_at: "2026-11-22T02:00:00Z",
          retired_reason: "Wrong date.",
        },
      ],
    })
    fireEvent.click(screen.getByLabelText("包含已撤銷"))
    await waitFor(() =>
      expect(mocks.loadSymbolChanges).toHaveBeenLastCalledWith({
        data: { symbol: "DCM", includeRetired: true },
      })
    )
    expect(await screen.findByText("已撤銷")).toBeInTheDocument()
    expect(screen.getByText("Wrong date.")).toBeInTheDocument()
  })

  it("shows how a decided candidate was decided", async () => {
    mocks.loadSymbolChangeCandidates.mockImplementation(
      ({ data }: { data: { status: string } }) =>
        Promise.resolve({
          data:
            data.status === "dismissed"
              ? [
                  {
                    ...candidate,
                    status: "dismissed",
                    decided_by: "owner",
                    decided_at: "2026-12-02T01:00:00Z",
                    decision_note: "Different funds.",
                  },
                ]
              : [],
        })
    )
    renderPage()
    expect(await screen.findByText("沒有待確認的候選。")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("combobox", { name: "候選狀態" }))
    fireEvent.click(await screen.findByRole("option", { name: "已駁回" }))

    expect(await screen.findByText("Different funds.")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /確認 TCBI/ })).toBeNull()
  })
})
