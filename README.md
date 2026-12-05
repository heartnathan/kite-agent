# Kite Agent 🪁

> 原名「翼鸢 Agent」。英文名 **Kite**（鸢），GitHub 倉庫：`heartnathan/kite-agent`。

一個完整的 AI agent web app：**單埠**部署（Pxxl、翼龍面板、Docker 皆可），純 Python 依賴，不需要 Node。

同一個埠口同時提供：

- **網頁 UI**（`/`）— 串流對話、工具卡片、待辦清單、工作區檔案、Skills / MCP / 記憶管理
- **REST API**（`/api/*`）— chat（SSE 串流）、agents、sessions、skills、MCP、記憶、檔案
- **健康檢查**（`/api/health`）— 不需密碼，給容器探測用

## 兩種儲存模式

| | 伺服器模式 | 瀏覽器模式 |
|---|---|---|
| 啟用方式 | 設定 `DATABASE_URL`（Turso）+ `TURSO_AUTH_TOKEN` | `DATABASE_URL` 留空 |
| 資料存在哪 | Turso 資料庫（換機器、換瀏覽器都在） | 只存在瀏覽器 IndexedDB，伺服器**不保存任何使用者資料** |
| `KITE_PASSWORD` | **必填**（沒設就拒絕啟動） | 可選 |
| 檔案 / shell / python 工具 | 可用（共用工作區 `DATA_DIR/agent_workspace`） | 有密碼才可用，每個瀏覽器一個獨立暫存工作區（24 小時未使用自動清除）；沒密碼時自動停用 |
| 備份 | 資料庫本身 | 「⚙️ 設定 → 資料」匯出 / 匯入 JSON（含 API 金鑰，請妥善保管） |

瀏覽器模式下，每次對話前端會把需要的資料（供應商 base_url / api_key / 模型、agent 設定、對話歷史、Skills、MCP 設定、記憶、待辦）一起送到 `/api/chat`，伺服器只在記憶體中使用，不寫入任何資料庫，也不記錄金鑰。agent 產生的新訊息、待辦、記憶變更會以 SSE 事件送回瀏覽器保存。

> Pxxl 免費方案的容器檔案系統是暫時的：設定一律存在 Turso（伺服器模式）或瀏覽器（瀏覽器模式），不依賴磁碟。只有 agent 工作區的檔案是暫存的，重新部署會消失。

## 🔒 安全須知

- **設定了資料庫就一定要設密碼**：`DATABASE_URL` 有值但沒有 `KITE_PASSWORD` 會拒絕啟動。密碼任何非空字串都可以，沒有長度或複雜度限制。
- **開放公網又要用 shell / python 工具，就務必設定 `KITE_PASSWORD`。** `run_shell` / `run_python` 等於讓 agent 在容器裡執行任意程式。不想開放可設 `KITE_DISABLE_SHELL=1`。
- 工具一律**自動執行、不跳確認視窗**（使用者不必在任務中點權限）。要限制就用：每個 agent 的「可用工具」勾選、`KITE_DISABLE_SHELL`、`KITE_DISABLE_TOOLS`。
- 子行程的環境變數會移除看起來像密鑰的變數（`*TOKEN*`、`*PASSWORD*`、`DATABASE_URL`…），但同一容器內仍無法做到真正隔離，請把 shell 視為「完全信任」的功能。
- API 回應**永遠不回傳完整的供應商金鑰**（只顯示 `sk-…abcd`），MCP 標頭值同樣遮罩。編輯供應商時金鑰欄留空＝保留原金鑰；要清除請勾「清除已儲存的金鑰」。
- SSRF 防護：`web_fetch` / `http_request` 一律禁止私有、迴路、link-local、雲端中繼資料位址（每次重新導向都檢查）。瀏覽器模式且未設密碼時，LLM 供應商與 MCP 網址也禁止私有網段（`KITE_ALLOW_PRIVATE_URLS=1` 可放行，中繼資料位址仍封鎖）。

## 功能

**預設代理**：助手（內建）、💻 程式開發、🔎 研究分析、✍️ 寫作編輯、📊 資料分析、🌐 翻譯、🗂️ 規劃助理。各有專屬提示詞與工具組合，可自由修改或刪除；刪除後不會再自動加回。

