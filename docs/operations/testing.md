# 測試與 PostgreSQL 隔離

`pnpm check`／`make check` 執行全 repo 的 format、lint 與 type checks（含 `pnpm check:tofu` 的
`tofu fmt -check -recursive infra/tofu`），不包含測試。
`pnpm test`／`make test` 執行 contracts、Backend、Fetcher、Infra 與 Dashboard 測試；
只驗證 Backend 可用 `pnpm test:backend`／`make test-backend`，runner 會先確保 DB container 啟動。
Pre-commit 與 pre-push 皆只執行 check，不執行測試；不得使用 `--no-verify`。

`pnpm test:backend` 的非 migration tests 預設使用兩個 pytest-xdist workers 與
`--dist worksteal`，接著在同一 runner 的獨立序列 session 執行全部 `test_*migration*.py`。
`uv --directory backend run python scripts/dev.py test-db --workers 0` 可將非 migration tests
切回序列執行；migration tests 一律序列執行以重用 immutable templates。
`pnpm test:infra` 使用 Backend pytest 環境，預設 `-n 2 --dist worksteal --timeout=300`，
可用 `--workers` 調整，不需要 PostgreSQL。Backend pytest 設定每個測試 300 秒 timeout；
卡住的測試會留下 traceback，而不是耗盡 job timeout。
`pnpm test:fetcher` 使用 `-n 2 --dist worksteal`，Fetcher CI 使用 4 個 workers。2026-11-27 在下方同一台主機
量測：依序約 103 秒，2 個 workers 三次 48～57 秒。

### 並行執行全部測試

`pnpm test:parallel`／`make test-parallel` 同時執行 `pnpm test` 的每一個層級，用於功能完成後快速跑完
完整測試。它不取代 `pnpm test`，CI 與 Git hooks 也不使用它。

| 套件 | 內容 | 程序 |
| --- | --- | --- |
| `contracts` | `pnpm test:contracts` | 單一 |
| `backend` | Backend 非 migration tests | `--workers` 個 xdist workers |
| `migrations` | Backend `test_*migration*.py`，獨立序列 session | 單一 |
| `infra` | `infra/tests` | `--workers` 個 xdist workers |
| `fetcher` | `pnpm test:fetcher` 的同一組測試 | `--workers` 個 xdist workers |
| `dashboard-unit`／`dashboard-browser`／`dashboard-e2e` | Dashboard 三個層級 | 各自的 runner |

```bash
pnpm test:parallel                      # 預設：每套 2 個 workers，8 個套件同時執行
pnpm test:parallel --workers 4          # 最快，CPU 負載最高
pnpm test:parallel --jobs 2             # 同時最多 2 個套件，負載最低
pnpm test:parallel --only backend infra # 只跑指定套件
pnpm test:parallel --skip dashboard-e2e # 本機 3000 port 已被 dev server 佔用時
```

- 各套件的輸出寫入暫存目錄下各自的 log（開始時印出路徑），畫面只顯示每個套件完成的時間。
  失敗的套件才印出完整輸出，最後是每個套件的結果、耗時與 runner 自己的統計（含 skipped 數）。
  任一套件失敗時指令回傳非零狀態，其餘套件仍會跑完。
- `--workers` 是 Backend、Infra 與 Fetcher 各自的 xdist worker 數（`0` 為序列）；`--jobs` 是同時執行的套件數上限，
  較長的套件先啟動。兩者一起決定 CPU 負載。
- 兩個 Backend session 需要 PostgreSQL：預設先啟動 Compose 的 `db`；若 PostgreSQL 已啟動，可加
  `--no-start-db` 沿用 `TEST_DATABASE_URL` 指定的連線（預設為本機 5435），避免從另一個 worktree 重新
  啟動 Compose 服務。兩個 session 各自建立名稱唯一的暫存 DB，可以同時使用同一個 server。
- 指令為自己啟動的每個套件設定 `FINDB_TEST_PARALLEL_ACTIVE`，並拒絕在該變數存在時再次執行，避免測試
  誤呼叫真實指令時一層層重複啟動全部套件。
