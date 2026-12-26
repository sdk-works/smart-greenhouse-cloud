"""REVIEW_PLATFORM_R1 独立审查回归：平台候选（PLATFORM_AUTH_R1 + PLATFORM_PG_R1）真实缺陷。

全部调用真实 FastAPI 应用/真实函数；SQLite 隔离库 + 假 Redis + 临时目录，
不接触生产。每条用例对应 REVIEW_REPORT.md 中的 R-PLAT-xx 发现。
"""
import asyncio
import os
import sys
import time

import pytest
from sqlalchemy import text

P = "/api/v1"


def _uid_from_token(env, token):
    return env["fake_redis"].store.get("auth:token:" + token.split(" ", 1)[1])


# ── R-PLAT-01 上传后真实 storage_url 双斜杠导致安全删除路径解析失败 ──

async def test_review_r1_upload_single_then_delete_removes_file(env):
    """真实上传链路生成的 storage_url 必须可被安全路径解析，单删后文件必须清理。"""
    c, s, t, cfg = env["client"], env["seeds"], env["tokens"], env["cfg"]
    jpeg = b"\xff\xd8\xff\xe0" + b"review-upload-delete"
    r = await c.post(f"{P}/images/upload/{s['BIZ_A']}",
                     files={"file": ("real.jpg", jpeg, "image/jpeg")},
                     headers=t["a_admin"])
    assert r.status_code == 200, r.text
    body = r.json()
    img_id = body["id"]
    storage_url = body["storage_url"]
    assert "//" not in storage_url.replace("://", ""), f"storage_url 出现双斜杠: {storage_url}"
    dev_dir = os.path.join(cfg.UPLOAD_DIR, s["BIZ_A"])
    files = [f for f in os.listdir(dev_dir) if f.endswith(".jpg") and f != "a.jpg"]
    assert len(files) == 1, files
    fp = os.path.join(dev_dir, files[0])
    assert os.path.exists(fp)
    r = await c.delete(f"{P}/images/{img_id}", headers=t["a_admin"])
    assert r.status_code == 204, r.text
    assert not os.path.exists(fp), f"数据库记录已删但真实上传文件未清理: {fp} {storage_url}"


# ── R-PLAT-02 单图上传在 DB 失败时遗留孤儿文件（批量已修，单张漏修） ──

async def test_review_r1_upload_single_db_failure_no_orphan_file(env):
    c, s, t, cfg = env["client"], env["seeds"], env["tokens"], env["cfg"]
    dev_dir = os.path.join(cfg.UPLOAD_DIR, s["BIZ_A"])
    before = set(os.listdir(dev_dir))
    async with env["session_factory"]() as db:
        await db.execute(text(
            "CREATE TRIGGER review_block_img_insert BEFORE INSERT ON images "
            "BEGIN SELECT RAISE(ABORT,'simulated insert failure'); END"))
        await db.commit()
    try:
        jpeg = b"\xff\xd8\xff\xe0" + b"review-orphan"
        with pytest.raises(Exception):
            await c.post(f"{P}/images/upload/{s['BIZ_A']}",
                         files={"file": ("fail.jpg", jpeg, "image/jpeg")},
                         headers=t["a_admin"])
        after = set(os.listdir(dev_dir))
        assert after == before, f"DB 写入失败遗留孤儿文件: {after - before}"
    finally:
        async with env["session_factory"]() as db:
            await db.execute(text("DROP TRIGGER IF EXISTS review_block_img_insert"))
            await db.commit()


# ── R-PLAT-03 photo-catalog 并发重复删除撞主键 → 500 ──

async def test_review_r1_photo_delete_batch_concurrent_idempotent(env):
    c, s, t = env["client"], env["seeds"], env["tokens"]
    items = [{"source": "robot", "id": s["IMG_A"]}]
    rs = await asyncio.gather(*[
        c.post(f"{P}/photo-catalog/delete-batch", json={"items": items},
               headers=t["a_admin"])
        for _ in range(4)
    ])
    codes = [r.status_code for r in rs]
    assert codes == [200, 200, 200, 200], (codes, [r.text for r in rs])
    async with env["session_factory"]() as db:
        n = (await db.execute(text(
            "SELECT count(*) FROM photo_catalog_deletions"))).scalar()
        assert n == 1, n


