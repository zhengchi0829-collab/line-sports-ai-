# LINE 會員開通管理

部署後預設不限制原有會員；先確認管理後台及儲存服務可用，再啟用會員限制。

1. Render > LINE 機器人服務 > Environment，新增 `MEMBER_ADMIN_PASSWORD`（至少 20 字元，請自行生成強隨機密碼）。
2. 確認 `PLATFORM_ODDS_REDIS_URL` 連線可用。會員資料與開通碼雜湊保存在獨立 Redis 命名空間。
3. 進入 https://line-sports-ai-bot.onrender.com/admin/members，以 admin 和設定的管理員密碼登入；產生開通碼並妥善私下保存。
4. 設定 `MEMBER_ACTIVATION_REQUIRED=1`，確認正式部署，使用兩個 LINE 帳號測試未開通、首次開通、代碼重複兌換及停用。
5. 緊急關閉限制可設 `MEMBER_ACTIVATION_REQUIRED=0`（不刪除會員紀錄）。

開通碼 7 天內有效、單次使用。會員使用期限由管理員選永久或固定天數；永久指沒有設定到期時間，直到管理員停用，並不代表免費 Redis 可以保證永久保存資料。現有免費 Redis 若重啟／清空可能遺失會員及開通碼，必須在正式收費營運之前提供可靠持久化及備份方案。不要把密碼或開通碼寫入 GitHub、聊天紀錄或 URL。管理員可在後台作廢未用碼、停用會員。會員端僅在 LINE 一對一聊天室兌換。
