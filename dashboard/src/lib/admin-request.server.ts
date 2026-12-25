/** Admin API transport for Dashboard server functions: session, role and error handling. */
import { assertDashboardAuthentication } from "./auth-errors"
import type { AdminRole } from "./admin-governance-api"
import {
  getDashboardConfig,
  markPrivateResponse,
  requireDashboardSession,
  withDashboardAuthentication,
} from "./auth.server"

export async function adminRequest(
  path: string,
  init: RequestInit,
  allowedRoles: AdminRole[] = ["owner", "operator", "viewer"],
  conflictMessage?: string
) {
  const session = await requireDashboardSession()
  if (!allowedRoles.includes(session.user.role))
    throw new Error("沒有執行此操作的權限。")
  const baseUrl = new URL(getDashboardConfig().apiBaseUrl)
  if (!["http:", "https:"].includes(baseUrl.protocol))
    throw new Error("FinDB API base URL must use HTTP or HTTPS")
  let response: Response
  try {
    response = await fetch(new URL(path, baseUrl), {
      ...init,
      headers: {
        Accept: "application/json",
        Authorization: `Bearer ${session.token}`,
        ...init.headers,
      },
      cache: "no-store",
    })
  } catch {
    throw new Error("無法連線至 FinDB API。")
  }
  if (!response.ok) {
    await withDashboardAuthentication(() =>
      assertDashboardAuthentication(response)
    )
    if (response.status === 403) throw new Error("沒有執行此操作的權限。")
    if (response.status === 409 && conflictMessage)
      throw new Error(conflictMessage)
    const payload = (await response.json().catch(() => null)) as {
      detail?: string
      message?: string
    } | null
    throw new Error(
      payload?.detail ||
        payload?.message ||
        `FinDB API request failed (${response.status})`
    )
  }
  markPrivateResponse()
  return response.json()
}