| 功能 | 說明 |
|---|---|
| 💬 串流對話 | OpenAI 相容 API（OpenAI / DeepSeek / Moonshot / SiliconFlow / Ollama / vLLM…），`stream=true` 逐 token 經 SSE 送到瀏覽器；長時間工具執行期間每 15 秒送 keepalive，回應帶 `X-Accel-Buffering: no`、`Cache-Control: no-cache` 避免代理緩衝 |
| ⏱ 不設逾時 | LLM 對話請求 `timeout=None`、agent 迴圈沒有總時間上限、`run_shell` / `run_python` / MCP 呼叫預設不設逾時；用 **■ 停止按鈕**中斷（會真的殺掉子行程、關閉連線） |
| 🔁 Agent 迴圈 | 預設最多 30 輪（可調到 500）、同一輪多個工具呼叫**平行執行**、LLM 錯誤自動重試（網路錯誤 / 429 / 5xx，指數退避）、對話過長自動摘要較早的內容 |
| 🔧 內建工具 | 見下表 |
| 🧩 Skills | `SKILL.md` 格式（front matter `name` / `description` + 本文），系統提示只放名稱與描述，agent 用 `load_skill` 取全文；可上傳 `.md` 或 `.zip`（含 SKILL.md 的資料夾，附帶文字檔一起收錄）；啟動時自動匯入 `data/skills/` 與 `skills/` 資料夾 |
| 🔗 遠端 MCP | Streamable HTTP 與 SSE 兩種傳輸（自動偵測），可設自訂標頭（如 `Authorization`），工具以 `mcp__<伺服器>__<工具>` 提供；**不支援 stdio**；有「測試連線」 |
| 📝 待辦清單 | agent 用 `todo_write` 維護計畫，即時顯示在右側面板，並注入系統提示 |
| 🧠 長期記憶 | `memory_save` / `memory_search` / `memory_delete`，相關記憶自動注入系統提示，可在設定面板管理 |
| 🤖 子代理 | `spawn_subagent` 把子任務交給另一個 agent（獨立工具迴圈），預設最多 2 層 |
| 📁 檔案 | 從 UI 上傳（📎、拖放、貼上）到工作區，右側面板列出並提供下載連結 |
| 🤖 多 Agent | 各自的 system prompt、temperature、max tokens、最大輪數、**可用工具勾選**（含 MCP 伺服器） |

### 內建工具

| 工具 | 說明 |
|---|---|
| `search_web` | DuckDuckGo 搜尋（免金鑰） |
| `web_fetch` | 抓網頁並轉純文字（HTML→text），SSRF 防護 |
| `http_request` | 任意 HTTP 請求（呼叫公開 API），SSRF 防護 |
| `calculator` | 安全 AST 計算器 |
| `list_files` / `read_file` / `write_file` | 工作區檔案（防 `..` 與符號連結越界），`write_file` 回傳下載連結 |
| `edit_file` | 精確字串取代（必須唯一，或 `replace_all`） |
| `delete_file` / `move_file` | 刪除 / 移動、重新命名 |
| `glob_files` / `grep_files` | 萬用字元找檔、正規表示式搜尋內容 |
| `run_shell` / `run_python` | 在工作區執行（cwd = 工作區），輸出頭尾截斷，預設不設逾時（可選 `timeout` 參數），停止按鈕會殺掉整個行程群組 |
| `todo_write` | 待辦清單 |
| `memory_save` / `memory_search` / `memory_delete` | 長期記憶 |
| `load_skill` | 載入 skill 全文或附帶檔案 |
| `spawn_subagent` | 子代理 |
| `mcp__*` | 遠端 MCP 伺服器的工具（動態） |

## 快速開始（本機）

```bash
pip install -r requirements.txt
python web.py                          # http://localhost:8000（瀏覽器模式）
```

打開網頁 → 左下角 **⚙️** → 「模型供應商」：

1. **＋ 新增供應商** → 名稱、API 位址（如 `https://api.openai.com/v1`）、API Key
2. **🧪 測試連線**
3. **📥 拉取模型** → 篩選 → 點一個模型 **設為預設**

