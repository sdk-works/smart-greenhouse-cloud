CREATE TABLE IF NOT EXISTS platform_user_access (
 user_id varchar(36) PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 capabilities json NOT NULL DEFAULT '[]', greenhouse_ids json NULL,
 ai_role varchar(24) NOT NULL DEFAULT 'employee', ai_domains json NOT NULL DEFAULT '[]',
 updated_by varchar(36) REFERENCES users(id), updated_at timestamptz DEFAULT now()
);
