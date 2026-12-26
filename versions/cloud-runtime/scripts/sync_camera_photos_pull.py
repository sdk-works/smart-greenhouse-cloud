"""相机照片同步：云端从本地照片服务拉取元数据（2026-11-24）

为什么是"云端拉"而不是"本地推"：
  实测网络关系 ——
    * 云端 8000 只绑回环，本地 141 连不进去；
    * 云端连不到本地 141（无内网通道）；
    * 唯一通的是 本地 frpc → 云端 20250（隧道）。
  所以由云端后端主动拉，是唯一不需要新增网络信任的路径。

数据边界（与用户确认一致）：
  * 只拉元数据 + 缩略图。原图不搬，仍留本地。
  * 幂等：靠 (zone_id, camera_id, sha256) 唯一索引，重复拉不会产生多条。
  * 失败不掩盖：逐条记录，末尾汇总，有失败则非 0 退出。

运行：
  /opt/greenhouse/venv/bin/python sync_camera_photos_pull.py --dry-run
  /opt/greenhouse/venv/bin/python sync_camera_photos_pull.py --limit 5
"""
import argparse
import asyncio
import hashlib
import io
import json
import os
import sys
from datetime import datetime, timezone, timedelta

import httpx

LOCAL = os.environ.get("CAMERA_LOCAL_BASE", "http://127.0.0.1:20250")
KEY_FILE = os.environ.get("CAMERA_SYNC_KEY_FILE", "/opt/greenhouse/data/camera_sync_key")
THUMB_DIR = os.environ.get("CAMERA_THUMB_DIR", "/opt/greenhouse/data/camera_thumbs")
DB_URL = os.environ.get("DATABASE_URL", "")

QUALITY = {"verified", "unverified", "unknown"}


def read_key():
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def norm_quality(v):
    return v if v in QUALITY else "unknown"


async def fetch_local(client, key, limit, offset):
    r = await client.get(
        LOCAL + "/internal/photos",
        params={"limit": limit, "offset": offset},
        headers={"X-Sync-Key": key},
        timeout=30.0,
    )
    r.raise_for_status()
    return r.json()


async def fetch_thumb(client, photo_id, key):
    """从本地取缩略图字节。本地不可达返回 None，不影响元数据。"""
    try:
        r = await client.get(
            LOCAL + f"/photos/{photo_id}/thumbnail",
            params={"w": 320},
            headers={"X-Sync-Key": key},
            timeout=30.0,
        )
        if r.status_code != 200:
            return None
        body = r.content
        return body if body[:2] == b"\xff\xd8" else None
    except Exception:
        return None


def ensure_thumb_dir():
    os.makedirs(THUMB_DIR, exist_ok=True)