要在瀏覽器模式使用檔案 / shell / python 工具，啟動時加上密碼：

```bash
KITE_PASSWORD=隨便一個密碼 python web.py
```

連本機 Ollama（`http://localhost:11434/v1`）時：有設密碼就能直接用；沒設密碼請加 `KITE_ALLOW_PRIVATE_URLS=1`。

跑測試（不需金鑰、不連任何外部服務；LLM 與 MCP 使用本機假伺服器）：

```bash
python test_smoke.py
```

## 部署（Pxxl / 翼龍面板 / Docker）

- **Pxxl（Python buildpack）**：啟動指令 `python web.py`，埠號用 `PORT` 環境變數。建議用伺服器模式：
  ```
  DATABASE_URL=https://<db>.turso.io
  TURSO_AUTH_TOKEN=<token>
  KITE_PASSWORD=<密碼>
  ```
  或只設 `KITE_PASSWORD`（瀏覽器模式，伺服器不存資料）。
- **Docker**：`docker compose up -d --build`，只映射一個埠（如 `8000:8000`），可掛 `./data:/data`。
- **健康檢查**：`GET /api/health`（不需密碼，回 200 JSON）。

## 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `PORT` / `HOST` | `8000` / `0.0.0.0` | 監聽埠與位址 |
| `DATABASE_URL` / `TURSO_AUTH_TOKEN` | 空 | 設定＝伺服器模式（Turso HTTP API，不需 libsql） |
| `KITE_PASSWORD` | 空 | 登入密碼（伺服器模式必填；只有密碼、無使用者名稱，登入後 Cookie 保持 30 天） |
| `KITE_DISABLE_SHELL` | 空 | `1` = 停用 `run_shell`、`run_python` |
| `KITE_DISABLE_TOOLS` | 空 | 逗號分隔的工具名稱（可用萬用字元）全部停用 |
| `KITE_ALLOW_PRIVATE_URLS` | 空 | `1` = 開放式瀏覽器模式也允許 LLM / MCP 連私有網段 |
| `KITE_CONTEXT_CHARS` | `120000` | 上下文字元預算，超過就摘要 |
| `KITE_LLM_RETRIES` / `KITE_LLM_RETRY_DELAY` | `3` / `1` | LLM 重試次數 / 起始等待秒數 |
| `KITE_SUBAGENT_DEPTH` | `2` | 子代理最大層數 |
| `KITE_TOOL_WORKERS` | `8` | 平行工具數量上限 |
| `KITE_TOOL_OUTPUT_CHARS` | `20000` | 工具結果字數上限 |
| `KITE_UPLOAD_MAX_MB` | `50` | 上傳大小上限 |
| `KITE_WORKSPACE_TTL_HOURS` | `24` | 瀏覽器模式暫存工作區保留時數 |
| `DATA_DIR` | `./data` | 伺服器模式工作區、`data/skills` 資料夾 |
| `CORS_ORIGIN` | 空 | 跨來源 CORS（通常不需要） |

## API 摘要

