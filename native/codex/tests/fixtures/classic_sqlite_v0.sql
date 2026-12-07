-- Generated with v0 SQLiteSession.add_items; original default schema.
BEGIN TRANSACTION;
CREATE TABLE agent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                message_data TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (session_id) REFERENCES agent_sessions (session_id)
                    ON DELETE CASCADE
            );
INSERT INTO "agent_messages" VALUES(1,'seattle','{"role": "user", "content": "Remember Seattle."}','2026-12-07 20:16:49');
INSERT INTO "agent_messages" VALUES(2,'seattle','{"type": "message", "role": "assistant", "id": "msg_old", "status": "completed", "content": [{"type": "output_text", "text": "Seattle is rainy.", "annotations": []}]}','2026-12-07 20:16:49');
INSERT INTO "agent_messages" VALUES(3,'other','{"role": "user", "content": "Keep this separate."}','2026-12-07 20:16:49');
CREATE TABLE agent_sessions (
                session_id TEXT PRIMARY KEY,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
INSERT INTO "agent_sessions" VALUES('seattle','2026-12-07 20:16:49','2026-12-07 20:16:49');
INSERT INTO "agent_sessions" VALUES('other','2026-12-07 20:16:49','2026-12-07 20:16:49');
CREATE INDEX idx_agent_messages_session_id
            ON agent_messages (session_id, id)
        ;
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('agent_messages',3);
COMMIT;
