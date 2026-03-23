"""
OpenClaw → MySQL Sync Module
Syncs conversations, messages, profile files, and config from local OpenClaw files to remote MySQL.
"""
import json, os, time, hashlib, threading
from pathlib import Path
from datetime import datetime
import pymysql

# ══════════════════════════════════════
# LOAD .env
# ══════════════════════════════════════
OPENCLAW_DIR = Path(r"C:\Users\Administrator\.openclaw")
_env_file = OPENCLAW_DIR / ".env"
if _env_file.exists():
    for line in _env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip())

# ══════════════════════════════════════
# CONFIG (from .env)
# ══════════════════════════════════════
DB_HOST = os.environ.get("DB_HOST", "")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_USER = os.environ.get("DB_USER", "")
DB_PASS = os.environ.get("DB_PASS", "")
DB_NAME = os.environ.get("DB_NAME", "")

SESSIONS_DIR = OPENCLAW_DIR / "agents" / "main" / "sessions"
SESSIONS_FILE = SESSIONS_DIR / "sessions.json"
WORKSPACE_DIR = OPENCLAW_DIR / "workspace"
CONFIG_FILE = OPENCLAW_DIR / "openclaw.json"

# ══════════════════════════════════════
# SCHEMA
# ══════════════════════════════════════
SCHEMA_SQL = """
DROP TABLE IF EXISTS chat_messages;
DROP TABLE IF EXISTS chat_sessions;
DROP TABLE IF EXISTS profile_files;
DROP TABLE IF EXISTS bot_config;
DROP TABLE IF EXISTS sync_state;

CREATE TABLE chat_sessions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    session_key VARCHAR(255) UNIQUE NOT NULL,
    session_id VARCHAR(100) NOT NULL,
    channel VARCHAR(50) DEFAULT 'unknown',
    chat_type VARCHAR(50) DEFAULT 'direct',
    visitor_label VARCHAR(255) DEFAULT '',
    visitor_from VARCHAR(255) DEFAULT '',
    status VARCHAR(20) DEFAULT 'active',
    updated_at BIGINT DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_channel (channel),
    INDEX idx_updated (updated_at DESC)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE chat_messages (
    id INT AUTO_INCREMENT PRIMARY KEY,
    session_key VARCHAR(255) NOT NULL,
    msg_index INT NOT NULL,
    msg_type VARCHAR(50) DEFAULT '',
    role VARCHAR(50) DEFAULT '',
    content TEXT,
    raw_json LONGTEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_session (session_key),
    UNIQUE idx_session_msg (session_key, msg_index)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE profile_files (
    id INT AUTO_INCREMENT PRIMARY KEY,
    filename VARCHAR(255) UNIQUE NOT NULL,
    content LONGTEXT,
    file_size INT DEFAULT 0,
    file_hash VARCHAR(64) DEFAULT '',
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE bot_config (
    id INT AUTO_INCREMENT PRIMARY KEY,
    config_key VARCHAR(100) UNIQUE NOT NULL DEFAULT 'main',
    config_json LONGTEXT,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE sync_state (
    id INT AUTO_INCREMENT PRIMARY KEY,
    sync_key VARCHAR(100) UNIQUE NOT NULL,
    last_value VARCHAR(500) DEFAULT '',
    synced_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""

# ══════════════════════════════════════
# DB CONNECTION
# ══════════════════════════════════════
def get_conn():
    return pymysql.connect(
        host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASS,
        database=DB_NAME, charset="utf8mb4", autocommit=True,
        cursorclass=pymysql.cursors.DictCursor
    )

def init_schema():
    """Create tables if not exist"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SHOW TABLES LIKE 'chat_sessions'")
    if not cur.fetchone():
        for stmt in SCHEMA_SQL.split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    cur.execute(stmt)
                except Exception as e:
                    print(f"  Schema error: {e}")
        print("[OK] MySQL schema created")
    else:
        print("[OK] MySQL schema already exists")
    conn.close()

# ══════════════════════════════════════
# SYNC: Sessions
# ══════════════════════════════════════
def sync_sessions():
    """Sync sessions.json → chat_sessions table"""
    if not SESSIONS_FILE.exists():
        print("  No sessions.json found")
        return 0
    
    data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
    conn = get_conn()
    cur = conn.cursor()
    count = 0
    
    for key, val in data.items():
        sid = val.get("sessionId", "")
        channel = val.get("lastChannel") or val.get("origin", {}).get("provider", "unknown")
        chat_type = val.get("chatType", "direct")
        label = val.get("origin", {}).get("label", "")
        from_id = val.get("origin", {}).get("from", key.split(":")[-1])
        updated = val.get("updatedAt", 0)
        
        cur.execute("""
            INSERT INTO chat_sessions (session_key, session_id, channel, chat_type, visitor_label, visitor_from, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                session_id=VALUES(session_id), channel=VALUES(channel), chat_type=VALUES(chat_type),
                visitor_label=VALUES(visitor_label), visitor_from=VALUES(visitor_from), updated_at=VALUES(updated_at)
        """, (key, sid, channel, chat_type, label, from_id, updated))
        count += 1
    
    conn.close()
    return count