| Method | Path | 模式 | 說明 |
|---|---|---|---|
| GET | `/api/health` | 兩者 | 健康檢查（不需密碼）：模式、是否有密碼、LLM 狀態 |
| GET | `/api/mode` | 兩者 | 模式、停用的工具、預設 agent 範本 |
| GET | `/api/tools` | 兩者 | 內建工具清單與可用狀態 |
| POST | `/api/chat` | 兩者 | 發訊息 → **SSE 串流**（見下） |
| POST | `/api/runs/{run_id}/cancel` | 兩者 | 停止執行（中斷 LLM、殺掉子行程、中斷 MCP） |
| POST | `/api/llm/models`、`/api/llm/test` | 兩者 | 用請求帶來的 base_url / api_key 拉取模型、測試連線 |
| GET/POST | `/api/agents`、PATCH/DELETE `/api/agents/{id}` | 伺服器 | Agents（含 `enabled_tools`，`null`＝全部） |
| GET/POST | `/api/sessions`、DELETE `/api/sessions/{id}` | 伺服器 | 對話 |
| GET | `/api/sessions/{id}/history`、`/state`、`/messages` | 伺服器 | OpenAI 格式歷史、待辦與摘要、舊版顯示格式 |
| GET/POST | `/api/providers`、PATCH/DELETE `/api/providers/{id}` | 伺服器 | 供應商（金鑰一律遮罩；PATCH 金鑰留空＝保留，`clear_api_key`＝清除） |
| POST | `/api/providers/{id}/models`、`/test` | 伺服器 | 拉取模型、測試連線 |
| GET/PUT | `/api/default` | 伺服器 | 預設供應商 + 模型 |
| GET | `/api/skills` | 兩者 | 我的 skills（伺服器模式）＋資料夾內建 skills |
| POST | `/api/skills`、`/api/skills/upload`、`/api/skills/parse` | 兩者 | 新增 / 上傳 .md、.zip / 只解析（瀏覽器模式只解析回傳，不保存） |
| GET/PATCH/DELETE | `/api/skills/{name}` | 伺服器 | 讀取、編輯（可改名）、啟用 / 停用、刪除 |
| GET | `/api/skills/builtin/{name}` | 兩者 | 讀取資料夾內建 skill |
| GET/POST | `/api/mcp`、PATCH/DELETE `/api/mcp/{id}` | 伺服器 | 遠端 MCP 伺服器（標頭遮罩；PATCH 標頭留空＝保留） |
| POST | `/api/mcp/test`、`/api/mcp/{id}/test` | 兩者 / 伺服器 | 測試連線並列出工具 |
| GET/POST | `/api/memories`、DELETE `/api/memories/{id}` | 伺服器 | 長期記憶（`?q=` 搜尋） |
| GET | `/api/files` | 需工作區 | 列出工作區檔案（瀏覽器模式加 `?client_id=`） |
| POST | `/api/files/upload` | 需工作區 | 上傳（multipart：`files`、`dir`、`client_id`） |
| GET/DELETE | `/api/files/{path}` | 需工作區 | 下載 / 刪除 |

`/api/chat` 請求：
- 伺服器模式：`{"agent_id": "...", "session_id": "可選", "message": "..."}`
- 瀏覽器模式：`{"message", "session_id", "client_id", "agent", "agents", "provider": {"base_url", "api_key"}, "model", "history", "history_offset", "summary", "todos", "memories", "skills", "builtin_skills_off", "mcp_servers"}`

SSE 事件：`run_started` → `message`（要保存的訊息）／`delta`（逐 token）／`tool_call`／`tool_result`／`subagent_event`／`todos`／`memory_saved`／`memory_deleted`／`context_summary`／`retry`／`notice` →（可能多輪）→ `done`／`error`／`cancelled` → `stream_end`。閒置時送 `: keepalive` 註解。

## 檔案結構

```
web.py            FastAPI 主程式（單埠：UI + API + 健康檢查、兩種儲存模式、SSE）
agent.py          agent 核心：迴圈、平行工具、重試、停止、上下文摘要、子代理、儲存介面
llm.py            OpenAI 相容客戶端（串流 + tool calls 跨 chunk 合併，不設逾時，可取消）
tools.py          內建工具、工具政策（停用清單、agent 白名單）
mcp_client.py     遠端 MCP 用戶端（Streamable HTTP / SSE，純 Python 實作 JSON-RPC）
skills.py         SKILL.md / .zip 解析、資料夾匯入
netguard.py       SSRF 防護
runctl.py         停止（取消權杖）與執行中任務登記
db.py             Turso（HTTP API）資料層 + schema（舊資料庫自動補欄位）
static/index.html 前端（單一檔案、無框架；瀏覽器模式用 IndexedDB）
skills/           隨專案附帶的範例 skill（啟動時自動載入）
test_smoke.py     冒煙測試（不需金鑰、不連外）
fake_llm.py       假的 OpenAI 相容伺服器（測試用，可模擬工具呼叫）
mock_mcp.py       假的遠端 MCP 伺服器（測試用）
Dockerfile / docker-compose.yml / .env.example / requirements.txt
```

## 授權

MIT License — 詳見 [LICENSE](LICENSE)。
