English | [正體中文](README.zh-TW.md)

# Kite Agent 🪁

> Formerly "翼鸢 Agent". The English name is **Kite** (鸢, the bird). GitHub repository: `heartnathan/kite-agent`.

A complete AI agent web app: **single-port** deployment (Pxxl, Pterodactyl panel, or Docker), pure Python dependencies, no Node required.

The same port serves:

- **Web UI** (`/`) — streaming chat, tool cards, to-do list, workspace files, Skills / MCP / memory management
- **REST API** (`/api/*`) — chat (SSE streaming), agents, sessions, skills, MCP, memory, files
- **Health check** (`/api/health`) — no password required, for container probes

**Languages**: the web UI supports English and 正體中文 (Traditional Chinese as used in Taiwan). It is auto-detected from the browser language and can be switched in the UI. Built-in tools (names, descriptions, result messages) and built-in skills are in English.

## Two storage modes

| | Server mode | Browser mode |
|---|---|---|
| How to enable | Set `DATABASE_URL` (Turso) + `TURSO_AUTH_TOKEN`, or `KITE_LOCAL_DB=1` (local SQLite, v2.5) | Leave `DATABASE_URL` empty |
| Where data lives | The Turso database (survives changing machines or browsers) | Only in the browser's IndexedDB; the server **stores no user data at all** |
| `KITE_PASSWORD` | **Required** (refuses to start without it) | Optional |
| File / shell / python tools | Available (shared workspace stored in the database; `run_shell` / `run_python` work in a temporary copy that is synced back after each call) | Only with a password; each browser gets its own temporary workspace (auto-deleted after 24 hours unused); disabled automatically without a password |
| Backup | The database itself | "⚙️ Settings → Data" export / import JSON (includes API keys, keep it safe) |

In browser mode, before each chat turn the frontend sends everything needed (provider base_url / api_key / model, agent settings, chat history, Skills, MCP settings, memories, to-dos) to `/api/chat`. The server uses it in memory only, writes nothing to any database, and does not log keys. New messages, to-dos and memory changes produced by the agent are sent back to the browser as SSE events to be saved there.

> The container file system on Pxxl's free plan is ephemeral: settings always live in Turso (server mode) or in the browser (browser mode), never on disk. Only the files in the agent workspace are temporary and disappear on redeploy.

## 🔒 Security notes

- **If you configure a database, you must set a password**: with `DATABASE_URL` set but no `KITE_PASSWORD`, Kite refuses to start. Any non-empty string works as a password; there are no length or complexity rules.
- **If the app is exposed to the internet and you want the shell / python tools, always set `KITE_PASSWORD`.** `run_shell` / `run_python` let the agent run arbitrary code in the container. To turn them off, set `KITE_DISABLE_SHELL=1`.
- Each chat can pick a **permission mode** (👁 Read-only / 🧠 Smart / ⚡ root; see "Permission modes" below). The default, Smart, runs ordinary operations automatically and only shows an approval card in the chat for high-risk operations. You can also use each agent's "available tools" checkboxes, `KITE_DISABLE_SHELL`, and `KITE_DISABLE_TOOLS` (tools disabled on the server are unavailable in every permission mode).
- Smart mode's high-risk detection is a **best-effort set of heuristics**, not a sandbox. Use Read-only for untrusted tasks; `run_shell` should still be treated as a "fully trusted" feature.
- Environment variables that look like secrets (`*TOKEN*`, `*PASSWORD*`, `DATABASE_URL`…) are removed from child processes, but true isolation is not possible inside one container, so treat the shell as a "fully trusted" feature.
- API responses **never return a full provider key** (only `sk-…abcd`), and MCP header values are masked the same way. When editing a provider, leaving the key field empty keeps the existing key; to clear it, tick "Clear stored key".
- SSRF protection: `web_fetch` / `http_request` always block private, loopback, link-local and cloud-metadata addresses (checked on every redirect). In browser mode without a password, LLM provider and MCP URLs on private networks are blocked too (`KITE_ALLOW_PRIVATE_URLS=1` allows them; metadata addresses stay blocked). MCP connections additionally check "the IP actually being connected to" at the connection layer and pin the connection to that IP (against DNS rebinding; see "Remote MCP setup → Connection security"). Since v2.9.1 the collaboration hub's outbound calls (other Kite instances, A2A agents, OpenAI-compatible members, webhooks / mention notifications) are pinned the same way, with the same allow-private rules, so local / LAN peers configured by the admin keep working.

## Permission modes

Use the drop-down next to the input box to choose the permission mode for **each chat / task**. A chat remembers its own mode (server mode: the `sessions.permission_mode` column; browser mode: the chat data in IndexedDB). New chats use the agent's "default permission mode" (set in the agent editor, `default_permission_mode`; Smart for all preset agents), or 🧠 Smart if none is set. The current mode is shown as a badge next to the chat title.

| Mode | Tools offered to the model | At run time |
|---|---|---|
| 👁 Read-only `readonly` | Only `search_web`, `web_fetch`, `calculator`, `list_files`, `read_file`, `file_info`, `read_document`, `glob_files`, `grep_files`, `load_skill`, `memory_search`, `todo_write` (only updates the plan in the UI), `spawn_subagent` (subagents are read-only too), `http_request` (GET / HEAD only); for MCP, only tools whose annotations mark `readOnlyHint: true` | Checked again at run time: even if the model forces a hidden tool, it gets a clear refusal. **Every MCP tool call needs your approval** (v2.4.4): the MCP spec states that annotations are hints from the server, not security guarantees, and a malicious or buggy server can label data-modifying tools as read-only. Only when "Trust read-only hints" is enabled in that server's settings do `readOnlyHint: true` tools run directly |
| 🧠 Smart `smart` (default) | All | Ordinary operations **run automatically without asking**; high-risk operations pause and show an approval card in the chat (Allow / Deny, with an optional "Allow this kind of operation for this chat") |
| ⚡ root `root` | All | No checks, no prompts (still subject to server-disabled tools and SSRF protection) |
| 📋 Plan `plan` | Same as Read-only, plus `exit_plan_mode` | Explore and research only; the run ends when the agent presents its plan with `exit_plan_mode`, shown as a card with **Approve & run** / **Keep planning** |

**Operations Smart mode treats as high-risk and asks about** (everything else, such as reading/writing files in the workspace, `run_python`, `ls` / `cat` / `pip install` / `python` / `git status`, runs automatically):

