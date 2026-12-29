import { useEffect, useState } from "react"
import type { AdminRole } from "../../lib/admin-governance-api"
import { DeliveryAlertsPanel } from "./DeliveryAlertsPanel"
import {
  HistoricalBackfillsPanel,
  type BackfillSeed,
} from "./HistoricalBackfillsPanel"
import { UniverseCandidatesPanel } from "./UniverseCandidatesPanel"
import { UniverseFeedsPanel } from "./UniverseFeedsPanel"
import { PageIntro } from "./operations.shared"
import {
  deliveriesSearchSchema,
  type DeliveriesPageSearch,
} from "./operations.search"

export type DeliveriesSearchUpdate =
  | DeliveriesPageSearch
  | ((previous: DeliveriesPageSearch) => DeliveriesPageSearch)
const titles = {
  alerts: "缺漏告警",
  candidates: "Universe 名單",
  backfills: "歷史回補",
} as const

export function DeliveriesPage({
  search: providedSearch,
  updateSearch: providedUpdate,
  role = "viewer",
}: {
  search?: DeliveriesPageSearch
  updateSearch?: (next: DeliveriesSearchUpdate) => void
  role?: AdminRole
} = {}) {
  const [localSearch, setLocalSearch] = useState(() =>
    deliveriesSearchSchema.parse({})
  )
  const search = providedSearch ?? localSearch
  const updateSearch = providedUpdate ?? setLocalSearch
  const selected =
    search.tab === "plans" || (role === "viewer" && search.tab === "backfills")
      ? "alerts"
      : search.tab
  const [seed, setSeed] = useState<BackfillSeed>()
  // A draft carried in the URL from the completeness matrix fills the form once.
  useEffect(() => {
    if (!search.seed || role === "viewer") return
    const [source = "", dataset_key = "", expected_data_date = ""] =
      search.seed.split("|")
    setSeed({ source, dataset_key, expected_data_date })
    updateSearch({ ...search, tab: "backfills", seed: "" })
  }, [search, updateSearch, role])
  return (
    <>
      <PageIntro title={titles[selected]} />
      {/* Keep unfinished edits local while moving between delivery views. */}
      <div hidden={selected !== "alerts"}>
        <DeliveryAlertsPanel
          search={search}
          updateSearch={updateSearch}
          role={role}
          active={selected === "alerts"}
          onBackfill={row => {
            setSeed({ ...row })
            updateSearch({ ...search, tab: "backfills" })
          }}
        />
      </div>
      <div hidden={selected !== "candidates"}>
        <UniverseFeedsPanel role={role} active={selected === "candidates"} />
        <UniverseCandidatesPanel
          search={search}
          updateSearch={updateSearch}
          active={selected === "candidates"}
        />
      </div>
      {role !== "viewer" && (
        <div hidden={selected !== "backfills"}>
          <HistoricalBackfillsPanel
            search={search}
            updateSearch={updateSearch}
            role={role}
            seed={seed}
            active={selected === "backfills"}
          />
        </div>
      )}
    </>
  )
}
