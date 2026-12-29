import { createFileRoute } from "@tanstack/react-router"
import { ProviderWorkPanel } from "../../features/operations/ProviderWorkPanel"

export const Route = createFileRoute(
  "/_authenticated/operations/provider-work"
)({
  component: () => <ProviderWorkPanel />,
})
