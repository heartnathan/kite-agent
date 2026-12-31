[English](README.md) | 正體中文

# Kite Agent 🪁

> 原名「翼鸢 Agent」。英文名 **Kite**（鸢），GitHub 倉庫：`heartnathan/kite-agent`。

一個完整的 AI agent web app：**單埠**部署（Pxxl、翼龍面板、Docker 皆可），純 Python 依賴，不需要 Node。

同一個埠口同時提供：

- **網頁 UI**（`/`）— 串流對話、工具卡片、待辦清單、工作區檔案、Skills / MCP / 記憶管理
- **REST API**（`/api/*`）— chat（SSE 串流）、agents、sessions、skills、MCP、記憶、檔案
- **健康檢查**（`/api/health`）— 不需密碼，給容器探測用

**語言**：網頁 UI 支援 English 與正體中文，依瀏覽器語言自動選擇，也可以在介面中切換。內建工具（名稱、說明、回傳訊息）與內建 skills 一律使用英文。

## 兩種儲存模式

| | 伺服器模式 | 瀏覽器模式 |
|---|---|---|
| 啟用方式 | 設定 `DATABASE_URL`（Turso）+ `TURSO_AUTH_TOKEN`，或 `KITE_LOCAL_DB=1`（本機 SQLite，v2.5） | `DATABASE_URL` 留空 |
| 資料存在哪 | Turso 資料庫（換機器、換瀏覽器都在） | 只存在瀏覽器 IndexedDB，伺服器**不保存任何使用者資料** |
| `KITE_PASSWORD` | **必填**（沒設就拒絕啟動） | 可選 |
| 檔案 / shell / python 工具 | 可用（共用工作區存在資料庫；`run_shell` / `run_python` 在暫存副本執行，每次呼叫後同步回資料庫） | 有密碼才可用，每個瀏覽器一個獨立暫存工作區（24 小時未使用自動清除）；沒密碼時自動停用 |
| 備份 | 資料庫本身 | 「⚙️ 設定 → 資料」匯出 / 匯入 JSON（含 API 金鑰，請妥善保管） |

瀏覽器模式下，每次對話前端會把需要的資料（供應商 base_url / api_key / 模型、agent 設定、對話歷史、Skills、MCP 設定、記憶、待辦）一起送到 `/api/chat`，伺服器只在記憶體中使用，不寫入任何資料庫，也不記錄金鑰。agent 產生的新訊息、待辦、記憶變更會以 SSE 事件送回瀏覽器保存。

> Pxxl 免費方案的容器檔案系統是暫時的：設定一律存在 Turso（伺服器模式）或瀏覽器（瀏覽器模式），不依賴磁碟。只有 agent 工作區的檔案是暫存的，重新部署會消失。

## 🔒 安全須知

- **設定了資料庫就一定要設密碼**：`DATABASE_URL` 有值但沒有 `KITE_PASSWORD` 會拒絕啟動。密碼任何非空字串都可以，沒有長度或複雜度限制。
- **開放公網又要用 shell / python 工具，就務必設定 `KITE_PASSWORD`。** `run_shell` / `run_python` 等於讓 agent 在容器裡執行任意程式。不想開放可設 `KITE_DISABLE_SHELL=1`。
- 每個對話可選**權限模式**（👁 只讀 / 🧠 智能 / ⚡ root，見下方「權限模式」）。預設「智能」：一般操作自動執行，只有高風險操作會在對話中跳出核准卡片。另外還可用：每個 agent 的「可用工具」勾選、`KITE_DISABLE_SHELL`、`KITE_DISABLE_TOOLS`（伺服器停用的工具在任何權限模式都無法使用）。
- 智能模式的高風險判斷是**盡力而為的啟發式規則**，不是沙箱；不信任的任務請用「只讀」，`run_shell` 仍應視為「完全信任」的功能。
- 子行程的環境變數會移除看起來像密鑰的變數（`*TOKEN*`、`*PASSWORD*`、`DATABASE_URL`…），但同一容器內仍無法做到真正隔離，請把 shell 視為「完全信任」的功能。
- API 回應**永遠不回傳完整的供應商金鑰**（只顯示 `sk-…abcd`），MCP 標頭值同樣遮罩。編輯供應商時金鑰欄留空＝保留原金鑰；要清除請勾「清除已儲存的金鑰」。
- SSRF 防護：`web_fetch` / `http_request` 一律禁止私有、迴路、link-local、雲端中繼資料位址（每次重新導向都檢查）。瀏覽器模式且未設密碼時，LLM 供應商與 MCP 網址也禁止私有網段（`KITE_ALLOW_PRIVATE_URLS=1` 可放行，中繼資料位址仍封鎖）。MCP 連線另在連線層檢查「實際要連的 IP」並固定連到該 IP（防 DNS rebinding，見「遠端 MCP 設定 → 連線安全」）。自 v2.9.1 起，協作主控臺的對外呼叫（其他 Kite 實例、A2A agent、OpenAI 相容成員、Webhook／點名通知）也以同樣方式固定 IP，並沿用相同的私有網段放行規則，管理者設定的本機／區網連線照常可用。

## 權限模式

在輸入框旁的下拉選單為**每個對話 / 任務**選擇權限模式，對話會記住自己的模式（伺服器模式存在 `sessions.permission_mode` 欄位；瀏覽器模式存在 IndexedDB 的對話資料）。新對話預設使用 agent 的「預設權限模式」（agent 編輯器可設定，`default_permission_mode`，預設代理皆為智能），沒設定就是 🧠 智能。目前模式會以徽章顯示在對話標題旁。

| 模式 | 提供給模型的工具 | 執行時 |
|---|---|---|
| 👁 只讀 `readonly` | 只有 `search_web`、`web_fetch`、`calculator`、`list_files`、`read_file`、`file_info`、`read_document`、`glob_files`、`grep_files`、`load_skill`、`memory_search`、`todo_write`（只更新 UI 計畫）、`spawn_subagent`（子代理同樣只讀）、`http_request`（只允許 GET / HEAD）；MCP 只提供 annotations 標示 `readOnlyHint: true` 的工具 | 執行時再檢查一次：就算模型硬叫被隱藏的工具，也會收到清楚的拒絕訊息。**MCP 工具每次呼叫都要你核准**（v2.4.4）：MCP 規格明定 annotations 只是伺服器提供的提示、不是安全保證，惡意或有 bug 的伺服器可以把會修改資料的工具標成唯讀；只有在該伺服器設定開啟「信任唯讀標註」時，`readOnlyHint: true` 的工具才直接執行 |
| 🧠 智能 `smart`（預設） | 全部 | 一般操作**自動執行、不詢問**；高風險操作暫停，在對話中跳出核准卡片（允許 / 拒絕，可勾「本對話都允許此類操作」） |
| ⚡ root `root` | 全部 | 不檢查、不詢問（仍受伺服器停用工具與 SSRF 防護限制） |
| 📋 規劃 `plan` | 同只讀，另加 `exit_plan_mode` | 只能探索與研究；agent 用 `exit_plan_mode` 提出計畫後本輪結束，顯示「核准並執行」／「繼續規劃」卡片 |

**智能模式視為高風險、需要核准的操作**（其餘如工作區內讀寫檔、`run_python`、`ls` / `cat` / `pip install` / `python` / `git status` 等一律自動執行）：

- `run_shell`：`rm` 刪除工作區以外的路徑或用萬用字元遞迴刪除（如 `rm -rf /tmp/x/*`）、`sudo` / `su` / `doas`、`mkfs` / `dd if=` / `fdisk`、`shutdown` / `reboot` / `systemctl stop`、`kill -9` / `pkill` / `killall`、`chmod` / `chown -R` 套用到 `/` 或工作區外、fork bomb、`curl` / `wget` 直接接 `sh` / `bash`、`pip uninstall` / `apt remove` 等移除套件、寫入 `/etc` 等系統目錄、`git push --force`…（`echo sudo` 這類只是參數的不算）
- `run_python`：`shutil.rmtree`、以 `os.remove` 等刪除工作區外的絕對路徑、用 `subprocess` / `os.system` 執行上述危險指令、寫入系統檔案（盡力而為的靜態分析）
- `delete_file`：刪除資料夾、`recursive=true` 或多個檔案
- `http_request`：`POST` / `PUT` / `PATCH` / `DELETE`
- `memory_delete`
- MCP 工具：`destructiveHint: true`；沒有 annotations 時，**工具名稱**（不含 `mcp__<伺服器>__` 前綴，伺服器叫 `del` 不會誤判）含 delete / remove / drop 等字樣者

被拒絕時，工具結果會告訴模型「使用者拒絕了這個操作」，模型會改用其他做法或詢問你。等待核准**不設逾時**，SSE keepalive 照常送出；按 ■ 停止視為拒絕。v2.2 起關閉頁面 / 連線中斷**不會**立刻拒絕（任務可續傳，重新打開對話會接回核准卡片）；但若卡在等待核准、且超過 `KITE_ORPHAN_APPROVAL_SEC`（預設 600 秒）都沒有任何用戶端連著，就視為拒絕並停止。「本對話都允許此類操作」以類別記住（例如 `shell:rm`、`shell:sudo`、`http:POST`、`mcp:<工具>`、只讀模式的 `mcp-ro:<工具>`），只對該對話有效：伺服器模式存在 `sessions.permission_allow`，瀏覽器模式存在 IndexedDB 並在下次 `/api/chat` 以 `approved_categories` 帶上。子代理一律**繼承**父代理的權限模式（不能提權），它的核准卡片也會出現在主對話中。

## 模型選單（每個對話）

輸入框旁、權限模式左邊有**模型選單**：列出所有已設定供應商的模型（用各供應商的 `/models` 拉取，快取 6 小時存在 IndexedDB；選單最後一項「⟳ 重新拉取模型列表」可強制更新；拉取失敗時仍會列出預設模型與目前選的模型）。

- 「預設：…」＝跟隨設定裡的全域預設模型；選了其他模型就只影響**這個對話**，對話會記住自己的選擇。
- 伺服器模式：記在 `sessions.model` / `sessions.model_provider_id`（舊資料庫啟動時自動補欄位，舊對話＝跟隨預設）；瀏覽器模式：記在 IndexedDB 的對話資料。
- 送出時以 `model`（伺服器模式另帶 `provider_id`）放進 `/api/chat`，覆寫 agent / 全域預設；**子代理沿用同一個模型**。實際使用的模型會出現在 `run_started.model`。

## 嵌入、重排序、網路搜尋與自動記憶（伺服器模式）

全部在 **⚙️ 設定 → 🔌 模型供應商**，需要伺服器模式（資料庫）。金鑰只來自你自己的供應商／搜尋設定（自備金鑰），程式裡沒有內建任何金鑰。

**模型類型。** 一個供應商就是一筆設定，它的對話、嵌入、重排序模型列在一起。每個模型都有類型（`chat` 對話／`embedding` 嵌入／`rerank` 重排序），並標出類型是怎麼來的：

