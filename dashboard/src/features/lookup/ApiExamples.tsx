import { useState } from "react"
import { Clipboard, Terminal, ChevronDown } from "lucide-react"

import { Button } from "../../components/ui/button"
import type { ApiExample } from "./examples"
import { resolvePublicApiUrl } from "./api-url"

/** The example's full URL on the host serving this page. */
export function exampleUrl(path: string) {
  return new URL(resolvePublicApiUrl(path), window.location.origin).toString()
}

export function exampleCurl(path: string) {
  return `curl -H "X-API-Key: $FINDB_API_KEY" "${exampleUrl(path)}"`
}

export function ApiExamples({
  examples,
  onCopied,
}: {
  examples: ApiExample[]
  onCopied: (message: string) => void
}) {
  const [expanded, setExpanded] = useState<string[]>([])
  async function copy(value: string, label: string) {
    try {
      await navigator.clipboard.writeText(value)
      onCopied(`${label}已複製`)
    } catch {
      onCopied("無法存取剪貼簿")
    }
  }

  return (
    <section aria-labelledby="lookup-examples-heading">
      <h3
        id="lookup-examples-heading"
        className="mb-1 flex items-center gap-2 text-sm font-semibold"
      >
        <Terminal size={16} aria-hidden />
        API 請求範例
      </h3>
      <p className="mb-3 text-xs text-muted">
        日期已代入此商品已儲存的範圍。API key 以 <code>X-API-Key</code> header
        帶入；參數說明見{" "}
        <a
          className="text-accent underline"
          href={resolvePublicApiUrl("/docs")}
        >
          /docs
        </a>
        。
      </p>
      <ul className="space-y-2">
        {examples.map(example => (
          <li
            key={example.operationId}
            className="rounded-lg bg-surface-soft px-3 py-2"
          >
            <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
              <button
                type="button"
                aria-expanded={expanded.includes(example.operationId)}
                className="flex cursor-pointer items-center gap-1 text-sm font-semibold"
                onClick={() =>
                  setExpanded(prev =>
                    prev.includes(example.operationId)
                      ? prev.filter(id => id !== example.operationId)
                      : [...prev, example.operationId]
                  )
                }
              >
                <ChevronDown
                  size={15}
                  className={
                    expanded.includes(example.operationId) ? "rotate-180" : ""
                  }
                />
                {example.title}{" "}
                <code className="text-xs text-muted">
                  {example.operationId}
                </code>
              </button>
              <div className="flex gap-1">
                <Button
                  type="button"
                  size="xs"
                  variant="ghost"
                  aria-label={`複製 ${example.title} 網址`}
                  onClick={() => void copy(exampleUrl(example.path), "網址")}
                >
                  <Clipboard aria-hidden />
                  網址
                </Button>
                <Button
                  type="button"
                  size="xs"
                  variant="ghost"
                  aria-label={`複製 ${example.title} curl`}
                  onClick={() => void copy(exampleCurl(example.path), "curl")}
                >
                  <Clipboard aria-hidden />
                  curl
                </Button>
              </div>
            </div>
            <div hidden={!expanded.includes(example.operationId)}>
              <code className="mt-1 block font-mono text-xs break-all">
                GET {example.path}
              </code>
              {example.note && (
                <p className="mt-1 text-xs text-muted">{example.note}</p>
              )}
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}
