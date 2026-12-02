import { Check, Copy, Download, KeyRound, X } from "lucide-react"
import { useState } from "react"

import { Alert, AlertDescription, AlertTitle } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"
import { Card, CardContent, CardHeader } from "../../components/ui/card"

export function SecretDialog({
  title,
  secret,
  downloadApiKeyJson = false,
  onClose,
}: {
  title: string
  secret: string
  downloadApiKeyJson?: boolean
  onClose: () => void
}) {
  const [copied, setCopied] = useState(false)

  async function copy() {
    await navigator.clipboard.writeText(secret)
    setCopied(true)
  }

  function downloadJson() {
    const url = URL.createObjectURL(
      new Blob([buildApiKeyJson(secret)], {
        type: "application/json;charset=utf-8",
      })
    )
    const anchor = document.createElement("a")
    anchor.href = url
    anchor.download = "findb-api-key.json"
    document.body.append(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
  }

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/55 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="secret-dialog-title"
    >
      <Card className="w-full max-w-xl shadow-xl">
        <CardHeader className="flex grid-cols-none flex-row items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <span className="inline-flex size-10 items-center justify-center rounded-xl bg-accent-soft text-accent">
              <KeyRound size={20} />
            </span>
            <h2 id="secret-dialog-title" className="text-xl font-bold">
              {title}
            </h2>
          </div>
          <Button
            type="button"
            size="icon"
            variant="ghost"
            aria-label="關閉"
            onClick={onClose}
          >
            <X size={18} />
          </Button>
        </CardHeader>
        <CardContent className="grid gap-4">
          <Alert variant="warning">
            <AlertTitle>此密鑰只會顯示一次</AlertTitle>
            <AlertDescription>
              關閉視窗前請先
              {downloadApiKeyJson ? "複製或下載並保存到" : "複製到"}安全的
              secret storage；之後無法再次取得。
            </AlertDescription>
          </Alert>
          <code className="max-h-36 overflow-auto rounded-lg border border-line bg-surface-soft p-4 font-mono text-sm break-all select-all">
            {secret}
          </code>
          <div
            className={
              downloadApiKeyJson ? "grid gap-2 sm:grid-cols-2" : "grid"
            }
          >
            <Button type="button" onClick={() => void copy()}>
              {copied ? <Check size={17} /> : <Copy size={17} />}
              {copied ? "已複製" : "複製密鑰"}
            </Button>
            {downloadApiKeyJson && (
              <Button type="button" variant="outline" onClick={downloadJson}>
                <Download size={17} />
                下載 JSON
              </Button>
            )}
          </div>
        </CardContent>
      </Card>
    </div>
  )
}

export function buildApiKeyJson(apiKey: string) {
  return `${JSON.stringify({ API_KEY: apiKey }, null, 2)}\n`
}
