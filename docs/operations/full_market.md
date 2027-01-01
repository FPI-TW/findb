# Full market 執行流程

Daily acquisition 只有 `full_market` 一種 execution profile；Pilot profile 與 `FULL_MARKET_ENABLED`
旗標已退役，切換與 rollback 下限見 [Pilot 退役](deployment.md#pilot-profile-退役與-rollback-下限)。
Backend 與 Fetcher 必須使用相同 `APP_ENVIRONMENT=local|staging|production`；JSON `deployment_target`
仍是環境匹配契約。兩環境固定安裝相同 runtime；production 執行 Full market daily，staging 平時 controls
停止，只在測試改動功能時一次啟動一個 provider。
新抓取只受 scheduler control（Owner start／stop）與 Source 授權（credential scope、每日窗口、平台配額／
account governor、資料驗證）約束；部署不會啟動排程。啟動資料條件只包含已發布 baseline。
Owner 權限、revision CAS 與 Source 認證屬於既有操作／資料存取規則。
TAIFEX 官方 OpenAPI 不需 provider 帳號、API key 或 provider secret。部署設定中的
`FETCHER_TAIFEX_SOURCE_CLIENT_KEY` 是 **FinDB 自己簽發的 Source API key**，供 TAIFEX Fetcher
存取 control／authorization／universe／plan、回報 heartbeat 並交付資料；它不是期交所的 API key。
只有下載官方報表時無須此 key，走正常 FinDB Source API 時仍須認證。其 Secrets Manager 路徑為
`findb/{staging|production}/fetcher/api/source/taifex`，不宣告 `provider/taifex` secret。
Full API 的 Source credential 必須有明確、非空的 dataset list，且涵蓋 admitted feeds；
NULL、空值或 malformed scope 一律拒絕授權與 universe／plan 存取。
maintenance bootstrap 也必須通過有效 provider／dataset scope 與 credential 期限檢查，
但無須先建立 admission 或發布 baseline；授權回應的 blockers 僅反映 maintenance 條件，
並以 `authorized_dataset_keys` 限制官方名單刷新。Running cycle 刷新成功或失敗後，
universe、plan 與新資料抓取仍僅使用當次凍結的 admitted feeds。正常 credential create／rotate
會將省略的 scope 展開成 provider 的明確清單；本規則不放寬既有 API 邊界。

## Profile 與計畫範圍

`findb-fetch-runtime --execution-profile full_market` 是兩環境共同的 daily 入口；`pilot` 以 exit 2
回傳退役訊息，不載入 secrets 或建立 state。每條 feed 依 published universe 凍結完整 cohort；期貨以
product／contract 選擇並保留 sessions。Daily plan 凍結選取結果，不因重試、補抓或 universe 更新改寫。
Controls、first dates、plans、checkpoints、缺漏與告警只有 `full_market` 一組；Full daily、historical 與
maintenance 一律經同環境共用的 account governor。只追補首次日期後的缺口，prepared delivery 在停止後仍可完成。

### 停止後的低成本排空與完成確認

停止 controls 阻止新 provider acquisition；常駐 consumer 仍維持必要的 prepared delivery、
accepted normalization 完成確認、心跳及 graceful shutdown。不能直接略過整個 drain。

停止後不會再送出新的 provider 請求（每次派送前都重新檢查）。成員之間的檢查重用 5 秒內的結果，所以正在
跑的每日工作最慢 5 秒後才不再處理下一檔；這段時間內已抓到內容的成員會被 Source 拒絕登錄並留待下次，
不算失敗（Owner 2026-12-17 同意，見 [provider work](../architecture/provider_work.md)）。

所有 consumers 只透過 queue claim／owner recovery 取得工作。停止後只排空原本已持久化的
immutable prepared bodies／receipts，accepted runs terminal 且原 proof 成立才 settle；
無 ownership 的舊 SQLite backlog scanner 不再作為 acquiring／drain 入口。

Additive `full_plan_reconcile` 保存是否有尚未完成 Source evaluation 的本機進度。
`finish()` 與 dirty marker 在同一 transaction 寫入；只有成功取得並保存 Source evaluation
才清除 marker。即使最後一筆 work 已在本機 terminal、程序卻在 evaluation 前中斷，重啟後仍
以原 plan identity 重試完成確認，無須重送已接受資料。首次開啟舊 checkpoint 時，既有未完成
plans 會建立一次 reconciliation marker；Source 確認後不再每輪重算。Marker 不將缺漏改成成功
或 no_data，完整性仍由 Source canonical evidence 判定。

Runtime 執行既有 claim／owner recovery、prepared drain 與
settlement；只有 idle drain 丟棄的完整 health 統計被省略。明確 `--health` 與正常 cycle 的輸出
保留，plan／provider 狀態索引降低摘要查詢成本。

Health 輸出不隨失敗成員數成長，避免把同一個 container 的本機 log 快取（10 MB × 3 檔）裡的
`delivery_timing` 與診斷輸出輪替掉：

- 每個未完成 plan 以 `failure_counts` 回報各原因的成員數；`failures` 只列範例，整份 health 合計最多 20 筆
  （`HEALTH_FAILURE_SAMPLES`，由最早的 plan 開始列）。完整的失敗成員由 Dashboard 資料完整性頁的缺口明細或
  Admin `GET /admin/delivery-plans/{plan_id}/summary` 查詢；settlement proof 仍帶該 plan 的完整清單。
- Cycle 印出的 health 單行上限 16 KB（`HEALTH_LINE_LIMIT_BYTES`）。超過時先拿掉 `failures` 範例，仍超過則只保留
  純量欄位與 `plans_count`／`unresolved_count`／`date_prerequisites_count`／`provider_outages_count`，兩種情況都帶
  `truncated: true`。`--health` 是一次性查詢，不套用單行上限。
- 內容沒有變化時（不計 `observed_at`），cycle 的 health 每 10 分鐘才重複一次（`HEALTH_LOG_INTERVAL_SECONDS`），
  有變化時當輪就印。Control 的 heartbeat 與輪詢不受影響；log 一段時間沒有 health 行不代表程序停住。

### Shioaji 歷史資料

Shioaji 已退出 acquisition catalog、Source credential 管理、新回補 scopes 與 Fetcher runtime。兩條 TW 分 K
registry 保持 active，供 canonical／Serve 與 Admin 歷史查詢；work、attempt、prepared／receipt、
repair、archive 與 frozen plans 在 Backend 不改寫；Fetcher 本機副本依
[退役 provider 的本機資料](data_maintenance.md#退役-provider-的本機資料)清除。保留資產見
[production 維運](production.md#shioaji-backend-退役部署基準)。TW 分 K 改由 FinLab 盤中 feed 提供，舊 dataset 不再更新。

### Scheduler scope 與有效抓取範圍

Scheduler 的 `dataset_keys` 是控制／Source 認證的相容範圍，不代表 runtime 目前會抓取所有
列出的 datasets。判讀時分別核對：

| 範圍 | 權威來源 | 用途 |
| --- | --- | --- |
| 相容 scope | `scheduler_dataset`／scheduler `dataset_keys` | 驗證 control identity 與 Source credential；Twelve Data 僅 US，HK 已永久退役 |
| 安裝 feeds | `backend/configs/provider_catalog.v1.json` 及其生成的 Fetcher config | 八個 providers、二十六條 feeds。其中 `us_equity_eod`（Twelve Data）及 `hk_equity_eod`（FactSet）為 `acquisition=false`，只走回補，不在每日排程範圍（#932）。FinLab 四條盤中 feed 在 `intraday` 執行線、FMP 美股及港股個股日線在 `equity` 執行線，其餘在 `default` |
| 凍結 admission | `admitted_dataset_keys`／`admission_id` | Owner 最近一次啟動時凍結的可用 datasets；停止後投影仍可能保留 |
| 即時抓取授權 | Source `full-market/authorization?consumer=full_market\|maintenance` 的 `acquisition_allowed`／`acquisition_blockers` | 驗證 control、Source credential 綁定、published baseline 與每日窗口 |

Source `execution-config?execution_profile=full_market` 已發布 credential 範圍內的排程快照，
不包含 running／quota 授權；Admin 的逐 feed schedule 使用相同 resolver。Fetcher daily 每輪規劃前
讀取這份快照，image 只保存非排程的 execution descriptors 與 bootstrap；API 失敗時停止新日期的規劃，
既有 prepared recovery 與 historical 不受影響。已建立的 plan 沿用凍結的 `deadline_at`，不因快照更新而改寫
（見 [provider_metadata](../architecture/provider_metadata.md)）。

新 daily 入列使用安裝 feeds 與 admission 的交集；新抓取仍須通過即時授權、交易日期／窗口及平台配額。
安裝 feed 不代表已獲准取得新資料，仍須發布 baseline 並由 Owner 啟動 control。

`desired_state=running` 是 Owner 的持續意圖。統一 CLI 在 idle poll 與 cycle 完成後回報
`observed_state=stopped`，進入 cycle 時才回報 `running`。因此 running／stopped 組合須連同
`last_heartbeat_at`、`last_cycle_started_at`、`last_cycle_completed_at`、`last_error`、Source
授權及 provider-work owner／queue 核對；心跳新鮮且 cycle 持續完成可屬正常間歇。心跳過期、
cycle 沒有完成或授權拒絕時，保留相應證據再判定原因，不能只憑這一組狀態宣告故障或健康。

Dashboard「排程控制」把「Owner 設定」（desired：已啟用／已停止與 revision）和
「實際狀態」分開顯示。展開排程可看 Runtime 實況與原因，判定依下表。
門檻取自回應的 `expected_cycle_interval_seconds`（Backend `SCHEDULER_EXPECTED_CYCLE_INTERVAL_SECONDS`，
預設 30，須與 Fetcher bootstrap `poll_seconds` 一致；
欄位缺少時 Dashboard 以 30 秒計），心跳過期與 cycle 停滯門檻皆為 3 × 間隔。

| 條件（依序判定） | Runtime 實況 |
| --- | --- |
| 設定錯誤、尚未啟用、已停用 | 沿用 freshness 判定 |
| 沒有心跳／心跳超過 3 × 間隔 | 尚未回報／心跳過期 |
| desired=stopped，observed=stopped／running | 已停止／停止中（顯示本輪已執行多久） |
| desired=running，`acquisition_allowed=false` | 已啟用但抓取被擋，列出 `acquisition_blockers` |
| observed=running 且最近 cycle 開始後尚未完成 | 抓取中（顯示本輪已執行多久） |
| 最近 cycle 在 3 × 間隔內開始且已完成 | 執行中：等待下一輪 |
| 最近 cycle 在 3 × 間隔內開始但未完成 | 已啟用但上一輪未完成（附 `last_error`） |
| `running_since`（目前 running revision 的 admission 時間）在 3 × 間隔內且之後尚無 cycle | 啟動中：等待第一輪 cycle |
| 其他 desired=running | 已啟用但沒有進入 cycle |

授權 re-check 會在 cycle 之間短暫回報 observed=running；只要最近 cycle 已完成，就不算抓取中。
排程明細另以 market-freshness 的持久化 plan 摘要顯示各 feed 當期交易日的 data／expected、blocked
與狀態，用於辨識 cycle 照常完成但沒有產出的情況；完整成員核對在「資料完整性」。

Backend／Source 暫時不可用時，尚無 active owner 的長駐 runtime 會印出固定的
`fetcher_source_wait reason=source_unavailable` 並退避重查，不因單次 521 退出。等待期間
不會取得新 provider 資料，Source 恢復後仍重新取得 control 與授權。若已有 active owner
且 fence／heartbeat／ACK 無法確認，程序仍可能退出並由 Docker 重啟；應核對 owner
recovery 與原 shared inode，不能把此安全退出改成繼續舊 SDK session。Governor 用量、
unknown debt、cooldown、checkpoint、prepared 與 receipts 均保留。詳細等待與本地 attempt
規則見 [provider work 架構](../architecture/provider_work.md#source-暫時中斷與恢復)。

Unified runtime 以工作 `dataset_key` 核對目前 `installed_feeds`，先於 closed-round retry 與
frozen `scope.feed` 查找。退役 daily／maintenance 不規劃新 plan、不刷新名單、不執行 provider
I/O，也不消耗 maintenance attempt；只以原 owner 排空 server-retained prepared bytes。
所有已接受 runs 達 terminal 後，結算 `failed / RETIRED_FEED_MANUAL_REVIEW`，保留原
manifest、plan、成員、receipt、manual／missing；不將缺漏改成成功或 no_data。Source settlement
不豁免未接受的 prepared deliveries，normalization 未完成時持續保有 owner 與 shared inode。

`expected = data + no_data + missing + blocked + unavailable`。Plan 在 `data + no_data + unavailable = expected`
時完整。Data 必須有該 plan 所屬 run 的持久化 canonical 寫入證據；
舊 Pilot 留下的 runs 已脫離 plan（`delivery_part_id` 為 NULL），不計入任何 plan。
Minute 必須有完整 sequenced snapshot；DQ error、空批次、quota failure 不得算成功或 no_data。
No_data 必須有 durable provider evidence。
清單只用來確認缺漏，不阻擋有資料的標的（#629）。Catalog `unlisted_symbols: deliver` 的 feed（FinLab
台股與 ETF 日 K）可以送出不在凍結清單上的標的，也可以送出清單上 mapping gap 成員的資料；兩者都照常寫入
canonical 並留下寫入證據。清單外的標的不計入 `expected`，summary 另回傳 `unlisted_data`（數量），單一
plan 的 summary 讀取另列出 `unlisted`（代碼，上限與缺口明細相同）。Backend 仍擋下三種清單外的列：
同 plan 其他 part 的成員、幣別不是 dataset 預設幣別，以及同 provider 另一個資產類別（例如 ETF）最新
published 名單上的代碼，避免以錯的資產類別建立 instrument。回補也一樣：清單外寫入不影響成員的完成
判定，完成時記在該日期的 `unlisted_symbols`。其他 feed 對清單外的列維持 409。完成判定時，prepare 登記的成員
裡沒有任何凍結成員的 run（清單外或補查列）失敗或出現任何 DQ error，都不影響成員；Source 在 prepare 之後拒絕
這類 body 時，settle 也不等它交付。成員自己的 run 與 body 維持原本的規則。

FinLab Fetcher 讀五張價格表時保留全部欄位（raw 也是完整的表），清單外的代碼用 FinLab 自己的資料分類：
`tw_etf_nav_daily:淨值` 有該欄的是 ETF；`company_basic_info` 中 `市場別` 為 `sii`／`otc`（興櫃 `rotc`
不算）且 `產業類別` 不是 `存託憑證` 的是股票。每個 dataset 只送自己資產類別的代碼，其他（特別股、ETN、
REIT、TDR、興櫃）不寫入，Fetcher log `finlab_unlisted` 記數量；當天沒有成交的代碼也不送。公司資料只有
現在的公司，回補過去日期時已下市的股票分類不到，所以不會寫入。兩張分類表同一個程序每天讀一次，回補的各個
日期共用（2026-11-22 production 實測合計約 0.6 MB 配額）。SDK 子程序回傳清單外欄位時，取到目標日為止最近 60
列（足以帶出較早的收盤價），所以回補舊日期也讀得到當天的值。Daily 在同一輪已有五張表時，於成員之後送出清單外的列，每個代碼在
同一個 work 只送一次，Source 拒絕某個代碼時記下拒絕並繼續其他代碼，不影響成員結果與 settle；回補在成員與
補查成員之後送出。官方名單上但公司名單沒有的普通股（`classification_gap`），只要 FinLab 目錄有該代碼就是
mapped，不再列為 mapping gap。

逐筆請求的 Twelve Data 只會回答被問到的代碼，所以美股名單刷新時另外記一份**目錄補查**（`universe_supplement`）：
`/stocks` 目錄中交易所掛牌（NYSE、Nasdaq、NYSE American、IEX、Arca、Cboe，不含 OTC）的股票型別（Common Stock、REIT、
ADR、DR、Limited Partnership、Trust），扣掉官方名單已有的代碼，再依官方名單同樣的名稱規則與代碼樣式排除權證（`.WT`、Nasdaq 第五碼 W）、
Unit（`.U`、U）、權利（`.R`、R）、特別股（`.PR`、`代碼-字母`、Nasdaq 第五碼 M／N／O／P）與測試代碼。補查與 release
分開保存，目錄變動不會產生新 release，也不影響 release digest 與變動門檻。Plan 建立時凍結交易日當天或之前最新的
一份（`daily_delivery_plan.supplement_id`），Source 的 plan 回應附在 `supplementary`；Fetcher 在 daily manifest 帶上
同一份（Source 核對），在沒有成員還要抓取時（已送出、仍在 normalization 的成員不算）、同一輪 settle 之前逐一
請求，有資料就寫入並計入 `unlisted_data`，沒有資料、Source 拒絕或暫時錯誤都只記在該 work 的 journal，不算缺漏、
不影響成員結果與 settle。目錄變成空的也會記下一份空補查，之後的 plan 就不再請求；同一天重複出現的內容以最後
一次觀測為準。Provider 改代號後可能同時列出新舊代號（例如 Twelve Data 自 2026-11-20 起又列出已改為 DCM 的 UUU），
同一家公司就會存成兩份；所以舊代號若依[改代號紀錄](../api/api_usage_guide.md#admin-api)在這份補查的日期以前已改名，
而新代號在官方名單或同一份補查中，記錄補查時就略去舊代號（#919）。新代號沒有被請求時保留舊代號，避免整段資料消失。
紀錄只影響之後記錄的補查，已凍結的 plan 不變。2026-11-22 的 production 目錄依上述規則約
628 個代碼，每日請求約增加 11%。回補每個日期也凍結該日 plan 的補查（沒有 plan 時為當天以前最新的一份），與之後
release 的成員一起當補查成員。
`unavailable` 是 provider 無法提供的已知情境（#593）：

- `mapping_gap`：凍結官方商品在 provider 的目錄裡沒有對應代號。
- `not_yet_trading`：新掛牌尚未交易。成員用完全部 no-data 重試後，Fetcher 回報最終的 `no_data_exhausted`；
  若該成員只出現在這條 feed 最多 5 個交易日的 plan 中，且該市場在這個交易日以前沒有它的任何 canonical 資料，
  就歸為此類。之後的資料不會改變這一天的判定；不符合條件的成員維持 blocked／`no_data_exhausted`。
- `delisted`：plan 凍結名單之後才下市的成員。Plan 沿用凍結時的 release，名單更新前下市的代號仍是成員，
  之後不會再有任何 provider 給這一天的資料。仍是 missing 或 blocked 的成員，若這條 feed 在該交易日之後
  最新的一份 plan 已不含它，而且該市場從這個交易日起沒有它的任何 canonical 列（不論來源），就歸為此類；
  只看 `market_eod` 與 `exchange_daily_quote` 的 feed。之後的 plan 又收回它或出現它的列時，恢復原本的狀態。
  新 plan 建立或新列寫入時不會重算舊 plan，舊 plan 的摘要由監控的輪替稽核更正。例如 production `us_equity_eod`
  10-12 的名單到 11-04 才更新，期間下市的 ACVA、ATKR、CCO 等代號在 10 月中之後就沒有任何來源的列。
  零星成交（之後仍有列）或暫停交易後恢復的代號不符合，維持原本的缺口。

改代號的成員算 `data`（原因 `symbol_changed`，#919），不是 unavailable：Owner 以
[改代號紀錄](../api/api_usage_guide.md#admin-api)登記舊代號自某日起改用新代號後，仍是 missing 或 blocked 的
成員，若交易日在生效日當天或之後，而且該市場在這個交易日有新代號的 canonical 列（不論來源），就算有資料。
連續改名依交易日當天有效的代號判定；成員本身的結果維持 provider 的紀錄。只看 `market_eod` 與
`exchange_daily_quote` 的 feed，判定早於 `delisted`，所以改名後舊代號從名單消失不會被當成下市。新增或撤銷紀錄時，
生效日起凍結了舊代號的 daily plan 立即重算摘要；回補的缺口挑選（#827）與 FMP 補缺（#852）也不再請求這些成員。
例如 production `us_equity_eod` 10-26～11-03 的 plan 凍結 10-12 名單的 UUU，Twelve Data 對 UUU 回
`No data is available on the specified dates`，同一天的資料在 DCM（2026-10-20 起的新代號）。

美股的改代號紀錄多數不需要 Owner 登記（#932）：FMP 每次更新 `us_equity_fmp_eod` 名單後，讀一次它的代號變更清單
（`/stable/symbol-change`，內容與 Nasdaq 公告的清單相同，另含較早的紀錄），原始內容存入 raw，整份交給 Source 的
`POST /api/v1/source/symbol-changes`。Source 只登記沒有疑義的列，登記者記為 `system:symbol-change-list`，
依據是清單網址與內容雜湊，同樣寫入 Admin audit 並重算受影響的 plan。下列情況不登記，回應的 `skipped` 依原因計數：

| 原因 | 情況 |
| --- | --- |
| `ambiguous` | 清單裡同一個舊代號有兩個新代號、兩個舊代號併成同一個新代號，或同一天互換／輪替代號 |
| `not_effective` | 生效日晚於清單的觀測日 |
| `not_instrument` | 新舊代號有一邊還不是 instrument。新代號要等第一筆資料寫入才成為 instrument，之後的更新會補登記；權證、單位等不在名單內的商品永遠留在這一類 |
| `still_listed` | 舊代號仍在這條 feed 目前的名單內 |
| `conflict` | 任一邊已有其他有效紀錄、同一組代號的紀錄被撤銷過，或日期順序不符 |
| `deferred` | 一次提交最多新增 20 筆，其餘留給下一次更新 |

Owner 的紀錄與撤銷優先：已登記的同一組代號不改生效日（例如 UUU→DCM 維持 Owner 登記的 10-20，清單寫 10-19），
撤銷過的不會被清單重新登記。清單讀不到、格式不符或 Source 拒收都只記在 Fetcher log 的 `symbol_change_list`，
不影響名單更新。自動登記只建立新舊代號的關聯；改名當天新舊代號在 provider 都沒有列時（例如 2026-12-16 的
KRAQ→NTAQ），當天仍是缺口。

FMP 的清單會漏掉一些改代號（2026-10～12 漏了 ATII→NANO、EZRA→XGPU、KAZR→CRMN、PBK→POWB，#919）。所以美股名單
發布時，Source 另外比對這份名單和前一份已發布的名單，把「只改代號」的組合列為**改代號候選**，等 Owner 確認：

- 條件：一個代號被移除、另一個代號加入，兩者的交易所、類別相同，而且官方目錄的證券名稱相同。名稱正規化後比對，
  分成發行人與證券類型兩部分（去掉 Inc、Corp 等字），所以同一家公司的 Unit、Warrant 與普通股不會互配。
  同一個名稱有兩個以上的代號同時移除或加入時不列。名稱來自名單成員的 `name`（FMP 美股名單取 Nasdaq Trader
  目錄的 Security Name），不算進名單的雜湊與變動比例。
- 已有有效紀錄連結的組合不列；被駁回過的同一組不會再列出。
- 公司連名稱一起改的（例如 SPAC 合併），這個比對找不到，仍靠 FMP 清單或 Owner 手動登記。2026-10～12 的驗證中，
  名稱比對找到 13 筆已登記的改代號，約是全部的四分之一，沒有誤判（要求證券類型相同之後）。
- Owner 在 Admin API `/api/v1/admin/symbol-change-candidates`（見 [Admin API](../api/api_usage_guide.md#admin-api)）
  確認或駁回。確認時以候選的生效日與 Owner 補的依據登記改代號紀錄，和直接登記一樣重算受影響的 plan。
  候選只是建議：比對失敗只寫 log，不影響名單發布。

它們不算 missing 或 blocked，不讓 plan 逾時、不開缺漏告警、不影響 freshness，也不計入 FactSet
連續缺漏；summary 的 `unavailable` 與 `mapping_gap` 分別是總數與其中 mapping gap 的數量，`gaps` 以
`status = unavailable` 列出這些成員。`is_late` 只看抓取進度：超過 deadline 時仍有 missing 或 blocked。Admin 對待補缺的 FMP 美股個股暫時回傳 `is_late=false`。
缺口在容許比例內時 `gap_tolerated=true`、`is_late=false`，見下方美股日線的「缺口容許」（FMP 美股與港股個股日線）。

## 啟動契約

每個 feed 只要求同 provider／dataset 有 `published` official baseline，且 effective date
不晚於交易所當地今天。至少一個 feed 符合即可啟動，並只凍結符合條件的 feeds。日曆不必先設定。
Enrollment、installation receipt、readiness ACK／expiry、account／capacity proof 與
registry 額外 metadata 不列為啟動資格 gate。舊 `full_market` metadata 若為字串或 list，
start 視為缺少 optional governance，重新建立 activation date；有效 contract declaration 與
既有 immutable first date 仍保留。未知 scheduler／scope 仍依 API definition validation
處理，Owner 操作權限與 CAS 保留。

Owner 透過 `PATCH /api/v1/admin/schedulers/{scheduler_key}`，傳入 `desired_state=running`
與 `expected_revision`。Backend 在同一 transaction 重查 baseline 與當時可用的 calendar metadata，凍結 ready datasets、
baseline IDs、可空的 calendar revision IDs 與首次日期，並寫入操作 audit；admission 不必綁定 enrollment。
新的 ready sibling 須停止後再啟動，重複 running PATCH 不改凍結範圍。
每 dataset 首次日期由交易所當地今天決定；migration 保留合法 legacy activation_date，malformed
legacy 日期在首次 start 時以 immutable first date 修正。停止、重啟與重新 enrollment 均不重設日期。舊 `/admin/feeds/{dataset}/activate`
與 `/deactivate` 在 Owner 認證後回傳 410；沒有 per-feed activation、manual readiness_approved 或五日門檻。

每次 provider call 前立即查 effective Source authorization。Owner 停止、Source credential 撤銷／到期、
超出每日窗口或平台配額不足時，禁止新抓取與 plan。已保存 prepared payload／frozen plan 的 delivery、
normalization、canonical 與稽核可繼續；不重抓已 prepared 資料。Ingest 啟動不再調整 controls，
GET 投影永遠唯讀；停止後仍需 Owner 手動啟動。

### 緊急停止

`FULL_MARKET_ENABLED` kill switch 已由 Backend CLI 取代；預設 dry-run，`--apply` 才寫入：

```bash
docker exec findb-ingest python scripts/emergency_stop_controls.py \
  --actor <operator> --reason <text>
docker exec findb-ingest python scripts/emergency_stop_controls.py \
  --actor <operator> --reason <text> --apply
```

工具依 providers → environment → controls 順序加鎖，將所有非 retired control 設為
`desired_state='stopped'` 並遞增 revision，每個 control 寫一筆 `admin_audit_event`
（`actor_type=deployment`、`details.reason=emergency_stop`）。Observed state 待各 runtime 回報後才改變，
prepared delivery 仍正常排空。任何 RDS snapshot restore 後，必須在 Fetcher consumers 啟動與 Owner
start 前執行；ingest 啟動不調整 controls，production 可先只啟動 ingest container（Fetcher 保持停止）
再於其中執行。本機改用
`uv --directory backend run python scripts/emergency_stop_controls.py`。

## 有效日曆與每日政策

Backend 是政策權威。`runtime/configuration` 每個 provider 一個獨立開關：
`TWELVE_DATA_SKIP_NON_TRADING_DAYS`、`FINLAB_SKIP_NON_TRADING_DAYS`、
`TAIFEX_SKIP_NON_TRADING_DAYS`、`FACTSET_SKIP_NON_TRADING_DAYS`、`HKEX_SKIP_NON_TRADING_DAYS`、
`FMP_SKIP_NON_TRADING_DAYS`。
每個開關皆為 `true`／`false` 字串，預設皆為 `true`，兩環境欄位相同，經部署生效；
`FACTSET`、`HKEX` 與 `FMP` 的開關在 runtime configuration 中可省略。
Fetcher 透過 Source 取得政策與每日決策，不保存另一份日曆或政策設定。預設略過非交易日；
明確設為 false 才在週末／休市照常執行。排程時間、交易所時區、Owner controls、平台配額、429 與既有重試規則仍有效。
不設連續十筆失敗中斷規則。

有效日曆逐日優先讀 published revision；缺年份或日期時依市場`weekend_days`補足，尚未建立market row的
內建市場採週一至週五開市／週六日休市，draft 不參與。
TW／US／HK／CN／TAIFEX 使用固定市場時區及正常收盤時間，published 提早收盤優先。
查詢不寫 DB、不自動發布；API 保留 `calendar_source=published|weekday_default` 與可空 revision。
缺日曆可預設，DB／認證／通訊故障則正常報錯。部署與 Owner start 不 seed 或檢查 calendar completeness。

過往年份已於 2026-11-23 經 Admin API（json preview → apply → publish，每個市場年度一份 full_year revision）發布，
2027 年於 2026-12-10 以同一流程依各交易所官方公告發布。
兩環境相同：TW 1990–2027、TAIFEX 1998–2027、US 1953–2028、HK 1987–2027。依據：

- TW：證交所 FMTQIK 的實際成交日，含 2001 年前的星期六與補班日。`settlement_only` 只用於有官方休市日 CSV 的
  2023 年以後，更早年份春節前無交易的日子記為 closed。
- TAIFEX：期交所臺股期貨（TX）一般時段每日行情；1998-07-21 上市前的日期記為休市。
- US：NYSE 日曆（`pandas_market_calendars`），含特殊停市與提早收盤，以 FMP `^GSPC` 交叉核對。1952 年以前
  NYSE 星期六也有交易，但指數資料沒有星期六，因此不發布 1953 年以前。
- HK：XHKG（`exchange_calendars`），以 FMP 與 Yahoo `^HSI` 交叉核對。1999 年以前的佛誕依實際行情記為開市；
  1991-02-14、1993-10-01、1997-02-06 記為休市（Owner 確認）。FMP 在港股休市與颱風停市日會回重複前一日的值，
  不能單獨用來判斷開休市。
- 舊年份的 TW、TAIFEX、HK 沒有填交易時段，effective calendar 顯示目前的市場預設時間，只影響顯示。
- 2027 年用官方公告：TW 為證交所「116 年市場開休市日期」（2/2、2/3 記為 `settlement_only`），TAIFEX 為期交所
  「116 年期貨集中交易市場行事曆」，HK 為港交所通告 CT/077/26（2/5、12/24、12/31 半日市，12:10 收市），US 為 NYSE
  官方日曆（11/26 於 13:00 提早收盤）。之後每年在年底前以同一流程發布下一年度。
- US 2028 年於 2026-12-11 依 NYSE 官方日曆發布：1/1 為星期六、不另休市，7/3 與 11/24 於 13:00 提早收盤。
  同日補上 US 2025 年原本缺少的提早收盤（7/3、11/28、12/24，13:00），依據為 NYSE 官方 2025 年曆。

catalog 設 `calendar_required: true` 的 feed 例外，日期只用 published revision，不用 weekday 預設：
- 建立 plan 時，該日沒有 published revision 就以 409 `{"code": "CALENDAR_UNPUBLISHED"}` 回絕，不凍結
  決策，所以週末也不會先被凍結成 `skipped_calendar`。
- Fetcher 把該日工作改成 `retry`，failure code 為 `DAILY_CALENDAR_UNPUBLISHED`，一小時後再試；同一天其他
  市場的 feed 照常規劃。發布日曆後下一次重試就會建立 plan。
- 過了完成期限仍沒有 plan 時，缺漏告警的細節是 `CALENDAR_UNPUBLISHED` 與 `calendar_market`。
- 歷史回補：範圍內有任何一天沒有 published revision，預覽回 `calendar_unpublished`，建立時整個範圍被拒絕。
- 歷史回補的「今天」與到期日依 feed 的 calendar market 計算，同一 provider 的 feed 可以在不同市場。

`daily_execution_decision` 以 provider／dataset／日期／profile 唯一識別，原子保存 planned 或 skipped_calendar，
凍結當日 calendar／session bounds／policy hash。既有 plan、成員、first dates、prepared bodies 不因後續更新改變。
`skipped_calendar` 是最終決策，政策變更不重開；可另建受當時政策約束的人工回補。
Source 仍拒絕未來日期、超前 fetched_at 與未結束 session；非交易日使用正常收盤時間。

人工回補在建立時凍結所有日期，略過項目標示 skipped_calendar；全略過的 request 完成但不產生成功 run。
Claim 不重算政策；可先建立當日請求，但必須到凍結快照的市場收盤時間才發給 lease，
每次新抓取授權也核對同一界線。Published 提早收盤及非交易日正常收盤皆使用建立時快照，
後續日曆修訂不改變既有工作的界線；已準備的交付可繼續完成。
既有失敗／過期與序列執行規則保留。略過不計入 expected、missing 或 no_data。
實際非交易日回應依原有 canonical evidence、完整 minute snapshot 與 DQ 判定，空回應不等於成功。
舊計畫與歷史項目的 `legacy_migration_snapshot` 是 migration 當時以有效日曆補建的，不代表原始建立時的日曆；
不補入舊回補範圍中原本省略的日期。

### 來源尚未發布的等待與休市判定

FinLab daily 回傳 target-not-ready，或 FactSet daily 成功查詢但出現 `no_source_row` 時，以
該交易日的排程時刻（work 凍結的 feed 的 `scheduled_time`、`source_timezone` 與 `target_date_lag_days`）加上
發布重試窗口作為 immutable publication deadline。窗口不是逐 feed 設定，而是由完成期限推算：排程後 6 小時的
期限減 30 分鐘，即 19,800 秒（`PUBLICATION_RETRY_WINDOW_SECONDS`；最後一輪與無資料的最後一輪同為期限前
30 分鐘，留給最後的交付完成 normalization）。Source execution-config 仍以 `publication_retry_window_seconds`
發布這個推算值（Fetcher runtime 內部的 feed 欄位是 `completion_window_seconds`）；work 建立時凍結 feed，
部署前建立的 work 沿用當時的窗口。不從 work 建立時間起算：停止後補抓的過去日期，排程窗口早已過去，
缺列即為最終結果，不會再等一整個窗口。
截止前安全 close／drain 並排到 provider FIFO 尾端，單次最長等待 15 分鐘；這種等待不消耗
local `FULL_WORK_MAX_ATTEMPTS`。FactSet 只保存缺列 observation，不將空結果保存成可 replay 的
authoritative snapshot，因此下輪會重新查詢。FinLab 與 FactSet 的其他永久格式、mapping、DQ、
auth／scope 錯誤仍依原規則 failed／manual，不得誤分類成尚未發布。

每次 publication retry 都在任何新 provider I/O 前，透過持有 fence 的 Source operation 重新讀取有效 published calendar，
但只比較目前狀態與 frozen decision，不自動重算或改寫原計畫。若 frozen decision 是 `planned`，
且其後的新 published revision 已將該日標示休市，立即停止重試；這項偵測不以目前 skip flag
作為 gate。Provider work 保存 `CALENDAR_DECISION_REPAIR_REQUIRED`，local member 標示
`calendar_repair_required`。Operator 依下節流程核對並取得授權後，才可更正 frozen decision；
不得以新 revision 自動覆寫。若目前 skip flag 為 false，work 仍維持人工處理；須先明確決定是否
透過部署啟用政策，不能跳過下節對目前政策與證據的檢查直接修復。

逐成員交付的 Full daily canonical 回合，另在第一個需要新 provider I/O 的成員 claim
前查詢一次同一 calendar status；整批 snapshot 交付的 FactSet 則在第一次 snapshot 請求前查詢。已完成、manual、
deferred 或未 mapped 的成員、本地已有 prepared bytes 的排空與 historical 回合都不觸發查詢。
若結果為 `repair_required`，work 以 `CALENDAR_DECISION_REPAIR_REQUIRED` failed，不改寫任何
local member checkpoint（既有 no-trade 等證據保留），不授權、不呼叫 provider，也不消耗 member attempts；
查詢本身失敗時同樣在 claim 前停止，不扣額度。這保護舊 `planned` 決策在略過政策啟用後的休市日，
不會用滿一般失敗額度；frozen decision 仍只經下節人工流程更正。

監控與 freshness 判斷應有資料的日期（`acquisition_dates`）時，`planned` 的 frozen decision 若同時符合下列條件，
該日不算應有資料（#478 A 類）：已發布的日曆（`calendar_source = published`）現在標示休市，而且這個 plan 從沒有寫入，
也就是沒有任何 run、摘要的 data 與 no_data 都是 0（早期版本在日曆發布前為週末與假日建的 plan，整批成員記成
`blocked / source_error`，從沒有交付）。告警以 `SKIPPED_CALENDAR` 關閉，`reason = closed_day_unwritten_plan`，
details 記下 `plan_id` 與日曆的 `calendar_revision_id`。Frozen decision、plan、成員與 work 都不改寫。休市日卻有寫入時
仍算應有資料，告警留著，表示日曆或資料需要核對。

到 publication deadline 後，FinLab target-not-ready 成為 terminal manual；FactSet
`no_source_row` 保存 authoritative snapshot 並以 terminal `partial` 結算。Provider work 的等待、
截止時間、failure code 與每次 observation 都須留在原 work 證據中；重啟、
清除 journal 或重置 checkpoint 不得延長窗口。若之後來源補齊，使用正常歷史回補建立新 work。

### 成員診斷狀態

Fetcher checkpoint 與 Source 回報的成員狀態代表：

| 狀態 | 解讀與處置 |
| --- | --- |
| `acquisition_window_closed` | 等待下次窗口，不代表 provider 失敗 |
| attempts=0／無 observation | 尚未嘗試，不能視為已被 SDK 拒絕 |
| `empty_response` | 有空回應證據，原因未知；檢查觀測額度與下一次時間 |
| `unknown_dispatch` | 曾保留未知派送責任，尚未證實空回應；同樣檢查觀測額度與退避 |
| `mapping_gap` | 凍結官方商品尚缺 provider mapping，須先取得 catalogue 證據。Plan 統計把它們算作 unavailable，不是 blocked；plan 只缺這種成員時即完整，daily work 以 `completed` 結束（見 [provider_work](../architecture/provider_work.md)） |
| `no_data_exhausted` | 成員用完全部 no-data 重試仍無資料，是最終結果。新掛牌尚未交易者歸為 unavailable／`not_yet_trading`，其餘維持 blocked |
| `halted` | 官方停牌證據的 no_data。`us_equity_eod` 成員用完最後一次 no-data 重試時，Fetcher 讀取 Nasdaq 停牌清單（`https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts`，原始內容存入 raw）；停牌日早於交易日且交易日前尚未復牌，就以該筆停牌（代號、市場、停牌日期／時間、原因代碼、復牌日期）為證據回報 `no_data/halted`。當天才停牌或當天復牌不算，因為停牌前後可能有成交。清單讀不到、內容無效或 Source 拒收證據時，改回報 `no_data_exhausted`。`us_equity_fmp_eod`（FMP）不經過 no-data 重試：全市場檔沒有某個成員的列時就讀同一份清單，條件與證據相同（#932）。回補（逐成員 historical，含 FMP 的完整覆蓋）也一樣：成員沒有資料列（`missing/no_source_row`）時，每個日期讀一次同一份清單、存入 Raw R2，符合同樣條件就以該 raw 物件為證據回報 `no_data`；清單讀不到或無效時維持 `missing`。Backend 依此把 daily 當天留下的受阻改判為 no_data。清單只列目前仍停牌、或近期剛復牌的代號，所以已經復牌並從清單移除的舊停牌無法證明，維持缺漏。`hk_equity_eod`（FactSet）不另外抓取：FactSet 對停牌股不寫資料列，成員沒有自己的結果時，若 HKEX 官方日線（`hk_equity_official_eod`）同一天把同一代號記為停牌（daily plan 的 `no_data/halted`，或已完成／partial 回補日期中引用 HKEX 日報表 raw 的 `no_data`），Backend 就把該成員算成 `no_data/halted`，證據是 HKEX 日報表；FactSet 成員本身的結果不改寫。HKEX daily 把主板與 GEM 日報都沒列出的代號記為 `no_data/no_trade`（#812，常見於合股或供股期間改在臨時櫃台交易的原代號），FactSet 同樣沒有資料列，Backend 也照同一規則引用，把該成員算成 `no_data/no_trade`。回補日期的 HKEX 結果不記原因，一律算 `halted`。HKEX daily 約比 FactSet 晚一小時寫入，寫入時同步重算 FactSet 當天的 plan 摘要；FactSet 回補在 HKEX 同一日期回補完成後執行才會採用，結算 proof 的 `halted` 與 `no_trade` 分別列出這些成員 |
| `local_state_busy` | 本機共用的 SQLite（journal、governor 或 Full checkpoint）被其他 consumer 鎖住超過等待上限（30 秒）。不回報 Source、不結束這一輪，該檔稍後重試；只有已經呼叫過 provider 時才計入失敗額度。`full_work_diagnostic.category` 記為 `local_state_busy`，十分鐘內出現就觸發 `LocalStateBusyDiagnostics` 告警（見[監控](monitoring.md)）；經常出現時查同時間其他 consumer 的清理或大量寫入 |
| `retry_exhausted` | 本地一般失敗額度（`FULL_WORK_MAX_ATTEMPTS`，5 次，所有 provider 一致）耗盡，不等於五次 native 請求。這類失敗（provider 的一般回應錯誤、單檔 5xx、未預期的例外）不結束這一輪：該檔扣一次額度，其他成員照常抓；只有連續 3 檔（`FULL_WORK_FAILURE_BREAKER`）這樣失敗、中間沒有任何一檔成功時才結束這一輪，避免整個 provider 出問題時每檔都被扣一次（#711）。連線錯誤（到 provider 或 Source 的網路中斷、Source 回應遺失，包括 client 包成 `transport` 類別的錯誤）不是單一成員的問題，且可能有遺失的交付確認，仍立即結束這一輪。額度耗盡的成員仍會阻擋 plan，需人工檢查 |
| `source_rejected` | Source 拒收該檔的交付內容（409、422）：該檔轉 manual 並阻擋 plan，但同一輪其他成員照常交付，連續 3 檔才結束這一輪。401、403、5xx 是憑證或 Source 的問題，仍立即結束這一輪 |
| `member_not_published` | 逐檔發布的 provider（FMP）在重試窗口結束時仍未發布該檔：只影響該檔，不阻擋 plan，其他成員完成後工作以 `partial` 結算。整份一起發布的 provider 在窗口結束時記 `target_not_ready`，仍阻擋 plan |
| `no_data` | Twelve Data 回報該檔該日無資料，或單檔回 404（`not_found`，例如清單已列出但日線尚未提供的新代號），不停止其他成員；依額度重試，不算成功或 no_data。兩者以 Fetcher SQLite `full_work_diagnostic.category` 分辨，Admin API 與 Dashboard 都只顯示 `source_error` |
| `no_data_exhausted` | `no_data` 額度耗盡（共 6 次：plan 重試輪每輪結算後依序等待 30、60、60、120 分鐘，最後一輪固定在截止時間前 30 分鐘，也就是開始後 5 小時 30 分；進度見 Fetcher SQLite `full_no_data_round`），缺漏須另行回補；只影響該檔。Breaker 連續觸發 5 次且其間沒有資料才結束 plan，此時先查是否為未發布休市日 |
| `prepared/normalizing` | 應查 Backend run 與序列收據；可能已完成，不能據此宣稱 queue 卡住 |
| `source_proven_no_trade` | 已完成。FinLab 當日四個價格全空、成交量為空或 0，視為當日沒有成交，附整張表 bundle 的 SHA-256 回報 `no_trade` 證據；TAIFEX 依報表的無成交列。<br>FinLab 價格全空但成交量大於 0 不算無成交，而是照常交付一列日 K（成員狀態為一般的已完成）：開、高、低、收都填該成員最近一個有值的收盤價（不限前一個交易日，除權息日也一樣），成交量照 FinLab 的值。這種成員每個交易日都有，成交股數多半不足一張。共用的五表 bundle raw 保留原始空值，並在 `close.previous` 記下所用的收盤價與其日期 |
| `member_unavailable` | Provider 回應本身正常，但只有該成員不能使用，或 provider 明確表示只有該檔不能取得（例如 FMP 方案不含該指數，`FailureKind.MEMBER`）。只擋下該檔，不重試、不重新下載共用表或報表、不結束這一輪；Backend 記為 blocked，細分原因看 `full_work_diagnostic.category` 的 `member:<code>`：<br>FinLab：部分價格欄位空值、價格全空且成交量大於 0 卻沒有任何較早的收盤價、OHLC 越界、成交量非整數（`source_error`），或表中還沒有這個代號，例如剛上市（`member:missing_symbol`，`empty_response`）。<br>Twelve Data：回應屬於同代號的另一個掛牌，也就是幣別與凍結 release 成員不同、商品類型不在允許的股票類型內，或指定交易所／MIC 時回應的交易所／MIC 不符（`member:identity_mismatch`，`source_error`）。例如 2026-12-07 剛在 Nasdaq 上市的 TSGB，Twelve Data 回的是倫敦交易所的同代號 ETF；該檔的日線值不能用：開盤或收盤落在最高、最低之外，或最高低於最低（`member:ohlc_bounds`）、價格不是數字（`member:non_numeric`）、不是有限值（`member:non_finite`）、為負（`member:negative`）、成交量非整數（`member:volume_not_integer`），都記 `source_error`。回應格式本身的錯誤（status、meta、日期格式等）可能影響所有成員，依 `retry_exhausted` 的規則：該檔扣額度、其他成員照常抓，連續 3 檔才結束這一輪。<br>TAIFEX：該列沒有任何觀測值（`member:no_observation`，`source_error`）；plan 凍結的是同一交易日的 dated universe，而當日報表沒有該 contract／session（`member:missing_contract`，`empty_response`）。#307 之前以較舊 universe 凍結的 plan 缺 contract 時，可能是 universe 落後於轉倉，以一般 `source_error` 扣該檔額度並重試，同一輪其他 contract 照常交付 |

FinLab 抓表失敗時，`full_work_diagnostic.category` 記為 `finlab_sdk:<code>`，Fetcher 另輸出一行
`{"finlab_sdk_failure": {"dataset", "code"}}`。`code` 是有界的失敗類別，不含 FinLab 的原始訊息、token 或憑證內容：

| code | 意思 | 來源 |
| --- | --- | --- |
| `auth` | FinLab API 回覆 token 無效或帳號不存在；或 SDK 選到的身分不是設定的 API token | 子程序判斷：SDK 的認證例外，或 SDK 試圖開啟登入（子程序一律拒絕） |
| `quota` | FinLab API 回覆當日用量已達上限 | 子程序依 SDK 的配額例外型別判斷 |
| `sdk_contract` | 安裝的 SDK 缺少子程序依賴的名稱，不是審核過的版本 | 子程序在要求授權與任何網路請求之前檢查；不重試，work 直接結束 |
| `network` | 連線失敗、被重設、TLS 或 DNS 錯誤 | 子程序依例外型別判斷 |
| `timeout` | 單一請求逾時 | 同上 |
| `bad_response` | 回應不是合法的 JSON | 同上 |
| `memory` | 子程序記憶體不足（Python `MemoryError`） | 同上 |
| `os_error` | 其他作業系統錯誤，例如寫入 SDK cache 失敗 | 同上 |
| `sdk_error` | 以上都不是 | 同上 |
| `killed` | 子程序被 signal 終止，例如 OOM kill | 父程序依結束狀態判斷 |
| `crashed` | 子程序沒有回覆就結束 | 同上 |
| `process_timeout` | 子程序在整體時限內沒有回覆 | 父程序 |
| `dispatch_expired` | 授權在實際呼叫 SDK 前已過期，沒有呼叫。盤中分區在子程序開始任何 FinLab 請求前檢查授權，所以同一個分區立刻重新授權再抓，最多 3 次，每次重抓輸出一行 `{"finlab_dispatch_retry": {"dataset", "attempt"}}`；3 次都過期才算這一檔失敗。授權不會跨過核發當下的那一分鐘，整分前一刻拿到的授權可能在送到子程序時就過期（2026-12-07 production 逐筆月份回補 7 次中有 6 次在整分後約 2 秒） | 父程序 |
| `account_quota`、`acquisition` | 本機帳號 governor 的額度等待，或取得授權時失敗 | 父程序 |

FactSet 的子程序也會回報同一套類別（沒有 `auth`、`quota` 的 API 判斷），但目前只有 FinLab 把它寫進 diagnostic 與 log。

### FinLab 日 K 只取最終版

FinLab 的價格表每天台北 15:32、16:32、18:32、21:32 各更新一次，目錄標示 18:32 那次之後才是最終值
（`final_after`）。較早的版本還沒有當天的鉅額交易成交量；2026-11-16 到 11-19 每天有 14 到 48 檔的成交量在 18:32
後變大，價格不變（#597）。

- Fetcher 每次取表後讀 SDK 快取檔的時間，也就是 FinLab 的發布時間（SDK 下載或確認版本時把檔案時間設成發布時間）。
  早於目標交易日台北 18:32 的表當成「尚未發布」，走上面的發布等待，15 分鐘後再試，並輸出一行
  `{"finlab_target_not_final": {"dataset", "target_date", "published_at"}}`。五張表依序取，第一張就不是最終版時不取其餘四張。
- FinLab 每次排程更新都會刷新發布時間，內容沒變也一樣，所以沒有任何改值的日子也會在 18:32 那次之後通過。
  2026-11-16 到 11-26 的版本都在 18:48–18:54 出現；11-13 以前的第二版在 21:32 那次（21:48–21:53）才出現。
- 日 K 排程是台北 19:30（2026-11-26 起，原本 18:00）：一般日子第一次嘗試就拿到最終版，不再每天白等三輪。
- 到台北 22:15 仍不是最終版（18:32 與 21:32 兩次都沒有發布）時照樣取表，並輸出一行
  `{"finlab_final_publication_missing": {...}}`，欄位相同。日 K 的發布等待持續到完成期限前 30 分鐘（隔日 01:00），
  所以 22:15 之後一定還有一輪。這種日子的成交量可能偏小，隔天的改值偵測會列出來。
- 補抓過去的日期與 historical 回補讀到的表，發布時間都晚於該日 18:32，不受影響。
- 等待期間日 K 的重試排到佇列尾端。四條盤中 feed 在自己的 `intraday` 執行線（#691），不和日 K 共用佇列，
  盤中工作不會插在日 K 前面；盤中排程暫時維持 19:35。

### FinLab 事後改值的偵測

FinLab 日 K 每天取表時，表裡本來就有前幾個交易日的資料。Fetcher 拿前一個交易日現在的值，和當初交付的結果比對，
每個 dataset 每天輸出一行 `{"finlab_revision_check": {...}}`。這只是偵測：不改交付規則，不多呼叫 FinLab，比對
失敗也不影響當天的交付。

| 欄位 | 意思 |
| --- | --- |
| `trade_date`、`previous_date` | 當天，與表中當天之前最新的交易日 |
| `target_valued`、`previous_valued_now`、`target_to_previous` | 當天與前一交易日收盤價有值的檔數（今天的成員），以及兩者的比例；日後判斷是否需要完整度門檻用 |
| `compared`、`previous_valued_delivered` | 比對的成員數，以及當初交付時有資料的檔數 |
| `delivered_changed` | 當初交付的成員，開高低收或成交量現在不同（價格全空、以較早收盤價補值交付的成員只比成交量） |
| `no_trade_now_valued` | 當初記為無成交的成員現在有值 |
| `delivered_now_empty` | 當初交付的成員現在四個價格全空、成交量為空或 0 |
| `delivered_now_missing` | 當初交付的成員現在不在表裡 |

- 只輸出檔數與日期，不含任何價格或成交量。
- 當初交付的結果取自 Fetcher 本機的 checkpoint，只保留到工作結束後 7 天。前一交易日的計劃不在本機時（例如從沒在這個環境跑過），比對欄位是 `null`，只剩檔數與比例。
- 取表若是從 journal 重播（重試已取過的表），就沒有可比對的資料，那天不輸出這一行。
- 後四個欄位任一大於 0 時，另外輸出一行 `{"finlab_revision_detected": {...}}`，內容相同，給 log 告警使用。CloudWatch 的告警規則尚未設定。

FinLab daily 的抓表失敗是整個 cohort 共用的失敗，不記在任何成員身上（不回報 `source_error`、不扣成員的嘗試次數）：

| 類別 | 處理 |
| --- | --- |
| `auth`、設定錯誤（缺 token 等） | 重試沒有用：work 立刻以 `failed`／`DAILY_PROVIDER_REJECTED` 結束 |
| `quota` | 整個 plan 等 30 分鐘後重試，結算為 `retry`／`DAILY_PROVIDER_UNAVAILABLE` |
| 其他（`network`、`timeout`、`killed`、表格無法通過驗證等） | 整個 plan 等 5 分鐘後重試，同上 |

抓表失敗會一直重試到 plan 凍結的完成期限（`deadline_at`，排程後 6 小時），到期仍未成功時，work 以
`failed`／`DAILY_PROVIDER_OUTAGE_EXHAUSTED` 結束。所有 provider 的 outage 都用這個期限，不再有各自的固定時數。Work 結束後成員仍是 pending，
缺漏以 historical 回補。「目標日期尚未發布」不屬於這裡，仍走上面的發布等待。Historical 的抓表失敗本來就以日期為單位重試
（每個日期最多 5 次），沒有改變。TAIFEX 的報表 outage 同樣到完成期限為止，但只延後當下那個成員，不讓整個 plan 一起等待。

### 凍結計畫的人工休市更正

現有版本沒有更正凍結決策的專用休市處置或告警 acknowledgement API。只將 `missing_delivery_alert`
設為 resolved，monitor 仍會依既有 planned 決策重開。永久結清需要更正每日決策，屬於
凍結規則的人工例外，必須先取得對「修改原決策、原值完整另存稽核」的明確授權，不能因
日曆／政策更新便自動套用，也不能以偽造 no_data 或將 blocked 改成成功替代。

操作限定明確的 environment、provider、dataset、profile、日期、plan ID 與 alert ID，先 dry-run：
核對 AWS／DB 身分、原 plan／decision fingerprints、原與目前日曆皆休市、目前休市略過已啟用，
並確認沒有 accepted run、prepared body、receipt、有效 lease 或在途抓取。若已有交付證據，
停止套用此流程，另行判定。保留 checkpoint 的 manual／attempts，不刪除或重置 SQLite。

同一 DB transaction 為每筆新增 `admin_audit_event`，保存操作身分、理由、operation ID、
完整原 decision／plan／parts／members／alert／first date／control、目前日曆與 before／after
SHA-256，再將 decision 改為 `skipped_calendar`、`plan_id=NULL`，並結清對應 alert。
原 `created_at` 保留；新 snapshot 使用 `snapshot_origin=manual_calendar_repair`，標明
`corrected_at`、`original_plan_id`、`audit_event_id` 與 operation ID。原 planned 決策全文由
該 audit 保存，原 plan／part／member、expected、blocked、first dates 與 control revision 不變。
任何檢查失敗應整批 rollback；重跑同一 operation ID 只核對已完成結果，不能重複建立 audit。

後驗應跨至少兩次自然 monitor scan，核對告警不重開、audit hashes 與前後資料一致，並確認
其他日期／profiles 的告警仍正常。daily 回合在新抓取前會查詢 calendar status（見上節），但不會自動更正 decision；既有 checkpoint 的
manual 狀態仍保留，不應重置後直接重跑舊 plan。如需撤回，以新 operation ID 和新 audit
在單一交易恢復原 decision／alert，先核對目前狀態；不得刪除原 repair audit。

#### 同步交付計畫的活動資料

交付計畫沒有可手動改為 skipped 的 status 欄位；API 直接依成員計算完整性。保留舊計畫時，
畫面會同時出現 incomplete 舊計畫及 skipped_calendar 決策。若不部署新版本而要消除這項
重複，必須另取得「完整封存後刪除活動計畫／parts／members／checkpoint」的明確授權。
不得清空成員後把空計畫算成功，或只刪 Backend 而留下 Fetcher 的舊 plan 參照。

先核對原決策更正 audit、無 ingestion run／其他外鍵交付引用，以及 checkpoint 無 prepared
body／receipt／有效 lease。完整保存每個 plan、part、member、目前 decision／alert 及 SQLite
plan／work 原文，包括 BLOB bytes、前後 fingerprints、原修復 audit 連結與操作身分。
在 `calendar_plan_archive_prepare` audit 已 commit 後，才可移除指定活動資料。
PostgreSQL 依 members → parts → plans 在同一交易刪除；SQLite 依 work → plan 在同一交易
刪除。兩者不能共用 transaction，須以持久化階段紀錄協調；任何一側失敗，先核對實際 commit
狀態，再恢復 checkpoint 或完成已提交的一側。兩側一致後才能恢復 runtime，不刪除 prepare audit。

僅 pause 仍會保留程序中的舊 plan 參照，移除活動計畫須安排 runtime 靜止與恢復驗收，不能以 DB／SQLite
交易已完成便假設舊程序可無中斷繼續。如需還原，須在 runtime 靜止時從 prepare audit 先恢復 Backend
plans → parts → members，再恢復 SQLite plans → work，核對原文與 hashes，並新增復原 audit；已更正的
skipped_calendar 決策不隨計畫還原自動改回 planned。

## 平台限制與用量

平台配額只採用以下已確認限制；未公布的維度不新增數值配額、預算或啟動門檻。

| Provider | 適用限制 | 用量核對與超限處理 |
| --- | --- | --- |
| Twelve Data | 1597 API credits／分鐘 | Durable governor 依 1597／分鐘平均 pacing，分鐘與日窗口以 credits（一次 batch 的 symbol 數）計；HTTP 429 與 HTTP 200 payload code 429 均寫入 60 秒帳號 cooldown 後等待／重試。實際帳號用量以 readiness probe 的 `/api_usage` 人工核對；每日路徑尚未讀取 response credit headers |
| FinLab | 5000 MB／日 | 以 SDK API 回傳的 `quota`／`limit_size` 核對帳號累計用量，達限後等待平台重置。API 隨每次取表回報的當日用量（`quota`／`limit_size`）會記錄下來：Fetcher log 的 `{"finlab_quota": {"dataset", "used_mb", "limit_mb"}}`（API 有回報這次取表計費的位元組數時另帶 `billed_bytes`，是該次更新與整表下載的合計），以及帳號 governor SQLite 的 `acquisition_usage`（`bytes`／`limit_bytes`／`remaining_bytes`，與該次取表的 `acquisition_intent` 同一個 `operation_id`）。SDK 直接讀本機 cache、沒有向 API 發出請求時不會有紀錄。盤中四條 feed 每個代號只下載分區，不取表，API 不回報用量；因此每一輪（第一輪與每次無資料重試）結算前另讀一次帳號用量，以同樣的 `finlab_quota` 與 `acquisition_usage` 記錄，`dataset` 是該 feed 的 dataset key，前後兩筆相減即是該輪用量。這次讀取是一個本機版本日期為現在的 metadata 請求（`price:收盤價.recent`），FinLab 不給下載網址、不扣配額（staging 2026-11-18 連續五次讀到相同用量）；讀取失敗只輸出 `{"finlab_quota_unavailable": {"dataset", "code"}}`，不影響這一輪（#601）。一輪在接收關閉後才被重啟的 consumer 接回（例如 control 停止後部署或重啟）只剩交付與結算，不能再取得抓取授權，所以不讀用量，也不留這兩行 |
| TAIFEX | OpenAPI 不需帳號，未公布明確 requests／bytes 數值上限 | 以 HTTP 429 作為觸及平台上限的訊號，依 `Retry-After` 或既有 backoff 等待／重試，不自行設定 provider 配額數值 |

FMP、TWSE 與 TPEx 依 catalog `platform_limits.requests_per_minute`（300／10／30）pacing（TWSE 的依據見下方
「速率與存取」）；FactSet 與 HKEX 未設數值請求配額。

Twelve Data daily 以同一 frozen part 為單位共用 provider 請求：part 中第一個需要抓取的成員，把同 part
後續仍需抓取的成員（已 mapping、沒有 prepared body、eligible：無 lease、退避或未到的 no-data 重試輪）
一起以逗號 `symbol` 發一次 `/time_series`，最多 50 個、每 symbol 1 credit；mapping gap 與已完成成員不加入、
不計費。回應必須正好以要求的 symbol 為 key，缺少或多出任何 key 即整批失敗；一次只有一個 symbol 時沿用
單檔請求。整批回應只存一個 R2 raw object，作為它所服務每個成員的 lineage；每個成員再由自己的項目建出
request，照常逐檔 prepare／ingest／receipt。單一 symbol 的錯誤（例如 `no_data`、404）只讓該成員走原本的
member 失敗、no-data 重試輪與 breaker；整批錯誤（例如 429）由觸發的成員承擔。Journal 只有在每個 symbol
都已有目標日資料時才允許重播該 batch，重試輪因此會重新詢問；未取用的項目最多保留 300 秒。
實測（2026-11-11）：回應以 symbol 為 key，錯誤項為 `{code, message, meta, status:"error"}`，其 `meta.symbol`
為整串清單；無效代號也計費（`api-credits-request` 等於 symbol 數）。

Twelve Data credits 計算見[官方說明](https://support.twelvedata.com/en/articles/5615854-credits)；TAIFEX 平台與 endpoint
定義見[官方 OpenAPI](https://openapi.taifex.com.tw/)及[Swagger schema](https://openapi.taifex.com.tw/swagger.json)。
TAIFEX 429 的等待策略採用現行 runtime 的 rate-limit handling。

每個 provider 安裝 `findb-full-market-*` 與 `findb-historical-*` 兩個 consumers，FinLab 另有盤中執行線的
`findb-full-market-intraday-finlab` 與 `findb-historical-intraday-finlab`，FMP 另有美股執行線的
`findb-full-market-equity-fmp` 與 `findb-historical-equity-fmp`（共二十個），使用獨立 container／checkpoint names。
Installed consumers 的用量與 cooldown 由 durable governor 保存，process restart 不清除帳號已用量。
FinDB internal Source API 的 2400 RPM 為內部服務設定，與 provider 的平台配額分開。
Payload／R2 object／解壓縮／IPC bounds 屬於傳輸與資料處理保護，不列為額外 provider 配額證據。

Raw R2 以內容雜湊決定 immutable object key，使用 `If-None-Match: *` 建立，避免重試覆寫
已鎖定物件。409／412 不直接視為成功；必須在同一 bucket/key 讀回完整且有大小上限的 bytes，
核對長度、內容、content type 與 provider/dataset/symbol/SHA-256 metadata 後才可重用。
讀取失敗或內容不一致仍阻擋交付，查無物件的競態可重試；不移除 bucket lock 或刪除物件。
Twelve Data 的 catalogue 以 Nasdaq MIC 規則比對：`XNCM`、`XNGS`、`XNMS` 對應官方 `XNAS`。
目錄的交易所常落後於實際轉板，因此不要求一致：同交易所優先；沒有時，其他交易所只有一筆同幣別
商品且公司名稱相符才 mapped。同代號在其他交易所可能是無關的公司，名稱不符維持 mapping gap。
成員保留官方交易所；日資料回應僅核對幣別與 frozen universe 相符，原始回應不改寫。
同一代號在 Twelve Data 有多筆上市紀錄時，不帶 MIC 的請求可能解析到沒有行情的那筆（WCCB：目錄另有一筆
country 空白的 `XNAS`，請求回 `No data is available`；指定 `mic_code=XNCM` 才有資料，#593）。
`us_equity_eod` 的 XNAS 成員在單檔或 batch 回 `no_data`／`not_found` 時，Fetcher 讀 Twelve Data 公開的
Nasdaq 目錄（`https://api.twelvedata.com/stocks?exchange=NASDAQ`，不帶 key、原始內容存入 raw；讀到後 6 小時、
讀不到時 10 分鐘內不再讀）；該代號在目錄有多個 MIC、且恰好一筆是 country 為 United States 的 Nasdaq 板別
（`XNCM`、`XNGS`、`XNMS`）時，以該 `mic_code` 單獨再請求一次（1 credit，journal 名稱
`twelve_daily_listing`），回應的 `meta.mic_code` 必須等於要求的 MIC。其他成員維持原回答；目錄讀不到時也一樣，
配額等待照常延後。Daily 與逐成員 historical 都適用，所以回補舊日期不需改名單。
美股 universe 只含普通股、REIT、ADR，以及以普通單位交易的上市合夥與礦權信託：目錄 `type` 為
`Common Stock`、`REIT`、`American Depositary Receipt`、`Depositary Receipt`、`Limited Partnership`、`Trust`
才可 mapped（2026-11-22 起，#629；官方名單本來就把 EPD、SPH、SBR 等列為普通股，當時有 12 檔因型別而成為
mapping gap，抽查 Twelve Data 日線的型別、交易所與價格皆正確），官方名稱未標明股類的成員由此
`type` 決定分類。範圍外不列入 expected：名稱為 right、unit、warrant、特別股或債券類的官方成員，
目錄 `type` 為 `Preferred Stock`、`Warrant`、`Right`、`Unit`、`Exchange-Traded Note` 的成員，
以及名稱標示 fund、closed-end、trust 或 beneficial interest 且不在 Twelve Data 美股目錄的封閉式
基金與信託。其餘無法對應的成員（目錄無此商品、公司名稱不符）維持 mapping gap；同代號在 OTC 或目錄
留著的舊公司不會用代號直接請求，避免把另一家公司的資料寫成官方成員的資料。
Twelve Data universe refresh 只抓取 Source 當次授權的美國 country catalogue，不下載全球
`/stocks` 目錄，也不再抓取香港 catalogue 或 HKEX 名單（港股屬 FMP）。每個市場各自經過
dataset-bound fresh authorization 與 account governor；回應大小上限維持不變，Raw 與 evidence URL
按市場分開。API key 只以 `Authorization: apikey …` header 傳送，不出現在 request URL、evidence URL
或例外訊息。

### Twelve Data 日資料與失敗分類

2026-12 起美股每日抓取改由 FMP 執行（見「美股日線：FMP 為主、Twelve Data 補缺」），Twelve Data 只跑回補。
本節與上一節的請求方式、失敗分類、Nasdaq 目錄重試與停牌證據在回補仍然適用；每日流程、名單更新與 Twelve Data
目錄的型別判斷只用在切換前的日期，程式在 production 穩定後移除。FMP 的名單只用 Nasdaq 兩份官方清單與名稱規則，
沒有 Twelve Data 目錄的型別可以再縮小範圍。

日資料以 `/time_series`、`interval=1day`、`adjust=none` 抓取當日；canonical 為實際成交價，
拆股／股利不在行情中預先調整（見 [ingress contract](../architecture/ingress_contracts.md#market_eodv1)）。
Twelve Data 對查無資料、代號錯誤等情況回傳 HTTP 200 加 payload `status=error`，或直接回傳 HTTP
4xx／5xx。Fetcher 依 HTTP status、payload `code` 與固定訊息族群分類，只保存分類與數字代碼，
不保存 provider 原文：

| 分類 | 判定 | 處理 |
| --- | --- | --- |
| `rate_limited` | HTTP 429 或 payload code 429 | 已派送；寫入帳號 cooldown，回報 `rate_limited` |
| `transport`／`server_error` | 無 HTTP 回應、5xx | 回報 `source_error`，依原 failure budget 重試 |
| `auth_failed`／`plan_restricted` | 401／403 | 回報 `source_error`；需人工核對金鑰與方案權限 |
| `no_data` | 400 且訊息為 `No data is available…` | 回報 `source_error`；不視為 `no_data` 證據（供應商缺資料不等於交易所無成交） |
| `invalid_symbol`／`not_found`／`bad_request` | 其他 400、404 | 回報 `source_error`；需核對 mapping |
| `response_too_large`／`malformed_response` | 超出回應上限、非 JSON、非 `ok` | 回報 `source_error` |

#### 價格基準切換與舊回應快取

Provider-work journal 的 Twelve Data 日資料快取（`work_response` 的 `twelve_daily:*`、
`twelve_daily_batch:*`、`twelve_daily_listing:*`）以價格基準 `adjust-none-v1` 作為 key 的一部分，
只重播同一基準保存的回應。基準在 2026-10-31（#381）加入；更早保存、沒有基準的回應只可能留在
fetcher-v0.1.51 之前的主機共用 journal。該檔已退役（見
[已結案工作的本機保留](data_maintenance.md#已結案工作的本機保留)），Fetcher 不再辨識或另行處理這類回應（#879）。

Full daily 成員迴圈（`_deliver_plan`）中以下失敗會附加一列到 Fetcher SQLite
`full_work_diagnostic`（work key、分類、HTTP status、provider code、是否已派送、時間）：
Twelve Data provider 錯誤（上表分類）、已派送的 quota 失敗（`quota_blocked`），以及其他 provider 的
未分類例外（`exception:<類別名稱>`）。
Source 4xx 拒收、mapping gap、normalization 失敗、acquisition 停止／時間窗關閉、FinLab 尚未發布
與 FactSet 專用交付路徑不寫診斷，仍以既有 `full_work.reason` 與 Source outcome 追溯。診斷在
Source 回報之後以 best effort 寫入，寫入失敗不影響回報。

Historical 日期延後重試（failure code `DEFERRED`）時，Fetcher 把同一組欄位寫進該次 attempt 的
`proof.deferral`：`reason` 是延後原因（`provider_retry` 供應商失敗、`provider_quota_wait`／
`evidence_quota_wait` 配額等待、`source_unavailable` Source 暫時無法使用、`normalization_pending`
等待 normalization 超過 30 秒、`round_closed`、`acquisition_suspended`、`heartbeat_unavailable`、
`lease_boundary`，舊 Fetcher 或未分類為 `deferred`），供應商失敗另附 `category`、`http_status`、
`provider_code` 與 `dispatched`。例如 TWSE 擋下請求會記成
`{"reason": "provider_retry", "category": "blocked", "http_status": 403}`，逾時或連線失敗是
`category: "transport"` 且沒有 HTTP status。欄位與 `full_work_diagnostic` 相同規則，不保存供應商訊息
或回應內容；Backend settle 驗證格式，不符時回 `PROVIDER_WORK_INVALID_PROOF`。Admin
`/provider-work` 的 `last_failure_detail` 回傳與 `last_failure_code` 同一次 attempt 的
`proof.deferral`，Dashboard 顯示為「最近實際失敗：DEFERRED（provider_retry · blocked · HTTP 403）」。
整月盤中回補每 200 檔讓出執行線時也記成 `DEFERRED`（`reason: "month_yield"`），這是排程輪替而不是失敗，
不列為最近實際失敗；之前有真正失敗時仍顯示那一次。
`--health` 輸出的 `source_error_diagnostics` 為未完成成員最新分類的計數。歷史紀錄只會新增，
不改寫 `full_work`、prepared bytes、receipts 或 failure budget。

Source 的 `POST /api/v1/source/universes` 與 `POST /api/v1/source/provider-work/{id}/manifest`
使用 16 MiB nginx 與 Backend Content-Length 上限：前者容納完整市場成員，後者由 Fetcher 一次凍結
整份 cohort，沒有分頁或分塊協定。其餘 Source 端點維持 1 MiB nginx 上限及原有
`SOURCE_MAX_PAYLOAD_BYTES` Backend 限制（預設 1,000,000 bytes）。nginx 同時限制 chunked
body 的實際大小。Manifest location 必須巢狀放在 `^~ /api/v1/source/` 內，因為 `^~` 會停止
server 層的 regex 比對；兩個放寬端點都使用相同 IP allowlist、proxy 與 Backend Source 認證，
仍驗證 dataset scope、最多 30,000 個成員與 evidence；上限不是略過驗證的權限。
中途停機、撤銷某市場權限或任一回應失敗時，不提交部分 catalogue evidence。

這些程式保護不等於 native 驗收通過。驗收仍須包含真正 locked object 的重複寫入、各現役 feed
的非零 canonical／Serve 證據，以及 plan、run 與 R2 bytes 的對應。

## 治理資料明確需求

啟動必要治理資料只包含 published baseline，其餘診斷／部署資料不列為啟動前提：

| 資料 | 必備內容 | 驗收方式 |
| --- | --- | --- |
| Published baseline | 每 provider／dataset 的 release ID、effective date、完整官方成員／provider mapping、來源 URL／SHA256 與不可變原始資料參考、member count／SHA256、Owner publication timestamp／audit | 同 provider／dataset、status=`published`、effective date 不晚於當地今天。首份發布提供 `evidence_note` 與 `first_baseline_approved=true`；重大成員異動仍遵循既有 publish 規則 |

TAIFEX baseline 成員保留 TX／MTX／TMF／TE／TF、實際月／週到期 contract code／month 與
regular／after_hours sessions，排除價差與 continuous futures。官方成員與 mapping gaps 保留，
不能刪除缺口來宣稱完整。Owner 發布與 start audit 是既有操作紀錄，不新增 receipt／enrollment
等外部啟動核准步驟。

TAIFEX 新的 daily plan 必須使用與 trade date 相同日期的 published universe。
Source 先處理既有凍結計畫與依日曆政策略過的日期，再檢查目錄日期；需要更新時回傳
`409` 與固定 `taifex_dated_universe_required` code。Fetcher 此時才取得該日官方報表，
latest 日期不符時使用 TX／MTX／TMF／TE／TF 分產品歷史報表，透過原有 R2、governor
及 Source publication 流程建立目錄，再建立計畫。不能由過期週契約猜測 no_data。
官方歷史報表先發布盤後列、稍後才有一般時段列；沒有任何一般時段列的報表視同尚未發布，
與空報表同樣保留 date prerequisite 重試，不寫入 durable response。官方來源行為見
[TAIFEX 期貨日行情](taifex.md)。
日常 cycle 不先執行 TAIFEX latest 目錄更新；明確的 maintenance refresh 仍可使用。
報表尚未可用或目錄等待發布時，在 Full checkpoint 保存日期、原因與一小時後的
重試時間，provider-work `retry_at` 亦使用相同剩餘延遲，不再每 60 秒重新 claim；CLI health 的
`date_prerequisites` 可查詢，其他已凍結日期繼續補抓。
交付截止後若同日 candidate 仍未發布，missing-delivery alert 以
`DATED_UNIVERSE_PENDING` 區別一般資料缺漏；Dashboard「Universe 名單」或 Admin
`GET /admin/universes?status=candidate` 可列出候選，`GET /admin/universes/{release_id}/diff`
可唯讀核對相對最近 published release 的成員差異。這些入口不會自動發布或改寫 plan。
HTTP、認證、配額、cooldown 與 R2 故障仍中止本輪，不冒充日期略過。
既有計畫、成員與 terminal work 不受新日期限制影響。

一般股票 universe 的自動發布使用 2% 變更門檻，不另設絕對筆數上限；異動比例超過時保留 candidate，
由 Owner 附 exception approval 發布。Owner 也可以在 Dashboard「Universe 名單」手動更新名單，手動更新
等同核准：

- Backend 排入一筆 maintenance work（stable key `maintenance:<dataset>:manual:<id>`，scope 帶 `manual_refresh`），
  Fetcher 依佇列順序執行。這筆 work 執行期間送出的名單直接發布，不受 2% 門檻限制；尚無 baseline 時成為
  第一份 baseline。當天已有內容相同、停在 candidate 的名單時，發布的就是那一份。
- `published_by` 記為提出要求的 Owner，`approval_note` 帶 work ID 與 Owner 填寫的原因；要求與發布各留一筆
  admin audit。
- 核准只在這筆 work 持有該 provider 的 owner 期間有效：排入但尚未執行、已結束，或排程自己排入的名單更新，
  都照原本的門檻判定。Source API 拒絕帶 `manual_refresh` 的 enqueue，Fetcher 無法自行取得核准。
- Control 停止時也會執行：maintenance 不要求 control 是 running，只需要該 provider 的 Fetcher 在運作。
- 同一個 dataset 同時只能有一筆未結束的手動更新。TAIFEX 的名單由每日報表產生，不提供手動更新。

TAIFEX 到期換倉另使用
fail-closed 結構規則：只接受 TX／MTX／TMF／TE／TF、合法月／週契約、regular／after_hours、
相同產品集合、每產品最多一個月契約及一個週契約向前替換，且當期契約不得早於 effective month；
共同契約可依官方報表增加 session，但不得移除既有 session。兩種規則的比較基準皆為 effective date
不晚於提交日期的最新 published release；較晚日期已發布時，重試的較早日期不以後者判定。
提交日期早於所有 published release 時，才以最新一份比較。產品、mapping、交易所、幣別、
分類、session 縮減或月份倒退均保留 candidate 等待人工審查。Release 同時保存
完整 `member_sha256` 與排除逐次 `raw_evidence_ref` 的 semantic digest；同日期、同語意的報表重抓
回傳既有 release，不再因 R2 evidence reference 不同產生重複 candidate。兩種 digest 的成員順序
一律使用 application 的 Python 字串排序，不依賴 PostgreSQL collation。

舊版已留下的 TAIFEX candidate 先以新版 Backend image 預覽，再明確套用；工具逐日只選最新
candidate，驗證完整與 semantic digest，並依前一份 published release 重新執行相同結構規則。
重複 candidate 保留為不可變 audit，已有同日 published release 時不再變更：

```bash
docker exec findb-ingest python scripts/reconcile_taifex_rollover.py \
  --deployment-target staging
docker exec findb-ingest python scripts/reconcile_taifex_rollover.py \
  --deployment-target staging --apply
```

預覽結果僅有 `would_publish` 才可執行 apply；`manual_review` 以 exit code 3 阻擋自動處理。
套用後維持原 daily plan 不變，queue 下次 claim 會重新取得該日 exact-date published release 並
建立 frozen plan。production 必須改用 `--deployment-target production`，且不得把 staging 輸出
當作 production 核准。

各 feed 的 baseline 對應如下，每個 dataset 都需要自己的 immutable release：

| Provider | Dataset | Calendar market |
| --- | --- | --- |
| FMP | `hk_equity_fmp_eod` | HK |
| FinLab | `tw_equity_eod`、`tw_etf_eod` | TW |
| FinLab（盤中） | `tw_equity_bar_1m`、`tw_etf_bar_1m`、`tw_equity_tick`、`tw_etf_tick` | TW |
| TAIFEX | `tw_futures_eod` | TAIFEX |
| HKEX | `hk_equity_official_eod`、`hk_index_constituents`、`hk_index_changes` | HK |
| FMP | `hk_index_eod` | HK |
| FMP | `us_index_eod`、`us_dollar_index_eod`、`us_equity_fmp_eod`、`us_corporate_action` | US |
| TWSE | `tw_twse_index_eod`、`tw_twse_institutional_summary`、`tw_twse_institutional_stock` | TW |
| TPEx | `tw_tpex_index_eod`、`tw_tpex_institutional_summary`、`tw_tpex_institutional_stock` | TW |

只走回補的 `us_equity_eod` 借用 FMP 同日 plan 的 release（見「美股日線：FMP 為主、Twelve Data 補缺」）。

### FinLab 盤中 feed

四條盤中 feed 是 1 分 K 與逐筆成交，股票與 ETF 各一條，契約為 `intraday_partition.v1`：每個（標的、交易日）
一筆交付（整月大量回補使用 v2），資料存 Canonical R2（見 [盤中儲存](../architecture/intraday_storage.md)）。
Production 每日執行四條 feed，Serve 查詢見
[API 使用說明](../api/api_usage_guide.md#盤中資料)；FinLab 盤中資料的實測與設計理由見
[盤中儲存](../architecture/intraday_storage.md#finlab-的盤中資料)。

- **啟用**：四個 dataset 由 migration 建立，和其他 dataset 一樣是啟用狀態（系統沒有「啟用 dataset」的操作；
  未啟用的 dataset 會讓排程列顯示設定錯誤，交付也會被拒收）。部署不會開始抓取：dataset 沒有 baseline 就不會
  被納入，而第一份 baseline 只能由 Owner 在 Dashboard 的名單頁手動更新產生，排程的名單更新只處理已納入的
  dataset。control 啟動時凍結當下可用的 dataset，所以在 control 執行中才有 baseline 的 dataset，要停止再啟動
  control 才會納入。
- **名單**：沿用台股日 K 的官方名單（TWSE／TPEx）。FinLab 沒有盤中標的清單，而且會提供日 K 價格表還沒有的
  標的（例如新上市），所以每個已分類的成員都會嘗試，不查 FinLab 的目錄。官方名單上但公司名單還沒有的普通股
  （`classification_gap`，常見於新上市或轉上櫃的第一天）是例外：名單更新時只對這些成員查一次 FinLab 日 K
  價格表，有該代碼就是 mapped，和日 K 的規則相同；價格表沒有或查詢失敗就維持 gap（#767）。這次查詢的表存成
  該 dataset 的 `price-close` 證據；帳號或額度錯誤時，名單更新照日 K 的規則停止。
- **排程**：台北 19:35，完成期限為隔日 01:35（開始後 6 小時）。四條盤中 feed 在 FinLab 的 `intraday`
  [執行線](../architecture/provider_work.md#權威範圍與排序)，由 `findb-full-market-intraday-finlab` 執行，有自己的
  佇列與 owner；日 K（19:30）、名單更新與 historical 在 `default`，由 `findb-full-market-finlab` 執行，不再排在
  4–6 小時的盤中工作後面。兩條 lane 共用 FinLab 帳號的額度、cooldown 與同一個 control：Owner 的 start／stop 同時
  作用於兩個 consumers。盤中請求用自己範圍的帳號鎖，不等日 K 的整表下載（#753，見
  [provider work](../architecture/provider_work.md) 的帳號鎖範圍）。盤中的時間暫時維持 19:35。
- **一次 2 檔**（#753）：同一 part 的下一個待抓成員（mapped、沒有 prepared、此刻 eligible）和本檔一起抓，
  一個 acquisition（一個 intent、計 2 次）、兩個重複使用的 SDK worker 同時跑；每個 worker 派送前照舊各自
  取得授權，兩次 checkpoint 輪流進行。下一檔的結果留在 Fetcher 記憶體（300 秒內有效），輪到它時照舊經過
  work fence 與授權後直接交付，raw 也在那時才存。只保留該檔自己的結果（分區、未就緒分區、單檔的
  `sdk_error`／`bad_response`／`os_error`）；帳號或 provider 層級的失敗（quota、auth、網路、子行程）只算在
  本檔，下一檔輪到時重新請求。沒有可一起抓的下一檔時只抓本檔。2026-11-27 staging 試驗：同一帳號 2 個並行，
  FinLab 沒有拒絕，回應只慢約 4%。FinLab 的 control 顯示的是該
  provider 最早的 feed 時間（19:30）；feeds 的時區不同時，以同一天換算成 UTC 的時刻比較。每條 lane 內，同一個交易日
  的工作依排程時間排入佇列；跨日補抓時仍是日期優先。
- **Historical**：以指定日期回補補缺口或指定代號，見下方「盤中回補」。

FinLab 對單一成員的回答與結果：

| FinLab 的回答 | 結果 |
| --- | --- |
| 該日分區已發布 | `data`。FinLab 的原始檔與轉成契約欄位的檔都存 Raw R2，Worker 寫入日檔與索引後才計為有資料 |
| 該日沒有成交（`no_trades`） | `no_data`，證據是 FinLab manifest 的該筆紀錄 |
| FinLab 尚未驗證該交易日 | 沒有標的可取：整輪等待發布，不記在任何成員身上 |
| 沒有該標的的分區，同日日 K 無成交，或 FinLab 當天沒有成交價 | `no_data`（`no_trade`），證據狀態為 `no_record`，佐證記在成員的結果歷史 |
| 沒有該標的的分區，同日日 K 有成交價或尚未有結果 | 只影響該成員：回報 `blocked`（`empty_response`）並保留有限次重試，其他成員繼續 |
| 該標的的請求失敗：`sdk_error`、`bad_response`、`os_error` | 只影響該成員：回報 `source_error` 並扣一次一般失敗額度，其他成員繼續；連續 3 檔這樣失敗才結束這一輪（與 `retry_exhausted` 同一規則，#747） |
| 該標的的請求遇到 `network`、`timeout`、`quota`、子程序失敗（`killed`、`crashed`、`process_timeout`）等 | provider 或帳號的問題，每一檔都會遇到：與日 K 抓表失敗相同，整個 plan 等待後重試，不記在成員身上 |

FinLab 對當天沒有整張成交的標的不產生分區，也不標示 `no_trades`；分區還在產生中時，回覆也一樣。兩者從
FinLab 的回覆分不出來，所以由 Source 對照同一個 provider 同一天的日 K 判定：

- 台股的開高低收只由整張成交產生，零股只增加成交股數。FinLab 當天沒有給成交價時，日 K 依上方 `source_proven_no_trade` 的規則以最近一個收盤價補值交付，所以 canonical 日 K 的開、高、低、收都等於前一筆日 K 的收盤價。
- 接受為無成交的條件：日 K 計劃中該成員為 `no_data`（`daily_no_data`），或同日 canonical 日 K 由同一個 provider 寫入，而且開高低收都等於前一筆日 K 的收盤價（`carried_close`，記下前一筆的日期）。
- 已經以 `blocked`（`empty_response`）結算的成員，plan 分類時也套用同樣的對照：符合上一點時算 `no_data`，成員的 `outcome`
  與 daily work 的結算都不改寫（#612 之前的舊規則只認成交量不足一張，零股加總超過一張的日子曾被記成受阻）。
  日 K 後來顯示沿用收盤價的 `empty_response` 也會同樣改算。
- 成交量不列入判定。2026-11-18、11-19 production 的實測：FinLab 日 K 有成交價的標的全部都有分區，沒有成交價的全部都沒有；被舊規則（成交量少於 1000 股）擋下的 4 檔次，都是零股合計超過 1000 股、FinLab 沒有給價格。反過來，有幾檔 ETF 成交不到 1000 股，FinLab 卻有價格，也有分區。
- 拒絕的情況（409，`no_data_not_corroborated`）：日 K 有成交價、價格與前一筆收盤不同、沒有更早的日 K、日 K 由其他來源寫入，或日 K 還沒有結果。Fetcher 收到這個拒絕就照舊回報 `blocked`，並在下一輪重試；日 K 之後有結果，下一輪會再判定一次。
- 已知的誤判風險：真的有整張成交、全天只有一個價格、又剛好等於前一日收盤的標的，如果它的分區在判定當下還沒產生，會被記為無成交。這種標的每天約 1–12 檔，但它們都有分區，兩天的實測中沒有遇到分區晚到。
- FinLab 的 manifest 把該日列為休市時不適用，照舊回報 `blocked`，這是日曆不一致，要人工處理。

**隔天回查**：無成交一旦記錄就不能修改，Fetcher 也不會再抓那個成員。為了發現「分區只是晚到、卻被記成無成交」，
每條盤中 feed 每天第一輪開始時，會對前一個交易日記為無成交的成員（不論依據是 FinLab 的 `no_trades`、
`daily_no_data` 或 `carried_close`）再問一次 FinLab 的 manifest：只問有沒有分區，不下載、不計配額，最多 100 檔。
結果輸出一行 `{"finlab_no_trade_recheck": {...}}`：

| 欄位 | 意思 |
| --- | --- |
| `trade_date` | 被回查的前一個交易日 |
| `no_trade_members`、`checked` | 前一交易日記為無成交的檔數，與實際回查的檔數 |
| `unanswered` | 分區還在產生中，或 FinLab 回查失敗（遇到失敗就停止當天的回查），沒有確定答案的檔數 |
| `now_published`、`symbols` | 現在已經有分區的檔數，與前 20 個代號 |

- `now_published` 大於 0 時另外輸出一行 `{"finlab_no_trade_partition_found": {...}}`，內容相同，給 log 告警使用（CloudWatch 告警規則尚未設定）。這些成員要人工回補。
- 只輸出 log，不改任何已交付的結果；回查失敗或 control 停止時就不輸出，不影響這一輪。
- 前一交易日的計劃取自 Fetcher 本機的 checkpoint（工作結束後保留 7 天），不在本機時不回查。

#### 盤中回補

四條盤中 feed 的 historical 為 `executable`、`dated_release`、每成員一次請求（#731）。逐日回補的窗口沿用預設
（production 366 天、staging 31 天）；2023-01-03 以來的歷史用[整月大量回補](#整月大量回補)。

- **執行線**：回補 work 排在 `intraday`，由 `findb-historical-intraday-finlab` 執行（見
  [部署](deployment.md#盤中執行線的回補-consumer)）。它與盤中 daily 共用 host lock 與 FIFO，一次只跑一個；
  日 K 與其他 FinLab 回補留在 `default`，不受影響。
- **成員**：每個日期照[日線的規則](#以-historical-回補-full-缺漏twelve-datafinlab)凍結名單，再依 request 選出要抓的成員，
  記在 binding 的 `selected`（request 的 `universe_snapshot.selection` 記模式）：
  - **缺口**（預設）：該日期在 `intraday_partition` 沒有索引列的成員，減去已知無成交的成員：同日 plan 已算
    `no_data` 的，以及之前回補證明的（FinLab `no_trades`，或日 K 佐證的無分區）。早於盤中 daily 的日期沒有 plan
    也沒有索引，缺口就是整份名單。
  - **代號清單**（`symbols`）：只抓這些代號，不論現在有沒有資料，用於隔天回查列出的
    `finlab_no_trade_partition_found` 代號（它們在 plan 上已是 `no_data`，缺口模式不會選到）。最多 200 個；
    任何日期名單都沒有的代號，建立時拒絕；同一個 `request_key` 帶不同清單回 409。
  - 盤中日期不能全部重抓（`member_scope: all` 建立回 422、預覽回 `full_refetch_unsupported`）：FinLab 發布後的
    盤中資料不會變，重抓只會花配額與時間。
  - 之後名單才補上的成員（例如 7869 在 2026-11-26）被選中時算一般成員，照樣回報逐成員結果。
  - 沒有成員可抓的日期，建立時就記為 `skipped_no_members`，不排入 provider work。
  - 預覽（`members`）是實際要抓的成員數。缺口以建立當下的 plan 為準：當天的盤中 daily 還沒結束時，會選到
    daily 還在抓的成員。

FinLab 對回補成員的回答與結果：

| FinLab 的回答 | 成員結果 |
| --- | --- |
| 分區已發布 | `data`；這次 run 寫入索引列，作為逐成員的寫入證據 |
| manifest 標示 `no_trades` | `no_data`，附 manifest 原始檔 |
| 沒有分區 | Fetcher 回報 `missing`（`no_source_row`）並附 manifest 原始檔；Source 完成時以 daily 相同的規則對照同日日 K（plan 成員為 `no_data`，或 canonical 日 K 由 FinLab 寫入且開高低收都等於前一筆收盤），成立就算無成交（記在結算 proof 的 `no_trade`），不成立維持 `missing`。過去日期的日 K 已定案，不再重判 |
| 單檔的 `sdk_error`、`bad_response`、`os_error`，或分區列在 manifest 但還沒建好 | 只重試該成員：其他成員照常抓，整輪結束後隔 10 秒再問，5 次用完記為 `missing`。連續 3 檔都是這類錯誤時，整個日期延後重試 |
| FinLab 尚未驗證該交易日、帳號／網路／額度問題 | 整個日期稍後重試，已完成的成員不重抓 |

- **Item 狀態**：Fetcher 對盤中日期可能回報 `partial`，由 Source 依佐證結果決定 `completed` 或 `partial`。
- **Plan 修復**：同日 plan 的成員有回補的寫入證據就算 `data`，有回補的 no_data 證據（含日 K 佐證的無分區）就算
  `no_data`；成員的 `outcome` 與 daily work 的結算都不改寫。Plan 凍結時是 mapping gap、之後名單才補上的成員，
  寫入後同樣算 `data`（no_data 證據不適用，仍算 unavailable）。
- **用量**：每個日期結束時，若這次有呼叫 FinLab，就讀一次帳號用量，記錄方式與 daily 每輪相同（`finlab_quota`、
  `acquisition_usage`）。
- **操作規則**：
  - 在盤中 daily 結束後建立（平常台北 23:00 前結束），並確保在隔天 19:35 前跑完。全名單的日期約 3.4 小時（四條合計），
    一筆 request 以不超過 3 個全名單日期為原則；缺口模式通常只有幾檔。
  - staging 與 production 共用 FinLab 帳號：回補期間 staging 不啟動 FinLab。
  - 全名單一個日期約 70 MB，daily 每天約 150–250 MB，帳號每日上限 5,000 MB。

##### 整月大量回補

Request 帶 `granularity: month`（Dashboard 的「回補方式：整月大量回補」），每個 item 是一個日曆月，每檔一次交付
整個月（[`intraday_partition.v2`](../architecture/ingress_contracts.md#intraday_partitionv2)），正規化時直接寫入
月檔（[整月交付直接寫月檔](../architecture/intraday_storage.md#整月交付直接寫月檔)）。Owner 2026-12-04 的決定：

- **範圍**：只限四條盤中 feed；必須是完整且已結束的日曆月，一筆最多 60 個月。兩個環境都不受回補窗口限制，最早到
  FinLab 的 2023-01-03。
- **名單**：建立當下發布的盤中名單（current release，不是各日期的 release），可另外指定代號清單。已下市的標的
  FinLab 大多沒有分區（2026-12-04 抽查 6 檔有 5 檔沒有）。
- **交易日**：每個月份凍結它的開市日，減去已有 daily plan 的日子（那些屬於 daily 與逐日回補）。item 的日期是該月
  第一個要抓的交易日；沒有可抓日子的月份建立時記為 `skipped_calendar`。claim 時另外告訴 Fetcher 每檔在該月已經
  存有哪些交易日（`month.stored`），那些日子不再抓。
- **成員結果**：

  | 情況 | 結果 |
  | --- | --- |
  | 有分區的交易日已交付 | `data` |
  | 該月要抓的交易日都已存在 | `data`（不問 FinLab；Source 以索引確認） |
  | FinLab 該月沒有任何分區（`no_trades` 或沒有列出） | `no_data`，附該月 FinLab 回答的 JSON；以 FinLab manifest 為準，不用日 K 佐證 |
  | 單日的 SDK 錯誤 | 只重問那一天，其他天保留；5 次用完記為 `missing` |
  | FinLab 尚未驗證交易日、帳號或網路問題 | 整個月份稍後重試，已交付的成員不重抓 |

- **抓取**：每一天一個請求（FinLab 的耗時隨查詢範圍的天數成正比，月範圍沒有比較快）。同一檔一個月的 19～23 個交易日是一次
  授權，最多 12 天同時在抓，任何一天抓完就接著抓下一天，不等同一批最慢的那天。分批時（12 天＋7 天）每檔 16.3 秒裡有 10.3 秒在等
  兩批，production 2026-10 四個盤中 dataset（4,656 檔）花了 21.3 小時；一次 4 天時，staging 1 分 K 全名單一個月份（1,956 檔）
  花了 12.6 小時。
- **原始檔**：每檔的月份證據與每天的 FinLab 檔、轉換後的列（19 天共 39 個物件）同時上傳 Raw R2，最多 8 個一起；逐一上傳時佔每檔
  約 5.6 秒。耗時記在交付計時的 `step month_persist`。
- **配額保留 1,000 MB**：第一個成員前與之後每 25 檔讀一次帳號用量，超過 4,000 MB 就停下，延後到 00:00 UTC
  （台北 08:00）配額重置後再繼續。
- **daily 優先**：每抓 200 檔讓出 `intraday` 執行線 5 秒，期間排進來的盤中 daily 先跑，月份之後從 journal 接續。
- **參考數字**（2026-12）：四條合計每個交易日約 95 MB 配額，月檔約 36.6 MB；2023-01 起約 940 個交易日，全部約
  89 GB 配額、34 GB 儲存。

## 設定與啟動

Backend 先 migration、registry 初始化及 Source scope 校準。Owner 發布 baseline 後才人工啟動；部署本身不
start controls。Production 執行 Full daily；staging 平時保持停止，Owner 只在測試改動時一次啟動一個 provider，
驗收後即停止。Twelve Data 的 staging 與 production 共用同一帳號（來源無法發多組 API key），兩環境 governor
各自計算、沒有跨環境預算，staging 抓取會直接消耗 production 的 credits／分鐘配額。每個 consumer
逐檔串行，#504 之後 production 首輪約 140 檔／分鐘（見 [Performance](performance.md)），兩環境合計仍遠低於帳號
1597 credits／分鐘上限，
因此 staging 一次啟動一個 provider 驗收時不需事先協調 production 配額（#449）。若之後提高單一
consumer 的並行度或速率，須重新評估，必要時改以兩環境 allocation 切分配額。Daily 只抓當日，
回補天數由管理者建立回補時決定；完整範圍回補在 production 執行。Staging fetcher 主機記憶體小，FinLab worker 一律載入
整張 dataset；staging 只做少量回補，啟動後須觀察記憶體與 OOM。

### Provider 變更的驗收清單

改到 provider adapter、成員交付、結算規則或排程的變更都照這份清單驗收。部署成功只代表 container 換版完成，
不代表抓取正確（見 [deployment](deployment.md)）；清單裡的數字要寫回對應的 issue 或 PR。

合併前：

- `pnpm check`、`pnpm test:fetcher`、`pnpm test:backend` 都通過。只改 `fetcher/` 也要跑 Backend 測試，因為
  Backend 的 provider work 測試會驅動真正的 Fetcher runtime。改到 catalog 另外執行 `pnpm contracts:check`。
- 行為改變對應的 `docs/` 內容在同一個 PR 更新。
- Staging 所有 controls 已停止（desired 與 observed 都是 stopped），沒有進行中的 historical 或 maintenance
  work。Fetcher 部署會重建所有 provider 的 container，有工作在執行時部署會失敗並還原。

Staging 驗收（一次只啟動一個 provider，結束後停止）：

1. 啟動前確認各 dataset 的首次日期與既有 plan：啟動後會從首次日期補抓到今天，驗收只留一個交易日。
2. Owner 啟動該 provider 的 control，等 daily 的 provider work 結束。
3. 核對 daily 的結果：
   - work 的結束狀態與 `failure_code` 符合預期。
   - Plan 統計符合 `expected = data + no_data + missing + blocked + unavailable`，`missing` 為 0，每個 blocked 與 unavailable 成員都有原因。
   - 這次的 `ingestion_run` 全部 completed，沒有新的 `dq_issue`。
   - Canonical 筆數等於 `data`；抽一檔從 Serve 查得到，數值與來源一致。
4. 建立一筆單日的 historical request，核對結束狀態、逐成員結果與耗時。
5. 核對資源：container 沒有 OOM、記憶體峰值（cgroup 的 `memory.peak`）、provider work journal 的檔案大小。
   FinLab 每張表是整段歷史，staging 主機記憶體小，這一項不可省略。
6. 核對 log：有 `delivery_timing`，沒有 traceback。Container 的輸出同時送到 CloudWatch 的
   `/findb/<環境>/fetcher/containers`（每個 container 名稱一個 stream），部署重建後仍查得到；
   `docker logs` 只看得到目前這個 container 的本機快取。
7. 停止 control，確認 observed 也是 stopped。

Production：

- 選所有 provider 的 daily 都不在執行的時段。停止所有 controls 並等 observed 也是 stopped，確認沒有進行中的
  historical 或 maintenance work，再 promote staging 已接受的 bundle。同一批有 Backend 變更時 Backend 先部署。
- 部署後重新啟動 controls。以部署後第一次 daily 重做上面第 3、5、6 項。
- 結果不符預期時，用 production 部署 workflow 的 rollback 模式回到上一個已接受的 bundle。

### 以 historical 回補 Full 缺漏（Twelve Data、FinLab）

Twelve Data `us_equity_eod`（FMP 擁有計畫的日期借用 FMP 的 plan 與 release，見「美股日線：FMP 為主、Twelve Data 補缺」）、
FinLab `tw_equity_eod` 與 `tw_etf_eod` 的 historical request 建立時，每個要抓的
日期凍結一個 Full universe release：該日期已有 Full plan 時用 plan 的 release，沒有 plan 時用該日期以前
最新的 published release；名單為該 release 中已上市（`listed_date` 不晚於該日）的 mapped 成員。Request 只保存
每個日期的 release ID、release digest 與 cohort digest，claim 時從不可變 release 重讀並核對；任何日期沒有
mapped 成員時拒絕建立。

每個日期要抓名單中的哪些成員，由 request 的成員範圍（`member_scope`，#827）決定，與[盤中回補](#盤中回補)同一套
機制：選中的成員記在 binding 的 `selected`，request 的 `universe_snapshot.selection` 記模式；claim 時只交出
選中的成員，`expected` 與成員證據也只算它們。
- **缺口**（`gaps`，預設）：該日期還沒有結果的成員。有下列任一項就不算缺口：
  - 該日 `market_data_eod` 有同一 provider 寫入的列（港股個股接受任一來源的既有日線）；
  - 同日 Full plan 的分類為 `data`、`no_data` 或 `unavailable`（含 historical 修補、停牌與無成交佐證、
    對應缺口、新掛牌）；
  - 之前回補留下的 no_data 證據。
  早於 Full daily 的日期沒有 plan，只看已存的列與回補證據。
- **代號清單**（`symbols`）：只抓這些代號，不論是否已有資料；規則與盤中相同（最多 200 個、任何日期名單都沒有
  的代號建立時拒絕）。
- **全部重抓**（`all`）：抓名單全部成員並取代已存的值，例如 Twelve Data 的每日初值或 FinLab 成交量更正；
  這是 #827 之前唯一的行為，`selection` 不存在。
- 沒有成員可抓的日期，建立時就記為 `skipped_no_members`，不排入 provider work。FinLab 一個日期是五張整表，
  有缺口的日期仍下載整表、只送選中的成員；選取範圍的日期不送名單外代號（見下方補查段落）。
- 缺口以建立當下為準；建立後才補上的成員仍會再抓一次。同一個 `request_key` 帶不同範圍回 409。

FMP `hk_equity_fmp_eod`、FactSet `hk_equity_eod`、HKEX `hk_equity_official_eod`、FMP 三條指數、FMP 公司行動行事曆（`us_corporate_action`）
與 TWSE／TPEx 的指數、三大法人表（`current_release`）適用同一套範圍：缺口以建立時的現行名單逐日計算，只選已對上
（mapped）的成員；三大法人表的「已有資料」是該日已有同一 provider 的發布紀錄，公司行動是該日該表已存的抓取紀錄
（`corporate_action_publication`）。整天沒有缺口的日期直接 `skipped_no_members`；有缺口的日期照常下載整表或報表，
但只送缺口成員。TWSE／TPEx 每個日期只有一個成員、公司行動的成員是兩張表，都不接受代號清單。FMP 前一交易日重抓（#680）
固定全部重抓以更新成交量。TAIFEX 期貨（`daily_report`）的成員來自當日報表，一律整份回補。
新建港股 FMP「全部重抓」可在 HKEX 核對後取代舊 FactSet 日線，保留人工修正。詳見[港股歷史重抓](hkex.md#fmp-歷史全部重抓)。
FMP 及 FactSet 港股的缺口另外排除 HKEX 已證明當天停牌或無成交的成員：也就是 FactSet 結算時會引用的同一份 HKEX 證據
（daily plan 的 `no_data/halted`、`no_data/no_trade`，或 HKEX 回補日期引用日報的 `no_data`，#849）。
兩者誰先跑都可以：FactSet 日期結算時引用當下已有的 HKEX 證據；HKEX 之後才寫入同日的停牌或無成交紀錄時
（HKEX 回補完成或 daily 回報），會重新判定 FactSet 同日以 `partial` 結束的回補日期，剩下的缺口若都已被
HKEX 證明，日期改為 `completed`（全部日期都完成時 request 也改為 `completed`）。成員證據與 provider 結算
保持原樣，只改日期狀態；daily plan 一向在 HKEX 寫入時重算摘要，historical 日期現在也一樣。先跑 HKEX 只是
讓 FactSet 少選這些成員、少查一次。

日期早於該 feed 第一份 published release 時（#754 PR C），沿用最早的那份 release，成員同樣只取該日已上市
（`listed_date` 不晚於該日；沒有上市日也算）的 mapped 成員。該日期的 binding 記 `release_basis:
earliest_release_backward`，Admin 的 item 讀取以 `release_basis` 顯示（`dated` 為該日期自己的 release）。
這些日期有**倖存者偏差**：在最早名單之前就已下市的標的不在名單上，不會抓取，也不算缺漏；FinLab 依上市日排除
當時還沒上市的標的；Twelve Data 名單沒有上市日，成員一律照列，當時還沒上市的成員取不到資料，該日期只能部分完成。
Feed 完全沒有 published release 時仍拒絕建立。

清單可能晚發布，所以每個日期另外凍結建立當下、在該 release 之後發布的同 feed release（#629，snapshot
version 3）：這些 release 中已對上、上市日不晚於該日（沒有上市日也算）、但不在該日 cohort 的成員是**補查**成員，
同一代碼以最新 release 的身分為準。補查成員也會抓取並做同樣的身分檢查，有資料就寫入並記在該日期的
`unlisted_symbols`，沒有資料不算缺漏；`expected` 與成員證據仍只算該日的 cohort。只有 FinLab 清單有上市日，
Twelve Data 與 FactSet 無法判斷後來的成員當天是否已存在，因此一律補查而不列入 expected。該日的目錄補查
（`catalogue_supplement_id`）也一起凍結，同一代碼以 release 成員的身分為準。Claim 時以凍結的
release ID 重算補查成員並核對 digest；manifest 的 `supplementary` 必須與它相同。Version 2 的舊 request 沒有補查成員。

只抓缺口或指定代號的日期（snapshot 帶 `selection`，#731、#827）只交出選中的成員；FinLab 整表裡其他代號都在原本的
清單上，所以這種日期不送名單外代號（`unlisted_symbols` 為空），避免把非缺口成員再寫一次。

Fetcher 逐成員使用 Full daily 的 adapter（`provider_symbol`、商品類型、幣別身分檢查；FinLab 每個日期只下載
一次五張欄位表；Twelve Data 與 daily 相同，把該日期接下來還要抓的成員以逗號合成一次 `/time_series`，最多 50 個、
每 symbol 1 credit，已有結果或 receipt 的成員不加入，一批只存一份 raw，該批成員的單檔失敗引用這份 raw），
每成員一個 `market_eod` v1 `backfill` request，`work_item_id=historical:<item>`：

| 情況 | 成員結果 | 日期 |
| --- | --- | --- |
| 寫入 canonical | `data` | 繼續 |
| FinLab 價格全空且無成交量 | `no_data`，附五表 bundle 的 raw | 繼續 |
| FinLab 價格全空但成交量大於 0 | `data`：開高低收填最近一個有值的收盤價，規則與 daily 相同 | 繼續 |
| Twelve Data no_data／404、FinLab 表中沒有該 symbol | `missing`（`no_source_row`） | 繼續 |
| FinLab OHLC 等單檔值不合法、Twelve Data 回應屬於另一個掛牌（幣別、商品類型、交易所／MIC 不符）或 mapper 拒絕、Source DQ 拒絕 | `invalid`（`row_structure_invalid`），附 raw | 繼續 |
| 限流、provider 暫時錯誤、FinLab 尚未發布該日期 | — | 整日稍後重試；已完成成員不重抓 |

成員送出後不逐檔等待 normalization（FactSet daily 與 historical 也一樣）：已接受的 run 先不讀取結果，繼續抓取與交付後面的成員，同時最多保留 16 筆
未讀取的 run，超過時才讀取最早的一筆；全部成員送出後再讀完剩下的。讀取時 run 仍在佇列才等待（0.25、0.5、1、2 秒
遞增），單筆最長 30 秒，逾時則整日稍後重試，已讀取的成員結果保留。交付期間每 60 秒與結束時輸出與 daily 相同格式的
`delivery_timing`，以 `item_id` 標示，另含 `step normalization_wait`。

確定性的成員錯誤不觸發整日重試。暫時錯誤每成員（FinLab 為每日期共用表）最多 5 次 native 嘗試，用盡後
該成員記 `missing`；FinLab 共用表用盡則該日期失敗。有任何非 data／no_data 成員時 item 為 `partial`，
Backend 逐成員驗證 evidence 與本 work 的實際寫入證據。

```bash
cd fetcher
export APP_ENVIRONMENT=local FETCHER_ACCOUNT_STATE_PATH=.state/account/governor.sqlite3
uv run --env-file .env findb-fetch-runtime --execution-profile full_market --provider finlab \
  --config configs/bootstrap.local.v1.json --state-path .state/full_market/state-finlab.sqlite3 --sync-universes
uv run --env-file .env findb-fetch-runtime --execution-profile full_market --provider finlab \
  --config configs/bootstrap.local.v1.json --state-path .state/full_market/state-finlab.sqlite3 --run-forever
```

Consumer 角色（`FETCHER_CONSUMER_PROFILE`）由 CLI 設定：`findb-fetch-runtime` 為 `full_market`（`--sync-universes`
時為 `maintenance`），`findb-fetch-historical-backfill` 為 `historical`；部署 helper 只接受 `full_market`／`historical`，
未設定或其他值 fail closed。`FETCHER_EXECUTION_PROFILE` 已退役。Full runtime 一律使用共用 account governor，已無各
checkpoint 自帶的本機 limiter 路徑；各 consumer 共用同一 governor 絕對路徑，不能把 checkpoint 與
account DB 指向同一檔。既有 governor 的 pins、debt、unknown liability、cooldown 不得刪除或重設。
維護同步（universe sync）只依 Source credential 綁定授權，不需要 enrollment 或已發布 baseline，
因此可在首份 baseline 前執行；新抓取仍要求 published baseline 與 running controls。

AWS 路徑、首次切換、備份與回退下限見 [deployment.md](deployment.md)。CLI 的 `--check` 不呼叫 provider，
`--initialize-state` 只允許新 installation 建立 schema，既有 checkpoint 遺失必須阻塞。
每個 provider 的 checkpoint 是 `state-<provider>.sqlite3`（未指定 `--state-path` 時為
`/var/lib/findb-full-market/state-<provider>.sqlite3`），主機共用的舊 `state.sqlite3` 已封存移除，見
[Full checkpoint 分檔](deployment.md#full-checkpoint-分檔)。
`--require-stopped` 唯讀驗證 Full checkpoint 與 controls，不能藉部署修改 desired state。

## Dashboard 與 API

營運概況與交付功能只呈現 Full market，沒有執行模式分頁；Dashboard 對 Admin API 固定傳入
`execution_profile=full_market`，舊連結的 `profile` 參數會被忽略。頁面呈現數量、缺口、告警、首次日期與啟動狀態。
API 的 `execution_profile` 參數保留但只接受 `full_market`，其他值回傳 422；未指定時即為 Full market。
細節見 [dashboard.md](dashboard.md)。

### Freshness 的持久化完整度摘要

`market-freshness` 的 Full market 完整度與最新 run metadata 讀自
`daily_delivery_plan_summary`，不在 GET 中載入歷史成員、canonical K 線或執行
`reconcile_plan`。每個 feed 的當期數量、最新完整日期與 run metadata 使用同一個 SQL
snapshot；交易日曆、首次日期與 deadline 仍依查詢時間計算，停止 scheduler 不會凍結
時間判斷。頁面更新不會觸發抓取或摘要寫入。

摘要以 immutable plan ID 區分，與原始資料／run／實際寫入證據在同一 transaction commit；
Plan row lock 串行化同 plan 的摘要寫入，失敗 rollback 不得先公布摘要。鎖順序固定為 plan → part：
摘要寫入者在 plan lock 下更新 part 計數；outcome 只鎖自己的 member 列（`FOR UPDATE OF`），不鎖
join 到的 part，再取 plan lock，避免與 worker 的 part 更新互相等待而死結。
`daily_delivery_part` 另存各 part 的 data／no_data／missing／blocked／unavailable／mapping_gap 計數，
各 part 加總等於 plan 摘要。成員狀態只取決於自身的 canonical、證據、outcome 與 mapping，
因此：

- 建立 plan、分鐘資料（`sequenced_snapshot`）的 run、受控重建與缺少摘要的初始化，對整個
  cohort 完整重算，並重寫所有 part 計數。建立 plan 的回應沿用這次重算的結果，不再分類第二次。
- Daily run 的 terminal（完成、失敗、retry exhausted）與 no-data／blocked outcome，只在 plan
  lock 下重新分類該 part（約 50 個成員），把差值加到 plan 摘要；outcome 回應直接讀已更新的
  計數，`gaps` 為空，完整缺口由 GET plan 或 Admin reconcile 提供。
- Historical run 只重新分類它實際寫入成員所在的 part（同 provider／dataset／date 的 plan）。
- Terminal run 先在 plan lock 下更新摘要，`resolve_missing_delivery_for_run` 再讀剛存的計數判斷
  plan 是否完成，所以每筆 run 只分類該 part 一次（#725）。沒有先更新摘要的呼叫者，仍以已存摘要加上
  該 part 的重新分類判斷，不分類整個 cohort。

Part 計數為 NULL（既有 plan）或 `parts_synced_at` 不等於 `updated_at`（其他 release 寫過
摘要）時不可信，該次寫入改走完整重算並重新初始化。接受非 terminal、非 `sequenced_snapshot`
的新 run 不會改變計數，只以單調條件更新 latest run metadata，不取 plan lock、不重算；完整
重算寫回時也只在其 latest run 不舊於已記錄者時覆寫 metadata。Processing 狀態不刷新摘要；
queue worker 只在 terminal commit 前刷新一次，直接呼叫 normalizer 時由 terminal 狀態更新
負責。Missing-delivery 掃描以已存摘要判斷逾期 plan 是否完整，不重新分類（#683）；只有 FactSet 及 FMP 港股
`market_eod` 的未完成 plan 會完整分類，因為長期缺口要逐成員的缺口。摘要的核對改由掃描結尾的輪替稽核
負責：每次依 `plan_id` 順序完整分類 `DELIVERY_MONITOR_AUDIT_PLANS`（預設 10）個已過截止時間的 plan，
上次的位置記在 dispatcher process 內，到最後一個 plan 後從頭開始，重啟也從頭開始。稽核期間摘要未被寫入
但計數不同時，記 `Plan summary drift corrected` warning 並完整重算修正，告警在下一次掃描跟著更新。
2026-11-24 production 有 202 個逾期 plan，約 21 分鐘輪完一遍。
分類 EOD plan 時，只有同 provider／dataset／date 有歷史回補項目（`historical_backfill_item`，
任何狀態）才查 historical 寫入修復與 no-data 證據；兩者都屬於某個回補項目，沒有項目就不會有結果（#725）。
Historical 實際寫入的修復會更新同 dataset／provider／date 的 plan 摘要：FactSet、Twelve Data 與
FinLab 的 historical work 只要以相同契約、相同 provider symbol 凍結該成員並有本 work 的 receipt 與
canonical 寫入證據，該成員即算 data，解除 gap 與 missing-delivery 告警；原 Full work 的結算不改寫。
Plan 凍結時是 mapping gap 的成員沒有 provider symbol 可比對：之後名單補上對應（例如 7869 在 2026-11-26），
historical work 以 mapped 凍結它並寫入時同樣算 data，不再是 unavailable；成員的 `mapping_status` 與 outcome
不改寫。
Historical 的 no_data 證據同樣會讓同 dataset／provider／date 的 plan 成員算 no_data（#595），條件是：

- 回補項目（`historical_backfill_item`）以 completed 或 partial 結束；request 之後被取消不影響已完成的項目。
- 該成員在項目的完成證據（`result_evidence`）是 `no_data`，並附原始檔（R2 ref 與 SHA-256）。
  `missing`、`invalid` 與沒有原始檔的列都不算，供應商的空回應不會變成 no_data。
- 該項目的 work 以證據所列的契約、相同的 provider symbol 凍結該成員，與 data 的條件相同。
- 成員在 plan 上不是 mapping gap（`mapping_status = gap` 或 outcome reason 為 `mapping_gap`），gap 仍算 unavailable
  （只有實際寫入能讓 gap 成員算 data，見上段）。

這份證據優先於 daily 記下的 blocked（例如舊版的 `blocked / source_error`），但 canonical 寫入仍優先於 no_data。
成員的 `outcome`、原 Full work 的結算與 receipts 都不改寫，只影響 plan 的統計、lateness 與告警。
No_data 沒有 run，所以回補項目完成時，Backend 直接重新分類這些成員所在的 part。分鐘資料不在這個範圍。

TAIFEX `tw_futures_eod` 的 historical 也會修復同日的 plan（#595），規則不同於逐檔日線：

- 只認 completed 的回補項目。完成證據（第 1 版，含該日已上市商品的官方報表與 manifest）在完成時已和報表、
  run 的寫入證據核對過，成員鍵 `product|contract|session` 本身就是合約身份，所以不比對 work manifest。
- Data：項目的 run（`historical_backfill_item.run_id`）為 completed 且對該成員有 `delivery_member_evidence`。
- No_data：證據裡該列是無成交（成交量 0，開高低收、結算價與未平倉都空白），而且沒有寫入。
- No_data（當天未掛牌）：已上市商品的報表會列出當天所有掛牌中的合約，沒有成交的也會列。凍結的成員如果它的合約
  不在任何一份同日 completed 證據裡，表示當天已經沒有掛牌，也算 no_data。這是為了改成 dated universe 之前建立的
  plan：production 10/15–10/27 的 plan 凍結了 10/14 的名單，裡面有已到期的合約（W2 週合約 10/14、10 月月份合約
  10/21 到期，依期交所「期貨最後結算價」頁面）。現在每個 plan 都用當天的名單，不會再凍結到已到期的合約（#595）。
  合約有列出、只缺某一個盤別的成員仍是缺漏。
- Mapping gap 仍算 blocked。

期貨 run 的寫入要等項目完成才算數，所以完成時重新分類證據涵蓋的所有成員所在的 part。
OHLCV 人工修正不改變 member 身份或完整度，無須重算摘要。

`expected = data + no_data + missing + blocked + unavailable` 與原 canonical／durable evidence 規則相同。
分鐘資料仍要求所屬 snapshot/update 的所有最新 sequence attempts 都完成；新 queued
或 failed attempt 必須使該 group 失效，不能沿用之前完整的計數。No-data 仍需原本的
官方證據驗證，canonical 實際寫入可優先於既有 no-data。

Migration 只建立摘要表，保留 frozen plans、成員、outcomes 與 canonical 資料。
Dispatcher 以獨立維護 task、每批最多五個 plan 初始化既有資料，每批 transaction 上限
30 秒；已初始化後只檢查缺少摘要的 plan，不循環重建全部歷史。初始化未完成時 freshness
回報 `delivery_summary_pending`，不在 GET 回退至昂貴的重新計算，也不宣稱未知 plan 完整。
部署驗收須等下列查詢為零：

```sql
SELECT count(*) FROM daily_delivery_plan p
LEFT JOIN daily_delivery_plan_summary s USING (plan_id)
WHERE s.plan_id IS NULL;
```

受控 SQL 維修若直接改動 runs／member evidence／canonical lineage，須重建受影響 scope。
下列工具預設 dry-run；`--apply` 才寫入，只使用 Backend application DB 身份，在 Backend
host／container 執行，不能交給 Fetcher。每批獨立 commit，可安全重跑；不要與 schema
升降版同時執行。先 migration，再完成初始化／重建與驗收，不能只以 `/health` 判定完成。

```bash
uv --directory backend run python scripts/rebuild_delivery_plan_summaries.py --provider finlab --profile full_market
uv --directory backend run python scripts/rebuild_delivery_plan_summaries.py --provider finlab --profile full_market --apply
```

工具也接受 `--dataset` 與 `--batch-size`（1–100，預設 5）。Canonical／證據的直接維修應在
維護時段完成並重建，避免讓已維修但尚未重建的摘要對外顯示。一般 application 寫入不需要
人工重建，所有 GET 仍保持唯讀。

## 用量與傳輸保護

正常抓取使用 provider catalog `platform_limits`（經 Fetcher 打包的 execution descriptor 由
`platform_limits.py` 讀取）中的已確認限制。Twelve Data 按 1597 credits／分鐘 pacing。
FinLab 由 authenticated SDK API 執行每日 5000 MB 配額；detached dataframe bytes 只用於傳輸
驗證，不當作 API network usage。TAIFEX 不填造數值配額，429 保留 account cooldown。
FinLab SDK 的完整歷史 DataFrame 仍計入既有回應大小上限，但以每批 16 個欄位計算
與完整 `orient=columns` JSON 相同的 UTF-8 bytes，避免同時持有整份 JSON 字串與 bytes 副本。
全域重複欄位／索引仍在 accounting 前拒絕；完整大小只回報一次，之後才選取目標日期與商品。
此計算不改 provider 配額、下載請求、回應上限或凍結計畫，也不保證 SDK 本身載入 DataFrame 的記憶體足夠。
FinLab universe refresh 使用獨立的欄位存在性查詢，股票與 ETF 分別處理；官方名單中的缺欄商品
保留為 mapping gap，不因單一 ETF 缺欄而清除股票目錄的有效 mapping。目錄證據只表示
provider 欄位存在，沒有交易日期或價格成功語意；每日 OHLCV 仍要求指定日期、全部凍結成員
及完整欄位。每個成功的 provider catalogue 先保存 R2，再將 credential-free HTTPS 身分與
detached bytes checksum 加入 release evidence。SDK 資料錯誤只影響該 feed；授權、配額、
回應 accounting 或 R2 失敗中止 refresh，不發布假缺漏。TW 目錄的 effective date 使用台北日期，
universe request 的未來日期檢查亦依 source timezone 判定。

名單更新（universe refresh）的時間跟著 daily 的排程時刻，不跟著上一次完成的時間：

- 到期時間是該 provider 排程時刻的下一次（FinLab 為每天台北 19:30，取自 Backend 發布的排程）。名單更新完成後，
  不論是排程、啟動後補跑或手動觸發，下一次都回到排程時刻，所以不會每天往後漂移，也不會跟著 control 的啟動時間走。
- 排程時刻那一輪 cycle 先排入名單更新，再排入當天的 daily。佇列先進先出，當天的 plan 因此使用當天排程時刻取得的
  名單；已經在佇列裡的較早工作仍排在名單更新前面。
- 只有 control 是 running 時才會排入。停止期間不更新；啟動時若已過到期時間，第一輪就先補一次，下一次回到排程時刻。
  已經排入的名單更新不受之後的停止影響，會照常完成。
- 同一個排程時刻只有一筆名單更新（stable key 帶該時刻的 UTC 時間）。因傳輸問題重試的那一筆會排到佇列尾端，
  排在當天的 daily 後面。
- 名單更新讀官方名單時，連線立刻失敗（請求後 30 秒內、不是逾時的 httpx 傳輸錯誤，例如連線被重設）會在同一筆 attempt 內
  等 60 秒（`OFFICIAL_LISTING_RETRY_SECONDS`，期間維持 control heartbeat）再請求一次，並輸出一行
  `{"official_listing_retry": {"url", "error", "wait_seconds"}}`。第二次請求照常經過 acquisition 檢查，等待期間
  停止 control 就不再請求；逾時、HTTP 錯誤與第二次的失敗都不再重試，照下一點的分類結算。依據是 production
  11-05～11-20 FinLab 名單第一次傳輸失敗的 6 次：5 次是緊接在股票名單之後的 ETF 名單；4 次在 1 秒內結束，
  而 Source API 的 client 會先重試 3 次、至少睡 3 秒，所以這 4 次是官方網站；看得到恢復時間的 3 次在 30 秒
  到 3 分鐘內恢復（#598）。
- 傳輸失敗分兩種：官方網站或 provider API 是 `MAINTENANCE_PROVIDER_TRANSPORT`，Source API 是
  `MAINTENANCE_SOURCE_TRANSPORT`。attempt 的 proof 帶
  `{"transport": {"origin": "provider"|"source", "url", "error"}}`，
  `url` 只留 scheme、host、path 與 query，不留帳密與 fragment，`apikey`、`token` 等 query 值記為
  `<redacted>`（官方頁面同一路徑靠 query 區分）；錯誤沒有帶 request 時 `url` 為 null。`error` 是最後一次
  失敗的類別名稱（例如 `ConnectError`、`ReadTimeout`、`RemoteProtocolError`；Source API 的 408 記為 `HTTP408`），
  不記錯誤訊息。Source governance 的傳輸失敗本來就是 `MAINTENANCE_SOURCE_UNKNOWN`。
- FinLab 與 Twelve Data 的名單在排程時刻取得，生效日就是當天的交易日。當天的 daily 建立 plan 時，若查到的最新名單
  生效日早於交易日，表示當天的名單還沒發布：daily 不建立 plan，以 `DAILY_UNIVERSE_REFRESH_PENDING` 延後
  5 分鐘（不扣重試次數）重新排隊，讓名單的重試先跑完。最多等到排程時刻後 30 分鐘；之後照舊用最新的名單建立
  plan，並輸出一行 `{"universe_refresh_stale": {"dataset", "trade_date", "release_effective_date"}}`。
  只等同一個 feed 的名單，股票名單失敗不影響 ETF 的 daily；補抓較早的日期不等。FactSet 的 HKEX 清單帶自己的日期，
  不套用這條規則（#598）。
- 這個 feed 的名單更新若在排程時刻之後已經完成，daily 就不等：來源本身的日期仍是較早的那天，例如週末與美國假日
  Twelve Data 讀到的 Nasdaq 檔案是上一個交易日，或名單變動超過門檻而成為 candidate，再等也不會出現新名單。
  完成時間記在 Fetcher state 的 `full_universe_refreshed`（每個 provider 與 dataset 一列）。2026-11-22（週日）
  production 曾因此等滿 30 分鐘、多 6 筆 attempt，才以休市結算。
- Fetcher 取不到排程時（例如手動執行 `--sync-universes` 的程序），完成後的下一次到期時間退回 24 小時後。
- TAIFEX 不跑每日名單更新，不受這些規則影響。

官方名單下載的來源、時間限制與共用：

- TW 的商品名單來自 ISIN 網站的分類查詢（`class_main.jsp`，依市場與證券別各查一次）。股票的 universe refresh 讀
  TWSE／TPEx 公司清單與上市、上櫃股票兩個查詢；ETF 的 universe refresh 只讀上市、上櫃 ETF 兩個查詢。四個查詢
  合計約 1.1 MB，從 production 主機每個 1–26 秒。不下載 `C_public.jsp` 的完整頁面：兩頁合計 13.6 MB，其中 97% 是
  權證，從 Fetcher 主機下載要 7–9 分鐘。
- 分類查詢的參數沒有官方文件，所以每次都驗證回應：欄位名稱、每一列的連續編號、市場別與有價證券別都要符合
  查詢條件，頁面要完整結束。查無資料（HTTP 200 的轉址頁）、頁面被截斷或內容不符時整份名單 fail closed：該筆
  maintenance work 以 `MAINTENANCE_FORMAT_OR_SCOPE` 結束，不發布，daily 繼續使用上一份 release，下一次 refresh
  重新下載。完整但筆數異常減少的回應由 Backend 的 2% 變更門檻擋下。
- 單一官方名單的下載總時限是 20 分鐘（`OFFICIAL_SNAPSHOT_TIME_LIMIT_SECONDS`）。HTTP client 的 30 秒 timeout 只限制
  每次讀取的等待，對方持續慢速回應時原本沒有上限；超過總時限視為傳輸逾時，依 `MAINTENANCE_PROVIDER_TRANSPORT` 重試。
- 同一個 Fetcher 程序裡，maintenance work 在 30 分鐘內下載過的同一個網址，下一筆 maintenance work 直接沿用
  （內容與 R2 物件都沿用，不再送出請求）；每筆 work 仍各自在 journal 保存一份以供重播。股票與 ETF 的
  universe refresh 讀的網址不同，所以只有同一個 dataset 在 30 分鐘內再次 refresh 時才會沿用。Daily 與 historical
  讀的是會隨發布更新的報表，不沿用。
- 下載期間每 30 秒回報一次 scheduler control 的 heartbeat，長時間下載不再讓 heartbeat 超過告警門檻。
- 逐檔交付迴圈（含 batch provider 每收到一檔回執）每 60 秒最多回報一次 scheduler control 的 heartbeat；
  排空佇列（drain）時也一樣，此時 observed state 仍回報 `stopped`。以前重試排入的 daily 由 drain 一次交付全部
  成員（FactSet 2,813 檔約 30 分鐘），期間 heartbeat 不更新，每天觸發 heartbeat 告警。
- FinLab 取一張表的子程序時限是 10 分鐘（`FINLAB_GET_TIMEOUT_SECONDS`，原本沿用 30 分鐘的預設值）；逾時記為
  `finlab_sdk` 的 `process_timeout`。

TW universe 成員帶有 ISIN 的上市日（`listed_date`，存於 `universe_member_listing`）。ISIN 可能在上市前就列出商品，所以上市日
欄位缺漏或格式錯誤時整份名單 fail closed，不視為已上市；parser 與 release 都不依上市日過濾，因為
release 會被之後的日期沿用。分類查詢不保證提前列出：2026-11-13 查核時，上市日在下一個交易日的權證已列出，
上市日在六天後的兩檔 ETF 尚未列出（完整頁面已列出）。新上市的商品要等分類查詢列出之後的下一次 universe refresh
才進入 release。建立 daily plan 時才以 trade date 判斷：`listed_date > trade_date` 的成員
不列入 expected，上市當日起列入；已上市但仍是 mapping gap 的成員算 unavailable，不開告警。沒有上市日
的成員（其他市場、或上市日加入前建立的 release）視為已上市。Plan 有排除成員時，`member_sha256`
改為過濾後成員的 digest；沒有排除時與 release 相同。第一次帶入上市日的 release 不把「補上上市日」
算進 2% 變更比例，之後上市日改變才計入。

FinLab SDK 固定在 2.3.11（`fetcher/pyproject.toml` 與 `providers/finlab.py` 的 `FINLAB_SDK_VERSION`，
兩者由測試核對一致）。Adapter 拒絕其他版本；子程序另外檢查它依賴的 SDK 名稱都存在，缺少時以
`sdk_contract` 結束，不發出任何請求。升級 SDK 時依序做：改這兩處與 `uv.lock`、以
`uv --directory fetcher sync --extra finlab` 安裝後執行 `tests/test_finlab_sdk_contract.py`、
確認 CI 的 FinLab image 步驟通過 `verify_sdk_contract()`，再依
[Provider 變更的驗收清單](#provider-變更的驗收清單)在 staging 驗收。

- 身分只用 API token。子程序以 `login(token)` 選取 token 之後，就把 SDK 的登入入口換成拒絕：SDK 遇到認證
  錯誤或找不到 token 時會開啟瀏覽器登入，在無人值守的 container 裡只會等到逾時。SDK 若選到別的身分
  （例如 home 目錄下留有瀏覽器登入的憑證檔）也以 `auth` 結束，因為記帳的帳號就不是實際下載的帳號。
- SDK 把 API token 登入標為已棄用（原訂 2026-08-01 之後移除）。2026-11-16 以正式帳號實測，2.3.11 送出的
  API token 仍被接受。FinLab 停止接受時，症狀是所有取表都以 `auth` 結束；屆時要改用 SDK 的 refresh token
  登入，identity 與帳號 governor 的對應要一併重新設計。
- 本機 cache 在 host 的 `/var/lib/findb-finlab-fetcher/cache`（container 內 `~/finlab_db`，同環境的 FinLab consumers
  共用，SDK 以檔案鎖協調）。每張表一個 `.feather`（價格表約 18 MB、成交股數約 30 MB），第二次讀取起旁邊另有
  SDK 的解碼副本 `.decoded`（28–41 MB）；五張表合計約 260 MB。SDK 不寫 `/tmp`。
- 本機有 cache 時只下載差異；沒有 cache 時才整張下載，依壓縮後的檔案大小計費：2026-11-16 實測五張表合計約
  103 MB 配額（`billed_bytes`）。離線以假的 API 重現時曾得到「整張下載」的結果，與真實 API 不符，不可作為估算依據。
- 記憶體：子程序設定 `ARROW_DEFAULT_MEMORY_POOL=system`（Arrow 預設的配置器不立即歸還已釋放的記憶體）。
  以價格表大小的資料（4,808 × 2,800）與假的 API 在本機 Linux container 量測子程序的 RSS 峰值：整張下載約
  430 MB，每日差異更新約 680–710 MB（未設定配置器時約 880 MB）；每日更新時 SDK 先載入本機的舊表，合併後再整張
  讀回。合成資料是不可壓縮的亂數，比真實的表重：2026-11-16 以真實 API、當時 staging 的 container 設定（`--read-only`、16 MB 的 `/tmp`、1 GiB
  記憶體上限）取五張表，整張下載與讀取本機 cache 的子程序峰值都是約 360–375 MB，沒有 OOM。
- 真實資料的每日差異更新（容器的 `memory.peak`，含檔案快取，都沒有 OOM）：staging 在 1 GiB 上限下是
  785–800 MiB（2026-11-13 的 daily）；production 沒有上限，是 940 MiB（2026-11-16 的 daily）。Staging 的上限
  因此已移除（見 `docs/operations/deployment.md`），之後在 staging 啟動 FinLab 時要留意主機的可用記憶體與 swap。

Gateway 對 FinLab 原生 FileStorage 設定 `use_cache=False`，只釋放記憶體中的
DataFrame references，保留既有磁碟檔案與修訂 metadata；不呼叫會刪檔的 `clear()`。
SDK scope 內同時處理呼叫前後的實際 storage 與 package re-export，避免切換 storage 後
舊物件仍保留整份歷史資料。純記憶體 CacheStorage 與自訂 storage 不變，避免清除唯一副本而增加下載。
有效且未變動的檔案仍由磁碟命中；外部更新／過期時遵循 SDK 的 recent merge、hash 檢查及完整下載 fallback，
所有網路使用仍受原有 acquisition／governor 管理。這項調整不保證單一大型 frame 或 CacheStorage 的記憶體上限。
Source API 依 DB-backed credential 的實際 rate limit 執行 429，舊 allocation 不另加 Source 預算。
Full governance client 遇到 429 時依 `Retry-After` 秒數或 HTTP 日期等待；無效值使用既有指數
backoff，等待受 `FETCHER_MAX_RETRY_AFTER_SECONDS` 限制，嘗試次數受 `FETCHER_MAX_ATTEMPTS` 限制。

已安裝的 account ID 可沿用以保留 ledger，provider／credential fingerprint 與 ledger ID 對應
會以 SQLite transaction 持久化；完成首次 pin 後，舊證據檔移除或修改不改用新 ledger，
既有 debt/cooldown 不重設，也不輸出 credential。Twelve Data fingerprint 去除前後空白；
FinLab gateway、identity 與 installed allocation 比對均使用 `credential.strip()[:64]`，
符合 SDK `login(token)`／`get_token` 的前 64 字元選取，長 token 的後綴不另建帳號 ledger。
同一有效 credential 的空白格式變動不另建 ledger。
只合併可由同一有效 credential 證明關聯的 pins：FinLab 包含明確提供與 SDK 等值 installed
token 的 raw、舊去空白與新 SDK 等值 fingerprints；未知或不同實際 key 不合併。Request debt
加總、cooldown 取最大、alias merge 冪等，原 ledger 與 audit 保留；不合併不明身份的 orphan。
Credential 尚無 pin、installed allocation 也沒有可用 account ID 時（新 provider 或換新 credential），以
credential fingerprint 建立新 ledger，只依平台實際配額；既有 ledger 用量與 cooldown 保留供稽核，不猜測、
改標籤或合併匿名債務。不同環境不設分配或預算，平台累計用量與服務端限流仍包含外部用量。
Governor 保留用量、pacing、cooldown；舊 capacity violation/repair 資料保留稽核，正常抓取不再
以它們作前提，也不刪除既有 debt。HTTP／SDK／IPC／R2 大小、格式與 provenance 驗證仍保留；
過大或不合法 response 不得變成成功 payload，但不新增永久 account capacity 封鎖。

Account acquisition protocol v2 對同一 governor 路徑／account 使用跨 process OS advisory lock
及 process thread mutex，從 durable preparation 持有至 operation 完成／durable finalization。
SQLite transaction 只做短暫 ledger 更新，不跨 network／SDK 等待；其他 account 可以同時執行。
HTTP 在 transport send boundary、FinLab 在 `data.get` 記錄 actual start。
Twelve Data HTTP boundary 使用該 client 實際 config credential（保留 raw／normalized pin 合併），
即使環境變數指向另一個 key，account lock、request debt 與 cooldown 都跟隨實際送出的 key。
FinLab SDK 的 `login(token)` 只選取 process-global token，不算上游 acquisition；
正式路徑的 login 與 `data.get` 在 exec'd provider worker 內執行，一次授權涵蓋兩者。
所有 `FinLabSdkGateway` 以 process-wide SDK lock 保護最後授權、login、`data.get`、finalization、
完整回應計量、目標投影與 FileStorage 記憶體快取清理；Acquisition 仍在 `data.get` 後完成，
SDK lock 先於 account lock，不同 explicit tokens 在同 process 依序使用，拒絕授權會釋放 lock。
Account identity 在 login 前建立；SDK 修改的 token environment 在離開 scope 時還原，避免
installed allocation 的環境身份被改寫，成功、拒絕或 SDK error 都遵守此規則。`from_env`
及 central account identity 使用同一 SDK scope 的 installed environment 快照，跨 thread 等待
還原完成；同 thread authorization／data／finalization callback 讀取 scope 前的 token，
不會把暫時 SDK token 當作 installed allocation，也不重入 SDK 鎖。
同 thread 的 recursive gateway dispatch 拒絕，避免授權 callback 改寫外層 token 或造成 deadlock。
持有 account lock 的 callback 僅可唯讀取得全部相關 fingerprints 已 pin 至同一 target 的 identity；
需要建立／合併 pins 時明確拒絕，保留債務，離開 operation 後可正常合併。唯讀路徑不再取得
identity mutex，避免其他 process 正在等待該 account 的 merge 形成反向等待。外部 account lock
內的巢狀 SDK dispatch 拒絕；installed snapshot 只嘗試立即取得 SDK lock，busy 時明確拒絕。
Known requests 原子且冪等計入 actual UTC minute／day；正常拒絕或過期 grant 不增加 known request debt。
下一次開始不得早於前次 completion 加平台 interval，可能比 grant-based pacing 慢。
Cached FinLab bundle／SDK catalogue 不算行情 acquisition；TAIFEX cached report 不另預留 orphan quota。

Durable armed intent 必須在最後 Source authorization 前保存。Current control／credential／scope
授權回應的 `checked_at` 與 HTTP header 相符，server check age／整次 RTT 均小於 5 秒；
immutable header reception origin 在 response hooks／body decode 前取得，local dispatch／child GO
期限最多 50ms，並受 actual minute boundary 與 historical lease expiry 限制。等待、準備延遲、rollover
或 token 過期須重新檢查 quota／Source，最多三次後 fail closed；不能把 child GO 發送時間當成新 origin。
這是有界 fresh check，遠端 stop 與 provider invocation 不構成跨服務 atomic transaction。
Historical 每 item 使用 protected lease／cancellation probe，不延長 lease。

HTTP 429 的 headers 一到就 durable MAX 保存 cooldown，先於 body 讀取。Provider `Retry-After`
秒數／日期採最少 60 秒，最多 `FETCHER_PROVIDER_MAX_RETRY_AFTER_SECONDS`（預設 300，允許 60–86400）；
此 cap 在 armed intent 預先保存。Armed intent 記下它是在哪把鎖下建立的（`lock_scope`，NULL 是帳號鎖；見
[provider work](../architecture/provider_work.md) 的帳號鎖範圍）。只有保護它的鎖已沒有人持有時才算 crash：
自己持有的那把鎖保護的 intent 一定已死，其他範圍的 intent 以不阻塞的試鎖判斷，拿得到才復原（復原後立即
放開），拿不到表示仍在派送，略過；同一 process 另一個 FD 持有也算持有。Crash 尚無 actual-start 證據時，復原者將 armed 轉 unknown，
從 recovery 起至少等待該 cap，並在 armed→recovered 可能區間重疊的 quota windows 各保留一筆 liability。
不偽造精確 start，不重設歷史債務；已知 finalization 不重複計數。Persistence 失敗或無法終止的 SDK
child 保留 lock，直到 process 結束與後續 recovery，避免其他 consumer 越過未確認操作。

首次 Full checkpoint bootstrap 僅傳入與 config 一致的 `APP_ENVIRONMENT`，在 local／staging／production
以離線 `--initialize-state` 建立 SQLite；不載入 Source/provider secrets。已有 checkpoint 跳過初始化。
Full profile 的此步驟僅套用 `full_market` consumer 與 `findb-fetch-full-market` CLI；
部署 inventory、checkpoint 與 rollback 規則集中在 [deployment.md](deployment.md)。
目前只接受統一版 manifest，不執行舊 accepted replay。停止錯誤、查詢不明、遺失 checkpoint 都會阻塞，
不可把缺少觀察當成成功或不存在。

所有 HTTP status 使用 bounded raw-body read 與 provenance／大小驗證；headers 的已知 429
先 durable MAX 保存共享 account cooldown，再讀 body。實際 invocation journal 決定 request debt，
不使用 detached Permit 預先預留行情請求；body／encoding／observer failure 仍保留已開始的 request
及 cooldown。Twelve Data daily／catalogue、官方 universe、TAIFEX fallback report 的非 200 回應
與中途 transport failure 都不得解析為成功 data／universe。201／206 同樣拒絕；錯誤 JSON 只供
遮蔽 secrets 的診斷。HTTP／IPC body 長度是傳輸驗證 evidence，不能代替 provider 計費的 network bytes，
無 counter 時記 unknown／unavailable，不虛構 0 bytes 或退款。Prepared Source drain 保持可完成。

## TAIFEX historical 與日常 catchup

TAIFEX 指定歷史日期回補沿用獨立 historical control plane，操作見
[資料維護](data_maintenance.md#taifex-futures-eod-回補)。日常與 historical 共用日期 CSV 的
raw-first／契約／時段解析；historical 不受 daily control、activation first date 或今日 universe
限制，也不改寫 Full frozen plans；不必停止 TAIFEX control。TAIFEX 與其他 provider 一樣安裝 Full 與
historical 兩個 consumers，共用 Twelve Data image，沒有 provider secret。

## Provider work FIFO

唯一 provider-work 路徑將 Full daily work 拆成 dataset/date，與同 provider
historical／maintenance／retained-raw rerun 共用 PostgreSQL FIFO；整批日期由早到晚入列，沒有 daily
優先權。相同 provider 從官方 universe／catalogue acquisition 前就取得 shared whole-work flock 與
fenced DB owner，一直到所有 accepted runs terminal、完整 proof 與 round settlement committed 才釋放。
其他 providers 可並行。原 profile controls、first dates、frozen expected、calendar decisions 與 checkpoints 保留。

Full control desired running 時仍可建立 historical request；不需以停止 TAIFEX controls 當排他。
停止／cancel 阻止新 acquisition，prepared／accepted work 由原 coordinator 安全排空；quota／FIFO 等待不改
controls，也不回報假 provider failure／no_data。Retryable round 排空後以原 work／scope／budgets 附加到隊尾。
心跳遺失保留原 owner，必須重取同一 shared inode、確認 child 已停止後恢復；不會依 TTL 自動跳下一工作。

兩環境都已切換到 provider work，`PROVIDER_WORK_REQUIRED` 固定為 true、不能關閉，沒有其他相容路徑。
切換紀錄、migration／import、rollback 下限與 preflight 見
[deployment](deployment.md#provider-work-切換)，完整契約與新 provider 必要條件見
[provider work](../architecture/provider_work.md)。「供應商佇列」頁會顯示共用 provider queue、active work、順位、
wait reason、retry／heartbeat；GET projection 不更動 controls、lease 或 audit。

## 港股個股日線

FMP 從 HKEX 名單逐檔抓取，按官方交易狀態決定是否發布。詳見 [HKEX 核對與補缺](hkex.md#港股發布與補缺)。
[FactSet](factset_hk.md) 僅留歷史工作及人工補缺。下文 FactSet daily 的重試與證據規則只適用既有工作。

## Catalog 排程與 frozen deadline

新 plan deadline 與沒有 plan 的 missing-delivery 判定共用 Backend `feed_schedule` resolver。
所有 feed 同一條規則：排程開始後 6 小時，以排程的時區計算（catalog 載入時檢查，不符即失敗）。
換算成台北時間（TAIFEX 為交易日當天，其餘為交易日的下一個日曆日）：

| Feed | 排程 | 完成期限（台北） |
| --- | --- | --- |
| TAIFEX `tw_futures_eod` | 台北 17:00 | 23:00 |
| FinLab `tw_equity_eod`、`tw_etf_eod` | 台北 19:30 | 01:30 |
| FinLab 四條盤中 | 台北 19:35 | 01:35 |
| FinLab `tw_market_panel_early` | 台北 20:00 | 02:00 |
| FinLab `tw_market_panel_late` | 台北 22:00 | 04:00 |
| FMP `hk_equity_fmp_eod` | 香港 22:30 | 04:30 |
| FMP `hk_index_eod` | 香港 20:00 | 02:00 |
| HKEX `hk_equity_official_eod`、`hk_index_constituents`、`hk_index_changes` | 香港 21:05 | 03:05 |
| FMP `us_equity_fmp_eod` | 紐約 17:30（台北次日冬令 06:30、夏令 05:30） | 12:30（美國夏令時間 11:30） |
| FMP `us_index_eod` | 紐約 19:15（台北次日冬令 08:15、夏令 07:15） | 冬令 14:15、夏令 13:15 |
| FMP `us_dollar_index_eod` | 紐約 17:15 | 12:15（美國夏令時間 11:15） |
| FMP `us_corporate_action` | 紐約 08:00（台北當天冬令 21:00、夏令 20:00） | 03:00（美國夏令時間 02:00） |
| TWSE `tw_twse_index_eod`、TPEx `tw_tpex_index_eod` | 台北 18:15 | 00:15 |
| TWSE、TPEx 四個三大法人 feed | 台北 22:00 | 04:00 |

既有 plan 以儲存的 `deadline_at` 判定，不因後續
catalog 修改提早或延後告警。Bounded US 09:15 是另一政策，使用自己的 timezone／day offset。
Dashboard 依 market 分組，逐 feed 顯示交易所當地觸發時間；slot 僅保留交付契約相容用途。

## FMP 市場指數

FMP 提供 76 檔市場指數的日線（港股 3、美股 72、美元指數 1），依發布時間分三條 feed，各一個 dataset，`asset_class` 為
`index`，代號沿用 FMP（例如 `^GSPC`、`DX-Y.NYB`）。名單在 Fetcher 的 `provider_adapters/fmp.py`
（`INDEX_UNIVERSES`），選取依據、排除的標的與實測見 [FMP 導入規劃](../dev/fmp-provider.md)。

| Dataset | 指數 | 排程 | 完成期限 | 交易日曆 |
| --- | --- | --- | --- | --- |
| `hk_index_eod` | `^HSI`、`^HSCE`、`512.HK` | 香港時間 20:00，當天 | 隔天 02:00 HKT | HK |
| `us_index_eod` | 第一批 8（`^GSPC`、`^NDX`、`^DJI`、`^IXIC`、`^RUT`、`^VIX`、`^SOX`、`^NYA`）、主要指數與羅素 12、S&P 500 類股與精選類股 22、產業 10、波動率 14、利率 5、商品 1（`^SPGSCI`） | 紐約 19:15，當天 | 隔天 01:15（紐約） | US |
| `us_dollar_index_eod` | `DX-Y.NYB` | 紐約時間 17:15，當天 | 當天 23:15（紐約） | US |

- 三條 feed 共用一個 control `full_market_fmp_v1`，控制列顯示同一交易日期最早啟動的 feed（香港 20:00）。
- **美元指數獨立排程**（Owner 於 2026-11-25 決定，#713）：`DX-Y.NYB` 幾乎 24 小時交易，紐約約 20:00 之後 FMP 會以
  下一個交易時段的數字覆蓋當日列，原本台北 08:30 的排程正落在覆蓋之後。改在紐約 17:00 結算後的 17:15 抓；FMP
  盤中就有當日列，這時抓到的就是完整的一天。下面的「隔天重抓前一交易日」不納入這條 feed。
- **必須有已發布的交易所日曆**（`calendar_required`）：缺日曆的日期以 `CALENDAR_UNPUBLISHED` 等待重試，
  不以週一至週五代替；同一天另一條 feed 照常規劃。兩環境的港股日曆涵蓋 1987–2027 年，2028 年起要先發布該年日曆。
- **名單**固定，由 Fetcher 以 FMP 的指數清單核對每檔都在、幣別相符後發布；任一檔不符就保留上一份名單。
  名單變動（例如新增標的）由 universe 更新自動發布新的 release，從新 release 的生效日起計入 `expected`。
- **名稱**由 Backend 寫入時自動帶入：`app/services/index_names.py` 列出每檔指數的中文名稱，contract normalizer
  建立 index instrument 時帶入；已存在但名稱為空的 instrument 在下一次寫入時補上，已有名稱（包括手動修改）不覆寫。
  新增指數時把名稱加進同一張表；`backend/scripts/backfill_world_names.py --markets indices` 用同一張表補不再寫入的舊列。
- **休市日的列不寫入**：`DX-Y.NYB`（ICE 期貨）、`^SPGSCI` 週日與美股假日也有列，`^IDCTCRT` 美股假日也有列；
  plan 只依 US 日曆的交易日建立，這些列不會被抓取。
  讀清單遇到 429 或格式錯的回應時，名單工作結算為重試（429 另寫入帳號冷卻），受每件工作的重試次數限制；
  401 等不可重試的 HTTP 錯誤結算為失敗。
- **每日抓取**：每檔指數呼叫一次 `historical-price-eod/full`。回應沒有目標日那一列時視為尚未發布，在發布
  重試窗口內重試；FMP 沒有「定案」標記，發布當下的成交量只是初值，由「隔天重抓前一交易日」更新。
  每檔指數各自發布（adapter 的 `publication_per_member`）：尚未發布的那檔只延後自己，同一輪其他指數照常抓，
  這一輪結束後若仍有未發布的指數，整份工作 15 分鐘後重試；窗口結束仍未發布的指數轉為 manual，不影響其他指數。
  整份一起發布的 provider（FinLab、Twelve Data 等）維持「第一檔未發布就結束這一輪」。
- **暫時值視為尚未發布**（#892）：FMP 算完全天之前，可能先放出「高＝低＝收、開盤不等於收盤」的列，開盤通常
  沿用前一交易日收盤（`^W5000` 2026-12-02、12-07 各出現一次，正確值由隔天重抓前一交易日補上）。這種列開盤落在高低區間外，
  DQ 一定擋，所以 Fetcher 把它當成尚未發布（`fmp_row_provisional`）：每日工作照上一點重試，回應不存成可重用的回應，
  下一輪重新問 FMP；歷史回補的過去日期記為 `invalid`／`row_structure_invalid`。開高低收全部相等的列是真的沒有變動，照常寫入。
- **重試窗口與完成期限**：完成期限與所有 feed 相同，固定為排程後 6 小時
  （`COMPLETION_DEADLINE_HOURS_AFTER_SCHEDULE`）；尚未發布的指數每 15 分鐘重試，直到期限前 30 分鐘
  （美股組到紐約次日 00:45，台北冬令 13:45、夏令 12:45、港股組到隔天 01:30 HKT），期限時仍有缺漏或受阻成員就判為逾時。
- **只有收盤可信的指數**（`app/services/index_quality.py` 的 `CLOSE_ONLY_INDICES`，Owner 於 2026-11-25 決定，#713）：
  `^NYA`、`^RUT`、`^RUA`、`^RLG`、`^RLV`、`^SPXEW`、`^PSE`、`^XAX`。2026-10-20～11-24 與 Yahoo 比對，收盤全部一致，
  開高低在 25 天中有 13～21 天不同；這些指數沒有可靠的官方開盤價，各家自行補值（Yahoo 多半填前一天收盤），
  最高、最低也被補出的開盤帶歪。開高低照 FMP 原值寫入，每列加 DQ warning `INDEX_OHL_UNRELIABLE`（不擋寫入），
  Serve `/eod` 說明也標示只有收盤可信。新增指數時先比對，有同樣情況的加進名單。
- **成交量**照 FMP 原值寫入，0 就是 0。FMP 的指數成交量不是一致的數列（例如 `^RUT`、`^NYA` 多數日子與
  `^GSPC` 相同，`^HSCE` 2024-10-08 起單位改為千股），使用前請看導入規劃的說明。
- **隔天重抓前一交易日**（Owner 於 2026-11-26 決定，#680；`app/services/previous_day_refetch.py`）：
  - **原因**：FMP 發布當下的成交量是初值，約一天內才補齊或修正。2026-11-24 的比對：港股 `^HSI`、`^HSCE`
    每天都存成 0；美股 `^GSPC` 少 58%、`^IXIC` 少 12.5%、另有 3 檔存成 0。收盤每天都正確。
  - **做法**：`hk_index_eod`、`us_index_eod` 建立當天的 plan 後，Backend 替前一交易日建立一筆一般的歷史回補。
    前一交易日是同一 dataset 最近一份更早的 plan，所以週一補上週五、假日跳過。請求鍵
    `previous-day-refetch:<dataset>:<日期>`、建立者 `system:previous-day-refetch`，由 `findb-historical-fmp`
    執行，daily 優先。較新的抓取整列覆蓋舊值，殖利率的三位小數也一起更新。
  - **時間點**：港股在隔天 20:00 HKT（收盤後約 28 小時，成交量在隔天 10–11 HKT 補上）；美股在下一個美股交易日紐約 19:15
    （收盤後約 27 小時 15 分；版本跳動約 12.5 小時結束，最晚看到的成交量修正約 26.5 小時）。
  - **不重抓**：feed 的第一份 plan；前一份 plan 建立時已比交易日晚 48 小時以上（重新啟動後補抓的日期，
    抓取時已是修正後的值）；`us_dollar_index_eod`。回補建立失敗只記 `previous_day_refetch=failed`，不影響當天的 plan。
  - **成交量 0 不覆蓋**（`index_quality.zero_volume_keeps_stored`）：FMP 指數的 0 不覆蓋同一 source 已存的非 0
    成交量，開高低收照常更新；手動回補拿到成交量是 0 的版本時也一樣。
  - 每天多出港股 3、美股 72 個請求，Dashboard 的回補清單每天多兩筆。
- **歷史回補**以建立請求時的名單服務每一天（`current_release`），每天的請求數為港股 3、美股 73；進度見 #800。
  交易所日曆已補到 HK 1987、US 1953 年起（見「有效日曆與每日政策」）。Production 回補窗口依 catalog 可回到
  2000 年前後（一筆 request 最多 366 天），staging 31 天。早於指數起始日的日期，該指數仍列為成員並呼叫 API，
  當天記為 partial；資料不受影響（Owner 11-28 決定不依起始日排除成員）。

## 美股日線：FMP 為主、Twelve Data 補缺

美股個股日線由 FMP 每日抓取，Twelve Data 只補 FMP 沒有的標的（#932，Owner 於 2026-12-16 決定）。在這之前的日期是
Twelve Data 每日抓取、FMP 補缺（#852）。兩個 dataset 寫入同一張 `market_data_eod`，Serve 依市場與資產類別讀取，
不分來源。

| | 每日抓取（擁有計畫、名單與完整度） | 補缺（只走回補） |
| --- | --- | --- |
| 切換後的日期 | `fmp`／`us_equity_fmp_eod`，執行線 `equity` | `twelve_data`／`us_equity_eod` |
| 切換前的日期 | `twelve_data`／`us_equity_eod` | `fmp`／`us_equity_fmp_eod` |

對照表在 `app/services/complement_feeds.py`（`COMPLEMENT_FEEDS`），兩個方向都列：每一組記錄補缺的 feed、它的代號寫法、
成員被補到時的理由與補缺排程規則。一個日期的主要來源是擁有當天每日計畫的 feed。

### 每個交易日的流程

除 Twelve Data 補缺外，時間都是紐約時間，隨美國夏令時間移動；台北時間冬令加 13 小時、夏令加 12 小時。

| 時間 | 動作 | 由誰執行 |
| --- | --- | --- |
| 17:30（收盤後 1.5 小時） | 第一次抓取：下載一次 `eod-bulk`，把檔案裡有的成員逐檔交付，約 40 分鐘 | `findb-full-market-equity-fmp` |
| 20:00（收盤後 4 小時） | 完整覆蓋：同一天全部成員再抓一次，覆蓋已寫入的值並補上新出現的成員 | `findb-historical-equity-fmp` |
| 23:30 | FMP 交付截止。完整即完成，仍有缺口則顯示「待補缺」 | |
| 台北次日 18:00 | Twelve Data 補缺，只抓缺口 | `findb-historical-twelve-data` |

- **名單**：FMP 的 maintenance 在排程前讀 Nasdaq 兩份官方清單，建立並發布當天名單，規則與 Twelve Data 的名單共用
  （`full_market_universe.parse_nasdaq`）；`provider_symbol` 是代號把 `.` 換成 `-`（`BIO.B` → `BIO-B`）。
  每日工作要等當天名單（`DAILY_UNIVERSE_REFRESH_PENDING`），FMP 的指數名單固定，不等。
  - 名單範圍是 Nasdaq 清單與名稱規則，沒有 Twelve Data 目錄的商品類型可以再縮小。2026-12-16 的比對，比切換前的
    名單多 339 檔（318 檔封閉式基金、20 檔特別股類、1 檔權證），FMP 都有資料，Owner 決定納入。
  - 切換前每天另外抓的名單外補充代號（#629，約 700 檔已不在官方清單的代號）不再每日抓取（Owner 同日決定）。
- **第一次抓取**（daily plan）：
  - 檔案是整份名單共用的。尚未發布、下載失敗、429 或內容不完整（`fmp_bulk_unavailable`）都是整輪依發布重試的
    間隔（15 分鐘）等待，不記在任何成員上，也不讓下一個成員再下載一次；憑證或方案被拒、檔案超過大小上限則結束這份工作。
  - FMP 會邊寫邊提供當天的檔案：2026-12-14 收盤後 30 分鐘的檔案只有 3,789 列，其他時點是 6.4～7.1 萬列。
    名單成員出現不到八成的檔案視為尚未發布，同樣整輪等待，也不會留在 journal 裡重播。
  - 檔案已發布但沒有某個成員的列時（`fmp_no_source_row`），先讀一次 Nasdaq 停牌清單（一輪只下載一次，原始內容
    存入 raw）：停牌日早於交易日、交易日前尚未復牌的成員以該筆停牌為證據回報 `no_data/halted`（#932），與下表
    `halted` 的條件相同。2026-12-16 檔案沒有列的 14 檔中有 10 檔是這種長期停牌（EFTY、SVA 等）。
  - 其餘沒有列的成員回報為受阻（`no_source_row`）並結束，這一輪不再重試，其他成員照常：FMP 沒有這列不代表當天
    無交易，所以不記 no_data。留給完整覆蓋與 Twelve Data 補缺。清單讀不到、內容無效或 Source 拒收證據時也是受阻。
    2026-12-16 對照正式名單的量測：收盤後 4 小時的檔案只缺名單 5,520 檔中的十幾檔（多為 Nasdaq 的小型外國發行人）。
  - 整份名單處理完、還有成員沒有資料時，這份 daily 工作以 `partial` 結算（所有逐成員抓取的每日工作都一樣，見
    [provider work](../architecture/provider_work.md)），初值被 DQ 擋下的成員也一樣，回報為受阻（`normalization_failed`）。當天的最終結果看期限時的 plan，不看這份工作的狀態。
- **完整覆蓋**（`app/services/same_day_overwrite.py`）：FMP 在收盤後 1.5 小時的開高低收約九成已定案，3 小時後約
  97%（#926 的量測），所以每天再抓一次。
  - 建立 daily plan 時排入一筆同一天、`member_scope=all` 的回補，可執行時間設在收盤後 4 小時（提早收盤日依當天的
    收盤時間）。request key 為 `same-day-overwrite:us_equity_fmp_eod:<日期>`，建立者 `system:same-day-overwrite`，
    每個日期只排一次。
  - 建立時已經超過收盤後 4 小時的 plan（停機後補建）本身抓到的就是定案值，不再排。
  - 它是一般的回補，走 FMP `equity` 執行線的 historical consumer：較新的抓取覆蓋同一家較舊的列。完成後這一天
    FMP 不再抓。排入失敗只記 `same_day_overwrite=failed`，不影響當天的 daily。
- **Twelve Data 補缺**（`app/services/complement_backfill.py`）：
  - 自美股交易日下一個日曆日的台北時間 18:00 起排入一筆
    `us_equity_eod` 的回補，request key `complement:us_equity_eod:<日期>`，建立者 `system:complement-backfill`。
  - 名單借用 FMP 同日 plan 的 release；預設只補缺口：當天已有列的成員（不論來源）與已有 no_data 證據的成員不抓。
  - Dispatcher 的監控迴圈每輪（`DELIVERY_MONITOR_SECONDS`，預設 60 秒）在掃描前排入到期的日期，只在 FMP 的
    scheduler control 為 running 時排；FMP 每建立一個 plan 也排一次（不含這份 plan 自己），停機後恢復時補上期間
    到期的日期。每次回看最近 7 個已到期的 plan，每個日期只排一次。
  - 週五交易日於週六補缺，全年固定 UTC 10:00。實際抓取時間取決於佇列與配額。
  - FMP 截止後仍有缺口，在等待排入、排隊或執行期間顯示「待補缺」，不計逾時。補缺完成、部分完成、失敗或取消後，
    監控依 FMP 的最新摘要判定，仍缺才告警。沒有 plan 或未排入且已超過七個 plan 回看範圍的日期照常告警。建立失敗只記
    `complement_backfill=failed`，不影響 FMP 的 plan，下一輪再排。
- **完整度**：FMP 的 plan 把 Twelve Data 寫入的成員算成有資料（`classify_plan` 記為 `data`，理由
  `twelve_data_complement`；成員原本記錄的 outcome 不變），Twelve Data 的 run 寫入後重算該 plan 的摘要。
  兩家都沒有資料的成員，Twelve Data 的回補交出無資料證明（含它讀到的 Nasdaq 停牌紀錄）時記為 `no_data`，
  其餘維持 `missing`。
- **缺口容許**（`app/services/gap_tolerance.py`，Owner 2027-01-01 決定）：
  - 規則：Twelve Data 補缺結算後，missing 加 blocked 不超過 plan 預期成員數的 1%（約 5,850 檔時最多 58 檔）時，
    不開缺漏告警，feed 也不算逾期，所以 `FeedFreshnessHealthy` 不會觸發。已開的告警在下一輪掃描時關閉，
    `details.code=WITHIN_GAP_TOLERANCE`，並記下關閉當下的 expected、missing 與 blocked。
  - 缺口仍然保留：補不到的成員保有各自的 outcome 與原因（例如 `no_source_row`、`normalization_failed`），
    plan 仍算未完成（Dashboard 完整度顯示「未完成」而不是「逾時」，freshness 為 `partial`）。
    Admin plan summary 回傳 `gap_tolerated=true`，`gaps` 照常逐檔列出。
  - 背景：2026-12-22～12-31 每天有 1～4 檔兩家都沒有資料，多為發行前交易代號（`KBR.V`、`TZIC.V`、
    `FLEXV`）或已停止交易的代號（`ENGY`、`IPXX`）。
  - FMP 港股個股日線（`hk_equity_fmp_eod`）容許 2.5%，規則見 [HKEX 核對與補缺](hkex.md#t3-缺漏告警)。其他 feed 不適用。

### Twelve Data 的角色

- `us_equity_eod` 在 catalog 是 `acquisition=false`、沒有排程與期限，只保留 historical。Twelve Data 的
  Source credential 仍涵蓋它；每日排程、admission、readiness、名單更新與 Source `execution-config` 只看每日抓取的
  feed（`acquisition_scopes()`／`PROVIDER_ACQUISITION_SCOPE`），所以 Twelve Data 不再出現在這些範圍裡。
- **Control 保留**：`full_market_twelve_data_v1` 與它綁定的 `us_equity_eod` 不動。回補只要求 provider 的 control
  存在，不要求 running；這個 control 沒有每日資料集，freshness 固定是 `not_due`。停止後無法再啟動（啟動條件要求
  每日抓取範圍），不影響補缺。
- **每日 consumer 保留**：`findb-full-market-twelve-data` 不跑每日流程，只維持 control 的心跳，並把佇列裡還屬於它的
  daily、maintenance 工作結清（這些工作只有每日 consumer 能領，留著會擋住同一條執行線的回補）。
- **名單不再更新**：Twelve Data 不建立也不發布新的 `us_equity_eod` 名單，回補一律借用 FMP 當天的 release。
- **切換前的計畫**：Twelve Data 已建立的 plan 與告警保留。完整度矩陣仍列出它到最後一份 plan 為止的日期，
  查詢範圍晚於最後一份 plan 時不再列出這一列。
- Twelve Data 的每日程式（名單、重試與保護）在 production 穩定後另行移除。在那之前要退回 Twelve Data 每日抓取，
  以新的 PR 把 catalog 與 `OVERWRITE_FEEDS` 改回去；FMP 的 `equity` 執行線用過之後不收回
  （見[部署文件](deployment.md#fmp-美股每日-feed-與-equity-執行線)）。

### 名單借用與優先序

- **回補的名單依日期決定**：自己沒有當天的計畫而對方有，就借用對方當天的計畫與 release，代號轉成自己的寫法；
  自己有當天的計畫就用自己的。兩邊都沒有計畫的日期，自己有 release 就用自己的，沒有才借對方的。
  - 借來的名單包含對方的 mapping gap；不納入之後的 release 多出來的成員（supplement）。
  - 領取工作時依綁定的 release 屬於誰判斷名單是不是借來的，所以切換當下還沒跑完的回補不受影響。
  - 預設只補缺口，也可以指定代號或全部重抓。
- **優先序**：兩個 dataset 宣告同一份 `source_precedence={"fmp": 1, "twelve_data": 1000}`（數字小的優先）。
  - Twelve Data 不會覆蓋 FMP 的列，不論抓取時間。
  - FMP 寫入時會覆蓋 Twelve Data 的列；同一家較新的抓取覆蓋自己較舊的列。
  - 列的 `source_priority` 取自寫入它的 dataset 的設定。`741a8915182d` 之前 `us_equity_eod` 沒有宣告
    （Twelve Data 的列是預設值 1000），`us_equity_fmp_eod` 宣告 `["twelve_data","fmp"]`（FMP 的列是它在清單裡的
    位置 1），實際結果與現在相同；2026-12-16 production 的設定與近一個月的列都是這組數字。
- **切換前的日期**（Twelve Data 的 plan）：
  - `us_equity_fmp_eod` 已完成的 run 寫入的成員，`classify_plan` 記為 `data`，理由 `fmp_complement`；#827 的
    缺口判斷不再選它，Twelve Data 回補日期的完成判斷把它算入（proof 另記 `complemented`），只剩 FMP 已補成員的
    回補日期由 `partial` 改為 `completed`（`recheck_citing_dates`）。回補結案時另一方已寫完剩餘缺口的日期，
    直接以 `completed` 結算。這兩項判斷對兩個方向都適用。
  - 這些日期不再自動排入補缺：自動排入只對 catalog 有每日抓取的那一方做。要補時由 Owner 建立
    `us_equity_fmp_eod` 的回補。

### FMP 檔案與數值

- 每個日期呼叫一次 `eod-bulk`（約 4 MB 的 CSV、7 萬列），gzip 後以 `csv_gzip` 存一份 raw（`.csv.gz`），所有成員都引用
  這一份；回補完成證據也接受這種 raw（#858）。
- 回補時，檔案裡還沒有該日期的列，整個日期稍後重試（`fmp_bulk_not_published`）；檔案已發布但沒有某個成員的列，
  記為 `missing/no_source_row`。抓整個市場（名單對得到代號的
  成員 1,000 檔以上）且日期在 2 天內時，名單成員出現不到八成的檔案同樣視為尚未發布；補缺口只問少數成員，
  較舊的日期不會再變，都不套用。
- 成交量有小數時無條件捨去（FMP 偶爾給 `35.07947` 這類值）。
- 當天沒有成交的標的，FMP 與 Twelve Data 一樣給一根開高低收都等於前日收盤的 K 棒，照一般資料寫入。
- 事後重抓較舊的日期，FMP 的全市場檔是分割調整後的值，所以之後有分割的標的改存 FMP `non-split-adjusted` 的
  未調整價；同一天已存、在分割生效前抓到的 FMP 列保留不覆蓋（Twelve Data 的列照樣取代）；讀數不符或大幅跳動只記 warning 與稽核旗標，不擋寫入（Owner 2026-12-28，規則見
  [公司行動設計](../dev/corporate-actions.md#現行規則2026-12-28-起)）。分割與股息以 Serve `/corporate-actions` 查詢。
  Twelve Data 補缺有 #926 的問題：每日補缺在次日開盤前抓前一天，只有補缺的標的隔天分割時才會遇到；Owner 於
  2026-12-16 接受這個風險。

## HSIL 恒指參考資料

`hkex` runtime 另外讀取恒生指數公司（Hang Seng Indexes Company，下稱 HSIL）在 hsi.com.hk 公開的文件，提供港股的
HSICS 產業分類與恒指各指數的成分股。Source provider 名稱維持 `hkex`，實際發布者記在 `document.publisher = "hsil"`
與文件網址。部署與 migration 見 [HSIL 恒指參考資料 feed](deployment.md#hsil-恒指參考資料-feed)，Serve 端點見
[API 使用說明](../api/api_usage_guide.md)。

### 範圍與使用限制

- **僅供內部使用**：HSIL 的指數資料若要對外轉發，需要另簽授權。HSIL 的 PDF 中繼資料標示「不允許擷取文字」，
  Owner 於 2026-11-24 確認維持「僅內部使用、可以擷取」。
- **兩種資料**：HSI 與 4 個分類指數、HSCI 與 12 個 HSICS 行業指數的成分股（含權重）；HSICS 分類只到行業層，
  由 HSCI 行業指數的成員推得，只有 HSCI 成分股（約 580 檔）有分類。
- **不收檢討結果新聞稿**：每日報告與變動檔已涵蓋所有已生效的名單、權重與分類；新聞稿只多尚未生效的預告，
  而且是自由格式文字。之後需要預告時再加回。
- HKEX 沒有可下載的產業清單；HKEX 個股報價頁的 widget 要用頁面 token 逐檔查詢，網站條款也禁止未經書面同意的
  自動擷取，所以不用。

### 來源

公開 HTTPS GET，不需認證，前綴 `https://www.hsi.com.hk/api/wsit-hsi-ddoc-ea-public-website-proxy/v1`。

| 文件 | 取得方式 | 內容 |
| --- | --- | --- |
| 成分股表現 PDF（每個交易日一份，HSIL 只保留約 36 個交易日） | 清單 `/product-data/pub/series/metadata/v2?data=dailyReport&seriesCode=hsi\|hsci`（reportType `con-pdf-1`）；下載 `/content/gcs/download?resource=<url>` | HSI：95 檔與四個分類指數的權重。HSCI：約 580 檔，含 HSICS 行業代碼、中英文名稱與權重 |
| 成分股變動 xlsx | `/content/gcs/download?resource=/public-website/webapp/contents/en/indexes/hisConstituent/{hsi\|hsci}/hist_{hsi\|hsci}.xlsx` | 每個指數一個 sheet，逐筆列出已生效的加入或刪除與變動後檔數；只有現行版本 |

- GCS 下載沒有 ETag、Last-Modified 與 Content-Length，文件 evidence 的這些欄位為空；文件歸檔在
  `reference_document_archive`，與 HKEX 的 `exchange_report_archive` 分開。
- **D 日快照包含生效日 ≤ D 的變動**：例如 02555 在 2026-10-23 生效刪除，10-22 的 HSCI 快照仍有它，10-23 沒有。
- **變動 xlsx**：`Count` 欄是當日同一動作的筆數；HSI 從 2008-10-08 起，HSCI 從 2008-09-08 起，行業指數各有起點
  （例如非必需性消費、必需性消費始於 2019-10，醫療保健始於 2020-03），起點之前不推算。

### 排程與完成判定

- 兩條 feed 都是固定成員的 daily plan，香港 21:05 抓當天、期限隔日 03:05，和 `hk_equity_official_eod` 共用
  `full_market_hkex_v1`：
  - `hk_index_constituents`（`index_constituents.v1`）：成員 `HSI`、`HSCI`，各為當天的成分股表現 PDF。
  - `hk_index_changes`（`index_constituent_changes.v1`）：成員是 18 個指數代碼，各為變動 xlsx 的一個 sheet。
- 契約的 `data_date` 是觀察日；`document.document_date` 是內容所屬日期，不得晚於觀察日。成分股報告的
  `document_date` 要等於 plan 交易日；變動 xlsx 的 `document_date` 是整份 workbook 最晚的生效日。
- **成員鍵取自 batch**（`document.series` 轉大寫、`index.code`），不取自資料列；Backend 以
  `_validate_reference_member` 檢查成員屬於該 part 凍結的名單，且等於名單的 `provider_symbol`，不套用 unlisted
  規則。只有 `completed` 的 run 算成員已交付；重送相同或較舊的文件時文件仍已保存，照樣算數。
- **historical 為 `unsupported`**：Fetcher 的 historical 路徑會改成 `backfill`，參考文件契約只接受
  `full_snapshot`；變動 xlsx 只有現行版本，回補過去日期只會重送同一份。HSIL 已移除的過去報告只能從歸檔匯入
  （見下方）。
- **已知限制**：Fetcher 回報 `document_later_than_date`（workbook 已列出晚於交易日的生效日，例如首日設在 xlsx
  最新生效日之前）或 `missing_symbol`（HSIL 移除 sheet）的成員會是 blocked，plan 不會完成。
- 發布時間沒有逐日實測（下載服務不回 Last-Modified）；21:05 尚未發布時依發布重試窗口重試到期限前 30 分鐘。

### Fetcher 解析

- **PDF**：用 pdfminer.six 讀出每個字元的位置，依「左緣在哪一欄之後」歸欄、依「上方最近的交易日」歸列（HSCI
  約 3～6 秒，HSI 約 0.5 秒）。pypdf 會把相鄰欄位併成一段，HSI 分類指數的權重欄只印所屬那一欄，純文字抽取無法
  分辨，所以不用。
  - 解析在子程序中執行，上限 120 秒，避免異常文件卡住 hkex 的日線。
  - 每頁的表頭、頁尾要和已知版面相同，否則整份拒收（`HsilFormatError`，work failed）；比對前做 NFC 正規化
    （部分報告把「易」畫成相容字 U+F9E0）。HSCI 報告另列的大中小型股等 5 個指數不交付，未知的指數一律拒收。
  - **名稱**：名稱欄先印英文再印中文，中文名從「第一個全形或中日韓字元之前的最後一個空格」開始；沒有中日韓字元
    時，只有「同一名稱印兩次」才切分，其他情況不交付名稱。
- **xlsx**：共用的 `findb_fetcher.xlsx` 依 `workbook.xml` 的 sheet 順序讀取。sheet 標題要和凍結的指數中英文名稱
  相同；變動列從表頭下兩列開始，到第一列不是日期為止，之後只能是附註。
- **權重合計容許值** `max(0.1, 0.0116 × √檔數)`（約四倍標準差；580 檔約 0.28，95 檔約 0.11）：HSCI 權重各自
  四捨五入到小數兩位，合計曾為 99.85～99.88。
- Raw 格式 `pdf_gzip`、`xlsx_gzip`，由 Fetcher 壓縮（`mtime=0`）。

### 寫入與重建

- **Canonical 表**：`index_definition`、`index_change_event`、`index_snapshot`／`index_snapshot_constituent`，以及
  重建產生的 `index_membership`、`index_membership_build`。
- **代碼**一律保存 5 碼 symbol；`instrument_id` 依成員區間對應、可為空，不自動建立 instrument。只有區間延續到
  快照期間，或區間結束時該 instrument 已有日線，才對應到 instrument，以免代碼重複使用造成錯配。
- **重建**：每次交付以該系列已存的全部快照與變動重建，交付順序不影響結果；同一系列的歸檔、寫入與重建在同一把
  advisory lock 下進行。輸入摘要包含 `RECONSTRUCTION_VERSION`（`app/services/index_membership.py`）與變動的名稱，
  輸入相同時略過；改變推算方式時調高版本，各系列在下一次交付時重建。
  - 有快照的日子以快照為準（`index_membership_build.observed_from` 是第一份快照日）；更早的日子由變動回推，Serve
    標 `derived: true`。成員區間 `valid_from` 為空代表「在 HSIL 最早紀錄之前」。
  - 成員名稱依區間取：區間內快照列出的名稱，沒有快照時用該區間加入或刪除事件上的名稱，沿用的代碼不會帶到別家
    公司的名稱。
- **HSIL 資料特性**（重建時處理）：
  - **臨時櫃台**：合股或拆股期間改以 HKEX 保留的 02900–02999 代碼交易，快照照實列出，xlsx 只記正式代碼（例如
    02963 換成 01440）。依快照中「同一天一出一入」的交換對回正式代碼，同一天多組交換時以同一行業指數配對；看不到
    交換時依公司名稱（忽略大小寫與空白）在該系列只對到一個正式代碼才採用。xlsx 以臨時代碼記的加入或刪除（例如
    2026-03-09 的 02910、02911）同樣依名稱改記，對不到時記 `temporary_counter_change_unpaired`。每段出現期間各自
    配對。Serve 回傳權重時，成員當天以臨時代碼交易就取報告中名稱相同的臨時代碼列。
  - **待售股份（Detached Sec）**：以實物分派的股份在可出售前以 0 權重列入快照，不算成分股。99999 與名稱以
    「Detached Sec」開頭的列一律排除，不論列在哪個代碼下（例如中旅分派在 2026-11-19～25 列在 99999、11-26 列在
    01821）。
  - **同一天以同一代碼刪除再加入**（例如 2015-03-18 長和重組的 00001）不是錯誤，成員區間在當天切成兩段。
- **舊版文件**：同一天的報告或同一指數的變動檔，晚到的是較舊版本時不取代較新版本，記 `INDEX_DOCUMENT_STALE`
  warning；文件沒寫父指數或行業時保留已存的值。
- **DQ**：單份文件自相矛盾（權重合計超出容許值、成員不在父指數內、行業欄與行業指數不符）時整份擋下；文件之間不一致
  時記 warning，每個規則與指數各一筆，附前 20 例，不擋寫入。
- **xlsx 本身的已知缺口**（無法從資料推斷正確日期，維持 warning）：
  - 06878 DIFFER GROUP 在 2022-03-07 加入後沒有刪除紀錄，也不在快照中：推算的 HSCI 與地產建築業在
    2022-03-07～2024-01-02 少 1 檔。
  - 02156 C&D PROPERTY 在 2021-01-04 刪除，但加入的紀錄沒有列出：推算的 HSCI 在 2020-12-22 以前、地產建築業在
    2020-09-07 以前多 1 檔。

### 歸檔匯入

HSIL 只保留約 36 個交易日的報告。要補 HSIL 已移除的日期，只能從事先保存的歸檔匯入；2026-11 已用 Owner 本機
歸檔匯入兩環境 2026-10-02～11-27 的成分股報告，匯入後已刪除主機與本機的歸檔，目前沒有可匯入的副本。

- `HSIL_DOCUMENT_ARCHIVE_DIR` 設定時，HKEX runtime 讀歸檔的 `manifest.json`：plan 交易日在歸檔中有
  `constituent_reports/{series}/{日期}_con_*.pdf` 時改用歸檔，不向 HSIL 下載。以 manifest 的 SHA-256 核對原檔，
  並要求 manifest 記錄的網址正好是同一個檔名的 HSIL 下載網址，不符或同一日期有兩份報告時整份拒收。歸檔沒有的
  日期照常向 HSIL 下載；文件 evidence 的網址、ETag 與 Last-Modified 取自 manifest。只用於成分股報告，變動 xlsx
  一律向 HSIL 下載。
- Fetcher 主機有 `/var/lib/findb-hsil-archive/manifest.json` 時，部署把該目錄唯讀掛進 `findb-full-market-hkex` 並設定
  `HSIL_DOCUMENT_ARCHIVE_DIR`；historical 與其他 provider 不掛，目錄是 symlink 時部署失敗。
- 步驟：
  1. 停止 `full_market_hkex_v1`。
  2. 把歸檔複製到 Fetcher 主機的 `/var/lib/findb-hsil-archive/`（root 擁有、目錄 0755、檔案 0644，容器以 10001
     讀取），以同一個 accepted bundle 重新部署 Fetcher（staging `fetcher-cd.yml` replay，production
     `fetcher-production-cd.yml` rollback，bundle key 用 `fetcher/production/accepted/...`），讓 consumer 帶上掛載。
  3. 把 `hk_index_constituents` 的首日與名單生效日改到要補的第一天，Owner start；runtime 從首日逐日補 plan。
     `hk_index_changes` 的首日不得早於 xlsx 的最新生效日，否則該日 blocked（`document_later_than_date`）。
  4. 補完後停止 control、刪除主機上的目錄，再重新部署 Fetcher 移除掛載與環境變數，最後 Owner start。

## TWSE／TPEx 官方指數與三大法人

`twse` 與 `tpex` 讀取臺灣證券交易所與證券櫃檯買賣中心的公開網頁，提供加權指數、櫃買指數，以及兩個交易所的
三大法人市場彙總（金額）與個股買賣超（股數）。乖離率由 Serve 依 canonical 收盤價即時計算，不另存。部署與
migration 見 [TWSE 與 TPEx provider 加入](deployment.md#twse-與-tpex-provider-加入) 與
[三大法人 feeds](deployment.md#twse-與-tpex-三大法人-feeds)，契約見
[`institutional_flow_summary.v1` 與 `institutional_flow_stock.v1`](../architecture/ingress_contracts.md#institutional_flow_summaryv1-與-institutional_flow_stockv1)，
Serve 端點（`/serve/eod/bias-ratios`、`/serve/institutional-flows`、`/rankings`、`/summary`）見
[API 使用說明](../api/api_usage_guide.md)。

### 範圍與決定（Owner，2026-11-24）

- **僅供內部使用**。
- **兩個 provider**，各自的 Source credential、control、consumer 與速率。一個 dataset 只能有一條 Source feed（seed
  規定、排程投影只取第一條、首日以 dataset 為單位），所以兩檔指數各一個 dataset，Serve 允許同一個
  `(market_eod, TW, index)` 範圍有多個 dataset（#715）。
- **指數代號** `^TWII`（加權指數）、`^TWOII`（櫃買指數），不收 `^TSE50`；`asset_class` 為 `index`、幣別 TWD、
  TW 日曆，`calendar_required`。
- **個股表整張收，含權證**：TWSE T86 用 `selectType=ALL`（`ALLBUT0999` 會排除權證），TPEx dailyTrade 用
  `sect=AL`。以代號儲存，只有對得到既有 TW 股票或 ETF 的列才連 instrument，不替權證建 instrument。
- **一列自相矛盾就整張擋下**（DQ error），等重抓。官方「三大法人合計」不含外資自營商：兩邊附註都寫明外資自營商
  已計入自營商。
- **乖離率**：(收盤 − SMA_n) ÷ SMA_n × 100，均線固定 5／10／20／60／120／240，原始收盤價，範圍是 TW 股票、ETF 與
  指數。
- 和 #564 FinLab 第二波重疊的三項（`taiex_total_index`、兩張三大法人彙總）改由官方來源取得，已從 FinLab 第二波移除。

### Feeds 與排程

| Dataset | 來源端點 | 排程（台北） | 完成期限 |
| --- | --- | --- | --- |
| `tw_twse_index_eod`（`^TWII`） | `/rwd/zh/TAIEX/MI_5MINS_HIST`＋`/rwd/zh/afterTrading/FMTQIK`（月資料） | 18:15 | 隔日 00:15 |
| `tw_tpex_index_eod`（`^TWOII`） | `/www/zh-tw/indexInfo/inx`＋`/www/zh-tw/afterTrading/tradingIndexRpk`（月資料） | 18:15 | 隔日 00:15 |
| `tw_twse_institutional_summary` | `/rwd/zh/fund/BFI82U` | 22:00 | 隔日 04:00 |
| `tw_twse_institutional_stock` | `/rwd/zh/fund/T86` | 22:00 | 隔日 04:00 |
| `tw_tpex_institutional_summary` | `/www/zh-tw/insti/summary` | 22:00 | 隔日 04:00 |
| `tw_tpex_institutional_stock` | `/www/zh-tw/insti/dailyTrade` | 22:00 | 隔日 04:00 |

- 期限都是排程後 6 小時。
- 四張三大法人表原本排在 TWSE 彙總 15:30、個股 16:45、TPEx 17:30，取 2026-11-25～27 每分鐘觀測的最後一次變動
  時間加 15 分鐘，再進位到 15 分。2026-12-17 發現交易所在這些時間之後還會修正當天的投信買進、賣出（兩邊的彙總與
  TWSE 個股表都有，12-04～12-17 每天都不同；隔天才抓的日期則一致），所以 2026-12-18 先全部改到 22:00，等量出
  最後一次修正的時間再調整（#948）。下表是 11-25～27 的觀測：

  | 端點 | 第一次出現 | 最後一次變動 |
  | --- | --- | --- |
  | 加權指數 | 13:42～13:44 | 同左 |
  | 櫃買指數 | 13:48～13:51 | 同左 |
  | TWSE 彙總（BFI82U） | 15:03～15:12 | 同左 |
  | TWSE 個股（T86） | 16:18～16:21 | 之後只有列的順序變動 |
  | TPEx 彙總、個股 | 約 15:03 | 每天 17:14～17:15 修正一次外資買進、賣出（買賣超不變） |

- 兩檔指數原本是 14:15，2026-12-15 加上市場成交量值後改到 18:15（#928），依當天實測：

  | 端點 | 第一次出現 | 之後 |
  | --- | --- | --- |
  | 加權指數 `MI_5MINS_HIST` | 13:50 | 不變 |
  | 上市量值 `FMTQIK` | 15:05 | 約 17:30 修正一次（鉅額交易併入：成交股數、金額、筆數都增加） |
  | 櫃買指數 `inx` | 14:12 | 不變 |
  | 上櫃量值 `tradingIndexRpk` | 17:46 | 不變 |

- **指數**的月資料端點一次回整個月，Fetcher 在同一輪內重複使用，只在缺目標日時重抓；量值月資料也一樣。
- **指數的成交量值**（#928）是交易所**整個市場**的合計，不是指數成分股的合計，兩邊範圍也不同：
  - `^TWII` 取 TWSE `FMTQIK`（市場成交資訊）：全部上市證券，含零股、盤後定價與鉅額交易，不含拍賣、標購；
    單位股、元。
  - `^TWOII` 取 TPEx `tradingIndexRpk`（日成交量值、指數）：全部上櫃有價證券（股票、權證、TDR、ETF、ETN、
    受益證券），含鉅額交易，不含轉（交）換公司債；印的是千股與千元，Fetcher 乘 1,000 存成股與元。表頭
    2025-02 起由「成交股數（仟股）」改為「成交股數（張數）」，單位相同，兩種都接受。報表從 2009-01-05 起，
    更早的日期只送開高低收，量值留空（Owner 2026-12-15 決定，不用只含股票的 `tradingIndex` 補）。
  - 寫入 `volume`（股）、`turnover`（元）與 `total_ticks`（筆數）。
  - **兩份月資料都有目標日、而且指數收盤相同才送整列**。量值還沒發布時等待重試（`*_not_published`）。收盤
    不同時直接把該成員記為受阻（`member:reports_disagree`，`source_error`），不重試，因為重試會重播同一份已記錄
    的回應，要人工查明；歷史日期記為 `invalid`，保留既有的列。
    2000-01～2026-11（TWSE）與 2009-01～2026-11（TPEx）逐日核對過，兩份報表的日期與收盤全部一致。
  - 該列的 raw 是兩份月資料原文組成的 JSON（`{"index": ..., "volume": ...}`）；兩份原文也各自保存。
- **三大法人**每個（provider, 表）一個 dataset，每天一個固定成員：板別 `TWSE`／`TPEX`。名單證據是不帶日期的
  請求（交易所回最新一天的表）。個股表轉成具名欄位後超過 Source 單次 1 MB 上限，rows JSON 存進 Raw R2，以
  by-reference 交付（比照 `intraday_partition`）。兩個三大法人 contract 都在 `eod_completion.MEMBER_EOD_SCHEMAS`。

### 速率與存取

2026-11-25 從 staging Fetcher 主機實測：

- **TWSE** 擋的是密集請求：間隔 2 秒時回 HTTP 200 加 HTML 封鎖頁，約 3.5 分鐘後解除；間隔 4、6、10 秒各 20 次都
  正常。Catalog 設每分鐘 10 次，adapter 把封鎖頁當成 outage，等待後重試。
- **TPEx** 每秒 4 次也沒有限制，catalog 設每分鐘 30 次。
- Fetcher 的 httpx 預設 TLS 設定（Python 3.13）連兩邊都正常，不需另外設定。
- Production 的 T86 在發布時段偶有 TWSE 連線錯誤或 HTTP 502（2026-12-01 16:46～17:13 重試 18 次後完成）。
  原因記在 Fetcher `state-twse.sqlite3` 的 `full_work_diagnostic`（`transport`、`server_error`），不是尚未發布；
  在期限內會自行恢復。

### 歷史範圍與回補

- **來源可查的範圍**：
  - TWSE 指數至少到 1999 年，TPEx 指數從 2000 年起。
  - T86 從 2012-05-02 起，欄數 2012～14 年 12 欄、2016 年 16 欄、2018 年起 19 欄；TPEx 三大法人約從 2018 年起。
  - 一年抽樣 52 個交易日：四張表的表頭不變、等式都成立，外資自營商每天都是 0；指數近兩年沒有開盤或收盤落在
    高低之外。
- **回補窗口**（catalog `historical_lookback_days`，見 [provider metadata](../architecture/provider_metadata.md)）：
  兩檔指數 10200 天（到 2000 年），四張三大法人表 3700 天。早於現行格式（TWSE 2017-12-18、TPEx 2018-01-15）的表
  欄位不同，Fetcher 不接受，要改 contract 與解析程式。
- **Production 已補範圍**（2026-12-02，#799、#800）：
  - 兩檔指數從 2000-01-04 起。
  - 兩張彙總表從現行格式起點起。
  - 兩張個股表從 2025-12-01 起。
  - 和交易日逐日比對都沒有缺日。
  - 兩檔指數的成交量值要在 #928 上線後以 `member_scope=all` 另外回補（`^TWII` 從 2000-01-04、`^TWOII` 從
    2009-01-05 起）；預設的 `gaps` 會把已有開高低收的日期當成完整而跳過。進度記在 #928。
