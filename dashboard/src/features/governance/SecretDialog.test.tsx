import "@testing-library/jest-dom/vitest"

import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { buildApiKeyJson, SecretDialog } from "./SecretDialog"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe("SecretDialog", () => {
  it("serializes the API key under the exact API_KEY field", () => {
    expect(JSON.parse(buildApiKeyJson("findb_src_one_time"))).toEqual({
      API_KEY: "findb_src_one_time",
    })
  })

  it("downloads an API key JSON file when enabled", () => {
    const createObjectURL = vi.fn(() => "blob:findb-api-key")
    const revokeObjectURL = vi.fn()
    vi.stubGlobal(
      "URL",
      class extends URL {
        static createObjectURL = createObjectURL
        static revokeObjectURL = revokeObjectURL
      }
    )
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        expect(this.download).toBe("findb-api-key.json")
        expect(this.href).toBe("blob:findb-api-key")
      })

    render(
      <SecretDialog
        title="已簽發 fetcher"
        secret="findb_src_one_time"
        downloadApiKeyJson
        onClose={() => undefined}
      />
    )

    fireEvent.click(screen.getByRole("button", { name: "下載 JSON" }))

    expect(createObjectURL).toHaveBeenCalledWith(expect.any(Blob))
    expect(click).toHaveBeenCalledOnce()
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:findb-api-key")
  })

  it("does not offer API key download for other one-time secrets", () => {
    render(
      <SecretDialog
        title="owner 的臨時密碼"
        secret="temporary-password"
        onClose={() => undefined}
      />
    )

    expect(
      screen.queryByRole("button", { name: "下載 JSON" })
    ).not.toBeInTheDocument()
  })
})