| 標記 | 來源 | 意思 |
|---|---|---|
| ✓ 自動偵測 | `metadata` | 供應商的 `/models` 回應裡就寫了。只採用對照過官方文件的欄位：Cohere 的 `endpoints`（`chat`／`embed`／`rerank`）、OpenRouter 的 `architecture.output_modalities` 與 `endpoints`（`/api/v1/embeddings`、`/api/v1/rerank`）、Jina 的 `output_modalities: ["embeddings"]`、Mistral 的 `capabilities.embedding`／`capabilities.completion_chat` |
| ✓ 測試確認 | `probe` | 按 🔍 做一次很小的測試呼叫：依序試 `/embeddings`、`/rerank`、`/chat/completions`，第一個有回應的決定類型 |
| ~ 依名稱猜測 | `name` | 模型 id 含 `rerank` → 重排序，含 `embed` → 嵌入（OpenAI 的 `/models` 沒有類型欄位，所以 OpenAI 的模型都是用猜的） |
| ~ 未知，假設為對話 | `default` | 什麼線索都沒有 |
| ✎ 你設定的 | `user` | 在清單裡改過，或手動新增的；重新拉取模型不會覆蓋，🔍 也只會回報結果、不會改掉 |

`/models` 清單裡沒有的模型，可以用「＋ 新增模型」手動加上並指定類型。聊天框的模型選單只列對話模型。

**呼叫方式。** 嵌入用 OpenAI 相容的 `POST {base_url}/embeddings`，送 `{model, input: [...]}`，讀 `data[i].embedding`（依 `index` 排序）。重排序用 `POST {base_url}/rerank`，送 `{model, query, documents}`，讀 `results[]`（Cohere v2、Jina）或 `data[]`（Voyage），每筆是 `{index, relevance_score}`；不送 `top_n`／`top_k`，因為各家參數名稱不同（省略時都會回傳全部文件）。Cohere 的重排序要把供應商位址設成 `https://api.cohere.com/v2`；Jina 是 `https://api.jina.ai/v1`（Jina 的 `/models` 把 id 列成 `jina-ai/<模型>`，但它的嵌入／重排序請求用的是不帶前綴的名稱，所以 `api.jina.ai` 會自動去掉前綴）。

**記憶檢索。** 選一個**預設嵌入模型**（可再選**預設重排序模型**）之後：
- 每則記憶在儲存時就算好向量；舊記憶（或用別的模型算過的記憶）會在下次搜尋記憶時補算（每次最多 `KITE_EMBED_LAZY_MAX` 則）；
- 向量存在 `memory_vectors` 資料表（記憶 id、模型、維度、float32 BLOB）；餘弦相似度在 Python 裡計算，所以本機 SQLite 和 Turso／sqld 行為一樣，不依賴 libSQL 的向量函式；記憶是載入後在記憶體裡比對，伺服器最多保留 2000 則記憶，這個量沒問題；
- 分數 = `0.7 × 餘弦相似度 + 0.3 × 關鍵字分數`；有重排序模型時，前 20 名再交給重排序模型排序；
- `memory_search` 工具、系統提示裡的記憶區塊、長期記憶分頁的搜尋框都用這套；
- 沒設嵌入模型，或嵌入出任何錯（HTTP 錯誤、逾時、網址被擋、回應格式不對）→ 安靜地改用原本的關鍵字搜尋（同一種錯誤每個行程只記一次 log）。重排序出錯則保留混合排序的結果。

瀏覽器模式只有關鍵字搜尋（沒有資料庫可以存向量），網路搜尋也固定用 DuckDuckGo。

**網路搜尋。** `search_web` 使用「設定 → 🔎 網路搜尋」選的服務：**DuckDuckGo**（預設，免金鑰）、**Tavily**（`POST https://api.tavily.com/search`，`Authorization: Bearer`）、**Jina**（`POST https://s.jina.ai/`，`Authorization: Bearer`、`Accept: application/json`，加上 `X-Respond-With: no-content` 只取摘要）或 **SearXNG**（`GET {base}/search?q=…&format=json`；該站必須開啟 json 格式；選填的金鑰會放在 `Authorization`）。不論哪一家，工具輸出格式都一樣：標題、網址、摘要。金鑰和供應商金鑰一樣存在資料庫，API 只會回傳遮罩後的樣子。請求套用和 `web_fetch` 相同的 SSRF 規則：不能連私有／迴路／雲端中繼資料位址（檢查的是實際連線的 IP）、不跟隨轉址；設定 `KITE_ALLOW_PRIVATE_URLS=1` 可以連自己內網的 SearXNG（中繼資料位址仍然封鎖）。`KITE_TAVILY_ENDPOINT`／`KITE_JINA_SEARCH_ENDPOINT` 可以改用其他端點（例如 `https://eu.s.jina.ai/`）。

**自動記憶**（開關，**預設開啟**）。每次回覆完成後（不是被停止、不是出錯、也不是計畫模式的計畫），伺服器會**多做一次模型呼叫**——用設定裡的**記憶模型**，沒設就用這個對話的模型——讀你最後一則訊息和回覆，以 JSON 回傳關於你的長期事實（最多 3 則；不收任務細節和機密資料）。已經記過的會略過（有嵌入模型時看向量相似度是否 ≥ `KITE_MEMORY_DEDUP_SIM`，否則看文字是否相同或字詞重疊達 80%）。新的會像 `memory_save` 一樣存起來（標籤 `auto`），並在對話裡顯示「🧠 自動記住」。工具清單裡沒有記憶工具的 agent 不會做。任何失敗都只記 log，絕不影響對話。

*為什麼在串流結束前做：* 在函式主機（Enzonic 等）上，回應一結束實例就可能被凍結，`stream_end` 之後才開始的工作可能永遠做不完。所以擷取放在這次執行裡面：回覆已經串流完、`done` 事件已送出之後，`stream_end` 之前，並且有 `KITE_AUTO_MEMORY_TIMEOUT` 秒的硬性上限（預設 20）。回覆本身不會被拖慢；代價是這次執行（和那個 POST）會為了這一次呼叫多開著一下，最多到上限。這段期間按 ■ 停止會直接略過。

## 串流與斷線續傳（v2.2）

部署在反向代理 / PaaS 後面時，SSE 連線可能被代理逾時、緩衝、切斷或改寫。v2.2 起**執行與連線脫鉤**：

- `POST /api/chat` 開始一次執行（run），事件寫進伺服器記憶體中的事件紀錄，依序編號，SSE 以 `id: <seq>` 送出。連線只是「訂閱者」。
- 連線在 `stream_end` 之前中斷 → 前端自動用 `GET /api/runs/{run_id}/events?after=<最後 seq>`（或 `Last-Event-ID` 標頭）接續，**每個事件恰好處理一次**；連續兩次 SSE 重連都收不到事件（代理整段緩衝）→ 自動改用 JSON 長輪詢（`?format=json&wait=25`）。
- 前端在送出前就產生 `run_id`（`run_` + 16 個十六進位字元），連 `run_started` 都沒收到也能續傳。
- **只有明確按 ■ 停止才會停止執行**；關閉分頁不會。重新打開對話會自動接回執行中的任務（伺服器模式由 `/api/sessions/{id}/history` 的 `active_run` 告知；瀏覽器模式在 IndexedDB 記住續傳點）。同一對話有任務在跑時再送訊息會回 `409`。
- 最終回覆照常保存：伺服器模式寫進資料庫；瀏覽器模式依 `message` 事件寫進 IndexedDB。續傳過的對話結束後會依已保存的內容重畫，保證完整。
- 想要舊行為（最後一個連線中斷就停止）：`KITE_CANCEL_ON_DISCONNECT=1`。
- 其他修正：前端 SSE 解析器依規範逐塊緩衝（`\r\n` / `\n` / `\r` 行尾、空白行才是事件邊界、跨 chunk 的半行與多位元組字元）；不再送 `Connection: keep-alive`（HTTP/2 禁止逐跳標頭）；`Cache-Control: no-cache, no-store, no-transform`；密碼驗證改為純 ASGI 中介層（不經 `BaseHTTPMiddleware`，串流不經記憶體佇列）；`/api/chat` 改在執行緒池處理，資料庫呼叫不會卡住其他串流。

限制：事件紀錄只在**單一行程**的記憶體中（執行結束後保留 15 分鐘），多個 worker / 多個實例時續傳請求必須回到同一個行程（請用單一 worker，或在代理設定黏著連線）；伺服器重新啟動後執行中的任務會消失（伺服器模式重新整理頁面仍可看到已寫入資料庫的內容）。

## 工作區資料夾（v2.4）

工作區根目錄**只放資料夾**，檔案一律放在資料夾裡：

```
工作區/
├── chats/                     ← 每個對話一個資料夾
│   ├── 週報草稿·1a2b3c4d/      ← 每個對話一個資料夾：<對話標題>·<對話 id 後 8 碼>
│   └── 資料整理·9f8e7d6c/
├── projects/                  ← 跨對話共用的專案資料夾
│   └── 網站改版/              ← 跨對話共用的專案資料夾（自己或 agent 建立）
└── uploads/                   ← 還沒有對話時上傳的檔案
```

v2.9 之前這些資料夾叫 `對話`、`專案`（協作群組在 `專案/協作`）。舊工作區第一次使用時會自動遷移：舊資料夾是真實目錄、且新名稱尚不存在時，才改名為 `chats` / `projects` / `projects/collab`（不合併、不覆寫）；改名失敗則改用符號連結，`/專案/x` 這類舊路徑仍可解析。`KITE_LEGACY_DIR_MIGRATION=off` 可關閉改名，只保留路徑別名。

- **對話資料夾**：第一次在對話中使用工作區（送出訊息、上傳）時建立，以對話 id 辨識，所以對話改名後仍沿用原本的資料夾；刪除對話**不會**刪除它的資料夾。
- **agent 的檔案工具預設在目前對話的資料夾**：相對路徑（`報告.md`）以它為準，`run_shell` / `run_python` 的工作目錄也是它（`$KITE_WORKSPACE` 是工作區根目錄）。以 `/` 開頭的路徑代表工作區根目錄（例如 `/projects/網站改版/a.md`），也可以用 `..` 走到其他資料夾；越界與符號連結檢查完全不變，權限模式（只讀 / 智能 / root）照舊。工具回傳的路徑在對話資料夾內是相對路徑，其他位置以 `/` 開頭，都可以原樣再傳回工具。
- **根目錄規則**：在根目錄直接建立、上傳、移入一般檔案會被拒絕（工具回傳清楚的錯誤並建議放到對話資料夾；API 回 `400`）。根目錄可以建立資料夾。`run_shell` / `run_python` 不受此規則檢查（shell 指令本來就能寫到任何工作區位置）。
- **2.4.0 之前留在根目錄的舊檔**不會被自動刪除或搬移：檔案面板把它們放在虛擬群組「根目錄舊檔」，可以單檔「📦 移到資料夾」或「全部移走」；在移走之前仍可預覽、編輯、下載。
- **專案**（v2.9）：專案有名稱、說明、自訂指示（加入專案內每個對話的系統提示）與知識檔。每個專案對應 `projects/<名稱>/`，上傳檔放在 `knowledge/`（PDF 與 Office 檔會轉成文字）。小檔直接放進上下文（每檔 16 KB、合計 48 KB），大檔列出路徑讓 agent 用 `read_file` 讀取。在側欄切換專案、在專案內開新對話，或用 ⋯ →「移到專案」搬移對話。API：`/api/projects`、`/api/projects/{id}/files`。`projects/` 下的一般資料夾仍可當共用資料夾使用。
- **檔案面板**：預設只列出資料夾（收合），點資料夾才載入裡面的檔案；目前對話的資料夾會標示「目前對話」。檔案可預覽 / 編輯、下載、重新命名 / 移動、刪除；資料夾可新增子資料夾、重新命名、刪除，以及按 🗜「下載為 ZIP」整個打包下載（v2.4.3，伺服器模式與瀏覽器模式皆可）。
- **找不到檔案時的提示（v2.4.3）**：所有檔案工具回報「不存在」時，會附上實際解析到的工作區路徑（`resolved_path`）與路徑規則；若工作區根目錄或 `/projects/` 下有同名路徑，會在 `did_you_mean` 建議它（例如在對話中寫 `projects/網站` 其實要的是 `/projects/網站`）。`run_shell` / `run_python` 失敗時會補上 `error`：找不到指令（exit code 127，例如映像檔沒有 `zip`）會明講「不是檔案不存在」並建議改用內建工具。

