import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { DatasetLabel } from "./DatasetLabel"
import { toast } from "./ui/toast"

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it("keeps unknown keys readable without repeating them", () => {
  const { container } = render(<DatasetLabel datasetKey="new_dataset" />)
  expect(container.textContent).toBe("new_dataset")
  expect(screen.queryByRole("button")).not.toBeInTheDocument()
})

it("copies only the stable key from the detail view", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal("navigator", { clipboard: { writeText } })
  const success = vi.spyOn(toast, "success").mockReturnValue(1)
  render(<DatasetLabel datasetKey="us_equity_fmp_eod" copyable />)
  expect(screen.getByText("美股日K（FMP）")).toBeInTheDocument()
  fireEvent.click(
    screen.getByRole("button", { name: "複製資料集代碼 us_equity_fmp_eod" })
  )
  expect(writeText).toHaveBeenCalledWith("us_equity_fmp_eod")
  await waitFor(() => expect(success).toHaveBeenCalled())
})

it("keeps the key available for manual copying if clipboard access fails", async () => {
  vi.stubGlobal("navigator", {
    clipboard: { writeText: vi.fn().mockRejectedValue(new Error()) },
  })
  const error = vi.spyOn(toast, "error").mockReturnValue(1)
  render(<DatasetLabel datasetKey="us_equity_eod" copyable />)
  fireEvent.click(screen.getByRole("button"))
  await waitFor(() =>
    expect(error).toHaveBeenCalledWith(expect.stringContaining("手動複製"))
  )
  expect(screen.getByText("us_equity_eod")).toBeInTheDocument()
})
