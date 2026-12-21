import { Copy } from "lucide-react"

import { datasetLabel } from "../lib/vocabulary"
import { Button } from "./ui/button"
import { toast } from "./ui/toast"

async function copyDatasetKey(key: string) {
  try {
    await navigator.clipboard.writeText(key)
    toast.success("已複製資料集代碼")
  } catch {
    toast.error("無法存取剪貼簿，請手動複製資料集代碼")
  }
}

/** Use the short datasetLabel string alone in selected values and prose. */
export function DatasetLabel({
  datasetKey,
  provider,
  copyable = false,
}: {
  datasetKey: string
  provider?: string
  copyable?: boolean
}) {
  const name = datasetLabel(datasetKey)
  const known = name !== datasetKey
  return (
    <span className="block min-w-0 whitespace-normal wrap-anywhere">
      {provider && <span>{provider} / </span>}
      {known && (
        <>
          <span className="font-medium">{name}</span>{" "}
        </>
      )}
      <span
        className={
          known
            ? "flex items-center gap-1 text-xs font-normal text-muted"
            : "inline-flex items-center gap-1"
        }
      >
        <code>{datasetKey}</code>
        {copyable && (
          <Button
            type="button"
            size="icon-xs"
            variant="ghost"
            aria-label={`複製資料集代碼 ${datasetKey}`}
            title="複製資料集代碼"
            onClick={() => copyDatasetKey(datasetKey)}
          >
            <Copy aria-hidden />
          </Button>
        )}
      </span>
    </span>
  )
}