## Claude 風格的 agent 與介面（v2.7）

Kite 的操作方式現在接近 Claude Code / claude.ai：

- **規劃模式**（模式選單的 `📋 Plan`，或 `/plan`）：agent 只能讀取與研究，最後用 `exit_plan_mode` 提出逐步計畫。計畫卡片有「核准並執行」（切回先前的模式，預設 Smart）與「繼續規劃」。
- **專案指示**：對話資料夾或其上層直到工作區根目錄中的 `AGENTS.md`、`CLAUDE.md`、`KITE.md` 會加入系統提示（近的優先，每檔 20 KB、總計 60 KB）。
- **背景 shell**：`run_shell` 支援 `run_in_background`；用 `shell_output` 讀輸出（可選 regex `filter`），用 `kill_shell` 停止。回覆結束時背景 shell 會一併停止。
- **`read_file`** 以 `cat -n` 格式附行號（行號不屬於檔案內容）。
- **思考過程**：模型串流的推理內容（`reasoning_content`、`reasoning`、thinking 區塊）顯示在可折疊的「思考」區塊，不寫入歷史。
- **聊天介面**：每則訊息可複製、可編輯後重送自己的訊息、可重新產生最後一則回覆、工具呼叫可折疊成一行摘要、程式碼區塊含語言標籤／高亮／複製、淺色／深色／跟隨系統主題、側欄對話搜尋與依日期分組。
- **Artifacts 側欄**（v2.8）：agent 建立或修改的檔案（html、svg、md、csv、json、程式碼、圖片）會在回覆中顯示為標籤，並在可調寬度的右側面板開啟（預覽／原始碼／編輯、複製、下載），可切換本對話的其他產出與先前版本。寬螢幕執行中會自動開啟。
- **對話選單**（v2.8）：重新命名、置頂／取消置頂（置頂對話排最上）、匯出 Markdown 或 JSON（`GET /api/sessions/{id}/export?format=md|json`）、刪除。手機上側欄為抽屜、Artifacts 面板全螢幕。
- **斜線指令**：`/new`、`/clear`、`/compact [重點]`、`/plan`、`/model`、`/help`。
- **快捷鍵**：Enter 送出、Shift+Enter 換行、Esc 停止、Ctrl/Cmd+K 搜尋對話、Ctrl/Cmd+Shift+O 新對話。
- 新端點：`POST /api/sessions/{id}/truncate`（`{"user_index": n}`）、`POST /api/sessions/{id}/compact`（`{"instructions": "..."}`）。

## 功能

**預設代理**：Assistant（內建）、💻 Coder、🔎 Researcher、✍️ Writer、📊 Data Analyst、🌐 Translator、🗂️ Planner。各有專屬提示詞與工具組合，可自由修改或刪除；刪除後不會再自動加回。

**回覆語言與提示詞升級（v2.11）**：內建與預設代理的提示詞不再預設任何語言。agent 依使用者所寫的語言回覆；介面語言（網頁介面以 `ui_lang` 送出）只在語言不明時作為備援，Translator 沒指定目標語言時譯成你的語言。中文回覆沿用使用者所用的字體，台灣使用的書寫系統一律稱「正體中文」。提示詞也納入較新的工具（`read_document`、`download_file`、`multi_edit`、背景 shell、記憶搜尋）。首次啟動時，仍是舊版出廠提示詞、名稱、說明或工具清單的 agent（包括 v2.0 到 v2.5 的中文提示詞）會更新為新版；你自己改過的欄位一律保留。瀏覽器模式在 IndexedDB 中做同樣的更新。

| 功能 | 說明 |
|---|---|
| 💬 串流對話 | OpenAI 相容 API（OpenAI / Mistral / OpenRouter / Groq / Ollama / vLLM…），`stream=true` 逐 token 經 SSE 送到瀏覽器；長時間工具執行期間每 15 秒送 keepalive（`KITE_SSE_KEEPALIVE_SEC`），回應帶 `X-Accel-Buffering: no`、`Cache-Control: no-cache, no-transform` 避免代理緩衝；**連線中斷自動續傳**（見上方「串流與斷線續傳」） |
| ⏱ 不設逾時 | LLM 對話請求 `timeout=None`、agent 迴圈沒有總時間上限、`run_shell` / `run_python` 預設不設逾時；用 **■ 停止按鈕**中斷（會真的殺掉子行程、關閉連線）。MCP 請求例外：每個請求預設最多 60 秒（`KITE_MCP_REQUEST_TIMEOUT_SEC`，設 0 = 不限），避免伺服器只送 keep-alive 時永遠卡住 |
| 🔁 Agent 迴圈 | 預設最多 30 輪（可調到 500）、同一輪多個工具呼叫**平行執行**、LLM 錯誤自動重試（網路錯誤 / 429 / 5xx，指數退避）、對話過長自動摘要較早的內容 |
| 🔧 內建工具 | 見下表；對話中的每個工具呼叫是一張可收合的卡片：圖示、名稱、一行參數摘要（網址 / 路徑 / 指令）、狀態（執行中轉圈 / 完成 / 失敗）與耗時；展開後顯示完整參數與結果（語法上色、長內容截斷可「顯示全部」、複製按鈕、shell 輸出用終端機樣式），產生的檔案可直接在預覽面板開啟；連續的工具呼叫自動分成一組 |
| 🧩 Skills | `SKILL.md` 格式（front matter `name` / `description` + 本文），系統提示只放名稱與描述，agent 用 `load_skill` 取全文；可上傳 `.md` 或 `.zip`（含 SKILL.md 的資料夾，附帶文字檔一起收錄）；啟動時自動匯入 `data/skills/` 與 `skills/` 資料夾 |
| 🔗 遠端 MCP | Streamable HTTP 與 SSE 兩種傳輸（自動偵測）；表單只要填名稱、URL、類型，需要時勾「需要認證」貼 Token，自訂標頭為選填（見「遠端 MCP 設定」）；工具以 `mcp__<伺服器>__<工具>` 提供；**不支援 stdio**；有「測試連線」 |
| 📝 待辦清單 | agent 用 `todo_write` 維護計畫，即時顯示在右側面板，並注入系統提示 |
| 🧠 長期記憶 | `memory_save` / `memory_search` / `memory_delete`，相關記憶自動注入系統提示，可在設定面板管理；伺服器模式可用嵌入模型依語意搜尋（可加重排序），並在每次回覆後**自動記憶**（見「嵌入、重排序、網路搜尋與自動記憶」） |
| 🤖 子代理 | `spawn_subagent` 把子任務交給另一個 agent（獨立工具迴圈），預設最多 2 層 |
| 📁 檔案 | 從 UI 上傳（📎、拖放、貼上）到**目前對話的資料夾**（見「工作區資料夾」）；右側面板、對話中的檔案連結與工具卡片的檔案都能**在頁面內預覽與編輯**（見「線上預覽與編輯」），仍保留下載 |
| 🤖 多 Agent | 各自的 system prompt、temperature、max tokens、最大輪數、**可用工具勾選**（含 MCP 伺服器）、預設權限模式 |
| 🛡 權限模式 | 每個對話選 👁 只讀 / 🧠 智能 / ⚡ root；智能模式只有高風險操作才在對話中跳出核准卡片（見「權限模式」） |

### 內建工具

| 工具 | 說明 |
|---|---|
| `search_web` | 網路搜尋：預設 DuckDuckGo（免金鑰）；伺服器模式可改用 Tavily、Jina 或 SearXNG |
| `web_fetch` | 抓網頁並轉成易讀純文字（去掉導覽列 / 頁尾 / 腳本，附 meta 描述，連結轉成絕對網址；PDF 會擷取文字；長頁面用 `start_char` 分段讀），SSRF 防護 |
| `http_request` | 任意 HTTP 請求（呼叫公開 API），SSRF 防護 |
| `calculator` | 安全 AST 計算器 |
| `list_files` / `read_file` / `write_file` | 工作區檔案（相對路徑以對話資料夾為準，防 `..` 與符號連結越界），`write_file` 回傳下載連結 |
| `edit_file` | 精確字串取代（必須唯一，或 `replace_all`） |
| `multi_edit` | 同一個檔案一次多組取代，任何一組失敗則整個檔案不變（v2.4） |
| `insert_lines` | 在指定行之前插入內容（`line=0` 加在結尾）（v2.4） |
| `delete_file` / `move_file` / `copy_file` | 刪除 / 移動、重新命名 / 複製檔案或資料夾（`copy_file` v2.4，符號連結照連結複製） |
| `make_dir` | 建立資料夾（v2.4） |
| `file_info` | 大小、修改時間、MIME、行數、SHA-256；資料夾的檔案數與總大小（v2.4，只讀模式可用） |
| `read_document` | 擷取 `.docx` / `.xlsx` / `.pptx` / `.odt` / `.ods` / `.odp` 的純文字（只用 Python 標準函式庫）；`.pdf` 用 `pypdf`（v2.4.1 起列入 requirements；掃描圖檔 PDF 沒有文字、有密碼的 PDF 無法讀取）（v2.4，只讀模式可用） |
| `download_file` | 網址 → 工作區（預設存到對話資料夾），每次重新導向都做 SSRF 檢查，超過 `KITE_DOWNLOAD_MAX_MB` 即中止且不留檔（v2.4） |
| `glob_files` / `grep_files` | 萬用字元找檔、正規表示式搜尋內容 |
| `zip_files` | 把檔案 / 資料夾打包成 `.zip`（純 Python `zipfile`，**不需要系統的 `zip` 指令**）；保留資料夾結構、檔名一律 UTF-8、自動略過輸出檔本身與暫存檔、指向工作區外的符號連結不收；預設輸出到目前對話資料夾，不能輸出到工作區根目錄；總大小上限 `KITE_ZIP_MAX_MB`（v2.4.3） |
| `unzip_file` | 解壓縮 `.zip`（預設解到壓縮檔旁的同名資料夾）；含 `..`、絕對路徑、磁碟代號的項目（zip-slip）整個拒絕，符號連結略過，有大小 / 數量上限，同名檔案需 `overwrite=true`；Windows 中文壓縮檔（Big5 / GBK 檔名）會自動辨識（v2.4.3） |
| `run_shell` / `run_python` | 在工作區執行（cwd = 目前對話資料夾），輸出頭尾截斷，預設不設逾時（可選 `timeout` 參數），停止按鈕會殺掉整個行程群組 |
| `todo_write` | 待辦清單 |
| `memory_save` / `memory_search` / `memory_delete` | 長期記憶（`memory_search`：設了嵌入模型時用向量加關鍵字，否則只用關鍵字） |
| `load_skill` | 載入 skill 全文或附帶檔案 |
| `spawn_subagent` | 子代理 |
| `mcp__*` | 遠端 MCP 伺服器的工具（動態） |