def thumb_path(pid):
    return os.path.join(THUMB_DIR, pid + ".jpg")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--max-pages", type=int, default=50)
    args = ap.parse_args()

    key = read_key()
    if not key:
        print("缺少同步密钥: %s" % KEY_FILE, file=sys.stderr)
        return 2
    if not DB_URL:
        print("缺少 DATABASE_URL", file=sys.stderr)
        return 2

    # 延迟导入，避免 dry-run 也要求数据库
    import asyncpg

    dsn = DB_URL.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn)

    created = dup = fail = thumbs = 0
    offset = 0
    ensure_thumb_dir()

    async with httpx.AsyncClient() as client:
        for _page in range(args.max_pages):
            try:
                data = await fetch_local(client, key, args.limit, offset)
            except Exception as e:
                print("拉取失败: %s: %s" % (type(e).__name__, e), file=sys.stderr)
                await conn.close()
                return 1

            items = data.get("items") or []
            total = data.get("total") or 0
            if not items:
                break

            for it in items:
                pid = it.get("photo_id")
                sha = it.get("sha256")
                if not pid or not sha:
                    fail += 1
                    continue

                if args.dry_run:
                    print("  [dry] %s %s %s" % (
                        pid[:8], it.get("greenhouse_id"), it.get("captured_at")))
                    continue

                # 时间字段统一换算（修"本地时间贴 UTC 标签"的固定时差）
                _cap, _tsrc = _fix_tz_offset(
                    _ts(it.get("captured_at")),
                    _ts(it.get("received_at")),
                    it.get("captured_time_source"),
                )
                _rec = _ts(it.get("received_at"))

                # 幂等：先查同内容
                exist = await conn.fetchval(
                    "SELECT id FROM camera_photos WHERE zone_id=$1 AND camera_id=$2 "
                    "AND sha256=$3",
                    it.get("greenhouse_id"), it.get("camera_id"), sha)
                if exist:
                    dup += 1
                else:
                    try:
                        await conn.execute(
                            "INSERT INTO camera_photos "
                            "(id, zone_id, camera_id, project_id, captured_at, received_at, "
                            " captured_time_quality, captured_time_source, sha256, file_size, "
                            " mime, storage_path, original_filename, filename_encoding, source) "
                            "VALUES ($1,$2,$3,$4,$5,COALESCE($6::timestamptz, now()),"
                            " $7,$8,$9,$10,$11,$12,$13,$14,'ftp') "
                            "ON CONFLICT (zone_id, camera_id, sha256) DO NOTHING",
                            pid, it.get("greenhouse_id"), it.get("camera_id"),
                            it.get("project_id"),
                            _cap, _rec,
                            norm_quality(it.get("captured_time_quality")),
                            _tsrc, sha,
                            it.get("file_size"), it.get("mime") or "image/jpeg",
                            it.get("storage_path") or "",
                            it.get("original_filename"),
                            it.get("original_filename_encoding") or "unknown",
                        )
                        created += 1
                    except Exception as e:
                        fail += 1
                        print("  [FAIL] %s: %s" % (pid[:8], e), file=sys.stderr)
                        continue

                # 缩略图（已有就跳过）
                tp = thumb_path(pid)
                if not os.path.exists(tp):
                    body = await fetch_thumb(client, pid, key)
                    if body:
                        tmp = tp + ".tmp"
                        with open(tmp, "wb") as f:
                            f.write(body)
                        os.replace(tmp, tp)
                        thumbs += 1
                        await conn.execute(
                            "UPDATE camera_photos SET thumbnail_path=$1 WHERE id=$2",
                            pid + ".jpg", pid)

            offset += len(items)
            if offset >= total:
                break

    await conn.close()

    if args.dry_run:
        print("dry-run 结束（未写入）")
        return 0

    print("\n=== 同步结果 ===")
    print("  新增 %d / 重复 %d / 失败 %d / 缩略图 %d" % (created, dup, fail, thumbs))
    return 0 if fail == 0 else 1



def _fix_tz_offset(captured, received, source):
    """补偿"本地时间贴 UTC 标签"造成的固定时差。

    【2026-11-25 更新】本地采集侧已修复（validate.py C13）：
      修复后 captured_at 存正确 UTC，source 标 filename_local_offset。
      因此本函数**只对未修复的旧数据生效**，判据收紧为 source 严格等于
      'filename'，不再接受 None/空值——否则新数据会被重复减 8 小时。

    保留此函数是因为：万一有历史库未迁移，同步上来仍需兜底。
    待确认所有库都已迁移后，可整体移除。
    """
    if not captured or not received:
        return captured, source
    # 严格只认 'filename'：修复后的数据是 'filename_local_offset'，必须放过
    if source != "filename":
        return captured, source
    delta_h = (captured - received).total_seconds() / 3600.0
    if 7.5 <= delta_h <= 8.5:
        return captured - timedelta(hours=8), "filename_local_offset"
    return captured, source

def _ts(v):
    """ISO 字符串 → timezone-aware datetime。

    asyncpg 的 timestamptz 参数只接受 datetime，传字符串会直接报
    "expected a datetime.date or datetime.datetime instance"（实测）。
    空值返回 None，让 SQL 里的 COALESCE 生效。
    """
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    try:
        s = str(v).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
