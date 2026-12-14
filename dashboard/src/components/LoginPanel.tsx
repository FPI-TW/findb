import { ArrowRight, Clock3, LoaderCircle, LockKeyhole } from "lucide-react"
import type { ReactNode } from "react"

import { DASHBOARD_BASE_PATH } from "../lib/paths"
import { Button } from "./ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "./ui/card"
import { Skeleton } from "./ui/skeleton"

type LoginPanelProps =
  { mode: "redirecting" } | { mode: "login" | "expired"; children: ReactNode }

export function LoginPanel(props: LoginPanelProps) {
  const StatusIcon = props.mode === "redirecting" ? LoaderCircle : Clock3
  return (
    <main className="grid w-full grow grid-cols-1 place-items-center px-4 py-6 sm:py-10">
      <Card className="w-full max-w-md gap-6 p-5 sm:p-8">
        <CardHeader className="gap-5 px-0">
          <div className="flex items-center gap-3">
            <span className="grid size-12 shrink-0 place-items-center rounded-xl bg-accent-soft text-accent">
              <LockKeyhole aria-hidden="true" />
            </span>
            <div>
              <p className="font-mono text-xs tracking-widest text-accent uppercase">
                FinDB Operations
              </p>
              <CardTitle
                asChild
                className="mt-1 text-2xl font-bold leading-tight"
              >
                <h1>管理者登入</h1>
              </CardTitle>
            </div>
          </div>
          {props.mode === "login" ? (
            <p className="text-sm leading-6 text-muted">
              請使用 FinDB 管理者帳號登入。
            </p>
          ) : (
            <div
              role="status"
              className="flex items-start gap-2 rounded-lg bg-warning-soft px-3 py-2.5 text-sm leading-5 text-warning"
            >
              <StatusIcon
                aria-hidden="true"
                className={
                  props.mode === "redirecting"
                    ? "mt-0.5 size-4 shrink-0 motion-safe:animate-spin"
                    : "mt-0.5 size-4 shrink-0"
                }
              />
              <p>
                {props.mode === "redirecting"
                  ? "登入已失效，正在返回登入頁…"
                  : "登入已失效，請重新登入。"}
              </p>
            </div>
          )}
        </CardHeader>
        <CardContent className="px-0">
          {props.mode === "redirecting" ? (
            <div className="grid gap-5">
              {[0, 1].map(index => (
                <div key={index} aria-hidden="true" className="grid gap-2">
                  <Skeleton className="h-3.5 w-10" />
                  <Skeleton className="h-11 rounded-lg bg-surface-soft" />
                </div>
              ))}
              <Button asChild className="h-11">
                <a href={`${DASHBOARD_BASE_PATH}/login?reason=expired`}>
                  前往登入頁
                  <ArrowRight aria-hidden="true" />
                </a>
              </Button>
            </div>
          ) : (
            props.children
          )}
        </CardContent>
      </Card>
    </main>
  )
}