## 📄 線上預覽與編輯

點右側面板的檔名、對話中的 `/api/files/…` 連結，或工具卡片（`write_file` / `edit_file` 等）上的檔案列，會在頁面內開啟檢視器，不再直接下載（按住 Ctrl / ⌘ / Shift 點擊，或按 ⬇，仍是下載）。

| 類型 | 預覽 |
|---|---|
| 程式碼 / 純文字 | 語法上色（Python、JS/TS、JSON、HTML/XML、CSS、Shell、SQL、YAML/TOML、Go/Rust/Java/C 系列…）+ 行號，可切換自動換行；超過 300KB 不上色 |
| Markdown | 渲染（標題、清單、待辦核取、表格、引言、程式碼區塊、圖片），可切換原始碼；工作區內的相對路徑圖片會顯示、相對連結在檢視器中開啟 |
| HTML | 在 **sandbox iframe**（`sandbox="allow-scripts"`，**沒有** `allow-same-origin`）中渲染，可關閉腳本；另有原始碼分頁 |
| SVG | 以 `data:` URL 放進 `<img>`（不會執行腳本）+ 原始碼 |
| 圖片 / PDF / 音訊 / 視訊 | 瀏覽器內建檢視器與播放器 |
| CSV / TSV | 表格（最多 2000 列、200 欄）+ 原始碼 |
| JSON | 格式化（解析失敗會提示）+ 原始碼 |
| 其他二進位 / 非 UTF-8 | 顯示檔案資訊與下載按鈕 |

**編輯**：UTF-8 文字檔（≤ `KITE_EDIT_MAX_MB`）可在「✏️ 編輯」分頁修改，內建輕量編輯器（textarea + 行號，不依賴 CDN，離線可用；Tab / Shift+Tab 縮排），Ctrl/⌘+S 儲存。關閉、切換檔案或離開頁面時若有未儲存修改會先確認。原檔的 CRLF 換行與 UTF-8 BOM 會保留。也可以新增文字檔（面板上的 ＋）、重新命名 / 移動、刪除。

**並行衝突**：儲存時帶上讀取時的 `etag`（內容 SHA-256）。若檔案在你編輯期間被 agent 或其他分頁改過，伺服器回 `409`，檢視器讓你選「重新載入（放棄我的修改）」或「用我的版本覆寫」。agent 在對話中改了你正開著的檔案時，沒有未儲存修改就自動重新載入，有的話會提示。

**安全**：
- 路徑一律經過與工具相同的檢查（擋 `..`、絕對路徑、符號連結越界），並需要登入（Cookie 或 `Authorization: Bearer`）。
- 與上傳相同的開關：伺服器模式用共用工作區；瀏覽器模式有密碼時用該瀏覽器的工作區（需 `client_id`）；**瀏覽器模式沒有密碼時，預覽 / 編輯 API 與上傳一樣回 `403`**（伺服器端檔案功能停用）。
- 下載一律 `Content-Disposition: attachment`；`?inline=1` 只讓點陣圖、PDF、音訊、視訊用原本的 MIME，HTML、SVG、JS 等一律當 `text/plain` 送出；所有檔案回應都帶 `X-Content-Type-Options: nosniff`，除 PDF 外另加 `Content-Security-Policy: sandbox`（就算直接在分頁打開也是不透明來源、無法執行腳本）。
- 權限模式（只讀 / 智能 / root）只限制 agent 的工具；你在檢視器中的手動編輯不受對話權限模式影響。
- 限制：HTML 預覽在獨立的不透明來源中執行，相對路徑的圖片 / CSS / JS 不會載入（外部網址可以）；PDF 為了讓 Chrome 內建檢視器能顯示，沒有加 CSP sandbox。

## 遠端 MCP 設定（v2.4.4）

設定 → 🔗 MCP → ＋ 新增，欄位和其他 agent 一樣：

| 欄位 | 說明 |
|---|---|
| 名稱 | 工具會叫 `mcp__<名稱>__<工具>` |
| URL | 例如 `https://example.com/mcp`；前後空白、零寬字元會自動去掉，結尾斜線照你輸入的保留 |
| 類型 | 自動（預設）/ Streamable HTTP / SSE（舊版） |
| 需要認證 + Token | 勾選後貼上 token，Kite 自動送 `Authorization: Bearer <token>`；貼成 `Bearer xxx` 或整行 `Authorization: Bearer xxx` 也只會送一個 Bearer。編輯時 Token 留空＝保留原本的 token；取消勾選＝移除 |
| 自訂標頭（選填） | 收在進階區，一般不用填。每行一個 `Key: Value`（也接受全形冒號）或 JSON；名稱不分大小寫去重，空值不送，引號 / BOM / 換行會清掉。可用 `User-Agent` 覆寫預設 UA（`Content-Type` / `Accept` 由 Kite 固定，與官方 SDK 相同） |
| 信任唯讀標註 | 預設關閉。關閉時「👁 只讀」模式下這個伺服器的 `readOnlyHint` 工具每次都要你核准；只有信任這個伺服器時才開啟（v2.4.4） |
| 匯入 skills | 預設關閉。把這個伺服器提供的 skills（MCP Skills 擴充）以 `<伺服器>:<skill>` 匯入；見「來自 MCP 伺服器的 Skills」（v2.10） |

連線行為：

- **請求格式**：與官方 MCP TypeScript SDK 相同——HTTP/1.1 `POST`、`Content-Type: application/json`、`Accept: application/json, text/event-stream`、有 `Content-Length`（不用 chunked）；`initialize` 提出協定版本 `2025-11-25`，**不送** `Mcp-Session-Id` / `MCP-Protocol-Version`，之後的請求才送 session 與協商出的版本。User-Agent 送 `Kite-Agent/<版本> (MCP client)`（不用 httpx 預設的 `python-httpx/x`）。
- **協定版本**：接受伺服器回覆 `2025-11-25`、`2025-06-18`、`2025-03-26`、`2024-11-05`；其他版本會中斷連線並顯示清楚的錯誤。
- **轉址**：自行處理。307 / 308 照原方法重送；MCP 的 POST 遇到 301 / 302 / 303 也**重新 POST** 到新位置，不會被偷偷改成 GET；每個轉址目標都過 SSRF 檢查。只有收到合法的 MCP 回應（JSON-RPC 或 SSE）後，之後的請求才改用最終網址；轉址到 200 的 HTML 頁面會回報錯誤、不採用。
- **連線安全**（v2.4.4）：
  - **跨來源轉址預設拒絕**：來源 = scheme + 主機 + 埠（`127.0.0.1` → `localhost` 也算不同來源；唯一例外是同一主機 `http:80` → `https:443` 升級）。Token 與所有自訂標頭只送給原本的來源，舊版 SSE 伺服器指定的訊息端點也必須同來源。設 `KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT=1` 會跟隨跨來源轉址，但對新來源**一律不送** `Authorization` 與任何自訂標頭（例如 `X-Api-Key`）。
  - **不使用環境 proxy**：預設忽略 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（Python httpx 預設會讀這些變數，Node 版 MCP 用戶端預設不讀；部署平台若設了這些變數，Kite 的 MCP 請求會被送進平台的 proxy）。真的需要經過 proxy 時設 `KITE_MCP_USE_ENV_PROXY=1`。
  - **固定 IP（防 DNS rebinding）**：每個連線只解析一次 DNS，先檢查解析到的 IP（雲端中繼資料一律禁止；開放式瀏覽器模式另禁私有網段），再直接連那個 IP；TLS 的 SNI 與 `Host` 標頭仍是原主機名稱，所以憑證驗證與 Google 前端 / CDN 的虛擬主機判斷不受影響。每次轉址到新主機同樣適用。（啟用 `KITE_MCP_USE_ENV_PROXY=1` 時由 proxy 解析主機名稱，無法固定 IP。）
- **時間上限**：每個請求最多 `KITE_MCP_REQUEST_TIMEOUT_SEC` 秒（預設 60；0 = 不限，只能用停止按鈕），SSE 只送 keep-alive 或回應 id 一直對不上時也會逾時；「測試連線」整體最多 30 秒，不會卡住伺服器執行緒。
- **串流**：回覆伺服器在 SSE 中送來的 `ping`；按停止或逾時時送 `notifications/cancelled`；SSE 在收到回應前斷線且有事件 id 時，用 `GET` + `Last-Event-ID` 續傳（最多 5 次）。JSON-RPC id 以字串回傳（`"1"`）也能對上。
- **重試**：只在連不上 / 連線被關閉，或 session 過期（404）時重新連線再試一次；401 / 403、伺服器回 JSON-RPC 錯誤、逾時都不重試。
- **工具清單**：分頁最多 50 頁，超過（或伺服器重複回傳同一個 cursor）時會提示「工具清單已截斷」；工具快取 5 分鐘、最多 64 組設定（LRU）。
- **自動類型**：先 POST（Streamable HTTP）初始化；只有回 400 / 404 / 405 / 406 才改試舊版 SSE（GET）。401 / 403 等不會退回。兩種都失敗時，錯誤訊息同時列出兩次嘗試。
- **錯誤訊息與「診斷」**：顯示失敗的方法、網址（隱藏 query）與狀態碼，HTML 錯誤頁會轉成純文字。測試連線的結果下方有可展開的「診斷」：每一次 HTTP 往返的方法、網址、HTTP 版本、狀態碼、實際連線的位址、是否經過 proxy、偵測到哪些 proxy 環境變數（只顯示名稱）、重點回應標頭（`via`、`server`、`www-authenticate`…）與送出的標頭名稱（值遮罩）。看到 Google 前端的 `403 … Your client does not have permission to get URL /mcp` 時，代表請求在前端就被擋下、沒有到達 MCP 伺服器程式，先看診斷裡「這次實際經過 proxy」與連線位址。
- **相容性**：舊版存在 `headers` 裡的 `Authorization` 照常使用，編輯時會顯示為「需要認證」已勾選、token 遮罩。伺服器模式（資料庫）與瀏覽器模式（IndexedDB）規則相同。

