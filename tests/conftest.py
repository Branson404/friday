import os

os.environ.setdefault("FRIDAY_OFFLINE", "1")

HISTORY_SCHEMA = """
CREATE TABLE sessions (
  id TEXT PRIMARY KEY, source TEXT NOT NULL, chat_id TEXT, title TEXT,
  started_at REAL NOT NULL, ended_at REAL, model TEXT, message_count INTEGER
);
CREATE TABLE messages (
  id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
  role TEXT NOT NULL, content TEXT, tool_name TEXT, timestamp REAL NOT NULL
);
CREATE INDEX messages_session_time ON messages(session_id, timestamp, id);
CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id');
"""
