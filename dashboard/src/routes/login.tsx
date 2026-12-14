import { createFileRoute, redirect } from "@tanstack/react-router"
import { useServerFn } from "@tanstack/react-start"
import { ArrowRight, LoaderCircle, TriangleAlert } from "lucide-react"
import { type FormEvent, useState } from "react"
import { z } from "zod"

import { LoginPanel } from "../components/LoginPanel"
import { Alert, AlertDescription, AlertTitle } from "../components/ui/alert"
import { Button } from "../components/ui/button"
import { Input } from "../components/ui/input"
import { Label } from "../components/ui/label"
import { getSession, login } from "../lib/auth.functions"

export const Route = createFileRoute("/login")({
  validateSearch: z.object({
    reason: z.literal("expired").optional().catch(undefined),
  }),
  beforeLoad: async () => {
    const session = await getSession()
    if (session.authenticated) throw redirect({ to: "/operations" })
  },
  component: LoginPage,
})

function LoginPage() {
  const expired = Route.useSearch().reason === "expired"
  const loginFn = useServerFn(login)
  const navigate = Route.useNavigate()
  const [username, setUsername] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [pending, setPending] = useState(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    setPending(true)
    setError("")
    try {
      await loginFn({ data: { username, password } })
      await navigate({ to: "/operations", replace: expired })
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "登入失敗。")
    } finally {
      setPending(false)
    }
  }

  return (
    <LoginPanel mode={expired ? "expired" : "login"}>
      <form className="grid grid-cols-1 gap-5" onSubmit={submit}>
        <div className="grid grid-cols-1 gap-2">
          <Label htmlFor="username">帳號</Label>
          <Input
            className="h-11"
            id="username"
            autoComplete="username"
            value={username}
            onChange={event => setUsername(event.target.value)}
            required
          />
        </div>
        <div className="grid grid-cols-1 gap-2">
          <Label htmlFor="password">密碼</Label>
          <Input
            className="h-11"
            id="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={event => setPassword(event.target.value)}
            required
          />
        </div>
        {error && (
          <Alert variant="destructive">
            <TriangleAlert size={17} />
            <AlertTitle>登入失敗</AlertTitle>
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        <Button className="h-11" type="submit" disabled={pending}>
          {pending ? (
            <>
              <LoaderCircle
                aria-hidden="true"
                className="motion-safe:animate-spin"
              />
              驗證中…
            </>
          ) : (
            <>
              {expired ? "重新登入" : "登入"}
              <ArrowRight aria-hidden="true" />
            </>
          )}
        </Button>
      </form>
    </LoginPanel>
  )
}
