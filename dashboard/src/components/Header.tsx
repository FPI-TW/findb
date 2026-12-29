import { Link } from "@tanstack/react-router"
import { Activity, Gauge, Search } from "lucide-react"

import { DEFAULT_SEARCH } from "../features/lookup/config"
import ThemeToggle from "./ThemeToggle"

export default function Header({ environment }: { environment: string }) {
  return (
    <header className="sticky top-0 z-40 border-b border-line bg-surface">
      <div className="mx-auto flex min-h-14 w-full max-w-screen-2xl flex-wrap items-center justify-between gap-2 px-3 py-1 sm:gap-x-5 sm:px-5">
        <div className="flex items-center gap-2 sm:gap-3">
          <Link
            to="/"
            activeOptions={{ exact: true }}
            className="flex items-center gap-2.5 rounded-lg font-extrabold text-ink no-underline outline-none focus-visible:ring-3 focus-visible:ring-accent/20"
          >
            <span className="inline-flex size-9 items-center justify-center rounded-xl bg-accent-soft text-accent max-sm:hidden">
              <Activity size={18} aria-hidden="true" />
            </span>
            <span>FinDB</span>
            <small className="hidden text-xs tracking-widest text-muted uppercase md:inline">
              Data platform
            </small>
          </Link>
          <span
            aria-label={`當前環境：${environment}`}
            className="inline-flex min-h-8 items-center rounded-md border border-line bg-surface-soft px-2 font-mono text-xs font-semibold text-ink"
          >
            {environment}
          </span>
        </div>
        <div className="flex items-center gap-1 sm:gap-2">
          <nav className="flex items-center" aria-label="主要導覽">
            <Link
              to="/lookup"
              search={DEFAULT_SEARCH}
              activeOptions={{ includeSearch: false }}
              aria-label="Instrument Lookup"
              activeProps={{ className: "bg-accent-soft text-accent" }}
              className="inline-flex min-h-11 min-w-11 justify-center items-center gap-1.5 rounded-lg px-2.5 text-sm font-semibold text-muted transition-colors hover:bg-surface-soft hover:text-ink focus-visible:ring-3 focus-visible:ring-accent/20 focus-visible:outline-none"
            >
              <Search className="size-4" aria-hidden="true" />
              <span className="hidden sm:inline">Lookup</span>
            </Link>
            <Link
              to="/operations"
              aria-label="Operations 營運台"
              activeProps={{ className: "bg-accent-soft text-accent" }}
              className="inline-flex min-h-11 min-w-11 justify-center items-center gap-1.5 rounded-lg px-2.5 text-sm font-semibold text-muted transition-colors hover:bg-surface-soft hover:text-ink focus-visible:ring-3 focus-visible:ring-accent/20 focus-visible:outline-none"
            >
              <Gauge className="size-4" aria-hidden="true" />
              <span className="hidden sm:inline">Operations</span>
            </Link>
          </nav>
          <ThemeToggle />
          <div
            id="operations-tools"
            className="flex items-center gap-1 empty:hidden"
          />
        </div>
      </div>
    </header>
  )
}
