import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from app.config import settings

DB_PATH = os.path.join(settings.data_dir, "jobs.db")

ACTIVE_STATUSES = ("DOWNLOADING", "PACKAGING", "CHECKSUM", "UPLOADING")
TERMINAL_STATUSES = ("SUCCESS", "FAILED", "CANCELLED")


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def connect() -> sqlite3.Connection:
    os.makedirs(settings.data_dir, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    return db


def init_db():
    with connect() as db:
        db.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            image TEXT NOT NULL,
            status TEXT NOT NULL,
            progress TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            file_size INTEGER,
            sha256 TEXT,
            upload_result TEXT,
            percent INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)
        # 兼容旧库：补充 percent 列
        job_columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        if "percent" not in job_columns:
            db.execute("ALTER TABLE jobs ADD COLUMN percent INTEGER NOT NULL DEFAULT 0")

        # 镜像列表（按镜像名聚合，用于“镜像列表”与半年未使用清理）
        db.execute("""
        CREATE TABLE IF NOT EXISTS images (
            image TEXT PRIMARY KEY,
            first_seen_at TEXT NOT NULL,
            last_used_at TEXT NOT NULL,
            last_job_id TEXT,
            last_status TEXT,
            job_count INTEGER NOT NULL DEFAULT 0,
            download_count INTEGER NOT NULL DEFAULT 0
        )
        """)

        # 导出列表（TAR 包，保留 ARTIFACT_RETENTION_DAYS 天后自动清理）
        db.execute("""
        CREATE TABLE IF NOT EXISTS artifacts (
            artifact_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            image TEXT NOT NULL,
            filename TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            download_count INTEGER NOT NULL DEFAULT 0,
            last_downloaded_at TEXT
        )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_artifacts_expires ON artifacts(expires_at)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_artifacts_image ON artifacts(image)"
        )

        db.execute("""
        CREATE TABLE IF NOT EXISTS login_attempts (
            ip TEXT PRIMARY KEY,
            failed_count INTEGER NOT NULL DEFAULT 0,
            locked_until TEXT,
            last_failed_at TEXT,
            updated_at TEXT NOT NULL
        )
        """)
        db.execute("""
        CREATE TABLE IF NOT EXISTS captchas (
            captcha_id TEXT PRIMARY KEY,
            answer TEXT NOT NULL,
            ip TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """)
        db.execute("""
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """)


# ---------------------------------------------------------------------------
# meta
# ---------------------------------------------------------------------------

def get_meta(key: str) -> str | None:
    with connect() as db:
        row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(key: str, value: str):
    with connect() as db:
        db.execute("""
        INSERT INTO meta(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, value))


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------

def create_job(job_id: str, image: str):
    t = now()
    with connect() as db:
        db.execute("""
        INSERT INTO jobs(job_id, image, status, progress, created_at, updated_at)
        VALUES (?, ?, 'PENDING', '等待执行', ?, ?)
        """, (job_id, image, t, t))
        db.execute("""
        INSERT INTO images(image, first_seen_at, last_used_at, last_job_id, last_status, job_count)
        VALUES (?, ?, ?, ?, 'PENDING', 1)
        ON CONFLICT(image) DO UPDATE SET
            last_used_at=excluded.last_used_at,
            last_job_id=excluded.last_job_id,
            last_status='PENDING',
            job_count=images.job_count + 1
        """, (image, t, t, job_id))


def update_job(job_id: str, **fields):
    allowed = {
        "status", "progress", "error", "file_size",
        "sha256", "upload_result", "percent",
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return

    if "percent" in fields:
        fields["percent"] = max(0, min(100, int(fields["percent"])))

    if "upload_result" in fields and fields["upload_result"] is not None:
        fields["upload_result"] = json.dumps(
            fields["upload_result"], ensure_ascii=False
        )

    fields["updated_at"] = now()
    assignments = ", ".join(f"{key}=?" for key in fields)
    values = list(fields.values()) + [job_id]

    with connect() as db:
        db.execute(
            f"UPDATE jobs SET {assignments} WHERE job_id=?",
            values,
        )
        # 同步镜像列表的最近任务状态（仅当该任务仍是该镜像的最近任务）
        if "status" in fields:
            db.execute(
                "UPDATE images SET last_status=? WHERE last_job_id=?",
                (fields["status"], job_id),
            )


def _row_to_job(row: sqlite3.Row) -> dict:
    result = dict(row)
    if result.get("upload_result"):
        try:
            result["upload_result"] = json.loads(result["upload_result"])
        except ValueError:
            pass
    return result


def get_job(job_id: str) -> dict | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
    return _row_to_job(row) if row else None


def list_jobs(limit: int = 100) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_job(row) for row in rows]


def list_pending_jobs(limit: int = 10) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM jobs WHERE status='PENDING' "
            "ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_job(row) for row in rows]


def delete_job(job_id: str) -> bool:
    """删除任务记录（不删除 TAR 包），并同步镜像列表的聚合信息。"""
    with connect() as db:
        row = db.execute(
            "SELECT image FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if not row:
            return False
        db.execute("DELETE FROM jobs WHERE job_id=?", (job_id,))
        db.execute(
            "UPDATE images SET job_count = MAX(job_count - 1, 0) WHERE image=?",
            (row["image"],),
        )
        db.execute(
            """
            UPDATE images SET
                last_job_id = (SELECT job_id FROM jobs
                    WHERE image = images.image ORDER BY created_at DESC LIMIT 1),
                last_status = (SELECT status FROM jobs
                    WHERE image = images.image ORDER BY created_at DESC LIMIT 1)
            WHERE image=? AND last_job_id IS NOT NULL
              AND last_job_id NOT IN (SELECT job_id FROM jobs)
            """,
            (row["image"],),
        )
        return True


def delete_jobs_by_status(statuses: tuple[str, ...]) -> int:
    """按状态批量删除任务记录（不删除 TAR 包与镜像记录），返回删除条数。"""
    if not statuses:
        return 0
    placeholders = ",".join("?" for _ in statuses)
    with connect() as db:
        rows = db.execute(
            f"SELECT image, COUNT(*) AS cnt FROM jobs "
            f"WHERE status IN ({placeholders}) GROUP BY image",
            statuses,
        ).fetchall()
        cur = db.execute(
            f"DELETE FROM jobs WHERE status IN ({placeholders})", statuses
        )
        deleted = cur.rowcount
        for row in rows:
            db.execute(
                "UPDATE images SET job_count = MAX(job_count - ?, 0) WHERE image=?",
                (row["cnt"], row["image"]),
            )
            db.execute(
                """
                UPDATE images SET
                    last_job_id = (SELECT job_id FROM jobs
                        WHERE image = images.image ORDER BY created_at DESC LIMIT 1),
                    last_status = (SELECT status FROM jobs
                        WHERE image = images.image ORDER BY created_at DESC LIMIT 1)
                WHERE image=? AND last_job_id IS NOT NULL
                  AND last_job_id NOT IN (SELECT job_id FROM jobs)
                """,
                (row["image"],),
            )
        return deleted


def reset_interrupted_jobs() -> int:
    """服务重启后，把中断的运行中任务重新排回队列。"""
    placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
    with connect() as db:
        cur = db.execute(
            f"UPDATE jobs SET status='PENDING', progress='服务重启，等待重新执行', "
            f"percent=0, error='', updated_at=? WHERE status IN ({placeholders})",
            (now(), *ACTIVE_STATUSES),
        )
        return cur.rowcount


# ---------------------------------------------------------------------------
# images
# ---------------------------------------------------------------------------

def list_images(limit: int = 500) -> list[dict]:
    with connect() as db:
        rows = db.execute("""
        SELECT
            i.image, i.first_seen_at, i.last_used_at, i.last_job_id, i.last_status,
            i.job_count, i.download_count,
            (SELECT COUNT(*) FROM artifacts a
                WHERE a.image = i.image) AS artifact_count,
            (SELECT COALESCE(SUM(a.size), 0) FROM artifacts a
                WHERE a.image = i.image) AS artifact_size,
            (SELECT a.artifact_id FROM artifacts a
                WHERE a.image = i.image ORDER BY a.created_at DESC LIMIT 1) AS latest_artifact_id,
            (SELECT a.filename FROM artifacts a
                WHERE a.image = i.image ORDER BY a.created_at DESC LIMIT 1) AS latest_filename,
            (SELECT j.percent FROM jobs j
                WHERE j.job_id = i.last_job_id) AS last_percent,
            (SELECT j.progress FROM jobs j
                WHERE j.job_id = i.last_job_id) AS last_progress
        FROM images i
        ORDER BY i.last_used_at DESC
        LIMIT ?
        """, (limit,)).fetchall()
    return [dict(row) for row in rows]


def touch_image_download(image: str, count_job: bool = False):
    """下载 TAR 包时刷新镜像最近使用时间与下载次数。"""
    t = now()
    with connect() as db:
        cur = db.execute(
            "UPDATE images SET last_used_at=?, download_count=download_count+1 "
            "WHERE image=?",
            (t, image),
        )
        if cur.rowcount == 0:
            db.execute("""
            INSERT INTO images(image, first_seen_at, last_used_at, last_job_id,
                               last_status, job_count, download_count)
            VALUES (?, ?, ?, NULL, 'SUCCESS', ?, 1)
            """, (image, t, t, 1 if count_job else 0))


def delete_stale_images(cutoff_iso: str) -> int:
    """删除 last_used_at 早于截止时间的镜像记录（不删除历史任务）。"""
    with connect() as db:
        cur = db.execute("""
        DELETE FROM images
        WHERE last_used_at < ?
          AND NOT EXISTS (
              SELECT 1 FROM artifacts a WHERE a.image = images.image
          )
        """, (cutoff_iso,))
        return cur.rowcount


# ---------------------------------------------------------------------------
# artifacts (TAR 包)
# ---------------------------------------------------------------------------

def _row_to_artifact(row: sqlite3.Row) -> dict:
    return dict(row)


def create_artifact(
    artifact_id: str,
    job_id: str,
    image: str,
    filename: str,
    rel_path: str,
    size: int,
    sha256: str,
    expires_at: str,
):
    t = now()
    with connect() as db:
        db.execute("""
        INSERT INTO artifacts(artifact_id, job_id, image, filename, rel_path,
                              size, sha256, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (artifact_id, job_id, image, filename, rel_path,
              size, sha256, t, expires_at))


def get_artifact(artifact_id: str) -> dict | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)
        ).fetchone()
    return _row_to_artifact(row) if row else None


def list_artifacts(limit: int = 500) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM artifacts ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_artifact(row) for row in rows]


def list_expired_artifacts(now_iso: str) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM artifacts WHERE expires_at <= ?", (now_iso,)
        ).fetchall()
    return [_row_to_artifact(row) for row in rows]


def record_artifact_download(artifact_id: str):
    t = now()
    with connect() as db:
        db.execute(
            "UPDATE artifacts SET download_count=download_count+1, "
            "last_downloaded_at=? WHERE artifact_id=?",
            (t, artifact_id),
        )


def delete_artifact(artifact_id: str):
    with connect() as db:
        db.execute("DELETE FROM artifacts WHERE artifact_id=?", (artifact_id,))


# ---------------------------------------------------------------------------
# 登录失败记录 / IP 锁定
# ---------------------------------------------------------------------------

def get_login_attempt(ip: str) -> dict | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM login_attempts WHERE ip=?", (ip,)
        ).fetchone()
    return dict(row) if row else None


def record_login_failure(ip: str, max_attempts: int, lock_hours: int) -> dict:
    """记录一次失败；达到阈值后锁定 IP。返回最新状态。"""
    t = utcnow()
    t_iso = t.isoformat()
    with connect() as db:
        row = db.execute(
            "SELECT * FROM login_attempts WHERE ip=?", (ip,)
        ).fetchone()
        failed = (row["failed_count"] if row else 0) + 1

        locked_until = None
        if failed >= max_attempts:
            locked_until = (t + timedelta(hours=lock_hours)).isoformat()

        db.execute("""
        INSERT INTO login_attempts(ip, failed_count, locked_until, last_failed_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(ip) DO UPDATE SET
            failed_count=excluded.failed_count,
            locked_until=excluded.locked_until,
            last_failed_at=excluded.last_failed_at,
            updated_at=excluded.updated_at
        """, (ip, failed, locked_until, t_iso, t_iso))

    return {
        "failed_count": failed,
        "locked_until": locked_until,
        "last_failed_at": t_iso,
    }


def reset_login_attempts(ip: str):
    with connect() as db:
        db.execute("DELETE FROM login_attempts WHERE ip=?", (ip,))


# ---------------------------------------------------------------------------
# 验证码
# ---------------------------------------------------------------------------

def create_captcha(captcha_id: str, answer: str, ip: str, ttl_seconds: int):
    t = utcnow()
    with connect() as db:
        # 顺手清理过期验证码
        db.execute("DELETE FROM captchas WHERE expires_at < ?", (t.isoformat(),))
        db.execute("""
        INSERT INTO captchas(captcha_id, answer, ip, expires_at, created_at)
        VALUES (?, ?, ?, ?, ?)
        """, (
            captcha_id,
            answer,
            ip,
            (t + timedelta(seconds=ttl_seconds)).isoformat(),
            t.isoformat(),
        ))


def consume_captcha(captcha_id: str, ip: str) -> str | None:
    """一次性取出验证码答案（无论对错都作废），不存在/过期/不匹配 IP 返回 None。"""
    t = utcnow()
    with connect() as db:
        row = db.execute(
            "SELECT * FROM captchas WHERE captcha_id=? AND ip=?",
            (captcha_id, ip),
        ).fetchone()
        if not row:
            return None
        db.execute("DELETE FROM captchas WHERE captcha_id=?", (captcha_id,))
        expires_at = parse_dt(row["expires_at"])
        if expires_at is None or expires_at < t:
            return None
        return row["answer"]
