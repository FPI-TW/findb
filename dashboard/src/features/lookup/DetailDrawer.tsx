import { Clipboard, X } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import { Button } from "../../components/ui/button"
import { assetClassLabel } from "../../lib/vocabulary"
import { ApiExamples } from "./ApiExamples"
import { apiExamples } from "./examples"
import { FuturesContracts } from "./FuturesContracts"
import type { DateCoverage, Instrument } from "./types"
import { apiSymbol, monthRange } from "./utils"

function focusableElements(container: HTMLElement): HTMLElement[] {
  return Array.from(
    container.querySelectorAll<HTMLElement>(
      "button, [href], input, select, textarea, [tabindex]"
    )
  ).filter(element => {
    if (
      element.tabIndex < 0 ||
      element.matches(":disabled") ||
      (element instanceof HTMLInputElement && element.type === "hidden") ||
      element.closest('[hidden], [aria-hidden="true"]')
    ) {
      return false
    }
    for (
      let current: HTMLElement | null = element;
      current && current !== container.parentElement;
      current = current.parentElement
    ) {
      const style = window.getComputedStyle(current)
      if (style.display === "none" || style.visibility === "hidden")
        return false
    }
    return true
  })
}

/** One kind of data the instrument has, with the endpoint that serves it. */
function coverageRows(item: Instrument) {
  const { coverage } = item
  const rows: Array<{
    label: string
    endpoint: string
    range: DateCoverage | null | undefined
    note?: string
  }> = [
    { label: "日 K", endpoint: "/eod", range: coverage.eod },
    {
      label: "期貨合約行情",
      endpoint: "/futures/eod",
      range: coverage.futures,
    },
    {
      label: "盤中 K 線",
      endpoint: "/intraday/bars",
      range: coverage.intraday_bars,
    },
    {
      label: "逐筆成交",
      endpoint: "/intraday/ticks",
      range: coverage.intraday_ticks,
    },
    {
      label: "交易所官方行情",
      endpoint: "/exchange-quotes",
      range: coverage.exchange_quotes,
    },
    {
      label: "三大法人買賣超",
      endpoint: "/institutional-flows",
      range: coverage.institutional_flows,
    },
  ]
  const intraday = coverage.intraday_bars ?? coverage.intraday_ticks
  if (intraday) {
    rows.push({
      label: "盤中 Parquet 下載",
      endpoint: "/intraday/downloads",
      range: intraday,
      note: `month：${monthRange(intraday)}`,
    })
  }
  return rows.filter(row => row.range)
}

