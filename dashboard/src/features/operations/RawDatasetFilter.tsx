import { useHydrated } from "@tanstack/react-router"
import { Check, ChevronDown } from "lucide-react"
import { Popover } from "radix-ui"
import { useId, useRef, useState } from "react"

import { DatasetLabel } from "../../components/DatasetLabel"
import { Button } from "../../components/ui/button"
import { Input } from "../../components/ui/input"
import { Label } from "../../components/ui/label"
import { DATASET_NAMES, datasetLabel } from "../../lib/vocabulary"

const datasets = Object.entries(DATASET_NAMES)

function datasetOptions(term: string, selected: string) {
  if (!term) {
    const keys = datasets.map(([key]) => key)
    // Keep the current value visible even for a historical key outside the catalog.
    return selected
      ? [selected, "", ...keys.filter(key => key !== selected)]
      : ["", ...keys]
  }

  const needle = term.toLowerCase()
  const matches = datasets
    .filter(
      ([key, name]) =>
        key.includes(needle) || name.toLowerCase().includes(needle)
    )
    .map(([key]) => key)

  // A manual key can also be a substring of another key.
  if (
    !matches.length ||
    (!matches.includes(needle) && matches.some(key => key.includes(needle)))
  ) {
    matches.push(term)
  }
  return matches
}

export function RawDatasetFilter({
  value,
  onChange,
}: {
  value: string
  onChange: (key: string) => void
}) {
  const hydrated = useHydrated()
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState("")
  const [active, setActive] = useState(0)
  const listId = useId()
  const list = useRef<HTMLUListElement>(null)
  const options = datasetOptions(query.trim(), value)

  function choose(key: string) {
    onChange(key)
    setOpen(false)
  }

  return (
    <div className="col-span-2 grid min-w-0 gap-1.5">
      <Label htmlFor="dataset-key">資料集</Label>
      <Popover.Root
        open={open}
        onOpenChange={next => {
          setOpen(next)
          setQuery("")
          setActive(0)
        }}
      >
        <Popover.Trigger asChild>
          <Button
            id="dataset-key"
            disabled={!hydrated}
            type="button"
            variant="outline"
            className="min-w-0 justify-between px-3 font-normal"
          >
            <span className="truncate">
              {value ? datasetLabel(value) : "全部資料集"}
            </span>
            <ChevronDown className="text-muted" aria-hidden />
          </Button>
        </Popover.Trigger>
        <Popover.Portal>
          <Popover.Content
            aria-label="選擇資料集"
            align="start"
            sideOffset={4}
            collisionPadding={8}
            className="z-50 flex max-h-(--radix-popover-content-available-height) w-(--radix-popover-trigger-width) min-w-0 flex-col gap-1 rounded-lg border border-line-strong bg-surface p-1 text-sm text-ink shadow-lg"
          >
            <Input
              aria-label="搜尋資料集名稱或代碼"
              placeholder="搜尋名稱或輸入代碼"
              autoComplete="off"
              role="combobox"
              aria-autocomplete="list"
              aria-expanded={open}
              aria-controls={listId}
              aria-activedescendant={`${listId}-${active}`}
              maxLength={100}
              className="shrink-0"
              value={query}
              onChange={event => {
                setQuery(event.target.value)
                setActive(0)
                if (list.current) list.current.scrollTop = 0
              }}
              onKeyDown={event => {
                if (event.nativeEvent.isComposing) return
                if (event.key === "Enter") {
                  event.preventDefault()
                  const key = options[active]
                  if (key !== undefined) choose(key)
                }
                if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                  event.preventDefault()
                  const delta = event.key === "ArrowDown" ? 1 : -1
                  const next =
                    (active + delta + options.length) % options.length
                  setActive(next)
                  list.current?.children[next]?.scrollIntoView({
                    block: "nearest",
                  })
                }
              }}
            />
            <ul
              ref={list}
              role="listbox"
              aria-label="資料集選項"
              id={listId}
              className="m-0 max-h-64 list-none overflow-y-auto overscroll-contain p-0"
            >
              {options.map((key, index) => (
                <li
                  key={key}
                  role="option"
                  id={`${listId}-${index}`}
                  aria-selected={value === key}
                  data-active={active === index}
                  className="flex cursor-pointer items-center justify-between gap-2 rounded-md px-2 py-1.5 data-[active=true]:bg-accent-soft data-[active=true]:text-accent"
                  onMouseMove={() => setActive(index)}
                  onMouseDown={event => event.preventDefault()}
                  onClick={() => choose(key)}
                >
                  {!key ? (
                    "全部資料集"
                  ) : key === value || Object.hasOwn(DATASET_NAMES, key) ? (
                    <DatasetLabel datasetKey={key} />
                  ) : (
                    <span className="wrap-anywhere">
                      使用代碼 <code>{key}</code>
                    </span>
                  )}
                  {value === key && (
                    <Check
                      aria-hidden
                      className="size-4 shrink-0 text-accent"
                    />
                  )}
                </li>
              ))}
            </ul>
          </Popover.Content>
        </Popover.Portal>
      </Popover.Root>
    </div>
  )
}
