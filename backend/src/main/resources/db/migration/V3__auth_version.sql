ALTER TABLE users ADD COLUMN token_version BIGINT NOT NULL DEFAULT 0;
INSERT INTO model_configs(model_id,display_name,context_window,enabled) VALUES
 ('deepseek-v4-flash','DeepSeek V4 Flash',1000000,false),
 ('deepseek-v4-pro','DeepSeek V4 Pro',1000000,false);
