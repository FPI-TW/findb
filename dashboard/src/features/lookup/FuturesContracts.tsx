import { useQuery } from "@tanstack/react-query"

import { Alert, AlertDescription } from "../../components/ui/alert"
import { Button } from "../../components/ui/button"
import { Skeleton } from "../../components/ui/skeleton"
import { loadFuturesContracts } from "./data"

/**
 * Contract codes quoted on the product's latest stored trade date, to pick
 * the `contract_code` of the futures example.
 */
export function FuturesContracts({
  productCode,
  latestDate,
  selected,
  onSelect,
}: {
  productCode: string
  latestDate: string
  selected: string
  onSelect: (contractCode: string) => void
}) {
  const query = useQuery({
    queryKey: ["lookup-detail", "futures-contracts", productCode, latestDate],
    queryFn: ({ signal }) =>
      loadFuturesContracts(productCode, latestDate, signal),
  })

  return (
    <section aria-labelledby="lookup-contracts-heading" className="space-y-2">
      <h3 id="lookup-contracts-heading" className="text-sm font-semibold">
        合約代碼（<code>contract_code</code>）
      </h3>
      <p className="text-xs text-muted">
        {latestDate} 有行情的合約；點選後代入下方的期貨合約行情範例。
      </p>
      {query.isPending ? (
        <div role="status" aria-live="polite">
          <span className="sr-only">正在載入合約清單</span>
          <Skeleton className="h-7 w-full" />
        </div>
      ) : query.isError ? (
        <Alert variant="destructive">
          <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
            <span>{query.error.message}</span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void query.refetch()}
            >
              重試
            </Button>
          </AlertDescription>
        </Alert>
      ) : query.data.length ? (
        <div className="flex flex-wrap gap-1.5">
          {query.data.map(contract => (
            <Button
              key={contract.contract_id}
              type="button"
              size="sm"
              variant={
                selected === contract.contract_code ? "default" : "outline"
              }
              className="font-mono"
              aria-pressed={selected === contract.contract_code}
              onClick={() =>
                onSelect(
                  selected === contract.contract_code
                    ? ""
                    : contract.contract_code
                )
              }
            >
              {contract.contract_code}
            </Button>
          ))}
        </div>
      ) : (
        <p className="text-xs text-muted">該交易日沒有有行情的合約。</p>
      )}
    </section>
  )
}