## MCP 授權（OAuth，伺服器模式）

使用 OAuth 的 MCP 伺服器（回 `401`，並帶 `WWW-Authenticate: Bearer resource_metadata=…`），在「設定 → 🔗 MCP」該伺服器下方按 **🔐 連線（OAuth）**。會開一個視窗到服務的登入／同意頁；你同意之後會回到 Kite、自動關閉視窗，伺服器顯示 **OAuth：已連線**。**重新連線**會重跑一次流程（例如服務撤銷了授權之後）；**中斷連線**會刪除存著的權杖。原本的固定 Token／自訂標頭照樣能用；用 OAuth 連線的伺服器會改送 OAuth 權杖，取代固定的 `Authorization`。

依 MCP 授權規格實作（版本 `2026-07-28`，https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization）：

- **探索**：先用 401 回應 `WWW-Authenticate` 裡的 `resource_metadata` 網址，沒有就依序試 well-known 網址（`/.well-known/oauth-protected-resource/<路徑>`，再試根目錄）——RFC 9728；文件裡的 `resource` 必須和當初請求的資源相符。授權伺服器的中繼資料取自 `authorization_servers` 的第一個，依規格的順序試 RFC 8414 與 OpenID Connect 探索；文件的 `issuer` 必須和使用的 issuer 完全相同。
- **PKCE**：只用 S256；中繼資料的 `code_challenge_methods_supported` 沒有 `S256` 時，Kite 會拒絕繼續（規格要求）。
- **用戶端註冊**，依規格的優先順序：你填的用戶端 ID／密鑰 → Client ID Metadata Document（授權伺服器有 `client_id_metadata_document_supported`，而且 Kite 有 https 公開網址時；文件放在 `/api/mcp/oauth/client-metadata.json`）→ 動態用戶端註冊（RFC 7591；規格已標為棄用，為了相容仍支援）→ 都不行就請你填在該服務註冊好的用戶端 ID／密鑰，並顯示要登記的重新導向 URI。用戶端資料綁定授權伺服器的 issuer，不會拿去給別的授權伺服器用。
- **授權請求**：`response_type=code`、`code_challenge`（S256）、`state`、`resource`（MCP 伺服器的標準 URI，RFC 8707；每次權杖請求也都會帶）、`scope` 取自 `WWW-Authenticate` 的 challenge，沒有就用資源中繼資料的 `scopes_supported`（授權伺服器有列 `offline_access` 時會一併請求，才拿得到 refresh token）。
- **回呼**：`/api/mcp/oauth/callback`（不需要登入：瀏覽器是從別的網站跳回來的；靠一次性、10 分鐘內有效的 `state` 保護）。在授權碼送出之前，會先把 `iss` 參數和記錄下來的 issuer 比對（RFC 9207）。
- **重新導向 URI** = 公開網址 + `/api/mcp/oauth/callback`。公開網址優先用 `KITE_PUBLIC_URL`，沒設就用 `X-Forwarded-Proto`／`X-Forwarded-Host`（Enzonic、Pxxl 和多數反向代理都會送），再沒有就用請求本身的網址。必須是 https（或 localhost）。服務顯示 redirect URI 錯誤時，把 `KITE_PUBLIC_URL` 設成你開啟 Kite 用的那個 https 網址。
- **儲存**：用戶端註冊資料、`state`、PKCE verifier 和權杖都存在資料庫（`mcp_oauth`、`mcp_oauth_pending`），所以回呼落在哪個實例都可以（函式主機、多個實例）。權杖絕不會送到瀏覽器；設定畫面只看得到狀態、issuer、scope 和到期時間。
- **更新**：60 秒內就要到期的權杖會在使用前先更新；MCP 伺服器回 `401` 時會更新一次再重試。兩個實例同時更新（refresh token 輪替）時，輸的那一方會改用贏的那一方存下的權杖。更新失敗（被撤銷）時，伺服器會顯示 **OAuth：需要重新連線**，工具呼叫也會告知。
- **安全**：每個探索到的網址（中繼資料、權杖端點、註冊端點）都經過 SSRF 檢查（雲端中繼資料位址一律封鎖；公開的 MCP 伺服器不能把 Kite 導向私有網段），以固定 IP 的連線取得、不跟隨轉址；授權伺服器端點必須是 https（只有私有／迴路位址允許 http，方便本機測試）。改了伺服器網址或刪除伺服器，它的權杖就會刪掉。
- **尚未實作**：`403 insufficient_scope` 的逐步加權授權（請按重新連線）、`private_key_jwt` 用戶端驗證。
- **瀏覽器模式**：不支援（伺服器沒有資料庫可以保存權杖、`state` 和 PKCE verifier，而權杖也不該放在網頁裡）。瀏覽器模式請用固定 Token。

## 來自 MCP 伺服器的 Skills（v2.10）

Kite 的 MCP 用戶端可以匯入外部 MCP 伺服器透過 [MCP Skills 擴充](https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx)（`io.modelcontextprotocol/skills`；Claude Code 2.1.353 已正式推出）提供的 skills。Kite 自己的 `/mcp/hub` 就有提供這個擴充，所以一個 Kite 實例可以使用另一個實例的 skills。

- **逐一伺服器開啟**：設定 → 🔗 MCP → 編輯伺服器 → 勾選 **匯入 skills**（預設關閉，v2.10 之前加入的伺服器也一樣）。`KITE_MCP_SKILLS=off` 會全面關閉這個功能。
- **探索**：Kite 先在伺服器的 capabilities 找這個擴充（`capabilities.extensions["io.modelcontextprotocol/skills"]`），有宣告才呼叫 `skills/list`，並跟著 `nextCursor` 分頁（最多 50 頁，每個伺服器最多 `KITE_MCP_SKILLS_MAX_PER_SERVER` 個 skill）。沒有這個擴充、或回 `-32601 Method not found` 的伺服器會被安靜略過。
- **名稱**：`<伺服器>:<skill>`（與 Claude Code 相同；伺服器名稱中字母、數字、`_`、`-` 以外的字元會變成 `_`）。同一個伺服器上同名的兩個 skill 會以完整路徑顯示（`docs:acme/billing/refunds`）。冒號讓它們和本機 skill 分開，永遠不會蓋掉本機 skill。
- **驗證**：每筆項目都用 Agent Skills 規則以非嚴格模式檢查。名稱不合規、沒有描述、URI 最後一段和名稱不同、檔案清單錯誤或缺少、`"resources": "dynamic"`（沒有可驗證的 digest）、超過 512 個檔案 / 16 MiB、或 `SKILL.md` 大於 `KITE_MCP_SKILL_MAX_BYTES` 的項目會被略過並附上警告（在對話中提示一次，Skills 分頁也看得到）；小問題（例如 `compatibility` 太長）保留為警告。
- **延遲載入**：系統提示只放名稱與描述，並標示來源伺服器。agent 呼叫 `load_skill("<伺服器>:<skill>")` 時，Kite 先呼叫 `skills/get` 取得最新項目，再用 `resources/read` 讀取 `SKILL.md`，核對大小與 sha256 digest，並逐欄比對 frontmatter；任何不符都不會使用該內容。`load_skill(name, file=...)` 以相同方式讀取一個附檔，前提是它列在項目清單中且不超過大小上限。
- **快取**：清單依伺服器快取，時間取伺服器 `ttlMs` 與 `KITE_MCP_SKILLS_TTL_SEC` 中較短者；重新連線、收到 `notifications/skills/list_changed` 或 `notifications/resources/list_changed`、或伺服器設定變更時清除。已驗證的檔案內容只快取在記憶體（以 digest 為鍵，每次使用都重新計算雜湊），刪除伺服器時一併移除。
- **安全**：skill 內容一律視為不可信。進入模型脈絡時會標示來源伺服器；不會寫入磁碟或本機 skills 資料夾（所以它附帶的任何東西都無法從那裡執行）；`allowed-tools` 會被忽略（以 `allowed_tools_ignored` 回報）；讀取資源只會向該 skill 自己的伺服器發出。在「🧠 智能」模式下，對話中使用 MCP 提供的 skill 期間，`run_shell` / `run_python` 需要你核准（類別 `mcp-skill-exec`，可用「本對話都允許」記住）；「⚡ root」維持永不詢問。
- **介面與 API**：Skills 分頁新增唯讀的「來自 MCP 伺服器的 Skills」區塊並顯示伺服器標籤；「測試連線」也會回報伺服器提供幾個 skill。`GET /api/skills`（伺服器模式）會把它們放在 `skills` 中，帶有 `source: "mcp"`、`server`、`read_only: true`（`?mcp=0` 不連線伺服器，`?refresh=1` 重新取得清單），並附上每個伺服器的 `mcp_skills` 狀態；對它們 `PATCH` / `DELETE` 會回 400。

刻意與規格 / Claude Code 不同之處：Kite 不載入 `"dynamic"` skill（規格允許）；`SKILL.md` 與附檔預設上限 64 KB（規格的每個 skill 16 MiB 是主機必須接受的上限；需要時調高 `KITE_MCP_SKILL_MAX_BYTES`）；沒有逐一 skill 的核准提示（伺服器開關就是核准）；也接受宣告在 `capabilities.experimental` 下的擴充。規格並未定義 `notifications/skills/list_changed`；伺服器送出時 Kite 會照做，收到 `notifications/resources/list_changed` 也會重新取得清單。Kite 用戶端仍協商 `2025-11-25` 協定並從 `initialize` 讀取 capability；規格文字以 `2026-07-28` 與 `server/discover` 為準。

## 🤝 協作主控臺（多 agent 協作，v2.5）

網址 `/console`（側欄左下 🤝）。把多個 agent 拉進同一個**群組**討論、互相 @點名、分工執行**任務**；成員可以是本機 agent、**同專案部署的其他 Kite 實例**、任何 **A2A** / **OpenAI 相容** / Webhook 端點，或用 Token 自行加入的**外部 agent**（Claude Code、Cursor、opencode、另一個 Kite… 透過 MCP 或 REST）。

> 需要伺服器模式：Turso（`DATABASE_URL`）或本機 SQLite（`KITE_LOCAL_DB=1`，Docker / 自架請掛載 `DATA_DIR`），並設定 `KITE_PASSWORD`。瀏覽器模式下主控臺停用。
>
> 升級不需要手動遷移：啟動時自動建立 `hub_peers`、`hub_rooms`、`hub_members`、`hub_messages`、`hub_tasks` 資料表（已存在則略過）。

### 群組聊天

| 發言模式 | 行為 |
|---|---|
| 點名制 `mention`（預設） | `@名稱` 才回覆，`@all` / `@所有人` 全部回覆；群組只有一個 agent 時自動回覆 |
| 輪流發言 `roundrobin` | 每則訊息所有 agent 依序發言，後面的看得到前面的回覆 |
| 平行回答 `parallel` | 所有 agent 同時各自回答 |
| 主持人 `moderated` | 主持人（本機 agent）每輪決定下一位發言者，直到它判斷 END |

