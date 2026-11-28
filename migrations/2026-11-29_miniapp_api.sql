-- Миграция для мини-аппа (игра и админка через API бота).
-- Выполнить ОДИН раз на продакшен-базе ДО деплоя этой ветки.
--
-- 1. Снимаем уникальность user_id в nft_claims: у юзера может быть несколько заявок
--    (повторная подача после отказа). Имя ограничения может отличаться — проверить: \d nft_claims
ALTER TABLE nft_claims DROP CONSTRAINT IF EXISTS nft_claims_user_id_key;

-- Новые таблицы (game_sessions, api_requests, admin_log) создаст init_db() при старте бота.
-- Если нужно создать их вручную, см. models.py: GameSession, ApiRequest, AdminLog.
