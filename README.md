# DC Sounder | 201DCBot AI Sisters ZH

繁體中文 Discord 雙 Bot 桌面測試版。透過本機網頁設定音樂、語音、動態語音房和選用的 AI 聊天。

**[前往 GitHub Releases 下載 Windows x64、Linux x86-64 或原始碼](https://github.com/Yu-Te-FFG201/201DCBot_AI_sisters_ZH/releases/latest)**

## 安裝與啟動

### Windows x64

1. 下載 `DC-Sounder-版本-windows-x64.zip` 並完整解壓。保留 `DC-Sounder.exe` 旁的 `_internal/` 和 `media-tools/`。v0.1.3 起內附 FFmpeg，不必另外安裝 Python 或 FFmpeg，也不需要設定 PATH。
2. YouTube 的部分影片可能另需 yt-dlp 支援的 [JavaScript 執行環境](https://github.com/yt-dlp/yt-dlp/wiki/EJS)。
3. 在 [Discord Developer Portal](https://discord.com/developers/applications) 建立並邀請兩個 Bot。需要發話、加入語音或管理頻道時，給予相應權限。語音 Bot 須啟用 Message Content Intent；若開啟 U2501 的 AI 聊天，音樂／管理 Bot 也要啟用。
4. 開啟 `DC-Sounder.exe`，在自動開啟的本機設定台輸入兩組 Bot Token，儲存並啟動。不要在兩台電腦同時使用相同 Token。

### Linux x86-64

在 Ubuntu 22.04 x86-64（glibc 2.35）建置及驗證。Alpine、ARM 與較舊的發行版不在本二進位包的支援範圍。保留 `DC-Sounder` 旁的 `_internal/` 和 `media-tools/`。v0.1.3 起內附 FFmpeg 與 Opus，不必另外安裝。

```bash
tar -xzf DC-Sounder-0.1.12-linux-x86_64.tar.gz
cd DC-Sounder
./DC-Sounder
```

有桌面時會自動開啟與 Windows 相同的本機設定台。沒有桌面時執行 `./DC-Sounder --no-browser`，使用終端機顯示的完整網址（含工作階段字串）。透過 SSH 遠端操作，可用本機 SSH 轉送 `40211` 設定台及選用的 `40201` 操作面板；不要把這兩個埠直接公開。第一次使用和 Windows 一樣，需要建立兩台 Discord Bot 並設定權限。

### 從原始碼執行

`main` 提供 DCBOT 原始碼。要取得和發行版對應的原始碼，可切換至對應標籤，或從 Release 下載 `DC-Sounder-版本-source.tar.gz`。

使用 Python 3.11、Git 和 FFmpeg，在專案目錄建立虛擬環境，安裝 `requirements.txt` 後執行 `bot.desktop`。下例為 Linux；Windows 請使用 `.venv\Scripts\python.exe`。

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m bot.desktop
```

也可由原始碼建置本機二進位包：另安裝 PyInstaller 6.22.3，執行 `python deploy/build_desktop.py --public`，再執行 `python deploy/package_public_desktop.py`。要在各自的作業系統建置，產物位於 `dist/desktop/`。

要附帶媒體工具，請先在 Ubuntu 22.04 x86-64 的建置環境安裝 `build-essential gcc-mingw-w64-x86-64-posix nasm pkg-config libssl-dev libopus0 xz-utils curl ca-certificates`，執行 `bash deploy/build_portable_ffmpeg.sh /path/to/media-build`。打包時以 `--media-dir` 指定該輸出目錄下的平台子目錄（`windows` 或 `linux`）。未指定時，包內沒有 FFmpeg，仍需使用系統版本。

DC Sounder 以獨立程序呼叫 [FFmpeg](https://ffmpeg.org/)。發行套件中的 FFmpeg 採 LGPL 3.0 或更新版本，不包含 GPL 或非自由元件。授權和建置設定放在 `media-tools/`，對應的 FFmpeg 原始碼封存檔隨同 Release 提供。

原始碼含 `stt/` 的獨立語音辨識 API 及其依賴清單，不包含模型、語音資料或其他推論服務的部署私有設定。預編譯的 Windows 與 Linux 包都不會自動部署這些 API。

### Linux 原始碼常駐服務

若要用 `screen` 在 Linux 常駐執行，請從公開 Git 倉庫取得 `main`。以 Ubuntu／Debian 為例，安裝 Git、screen、FFmpeg、libopus0，以及 Python 3.11+（含 venv 支援），再執行：

```bash
sudo apt install git screen ffmpeg libopus0
git clone https://github.com/Yu-Te-FFG201/201DCBot_AI_sisters_ZH.git DC_sounder
cd DC_sounder
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
test -e .env || install -m 600 .env.example .env
```

最後一行只在第一次設定時執行，已有 `.env` 就保留原檔。用編輯器填入**兩組不同的** `MUSIC_BOT_TOKEN`、`VOICE_BOT_TOKEN`，並依上方 Discord Developer Portal 的步驟邀請兩個 Bot。預設用 Edge TTS，操作面板只在 `127.0.0.1:40201` 提供。此模式使用專案內的 `.env` 和 `data/`，與 `bot.desktop` 設定台分開；請勿用相同 Token 同時啟動兩種模式。

```bash
./BOT_start.sh check
./BOT_start.sh start
./BOT_start.sh health
```

可用 `./BOT_start.sh status` 查看狀態、`./BOT_start.sh logs` 查看日誌，或用 `./BOT_start.sh stop` 停止。

**OpenAI／Gemini／DeepSeek 聊天模型**

在新版桌面設定台勾選「啟用 AI 聊天」，填入 Gemini、OpenAI 或 DeepSeek 任一組金鑰即可。金鑰儲存後不會回傳到網頁，重新開啟設定台時留空會保留原值。設定變更後請重啟 Bot。

Linux 原始碼常駐模式改用本機 `.env` 的 `OPENAI_API_KEY`、`GEMINI_API_KEYS` 或 `DEEPSEEK_API_KEY`。使用 `CHAT_PROVIDER=auto` 時，依序優先用 OpenAI、Gemini、DeepSeek，跳過未設定的服務。DeepSeek 可單獨使用，沿用原有額度限制。Linux 常駐模式啟用 U2501 聊天須設 `U2501_AI_ENABLED=true`。

用 `/ai action:model_openai`、`action:model_gemini` 或 `action:model_deepseek` 為所選 Bot 和頻道指定模型，`action:model_auto` 恢復預設。切換需要「管理頻道」權限，不更換性格設定或本機記憶庫。

直接叫 Bot 時使用 Discord 帳號名稱、全域顯示名稱、當前伺服器暱稱，或直接 @ 提及。兩台 Bot 同名時請用 @ 指定對象。只有保留預設稱呼的 Bot 才支援原本的「401／2501」簡稱。記憶檢查室同步顯示 Discord 名稱，但改名不會建立新資料庫。

v0.1.12：Discord 指令改用單一主指令與 action 選單，完整啟用雙 Bot 功能時共有 18 個不重複的公開 Slash 指令，無原生子指令。精簡 AI 管理、記憶、自動朗讀、即時字幕與個人資料，保留原功能。改用 `/ai`、`/memory`、`/tauto`、`/caption`、`/profile`；`/help` 依使用權限顯示。指定他人字幕需本人同意，字幕連結私人傳送且工作結束後失效。播放控制須同語音頻道；模型用量與語意診斷限 Bot 維運者。批量清除支援分鐘範圍，大量刪除須明確確認。

v0.1.11：AI 回覆預設不朗讀，右鍵／長按回覆並從「應用程式」選擇靜音、恢復放送或不是和你講話。音樂只在最新面板保留按鈕，播放清單結束後 60 秒清除本次面板。兩台 Bot 具備獨立的長版性格及情緒狀態；記憶檢查室可查看目前愉悅度、喚起度與時間軌跡。既有個人記憶與自訂角色提示詞維持不變。

選用語音喚醒需另備本地關鍵詞模型與 STT 服務。原始碼使用者可安裝 `requirements-voice-wake.txt`，再執行 `python deploy/install_voice_wake.py` 下載模型（可用 `--keyword` 設定自己的喚醒詞）。模型預設放在設定資料目錄的 `models/voice-wake`，也可設定 `VOICE_WAKE_MANIFEST` 指向模型 manifest；執行 `/voicewake action:start mode:chat` 後，辨識喚醒的 AI 回覆會朗讀，明確手動靜音仍有效。安裝包不包含模型權重或 STT 服務。

**更新 Linux 原始碼服務**

```bash
./BOT_start.sh update --check
./BOT_start.sh update
```

- `--check` 只比對版本與檔案，不套用程式、不重啟。更新只採用公開倉庫的最新正式 Release，不會降級或同步未發布的 `main` 改動。相同版本不重啟。
- 更新前做暫存預檢並備份 SQLite，不改 `.env`、Cookie、記憶資料或本機設定。備份存放在專案旁的 `DC_sounder_backups/`（資料夾名稱不同時會加上 `_backups`），不要上傳到 Git。
- 有本機改動衝突或相依清單變更時，在停機前停止更新。更新只啟停本專案的 Bot；其他 API 不會啟停。若新版未就緒，會嘗試恢復原程式，不覆寫記憶資料。Bot 原本已停止時，更新後仍停著。
- 此指令只適用透過 `git clone` 取得、有 Git 歷史且用 `BOT_start.sh` 管理的 Linux 原始碼版。GitHub 下載的 ZIP／tar 或舊 Release 若沒有更新指令，請另行 clone `main`。打包版使用下方的啟動更新機制。

## 選用設定

- **語音**：預設 Edge TTS。也可填自己的 Voice Hub 網址與金鑰。安裝包不包含 Voice Hub 服務、聲線素材或 API 帳號。
  - 選擇 Voice Hub 後，按「檢查可用模型」可查看在線／離線狀態，不會自動儲存設定。可為兩台 Bot 分別選擇在線模型作為預設聲線。儲存後重啟 Bot 生效，指令指定的音色仍優先。
- **AI 聊天**：預設關閉。啟用後填自己的 Gemini 金鑰，可每行填一組。I401 與 U2501 的角色提示詞分別可編輯、恢復預設；U2501 聊天另外開關。
- **查看記憶庫**：從本機操作面板開啟唯讀檢視，可切換 I401／U2501 並搜尋分類。未啟用 AI 的機器人可能尚未建立資料庫。
- **音樂 Cookie**：可填私人的 Netscape `cookies.txt` 本機路徑，留空即未登入。不建議分享 Cookie 檔。
- **動態語音房**：雙 Bot 就緒後可讀取 Discord 頻道，選入口、分類與房名；無入口即停用。修改設定後重新啟動 Bot。
- **本機模型**：BGE 記憶搜尋可選裝。Whisper、本地翻譯與 GPT-SoVITS 等推論服務不包含在 Windows 或 Linux 安裝包內。

## 聊天回饋與人物稱呼

在 Bot 回覆上按「不是和你講話!」可刪除該則回覆，並暫停此頻道的主動接話五分鐘。Bot 仍保留回饋紀錄；使用明確指令的回覆照常。

可在 Discord 訊息中明確叫 Bot 並說「學姐就是 @成員」來綁定稱呼。Bot 核對 Discord 使用者 ID 並讀回寫入的共用記憶後才確認。可用指令 `/memory action:people` 檢視來源與綁定。

## 更新與資料

從 v0.1.1 起，Windows 與 Linux 的打包版會在啟動時查詢本倉庫的最新正式 Release，自動下載對應平台的新版。比對 GitHub 提供的 SHA-256 並通過執行環境檢查後，才啟動新版。新版放在資料目錄的 `updates/` 下，不覆蓋原始程式，不會送出設定或金鑰。如果網路或驗證失敗，就啟動已安裝的版本。

設定台也可以按「檢查更新」。發現新版後，先儲存設定、停止雙 Bot，再按「安裝更新並重新啟動」。經下載、校驗及啟動檢查後會重新開啟設定台，不會自動啟動 Bot；使用 `--no-browser` 時請使用終端機列出的新網址。

若要開啟目前手上的版本、不自動安裝更新，可加上 `--no-update`。以原始碼執行 `bot.desktop` 時，設定台可以檢查更新，但不會替換 Git 工作目錄。v0.1.0 尚不支援自動安裝，須手動下載新版；各版共用同一份本機設定，不要同時執行。

Windows 的設定與資料位於 `%LOCALAPPDATA%\DC Sounder`；Linux 使用 `$XDG_DATA_HOME/dc-sounder`，未設定時是 `~/.local/share/dc-sounder`。請保留該目錄以延續設定與記憶，也不要公開其中未加密的設定、Cookie、資料庫或日誌。設定台僅供本機使用。

Bot 日誌寫入資料目錄內的 `logs/bot.log`（UTF-8）。第一次使用 UTF-8 日誌時，舊日誌會保留為 `logs/bot.pre-utf8-*.log`。若 Discord 拒絕 Bot 使用 Message Content Intent，設定台會顯示受影響的 Bot 與開啟步驟。

這是未簽章的測試版，附 SHA-256 可供核對。第三方授權及通知見下載包內的 `third-party-notices/`。公開內容不含正式部署的 Git 歷史、個人設定、Cookie、資料庫、記錄、模型或角色音訊。公開原始碼不代表已選定專案的開源授權。

## Taiwan Guoyu spoken-spelling experiment

`/t` and `/tauto action:start` now offer `accent`: choose the experimental Taiwan Guoyu option to convert text into exaggerated near-homophone spellings while keeping your selected TTS voice and engine. Omit `accent` for original-text reading.

For `/tauto action:start`, the selected accent applies to subsequent messages for that user until the subscription is changed or stopped. See [usage, rules, and research](docs/taiwan-guoyu-experiment.md). Install the updated requirements before restarting.

### v0.1.13

長期記憶新增證據分數、AI 審核狀態及雙 Bot 共用管理裁決。於記憶檢查室查看與設定，v0.1.13 的人工寫入需管理金鑰。詳見 [記憶可信度](docs/memory-confidence.md)。

### v0.1.14

人工裁決支援區域網路與本機直接操作，取消管理金鑰，寫入限直接區域網路與同來源請求。
