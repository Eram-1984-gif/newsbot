"""Хранилище: какие новости видели, отбраковали, опубликовали."""
import sqlite3
import time


class DB:
    def __init__(self, path: str = "data/newsbot.db"):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS items(
                id TEXT PRIMARY KEY,
                url TEXT, title TEXT, summary TEXT, source TEXT,
                published REAL, created REAL,
                status TEXT,            -- new | rejected | approved | published | failed | delivery_unknown
                score REAL, reason TEXT,
                post TEXT, published_at REAL, message_id INTEGER
            )"""
        )
        self.conn.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT)")
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
        for column in ("image", "media_status", "media_reason",
                       "max_message_id", "max_status", "max_reason"):  # обновление старой базы
            if column not in cols:
                self.conn.execute(f"ALTER TABLE items ADD COLUMN {column} TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_status_published ON items(status, published DESC)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_items_published_at ON items(published_at)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_items_created ON items(created)")
        self.conn.commit()

    def exists(self, item_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone() is not None

    def add(self, it: dict):
        self.conn.execute(
            "INSERT OR IGNORE INTO items(id,url,title,summary,source,published,created,status,image) "
            "VALUES(?,?,?,?,?,?,?,'new',?)",
            (it["id"], it["url"], it["title"], it["summary"], it["source"], it["published"], time.time(),
             it.get("image")),
        )
        self.conn.commit()

    def by_status(self, status: str, limit: int = 200):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM items WHERE status=? ORDER BY published DESC LIMIT ?", (status, limit))]

    def update(self, item_id: str, **fields):
        keys = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE items SET {keys} WHERE id=?", (*fields.values(), item_id))
        self.conn.commit()

    def recent_published_titles(self, hours: int = 72):
        since = time.time() - hours * 3600
        return [r["title"] for r in self.conn.execute(
            "SELECT title FROM items WHERE status='published' AND published_at>? ORDER BY published_at DESC",
            (since,))]

    def published_count_since(self, ts: float) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM items WHERE status='published' AND published_at>?", (ts,)).fetchone()[0]

    def last_published_at(self) -> float:
        r = self.conn.execute("SELECT MAX(published_at) FROM items WHERE status='published'").fetchone()[0]
        return r or 0.0

    def last_published_reason(self) -> str:
        r = self.conn.execute(
            "SELECT reason FROM items WHERE status='published' ORDER BY published_at DESC LIMIT 1").fetchone()
        return (r[0] or "") if r else ""

    def kv_get(self, key: str):
        r = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    def kv_set(self, key: str, value: str):
        self.conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (key, value))
        self.conn.commit()

    def recent_items(self, hours: int = 12):
        since = time.time() - hours * 3600
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM items WHERE created>? ORDER BY published DESC", (since,))]

    def cleanup(self, days: int = 30, max_age_hours: int = 24):
        self.conn.execute("DELETE FROM items WHERE created<?", (time.time() - days * 86400,))
        # «Одобренные» старше max_age_hours уже не выйдут: публикация отсекает их по возрасту.
        # Не копим мёртвую очередь, иначе она растёт бесконечно (было ~10 тыс. зависших).
        self.conn.execute(
            "UPDATE items SET status='rejected', reason='не дождался публикации' "
            "WHERE status='approved' AND published<?",
            (time.time() - max_age_hours * 3600,))
        self.conn.commit()
        # DELETE не уменьшает файл SQLite. Достаточно редкой профилактики, а не VACUUM каждый цикл.
        last_vacuum = float(self.kv_get("last_vacuum") or 0)
        if time.time() - last_vacuum > 7 * 86400:
            self.conn.execute("VACUUM")
            self.kv_set("last_vacuum", str(time.time()))
