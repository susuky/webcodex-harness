# 安裝、管理與維護

一台電腦先啟動 Server 與 Runner，完成 `projects_list`，再接 ChatGPT。多台電腦共用 Server，各自啟動 Runner；管理頁與任務紀錄沿用同一套資料。

## 第一次工具呼叫

準備 Git、ripgrep 與 [uv](https://docs.astral.sh/uv/getting-started/installation/)。`uv` 會依專案需求選用 Python 3.11 以上版本。

Ubuntu：

```bash
sudo apt install git ripgrep
git clone https://github.com/susuky/webcodex-harness.git
cd webcodex-harness
uv sync --locked
uv run webcodex init --project /absolute/path/to/repo
```

Windows：安裝 [Git](https://git-scm.com/downloads/win)、[ripgrep](https://github.com/BurntSushi/ripgrep#installation) 與 uv，重新開啟 PowerShell。

```powershell
git clone https://github.com/susuky/webcodex-harness.git
Set-Location webcodex-harness
uv sync --locked
uv run webcodex init --project 'C:\src\my-repo'
```

在兩個終端機分別啟動：

```text
uv run webcodex serve
uv run webcodex runner
```

第三個終端機驗證：

```text
uv run webcodex doctor
uv run webcodex call projects_list
```

成功結果包含 `local/project` 與 `online: true`。接著執行完整示範：

```text
uv run python examples/same_turn_demo.py --project local/project
```

它建立任務、執行四秒命令、沿用原 job／process 取得輸出，再保存完成狀態。輸出包含 `demo started`、`demo finished` 與 `exit_code: 0`；[操作展示](DEMO.md)說明在 ChatGPT 中使用相同流程。

ChatGPT 的連線入口、Bearer token 與 tunnel 設定見[連線指南](CHATGPT.md)。設定預設位於 Ubuntu 的 `~/.config/webcodex-harness/`，Windows 的 `%LOCALAPPDATA%\webcodex-harness\`。已有設定時保留原檔。

## 管理頁

開啟 `http://127.0.0.1:8765/manage`。設定帳密後使用帳號與密碼登入；未設定時以 `client.json` 的用戶端 Bearer Token 換取管理 session。使用遠端 Server 時改成該 Server 的入口網址。

管理頁以任務列表與詳情呈現進度，支援多詞搜尋、來源、專案與狀態篩選。收藏與最近瀏覽可從列表選單切換；「篩選與檢視」可儲存篩選組合及選擇版型。手機使用同一入口調整篩選，搜尋與「待處理」保留在頂端。

預設顯示「未完成」，排除已完成與已封存；「全部任務」包含這兩類。「執行／排隊中」只列目前工具或背景工作，「需要處理」只列待回覆、待核准或專案位置變更，「執行狀態待確認」列尚未確認的背景工作。已完成任務即使保留舊程序資訊，也只歸入完成範圍。

列表依版型顯示步驟進度與最近操作；詳情保留開始與最近操作的完整時間。最近操作取自實際工具呼叫，不因管理頁輪詢而刷新。選取任務先顯示已載入的摘要與狀態，執行紀錄再補入；命令輸出預設收合。背景命令的觀察超過 90 秒或執行端離線時，顯示「待確認」；重新讀取原命令的結果後才更新狀態。沒有目前工具或背景工作時顯示「無執行工作」，歷史錯誤留在執行紀錄，不會讓任務一直顯示待處理，也不會自動把任務標為完成。

具 `write` 權限的檢視者可「標記完成」或「重新開啟」，由來源的狀態端點呼叫既有 `task_update` 保存原任務狀態，保留摘要、計畫與歷史；來源 Token 也須允許 `write`，並已更新至支援狀態端點的版本。標記完成會停用原任務的自動續接通知，已啟動的工具與背景命令繼續執行。只有 `read` 權限時不顯示狀態修改按鈕。計畫尚有未完成步驟時，標記完成會先顯示剩餘步驟數；確認後顯示「已標記完成」，「最後回報的步驟」保留實際回報狀態。

「待處理」按鈕會集中尚待回覆或核准的任務，也可只看未讀事件。具 `read`、`write` 權限且來源明確提供 `can_answer_questions` 時，問題下方會顯示輸入欄及「送出回覆」。每次回覆只更新該任務的指定問題與回覆事件；答案上限 16,000 字，成功後立即更新剩餘問題與待辦數。未送出的草稿在自動更新與任務切換時保留，送出失敗時可保留文字重試，登出時清除。舊版來源提供「複製回覆指令」，可貼回對應的 ChatGPT 對話處理。已完成或已封存任務需先重新開啟或還原才能送出回覆。

任務詳情可展開「已回覆」，查看近期問題、答案與回覆時間（最多 30 筆）；複製摘要與接手指令會附上這些已回覆決策。

通知從「篩選與檢視」自行開啟，針對新出現的待辦事件通知。首次讀取的歷史待辦不會重複通知。執行紀錄可搜尋文字、切換前後匹配項目及跳到錯誤；自動更新會保留閱讀位置。

具寫入權限時，可在任務詳情封存已放棄的工作。任務會歸入「已封存」，保留原本的完成狀態。封存會停止接手、新工具呼叫、自動續接與排隊派送。已派送的工作可以完成並回寫結果。從「已封存」可查閱歷史，明確還原後原有排隊工作才會恢復派送。MCP 可用 `task_list(include_archived=true)` 查找封存歷史。

從舊版升級時，本機封存偏好會匯入原任務。跨來源的舊偏好會在任務中心讀到新版來源時同步，來源 Token 須具備寫入權限。等待同步的舊項目顯示「封存待同步」。

密碼由 scrypt 雜湊保存；帳密與 Token 登入均使用 HttpOnly、SameSite=Strict Cookie，有效七天，重新整理頁面保留登入，登出或 Server 重啟後失效。Cookie 僅授權管理頁 API，保留目前 client 權限與任務 owner 檢查。未設定管理頁密碼時，`/api/manage/session` 宣告 `token_login_enabled: true`，前端以 Bearer Token 呼叫 `/api/manage/login` 換取 session。舊版 Server 未宣告此能力時，沿用原 Token 流程，Token 只留在頁面記憶體，重新整理後需再次輸入。

在本機安裝環境產生雜湊（密碼不會顯示在終端或 shell 歷史）：

```bash
uv run python -c 'from getpass import getpass; from webcodex.management_auth import hash_password; print(hash_password(getpass("Password: ")))'
```

將輸出的雜湊填入 `server.json`：

```json
{
  "management_login": {
    "client_id": "viewer",
    "username": "operator",
    "password_hash": "<上一步產生的 scrypt 雜湊>",
    "origins": ["http://runner.example:8790"]
  },
  "allowed_hosts": ["127.0.0.1", "localhost", "linux-runner"]
}
```

`username` 是登入帳號，省略時沿用 `client_id`。`client_id` 須對應既有、具 `read` 權限的 client。`origins` 使用完整的協定、主機與埠；它只擴充管理頁的瀏覽器入口，其他工具 API 仍使用 `public_url`。Tailnet 入口需另將 Tailscale 位址轉送至本機服務；Server 本身可繼續綁定 loopback。

### 統一任務中心

多台 Runner 已共用同一個 Server 時，直接使用該 Server 的管理頁。有多個 Server 時，可在作為任務中心的 `server.json` 中，為檢視者設定 `management_sources`：

```json
{
  "clients": {
    "viewer": {
      "token": "<用戶端 API Token，至少 32 字元>",
      "projects": [],
      "permissions": ["read"],
      "management_sources": {
        "linux-runner": {
          "label": "linux-runner · Ubuntu",
          "url": "http://127.0.0.1:8787",
          "token": "<linux-runner 原用戶端 Token，至少 32 字元>"
        },
        "windows": {
          "label": "Windows",
          "runner_labels": {"wsl": "Windows · WSL"},
          "url": "http://127.0.0.1:18769",
          "token": "<Windows 原用戶端 Token，至少 32 字元>"
        }
      }
    }
  }
}
```

這是 `clients` 欄位的設定範例；保留 Server 的其餘必要欄位。來源 URL 使用 HTTPS，或已建立 SSH 轉送的 loopback HTTP；上述 Windows 埠只是轉送範例。設定檔須維持私有，來源憑證留在 Server，瀏覽器只取得來源名稱。來源 Token 沿用能讀取原任務 owner 的用戶端身分及專案權限。

`projects` 與 `project_roots` 都為空時，任務中心只列出設定的遠端來源；有本機專案時，也會列出「本機」。新增來源不會搬移任務或重新登記 Runner，舊版 Server 的既有管理 API 也可作為來源。

`runner_labels` 可為同一 Server 的執行環境命名；上例將 `wsl` 顯示為「Windows · WSL」，其他 Runner 顯示為「Windows」。介面依環境分組連線與篩選，來源仍只讀取一次。專案選單使用完整任務目錄，保留不同來源、執行環境的同名專案。

任務依實際背景工作、需處理狀態與最近更新排序，搜尋涵蓋來源內的全部任務。不同來源即使任務 ID 相同，選取、輸出與接手指令仍各自獨立。某個來源斷線時，其已載入資料會標示舊紀錄與最後讀取時間，其他來源仍可操作。

在任務詳情複製「接手指令」，貼到可使用對應 WebCodex 連線的新 ChatGPT 對話。新對話以原 `task_id` 讀取目前進度，沿用原 `job_id` 與 `process_id`；使用者明確要求轉移控制權時才呼叫 `task_takeover`。複製交接內容會保留目前的卡片控制權與命令。舊版來源可提供任務摘要、程序與輸出；新對話用 `task_get` 取得完整交接資訊。

「程序」是 agent 啟動的一次命令，例如測試、下載或網站預覽；同一任務可留下多筆歷史命令。Runner 心跳只代表執行端可連線，命令狀態以該命令最後一次觀察為準。管理頁與卡片的內部狀態查詢不計入新工作的排隊數。

「開始時間」使用首次非內部觀察工作的建立時間；尚無工作時顯示任務建立時間。舊版來源未提供時間欄位時，選取任務後讀取第一筆 `task.created` 事件並快取建立時間；不會將最近幾筆工作的時間推測為開始時間，也不會為列表批量讀取完整任務。事件缺失時維持無日期，來源更新後直接使用原有時間欄位。

摘要沿用原任務內容，支援 Markdown 段落、清單、程式碼及 HTTP／HTTPS 連結；顯示排版不會改寫摘要或自動翻譯。`task_update` 指引要求後續摘要使用使用者語言及短段落。模型是否仍在思考沒有直接訊號，頁面只呈現可觀察的工具與背景命令。這個入口不分配 GPU 或其他運算資源。

## 桌面與瀏覽器依賴

| 用途 | Windows | Ubuntu |
| --- | --- | --- |
| 語意控制 | Windows PowerShell 5.1；內建 `UIAutomationClient`、`UIAutomationTypes`、`UIAutomationClientsideProviders` | `python3-gi`、`gir1.2-atspi-2.0`、`at-spi2-core`；桌面 D-Bus session |
| 截圖與座標控制 | `uv sync --locked --extra computer`；互動桌面 | `uv sync --locked --extra computer`；X11 桌面 |
| Playwright | Node.js、Chrome、已安裝的 browser-tools | Node.js、Chrome、已安裝的 browser-tools |

`doctor` 檢查語意控制依賴能否載入。工具操作與原生驗收見[語意桌面](SEMANTIC_DESKTOP.md)、[桌面操作](COMPUTER_USE.md)與[瀏覽器操作](BROWSER_USE.md)。

## 分享診斷

```text
uv run webcodex doctor --share --output diagnostics.json
```

診斷包含版本、平台、工具可用性、設定檢查、Server HTTP 狀態、client 驗證及 Runner 上線數量。分享模式使用欄位白名單：路徑以標記取代，不匯出 Token、設定原文、環境變數值、命令輸出或原始例外訊息。

| 結果 | 處理方式 |
| --- | --- |
| `server_config`／`runner_config` 失敗 | 按 `fields` 的欄位、錯誤類型與數值限制修正；JSON 語法錯誤會提供 `line`／`column` |
| `ConnectError`／`ConnectTimeout` | 檢查 Server 程序、網址、連接埠及防火牆 |
| HTTP 401 | 使用 `client.json` 的 Token，確認 Server 中仍有對應 client |
| HTTP 403 | 比對瀏覽器 origin 與 `public_url` |
| 專案 0 個 | 檢查 Runner 登記及 client 的 `projects`／`project_roots` |
| Runner 上線 0 個 | 啟動該 Runner，確認其 Server URL 與 Runner Token |
| 語意依賴未載入 | 安裝上表套件，從已登入桌面啟動 Runner |

`doctor --config-dir PATH` 可檢查不同設定目錄。Server 與 Runner 分機時，在各自機器執行；未安裝的設定會顯示缺少的項目。

## 更新與回復

程式修改與服務換版分開處理。準備新版、執行測試時，現有 Server、Runner 與背景命令繼續運作。需要換版時，先查看 Runner 現在有哪些工作：

```text
uv run webcodex update-check
```

update-check 讀取現有 process／delivery journal，列出仍在執行的 process ID、task ID 與 delivery ID。Runner 重新啟動會結束它管理的程序，因此有工作時保留原 Runner；在使用者允許的維護時段完成換版。

使用相同設定與 state 啟動新版後，以 doctor、projects_list 及一次實際工具呼叫確認服務。ChatGPT 工具定義有更動時，重新整理外掛工具清單並開啟新卡片。

需要保存資料庫或設定副本時，手動執行：

```text
uv run webcodex backup
```

backup 依要求複製設定與 SQLite 資料庫。日常工具、專案授權與程式更新不會自動備份整份工作歷史。回復程式版本時依該版本的 state schema 處理，服務停止後再進行資料結構轉換或資料還原。`process_states` 只允許一個 Server 寫入同一 state。

### 舊版狀態表轉換

從使用 `agent_observations` 的版本升級時，新版 Server 會在 `process_states` 不存在時，從既有 job metadata 建立目前狀態，合入 `agent_observations` 後移除舊表。以下轉換均保留歷史 `jobs`。若新舊版本曾交錯寫入且未先還原舊表，先合併兩表中的 legacy agent 狀態，再重建 `process_states`。

**回復到使用 `agent_observations` 的版本：**先停止新版 Server，在該 state 的 SQLite 資料庫執行下列 SQL，完成後再啟動舊版。

```sql
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS agent_observations (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    agent_id TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    status TEXT NOT NULL,
    exit_code INTEGER,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY(task_id, agent_id)
);
INSERT OR REPLACE INTO agent_observations
    (task_id, agent_id, job_id, status, exit_code, created, updated)
SELECT task_id, process_id, job_id, status, exit_code, started_at, observed_at
FROM process_states WHERE tool = 'subagent_get';
COMMIT;
```

**從該舊版再次升級：**先停止舊版 Server，保留 `agent_observations`，在同一資料庫移除過時的目前狀態表：

```sql
BEGIN IMMEDIATE;
DROP TABLE process_states;
COMMIT;
```

再啟動新版 Server，由既有 migration 從 `jobs` 與 `agent_observations` 回填 `process_states`。

## 容量與保留期限

Runner 預設不限同時執行的程序數。若要限制，在 `runner.json` 將 `max_processes` 設成 1 到 128 的整數。刪除這個欄位或設為 `null` 可取消限制。設定在下次啟動 Runner 時生效。

### 只清理歷史圖片

在 Server 主機執行下列命令，預覽已完成或已封存且最近 7 天沒有更新的任務中，可清理的 `view_image` 回傳圖。非預設安裝位置請加上 `--config-dir` 指向存放 `server.json` 的目錄。

```bash
uv run webcodex prune-images --days 7
```

加上 `--apply` 會永久移除符合條件的回傳圖，即使原圖已不存在。`--days 0` 涵蓋剛完成或封存的任務。清理保留路徑、圖片格式、工作狀態與時間，原始專案檔案、`view_images` 拼圖及其他工具輸出均保留。舊工作回傳清理提示，重新呼叫 `view_image` 會讀取專案內當前檔案。

命令分批提交，可重複執行。`payload_bytes_saved` 是回傳內容減少的位元組數，SQLite 會重用空頁。此命令獨立於 `retention.json` 的容量政策。

### 清理多種輸出與附件

設定保留三十天、容量目標 1 GiB，先看預覽：

```text
uv run webcodex retention --days 30 --max-mib 1024 --save-policy
```

確認清單後套用：

```text
uv run webcodex retention --apply
```

政策保存在設定目錄的 `retention.json`，每次呼叫依天數與容量挑選最舊資料。任務已完成或已封存，且沒有待處理工作時，清理範圍包含已結束的程序記錄、瀏覽器附件、Server job 的輸出與截圖，以及 Runner 已確認送達的副本。正在執行、結果未知、待處理工作、瀏覽器設定檔與安裝檔都保留，task／job ID、owner、狀態、結束碼與時間也保留。

容量統計針對可清理的 payload、log 與 artifact。保護中的資料與 SQLite metadata 持續保留；保護資料超過目標時，結果顯示 `capacity_blocked_by_protected_data`。`removed_file_bytes` 是已刪除檔案的容量，`reclaimed_payload_bytes` 是 SQLite 可重用的空間。若要縮小 SQLite 實體檔案，在服務停止的維護時段備份後執行 `VACUUM`。

Runner 分機部署時，只能清理本機可驗證的紀錄。清理任務附件與 Server job 輸出時需要讀取對應的 Server state。政策只在執行 `retention` 時套用。

`retention` 目前要求設定目錄內有 `runner.json`；只有 Server 的部署需提供對應的 Runner 設定與可讀取的 state 路徑，才可使用這個清理命令。
