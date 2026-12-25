import type { AdminRole } from "./admin-governance-api"
import { adminRequest } from "./admin-request.server"

type Method = "GET" | "POST" | "PATCH"

const CALENDAR_CONFLICT = "交易日曆已被其他管理者更新，請重新載入後再確認。"

export function calendarRequest(path: string) {
  return adminRequest(path, { method: "GET" }, undefined, CALENDAR_CONFLICT)
}
export function calendarJsonRequest(
  path: string,
  body: unknown,
  roles: AdminRole[],
  method: Method = "POST"
) {
  return adminRequest(
    path,
    {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    roles,
    CALENDAR_CONFLICT
  )
}
export function calendarMultipartRequest(
  path: string,
  body: FormData,
  roles: AdminRole[]
) {
  return adminRequest(path, { method: "POST", body }, roles, CALENDAR_CONFLICT)
}