- `run_shell`: `rm` deleting paths outside the workspace or recursive deletes with wildcards (e.g. `rm -rf /tmp/x/*`), `sudo` / `su` / `doas`, `mkfs` / `dd if=` / `fdisk`, `shutdown` / `reboot` / `systemctl stop`, `kill -9` / `pkill` / `killall`, `chmod` / `chown -R` applied to `/` or outside the workspace, fork bombs, `curl` / `wget` piped straight into `sh` / `bash`, removing packages with `pip uninstall` / `apt remove` etc., writing into system directories such as `/etc`, `git push --force`… (things like `echo sudo`, where it is only an argument, don't count)
- `run_python`: `shutil.rmtree`, deleting absolute paths outside the workspace with `os.remove` and similar, running the dangerous commands above through `subprocess` / `os.system`, writing system files (best-effort static analysis)
- `delete_file`: deleting a folder, `recursive=true`, or multiple files
- `http_request`: `POST` / `PUT` / `PATCH` / `DELETE`
- `memory_delete`
- MCP tools: `destructiveHint: true`; without annotations, tools whose **tool name** (without the `mcp__<server>__` prefix, so a server called `del` is not misjudged) contains words like delete / remove / drop

When denied, the tool result tells the model "the user declined this operation", and the model will try another approach or ask you. Waiting for approval has **no timeout**; SSE keepalives keep flowing; pressing ■ Stop counts as a denial. Since v2.2, closing the page or losing the connection does **not** deny immediately (the task can resume, and reopening the chat brings the approval card back); but if a run is stuck waiting for approval and no client has been connected for more than `KITE_ORPHAN_APPROVAL_SEC` (default 600 seconds), it is treated as denied and stopped. "Allow this kind of operation for this chat" is remembered by category (e.g. `shell:rm`, `shell:sudo`, `http:POST`, `mcp:<tool>`, `mcp-ro:<tool>` for read-only mode) and only applies to that chat: server mode stores it in `sessions.permission_allow`; browser mode stores it in IndexedDB and sends it as `approved_categories` on the next `/api/chat`. Subagents always **inherit** the parent's permission mode (no escalation), and their approval cards appear in the main chat.

## Model picker (per chat)

Next to the input box, to the left of the permission mode, is the **model picker**: it lists models from every configured provider (fetched from each provider's `/models`, cached for 6 hours in IndexedDB; the last item, "⟳ Refresh model list", forces an update; if fetching fails, the default model and the currently selected model are still listed).

- "Default: …" = follow the global default model in Settings; choosing another model only affects **this chat**, and the chat remembers its choice.
- Server mode: stored in `sessions.model` / `sessions.model_provider_id` (columns are added automatically to older databases on startup; old chats = follow the default). Browser mode: stored in the chat data in IndexedDB.
- On send, it is passed to `/api/chat` as `model` (plus `provider_id` in server mode), overriding the agent / global default; **subagents use the same model**. The model actually used appears in `run_started.model`.

## Embeddings, rerank, web search and automatic memory (server mode)

All of this lives in **⚙️ Settings → 🔌 Model providers** and needs server mode (the database). Keys come only from your own provider / search settings (bring your own key); none are built in.

**Model types.** A provider is one entry; its chat, embedding and rerank models are listed together. Each model has a type (`chat` / `embedding` / `rerank`) and a marker for where the type came from:

| Marker | Source | Meaning |
|---|---|---|
| ✓ detected | `metadata` | The provider's `/models` response said so. Only fields checked against the vendors' docs are used: Cohere `endpoints` (`chat` / `embed` / `rerank`), OpenRouter `architecture.output_modalities` and `endpoints` (`/api/v1/embeddings`, `/api/v1/rerank`), Jina `output_modalities: ["embeddings"]`, Mistral `capabilities.embedding` / `capabilities.completion_chat` |
| ✓ tested | `probe` | 🔍 made a tiny test call: `/embeddings`, then `/rerank`, then `/chat/completions`; the first that answers decides |
| ~ guessed from name | `name` | The id contains `rerank` → rerank, `embed` → embedding (OpenAI's `/models` has no type field, so OpenAI models are always guessed) |
| ~ unknown, assumed chat | `default` | Nothing known |
| ✎ set by you | `user` | Changed in the list or added by hand; fetching models again never overwrites it, and 🔍 only reports what it found |

Models the `/models` list does not return can be added by hand with a type (`＋ Add model`). The chat box model menu only shows chat models.

**Calls.** Embeddings use the OpenAI-compatible `POST {base_url}/embeddings` with `{model, input: [...]}` and read `data[i].embedding` (sorted by `index`). Rerank uses `POST {base_url}/rerank` with `{model, query, documents}` and reads `results[]` (Cohere v2, Jina) or `data[]` (Voyage), each `{index, relevance_score}`; `top_n` / `top_k` is not sent because the name differs between vendors (all of them return every document when it is omitted). For Cohere's rerank the provider base URL must be `https://api.cohere.com/v2`; for Jina, `https://api.jina.ai/v1` (Jina's `/models` ids are listed as `jina-ai/<model>`; the prefix is dropped for `api.jina.ai` because its embeddings / rerank requests use the bare name).

**Memory retrieval.** Pick a **default embedding model** (and optionally a **default rerank model**):
- each memory is embedded when it is saved; older memories (or memories embedded with another model) are embedded the next time memory is searched (at most `KITE_EMBED_LAZY_MAX` per search);
- vectors are stored in the `memory_vectors` table (memory id, model, dimension, float32 BLOB); cosine similarity is computed in Python, so it works the same on local SQLite and Turso / sqld without libSQL vector functions; memories are searched in memory, which is fine for the 2000 memories the server keeps;
- the score is `0.7 × cosine + 0.3 × keyword score`; with a rerank model, the top 20 are reordered by the reranker;
- used by the `memory_search` tool, the memory block in the system prompt, and the search box in the Long-term memory tab;
- no embedding model, or any embedding error (HTTP error, timeout, blocked URL, unexpected response) → the old keyword search, silently (each distinct error is logged once per process). A rerank error keeps the hybrid order.

Browser mode keeps keyword search only (no database to hold vectors) and always searches the web with DuckDuckGo.

**Web search.** `search_web` uses the provider chosen in Settings → 🔎 Web search: **DuckDuckGo** (default, no key), **Tavily** (`POST https://api.tavily.com/search`, `Authorization: Bearer`), **Jina** (`POST https://s.jina.ai/`, `Authorization: Bearer`, `Accept: application/json`, `X-Respond-With: no-content` for snippets only) or **SearXNG** (`GET {base}/search?q=…&format=json`; the instance must allow the json format; an optional key is sent as `Authorization`). The tool's output is the same for every provider: titles, URLs and snippets. Keys are stored in the database like provider keys and the API only ever returns them masked. Requests follow the same SSRF rules as `web_fetch`: no private / loopback / metadata addresses (checked on the IP actually dialled), no redirects; `KITE_ALLOW_PRIVATE_URLS=1` allows a SearXNG on your own network (metadata addresses stay blocked). `KITE_TAVILY_ENDPOINT` / `KITE_JINA_SEARCH_ENDPOINT` point at other endpoints (e.g. `https://eu.s.jina.ai/`).

**Automatic memory** (toggle, **on by default**). After each completed reply (not stopped, not an error, not a plan), the server makes **one extra model call** — with the **memory model** from Settings, or the chat's own model — that reads your last message and the reply and returns lasting facts about you as JSON (at most 3; task details and secrets are excluded). Candidates already in memory are skipped (vector similarity ≥ `KITE_MEMORY_DEDUP_SIM` when an embedding model is set, otherwise same text or 80 % word overlap). New ones are saved like `memory_save` (tagged `auto`) and appear in the chat as "🧠 Remembered automatically". Agents whose tool list has no memory tools are skipped. Any failure is logged and ignored; the chat is never affected.

*Why it runs before the end of the stream:* on function hosts (Enzonic and similar) an instance can be frozen as soon as the response ends, so work started after `stream_end` may never finish. The extraction therefore runs inside the run, after the reply has been streamed and the `done` event sent, and before `stream_end`, with a hard limit of `KITE_AUTO_MEMORY_TIMEOUT` seconds (default 20). The reply is never delayed; the cost is that the run (and the POST) stays open for that one extra call, up to the limit. Pressing ■ Stop during it skips it.

## Streaming and resume after disconnect (v2.2)

Behind a reverse proxy / PaaS, SSE connections may be timed out, buffered, cut off or rewritten by the proxy. Since v2.2, **execution is decoupled from the connection**:

- `POST /api/chat` starts a run. Events are written to an in-memory event log on the server, numbered in order, and sent over SSE with `id: <seq>`. The connection is only a "subscriber".
- If the connection drops before `stream_end`, the frontend automatically continues with `GET /api/runs/{run_id}/events?after=<last seq>` (or the `Last-Event-ID` header), and **every event is processed exactly once**. If two consecutive SSE reconnects receive no events (the proxy buffers the whole stream), it automatically switches to JSON long polling (`?format=json&wait=25`).
- The frontend generates the `run_id` (`run_` + 16 hex characters) before sending, so it can resume even if `run_started` never arrived.
- **Only an explicit ■ Stop stops the run**; closing the tab does not. Reopening the chat automatically reattaches to the running task (server mode learns about it from `active_run` in `/api/sessions/{id}/history`; browser mode remembers the resume point in IndexedDB). Sending another message while the same chat has a running task returns `409`.
- The final reply is saved as usual: written to the database in server mode; written to IndexedDB from `message` events in browser mode. After a resumed run ends, the chat is redrawn from the saved content, guaranteeing it is complete.
- For the old behavior (stop when the last connection drops): `KITE_CANCEL_ON_DISCONNECT=1`.
- Other fixes: the frontend SSE parser buffers chunk by chunk per the spec (`\r\n` / `\n` / `\r` line endings, only a blank line ends an event, half lines and multi-byte characters split across chunks); `Connection: keep-alive` is no longer sent (HTTP/2 forbids hop-by-hop headers); `Cache-Control: no-cache, no-store, no-transform`; password checking is now a pure ASGI middleware (not `BaseHTTPMiddleware`, so streams don't pass through an in-memory queue); `/api/chat` is handled in a thread pool so database calls don't block other streams.

Limits: the event log lives only in the memory of a **single process** (kept for 15 minutes after the run ends). With multiple workers / instances, resume requests must reach the same process (use a single worker, or configure sticky sessions on the proxy). After a server restart, running tasks are lost (in server mode, reloading the page still shows what was already written to the database).

## Workspace folders (v2.4)

The workspace root **holds folders only**; files always live inside folders:

```
workspace/
├── chats/                      ← one folder per chat
│   ├── Weekly report draft·1a2b3c4d/   ← one folder per chat: <chat title>·<last 8 chars of chat id>
│   └── Data cleanup·9f8e7d6c/
├── projects/                   ← shared project folders
│   └── Website redesign/       ← project folder shared across chats (created by you or the agent)
└── uploads/                    ← files uploaded before any chat exists
```

Before v2.9 these folders were named `對話` and `專案` (and `專案/協作` for collaboration rooms). On first use an old workspace is migrated: each old folder is renamed to `chats` / `projects` / `projects/collab` only if it is a real directory and the new name does not exist yet (nothing is merged or overwritten); if renaming fails a symlink is used, and old paths such as `/專案/x` keep resolving. `KITE_LEGACY_DIR_MIGRATION=off` disables the renaming and keeps only path aliasing.

- **Chat folders**: created the first time a chat uses the workspace (sending a message, uploading). They are identified by chat id, so a renamed chat keeps its original folder; deleting a chat does **not** delete its folder.
- **The agent's file tools default to the current chat's folder**: relative paths (`report.md`) resolve against it, and it is also the working directory of `run_shell` / `run_python` (`$KITE_WORKSPACE` is the workspace root). Paths starting with `/` mean the workspace root (e.g. `/projects/Website redesign/a.md`), and you can also use `..` to reach other folders; escape and symlink checks are completely unchanged, and permission modes (Read-only / Smart / root) apply as before. Paths returned by tools are relative inside the chat folder and start with `/` elsewhere; either form can be passed back to tools as-is.
- **Root rule**: creating, uploading or moving ordinary files directly into the root is refused (tools return a clear error suggesting the chat folder; the API returns `400`). Folders can be created in the root. `run_shell` / `run_python` are not checked against this rule (shell commands can write anywhere in the workspace anyway).
- **Old files left in the root before 2.4.0** are not deleted or moved automatically: the file panel puts them in a virtual group, "Old root files", where you can "📦 Move to folder" one at a time or "Move all"; until moved they can still be previewed, edited and downloaded.
- **Projects** (v2.9): a project has a name, description, custom instructions (added to the system prompt of every chat in it) and knowledge files. Each project is backed by `projects/<name>/`, with uploads in `knowledge/` (PDF and Office files are converted to text). Small files go straight into the context (16 KB per file, 48 KB total); larger ones are listed so the agent reads them with `read_file`. Pick a project in the sidebar switcher, start chats inside it, or move a chat with ⋯ → Move to project. API: `/api/projects`, `/api/projects/{id}/files`. Plain folders under `projects/` still work as shared folders.
- **File panel**: lists folders only by default (collapsed); clicking a folder loads its files. The current chat's folder is marked "Current chat". Files can be previewed / edited, downloaded, renamed / moved, and deleted; folders can get new subfolders, be renamed, deleted, or packed with 🗜 "Download as ZIP" (v2.4.3, works in both server and browser mode).
- **Hints when a file isn't found (v2.4.3)**: whenever a file tool reports "does not exist", it includes the workspace path it actually resolved (`resolved_path`) and the path rules; if a path with the same name exists under the workspace root or `/projects/`, it is suggested in `did_you_mean` (e.g. writing `projects/website` in a chat when you meant `/projects/website`). When `run_shell` / `run_python` fail, an `error` is added: a missing command (exit code 127, e.g. the image has no `zip`) is explicitly reported as "not a missing file", with a suggestion to use the built-in tools instead.

## Claude-style agent and UI (v2.7)

Kite now works much like Claude Code / claude.ai:

- **Plan mode** (`📋 Plan` in the mode selector, or `/plan`): the agent can only read and research, then presents a step-by-step plan with `exit_plan_mode`. The plan card has **Approve & run** (switches back to your previous mode, default Smart) and **Keep planning**.
- **Project instructions**: `AGENTS.md`, `CLAUDE.md` or `KITE.md` in the conversation folder or any parent up to the workspace root is added to the system prompt (nearest first, 20 KB per file, 60 KB total).
- **Background shells**: `run_shell` accepts `run_in_background`; read output with `shell_output` (optional regex `filter`) and stop with `kill_shell`. Background shells are stopped when the reply finishes.
- **`read_file`** returns `cat -n` style line numbers (the numbers are not part of the file).
- **Thinking**: reasoning streamed by the model (`reasoning_content`, `reasoning`, thinking blocks) is shown in a collapsible "Thinking" block and never stored in history.
- **Chat UI**: Copy on every message, Edit & resend your messages, Retry the last reply, collapsible tool-call groups, code blocks with language label, highlighting and Copy, light / dark / system theme, chat search and date groups in the sidebar.
- **Artifacts panel** (v2.8): files the agent creates or edits (html, svg, md, csv, json, code, images) appear as chips in the reply and open in a resizable right-side panel (preview / source / edit, copy, download), with a list of this chat's artifacts and earlier versions. Auto-opens during a live run on wide screens.
- **Chat menu** (v2.8): rename, pin / unpin (pinned chats at the top), export as Markdown or JSON (`GET /api/sessions/{id}/export?format=md|json`), delete. On phones the sidebar is a drawer and the artifact panel is full screen.
- **Slash commands**: `/new`, `/clear`, `/compact [focus]`, `/plan`, `/model`, `/help`.
- **Shortcuts**: Enter send, Shift+Enter newline, Esc stop, Ctrl/Cmd+K search chats, Ctrl/Cmd+Shift+O new chat.
- New endpoints: `POST /api/sessions/{id}/truncate` (`{"user_index": n}`), `POST /api/sessions/{id}/compact` (`{"instructions": "..."}`).

## Features

**Preset agents**: Assistant (built in), 💻 Coder, 🔎 Researcher, ✍️ Writer, 📊 Data Analyst, 🌐 Translator, 🗂️ Planner. Each has its own prompt and tool set and can be freely edited or deleted; once deleted they are not added back automatically.

**Reply language and prompt upgrades (v2.11)**: the built-in and preset prompts no longer default to one language. Agents reply in the language the user writes in; the interface language (sent by the web UI as `ui_lang`) is only a fallback when that is unclear, and the Translator translates into your language unless you name a target. Chinese replies follow the user's script, and the script used in Taiwan is always called 「正體中文」. The prompts also cover the newer tools (`read_document`, `download_file`, `multi_edit`, background shells, memory search). On first start, agents that still hold an earlier shipped prompt, name, description or tool list (including the Chinese-only prompts from v2.0 to v2.5) are updated to the new version; every field you edited yourself is left as it is. Browser mode does the same in IndexedDB.

| Feature | Description |
|---|---|
| 💬 Streaming chat | OpenAI-compatible APIs (OpenAI / Mistral / OpenRouter / Groq / Ollama / vLLM…), `stream=true` sends token by token to the browser over SSE; a keepalive is sent every 15 seconds during long tool runs (`KITE_SSE_KEEPALIVE_SEC`), and responses carry `X-Accel-Buffering: no`, `Cache-Control: no-cache, no-transform` to avoid proxy buffering; **automatic resume after disconnect** (see "Streaming and resume after disconnect" above) |
| ⏱ No timeouts | LLM chat requests use `timeout=None`, the agent loop has no overall time limit, and `run_shell` / `run_python` have no timeout by default; interrupt with the **■ Stop button** (it really kills child processes and closes connections). MCP requests are the exception: each request is limited to 60 seconds by default (`KITE_MCP_REQUEST_TIMEOUT_SEC`, 0 = unlimited), so a server that only sends keep-alives can't hang forever |
| 🔁 Agent loop | Up to 30 rounds by default (adjustable up to 500), multiple tool calls in one round **run in parallel**, automatic retries for LLM errors (network errors / 429 / 5xx, exponential backoff), automatic summarization of older content when the chat gets too long |
| 🔧 Built-in tools | See the table below; every tool call in the chat is a collapsible card: icon, name, a one-line argument summary (URL / path / command), status (spinner while running / done / failed) and duration; expanded, it shows the full arguments and result (syntax highlighting, long content truncated with "Show all", copy button, terminal styling for shell output), and generated files open directly in the preview panel; consecutive tool calls are grouped automatically |
| 🧩 Skills | `SKILL.md` format (front matter `name` / `description` + body); only names and descriptions go into the system prompt, and the agent fetches the full text with `load_skill`; upload a `.md` or a `.zip` (a folder containing SKILL.md; bundled text files are included too); the `data/skills/` and `skills/` folders are imported automatically on startup |
| 🔗 Remote MCP | Both Streamable HTTP and SSE transports (auto-detected); the form only needs a name, URL and type, plus "Requires authentication" with a pasted token when needed; custom headers are optional (see "Remote MCP setup"); tools are exposed as `mcp__<server>__<tool>`; **stdio is not supported**; includes "Test connection" |
| 📝 To-do list | The agent maintains a plan with `todo_write`, shown live in the right panel and injected into the system prompt |
| 🧠 Long-term memory | `memory_save` / `memory_search` / `memory_delete`; relevant memories are injected into the system prompt automatically and can be managed in the settings panel; server mode: search by meaning with an embedding model (+ optional rerank) and **automatic memory** after each reply (see "Embeddings, rerank, web search and automatic memory") |
| 🤖 Subagents | `spawn_subagent` hands a subtask to another agent (its own tool loop), up to 2 levels deep by default |
| 📁 Files | Upload from the UI (📎, drag and drop, paste) into **the current chat's folder** (see "Workspace folders"); files in the right panel, file links in the chat, and files on tool cards can all be **previewed and edited in the page** (see "Online preview and editing"), and downloading is still available |
| 🤖 Multiple agents | Each with its own system prompt, temperature, max tokens, max rounds, **available-tools checkboxes** (including MCP servers), and default permission mode |
| 🛡 Permission modes | Choose 👁 Read-only / 🧠 Smart / ⚡ root per chat; Smart mode only shows an approval card in the chat for high-risk operations (see "Permission modes") |

### Built-in tools

| Tool | Description |
|---|---|
| `search_web` | Web search: DuckDuckGo (no key needed) by default; server mode can use Tavily, Jina or SearXNG instead |
| `web_fetch` | Fetches a web page and turns it into readable plain text (strips nav bars / footers / scripts, adds the meta description, converts links to absolute URLs; extracts text from PDFs; reads long pages in chunks with `start_char`), with SSRF protection |
| `http_request` | Arbitrary HTTP requests (calling public APIs), with SSRF protection |
| `calculator` | Safe AST calculator |
| `list_files` / `read_file` / `write_file` | Workspace files (relative paths resolve against the chat folder; guarded against `..` and symlink escapes); `write_file` returns a download link |
| `edit_file` | Exact string replacement (must be unique, or use `replace_all`) |
| `multi_edit` | Several replacements in one file at once; if any one fails, the file is left unchanged (v2.4) |
| `insert_lines` | Inserts content before a given line (`line=0` appends at the end) (v2.4) |
| `delete_file` / `move_file` / `copy_file` | Delete / move, rename / copy files or folders (`copy_file` v2.4; symlinks are copied as links) |
| `make_dir` | Creates a folder (v2.4) |
| `file_info` | Size, modification time, MIME type, line count, SHA-256; for folders, file count and total size (v2.4, available in read-only mode) |
| `read_document` | Extracts plain text from `.docx` / `.xlsx` / `.pptx` / `.odt` / `.ods` / `.odp` (Python standard library only); `.pdf` uses `pypdf` (in requirements since v2.4.1; scanned-image PDFs have no text, password-protected PDFs can't be read) (v2.4, available in read-only mode) |
| `download_file` | URL → workspace (saved to the chat folder by default), SSRF check on every redirect, aborts without leaving a file once it exceeds `KITE_DOWNLOAD_MAX_MB` (v2.4) |
| `glob_files` / `grep_files` | Find files by wildcard, search contents by regular expression |
| `zip_files` | Packs files / folders into a `.zip` (pure Python `zipfile`, **no system `zip` command needed**); keeps folder structure, file names always UTF-8, automatically skips the output file itself and temp files, excludes symlinks pointing outside the workspace; outputs to the current chat folder by default and cannot output to the workspace root; total size limit `KITE_ZIP_MAX_MB` (v2.4.3) |
| `unzip_file` | Extracts a `.zip` (by default into a same-named folder next to the archive); archives containing entries with `..`, absolute paths or drive letters (zip-slip) are rejected entirely, symlinks are skipped, size / count limits apply, same-named files need `overwrite=true`; Windows Chinese archives (Big5 / GBK file names) are detected automatically (v2.4.3) |
| `run_shell` / `run_python` | Run in the workspace (cwd = current chat folder), output truncated in the middle (head and tail kept), no timeout by default (optional `timeout` argument), the Stop button kills the whole process group |
| `todo_write` | To-do list |
| `memory_save` / `memory_search` / `memory_delete` | Long-term memory (`memory_search`: vectors + keywords when an embedding model is set, keywords otherwise) |
| `load_skill` | Loads a skill's full text or a bundled file |
| `spawn_subagent` | Subagent |
| `mcp__*` | Tools from remote MCP servers (dynamic) |

## 📄 Online preview and editing

Clicking a file name in the right panel, an `/api/files/…` link in the chat, or the file row on a tool card (`write_file` / `edit_file` etc.) opens an in-page viewer instead of downloading directly (Ctrl / ⌘ / Shift-click, or ⬇, still downloads).

| Type | Preview |
|---|---|
| Code / plain text | Syntax highlighting (Python, JS/TS, JSON, HTML/XML, CSS, Shell, SQL, YAML/TOML, Go/Rust/Java/C family…) + line numbers, toggleable word wrap; no highlighting above 300KB |
| Markdown | Rendered (headings, lists, task checkboxes, tables, blockquotes, code blocks, images), toggleable source view; images with relative workspace paths are shown and relative links open in the viewer |
| HTML | Rendered in a **sandboxed iframe** (`sandbox="allow-scripts"`, **without** `allow-same-origin`), scripts can be turned off; plus a source tab |
| SVG | Placed in an `<img>` as a `data:` URL (scripts don't run) + source |
| Images / PDF / audio / video | The browser's built-in viewers and players |
| CSV / TSV | Table (up to 2000 rows, 200 columns) + source |
| JSON | Formatted (with a notice if parsing fails) + source |
| Other binary / non-UTF-8 | File info and a download button |

**Editing**: UTF-8 text files (≤ `KITE_EDIT_MAX_MB`) can be edited in the "✏️ Edit" tab using the built-in lightweight editor (textarea + line numbers, no CDN, works offline; Tab / Shift+Tab to indent); Ctrl/⌘+S saves. Closing, switching files or leaving the page with unsaved changes asks for confirmation first. The original file's CRLF line endings and UTF-8 BOM are preserved. You can also create text files (＋ in the panel), rename / move, and delete.

**Concurrent edits**: saving sends the `etag` (content SHA-256) from when the file was read. If the agent or another tab changed the file while you were editing, the server returns `409` and the viewer lets you choose "Reload (discard my changes)" or "Overwrite with my version". When the agent changes a file you have open, it reloads automatically if you have no unsaved changes, and notifies you if you do.

**Security**:
- Paths always go through the same checks as the tools (blocking `..`, absolute paths, symlink escapes), and login is required (cookie or `Authorization: Bearer`).
- Same switches as uploads: server mode uses the shared workspace; browser mode with a password uses that browser's workspace (requires `client_id`); **in browser mode without a password, the preview / edit APIs return `403`, just like uploads** (server-side file features are disabled).
- Downloads are always `Content-Disposition: attachment`; `?inline=1` only lets raster images, PDF, audio and video use their real MIME type, while HTML, SVG, JS etc. are always sent as `text/plain`; all file responses carry `X-Content-Type-Options: nosniff`, and everything except PDF also gets `Content-Security-Policy: sandbox` (so even opened directly in a tab it is an opaque origin and cannot run scripts).
- Permission modes (Read-only / Smart / root) only restrict the agent's tools; your manual edits in the viewer are not affected by the chat's permission mode.
- Limits: HTML previews run in a separate opaque origin, so relative-path images / CSS / JS don't load (external URLs do); PDF has no CSP sandbox so that Chrome's built-in viewer can display it.

## Remote MCP setup (v2.4.4)

Settings → 🔗 MCP → ＋ Add; the fields match other agents:

| Field | Description |
|---|---|
| Name | Tools will be called `mcp__<name>__<tool>` |
| URL | e.g. `https://example.com/mcp`; leading/trailing spaces and zero-width characters are removed automatically, and a trailing slash is kept exactly as you typed it |
| Type | Auto (default) / Streamable HTTP / SSE (legacy) |
| Requires authentication + Token | When ticked, paste a token and Kite sends `Authorization: Bearer <token>` automatically; pasting `Bearer xxx` or the whole line `Authorization: Bearer xxx` still sends only one Bearer. When editing, an empty Token keeps the existing token; unticking removes it |
| Custom headers (optional) | Tucked into the advanced section; usually not needed. One `Key: Value` per line (full-width colons accepted) or JSON; names are de-duplicated case-insensitively, empty values aren't sent, and quotes / BOM / newlines are stripped. `User-Agent` can override the default UA (`Content-Type` / `Accept` are fixed by Kite, same as the official SDK) |
| Trust read-only hints | Off by default. When off, this server's `readOnlyHint` tools need your approval every time in "👁 Read-only" mode; only turn it on if you trust this server (v2.4.4) |
| Import skills | Off by default. Imports the skills this server offers (MCP Skills extension) as `<server>:<skill>`; see "Skills from MCP servers" (v2.10) |

Connection behavior:

- **Request format**: the same as the official MCP TypeScript SDK — HTTP/1.1 `POST`, `Content-Type: application/json`, `Accept: application/json, text/event-stream`, with `Content-Length` (no chunked encoding); `initialize` proposes protocol version `2025-11-25` and does **not** send `Mcp-Session-Id` / `MCP-Protocol-Version`; only later requests send the session and the negotiated version. The User-Agent is `Kite-Agent/<version> (MCP client)` (not httpx's default `python-httpx/x`).
- **Protocol versions**: accepts server replies of `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`; any other version aborts the connection with a clear error.
- **Redirects**: handled by Kite itself. 307 / 308 resend with the original method; an MCP POST that hits 301 / 302 / 303 is also **re-POSTed** to the new location rather than silently turned into a GET; every redirect target goes through the SSRF check. Only after a valid MCP response (JSON-RPC or SSE) is received do later requests switch to the final URL; a redirect to a 200 HTML page is reported as an error and not adopted.
- **Connection security** (v2.4.4):
  - **Cross-origin redirects are refused by default**: origin = scheme + host + port (`127.0.0.1` → `localhost` counts as a different origin; the only exception is an upgrade from `http:80` → `https:443` on the same host). The token and all custom headers are only sent to the original origin, and the message endpoint specified by a legacy SSE server must be same-origin too. Setting `KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT=1` follows cross-origin redirects, but **never sends** `Authorization` or any custom header (e.g. `X-Api-Key`) to the new origin.
  - **No environment proxy**: `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` are ignored by default (Python httpx reads these variables by default, while the Node MCP client does not; if your hosting platform sets them, Kite's MCP requests would be sent through the platform's proxy). If you really need a proxy, set `KITE_MCP_USE_ENV_PROXY=1`.
  - **Pinned IP (against DNS rebinding)**: each connection resolves DNS only once, checks the resolved IP first (cloud metadata is always blocked; open browser mode also blocks private networks), then connects directly to that IP; the TLS SNI and the `Host` header still use the original host name, so certificate validation and virtual-host routing on Google front ends / CDNs are unaffected. The same applies to every redirect to a new host. (With `KITE_MCP_USE_ENV_PROXY=1`, the proxy resolves host names and the IP cannot be pinned.)
- **Time limits**: each request is limited to `KITE_MCP_REQUEST_TIMEOUT_SEC` seconds (default 60; 0 = unlimited, Stop button only), and it also times out when SSE only sends keep-alives or the response id never matches; "Test connection" is limited to 30 seconds overall and never ties up a server thread.
- **Streaming**: replies to `ping` sent by the server inside SSE; sends `notifications/cancelled` on Stop or timeout; if SSE drops before the response arrives and there is an event id, resumes with `GET` + `Last-Event-ID` (up to 5 times). JSON-RPC ids returned as strings (`"1"`) still match.
- **Retries**: reconnects and retries once only when the server can't be reached / closed the connection, or the session expired (404); 401 / 403, JSON-RPC errors from the server, and timeouts are not retried.
- **Tool list**: up to 50 pages; beyond that (or when the server returns the same cursor again) you get a "tool list truncated" notice; tools are cached for 5 minutes, up to 64 configurations (LRU).
- **Auto type**: first initializes with POST (Streamable HTTP); only a 400 / 404 / 405 / 406 falls back to legacy SSE (GET). 401 / 403 and the like do not fall back. If both fail, the error message lists both attempts.
- **Error messages and "Diagnostics"**: show the failing method, URL (query hidden) and status code; HTML error pages are converted to plain text. Below the Test connection result is an expandable "Diagnostics" section: for every HTTP round trip, the method, URL, HTTP version, status code, the address actually connected to, whether a proxy was used, which proxy environment variables were detected (names only), key response headers (`via`, `server`, `www-authenticate`…), and the names of the headers sent (values masked). If you see Google front end's `403 … Your client does not have permission to get URL /mcp`, the request was blocked at the front end and never reached the MCP server program; check "a proxy was actually used for this request" and the connection address in Diagnostics first.
- **Compatibility**: an `Authorization` stored in `headers` by older versions still works; when editing it shows as "Requires authentication" ticked, with the token masked. Server mode (database) and browser mode (IndexedDB) follow the same rules.
## MCP authorization (OAuth, server mode)

For MCP servers that use OAuth (they answer `401` with `WWW-Authenticate: Bearer resource_metadata=…`), press **🔐 Connect** under the server in Settings → 🔗 MCP. A window opens at the provider's sign-in / consent page; after you approve, it returns to Kite, closes itself, and the server shows **OAuth: connected**. **Reconnect** starts over (e.g. after the provider revoked access); **Disconnect** deletes the stored tokens. Static tokens / custom headers keep working as before; when a server is connected with OAuth, its OAuth token is sent instead of a static `Authorization`.

Implemented after the MCP authorization specification (revision `2026-07-28`, https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization):

- **Discovery**: the `resource_metadata` URL from the 401's `WWW-Authenticate`, else the well-known URIs (`/.well-known/oauth-protected-resource/<path>`, then the root) — RFC 9728; its `resource` must match the resource it was requested for. Authorization server metadata from the first `authorization_servers` entry, trying RFC 8414 and OpenID Connect discovery in the spec's order; the document's `issuer` must be identical to the issuer used.
- **PKCE**: S256 only; if the metadata lacks `S256` in `code_challenge_methods_supported`, Kite refuses to continue (as the spec requires).
- **Client registration**, in the spec's priority order: a client ID / secret you entered → Client ID Metadata Document (when the authorization server sets `client_id_metadata_document_supported` and Kite has an https public URL; Kite serves the document at `/api/mcp/oauth/client-metadata.json`) → Dynamic Client Registration (RFC 7591; deprecated by the spec but kept for compatibility) → otherwise Kite asks you for a client ID / secret registered with the provider and shows the redirect URI to register. Credentials are bound to the authorization server's issuer and are not reused for another one.
- **Authorization request**: `response_type=code`, `code_challenge` (S256), `state`, `resource` (the MCP server's canonical URI, RFC 8707; also sent in every token request), `scope` from the `WWW-Authenticate` challenge, else the resource metadata's `scopes_supported` (plus `offline_access` when the authorization server lists it, to get a refresh token).
- **Callback**: `/api/mcp/oauth/callback` (no login needed: the browser arrives from another site; it is protected by the single-use `state`, valid 10 minutes). The `iss` parameter is checked against the recorded issuer (RFC 9207) before the code is sent anywhere.
- **Redirect URI** = public base URL + `/api/mcp/oauth/callback`. The base URL is `KITE_PUBLIC_URL` if set, otherwise built from `X-Forwarded-Proto` / `X-Forwarded-Host` (Enzonic, Pxxl and most proxies send these), otherwise the request URL. It must be https (or localhost). If the provider shows a redirect-URI error, set `KITE_PUBLIC_URL` to the exact https address you open Kite with.
- **Storage**: client registration, `state`, PKCE verifier and tokens live in the database (`mcp_oauth`, `mcp_oauth_pending`), so the callback may land on any instance (function hosts, several instances). Tokens are never sent to the browser; the settings UI only sees the status, issuer, scope and expiry.
- **Refresh**: a token expiring within 60 seconds is refreshed before use, and a `401` from the MCP server triggers one refresh and a retry. When two instances refresh at once (refresh-token rotation), the loser uses the token the winner stored. If refreshing fails (revoked), the server shows **OAuth: reconnect needed** and tool calls report it.
- **Security**: every discovered URL (metadata, token and registration endpoints) goes through the SSRF checks (cloud metadata always blocked; a public MCP server cannot point Kite at private addresses), is fetched without following redirects over the pinned-IP transport, and authorization server endpoints must be https (http only for private / loopback hosts, for local testing). Changing a server's URL or deleting the server drops its tokens.
- **Not implemented**: step-up authorization on `403 insufficient_scope` (press Reconnect), `private_key_jwt` client authentication.
- **Browser mode**: not supported (there is no database to keep tokens, `state` and the PKCE verifier on the server, and tokens must not live in the page). Use a static token there.

## Skills from MCP servers (v2.10)

Kite's MCP client can import the skills an external MCP server offers through the [MCP Skills extension](https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx) (`io.modelcontextprotocol/skills`; generally available in Claude Code 2.1.353). Kite's own `/mcp/hub` serves this extension, so one Kite instance can use another instance's skills.

- **Opt-in per server**: Settings → 🔗 MCP → edit a server → tick **Import skills** (off by default, also for servers added before v2.10). `KITE_MCP_SKILLS=off` turns the feature off everywhere.
- **Discovery**: Kite looks for the extension in the server's capabilities (`capabilities.extensions["io.modelcontextprotocol/skills"]`) and only then calls `skills/list`, following `nextCursor` (up to 50 pages, up to `KITE_MCP_SKILLS_MAX_PER_SERVER` skills per server). Servers without the extension, or answering `-32601 Method not found`, are ignored quietly.
- **Names**: `<server>:<skill>` (as in Claude Code; characters other than letters, digits, `_` and `-` in the server name become `_`). Two skills with the same name on one server are shown by their full path (`docs:acme/billing/refunds`). The colon keeps them apart from local skills, which they can never shadow.
- **Validation**: each entry is checked with the Agent Skills rules in non-strict mode. Entries with an invalid name, no description, a URI whose last segment differs from the name, a bad or missing file manifest, `"resources": "dynamic"` (no digests to verify), more than 512 files / 16 MiB, or a `SKILL.md` larger than `KITE_MCP_SKILL_MAX_BYTES` are skipped with a warning (shown once as a chat notice and in the Skills tab); minor problems (e.g. an overlong `compatibility`) are kept as warnings.
- **Lazy loading**: only the name and description go into the system prompt, tagged with the server. When the agent calls `load_skill("<server>:<skill>")`, Kite calls `skills/get` for a fresh entry, reads `SKILL.md` with `resources/read`, checks its size and sha256 digest against the entry and compares its frontmatter field by field; any mismatch means the content is not used. `load_skill(name, file=...)` reads one supporting file the same way, only if it is listed in the entry and within the size cap.
- **Caching**: listings are cached per server for the shorter of the server's `ttlMs` and `KITE_MCP_SKILLS_TTL_SEC`, and dropped on reconnect, on `notifications/skills/list_changed` or `notifications/resources/list_changed`, and when the server's settings change. Verified file content is cached in memory only (keyed by digest, re-hashed on every use) and is removed when the server is deleted.
- **Safety**: skill content is treated as untrusted. It is tagged with its server when it enters the model's context, never written to disk or to a local skills folder (so nothing it bundles can be executed from there), `allowed-tools` is ignored (reported as `allowed_tools_ignored`), and resource reads only go to the skill's own server. In 🧠 Smart mode, `run_shell` / `run_python` need your approval while an MCP-served skill is in use in the chat (category `mcp-skill-exec`, which "allow for this chat" can remember); ⚡ root keeps its never-ask behavior.
- **UI and API**: the Skills tab has a read-only "Skills from MCP servers" section with a server badge; "Test connection" also reports how many skills a server offers. `GET /api/skills` (server mode) includes them in `skills` with `source: "mcp"`, `server`, `read_only: true` (`?mcp=0` skips contacting servers, `?refresh=1` re-lists), plus a per-server `mcp_skills` status; `PATCH` / `DELETE` on them return 400.

Differences from the spec / Claude Code, by design: Kite declines `"dynamic"` skills (the spec allows this), caps `SKILL.md` and supporting files at 64 KB by default (the spec's 16 MiB per skill is the most a host must accept; raise `KITE_MCP_SKILL_MAX_BYTES` if needed), has no per-skill approval prompt (the per-server toggle is the approval), and also accepts the extension under `capabilities.experimental`. `notifications/skills/list_changed` is not defined by the spec; Kite honors it if a server sends it, and also re-lists on `notifications/resources/list_changed`. Kite's client still negotiates protocol `2025-11-25` and reads the capability from `initialize`; the spec text targets `2026-07-28` with `server/discover`.

## 🤝 Collaboration console (multi-agent collaboration, v2.5)

URL `/console` (🤝 at the bottom left of the sidebar). Bring several agents into one **room** to discuss, @mention each other, and split up **tasks**. Members can be local agents, **other Kite instances deployed from the same project**, any **A2A** / **OpenAI-compatible** / Webhook endpoint, or **external agents** that join on their own with a token (Claude Code, Cursor, opencode, another Kite… via MCP or REST).

> Requires server mode: Turso (`DATABASE_URL`) or local SQLite (`KITE_LOCAL_DB=1`; for Docker / self-hosting, mount `DATA_DIR`), plus `KITE_PASSWORD`. The console is disabled in browser mode.
>
> Upgrading needs no manual migration: the `hub_peers`, `hub_rooms`, `hub_members`, `hub_messages` and `hub_tasks` tables are created automatically on startup (skipped if they already exist).

### Room chat

| Speaking mode | Behavior |
|---|---|
| Mention `mention` (default) | Agents reply only when `@name`d; `@all` / `@所有人` makes everyone reply; a room with only one agent replies automatically |
| Round robin `roundrobin` | For every message, all agents speak in turn, and later ones see earlier replies |
| Parallel `parallel` | All agents answer independently at the same time |
| Moderated `moderated` | The moderator (a local agent) picks the next speaker each round until it decides END |

- In every mode, an `@name` in an agent's reply makes the named agent speak next, creating agent-to-agent conversation; **each message allows at most N agent turns** (room setting `max_turns`, default 6) to prevent endless mutual mentions. An agent with nothing to add replies `[PASS]`, which is not shown.
- Each member can have a "role / responsibilities" (added to its prompt); local members can have a permission mode within the room. High-risk operations in Smart mode pop up approval cards live in the console.
- Local members see the room's recent messages (`KITE_HUB_CONTEXT_MSGS`) and share one workspace folder: `/projects/collab/<room>·<id>`.
- The agent currently speaking streams live (text, tool calls); ■ Stop interrupts the current turn and clears the queue.

### Task assignment

- Create tasks in "📋 Tasks" and assign them to members: tasks assigned to an agent **run automatically**, and results are posted back to the room when done; you can set prerequisite tasks (`depends_on`), which must finish first (if a prerequisite fails, dependents fail too); tasks can be cancelled / retried / completed manually.
- Unassigned = **open task**, which external agents can claim and report back on (complete).
- 🎯 **Goal breakdown**: a coordinator (a local agent) splits a goal into 2–8 subtasks, assigns them by member expertise in the right order, and once all are done, compiles the final result and posts it to the room.
- The number of concurrently running tasks is capped by `KITE_HUB_TASK_WORKERS` (default 4). Tasks running when the server restarts are marked failed and can be retried.

### Agents collaborate too (hub_* tools)

In server mode agents get 5 more tools (also usable in ordinary chats; enabled on the preset agents Assistant, Coder, Researcher and Planner):

| Tool | Description |
|---|---|
| `hub_agents` | Lists who can be worked with: local agents, peers (`agent@peer`), rooms and members |
| `hub_ask` | Hands a question to another agent (local / room member / another instance) and waits for its reply |
| `hub_post` | Posts in a room (with @mentions) |
| `hub_create_task` | Creates and assigns a task; `wait=true` waits for the result |
| `hub_tasks` | Shows tasks and results |

Call chains have a depth limit (`KITE_HUB_MAX_DEPTH`, default 3, also propagated across instances) to avoid infinite loops where A asks B and B asks A. Since v2.9.1 this also holds when an agent reaches another Kite's `/mcp/hub` as an ordinary MCP server: Kite's MCP client sends `X-Kite-Hub-Depth` (this run's hub depth + 1) on every MCP request, so the remote `KITE_HUB_MAX_DEPTH` applies. Other MCP servers simply ignore the header.

### Connecting other instances deployed from the same project

Taking "A connects to B" as an example (A calls B's agents):

1. **Only B, the one being connected to,** needs `KITE_HUB_TOKEN` (the interconnect secret); A doesn't. Setting `KITE_HUB_NAME` (display name) on both is recommended.
2. In A's console, bottom left "Peers ＋": choose type "Kite instance", enter B's URL and **B's** `KITE_HUB_TOKEN` as the token → Test connection lists B's agents.
3. Add "some agent @ B" under the room's "Members", or let an agent use `hub_ask` directly in a chat (`Coder@B`).

For two-way interconnection (B can also call A), A must also set its own `KITE_HUB_TOKEN`, and B needs a peer pointing at A. Using different values on the two is recommended, so a leaked secret on one doesn't affect the other.

When called, B runs with `KITE_HUB_INBOUND_MODE` (default smart); since nobody can approve in real time, **high-risk operations in Smart mode are always denied automatically**. `KITE_HUB_AGENTS` can restrict which agents may be called remotely. Calls use "create job + long poll" (`/api/hub/v1/invoke` → `/api/hub/v1/jobs/{id}?wait=20`), so long tasks aren't cut off by reverse-proxy timeouts.

`docker-compose.yml` includes an example of two interconnected instances (the `kite-b` service, commented out by default).

### Letting external agents join

`/mcp/hub`, `/api/hub/v1/room` and `/a2a` are all **services provided by your Kite instance**; the external agent is the client. The flow:

1. Under the room's "Members", add an "External agent"; the system generates a **member token** and an MCP config (the token is shown only this once).
2. You give the URL and token to the other party; they add `<your URL>/mcp/hub` as a remote MCP server (or call REST).
3. A member token can only access that one room; `KITE_HUB_TOKEN` is not needed. To revoke, remove the member from the room, or regenerate the token (the old one stops working immediately).

> Behind a reverse proxy, a custom domain or Docker port mapping, set `KITE_PUBLIC_URL` (e.g. `https://kite.example.com`); otherwise the generated MCP / REST / A2A links may use an internal address.

| Method | How to connect |
|---|---|
| **MCP** (recommended) | Members → add "External agent", copy the generated token and MCP config. Endpoint `/mcp/hub` (Streamable HTTP, JSON responses), header `Authorization: Bearer <member token>`. Tools: `hub_room_info`, `hub_read_messages` (`after` + `wait` long polling), `hub_post_message`, `hub_list_tasks`, `hub_create_task`, `hub_claim_task`, `hub_complete_task`. Claude Code: `claude mcp add --transport http kite-hub <URL>/mcp/hub --header "Authorization: Bearer <Token>"`. Another Kite can also add it as a remote MCP server. It also serves skills through the MCP Skills extension (see below). |
| **REST** | `GET /api/hub/v1/room`, `GET /api/hub/v1/room/messages?after=&wait=&only_mentions=`, `POST /api/hub/v1/room/messages`, `GET/POST /api/hub/v1/room/tasks`, `POST /api/hub/v1/room/tasks/{id}/claim`, `/complete` (same member token). External members can set a webhook to be notified when mentioned (`notify_url`). |
| **A2A** | This instance is an A2A server: `/.well-known/agent-card.json`, JSON-RPC `/a2a` (`message/send`, `tasks/get`, `tasks/cancel`; `metadata.agent` selects the agent), Bearer `KITE_HUB_TOKEN`. Other people's A2A agents can also be added as "peers". |
| **OpenAI-compatible / Webhook** | Add any Chat Completions endpoint or your own HTTP service as a "peer" and it can be a room member (POST `{message, instructions, sender, room}`, reply `{"reply": "..."}`). |

Calling `/mcp/hub` with `KITE_HUB_TOKEN` gives instance-level tools (`hub_list_agents`, `hub_ask_agent`, `hub_list_rooms`, plus the room tools with a `room_id`).

Member tokens are shown only once at creation, and the database stores only a hash; peer tokens are always masked in API responses.

### MCP Skills extension (`/mcp/hub`)

`/mcp/hub` implements the [MCP Skills extension](https://github.com/modelcontextprotocol/ext-skills/blob/main/specification/beta/skills.mdx) (Beta), so external agents can fetch this Kite instance's skills directly over MCP:

- `initialize` declares the capability `resources` and the extension `io.modelcontextprotocol/skills` (`directoryRead: true`).
- Implemented methods: `skills/list`, `skills/get`, `resources/list`, `resources/read`, `resources/directory/read`, `server/discover`.
- Each enabled skill is served as `skill://<name>/SKILL.md` together with its supporting files; every resource carries a sha256 digest and its size.
- `SKILL.md` is rebuilt from the stored name / description / body, so the frontmatter in the listing always matches the file content.
- Only skills whose name follows the Agent Skills naming rule (lowercase a-z, 0-9, hyphens, max 64 characters) and that have a description are served; disabled skills are hidden.
- Available to member tokens and the instance token (`KITE_HUB_TOKEN`).
- Set `KITE_HUB_SKILLS=off` to stop serving skills over `/mcp/hub` (on by default).

**Permission boundary**: a callee never gets more permission than its caller — runs triggered by an agent via `hub_ask` / `hub_create_task` / `hub_post` are capped at that agent's own permission mode; speaking chains and tasks triggered by external agents (member token / instance token) are capped at `KITE_HUB_INBOUND_MODE`, and tasks can only be assigned to room members (the room can't be used to call arbitrary local agents or peers).

**Root members** (v2.9.1): a local agent run by the hub (room member, task, `hub_ask_agent`, inbound call) whose own setting is root (the member's permission mode or the agent's default) is capped at **Smart** by default, because root skips every approval and nobody may be watching a hub run. The run log shows a notice when this happens. Set `KITE_HUB_ALLOW_ROOT=1` to allow root members. `KITE_HUB_INBOUND_MODE=root` is itself an explicit admin choice and still applies to inbound calls.

## Quick start (local)

```bash
pip install -r requirements.txt
python web.py                          # http://localhost:8000 (browser mode)
```

Open the page → **⚙️** at the bottom left → "Model providers":

1. **＋ Add provider** → name, API base URL (e.g. `https://api.openai.com/v1`), API key
2. **🧪 Test connection**
3. **📥 Fetch models** → filter → click a model and **Set as default**

To use the file / shell / python tools in browser mode, start with a password:

```bash
KITE_PASSWORD=any-password-you-like python web.py
```

For a local Ollama (`http://localhost:11434/v1`): with a password set it works directly; without one, add `KITE_ALLOW_PRIVATE_URLS=1`.

Run the tests (no keys needed, no external services; the LLM and MCP use local fake servers):

```bash
python test_smoke.py
```

## Deployment (Pxxl / Pterodactyl panel / Docker)

- **Pxxl (Python buildpack)**: start command `python web.py`, port from the `PORT` environment variable. Server mode is recommended:
  ```
  DATABASE_URL=https://<db>.turso.io
  TURSO_AUTH_TOKEN=<token>
  KITE_PASSWORD=<password>
  ```
  Or set only `KITE_PASSWORD` (browser mode; the server stores no data).
- **Docker**: `docker compose up -d --build`, map just one port (e.g. `8000:8000`), optionally mount `./data:/data`.
- **Health check**: `GET /api/health` (no password, returns 200 JSON).

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `PORT` / `HOST` | `8000` / `0.0.0.0` | Listening port and address |
| `DATABASE_URL` / `TURSO_AUTH_TOKEN` | empty | Set = server mode (Turso HTTP API, no libsql needed) |
| `KITE_PASSWORD` | empty | Login password (required in server mode; password only, no username; the login cookie lasts 30 days) |
| `KITE_DISABLE_SHELL` | empty | `1` = disable `run_shell`, `run_python` |
| `KITE_DISABLE_TOOLS` | empty | Comma-separated tool names (wildcards allowed), all disabled |
| `KITE_ALLOW_PRIVATE_URLS` | empty | `1` = let LLM / MCP connect to private networks even in open browser mode; also lets the SearXNG / search endpoints be on a private network (metadata addresses always blocked) |
| `KITE_PUBLIC_URL` | empty | Public https address of Kite (e.g. `https://kite.example.com`), used for the MCP OAuth redirect URI and client metadata; empty = from `X-Forwarded-Proto` / `X-Forwarded-Host`, else the request URL |
| `KITE_AUTO_MEMORY_TIMEOUT` | `20` | Hard limit (seconds) for the automatic-memory call after a reply (runs before `stream_end`) |
| `KITE_MEMORY_DEDUP_SIM` | `0.9` | Cosine similarity at or above which an automatic memory counts as already saved |
| `KITE_EMBED_TIMEOUT` | `15` | Timeout (seconds) for each embedding / rerank call during memory search |
| `KITE_EMBED_LAZY_MAX` | `256` | Most memories without a vector embedded during one search |
| `KITE_TAVILY_ENDPOINT` | `https://api.tavily.com/search` | Tavily search endpoint |
| `KITE_JINA_SEARCH_ENDPOINT` | `https://s.jina.ai/` | Jina search endpoint (e.g. `https://eu.s.jina.ai/`) |
| `KITE_MCP_REQUEST_TIMEOUT_SEC` | `60` | Overall time limit for each MCP request (seconds); `0` = unlimited |
| `KITE_MCP_USE_ENV_PROXY` | empty | `1` = MCP connections use the `HTTP(S)_PROXY` / `ALL_PROXY` environment variables (direct connection by default) |
| `KITE_MCP_ALLOW_CROSS_ORIGIN_REDIRECT` | empty | `1` = follow cross-origin redirects, without sending the token / custom headers to the new origin (refused by default) |
| `KITE_MCP_SKILLS` | on | `off` = never import skills from MCP servers, whatever the per-server "Import skills" toggle says |
| `KITE_MCP_SKILL_MAX_BYTES` | `65536` | Largest `SKILL.md` / supporting file read from an MCP server (bytes); bigger skills are skipped, bigger files refused |
| `KITE_MCP_SKILLS_TTL_SEC` | `300` | Longest a server's skill list is cached (seconds; the server's `ttlMs` wins when shorter; `0` = no cache) |
| `KITE_MCP_SKILLS_MAX_PER_SERVER` | `100` | Skills imported per MCP server |
| `KITE_CONTEXT_CHARS` | `120000` | Context character budget; summarizes beyond it |
| `KITE_LLM_RETRIES` / `KITE_LLM_RETRY_DELAY` | `3` / `1` | LLM retry count / initial wait in seconds |
| `KITE_SUBAGENT_DEPTH` | `2` | Maximum subagent depth |
| `KITE_TOOL_WORKERS` | `8` | Maximum number of parallel tools |
| `KITE_TOOL_OUTPUT_CHARS` | `20000` | Tool result character limit |
| `KITE_UPLOAD_MAX_MB` | `50` | Upload size limit |
| `KITE_DOWNLOAD_MAX_MB` | `50` | `download_file` size limit |
| `KITE_ZIP_MAX_MB` | `200` | Total content size limit for `zip_files` / `unzip_file` / folder "Download as ZIP" (extraction counts bytes actually extracted) |
| `KITE_ZIP_MAX_FILES` | `20000` | Same as above, file count limit |
| `KITE_PREVIEW_MAX_MB` | `2` | Text read limit for online preview (beyond it only the beginning is shown with a notice, and online editing is unavailable) |
| `KITE_EDIT_MAX_MB` | `2` | File size limit for online editing / saving |
| `KITE_WORKSPACE_TTL_HOURS` | `24` | How long browser-mode temporary workspaces are kept (hours) |
| `KITE_SSE_KEEPALIVE_SEC` | `15` | Interval (seconds) for keepalive comments on idle SSE; lower it if your proxy's idle timeout is short |
| `KITE_ORPHAN_APPROVAL_SEC` | `600` | Stuck waiting for approval with no client connected for this many seconds → treated as denied and stopped |
| `KITE_CANCEL_ON_DISCONNECT` | empty | `1` = old behavior: stop the run when the last SSE connection drops (not recommended, breaks resume) |
| `DATA_DIR` | `./data` | `data/skills` folder (imported into the database at startup; optional) and, with `KITE_LOCAL_DB=1`, the database `local.db`. Server mode keeps workspace files in the database; an old on-disk `DATA_DIR/agent_workspace` is imported once when the database has no files yet |
| `KITE_CACHE_DIR` | system temp dir + `/kite-cache` | Server mode: temporary copy of the workspace used only by `run_shell` / `run_python` (created on first use, safe to delete at any time) |
| `KITE_CACHE_IDLE_SEC` | `600` | Server mode: remove that temporary copy after it has been unused this many seconds (changes are saved to the database first; never while a command or background shell is using it). `0` = remove right after each command; `off` or a negative number = keep it until the process ends |
| `KITE_DB_FILE_MAX_MB` | `200` | Server mode: largest single file stored in the database (files are stored in 1 MiB chunks) |
| `KITE_LOCAL_DB` | empty | `1` = server mode using local SQLite instead of Turso (requires `KITE_PASSWORD` and a persistent mounted disk) |
| `KITE_HUB_TOKEN` | empty | Collaboration interconnect secret: other instances / A2A / instance-level MCP call this instance with `Bearer`; empty = not accepted |
| `KITE_HUB_NAME` | `Kite` | This instance's display name in collaboration |
| `KITE_PUBLIC_URL` | empty | Public URL (used to generate MCP / A2A links; derived from request headers by default) |
| `KITE_HUB_INBOUND_MODE` | `smart` | Permission mode when called remotely (high-risk operations in smart are denied automatically) |
| `KITE_HUB_AGENTS` | empty | Agents that may be called remotely (ids or names, comma-separated; empty = all) |
| `KITE_HUB_DEFAULT_AGENT` | `builtin` | Used when a remote caller doesn't specify an agent |
| `KITE_HUB_MAX_DEPTH` | `3` | Collaboration call-chain depth limit (propagated across instances, including MCP calls to another Kite's `/mcp/hub` via `X-Kite-Hub-Depth`) |
| `KITE_HUB_ALLOW_ROOT` | empty | `1` = local agents run by the hub may use root (member / agent setting); default caps them at smart |
| `KITE_HUB_MAX_TURNS` | `6` | Default "max agent turns per message" for new rooms |
| `KITE_HUB_CONTEXT_MSGS` / `KITE_HUB_CONTEXT_CHARS` | `30` / `60000` | Number of recent messages / character limit given to an agent when it speaks in a room |
| `KITE_HUB_TASK_WORKERS` | `4` | Number of tasks run concurrently |
| `KITE_HUB_SKILLS` | on | `off` = don't serve skills over `/mcp/hub` (MCP Skills extension) |
| `KITE_HUB_CALL_TIMEOUT_SEC` | `1800` | Cap on one outbound hub call (peers, A2A, OpenAI-compatible members) and on incoming blocking `hub_ask_agent` / A2A waits; `0` = no limit |
| `KITE_LEGACY_DIR_MIGRATION` | on | `off` = don't rename the pre-2.9 `對話` / `專案` folders (paths still alias) |
| `KITE_BASE_PROMPT` | 1 | `0` = don't add the built-in "How to work" guidance to agent prompts |
| `KITE_BG_SHELLS` | 8 | Max running background shells per run |
| `KITE_BG_OUTPUT_CHARS` | 1000000 | Max stored output per stream per background shell |
| `KITE_BG_RETAIN_SEC` | 600 | Seconds a finished background shell is kept |
| `KITE_HUB_PEER_TIMEOUT_SEC` | `60` | Per-HTTP-call timeout when calling other instances (long tasks wait by polling and aren't bound by this) |
| `CORS_ORIGIN` | empty | Cross-origin CORS (usually not needed) |

## API summary

| Method | Path | Mode | Description |
|---|---|---|---|
| GET | `/api/health` | Both | Health check (no password): mode, whether a password is set, LLM status |
| GET | `/api/mode` | Both | Mode, disabled tools, default agent templates |
| GET | `/api/tools` | Both | Built-in tool list and availability |
| POST | `/api/chat` | Both | Send a message → **SSE stream** (see below) |
| POST | `/api/runs/{run_id}/cancel` | Both | Stop a run (interrupts the LLM, kills child processes, interrupts MCP; pending approvals count as denied) |
| GET | `/api/runs/{run_id}/events` | Both | Resume: events after `?after=<seq>` or `Last-Event-ID`. SSE until the end by default; `?format=json&wait=seconds` = long polling, returns `{"events": [{"seq", "event"}], "next", "done"}`; log missing / expired → `404` |
| POST | `/api/runs/{run_id}/approve` | Both | Answer a Smart-mode approval card (see below) |
| POST | `/api/llm/models`, `/api/llm/test` | Both | Fetch models / test the connection using the base_url / api_key in the request |
| GET/POST | `/api/agents`, PATCH/DELETE `/api/agents/{id}` | Server | Agents (including `enabled_tools`, `null` = all; `default_permission_mode`: `readonly` / `smart` / `root` / `plan`) |
| GET/POST | `/api/sessions`, DELETE `/api/sessions/{id}` | Server | Chats (list includes `permission_mode`) |
| PATCH | `/api/sessions/{id}` | Server | Change title, `permission_mode`, `model` + `provider_id` (`model: ""` = back to following the default); `clear_permission_allow: true` clears the "allow for this chat" list |
| GET | `/api/sessions/{id}/history`, `/state`, `/messages` | Server | OpenAI-format history (also includes `model` and the running task `active_run: {run_id, resume_after}`), to-dos and summary, legacy display format |
| GET/POST | `/api/providers`, PATCH/DELETE `/api/providers/{id}` | Server | Providers (keys always masked; PATCH with an empty key = keep, `clear_api_key` = clear) |
| POST | `/api/providers/{id}/models`, `/test` | Server | Fetch models (also stores each model's detected type; returns `entries: [{model, type, type_source, manual}]`), test connection |
| POST/DELETE | `/api/providers/{id}/model-entries` | Server | POST `{model, type}` = add a model by hand or set its type (`type_source: user`); DELETE `?model=` = remove |
| POST | `/api/providers/{id}/model-entries/detect` | Server | `{model}` → tiny test calls; `{type, detail, entry}` (a type set by hand is kept) |
| POST | `/api/mcp/{id}/oauth/connect`, `/oauth/disconnect` | Server | MCP OAuth: `{client_id?, client_secret?}` → `{authorize_url}` or `{needs_client, detail, redirect_uri}`; disconnect deletes tokens (`?forget_client=1` also the client registration) |
| GET | `/api/mcp/oauth/callback`, `/api/mcp/oauth/client-metadata.json` | Server | OAuth redirect target and Client ID Metadata Document (no login needed) |
| GET/PUT | `/api/memory-settings` | Server | `{embedding, rerank, memory_model, auto_memory}`; each model is `{provider_id, model}`, empty strings clear it |
| GET/PUT | `/api/search-settings`, POST `/api/search-settings/test` | Server | Search provider (`duckduckgo` / `tavily` / `jina` / `searxng`), SearXNG URL; keys write-only (responses carry `*_masked` / `has_*` only; empty = keep, `clear_*_key` = clear) |
| GET/PUT | `/api/default` | Server | Default provider + model |
| GET | `/api/skills` | Both | My skills (server mode) + built-in folder skills; in server mode also read-only skills from MCP servers with "Import skills" on (`source: "mcp"`, `server`, `read_only`; `?mcp=0` / `?refresh=1`) and a per-server `mcp_skills` status |
| POST | `/api/skills`, `/api/skills/upload`, `/api/skills/parse` | Both | Create / upload .md, .zip / parse only (browser mode only parses and returns, doesn't save) |
| GET/PATCH/DELETE | `/api/skills/{name}` | Server | Read, edit (including rename), enable / disable, delete |
| GET | `/api/skills/builtin/{name}` | Both | Read a built-in folder skill |
| GET/POST | `/api/mcp`, PATCH/DELETE `/api/mcp/{id}` | Server | Remote MCP servers (`name` / `url` / `transport` / `auth` / `auth_token` / `headers` / `clear_headers` / `trust_readonly_hints`; headers and token masked; empty token / headers in PATCH = keep) |
| POST | `/api/mcp/test`, `/api/mcp/{id}/test` | Both / Server | Test the connection and list tools (when `/api/mcp/test` includes an `id`, empty token / headers reuse the stored values); `diagnostics` attached on success or failure, `truncated` / `warning` when the tool list was truncated |
| GET/POST | `/api/memories`, DELETE `/api/memories/{id}` | Server | Long-term memory (`?q=` search) |
| GET | `/api/files?dir=<folder>` | Needs workspace | Lists one level only: `dirs`, `files`; `dir=` (empty string) = root, which also returns `root_files` (old root files). Without `dir`, returns a flat list of all files (legacy-compatible). Browser mode adds `client_id` |
| POST | `/api/files/upload` | Needs workspace | Upload (multipart: `files`, `client_id`, `session_id` + `session_title` = save to that chat's folder, or `dir`); destination is the root → `400` |
| POST | `/api/files/mkdir` | Needs workspace | Create a folder: `{"path", "client_id"}` |
| POST | `/api/files/conversation-dir` | Needs workspace | Get (creating if needed) a chat folder: `{"session_id", "title", "client_id"}` → `{"path"}` |
| GET/DELETE | `/api/files/{path}` | Needs workspace | Download (always `attachment`) / delete |
| GET | `/api/files/{path}?zip=1` | Needs workspace | Download a folder (or file) packed as `.zip` (`attachment`, `nosniff`); exceeding `KITE_ZIP_MAX_MB` / `KITE_ZIP_MAX_FILES` → `413`. Browser mode adds `client_id` (v2.4.3) |
| GET | `/api/files/{path}?view=1` | Needs workspace | JSON for preview / editing: `kind`, `text`, `etag`, `editable`, `truncated`, `eol`, `bom`, `inline_url` |
| GET | `/api/files/{path}?inline=1` | Needs workspace | Safe inline preview (images / PDF / audio / video with their real MIME, all other text as `text/plain`, Range supported) |
| PUT | `/api/files/{path}` | Needs workspace | Save a text file: `{"content", "etag", "overwrite", "eol", "bom", "client_id"}`; `etag` mismatch → `409` (returns the current `etag`); empty `etag` = create a new file (already exists → `409`; creating a new file in the root → `400`, old root files can still be saved); `If-Match` is accepted too |
| PATCH | `/api/files/{path}` | Needs workspace | Rename / move a file or folder: `{"to", "client_id"}`; target exists → `409`; moving a file into the root → `400` |

`/api/chat` request:
- Server mode: `{"agent_id": "...", "session_id": "optional", "message": "...", "permission_mode": "optional", "model": "optional", "provider_id": "optional", "run_id": "optional"}`
- `model` (server mode): the model for this chat, overrides the global default and is remembered on the chat; `""` = back to the default; omitted = use what the chat remembers or the global default. Without `provider_id`, the default provider is used.
- `run_id` (both modes, optional): a client-chosen run id (`run_` + 16–32 lowercase hex characters); malformed → `400`, duplicate → `409`.
- Browser mode: `{"message", "session_id", "client_id", "agent", "agents", "provider": {"base_url", "api_key"}, "model", "history", "history_offset", "summary", "todos", "memories", "skills", "builtin_skills_off", "mcp_servers", "permission_mode", "approved_categories"}`
- `permission_mode`: `"readonly"` | `"smart"` | `"root"` | `"plan"`. When omitted or invalid, falls back in order to: the mode the chat remembers (server mode) → the agent's `default_permission_mode` → `"smart"`. The mode actually used appears in `run_started.permission_mode`.

SSE events (each has `id: <seq>`, numbered consecutively from 1): `run_started` (with `run_id`, `session_id`, `permission_mode`, `model`) → `message` (a message to save) / `delta` (token by token) / `tool_call` / `tool_result` / `subagent_event` / `todos` / `memory_saved` / `memory_deleted` / `context_summary` / `retry` / `notice` / `approval_request` / `approval_result` / `approval_remembered` → (possibly several rounds) → `done` / `error` / `cancelled` → `stream_end`. When idle (including while waiting for approval), a `: keepalive` comment is sent.

### Approval API (Smart mode)

A high-risk operation first sends an event, and the tool thread then waits **with no timeout**:

```json
{"type": "approval_request", "run_id": "run_…", "call_id": "call_…", "tool": "run_shell",
 "arguments": {"command": "rm -rf /tmp/x/*"}, "reason": "deletes a path outside the workspace",
 "category": "shell:rm", "depth": 0, "agent": "Assistant"}
```

`depth` > 0 means it came from a subagent. Reply with:

```
POST /api/runs/{run_id}/approve
{"call_id": "call_…", "allow": true, "remember": false}
```

- `allow`: `true` to allow, `false` to deny (the model is told "the user declined this operation")
- `remember`: only effective with `allow=true`; later calls in the same `category` in this chat are no longer asked about (same-category calls waiting in the current round are allowed too), and `{"type": "approval_remembered", "category": "shell:rm"}` is sent
- Response: `200 {"ok": true, "run_id", "call_id", "allow", "remember"}`; run missing or finished → `404`; `call_id` missing or already handled → `409`
- Every approval gets an `{"type": "approval_result", "call_id", "allow", "remember", "by": "user" | "cancel"}`; `/api/runs/{run_id}/cancel` (or nobody reattaching for longer than `KITE_ORPHAN_APPROVAL_SEC`) ends all pending approvals with `by: "cancel"`, `allow: false`

## File structure

```
web.py            FastAPI main app (single port: UI + API + health check, both storage modes, SSE)
agent.py          Agent core: loop, parallel tools, retries, stop, context summarization, subagents, storage interface
llm.py            OpenAI-compatible client (streaming + tool calls merged across chunks, no timeout, cancellable)
tools.py          Built-in tools, tool policy (disabled list, per-agent allowlist)
permissions.py    Permission modes (Read-only / Smart / root): tool filtering, high-risk operation classifier (shell / Python / MCP)
mcp_client.py     Remote MCP client (Streamable HTTP / SSE, JSON-RPC implemented in pure Python)
mcp_oauth.py      MCP authorization (OAuth 2.1): discovery, client registration, PKCE, callback, tokens in the database, refresh
mcp_skills.py     Skills over MCP (client side): entry validation, digest / frontmatter verification, in-memory caches
skills.py         SKILL.md / .zip parsing, folder import
netguard.py       SSRF protection, pinned-IP transport (DNS rebinding) used by MCP, the hub and web search
memsearch.py      Server mode: memory vectors, hybrid / rerank retrieval, keyword fallback, automatic memory
version.py        Single version constant (web.py VERSION, MCP clientInfo / User-Agent)
preset_legacy.py  Earlier shipped preset prompts, used only to upgrade unedited agents
runctl.py         Stop (cancel tokens), approval gate (Smart mode waits for user approval), running-task registry and resumable event log (RunLog)
db.py             Turso (HTTP API) / local SQLite data layer + schema (adds columns to older databases automatically)
hub.py            Collaboration console core: rooms, speaking schedule, tasks / dependencies / goal breakdown, cross-instance / A2A / OpenAI / Webhook calls, hub_* tools
hub_api.py        Collaboration console HTTP: console API, instance interconnect /api/hub/v1, MCP server /mcp/hub, A2A /a2a
hub_skills.py     MCP Skills extension for /mcp/hub
static/index.html Frontend (single file, no framework; IndexedDB in browser mode)
static/console.html Collaboration console frontend (/console)
static/theme.css  Shared light / dark theme variables
skills/           Example skills shipped with the project (loaded automatically on startup)
test_smoke.py     Smoke tests (no keys, no external connections)
test_hub.py       Collaboration console tests (starts two interconnected instances, no keys, no external connections)
fake_llm.py       Fake OpenAI-compatible server (for tests, can simulate tool calls)
mock_mcp.py       Fake remote MCP server (for tests)
test_mcp_skills.py Skills over MCP client tests (mock skills server, no keys, no external connections)
test_retrieval.py Model types, memory vectors (SQLite + optional sqld), rerank, search providers, automatic memory
test_retrieval_ui.py Headless-browser check of those settings (needs Playwright; skipped without it)
mock_oauth_mcp.py Fake OAuth authorization server + protected MCP server (for tests)
test_mcp_oauth.py MCP OAuth flow: discovery, DCR, PKCE, callback on another instance, refresh, revoked tokens (optional sqld)
test_mcp_oauth_ui.py Headless-browser check of the Connect flow (needs Playwright)
Dockerfile / docker-compose.yml / .env.example / requirements.txt
```

## License

PolyForm Noncommercial 1.0.0 — free to use, modify and share for noncommercial purposes. Commercial use requires a separate license: open an issue at https://github.com/heartnathan/kite-agent/issues. Versions released before this change remain under MIT. See [LICENSE](LICENSE).