# ── R-PLAT-04 统一平台模式下 require_visible 原始 SQL 未声明数据范围 → 403 ──

async def test_review_r1_unified_photo_visibility_and_catalog_read(env):
    from app.core.config import settings
    c, s, t = env["client"], env["seeds"], env["tokens"]
    prev = settings.UNIFIED_PLATFORM_ENABLED
    settings.UNIFIED_PLATFORM_ENABLED = True
    try:
        hdr = {**t["a_admin"], "x-platform": "1"}
        # 先删除一张，确保 tombstone 表有行且 require_visible 的隐藏分支可验证
        r = await c.post(f"{P}/photo-catalog/delete-batch", json={"items": [
            {"source": "robot", "id": s["IMG_A"]}]}, headers=hdr)
        assert r.status_code == 200, r.text
        # 未删除的 IMG_B 对甲公司在统一模式应可读（可见性检查不得 403）
        tok = t["a_admin"]["Authorization"].split(" ", 1)[1]
        r = await c.get(f"{P}/photo-catalog/robot/{s['IMG_B']}/thumbnail",
                        params={"token": tok}, headers={"x-platform": "1"})
        assert r.status_code != 403, f"统一模式可见性校验被 scoped_sql 拒绝: {r.text}"
        # 已删除的 IMG_A 应返回 404（隐藏），不得 500/403
        r = await c.get(f"{P}/photo-catalog/robot/{s['IMG_A']}/thumbnail",
                        params={"token": tok}, headers={"x-platform": "1"})
        assert r.status_code == 404, f"统一模式删除后仍可见或报错: {r.status_code} {r.text}"
        # 目录 options 读路径引用 photo_catalog_deletions，不得 403
        # （SQLite 测试库无 camera_photos 生产表，按真实列最小建表以验证 scoped_sql 放行）
        async with env["session_factory"]() as db:
            await db.execute(text(
                "CREATE TABLE IF NOT EXISTS camera_photos ("
                "id VARCHAR(36) PRIMARY KEY, camera_id VARCHAR(100), "
                "captured_at TIMESTAMP, received_at TIMESTAMP)"))
            await db.commit()
        r = await c.get(f"{P}/photo-catalog/options", headers=hdr)
        assert r.status_code == 200, f"统一模式目录 options 403: {r.status_code} {r.text}"
    finally:
        settings.UNIFIED_PLATFORM_ENABLED = prev


# ── R-PLAT-05 SQLite 备份同秒同 label 复用目录覆盖旧备份 ──

def test_review_r1_sqlite_backup_same_second_does_not_overwrite(tmp_path, monkeypatch):
    ops_dir = os.path.join(os.path.dirname(__file__), "..", "..", "work", "cloud", "ops")
    if ops_dir not in sys.path:
        sys.path.insert(0, ops_dir)
    import backup_restore as BR

    class FixedDT:
        @classmethod
        def now(cls, tz=None):
            from datetime import datetime, timezone
            return datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(BR, "datetime", FixedDT)
    import sqlite3
    src1 = str(tmp_path / "one.db")
    src2 = str(tmp_path / "two.db")
    for path, marker in ((src1, "one"), (src2, "two")):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES (?)", (marker,))
        conn.commit()
        conn.close()
    bdir = str(tmp_path / "backups")
    d1 = BR.backup_sqlite(src1, bdir, label="same")
    d2 = BR.backup_sqlite(src2, bdir, label="same")
    assert d1 != d2, f"同秒同 label 备份目录被复用覆盖: {d1}"
    import json
    m1 = json.load(open(os.path.join(d1, "manifest.json"), encoding="utf-8"))
    assert m1["source_db"] == os.path.abspath(src1)
    assert m1["row_counts"]["t"] == 1
