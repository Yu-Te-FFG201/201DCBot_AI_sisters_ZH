# DC Sounder | 201DCBot AI Sisters ZH

繁體中文 Discord 雙 Bot 桌面測試版。透過本機網頁設定音樂、語音、動態語音房和選用的 Gemini 聊天。

**[前往 GitHub Releases 下載 Windows x64 版](https://github.com/Yu-Te-FFG201/201DCBot_AI_sisters_ZH/releases/latest)**

## 安裝與啟動

1. 下載 `DC-Sounder-版本-windows-x64.zip` 並完整解壓。保留 `DC-Sounder.exe` 旁的 `_internal/`。不必另外安裝 Python。
2. 安裝 FFmpeg，確認 `ffmpeg` 可從命令列執行。YouTube 的部分影片可能另需 yt-dlp 支援的 [JavaScript 執行環境](https://github.com/yt-dlp/yt-dlp/wiki/EJS)。
3. 在 [Discord Developer Portal](https://discord.com/developers/applications) 建立並邀請兩個 Bot。需要發話、加入語音或管理頻道時，給予相應權限。語音 Bot 須啟用 Message Content Intent；若開啟 U2501 的 AI 聊天，音樂／管理 Bot 也要啟用。
4. 開啟 `DC-Sounder.exe`，在自動開啟的本機設定台輸入兩組 Bot Token，儲存並啟動。不要在兩台電腦同時使用相同 Token。

## 選用設定

- **語音**：預設 Edge TTS。也可填自己的 Voice Hub 網址與金鑰。安裝包不包含 Voice Hub 服務、聲線素材或 API 帳號。
- **AI 聊天**：預設關閉。啟用後填自己的 Gemini 金鑰，可每行填一組。I401 與 U2501 的角色提示詞分別可編輯、恢復預設；U2501 聊天另外開關。
- **音樂 Cookie**：可填私人的 Netscape `cookies.txt` 本機路徑，留空即未登入。不建議分享 Cookie 檔。
- **動態語音房**：雙 Bot 就緒後可讀取 Discord 頻道，選入口、分類與房名；無入口即停用。修改設定後重新啟動 Bot。
- **本機模型**：BGE 記憶搜尋可選裝。Whisper、本地翻譯與 GPT-SoVITS 等推論服務不包含在這份 Windows 安裝包內。

## 更新與資料

設定台啟動時查詢本公開倉庫的最新 Release。檢查失敗不影響啟動，不會傳送金鑰或自動執行安裝檔。更新時，停止舊版 Bot，再解壓新版到另一個資料夾執行。

Windows 設定與資料預設位於 `%LOCALAPPDATA%\DC Sounder`，不在程式資料夾。請保留該目錄以延續設定與記憶，也不要公開其中未加密的設定、Cookie、資料庫或日誌。設定台僅供本機使用。

這是未簽章的測試版，附 SHA-256 可供核對；它不提供對執行檔的程式碼簽章。第三方授權及通知見下載包內的 `third-party-notices/`。目前本倉庫提供下載與文件，不含正式部署的原始碼歷史。
