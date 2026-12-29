import { createFileRoute } from "@tanstack/react-router"
import { z } from "zod"
import { SchedulerPage } from "../../features/operations/operations.overview"

export const Route = createFileRoute("/_authenticated/operations/schedulers")({
  validateSearch: z.object({ scheduler: z.string().max(200).optional() }),
  component: SchedulersRoute,
})

function SchedulersRoute() {
  const { role } = Route.useRouteContext()
  const { scheduler } = Route.useSearch()
  return <SchedulerPage role={role} scheduler={scheduler} />
}
