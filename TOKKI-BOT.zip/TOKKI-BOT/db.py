import sqlite3
import json
import os

DB_PATH = os.path.join(os.path.dirname(__file__), "messages.db")

def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                author TEXT NOT NULL,
                author_display TEXT NOT NULL,
                avatar TEXT,
                content TEXT,
                images TEXT,
                channel TEXT NOT NULL,
                channel_id TEXT NOT NULL,
                guild TEXT NOT NULL,
                timestamp TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_channel_id ON messages(channel_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON messages(timestamp)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_volumes (
                user_id TEXT PRIMARY KEY,
                volume REAL NOT NULL DEFAULT 1.0
            )
        """)
        # Columns added over time — safe to run on existing DBs
        for ddl in [
            "ALTER TABLE messages ADD COLUMN color TEXT",
            "ALTER TABLE messages ADD COLUMN mentions TEXT",
            "ALTER TABLE messages ADD COLUMN videos TEXT",
            "ALTER TABLE messages ADD COLUMN author_id TEXT",
            "ALTER TABLE messages ADD COLUMN reference_id TEXT",
            "ALTER TABLE messages ADD COLUMN reference_author TEXT",
            "ALTER TABLE messages ADD COLUMN reference_avatar TEXT",
            "ALTER TABLE messages ADD COLUMN reference_color TEXT",
            "ALTER TABLE messages ADD COLUMN reference_content TEXT",
            "ALTER TABLE messages ADD COLUMN rich_embeds TEXT",
        ]:
            try:
                conn.execute(ddl)
            except Exception:
                pass  # column already exists


def save_volume(user_id: int, volume: float):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO user_volumes (user_id, volume) VALUES (?, ?)",
            (str(user_id), float(volume))
        )


def load_volumes() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT user_id, volume FROM user_volumes").fetchall()
    return {int(row["user_id"]): row["volume"] for row in rows}


def upsert_message(entry: dict):
    images      = json.dumps(entry.get("images", []))
    mentions    = json.dumps(entry.get("mentions", []))
    videos      = json.dumps(entry.get("videos", []))
    rich_embeds = json.dumps(entry.get("rich_embeds", []))
    with get_conn() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO messages
                (id, author, author_id, author_display, avatar, content,
                 images, mentions, videos, rich_embeds,
                 channel, channel_id, guild, timestamp,
                  color, reference_id, reference_author, reference_avatar, reference_color, reference_content)
            VALUES
                (:id, :author, :author_id, :author_display, :avatar, :content,
                 :images, :mentions, :videos, :rich_embeds,
                 :channel, :channel_id, :guild, :timestamp,
                 :color, :reference_id, :reference_author, :reference_avatar, :reference_color, :reference_content)
        """, {
            **entry,
            "images": images,
            "mentions": mentions,
            "videos": videos,
            "rich_embeds": rich_embeds,
        })
        # Always update enriched fields so backfill fills in gaps from older schema
        conn.execute("""
            UPDATE messages SET
                color             = :color,
                mentions          = :mentions,
                images            = :images,
                videos            = :videos,
                rich_embeds       = :rich_embeds,
                author_id         = :author_id,
                reference_id      = :reference_id,
                reference_author  = :reference_author,
                reference_avatar  = :reference_avatar,
                reference_color   = :reference_color,
                reference_content = :reference_content
            WHERE id = :id
        """, {
            "id":               entry["id"],
            "color":            entry.get("color"),
            "mentions":         mentions,
            "images":           images,
            "videos":           videos,
            "rich_embeds":      rich_embeds,
            "author_id":        entry.get("author_id"),
            "reference_id":     entry.get("reference_id"),
            "reference_author": entry.get("reference_author"),
            "reference_avatar": entry.get("reference_avatar"),
            "reference_color":  entry.get("reference_color"),
            "reference_content":entry.get("reference_content"),
        })


def fetch_messages(channel_id: str = None, limit: int = 500) -> list:
    # Get the NEWEST `limit` rows (DESC), then return them in chronological order (ASC)
    with get_conn() as conn:
        if channel_id:
            rows = conn.execute(
                """SELECT * FROM (
                       SELECT * FROM messages
                       WHERE channel_id = ?
                       ORDER BY timestamp DESC LIMIT ?
                   ) ORDER BY timestamp ASC""",
                (channel_id, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM (
                       SELECT * FROM messages
                       ORDER BY timestamp DESC LIMIT ?
                   ) ORDER BY timestamp ASC""",
                (limit,)
            ).fetchall()
    result = []
    for row in rows:
        entry = dict(row)
        entry["images"]      = json.loads(entry.get("images")      or "[]")
        entry["mentions"]    = json.loads(entry.get("mentions")     or "[]")
        entry["videos"]      = json.loads(entry.get("videos")       or "[]")
        entry["rich_embeds"] = json.loads(entry.get("rich_embeds")  or "[]")
        result.append(entry)
    return result