export function DetailDrawer({
  item,
  onClose,
  onCopied,
}: {
  item: Instrument | null
  onClose: () => void
  onCopied: (message: string) => void
}) {
  const drawerRef = useRef<HTMLElement>(null)
  const priorFocusRef = useRef<HTMLElement | null>(null)
  const id = item?.instrument_id ?? ""
  const isFuture = item?.asset_class === "future"
  const [contractCode, setContractCode] = useState("")

  useEffect(() => {
    if (!item) return
    priorFocusRef.current =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null
    window.requestAnimationFrame(() => drawerRef.current?.focus())
    return () => priorFocusRef.current?.focus()
  }, [item])

  if (!item) return null

  async function copy(value: string, label: string) {
    try {
      await navigator.clipboard.writeText(value)
      onCopied(`${label}已複製`)
    } catch {
      onCopied("無法存取剪貼簿")
    }
  }

  function handleKeyDown(event: React.KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape") {
      event.preventDefault()
      onClose()
      return
    }
    if (event.key !== "Tab") return
    const drawer = drawerRef.current
    if (!drawer) return
    const focusable = focusableElements(drawer)
    if (!focusable.length) {
      event.preventDefault()
      drawer.focus()
      return
    }
    const first = focusable[0]
    const last = focusable[focusable.length - 1]
    const activeIndex = focusable.indexOf(document.activeElement as HTMLElement)
    if (document.activeElement === drawer || activeIndex === -1) {
      event.preventDefault()
      ;(event.shiftKey ? last : first)?.focus()
    } else if (event.shiftKey && document.activeElement === first) {
      event.preventDefault()
      last?.focus()
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault()
      first?.focus()
    }
  }

  const meta = [
    ["市場", item.market],
    ["資產類別", assetClassLabel(item.asset_class)],
    ["幣別", item.currency],
    ["時區", item.timezone],
    ["狀態", item.status],
    ["API 代號（MARKET:SYMBOL）", apiSymbol(item)],
    ["Instrument ID", item.instrument_id],
  ]

  return (
    <>
      <button
        type="button"
        className="fixed inset-0 z-40 cursor-default bg-black/35 backdrop-blur-xs"
        aria-label="關閉詳情"
        tabIndex={-1}
        onClick={onClose}
      />
      <aside
        ref={drawerRef}
        className="fixed inset-y-0 right-0 z-50 flex w-full max-w-xl flex-col overflow-hidden border-l border-line bg-surface shadow-2xl outline-none"
        role="dialog"
        aria-modal="true"
        aria-labelledby="lookup-detail-title"
        tabIndex={-1}
        onKeyDown={handleKeyDown}
      >
        <header className="flex items-start justify-between gap-4 border-b border-line p-5">
          <div className="min-w-0">
            <p className="font-mono text-xs tracking-widest text-accent uppercase">
              Instrument
            </p>
            <h2
              id="lookup-detail-title"
              className="mt-1 truncate text-xl font-semibold"
            >
              {item.symbol}
            </h2>
            <p className="mt-1 text-sm text-muted">{item.name ?? ""}</p>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label="關閉詳情"
            onClick={onClose}
          >
            <X />
          </Button>
        </header>
        <div className="flex-1 space-y-6 overflow-y-auto p-5">
          <section aria-labelledby="lookup-meta-heading">
            <h3 id="lookup-meta-heading" className="mb-3 text-sm font-semibold">
              基本資訊
            </h3>
            <dl className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {meta.map(([label, value]) => (
                <div
                  key={label ?? "meta"}
                  className="rounded-lg bg-surface-soft px-3 py-2"
                >
                  <dt className="text-xs text-muted">{label}</dt>
                  <dd className="mt-1 break-all font-mono text-sm">
                    {value ?? "—"}
                  </dd>
                </div>
              ))}
            </dl>
            <div className="mt-3 flex flex-wrap gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void copy(apiSymbol(item), "MARKET:SYMBOL")}
              >
                <Clipboard />
                複製 MARKET:SYMBOL
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void copy(item.symbol, "Symbol")}
              >
                <Clipboard />
                複製 Symbol
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => void copy(id, "ID")}
              >
                <Clipboard />
                複製 ID
              </Button>
            </div>
          </section>

          <section aria-labelledby="lookup-coverage-heading">
            <h3
              id="lookup-coverage-heading"
              className="mb-1 text-sm font-semibold"
            >
              API 資料範圍
            </h3>
            <p className="mb-3 text-xs text-muted">
              各端點已儲存的第一天與最新一天（交易所當地日期），可作為
              start_date／end_date 的範圍。
            </p>
            {coverageRows(item).length ? (
              <dl className="grid grid-cols-1 gap-2">
                {coverageRows(item).map(row => (
                  <div
                    key={row.endpoint}
                    className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 rounded-lg bg-surface-soft px-3 py-2"
                  >
                    <dt className="text-sm">
                      {row.label}{" "}
                      <code className="text-xs text-muted">{row.endpoint}</code>
                    </dt>
                    <dd className="font-mono text-sm">
                      {row.note ??
                        `${row.range?.first_date} ～ ${row.range?.latest_date}`}
                    </dd>
                  </div>
                ))}
              </dl>
            ) : (
              <p className="text-sm text-muted">此商品目前沒有已儲存的資料。</p>
            )}
          </section>

          {isFuture && item.coverage.futures && (
            <FuturesContracts
              key={id}
              productCode={item.symbol}
              latestDate={item.coverage.futures.latest_date}
              selected={contractCode}
              onSelect={setContractCode}
            />
          )}

          <ApiExamples
            examples={apiExamples(item, contractCode)}
            onCopied={onCopied}
          />
        </div>
      </aside>
    </>
  )
}