- 隨時可用 Ctrl-C 停止。每個套件在自己的 process group 執行；指令收到 Ctrl-C、`SIGTERM` 或 `SIGHUP` 時
  不再啟動排隊中的套件，先對每個套件送出中斷，讓 pytest 刪除自己的暫存 DB，10 秒後仍未結束的才終止，
  回傳 130。實測約 1 秒內全部結束，沒有殘留程序或暫存 DB。指令本身被 `SIGKILL` 時無法通知套件，
  殘留的暫存 DB 依下方 [CI 與測試隔離](#ci-與測試隔離) 的說明清理。

2026-11-15 在 18 核心、64 GiB 的 macOS 主機（Apple M5 Pro）沿用已啟動的 PostgreSQL 16，除另註明外每組量測一次；
全機 CPU 使用率每 2 秒取樣一次，未執行測試時約 3%。CPU 時間是測試程序的 user 與 sys 合計，不含 Docker
虛擬機內的 PostgreSQL。

| 設定 | 總耗時 | 全機 CPU 平均 | 全機 CPU 峰值 | CPU 時間 |
| --- | ---: | ---: | ---: | ---: |
| `pnpm test`（依序） | 366 秒 | 未取樣 | 未取樣 | 413 秒 |
| `--workers 2 --jobs 2` | 209 秒 | 22% | 55% | 463 秒 |
| `--workers 4 --jobs 2` | 166 秒 | 29% | 90% | 499 秒 |
| `--workers 2`（預設，兩次） | 146／153 秒 | 35% | 77% | 538／546 秒 |
| `--workers 4 --jobs 3` | 132 秒 | 42% | 74% | 613 秒 |
| `--workers 4` | 94 秒 | 63% | 86% | 688 秒 |
| `--workers 6` | 91 秒 | 未取樣 | 未取樣 | 733 秒 |

- 並行是用 CPU 換時間：同時執行的程序越多，總 CPU 時間越高，機器也越熱。預設值取中間，比依序快約 2.5 倍；
  要最快用 `--workers 4`，要降低負載用 `--jobs`。
- 超過 4 個 workers 沒有幫助：當時 Fetcher 與 migration 都是單一程序，並行時各需約 90 秒，決定了總耗時的下限。
  上表是 Fetcher 改用 xdist 之前的量測；現在只剩 migration 是單一程序。
- 記憶體不是限制：測試程序合計最高約 6 GB，各組量測期間全機沒有記憶體壓力，swap 沒有增加，系統也沒有回報
  因過熱而降速。溫度本身需要 `sudo powermetrics` 才讀得到，未納入量測。
- 測試數（2026-12-08 collect，不含 subtests）：Backend 非 migration 3,038、migration 17、Infra 1,110、
  Fetcher 2,396、Dashboard unit 286／browser 9／e2e 18。上表耗時是測試數較少時的量測。

直接呼叫 `uv --directory backend run pytest` 或 `uv --directory fetcher run pytest` 仍預設序列執行；設定檔不注入 worker flags，
因此測試中的 nested pytest subprocess 不會意外再建立 workers。
本機比對 [FinDB CI](../../.github/workflows/findb-ci.yml)／[Fetcher CI](../../.github/workflows/fetcher-ci.yml)
時，Backend 非 migration 與 Infra suites 使用 CI 的四個 workers，migration 維持獨立序列
session；另外執行 published contract checks、全 repo check、Node.js 22／pnpm 11.15.1 下的
Dashboard unit／browser／e2e 與 build。Fetcher 使用 frozen `finlab` extra 執行真 SDK 介面契約
測試，並建置 generic／FinLab／FactSet images，檢查 SDK 隔離、CLI、TLS 與唯讀 bytecode。
Backend production image 的 migration regression 使用獨立容器 DB，涵蓋 fresh／accepted-upgrade；
不在指定的本機基底 DB 直接執行 migration smoke。這些是本機 CI 同等檢查，不代表遠端 Actions 狀態。
Backend 的三個 FactSet captured-native cases 需提供 `FINDB_FACTSET_NATIVE_SNAPSHOT_DIR`
才會執行，未提供真實 HKEX／FactSet bytes 時依既定規則 skipped。兩個 ORM／migration parity
cases 必須直接通過：CHECK 名稱／缺少約束與 server defaults 均納入比對，不保留 xfail。
Infra 一般 job 的三個 container cases 因未設
image 而 skipped，應在建置 Backend image 後以 `FINDB_TEST_BACKEND_IMAGE` 另跑並確認通過。
TAIFEX historical 只有一次 authorization dispatch attempt；prepare 與 authorize 之間跨越
UTC 分鐘時，account window 不一致會依設計 fail closed，工作延到 FIFO 尾端重試並維持
queued。`RuntimeHarness.run()` 因此在距下一分鐘不足 5 秒時先等到下一分鐘再開始 TAIFEX
run；不得以放寬產品授權期限或 window 檢查來處理此類間歇失敗。須保留並回報完整平行 run
的失敗，不能把單獨重跑成功描述成原完整 run 通過。
Fetcher 的 slow owner RPC／dispatch grant 測試使用局部可控的 wall／monotonic clock，
分別涵蓋分鐘內及跨 UTC 分鐘。跨分鐘可能合法重取 grant，但 native dispatch、actual-start
與帳號日配額只能記一次；不能將 grant 次數固定為一，也不應放寬產品的時效或 quota window 檢查。
可控時鐘不修改全域 time、asyncio、IPC poll／join 或背景 heartbeat 的真實等待行為。
`test_actual_processes_merge_proven_debt_exactly_once` 同樣將 seeded quota 與父程序 admission
固定在相同 UTC 分鐘，三個 identity merge 子程序仍以真實 spawn 併發執行；避免啟動成本跨分鐘
後，合法的新分鐘額度使舊債務阻擋斷言失效。產品的 quota rollover 規則維持不變。
現役 provider 沒有 provider-wide 每日窗口，`daily_window` 一律開放；窗口關閉的 queue、admission
與授權路徑由測試直接覆寫 `daily_window` 驗證。
`RuntimeHarness` 共用的 heartbeat thread 可能與 native delivery 重疊；harness 只序列化共用測試
AsyncSession 的 HTTP／normalization 使用，保留 request 前的故障 barriers 與正式程式的並行行為。
時間限制案例使用顯式 clock，不依賴跑測試當下的時刻。

Captured warning 保存在失敗的 `pytest.log`，不受 assertion repr 截短影響。
Collection 階段產生 UUID 等非決定性值的 parameters 必須提供穩定情境 ID，避免不同
workers 的 node IDs 不同；測試輸入與 assertions 仍保留原本情境。

## Provider-work 退役驗證

Cutover proof 包含 catalog 中有 consumer 的全部 providers（`provider_work.CUTOVER_PROVIDERS`，目前為
Twelve Data、FactSet、FinLab、TAIFEX、HKEX、FMP、TWSE、TPEx）；所有 runtime harness（包含
`test_factset_runtime.py`）建立 host lock identities 時都讀這份清單，不寫死 provider。
Shioaji 歷史 owner／prepared／receipts 的保留與退役 provider proof 拒絕，由
`test_shioaji_backend_retirement.py` 驗證。修改 cutover inventory 時須執行完整 Backend
非 migration suite，涵蓋各 provider 的獨立 harness，不能只跑 `test_provider_work*.py`。
`test_provider_work_daily_faults.py` 以正式 decorator 與隔離 fake provider 走 Source→raw→normalization→canonical，
驗證 native 失敗後下一個 attempt 完成原 scope、單檔 no_data 只重試該檔，以及尚未發布時重啟後重抓原 operation；
測試不呼叫真實 provider，不能代替 production 根因驗收。

現役 provider 的設定／無 owner 拒絕矩陣在 Backend `test_provider_work_retirement.py`
與 Fetcher `test_provider_work_required.py`；後者另驗證 image 只安裝現行指令，
以及 daily cycle／drain 只呼叫 queue dispatcher。部署的 false 拒絕與
bootstrap shared account path 分別由 Infra `test_provider_work_retirement.py`、
`test_aws_configuration.py`、`test_full_market_deployment_repairs.py` 覆蓋。

隔離 worker／FD／timeout／輸出抑制由現行 provider process／SDK suites 驗證。
`test_runtime_owner_contract.py` 直接驗證真實空 claim 的 idle、缺少 owner 時不能動 retained state，
以及 member executor 使用已驗證 owner 依序 restore／authorize／reserve，沒有 owner 可選 fallback。
`test_historical_owner_contract.py` 覆蓋歷史 executor 的 stopped scope、drain-only、closed／draining、
延期、suspension 與 Source retry／fence，驗證都使用 `require_owner()` 回傳的同一 session。
空 item 可 idle，缺少 owner 則必須在 claim 前拒絕；Source fence 不得一般化成失敗或釋放 owner。

`test_runtime_image_defaults.py` 讀取 provider Dockerfile 的實際 CMD 並執行，不以另一個
CLI 覆蓋命令。CI 對 FinLab／FactSet image 也使用無參數 `docker run`，確保預設入口可用。
`test_runtime_initialization.py` 在同 provider 的真實 flock 已被持有時啟動獨立 CLI，核對另一
profile checkpoint 可初始化、inode／原 bytes 不變且原 owner 仍排他；symlink fail closed。
Infra preflight regression 同時確認初始化不能令 held lock 通過 attestation。
Account unit decorator 以 worker 明確傳入的 `path` 決定 lock 根目錄，進入 worker 前設定
對應 ledger environment；不使用平台專屬 tmp fallback。Spawn 測試覆蓋父程序未設定或帶錯 ledger
的情況，SDK／FD inheritance 測試仍執行。

`test_source_recovery.py` 以 MockTransport 核對兩個 control clients 對 408／429／5xx
（含 521）的 bounded retries、永久錯誤拒絕與安全日誌；直接執行現行 Full CLI
每個現役 provider 的啟動，以及 drain／poll／gate／cycle／completion／error-report 中斷恢復。
實際 subprocess 的 SIGTERM／SIGINT 測試覆蓋內層 Retry-After 與外層 outage wait；
active work 的 bounded backoff 不因停止訊號跳過 drain。額度測試分別中斷 initial owner、
governed gate、Source authorization 與 dispatch owner recheck，並驗證實際 acquisition
已派送後保留用量／attempt；十二次中斷跨 checkpoint reopen 仍保留原 failure budget。
既有 prepared／receipts、work budget 與 quota windows 不重設，Source outage 不誤報 SDK error。
`test_source_wait_budgets.py` 另覆蓋 historical／maintenance、FactSet 與 TAIFEX
各自帳本的派送前後分界。
Historical control 的 transport cause 與缺少 status 的 protocol error 亦分開驗證。

`test_full_market_error_outcomes.py` 覆蓋一般 provider／transport 錯誤的 Source outcome、
第一個失敗後停止本輪，以及最後一次 attempt 的回報失敗／重啟／drain-only continuation；
必須先補報、保留原 attempts／prepared／receipts，不能再抓取下一 member。
Backend `test_provider_work_error_reports.py` 以真實 Source／claim／settle 覆蓋 reporter 503
與 lost ACK，且在 settlement 前施加 stopped／window／cooldown，驗證短 report backoff、
唯讀 projection、drain-only claim、acquisition 拒絕、冪等 outcome、原 cooldown 保留，以及 ACK
後移除補報例外、其他 eligible work 能前進。Malformed／重複／越界 member 或錯誤 kind 的
補報 proof 必須拒絕。TAIFEX snapshot decorator 與函式本體間的 stop／window 競態不回報
來源錯誤，也不消耗 acquisition failure budget。
Predispatch quota wait 不耗 budget，也不能轉 terminal。設定測試同時核對 Backend／Fetcher
truthy 解析、false 與 invalid boolean 診斷，且 owner／descriptor 檢查不能被任一 truthy 值繞過。

跨環境／profile 的 frozen membership 由 `test_execution_profile_parity.py` 直接驗證原 plan identity。
Backend `test_provider_work*` 使用真實 DB fence、Source、prepared intent／confirm、receipts、
normalization、canonical／Serve 與 native subprocess 替身，涵蓋 crash/recovery、cancel/expiry drain、
429/503 與 durable retry budget。

一般 payload-focused tests 明確使用 `owned_client`／`OwnedHistoricalClient` 建立隔離的 owned scope；
protocol rejection tests 保留 raw client。Account governor／SDK／mapper layer unit tests以 fixture
替換獨立測試過的 ownership boundary，仍執行真實 account locks、pacing、quota、dispatch 與子程序回收。
這些 layer stubs 不設定 false 模式，不構成 production ownership 或 native 驗收證據。

本機驗證使用 `pnpm check`、`pnpm test:contracts`、`pnpm test:backend`、`pnpm test:fetcher` 與
`pnpm test:infra`。未提供 private FactSet native captures 的案例明確 skipped；真實 provider entitlement、
production drain／attestation／native 驗收與 rollback 均須另依部署 runbook 執行。

## 依賴安全更新

套件版本以 `pnpm-lock.yaml`、`backend/uv.lock` 與 `fetcher/uv.lock` 為準。修復間接依賴前，
先確認實際依賴鏈、上游版本範圍與 peer dependencies；避免為了解除告警而全面更新標示
`latest` 的 TanStack 直接依賴，或把所有套件強制覆寫到同一版本。

- TanStack Router／Start 與 Devtools 的 Solid 可能使用不同的 Seroval 範圍。
  Solid 1.9.14 的 `~1.5.4` 不接受 Seroval 1.6.x；目前使用 Solid 1.9.17（`~1.6.8`）搭配
  Seroval／seroval-plugins 1.6.12，修復序列化輸出的 RegExp source 與 typed array
  constructor 注入（[GHSA-9wx9-5pv9-3349](https://github.com/advisories/GHSA-9wx9-5pv9-3349)、
  [GHSA-f86p-h4j2-7qgj](https://github.com/advisories/GHSA-f86p-h4j2-7qgj)）。`pnpm-workspace.yaml`
  把 `<1.6.11` 覆寫到 1.6.12，只把版本推到所有依賴者都接受的範圍內（TanStack `^1.6.7`、
  Solid `~1.6.8`），不以 override 繞過範圍；上游預設解析到修補版之後可移除。
- `@tanstack/react-devtools`、`@tanstack/react-router-devtools` 與 `@tanstack/devtools-vite`
  固定為 lockfile 既有的 0.10.13、1.167.2、0.8.5，不再寫 `latest`。寫 `latest` 時任何一次
  lockfile 更新都會把它們解析到最新版；1.167.3 的 router devtools 要求 React Router
  `^1.170.46`，與固定的 1.170.41 衝突。升級 devtools 時與 Router／Start 一起評估。
- React Start 固定為 1.168.60、配套 React Router 固定為 1.170.41，讓
  start-server-core 使用 1.169.39，修復 server-function 回應的未登入反射型 XSS
  [CVE-2026-102989](https://github.com/advisories/GHSA-qx66-fv34-fjm8)。不要僅更新 Seroval
  就視為已修復此 transport 漏洞；更新框架時維持其精確配套版本並驗證正常 GET／POST RPC。
- Vitest 與 `@vitest/browser-playwright` 必須一起更新；其 browser、mocker、runner 等內部
  套件具有精確版本與 peer 限制。目前使用 4.1.12，修復 mock registration code injection
  與 Windows redirect allowlist bypass；Playwright 維持既有版本。
- ESLint 與 `@eslint/config-array` 使用 minimatch 11.0.10，ESLint 使用 cross-spawn 7.1.1。
  Babel 使用 semver 6.3.2，jsdom 使用 parse5 8.1.1。這四項 override 只涵蓋各自主版本內
  低於修補版的範圍。移除前須確認鎖定檔中所有間接依賴均達修補下限。
- Vite 最低版本為 8.1.7，涵蓋 [GHSA-p4f5-76q4-ffq7](https://github.com/advisories/GHSA-p4f5-76q4-ffq7)
  及先前的內嵌 launch-editor、檔案 allowlist 與 custom middleware 漏洞修補。
  Devtools 另有獨立的 launch-editor 依賴，`pnpm-workspace.yaml` 將
  `launch-editor@<2.14.2` 至 2.14.2，避免舊版仍留在依賴樹。上游已不再解析受影響版本後，
  可移除這個 override，但仍須重新執行 audit 與 Dashboard suite。
- Backend 與 Fetcher 的 certifi 均使用 2026.10.19，移除受 compromised intermediate
  keys 影響的 emSign root 信任；更新 lockfile 後必須重建部署 image，既有 image 不會自動
  換用新的 CA bundle。
- Backend 開發工具 pre-commit 間接使用 virtualenv 21.14.13 與 filelock 4.7.0。
  更新時以 `uv --directory backend audit --locked` 核對包含開發依賴的鎖定檔。
- Dashboard 未使用 `@tailwindcss/typography`，不安裝此套件；避免引入其精確鎖定的舊版
  selector parser。日後需要 typography 時，重新確認 parser 修補版與上游相容性。
- Backend 的 pyarrow 使用 26.0.1（下限 23.0.1），與 Fetcher 經 FinLab SDK 鎖定的版本相同；
  盤中資料列的 Arrow 型別字串由 Fetcher 產生、Backend 驗證，兩邊同版。
  [GHSA-rgxp-2hwp-jwgg](https://github.com/advisories/GHSA-rgxp-2hwp-jwgg) 是 Arrow C++ 讀 IPC
  檔時開啟 pre-buffering 的 use-after-free，Python binding 沒有開放此功能，Backend 也只讀 Parquet，
  升級是為了解除告警並維持修補版。改版本後要重建 Backend image。
- Backend 透過 FastAPI 引入 Starlette，更新時需驗證認證、middleware、Source payload
  限制、StaticFiles 與 Serve 查詢；不能只以 resolver 接受版本作為相容性證據。

更新後以 frozen lockfile 安裝，執行 `pnpm check`、`pnpm test`、`pnpm build:dashboard`
與 `pnpm audit`。
另驗證 TanStack serialization、登入、權限保護與 SSR／hydration；browser tests 目前可能
輸出既存 TanStack virtual-module pre-transform 訊息，必須比較基準並檢查測試退出狀態。
GitHub 告警需在修復整合至預設分支並重新掃描後確認關閉，本機通過不能代替遠端結果；
`pnpm audit` 為零只是 npm 依賴掃描結果，不代表 GitHub 告警已關閉。

Dashboard smoke（production SSR、匿名權限導向、登入 POST RPC、已登入營運台與 Lookup hydration）的
fixture 須先呼叫 `/fixture/reset` 初始化資料；未初始化時不應期待有執行中的 scheduler control。
真實 provider 驗收與 runtime image 驗證仍依各自流程執行。

## CI 與測試隔離

CI 長時間沒有進度時，先查 workflow run 與各 job 的 `status`、`runner_id` 和 `steps`，
並核對 [GitHub Status](https://www.githubstatus.com/) 的 Actions 事故時間。若 jobs 都是
`queued`、尚無 runner 與 steps，應先追查平台排程／狀態回報、concurrency 與 runner 可用性，
不能直接判定為 pytest、DB lock 或 build 卡住；`started_at` 單一欄位不足以證明已執行測試。
平台事故期間先保留原 run，恢復後再確認是否繼續；若已失敗，再依實際失敗 jobs 重跑。

FinDB CI 將測試分成三個 jobs：`backend` 保留 format／lint／type checks、published contracts
與非 migration tests；`backend-migrations` 保留 Alembic smoke 與全部 migration tests；
`infra-tests` 獨立執行 `infra/tests` 且不配置 PostgreSQL service；不需資料庫的部署 shell
suites（Fetcher inventory、full-market repair 與 checkpoint entry）放在 `infra/tests`。
GitHub 4 vCPU runner 上 Backend 與 Infra 固定四個
workers；migration job 維持序列執行。Migration tests 只涵蓋 Backend rollback 下限
`a4c6e8f0b2d5`（見 `docs/operations/deployment.md` 的現行 rollback 下限）及之後的 revisions；
session template 停在下限前一版 `741a8915182d`，讓測試能在下限 migration 執行前建立種子。
下限前進時，同時前移 template，並刪除只驗證下限以前 revisions 的測試；部署 preflight 載入的
schedule inspection 由 `test_catalog_schedule_preflight_migration.py` 驗證。
`test_schema_drift_migration.py` 比對 `alembic upgrade head` 與 ORM metadata 的結構、CHECK
名稱及 server defaults，三類差異均直接使測試失敗。Partition children 僅由 migration 管理，
不當成 ORM drift。Template 之後沒有已退役或尚未存在、需要相容的欄位，
`tests/migration_database.py` 的 `run_alembic` 只在 subprocess 執行 Alembic，不補 shim。

Raw SQL INSERT 驗證 ORM 建表的 boolean／integer／string／JSONB 預設值與市場代碼 CHECK，
migration 建表的 server defaults 由上述 drift 比對涵蓋；並以 `Asia/Taipei` session 驗證
日曆時間戳代表正確 instant，不能由 Python defaults
掩蓋 DB default 缺漏。這些測試只操作 session 自行建立的資料庫。

Fetcher deployment transaction harness 以 fake Docker／sudo／sleep 驗證 generated inventory 的全部
二十個 consumers；
每個案例保留 90 秒程序上限，供 CI 四個 workers 下數百次模擬 CLI 啟動使用。此上限不是正式
部署 SLA；實際健康觀察次數、原 container 身分、checkpoint 與 rollback 斷言仍須全部通過。

Migration job 另以正式 `backend/Dockerfile` 建置 image，執行
`infra/tests/test_backend_runtime_container.py`。測試從 deploy helper 擷取實際 migration container
argv，在獨立 internal Docker network 與 PostgreSQL 16 上驗證空 DB、從 rollback 下限
`a4c6e8f0b2d5` 升級、exact head、重跑與 sentinel 保留。Runtime image 不掛 repo、不含 Fetcher／
pytest，不允許對外網路或寫入 root filesystem；fixture 只清理自己建立的 containers／network。
一般 Infra suite 未指定 image 時略過這兩個案例；CI migration job 明確設定 image，不能略過。
本機重現：

```bash
docker build -t findb-backend-runtime:local -f backend/Dockerfile backend
FINDB_TEST_BACKEND_IMAGE=findb-backend-runtime:local uv --directory backend run pytest ../infra/tests/test_backend_runtime_container.py -v
```

針對特定 migration 的欄位差異或 downgrade guard 測試，必須明確指定該 revision，
避免後續 additive 欄位或較新的 rollback 下限改變舊測試的範圍。升級至 `head` 的整合測試
仍驗證下限之後的完整 migration chain。
Shutdown transaction 的獨立情境由 pytest parameters 分配給 workers；每個情境使用自己的
暫存目錄與 Docker state，交易內的操作／assertions 仍在同一 case 依序執行。

Fetcher release shell tests 執行完整 helper，僅將主機 account governor 與 readiness roots
映射至各 case 的暫存目錄；fake sudo 拒絕操作該目錄以外的絕對路徑，模擬必要的 ownership／
mode metadata，不建立或修改主機 `/var/lib/findb-account` 與 `/etc/findb-full-market`。
Full 與 historical consumers 均執行 governor 建目錄、bind mount、preflight 與 rollback
分支，並驗證建立的 container arguments；測試不需要 root、真實 Docker release 或 provider 連線。

三個 jobs 均產生 JUnit、含慢測試清單的 `pytest.log`、pytest `real/user/sys` 計時與
`job-time.txt`，成功或失敗都以上傳 artifact 保留 14 天。`job_elapsed_seconds` 計算第一個
step 至報告建立的時間，包含 dependencies、checks／smoke 與 tests；不含 runner／service
初始化或 artifact upload。測試輸出以 `pipefail` 捕捉，pytest 失敗仍使 reusable workflow
及 Required CI 失敗。

CI 效能門檻：同 runner 規格至少三次成功執行，Backend 與 Infra 各自 job 時間中位數低於 8 分鐘。
計時使用 GitHub job 的完整 started／completed 時間，計入 setup、service 與 upload 成本，不能只用 pytest 或
artifact 中的 elapsed 值；本機通過不能代替。2026-12-04～12-08 共 26 次成功的 Required CI（ubuntu-26.04）：
`findb / backend` 中位數約 4.2 分鐘、`findb / infra-tests` 約 2.1 分鐘，達到門檻。

Backend／Infra 的跨 application 回歸測試以 `sys.executable -I` 執行實際 Fetcher CLI 與 reader，
驗證部署 checkpoint 邊界。Fetcher 是 Backend 的 editable dev dependency，isolated mode 下
`findb_fetcher` 可匯入、Backend `app` 不在 `sys.path`；因此只需 Backend frozen dependencies，
不需另建 `fetcher/.venv`、provider extras、AWS 或 provider credentials。Fetcher 依自身 lockfile
的完整驗證仍由 Fetcher CI 負責。

Backend 預設 `TEST_DATABASE_URL` 為
`postgresql+asyncpg://findb:findb@localhost:5435/findb_test`。
Fixture 只取此 URL 的 server、credentials 與其他連線選項，透過同 server 的 `postgres`
database 建立暫存 DB；不要求指定的基底 database 已存在，也不在其中建立、刪除或清理資料表。
測試帳號須能連線至 `postgres` 並具有 `CREATEDB` 權限，與 migration template tests 的需求相同。

一般 ORM tests 的 `test_engine` 在每個 pytest session 建立唯一的 `findb_orm_*` database，
使用 `template0` 初始化空 DB，再建立 `raw` schema 與 ORM tables。
名稱保留完整隨機 suffix，並包含有長度限制的 xdist worker token；不同 session 即使使用相同
`TEST_DATABASE_URL` 與 worker 名稱也不共享 ORM schema。初始化或測試失敗後仍執行清理，
只有成功建立的 DB 才有刪除權限；`CREATE DATABASE` 失敗不會刪除既有同名 DB。

`test_session` 的一般測試以外層 transaction 加 savepoint 保留 application commit 行為，
測試結束時 rollback。直接在測試函式參數要求 `test_engine` 的測試需要跨連線可見的 commit，
使用一般 session，結束後依 FK 反向順序 DELETE 所有 ORM tables 並重設 sequences；這些表
每個測試只有少量資料，逐表 `TRUNCATE` 每次約 130 ms，DELETE 約 10 ms。這些清理只發生於該
session 的暫存 DB。
Session teardown 先 dispose engine，再刪除自己建立的 DB；不以 shared DB 的 `drop_all`
重建 schema，也不以序列化所有 pytest runs 或重試 deadlock 掩蓋競爭。
Migration tests 維持獨立的 session templates 與 per-test clones，由原 factory 管理。

實際 PostgreSQL 隔離回歸測試可執行：

```bash
uv --directory backend run pytest tests/test_orm_database_isolation.py
```

此測試自行建立專用基底 DB，鎖住其中的 `normalization_job` 並保存 sentinel 資料與欄位，
以 PostgreSQL `lock_timeout` 有界驗證 shared `DROP TABLE` 會受既有讀鎖阻擋，且 rollback
保留該專用基底資料。
同時啟動兩個載入實際 `tests.conftest` 的 pytest subprocess。stdin/stdout barriers 確認
兩者都完成初始化與寫入後，先結束其中一個，再驗證另一個仍能讀取自己的 committed 資料。
同時驗證一般 session rollback、直接 engine 測試後的清空、基底 schema／資料不變，
以及各 session 暫存 DB 的 teardown。另涵蓋 schema setup failure、測試 body failure、
同名建立失敗與 PostgreSQL identifier 的長度／字元邊界。
若其中一個 subprocess 提前失敗，先取消並收完所有 stdout reader，再對所有自行建立的
probe 送 EOF 並收完輸出。EOF grace 45 秒逾時後，僅對該測試建立的 child 送 terminate，
再等 5 秒仍未結束則 kill，最後有界等待回收；各 child 獨立清理，不操作其他 process 或 DB session。
既有失敗保留原始 exception，清理資訊附加於 exception note；沒有既有失敗時，非正常清理會
令測試失敗。回歸測試涵蓋提前退出、忽略 EOF／terminate 與另一個 child 正常退出的情境。

需要實際 PostgreSQL 的測試不可用靜態檢查替代。若環境缺少 DB、權限或可用依賴，
交付時須明列未執行項目與原因。正常 fixture teardown 會清理暫存 DB；若 process 被
`SIGKILL`、清理強制結束 child 或機器中斷，仍可能留下 `findb_orm_*` DB，清理前須確認其 session 已結束，
不可依 prefix 批次刪除仍在使用中的 DB。

`infra/acceptance/collect_staging_feed_evidence.py` 只保留唯讀 SSM evidence transport，collection
與 assessment 由 `collect_native_feed_evidence.py`／`native_feed_evidence.py` 依生成的 execution descriptors
綁定 Full market scope。`backend/tests/test_staging_provider_pilots.py` 只核對共用 feed catalog 與 Source
scope／supported contracts、兩環境期貨 provisioning 政策，以及 TAIFEX Source → queue → canonical → Serve
與重送；CI 缺少新 provider 的 catalog／startup acceptance 時 fail closed。

Fixture tests 與 live pipeline observations 分開；live 門檻是 catalog 中有 acquisition 且有 table-backed
讀取模型的每條 feed（`native_feed_evidence.sampled_feed()`，目前六個 providers、十條日線與四條盤中 feeds）各自最新
eligible 已完成交易日的 frozen Full cohort coverage、同 run lineage 的 Source 202、raw、completed
queue／canonical 與 Serve proof。兩日期觀測不要求歷史 backfill。
盤中 feed 的 canonical 是 `intraday_partition` 索引列：取樣的那一天必須由同一次交付的 FinLab 原始檔建立
（索引的 `source_raw_sha256` 等於交付的），而且不超過 5,000 列；Serve proof 以每頁 1,000 列讀完整天，
每一列的交易日、來源與抓取時間都要等於索引，合計列數等於索引的 `row_count`，最後一頁沒有 cursor。
Fetcher 端照日線的方式核對該次交付的 FinLab 原始 Parquet 檔（由盤中 lane 的 consumer 與 checkpoint 讀取）。

`collect_native_feed_evidence.py` 由操作人員以 `--trade-date` 指定交易日，collector 不依時鐘選日，
也不從最新成功 run 推導日期。
同 target 的 missing／blocked／failed 工作不能被舊 completed 遮蔽。每個 run 的 canonical
coverage 只投影一次，所有 accepted／duplicate attempt receipts 與 request SHA-256 保留；
不一致 receipts 或同日失敗 run 使 functional gate 失敗。outbox 依 run 聚合所有 delivery generation receipts，
目前狀態以唯一 normalization job 的 `delivery_id` 核對；正常 published delivery 遺失或 lease 到期後
reconciliation 的歷史 generation 不重複計算 canonical，current job 失敗或 receipts 不一致仍 fail closed。
Serve proof v1 比對 run-linked DB sample 與真實 HTTP response 的 source、`source_fetched_at`、OHLCV
及 schema-specific canonical 欄位；minute 精確核對 `bar_start_time`（單日最多取 1000 rows），
futures 核對 actual contract／session。Decimal／JSON 數值與 aware timestamps 正規化後產生 SHA-256，
collector 重新計算 projection fingerprint 並核對 sample 的 DB run provenance，匹配後才綁定 run_id。
同 key 不同來源、擷取時間或 canonical 值，以及僅宣稱 success 的 proof 都不能通過。測試以注入 UTC 時刻驗證日期邊界，
live exporter 無 CLI／環境時鐘覆寫，使用實際 UTC 時刻。

SSM collector 將 standalone exporter 原始 JSON 以 gzip/base64 傳輸；每個 stdout chunk 最多
16,000 字元，避免 `GetCommandInvocation.StandardOutputContent` 的 24,000 字元截斷。
小 payload 可 inline，大 payload 保存在同一 container 的 `/tmp/findb-staging-evidence-<nonce>.gz`
（隨機 32 位 hex nonce、exclusive create、0600），透過額外同 unit SSM commands 依序讀取。
Collector 先檢查 raw 8 MiB、compressed 2 MiB、最多 175 chunks 與 byte/count metadata，
再驗 compressed SHA-256、bounded gzip 解壓、原始長度／SHA-256，最後才解析 JSON；遺失、
重複、亂序、損毀與超預算一律拒絕。單 probe 含 chunk reads 共用 180 秒 deadline，exporter
子程序最多 120 秒且限制 stdout file size；不修改 evidence 日期、原始 receipts 或 assessment。
成功／失敗都會 best-effort 清理 nonce artifact（最多 10 秒），清理失敗不遮蔽原錯誤。
中斷留下的孤兒檔由下次 probe 僅清除專用 prefix、同 owner、regular file 且超過 24 小時的檔案；
此期限遠大於 collection deadline，不清除仍在蒐集中的檔案。測試透過本地執行完整 generated
shell wrapper 與模擬 24k SSM stdout 驗證五 feeds／兩日期及難壓縮多 chunk roundtrip、checksum、
錯誤與清理；不連 AWS，不增加 bucket、IAM 或跨 unit credentials。

## 環境與 profile 一致性

兩個 AWS 環境共用部署 schema、設定 loader、必要 gates 與健康驗收。
`test_execution_profiles.py` 覆蓋九條日線 feed 的凍結樣本、`full_market` 以外 profile 的 422 拒絕、canonical 覆寫後持久化證據及缺漏告警；
`test_scheduler_start.py`／`test_full_market_lifecycle.py` 驗證
緊急停止的 audit、冪等與 first dates 保留；Infra `test_fetcher_host_preflight.py` 驗證主機上的
Pilot／Shioaji 殘留與統一版以前的 scheduler 都以 unknown consumer 拒絕。
`infra/tests/test_full_market_checkpoint_entry.py` 執行 workflow 實際傳輸的 checkpoint guard；
Fetcher host／shutdown／inventory suites 覆蓋停止、訊號、遺失狀態及失敗回退。
Shutdown 與 inventory suites 的假 `docker`／`sudo` 由 `infra/tests/fake_daemon.py` 提供：每個指令是只
轉送參數與指定環境變數的 bash client，狀態與判斷集中在 pytest 行程內的 localhost daemon 並逐次序列化。
Shutdown 的 activate 案例約上千次呼叫，不再各自啟動 Python 直譯器。
執行部署／shell 腳本的測試以 `script_env()`（`backend/tests/script_env.py`、`infra/tests/script_env.py`）
建立環境：只帶入 `PATH`、`HOME`、`TMPDIR` 與 locale，其餘變數由測試明確設定，避免開發機或 CI 的
`AWS_*`、`APP_ENVIRONMENT`、`FETCHER_*`、`GITHUB_*`、`ACTIONS_*` 改變腳本行為或寫入 `GITHUB_OUTPUT`。
執行 repo 自身 Python／pytest 子行程的測試（例如 migration、ORM 隔離）仍繼承完整環境；
`backend/tests/test_script_env.py` 掃描 backend／infra 測試：每個 `subprocess` 呼叫都須明確傳入
`env=`（省略即隱式繼承），並阻擋其他繼承完整環境的寫法。
AWS 實際部署與 native feeds 驗收是另外的結果，不以 fixtures 或靜態檢查替代。

`fetcher/tests/test_finlab_file_cache.py` 覆蓋五欄位重複呼叫的 frame 釋放、
實際 storage 與舊 package alias、storage replacement、各錯誤路徑及 SDK lock。
Fetcher CI 與 `pnpm setup` 都安裝 FinLab extra（`uv --directory fetcher sync --frozen --extra finlab`：
固定版本的 SDK、pandas、pyarrow），FinLab 的測試在 CI 實際執行，不因缺套件而略過；多數測試仍以假的 SDK
套件模擬固定版本的結構。`fetcher/tests/test_finlab_sdk_contract.py` 以真實的 SDK 執行 exec'd worker：只替換 worker 內的 HTTP 傳輸並拒絕所有 socket，每個情境使用獨立的 interpreter 與
home 目錄。涵蓋整表下載後投影成單一目標日、已有 cache 時先要求更新再 fallback 到整表、API 回報的用量與
計費位元組數、只送出 API token、不詢問 PyPI，以及認證、配額、網路失敗各自的失敗類別（認證錯誤不得開啟
SDK 的登入）。只有沒裝 extra 的環境才會略過這個模組；CI 另外在建好的 FinLab image 裡執行
`verify_sdk_contract()`，確認 image 內是審核過的版本與結構。離線測試不取代 staging 的記憶體觀測與真實 API 驗收。

## 有效日曆政策回歸

`test_effective_calendar.py` 覆蓋 staging／production、五條日線 feeds 的無日曆／週末／跳過政策，
以及 draft、部分發布、閏年與不寫入的預設查詢。Fetcher recovery 測試驗證週末仍取得 Source 決策，
skipped_calendar 不建立本機抓取工作。Dashboard 驗證來源標示、政策略過與 profile cache 隔離。

`pnpm check`、`pnpm test` 與兩環境 IaC format／validate／plan 必須通過後才能部署。
以上架構與 fixture 驗收不代表 provider／R2 native 資料問題已排除。

## Provider work 整合測試

Backend dev group 以 editable path 安裝 Fetcher，僅供真實跨 application 測試；production `uv sync --no-dev`
不會安裝 Fetcher 或 provider SDK。`test_provider_work_runtime.py` 以 sync transport bridge 將實際 Fetcher
FullMarketRuntime／historical runner 連至 authenticated ASGI Source，再執行真實 normalization、DB fencing、
canonical proof 與 shared flock；只替換外部 provider response／R2 upload。它驗證 Full → historical → Full
handoff 與 controls 保持 running。`test_provider_work.py` 另涵蓋 queue enforcement、Twelve Data／FinLab／TAIFEX
historical 授權、acceptance／close transaction barrier、FIFO／retry／heartbeat recovery 與 retained-raw rerun。

`test_provider_work_adapters.py` 的 enabled native runtime 矩陣完整執行 `provider_work_runtime_support.SCOPES`
的 historical scopes（Twelve Data US equity EOD、FinLab TW equity EOD、TAIFEX TW futures EOD）；使用真
adapter、Source client、authenticated ASGI、worker 與 canonical proof，僅以 fixtures 取代 native SDK／HTTP
回應與 R2，不需下載 provider SDK 或持有 live credentials。`RuntimeHarness.run()` 依 `execution_timeout`
（預設 25 秒）重設 deadline；需要較長時間的 harness（例如 FactSet）設定 `execution_timeout`，不能只改
`deadline`，否則平行執行可能在中途造成 heartbeat 與 settlement 被測試本身截斷。

Fault cases 包含 intent commit ACK 遺失、local save 後
ingest 前取消、local save crash、intent／cancel transaction barrier，以及 daily stop 後 prepared 排空。
取消／停止期間不新增 provider I/O，accepted nonterminal run 仍保留 whole-work owner；取消狀態與缺漏保持真實。
`backend/tests/test_provider_work_projection.py` 以 PostgreSQL 驗證大量 retained rounds 與約 42 MB
minute prepared 仍只執行固定三次 SELECT（含 historical／HK eligibility 最多五次），不讀取完整
body／manifest／scope／proof／token，不因工作數增加 N+1。涵蓋五 providers、Full daily、
terminal／nonterminal receipts、原 prepared 排空、pending error report、window／cooldown／
not-before／batch-yield／recovery、historical expiry eligibility 與 current／historical failure 顯示，
並透過 authenticated Viewer API 驗證原回應與 401／403。效能數據只作量測，不使用易受 CI 負載
影響的毫秒斷言；SQL 形狀與呼叫數是回歸條件。Production endpoint 上線驗收仍須另行執行。

Admin single／bulk endpoint 測試驗證新 run／audit／FIFO fence；failed rerun 使用實際 worker failure path，
不以直接改 run status 代替 normalization。

Closed-round 回歸涵蓋 daily、FinLab 與 Twelve Data：close commit 後失去 ACK，復原不新增
provider I/O；partial frozen scope 先安全 retry，再完成原 members。
Daily 另驗證 stopped 429／503 retry 可 claim，且結束後不再阻塞 provider。
Stop／drain handoff 另驗證原 prepared 已 terminal、只剩未抓取 members 時，stopped queued work
不能以「曾有 prepared」反覆占據 runnable head；maintenance consumer 可直接前進。合法 start 同
profile 後由新 attempt 接續同一 frozen scope，保留 first date、原 bytes／receipts 與 failure budgets。

Fetcher `test_provider_work.py` 使用真 subprocess 驗證 orphan FD 持鎖、timeout terminate／kill／reap、
uncertain-stop quarantine 與四種 native response 的 raw-upload crash／restart。Host preflight
測試位於 Infra `test_provider_work_preflight.py`。

同一 native scope 矩陣另驗證 Source 408／503 tail retry **入列後**才取消的排空，以及 DatasetInactive
永久拒絕：取消不新增 native I/O，原 prepared 可繼續；永久拒絕保留實際 status／code／digest 與
manual pending identities，安全結束後 provider 可用。Source／Admin single／bulk 三路 retained-raw
rerun 使用真 worker 驗證較新 canonical precedence 的零寫入 failed settlement 與 lost-ACK replay。
Scoped FIFO 測試以兩把不同 dataset 權限的 authenticated Source keys 和 transaction barrier，驗證
較窄 consumer 不能超越全域 provider head、其他 provider 可同時前進。

`test_provider_work_daily_faults.py` 以 actual daily adapters、authenticated Source、真 worker 與 proof
覆蓋 Twelve Data US EOD、FinLab TW equity／ETF EOD 與 TAIFEX futures EOD；429、503、lost accepted ACK 與
native network fault 後同一 attempt 不再新增 member acquisition／intent，下一 attempt 完成原 scope。
`test_provider_work_transitions.py` 覆蓋 failure-induced sibling cancellation 後無 historical consumer 的
maintenance claim，以及 actual account governor 四次 predispatch quota wait 後恢復；保留真正 dispatch
failure 的原 budget 與 account usage。SQLite frozen-v9 DDL 測試驗證 transactional v10 upgrade、升級
中 hard crash／reopen、原 rows／prepared／receipts／pins 不變，未知或實際失敗不退款。

FactSet runtime harness 的 native snapshot `fetched_at` 與 Source fixture 共用同一個 UTC-aware
測試時鐘；historical、daily 與 prepared drain 都必須在 harness 安裝，避免固定服務時間與真實
producer 時間漂移。偏移一天的 pipeline regression 驗證 raw timestamps 與服務時間一致；不得
放寬 production 五分鐘 freshness 限制，也不移動 account pacing、monotonic deadlines 或 lease 時限。

共用 `RuntimeHarness` 的所有 TAIFEX cases 透過測試限定的共用 monotonic clock 控制 acquisition 與
Source grant receipt，涵蓋 historical、daily、maintenance 與 prepared retry；不能只在單一 test file
安裝時鐘。UTC、account pacing、asyncio 及 harness timeout 預設仍使用真實時鐘。這些案例驗證狀態轉移，
不應要求繁忙 CI runner 在 50ms 內完成真實 DB／ASGI 往返。另以同一時鐘在最後 work
authorization 返回時推進 51ms，驗證原 50ms grant 失效、無 native I/O／actual_start、queued retry，
再以新 grant 完成同一 work。Production 時限及 dedicated Fetcher elapsed-time tests 均保持不變。
`account_clock` 推進 governor wall clock 時保留已安裝的 dispatch monotonic clock；helper regression
驗證組合後仍會拒絕過期 grant，且 teardown 還原兩個模組的時鐘。Prepared retry cancellation 的
408／503 案例另注入實際 60ms Source work-authorization 延遲，確認原 prepared bytes 可繼續排空、
不新增 native I/O。

Production `_ProviderProcess` 使用 `subprocess.Popen`／exec 與明確 `pass_fds`；測試也以 subprocess／exec
啟動子行程，不用 `fork()`：多執行緒的 pytest process 呼叫 `fork()` 時，`backend/tests/conftest.py` 會讓
整個 session 失敗。`sqlite3.Connection` 的 context exit 只處理 transaction，不會 close；測試在再次啟動
native child 前，quota 注入與 SQLite diagnostics 須先 commit、再 close。完成 normalization 的測試 stub 必須提供與該 member records 一致的
`total_records`／`success_records`，不能只給 status 而把 AttributeError 當作 Source error。

`test_provider_work_maintenance.py` 以 authenticated ASGI／owned PostgreSQL 驗證 explicit／automatic
兩條 maintenance 路徑在 daily controls stopped 時，Twelve Data、FinLab 與 TAIFEX 的 native catalogue／official HTTP 503
都能安全結束 round、tail retry、釋放 host FD 並直接 claim 下一工作；另有 transport、403、格式拒絕、
真正 predispatch quota 四次等待及跨 runtime restart 原預算耗盡驗證。
Daily native 十二資料 HTTP 429／200-code429 測試只涵蓋 Twelve Data US daily feed，historical 只用
US scope；以 native MockTransport、真 Source／normalization／proof，分別驗證 daily `FULL_WORK_MAX_ATTEMPTS` 與 historical
schedule 上限、cooldown 跨 tail／重啟保存、耗盡 manual 或最後合法 attempt 成功，沒有增加 historical scopes。
Account clock fixture 只移動 governor、PG queue／retry sender 與已由 Source 驗證的回傳 authorization 時間座標，不清除 usage、
cooldown、audits 或原 failure counter。

Native HTTP429 使用真 `Retry-After: 120`，驗證原 tail `not_before` 超過60秒、journal cooldown 跨重啟
保存，且同 provider 的 authenticated retained-raw rerun 在原 work 冷卻時可取得 fence、完成真 worker
normalization／settlement；原 native call count／account ledger 不變，原工作到期前仍不可 claim。
`test_observed_cooldown_survives_restart_fences_new_io_and_sets_tail_deadline` 另驗證 journal reopen、
fence 優先、pure predispatch wait、原 prepared bytes 與 tail deadline，heartbeat failure 不會降級成等待。

Maintenance 503 的有效body與被bounded reader拒絕的body都保留實際HTTP status並安全tail retry；
原public ReadinessBlockedError／quota exception相容性仍驗證，malformed HTTP200維持明確failed/manual。

Maintenance 實際 Source／owned PostgreSQL matrix 另納入上述三個 provider 的 transport／403／malformed200／
predispatch quota siblings，以及 TAIFEX 官方 HTTP200 `{}`、空list、非object row、缺Date、Date非字串、
無效／不一致日期、有效日期但錯誤report body；兩入口都須明確 failed/manual、owner free、下一runnable
可claim，且不能產生 no_data proof。FinLab malformed200 依現有pipeline先取得4份official
snapshots才解析，TAIFEX官方JSON格式案例僅1個native call；historical五report/manifest驗證維持原路徑。

`test_provider_work_first_plan.py` 不預建 TAIFEX daily plan：actual native latest503／dated503、純quota、
not-published 與永久403均驗證安全round／下一工作claim；依原Admin規則發布dated universe後，同一
work完成，valid native reports不重抓。`test_provider_work_not_published.py` 與 daily fault suite驗證
TD US historical／US daily 在 fresh runner 下從舊日期200回覆恢復，首原operation真正native兩次，
negative bytes/hash、原budgets及全scope保留。Fetcher journal tests另驗證valid／
invalid legacy cache升級、prepared與budget不變，以及有效raw cache的原crash/restart行為。

`test_provider_work_dispatch_fence.py` 以 HTTP MockTransport、FinLab SDK gateway 與 FactSet 子行程
驗證 governor wait／account-auth return 後的 heartbeat／generation races：native calls 與
charged requests 必須為0，保持 recovery blocked；另驗 legacy governor reopen、reason/deadline單調保留及
cooldown publication ACK失聯隔離。正常SDK bootstrap與account security suites仍須通過。
`test_provider_work_unknown_cooldown.py` 以 authenticated Source／owned PostgreSQL 保存 crash-point
owner、manifest、原job budget與armed／unknown／legacy floor snapshot，然後fresh coordinator恢復；
六參數含publication ACK遺失，驗PG cooldown、原unknown liability／budget保留、prepared／retained-raw
排空、另一provider同時持有slot+flock、到期原scope完成，無claim後持owner睡冷卻。

### FinLab SDK 與過期 cutover 邊界

- `fetcher/tests/test_finlab_work_boundaries.py` 使用真實 exec'd provider worker／IPC，涵蓋
  catalogue 與 data 唯一授權點的 stop、heartbeat／generation 失效、slow fence、slow grant、
  expired IPC grant、worker 不連 PyPI 與 stop-reap；另驗證 negative table snapshot 跨 reopen 保留，
  valid cache 不新增 SDK I/O，prepared bytes／budget 不變且不序列化任意 SDK 物件。
- `backend/tests/test_provider_work_expired_cutover.py` 以 authenticated Source／fixture-owned
  PostgreSQL 跑 `SCOPES` 的三種 historical scopes，涵蓋 prepared expired 首項、空 expired head 加 prepared
  sibling、重複兩次 cutover、原 body 排空及後續 claim；一般 manual failure 不復活。
- `backend/tests/test_provider_work_not_published.py` 的 FinLab 案例驗證缺目標日期先保存
  negative observation，下一輪完成原 frozen members 且不清除原 budget／觀測。

這些測試使用離線 SDK／HTTP／R2 seam，沒有驗證 live provider 或 AWS rollout。

- `backend/tests/test_provider_work_live_expiry.py` 驗證 `SCOPES` 三種 historical scope 的精確當地
  到期邊界、兩條授權路徑、成功授權不更新 item lease、新 manifest／intent 拒絕，及 active owner
  已保存 prepared 的原 body 排空與 `BACKFILL_EXPIRED` 保留。
- `fetcher/tests/test_provider_work_suspension_budget.py` 涵蓋 daily／historical／maintenance
  的 predispatch wait、先前 field 已完成後停止／quota wait 與原 retry ceiling；retry ceiling
  每輪使用不同 dataset，避免 durable response replay 讓該輪沒有實際派送。
  Dispatch-fence lost-ACK 測試在斷言 quarantine 後只釋放該測試自行建立且無 native child 的 handles，
  可與 FinLab tests 換序執行；產品的 quarantine／recovery 行為不變。

- `fetcher/tests/test_provider_process_reap.py` 注入 SIGTERM／SIGKILL 的 PermissionError，
  驗證已退出 child 仍完成 reap／group proof，活著或無法 probe 的 group 則 recovery blocked。
  Worker 測試只在 parent 使用假時鐘；`tests/provider_worker_support.py` 的 `child_deadline` 把
  有效／過期判定映射為 worker 的真實 monotonic 期限，保留產品 50ms grant 且不受 IPC 排程延遲影響。
  同一 support 產生離線假 `finlab`／`pymysql` 套件，只經 `PYTHONPATH` 提供給 worker launch，
  正式程式碼不加測試 hook。`fetcher/tests/test_provider_worker.py` 驗證未知操作 fail closed、
  worker 只繼承 pipe 與 whole-work FD、credential 不在 argv／environment、多執行緒 parent
  不觸發 fork 警告，以及 parent 被 kill 後 worker 仍持有 lock 至結束。

- `backend/tests/test_provider_work_daily_manifest.py` 透過 authenticated Source API 驗證
  Full 在 claim 後停止時拒絕首次 manifest，已凍結相同內容仍可重播與安全 close／settle。

## Backend 排程發布與 Fetcher bootstrap

`fetcher/tests/test_execution_config.py` 驗證完整 snapshot 替換、digest／schema／scope／adapter 拒絕、
每輪版本隔離、API 失敗清除前輪快照、Source Retry-After、drain 不規劃日期，以及紐約 DST／跨年邊界。
`backend/tests/test_provider_catalog.py` 直接將 Backend 發布內容交給獨立 Fetcher resolver，避免雙方
各自測試通過卻無法互通。Provider-work integration tests 驗證重啟後的新排程不改寫 frozen feed、
calendar、plan、prepared bytes 與收據；只有同一 daily identity 的明確 frozen-feed 回應可略過 enqueue。

Fetcher CI 在三個實際 images 中禁止網路、以唯讀 root 對八個 providers 執行 `--check`、
`full_market` 的 `--initialize-state`／`--health` 與 historical `--check`（FinLab 另含 `intraday` lane、FMP 另含 `equity` lane），並確認 image 不含舊排程檔。
跨環境 frozen membership 的 parity 測試以 installed descriptor 的全部 acquisition feeds 參數化。
部署測試涵蓋 bundle v11 的 bootstrap／inventory allowlist、未知／缺失 consumer 拒絕（低於下限 v11 的主機一律拒絕），以及 apply 失敗時
還原原 container、image、pointer 與 checkpoint。
