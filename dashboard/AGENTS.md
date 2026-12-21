# FinDB Dashboard Agent 指南

本檔適用整個 `dashboard/`。全專案檢查與 Git 規則依[根指南](../AGENTS.md)。

<!-- intent-skills:start -->

## TanStack Intent

修改 TanStack 相關程式前，在 `dashboard/` 執行 `pnpm dlx @tanstack/intent@latest list` 查找符合任務的指引，再用 `pnpm dlx @tanstack/intent@latest load '<package>#<skill>'` 載入對應項目。例如修改路由載入邏輯時，使用 `@tanstack/router-core#router-core/data-loading`。

<!-- intent-skills:end -->

## 樣式與對比

- 優先用 Tailwind 內建 utilities，僅在缺少對應 utility 或須引用 design token 時用 arbitrary value。頁面直接列出完整 class 名稱，依執行期條件組合。勿將靜態 class 串存成常數或為單一元件新增 CSS class。重複樣式抽成共用元件、共用 shadcn/CVA variant 或可重用的 Tailwind class。
- 明暗主題色由 CSS variables 定義，元件透過 utilities 引用。`src/styles.css` 只放 Tailwind import、全域 tokens、字型、頁面基礎樣式與跨元件且難用 utilities 表達的規則。
- 頁面、卡片、卡片內層依序用 `bg-page`、`bg-surface`、`bg-surface-soft`。裝飾框線用 `border-line`，輸入框、下拉選單及外框按鈕用 `border-line-strong`。
- 實心底色配對應的 ink token，例如 `bg-accent` 配 `text-accent-ink`、`bg-danger` 配 `text-danger-ink`。調整 token 時，文字對其底色至少達 4.5:1，控制項框線至少達 3:1。

## 查詢、刷新與顯示

- 以是否已有成功 response 判斷初次載入，成功的空集合也算。初次載入顯示明確的 loading UI，建議用骨架搭配 `role="status"` 或 `aria-live`。背景刷新保留上次成功結果，失敗時保留最後成功時間。
- 營運頁透過 `useRegisterOperationsQuery` 將可見 query 註冊於頁首刷新，隱藏分頁時停用 query 與註冊。使用固定高度的 `QueryStatus`。區塊已有狀態列時，DataTable 傳 `refreshingState={null}`。表格使用穩定業務 ID，mutation 草稿獨立於查詢生命週期。[前端維護契約](../docs/operations/dashboard.md#前端維護契約)
- 輪詢只讀 Admin 已儲存的計數或投影。需要即時分類的計畫明細在使用者展開或點擊時才載入。新增輪詢端點時須有 [Admin 查詢預算測試](../backend/AGENTS.md#admin-讀取的查詢預算)。
- 資料集選取值與提示用 `datasetLabel` 只顯示中文名。選項與表格用 `DatasetLabel` 分行顯示名稱和代碼，明細加上 `copyable`。未知代碼只顯示一次。資產類別沿用 `assetClassLabel` 顯示為 `中文名(key)`。新增 feed 或更名時更新 [Backend 詞彙表](../backend/app/vocabulary.py) 的 `DATASET_NAMES`，執行 `pnpm contracts:export` 並提交產物。篩選值、URL、API 請求與 CSV 匯出沿用原 key。[詞彙表](src/lib/vocabulary.ts)