- 所有模式下，agent 回覆中的 `@名稱` 會讓被點名者接著發言，形成 agent 之間的對話；**每則訊息最多 N 則 agent 發言**（群組設定 `max_turns`，預設 6）防止無止盡互相點名。agent 沒有要補充時回 `[PASS]`，不會顯示。
- 每位成員可設定「角色 / 職責」（加到它的提示中）；本機成員可設定群組中的權限模式。智能模式的高風險操作會在主控臺即時跳出核准卡片。
- 本機成員看得到群組最近的訊息（`KITE_HUB_CONTEXT_MSGS`），共用一個工作區資料夾：`/projects/collab/<群組>·<id>`。
- 正在發言的 agent 會即時串流顯示（文字、工具呼叫）；■ 停止會中斷目前發言並清空排隊。

### 任務分派

- 在「📋 任務」建立任務並指派給成員：指派給 agent 的任務會**自動執行**，完成後結果貼回群組；可設定前置任務（`depends_on`），前置完成才開始、前置失敗則連帶失敗；可取消 / 重試 / 手動完成。
- 不指派 = **開放任務**，外部 agent 可以認領（claim）並回報（complete）。
- 🎯 **目標拆解**：協調者（本機 agent）把目標拆成 2–8 個子任務、依成員專長指派並排好先後順序，全部完成後由協調者彙整成最終成果貼到群組。
- 同時執行的任務數上限 `KITE_HUB_TASK_WORKERS`（預設 4）。伺服器重新啟動時執行中的任務會標為失敗，可重試。

### agent 也會協作（hub_* 工具）

伺服器模式下 agent 多了 5 個工具（一般對話也能用，預設代理 Assistant、Coder、Researcher、Planner 已啟用）：

| 工具 | 說明 |
|---|---|
| `hub_agents` | 列出可合作的對象：本機 agent、連線（`agent@連線`）、群組與成員 |
| `hub_ask` | 把問題交給另一個 agent（本機 / 群組成員 / 其他實例）並等它回覆 |
| `hub_post` | 在群組發言（可 @點名） |
| `hub_create_task` | 建立並指派任務，`wait=true` 等結果 |
| `hub_tasks` | 查看任務與結果 |

呼叫鏈有層數上限（`KITE_HUB_MAX_DEPTH`，預設 3，跨實例也會傳遞），避免 A 問 B、B 又問 A 的無限迴圈。自 v2.9.1 起，agent 把另一個 Kite 的 `/mcp/hub` 當一般 MCP 伺服器呼叫時也適用：Kite 的 MCP 用戶端在每個 MCP 請求帶上 `X-Kite-Hub-Depth`（本次執行的協作層數 + 1），讓遠端的 `KITE_HUB_MAX_DEPTH` 生效；其他 MCP 伺服器會忽略這個標頭。

### 連接同專案部署的其他實例

以「A 連 B」為例（A 呼叫 B 的 agent）：

1. **只有被連的 B** 需要設定 `KITE_HUB_TOKEN`（互連密鑰）；A 不用設。建議兩邊都設 `KITE_HUB_NAME`（顯示名稱）。
2. 在 A 的主控臺左下「連線 ＋」：類型選「Kite 實例」，網址填 B 的網址、Token 填 **B 的** `KITE_HUB_TOKEN` → 測試連線會列出 B 的 agent。
3. 在群組「成員」加入「某 agent @ B」，或直接在對話中讓 agent 用 `hub_ask`（`Coder@B`）。

要雙向互連（B 也能呼叫 A），A 也要設定自己的 `KITE_HUB_TOKEN`，並在 B 新增指向 A 的連線。兩台的值建議不同，任一台的密鑰外洩不會波及另一台。

B 被呼叫時以 `KITE_HUB_INBOUND_MODE`（預設 smart）執行；因為沒有人能即時核准，**智能模式的高風險操作一律自動拒絕**。`KITE_HUB_AGENTS` 可限制哪些 agent 能被遠端呼叫。呼叫採「建立工作 + 長輪詢」（`/api/hub/v1/invoke` → `/api/hub/v1/jobs/{id}?wait=20`），長任務不會被反向代理逾時切斷。

`docker-compose.yml` 附了兩個實例互連的範例（`kite-b` 服務，預設註解）。

### 讓外部 agent 加入

`/mcp/hub`、`/api/hub/v1/room`、`/a2a` 都是**你這台 Kite 提供的服務**，外部 agent 是用戶端。流程：

1. 你在群組「成員」加入「外部 agent」，系統產生**成員 Token** 與 MCP 設定（Token 只顯示這一次）。
2. 你把網址與 Token 交給對方；對方把 `<你的網址>/mcp/hub` 加成遠端 MCP（或呼叫 REST）。
3. 成員 Token 只能存取這一個群組；不需要設定 `KITE_HUB_TOKEN`。要撤銷就從群組移除該成員，或重新產生 Token（舊的立即失效）。

> 在反向代理、自訂網域或 Docker 埠對應後面時，請設定 `KITE_PUBLIC_URL`（例如 `https://kite.example.com`），否則產生的 MCP / REST / A2A 連結可能是內部網址。

| 方式 | 怎麼接 |
|---|---|
| **MCP**（推薦） | 成員 → 加入「外部 agent」，複製產生的 Token 與 MCP 設定。端點 `/mcp/hub`（Streamable HTTP、JSON 回應），標頭 `Authorization: Bearer <成員 Token>`。工具：`hub_room_info`、`hub_read_messages`（`after` + `wait` 長輪詢）、`hub_post_message`、`hub_list_tasks`、`hub_create_task`、`hub_claim_task`、`hub_complete_task`。Claude Code：`claude mcp add --transport http kite-hub <網址>/mcp/hub --header "Authorization: Bearer <Token>"`。另一個 Kite 也可以把它加成遠端 MCP。也透過 MCP Skills 擴充提供 skills（見下方）。|
| **REST** | `GET /api/hub/v1/room`、`GET /api/hub/v1/room/messages?after=&wait=&only_mentions=`、`POST /api/hub/v1/room/messages`、`GET/POST /api/hub/v1/room/tasks`、`POST /api/hub/v1/room/tasks/{id}/claim`、`/complete`（同一個成員 Token）。外部成員可設定被點名時通知的 webhook（`notify_url`）。|
| **A2A** | 本實例是 A2A server：`/.well-known/agent-card.json`、JSON-RPC `/a2a`（`message/send`、`tasks/get`、`tasks/cancel`，`metadata.agent` 指定 agent），Bearer `KITE_HUB_TOKEN`。也可以把別人的 A2A agent 加成「連線」。|
| **OpenAI 相容 / Webhook** | 把任何 Chat Completions 端點或自己的 HTTP 服務加成「連線」，就能當群組成員（POST `{message, instructions, sender, room}`，回 `{"reply": "..."}`）。|

以 `KITE_HUB_TOKEN` 呼叫 `/mcp/hub` 會得到實例層級工具（`hub_list_agents`、`hub_ask_agent`、`hub_list_rooms`，以及帶 `room_id` 的群組工具）。

成員 Token 只在建立時顯示一次，資料庫只存雜湊；連線的 Token 在 API 回應中一律遮罩。

### MCP Skills 擴充（`/mcp/hub`）

`/mcp/hub` 實作 [MCP Skills 擴充](https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx)（Beta），讓外部 agent 直接透過 MCP 取得這台 Kite 的 skills：

- `initialize` 宣告 capability `resources`，以及擴充 `io.modelcontextprotocol/skills`（`directoryRead: true`）。
- 實作的方法：`skills/list`、`skills/get`、`resources/list`、`resources/read`、`resources/directory/read`、`server/discover`。
- 每個啟用中的 skill 以 `skill://<name>/SKILL.md` 提供，連同它的附帶檔案；每個資源都附 sha256 摘要（digest）與大小。
- `SKILL.md` 依資料庫中儲存的 name / description / 本文重新組成，所以清單中的 frontmatter 與檔案內容一定一致。
- 只提供名稱符合 Agent Skills 命名規則（小寫 a-z、0-9、連字號，最多 64 字元）且有 description 的 skill；停用的 skill 不會出現。
- 成員 Token 與實例 Token（`KITE_HUB_TOKEN`）都能使用。
- 設定 `KITE_HUB_SKILLS=off` 可停止透過 `/mcp/hub` 提供 skills（預設開啟）。

**權限邊界**：被呼叫者的權限不會高於呼叫者——agent 用 `hub_ask` / `hub_create_task` / `hub_post` 觸發的執行以自己的權限模式為上限；外部 agent（成員 Token / 實例 Token）觸發的發言鏈與建立的任務以 `KITE_HUB_INBOUND_MODE` 為上限，且任務只能指派給群組成員（不能借群組呼叫任意本機 agent 或連線）。