# ══════════════════════════════════════
# SYNC: Messages (from .jsonl files)
# ══════════════════════════════════════
def sync_messages():
    """Sync *.jsonl → chat_messages table"""
    if not SESSIONS_FILE.exists():
        return 0
    
    data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
    conn = get_conn()
    cur = conn.cursor()
    total = 0
    
    for key, val in data.items():
        sid = val.get("sessionId", "")
        if not sid:
            continue
        
        jsonl_path = SESSIONS_DIR / f"{sid}.jsonl"
        if not jsonl_path.exists():
            continue
        
        # Check sync state — skip if file hasn't changed
        file_hash = hashlib.md5(jsonl_path.read_bytes()).hexdigest()
        cur.execute("SELECT last_value FROM sync_state WHERE sync_key=%s", (f"msg:{key}",))
        row = cur.fetchone()
        if row and row["last_value"] == file_hash:
            continue
        
        # Parse and sync messages
        msg_idx = 0
        try:
            with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except:
                        continue
                    
                    msg_type = msg.get("type", "")
                    role = msg.get("role", "")
                    
                    # Extract readable content
                    content = ""
                    if msg_type == "message":
                        parts = msg.get("content", [])
                        if isinstance(parts, list):
                            for p in parts:
                                if isinstance(p, dict) and p.get("type") == "text":
                                    content += p.get("text", "")
                        elif isinstance(parts, str):
                            content = parts
                    
                    cur.execute("""
                        INSERT INTO chat_messages (session_key, msg_index, msg_type, role, content, raw_json)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            msg_type=VALUES(msg_type), role=VALUES(role), content=VALUES(content), raw_json=VALUES(raw_json)
                    """, (key, msg_idx, msg_type, role, content[:65000], line[:65000]))
                    msg_idx += 1
                    total += 1
        except Exception as e:
            print(f"  Error reading {jsonl_path.name}: {e}")
            continue
        
        # Update sync state
        cur.execute("""
            INSERT INTO sync_state (sync_key, last_value) VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE last_value=VALUES(last_value), synced_at=NOW()
        """, (f"msg:{key}", file_hash))
    
    conn.close()
    return total

# ══════════════════════════════════════
# SYNC: Profile files
# ══════════════════════════════════════
def sync_profiles():
    """Sync workspace/*.md → profile_files table"""
    if not WORKSPACE_DIR.exists():
        return 0
    
    conn = get_conn()
    cur = conn.cursor()
    count = 0
    
    for f in WORKSPACE_DIR.glob("*.md"):
        content = f.read_text(encoding="utf-8", errors="replace")
        file_hash = hashlib.md5(content.encode()).hexdigest()
        
        # Check if changed
        cur.execute("SELECT file_hash FROM profile_files WHERE filename=%s", (f.name,))
        row = cur.fetchone()
        if row and row["file_hash"] == file_hash:
            continue
        
        cur.execute("""
            INSERT INTO profile_files (filename, content, file_size, file_hash)
            VALUES (%s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE content=VALUES(content), file_size=VALUES(file_size), file_hash=VALUES(file_hash)
        """, (f.name, content, len(content), file_hash))
        count += 1
    
    conn.close()
    return count

# ══════════════════════════════════════
# SYNC: Config
# ══════════════════════════════════════
def sync_config():
    """Sync openclaw.json → bot_config table"""
    if not CONFIG_FILE.exists():
        return 0
    
    conn = get_conn()
    cur = conn.cursor()
    config_text = CONFIG_FILE.read_text(encoding="utf-8")
    
    cur.execute("""
        INSERT INTO bot_config (config_key, config_json) VALUES ('main', %s)
        ON DUPLICATE KEY UPDATE config_json=VALUES(config_json)
    """, (config_text,))
    
    conn.close()
    return 1

# ══════════════════════════════════════
# FULL SYNC
# ══════════════════════════════════════
def full_sync():
    """Run full sync of all data"""
    print("=" * 50)
    print(f"[SYNC] Starting full sync at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 50)
    
    try:
        init_schema()
    except Exception as e:
        print(f"[FAIL] Schema init failed: {e}")
        return
    
    try:
        n = sync_sessions()
        print(f"[OK] Sessions synced: {n}")
    except Exception as e:
        print(f"[FAIL] Sessions sync: {e}")
    
    try:
        n = sync_messages()
        print(f"[OK] Messages synced: {n}")
    except Exception as e:
        print(f"[FAIL] Messages sync: {e}")
    
    try:
        n = sync_profiles()
        print(f"[OK] Profile files synced: {n}")
    except Exception as e:
        print(f"[FAIL] Profiles sync: {e}")
    
    try:
        n = sync_config()
        print(f"[OK] Config synced: {n}")
    except Exception as e:
        print(f"[FAIL] Config sync: {e}")
    
    print("=" * 50)
    print("[DONE] Sync complete!")

# ══════════════════════════════════════
# AUTO SYNC (background watcher)
# ══════════════════════════════════════
def auto_sync(interval=60):
    """Run sync every N seconds in background"""
    def _loop():
        while True:
            try:
                full_sync()
            except Exception as e:
                print(f"[ERROR] Sync failed: {e}")
            time.sleep(interval)
    
    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    print(f"[OK] Auto-sync started (every {interval}s)")
    return t

# ══════════════════════════════════════
# MAIN
# ══════════════════════════════════════
if __name__ == "__main__":
    full_sync()
