import { createFileRoute } from "@tanstack/react-router"

import { SymbolChangesPage } from "../../features/operations/operations.symbol-changes"

export const Route = createFileRoute(
  "/_authenticated/operations/symbol-changes"
)({
  component: SymbolChangesRoute,
})

function SymbolChangesRoute() {
  const { role } = Route.useRouteContext()
  return <SymbolChangesPage role={role} />
}