**root 成員**（v2.9.1）：由協作主控臺執行的本機 agent（群組成員、任務、`hub_ask_agent`、遠端呼叫），若自身設定為 root（成員的權限模式或 agent 的預設），預設會被**降為智能模式**，因為 root 會略過所有核准，而協作執行時不一定有人在看；發生時執行紀錄會顯示提示。設 `KITE_HUB_ALLOW_ROOT=1` 才允許 root 成員。`KITE_HUB_INBOUND_MODE=root` 本身就是管理者明確的選擇，對遠端呼叫照舊生效。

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
| `KITE_ALLOW_PRIVATE_URLS` | 空 | `1` = 開放式瀏覽器模式也允許 LLM / MCP 連私有網段；SearXNG／搜尋端點也可以在內網（中繼資料位址一律封鎖） |
| `KITE_PUBLIC_URL` | 空 | Kite 對外的 https 網址（例如 `https://kite.example.com`），用在 MCP OAuth 的重新導向 URI 與用戶端中繼資料；空白＝依 `X-Forwarded-Proto`／`X-Forwarded-Host`，再沒有就用請求網址 |
| `KITE_AUTO_MEMORY_TIMEOUT` | `20` | 回覆後自動記憶那次呼叫的硬性上限（秒；在 `stream_end` 之前執行） |
| `KITE_MEMORY_DEDUP_SIM` | `0.9` | 餘弦相似度達到這個值，自動記憶就視為已經記過 |
| `KITE_EMBED_TIMEOUT` | `15` | 搜尋記憶時每次嵌入／重排序呼叫的逾時（秒） |
| `KITE_EMBED_LAZY_MAX` | `256` | 一次搜尋最多補算幾則還沒有向量的記憶 |
| `KITE_TAVILY_ENDPOINT` | `https://api.tavily.com/search` | Tavily 搜尋端點 |
| `KITE_JINA_SEARCH_ENDPOINT` | `https://s.jina.ai/` | Jina 搜尋端點（例如 `https://eu.s.jina.ai/`） |
| `KITE_MCP_REQUEST_TIMEOUT_SEC` | `60` | 每個 MCP 請求的總時間上限（秒）；`0` = 不限 |
| `KITE_MCP_USE_ENV_PROXY` | 空 | `1` = MCP 連線使用 `HTTP(S)_PROXY` / `ALL_PROXY` 環境變數（預設直連） |
| `KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT` | 空 | `1` = 跟隨跨來源轉址，但不對新來源送 Token / 自訂標頭（預設拒絕） |
| `KITE_MCP_SKILLS` | 開啟 | `off` = 一律不從 MCP 伺服器匯入 skills（不論各伺服器的「匯入 skills」開關） |
| `KITE_MCP_SKILL_MAX_BYTES` | `65536` | 從 MCP 伺服器讀取的 `SKILL.md` / 附檔大小上限（位元組）；超過的 skill 略過、超過的附檔拒絕讀取 |
| `KITE_MCP_SKILLS_TTL_SEC` | `300` | 伺服器 skill 清單最長快取秒數（伺服器的 `ttlMs` 較短時以它為準；`0` = 不快取） |
| `KITE_MCP_SKILLS_MAX_PER_SERVER` | `100` | 每個 MCP 伺服器最多匯入的 skill 數 |
| `KITE_CONTEXT_CHARS` | `120000` | 上下文字元預算，超過就摘要 |
| `KITE_LLM_RETRIES` / `KITE_LLM_RETRY_DELAY` | `3` / `1` | LLM 重試次數 / 起始等待秒數 |
| `KITE_SUBAGENT_DEPTH` | `2` | 子代理最大層數 |
| `KITE_TOOL_WORKERS` | `8` | 平行工具數量上限 |
| `KITE_TOOL_OUTPUT_CHARS` | `20000` | 工具結果字數上限 |
| `KITE_UPLOAD_MAX_MB` | `50` | 上傳大小上限 |
| `KITE_DOWNLOAD_MAX_MB` | `50` | `download_file` 下載大小上限 |
| `KITE_ZIP_MAX_MB` | `200` | `zip_files` / `unzip_file` / 資料夾「下載為 ZIP」的內容總大小上限（解壓縮以實際解出的位元組計算） |
| `KITE_ZIP_MAX_FILES` | `20000` | 同上，檔案數量上限 |
| `KITE_PREVIEW_MAX_MB` | `2` | 線上預覽讀取的文字上限（超過只顯示前段並提示，不能線上編輯） |
| `KITE_EDIT_MAX_MB` | `2` | 線上編輯 / 儲存的檔案大小上限 |
| `KITE_WORKSPACE_TTL_HOURS` | `24` | 瀏覽器模式暫存工作區保留時數 |
| `KITE_SSE_KEEPALIVE_SEC` | `15` | SSE 閒置時送 keepalive 註解的間隔（秒）；代理閒置逾時很短時可調小 |
| `KITE_ORPHAN_APPROVAL_SEC` | `600` | 卡在等待核准、且這麼多秒沒有任何用戶端連著 → 視為拒絕並停止 |
| `KITE_CANCEL_ON_DISCONNECT` | 空 | `1` = 舊行為：最後一個 SSE 連線中斷就停止執行（不建議，會讓續傳失效） |
| `DATA_DIR` | `./data` | `data/skills` 資料夾（啟動時匯入資料庫，可不存在）；`KITE_LOCAL_DB=1` 時資料庫 `local.db` 也在這裡。伺服器模式的工作區檔案存在資料庫；舊版留在磁碟的 `DATA_DIR/agent_workspace` 會在資料庫還沒有檔案時匯入一次 |
| `KITE_CACHE_DIR` | 系統暫存目錄 + `/kite-cache` | 伺服器模式：只給 `run_shell` / `run_python` 用的工作區暫存副本（第一次用到才建立，隨時可刪） |
| `KITE_CACHE_IDLE_SEC` | `600` | 伺服器模式：暫存副本閒置超過這麼多秒就刪除（刪除前先把修改寫回資料庫；有指令或背景 shell 在用時不刪）。`0` = 每次指令結束就刪；`off` 或負數 = 保留到行程結束 |
| `KITE_DB_FILE_MAX_MB` | `200` | 伺服器模式：存進資料庫的單一檔案大小上限（以 1 MiB 為一塊存放） |
| `KITE_LOCAL_DB` | 空 | `1` = 不用 Turso，用本機 SQLite 的伺服器模式（需設 `KITE_PASSWORD`、掛載持久磁碟） |
| `KITE_HUB_TOKEN` | 空 | 協作互連密鑰：其他實例 / A2A / 實例層級 MCP 用 `Bearer` 呼叫本實例；空 = 不接受 |
| `KITE_HUB_NAME` | `Kite` | 本實例在協作中的顯示名稱 |
| `KITE_PUBLIC_URL` | 空 | 對外網址（產生 MCP / A2A 連結用；預設依請求標頭推算） |
| `KITE_HUB_INBOUND_MODE` | `smart` | 被遠端呼叫時的權限模式（smart 的高風險操作自動拒絕） |
| `KITE_HUB_AGENTS` | 空 | 允許遠端呼叫的 agent（id 或名稱，逗號分隔；空 = 全部） |
| `KITE_HUB_DEFAULT_AGENT` | `builtin` | 遠端沒指定 agent 時使用 |
| `KITE_HUB_MAX_DEPTH` | `3` | 協作呼叫鏈層數上限（跨實例傳遞，包含透過 `X-Kite-Hub-Depth` 呼叫另一個 Kite 的 `/mcp/hub`） |
| `KITE_HUB_ALLOW_ROOT` | 空 | `1` = 協作主控臺執行的本機 agent 可使用 root（成員／agent 設定）；預設降為 smart |
| `KITE_HUB_MAX_TURNS` | `6` | 新群組預設「每則訊息最多 agent 發言數」 |
| `KITE_HUB_CONTEXT_MSGS` / `KITE_HUB_CONTEXT_CHARS` | `30` / `60000` | 群組發言時帶給 agent 的最近訊息數 / 字元上限 |
| `KITE_HUB_TASK_WORKERS` | `4` | 同時執行的任務數 |
| `KITE_HUB_SKILLS` | 開啟 | `off` = 不透過 `/mcp/hub` 提供 skills（MCP Skills 擴充） |
| `KITE_HUB_CALL_TIMEOUT_SEC` | `1800` | 單次對外協作呼叫（其他實例、A2A、OpenAI 相容成員）與收到的阻塞式 `hub_ask_agent` / A2A 等待上限；`0` = 不限 |
| `KITE_LEGACY_DIR_MIGRATION` | 開啟 | `off` = 不改名 2.9 之前的 `對話` / `專案` 資料夾（路徑別名照舊） |
| `KITE_BASE_PROMPT` | 1 | `0` = 不在 agent 提示中加入內建的工作方式指引 |
| `KITE_BG_SHELLS` | 8 | 每次執行最多同時執行的背景 shell 數 |
| `KITE_BG_OUTPUT_CHARS` | 1000000 | 每個背景 shell 每個輸出串流保留的上限 |
| `KITE_BG_RETAIN_SEC` | 600 | 背景 shell 結束後保留的秒數 |
| `KITE_HUB_PEER_TIMEOUT_SEC` | `60` | 呼叫其他實例的單次 HTTP 逾時（長任務以輪詢等待，不受此限） |
| `CORS_ORIGIN` | 空 | 跨來源 CORS（通常不需要） |

## API 摘要

| Method | Path | 模式 | 說明 |
|---|---|---|---|
| GET | `/api/health` | 兩者 | 健康檢查（不需密碼）：模式、是否有密碼、LLM 狀態 |
| GET | `/api/mode` | 兩者 | 模式、停用的工具、預設 agent 範本 |
| GET | `/api/tools` | 兩者 | 內建工具清單與可用狀態 |
| POST | `/api/chat` | 兩者 | 發訊息 → **SSE 串流**（見下） |
| POST | `/api/runs/{run_id}/cancel` | 兩者 | 停止執行（中斷 LLM、殺掉子行程、中斷 MCP；等待中的核准視為拒絕） |
| GET | `/api/runs/{run_id}/events` | 兩者 | 續傳：`?after=<seq>` 或 `Last-Event-ID` 之後的事件。預設 SSE 直到結束；`?format=json&wait=秒` = 長輪詢，回 `{"events": [{"seq", "event"}], "next", "done"}`；紀錄不存在 / 已過期 → `404` |
| POST | `/api/runs/{run_id}/approve` | 兩者 | 回覆智能模式的核准卡片（見下） |
| POST | `/api/llm/models`、`/api/llm/test` | 兩者 | 用請求帶來的 base_url / api_key 拉取模型、測試連線 |
| GET/POST | `/api/agents`、PATCH/DELETE `/api/agents/{id}` | 伺服器 | Agents（含 `enabled_tools`，`null`＝全部；`default_permission_mode`：`readonly` / `smart` / `root`） |
| GET/POST | `/api/sessions`、DELETE `/api/sessions/{id}` | 伺服器 | 對話（列表含 `permission_mode`） |
| PATCH | `/api/sessions/{id}` | 伺服器 | 改標題、`permission_mode`、`model` + `provider_id`（`model: ""` = 改回跟隨預設）；`clear_permission_allow: true` 清除「本對話都允許」清單 |
| GET | `/api/sessions/{id}/history`、`/state`、`/messages` | 伺服器 | OpenAI 格式歷史（另含 `model` 與執行中任務 `active_run: {run_id, resume_after}`）、待辦與摘要、舊版顯示格式 |
| GET/POST | `/api/providers`、PATCH/DELETE `/api/providers/{id}` | 伺服器 | 供應商（金鑰一律遮罩；PATCH 金鑰留空＝保留，`clear_api_key`＝清除） |
| POST | `/api/providers/{id}/models`、`/test` | 伺服器 | 拉取模型（同時存下偵測到的類型，回傳 `entries: [{model, type, type_source, manual}]`）、測試連線 |
| POST/DELETE | `/api/providers/{id}/model-entries` | 伺服器 | POST `{model, type}` = 手動新增模型或設定類型（`type_source: user`）；DELETE `?model=` = 移除 |
| POST | `/api/providers/{id}/model-entries/detect` | 伺服器 | `{model}` → 小小的測試呼叫，回傳 `{type, detail, entry}`（手動設定的類型不會被改） |
| POST | `/api/mcp/{id}/oauth/connect`、`/oauth/disconnect` | 伺服器 | MCP OAuth：`{client_id?, client_secret?}` → `{authorize_url}` 或 `{needs_client, detail, redirect_uri}`；中斷連線會刪除權杖（`?forget_client=1` 連用戶端註冊一起刪） |
| GET | `/api/mcp/oauth/callback`、`/api/mcp/oauth/client-metadata.json` | 伺服器 | OAuth 回呼與 Client ID Metadata Document（不需登入） |
| GET/PUT | `/api/memory-settings` | 伺服器 | `{embedding, rerank, memory_model, auto_memory}`；模型格式是 `{provider_id, model}`，送空字串就是清除 |
| GET/PUT | `/api/search-settings`、POST `/api/search-settings/test` | 伺服器 | 搜尋服務（`duckduckgo`／`tavily`／`jina`／`searxng`）、SearXNG 位址；金鑰只能寫入（回應只有 `*_masked`／`has_*`；留空＝保留，`clear_*_key`＝清除） |
| GET/PUT | `/api/default` | 伺服器 | 預設供應商 + 模型 |
| GET | `/api/skills` | 兩者 | 我的 skills（伺服器模式）＋資料夾內建 skills；伺服器模式另含開啟「匯入 skills」的 MCP 伺服器提供的唯讀 skills（`source: "mcp"`、`server`、`read_only`；`?mcp=0` / `?refresh=1`）與各伺服器的 `mcp_skills` 狀態 |
| POST | `/api/skills`、`/api/skills/upload`、`/api/skills/parse` | 兩者 | 新增 / 上傳 .md、.zip / 只解析（瀏覽器模式只解析回傳，不保存） |
| GET/PATCH/DELETE | `/api/skills/{name}` | 伺服器 | 讀取、編輯（可改名）、啟用 / 停用、刪除 |
| GET | `/api/skills/builtin/{name}` | 兩者 | 讀取資料夾內建 skill |
| GET/POST | `/api/mcp`、PATCH/DELETE `/api/mcp/{id}` | 伺服器 | 遠端 MCP 伺服器（`name` / `url` / `transport` / `auth` / `auth_token` / `headers` / `clear_headers` / `trust_readonly_hints`；標頭與 token 遮罩；PATCH 的 token、標頭留空＝保留） |
| POST | `/api/mcp/test`、`/api/mcp/{id}/test` | 兩者 / 伺服器 | 測試連線並列出工具（`/api/mcp/test` 帶 `id` 時，留空的 token / 標頭沿用已存的值）；成功或失敗都附 `diagnostics`，工具清單被截斷時有 `truncated` / `warning` |
| GET/POST | `/api/memories`、DELETE `/api/memories/{id}` | 伺服器 | 長期記憶（`?q=` 搜尋） |
| GET | `/api/files?dir=<資料夾>` | 需工作區 | 只列出一層：`dirs`、`files`；`dir=`（空字串）＝根目錄，另回傳 `root_files`（根目錄舊檔）。不帶 `dir` 則回傳全部檔案的扁平清單（相容舊版）。瀏覽器模式加 `client_id` |
| POST | `/api/files/upload` | 需工作區 | 上傳（multipart：`files`、`client_id`、`session_id` + `session_title`＝存到該對話資料夾，或 `dir`）；目的地是根目錄 → `400` |
| POST | `/api/files/mkdir` | 需工作區 | 建立資料夾：`{"path", "client_id"}` |
| POST | `/api/files/conversation-dir` | 需工作區 | 取得（必要時建立）對話資料夾：`{"session_id", "title", "client_id"}` → `{"path"}` |
| GET/DELETE | `/api/files/{path}` | 需工作區 | 下載（一律 `attachment`）/ 刪除 |
| GET | `/api/files/{path}?zip=1` | 需工作區 | 把資料夾（或檔案）打包成 `.zip` 下載（`attachment`、`nosniff`），超過 `KITE_ZIP_MAX_MB` / `KITE_ZIP_MAX_FILES` → `413`。瀏覽器模式加 `client_id`（v2.4.3） |
| GET | `/api/files/{path}?view=1` | 需工作區 | 預覽 / 編輯用 JSON：`kind`、`text`、`etag`、`editable`、`truncated`、`eol`、`bom`、`inline_url` |
| GET | `/api/files/{path}?inline=1` | 需工作區 | 安全的內嵌預覽（圖片 / PDF / 音訊 / 視訊用原 MIME，其他文字一律 `text/plain`，支援 Range） |
| PUT | `/api/files/{path}` | 需工作區 | 儲存文字檔：`{"content", "etag", "overwrite", "eol", "bom", "client_id"}`；`etag` 不符 → `409`（回傳目前 `etag`），`etag` 留空＝建立新檔（已存在 → `409`；在根目錄建立新檔 → `400`，根目錄舊檔仍可儲存），也接受 `If-Match` |
| PATCH | `/api/files/{path}` | 需工作區 | 重新命名 / 移動檔案或資料夾：`{"to", "client_id"}`；目標已存在 → `409`；把檔案移到根目錄 → `400` |

`/api/chat` 請求：
- 伺服器模式：`{"agent_id": "...", "session_id": "可選", "message": "...", "permission_mode": "可選", "model": "可選", "provider_id": "可選", "run_id": "可選"}`
- `model`（伺服器模式）：本對話的模型，覆寫全域預設並記在對話上；`""` = 改回預設；不送 = 沿用對話記住的或全域預設。`provider_id` 不送時用預設供應商。
- `run_id`（兩種模式，可選）：用戶端自訂的執行 id（`run_` + 16–32 個小寫十六進位字元），格式錯 `400`、重複 `409`。
- 瀏覽器模式：`{"message", "session_id", "client_id", "agent", "agents", "provider": {"base_url", "api_key"}, "model", "history", "history_offset", "summary", "todos", "memories", "skills", "builtin_skills_off", "mcp_servers", "permission_mode", "approved_categories"}`
- `permission_mode`：`"readonly"` | `"smart"` | `"root"` | `"plan"`。不送或無效值時依序沿用：對話記住的模式（伺服器模式）→ agent 的 `default_permission_mode` → `"smart"`。實際使用的模式會出現在 `run_started.permission_mode`。

SSE 事件（每個都有 `id: <seq>`，從 1 起連續編號）：`run_started`（含 `run_id`、`session_id`、`permission_mode`、`model`）→ `message`（要保存的訊息）／`delta`（逐 token）／`tool_call`／`tool_result`／`subagent_event`／`todos`／`memory_saved`／`memory_deleted`／`context_summary`／`retry`／`notice`／`approval_request`／`approval_result`／`approval_remembered` →（可能多輪）→ `done`／`error`／`cancelled` → `stream_end`。閒置時（含等待核准時）送 `: keepalive` 註解。

### 核准 API（智能模式）

高風險操作會先送出事件，工具執行緒隨即**無逾時**等待：

```json
{"type": "approval_request", "run_id": "run_…", "call_id": "call_…", "tool": "run_shell",
 "arguments": {"command": "rm -rf /tmp/x/*"}, "reason": "刪除工作區以外的路徑",
 "category": "shell:rm", "depth": 0, "agent": "Assistant"}
```

`depth` > 0 表示來自子代理。回覆：

```
POST /api/runs/{run_id}/approve
{"call_id": "call_…", "allow": true, "remember": false}
```

- `allow`：`true` 允許、`false` 拒絕（模型會收到「使用者拒絕了這個操作」）
- `remember`：只在 `allow=true` 時有效；本對話之後同一 `category` 不再詢問（同回合正在等待的同類呼叫也一併允許），並送出 `{"type": "approval_remembered", "category": "shell:rm"}`
- 回應：`200 {"ok": true, "run_id", "call_id", "allow", "remember"}`；run 不存在或已結束 → `404`；`call_id` 不存在或已處理 → `409`
- 每個核准都會有一則 `{"type": "approval_result", "call_id", "allow", "remember", "by": "user" | "cancel"}`；`/api/runs/{run_id}/cancel`（或無人接回超過 `KITE_ORPHAN_APPROVAL_SEC`）會以 `by: "cancel"`、`allow: false` 結束所有等待中的核准

## 檔案結構

```
web.py            FastAPI 主程式（單埠：UI + API + 健康檢查、兩種儲存模式、SSE）
agent.py          agent 核心：迴圈、平行工具、重試、停止、上下文摘要、子代理、儲存介面
llm.py            OpenAI 相容客戶端（串流 + tool calls 跨 chunk 合併，不設逾時，可取消）
tools.py          內建工具、工具政策（停用清單、agent 白名單）
permissions.py    權限模式（只讀 / 智能 / root）：工具篩選、高風險操作分類器（shell / Python / MCP）
mcp_client.py     遠端 MCP 用戶端（Streamable HTTP / SSE，純 Python 實作 JSON-RPC）
skills.py         SKILL.md / .zip 解析、資料夾匯入
netguard.py       SSRF 防護、固定 IP 的連線層（防 DNS rebinding，MCP、協作主控臺與網路搜尋共用）
memsearch.py      伺服器模式：記憶向量、混合／重排序檢索、關鍵字備援、自動記憶
version.py        唯一的版本常數（web.py 的 VERSION、MCP clientInfo／User-Agent）
preset_legacy.py  舊版出廠預設代理提示詞，只用來升級未修改過的 agent
runctl.py         停止（取消權杖）、核准閘門（智能模式等待使用者核准）、執行中任務登記與可續傳的事件紀錄（RunLog）
db.py             Turso（HTTP API）/ 本機 SQLite 資料層 + schema（舊資料庫自動補欄位）
hub.py            協作主控臺核心：群組、發言排程、任務 / 相依 / 目標拆解、跨實例 / A2A / OpenAI / Webhook 呼叫、hub_* 工具
hub_api.py        協作主控臺 HTTP：主控臺 API、實例互連 /api/hub/v1、MCP 伺服器 /mcp/hub、A2A /a2a
hub_skills.py     /mcp/hub 的 MCP Skills 擴充
mcp_oauth.py      MCP 授權（OAuth 2.1）：探索、用戶端註冊、PKCE、回呼、權杖存資料庫、自動更新
mcp_skills.py     MCP Skills 用戶端：項目驗證、digest / frontmatter 核對、記憶體快取
static/index.html 前端（單一檔案、無框架；瀏覽器模式用 IndexedDB）
static/console.html 協作主控臺前端（/console）
static/theme.css  共用的淺色／深色主題變數
skills/           隨專案附帶的範例 skill（啟動時自動載入）
test_smoke.py     冒煙測試（不需金鑰、不連外）
test_hub.py       協作主控臺測試（啟動兩個實例互連，不需金鑰、不連外）
fake_llm.py       假的 OpenAI 相容伺服器（測試用，可模擬工具呼叫）
mock_mcp.py       假的遠端 MCP 伺服器（測試用）
test_mcp_skills.py MCP Skills 用戶端測試（假的 skills 伺服器，不需金鑰、不連外部服務）
test_retrieval.py 模型類型、記憶向量（SQLite，有 sqld 時也測）、重排序、搜尋服務、自動記憶
test_retrieval_ui.py 用無頭瀏覽器檢查上述設定（需要 Playwright，沒有就略過）
mock_oauth_mcp.py 假的 OAuth 授權伺服器＋受保護的 MCP 伺服器（測試用）
test_mcp_oauth.py MCP OAuth 流程：探索、DCR、PKCE、回呼落在另一個實例、更新、撤銷的權杖（有 sqld 時也測）
test_mcp_oauth_ui.py 用無頭瀏覽器檢查「連線」流程（需要 Playwright）
Dockerfile / docker-compose.yml / .env.example / requirements.txt
```

## 授權

PolyForm Noncommercial 1.0.0 — 可自由用於非商業用途，包括使用、修改與分享。商業用途需另行取得授權：請到 https://github.com/heartnathan/kite-agent/issues 開 issue 聯繫。此變更之前發布的版本仍適用 MIT 授權。詳見 [LICENSE](LICENSE)。
