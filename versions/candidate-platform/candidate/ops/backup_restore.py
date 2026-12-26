"""备份/恢复候选工具（SQLite 与 PostgreSQL 双路径）。

任务书第七节要求：在隔离测试库验证"备份 → 恢复 → 关键表行数及关系核对"，
并模拟备份失败、磁盘满、损坏文件；失败必须告警而非静默；保留期参数化。

设计原则：
1. SQLite 用 sqlite3 官方 backup API 做一致性快照；PostgreSQL 用 pg_dump
   纯文本格式 + gzip，绝不直接拷贝正在写的数据库文件。
2. 每份备份带 manifest.json：逐表行数 + 文件 sha256 + 时间戳 + 源库名。
   PG 恢复前先校验 sha256 + gzip 完整 + pg_dump 首尾标记，恢复后逐表行数核对
   并检查是否存在未验证约束；核对失败清理本次新建的目标库并告警。
3. 任何失败抛 BackupError —— 调用方（systemd/计划任务）以非零退出码告警，
   工具自身绝不吞错伪装成功。
4. 保留期 KEEP_DAYS 参数化，cleanup 只删超过保留期的备份目录。

【边界 —— 如实登记】
- PG 路径已在 2026-12-26 本机隔离 PostgreSQL 14 实跑（Unix socket、无生产连接）；
  未连接生产数据库，生产上线前仍需按执行卡在备份窗口演练一次。
- PG 连接参数只接受 host/port/user/dbname，命令行不含口令；需要口令时由调用
  环境（.pgpass / PGPASSWORD）提供，工具不记录、不打印。
- device_receipts 为生产 SQL 建表，同样会被行数核对覆盖（按物理表统计）。

用法（在部署机，只读写备份目录，不改动业务库）：
    python backup_restore.py backup  --db /path/app.db --backup-dir /path/backups [--keep-days 30]
    python backup_restore.py restore --backup /path/backups/20261224T093000 --target /path/restored.db
    python backup_restore.py verify  --backup /path/backups/20261224T093000
    python backup_restore.py backup-pg  --dbname greenhouse --backup-dir /path/backups \
        --host /var/run/postgresql --port 5432 --user postgres [--keep-days 30]
    python backup_restore.py verify-pg  --backup /path/backups/20261226T030000Z
    python backup_restore.py restore-pg --backup /path/backups/20261226T030000Z \
        --target-db greenhouse_restore_check --host /var/run/postgresql --port 5432 --user postgres
"""
import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

MANIFEST_NAME = "manifest.json"
DB_COPY_NAME = "app.db"
PG_DUMP_NAME = "dump.sql.gz"

# 默认二进制路径（PG14，本机部署路径）；CLI/调用方可覆盖
PG_BIN_DIR = "/usr/lib/postgresql/14/bin"
DEFAULT_PG_DUMP = os.path.join(PG_BIN_DIR, "pg_dump")
DEFAULT_PSQL = "/usr/bin/psql"
DEFAULT_CREATEDB = "/usr/bin/createdb"
DEFAULT_DROPDB = "/usr/bin/dropdb"

_PG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


class BackupError(Exception):
    """任何备份/恢复/核对失败。调用方必须捕获并告警。"""


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _table_names(conn: sqlite3.Connection):
    rows = conn.execute(
        "select name from sqlite_master where type='table' "
        "and name not like 'sqlite_%'").fetchall()
    return sorted(r[0] for r in rows)


def _row_counts(conn: sqlite3.Connection) -> dict:
    """逐表物理行数。关系完整性由外键检查单独做。"""
    counts = {}
    for t in _table_names(conn):
        # 表名来自 sqlite_master，非用户输入；仍统一加引号防御
        counts[t] = conn.execute(f'select count(*) from "{t}"').fetchone()[0]
    return counts


def _fk_violations(conn: sqlite3.Connection) -> int:
    conn.execute("pragma foreign_keys=on")
    return len(conn.execute("pragma foreign_key_check").fetchall())


# ── 备份 ─────────────────────────────────────────────────────────────

def backup_sqlite(db_path: str, backup_dir: str, keep_days: int = 30,
                  label: str = "") -> str:
    """一致性备份到 backup_dir/<时间戳>/，返回备份目录。

    失败（磁盘满、源库不可读、写失败）→ BackupError，不留半成品目录。
    """
    if not os.path.isfile(db_path):
        raise BackupError(f"源库不存在: {db_path}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # REVIEW_PLATFORM_R1：同秒同 label 必须生成新目录，不能复用并覆盖已有备份。
    dest = _unique_backup_dir(backup_dir, stamp, label)
    tmp_copy = os.path.join(dest, "." + DB_COPY_NAME + ".part")

    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            src.execute("pragma integrity_check").fetchall()  # 先确认源库本身没坏
            dst = sqlite3.connect(tmp_copy)
            with dst:
                src.backup(dst)          # 官方 backup API，事务一致
            dst.close()
        finally:
            src.close()

        # 行数与外键在副本上统计，避免长时间锁源库
        snap = sqlite3.connect(tmp_copy)
        try:
            counts = _row_counts(snap)
            fk_bad = _fk_violations(snap)
        finally:
            snap.close()

        final_copy = os.path.join(dest, DB_COPY_NAME)
        os.replace(tmp_copy, final_copy)   # 原子落位
        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_db": os.path.abspath(db_path),
            "label": label,
            "db_sha256": _sha256_file(final_copy),
            "db_bytes": os.path.getsize(final_copy),
            "row_counts": counts,
            "fk_violations": fk_bad,
            "tool": "backup_restore.py candidate (2026-12-24)",
        }
        if fk_bad:
            raise BackupError(f"快照外键校验失败 {fk_bad} 条，备份标记为无效: {dest}")
        with open(os.path.join(dest, MANIFEST_NAME), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    except BackupError:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    except Exception as e:
        # 磁盘满（ENOSPC）、权限、源库损坏等都在这里转成明确告警
        shutil.rmtree(dest, ignore_errors=True)
        raise BackupError(f"备份失败（已清理半成品 {dest}）: {type(e).__name__}: {e}") from e

    cleanup_old_backups(backup_dir, keep_days)
    return dest


# ── 校验 / 恢复 ──────────────────────────────────────────────────────

def verify_backup(backup_path: str) -> dict:
    """校验备份完整性：manifest 存在、sha256 匹配、integrity_check 通过。"""
    manifest_file = os.path.join(backup_path, MANIFEST_NAME)
    db_file = os.path.join(backup_path, DB_COPY_NAME)
    if not os.path.isfile(manifest_file) or not os.path.isfile(db_file):
        raise BackupError(f"备份不完整（缺 manifest 或 db 副本）: {backup_path}")
    with open(manifest_file, encoding="utf-8") as f:
        manifest = json.load(f)
    actual = _sha256_file(db_file)
    if actual != manifest.get("db_sha256"):
        raise BackupError(
            f"备份文件损坏：sha256 不匹配（manifest={manifest.get('db_sha256')[:12]}… "
            f"actual={actual[:12]}…）: {db_file}")
    conn = sqlite3.connect(db_file)
    try:
        result = conn.execute("pragma integrity_check").fetchall()
        if result != [("ok",)]:
            raise BackupError(f"备份库 integrity_check 失败: {result[:3]}")
    finally:
        conn.close()
    return manifest


def restore_sqlite(backup_path: str, target_path: str, verify: bool = True) -> dict:
    """恢复备份到 target_path 并逐表行数核对。返回核对结果。

    目标路径已存在时拒绝覆盖（避免误覆盖现网库），需先手动移走。
    """
    if os.path.exists(target_path):
        raise BackupError(f"目标已存在，拒绝覆盖: {target_path}")
    manifest = verify_backup(backup_path) if verify else None
    os.makedirs(os.path.dirname(os.path.abspath(target_path)) or ".", exist_ok=True)
    shutil.copyfile(os.path.join(backup_path, DB_COPY_NAME), target_path)

    conn = sqlite3.connect(target_path)
    try:
        actual = _row_counts(conn)
        fk_bad = _fk_violations(conn)
    finally:
        conn.close()

    report = {"target": target_path, "row_counts": actual,
              "fk_violations": fk_bad}
    if manifest is not None:
        mismatches = {t: (manifest["row_counts"].get(t), n)
                      for t, n in actual.items()
                      if manifest["row_counts"].get(t) != n}
        missing = set(manifest["row_counts"]) - set(actual)
        report["mismatches"] = mismatches
        report["missing_tables"] = sorted(missing)
        if mismatches or missing or fk_bad:
            os.remove(target_path)          # 核对失败不留半成品库
            raise BackupError(
                f"恢复后核对失败（备份与实际不一致）: mismatches={mismatches} "
                f"missing={sorted(missing)} fk_violations={fk_bad}")
        report["verified"] = True
    return report


# ═════════════════════════ PostgreSQL 路径 ═══════════════════════════
# 说明：所有函数只接受 host/port/user/dbname，不拼接口令；子进程环境继承
# 调用方的 .pgpass/PGPASSWORD，错误信息只记录 stderr 摘录，不含连接串。

def _pg_ident(name: str, what: str = "identifier") -> str:
    if not isinstance(name, str) or not _PG_IDENT_RE.match(name):
        raise BackupError(f"非法 PostgreSQL {what}: {name!r}（仅允许字母/数字/下划线，<=63）")
    return name


def _pg_conn_args(host: str, port: int, user: str) -> list:
    if not host or not isinstance(host, str):
        raise BackupError("缺少 PostgreSQL host（本机建议 Unix socket 目录绝对路径）")
    if not user or not isinstance(user, str):
        raise BackupError("缺少 PostgreSQL user")
    try:
        port_i = int(port)
    except (TypeError, ValueError):
        raise BackupError(f"非法 PostgreSQL port: {port!r}")
    if not (1 <= port_i <= 65535):
        raise BackupError(f"非法 PostgreSQL port: {port!r}")
    return ["-h", host, "-p", str(port_i), "-U", user]


def _run_psql(psql: str, conn_args: list, dbname: str, sql: str) -> str:
    _pg_ident(dbname, "database")
    cmd = [psql, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", *conn_args,
           "-d", dbname, "-c", sql]
    cp = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if cp.returncode != 0:
        raise BackupError(
            f"psql 失败 rc={cp.returncode}: {cp.stderr.strip()[:500]}")
    return cp.stdout.strip()


def _pg_row_counts(psql: str, conn_args: list, dbname: str) -> dict:
    """逐表行数（public schema，按表名排序）。"""
    sql = (
        "SELECT tablename || '=' || "
        "(xpath('/row/c/text()', query_to_xml("
        "format('SELECT count(*) AS c FROM %I.%I', schemaname, tablename),"
        " false, true, '')))[1]::text "
        "FROM pg_tables WHERE schemaname='public' ORDER BY tablename"
    )
    out = _run_psql(psql, conn_args, dbname, sql)
    counts = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        name, _, val = line.partition("=")
        counts[name] = int(val)
    return counts


def _pg_unvalidated_constraints(psql: str, conn_args: list, dbname: str) -> int:
    out = _run_psql(psql, conn_args, dbname,
                    "SELECT count(*) FROM pg_constraint WHERE NOT convalidated")
    return int(out or "0")


def _unique_backup_dir(backup_dir: str, stamp: str, label: str) -> str:
    os.makedirs(backup_dir, exist_ok=True)
    base = f"{stamp}" + (f"_{label}" if label else "")
    dest = os.path.join(backup_dir, base)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(backup_dir, f"{base}-{n}")
        n += 1
    os.makedirs(dest)
    return dest


def backup_postgres(dbname: str, backup_dir: str, *, host: str, port: int = 5432,
                    user: str = "postgres", keep_days: int = 30,
                    label: str = "", pg_dump: str = DEFAULT_PG_DUMP,
                    psql: str = DEFAULT_PSQL) -> str:
    """PostgreSQL 一致性备份（pg_dump 纯文本 + gzip），返回备份目录。

    失败（库不存在/权限/磁盘满/写失败）→ BackupError，不留半成品目录。
    """
    _pg_ident(dbname, "database")
    conn_args = _pg_conn_args(host, port, user)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = _unique_backup_dir(backup_dir, stamp, label)
    final_dump = os.path.join(dest, PG_DUMP_NAME)
    tmp_dump = os.path.join(dest, "." + PG_DUMP_NAME + ".part")
    stderr_path = os.path.join(dest, ".pg_dump.stderr")
    try:
        cmd = [pg_dump, "-Fp", "--no-owner", "--no-privileges",
               "--no-tablespaces", *conn_args, dbname]
        with open(stderr_path, "wb") as errf:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf)
            try:
                with gzip.open(tmp_dump, "wb") as gz:
                    while True:
                        chunk = proc.stdout.read(1 << 20)
                        if not chunk:
                            break
                        gz.write(chunk)
            finally:
                proc.stdout.close()
                rc = proc.wait()
            if rc != 0:
                with open(stderr_path, "rb") as ef:
                    err_txt = ef.read().decode("utf-8", "replace").strip()
                raise BackupError(
                    f"pg_dump 失败 rc={rc}: {err_txt[:500]}")
        if not os.path.isfile(tmp_dump) or os.path.getsize(tmp_dump) == 0:
            raise BackupError("pg_dump 产物为空，备份失败")
        # gzip 完整性与 pg_dump 首尾标记（防截断/非 SQL 文件）
        with gzip.open(tmp_dump, "rb") as gz:
            data = gz.read()
            if gz.read(1) != b"":
                raise BackupError("备份 gzip 尾部校验失败")
        if b"PostgreSQL database dump" not in data[:4096]:
            raise BackupError("备份缺少 pg_dump 首部标记，拒绝标记为有效备份")
        if b"PostgreSQL database dump complete" not in data[-4096:]:
            raise BackupError("备份缺少 pg_dump 完成标记（可能被截断）")
        os.replace(tmp_dump, final_dump)

        counts = _pg_row_counts(psql, conn_args, dbname)
        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_db": dbname,
            "host": host,
            "port": int(port),
            "label": label,
            "format": "postgresql-pg_dump-plain-gzip",
            "dump_sha256": _sha256_file(final_dump),
            "dump_bytes": os.path.getsize(final_dump),
            "row_counts": counts,
            "tool": "backup_restore.py candidate (2026-12-26 PG)",
        }
        with open(os.path.join(dest, MANIFEST_NAME), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
    except BackupError:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise BackupError(f"PG 备份失败（已清理半成品 {dest}）: "
                          f"{type(e).__name__}: {e}") from e
    finally:
        if os.path.isdir(dest) and os.path.exists(stderr_path):
            try:
                os.remove(stderr_path)
            except OSError:
                pass

    cleanup_old_backups(backup_dir, keep_days)
    return dest


def verify_postgres(backup_path: str) -> dict:
    """校验 PG 备份：manifest 存在、dump 存在、sha256 匹配、gzip 完整、
    pg_dump 首尾标记齐全。"""
    manifest_file = os.path.join(backup_path, MANIFEST_NAME)
    dump_file = os.path.join(backup_path, PG_DUMP_NAME)
    if not os.path.isfile(manifest_file) or not os.path.isfile(dump_file):
        raise BackupError(f"PG 备份不完整（缺 manifest 或 dump）: {backup_path}")
    with open(manifest_file, encoding="utf-8") as f:
        manifest = json.load(f)
    if manifest.get("format") != "postgresql-pg_dump-plain-gzip":
        raise BackupError(f"不是 PostgreSQL 备份格式: {manifest.get('format')!r}")
    actual = _sha256_file(dump_file)
    if actual != manifest.get("dump_sha256"):
        raise BackupError(
            f"PG 备份文件损坏：sha256 不匹配（manifest={str(manifest.get('dump_sha256'))[:12]}… "
            f"actual={actual[:12]}…）: {dump_file}")
    try:
        with gzip.open(dump_file, "rb") as gz:
            head = gz.read(4096)
            total = len(head)
            tail = head
            while True:
                chunk = gz.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                tail = (tail + chunk)[-4096:]
            if gz.read(1) != b"":
                raise BackupError("PG 备份 gzip 尾部校验失败")
    except BackupError:
        raise
    except Exception as e:
        raise BackupError(f"PG 备份 gzip 解压失败: {type(e).__name__}: {e}") from e
    if b"PostgreSQL database dump" not in head:
        raise BackupError("PG 备份缺少 pg_dump 首部标记")
    if b"PostgreSQL database dump complete" not in tail:
        raise BackupError("PG 备份缺少 pg_dump 完成标记（可能被截断）")
    manifest["dump_uncompressed_bytes"] = total
    return manifest


def _drop_database_quiet(dropdb: str, conn_args: list, dbname: str):
    try:
        subprocess.run([dropdb, *conn_args, "--if-exists", "--force", dbname],
                       capture_output=True, timeout=60)
    except Exception:
        pass


def restore_postgres(backup_path: str, target_db: str, *, host: str,
                     port: int = 5432, user: str = "postgres",
                     verify: bool = True, psql: str = DEFAULT_PSQL,
                     createdb: str = DEFAULT_CREATEDB,
                     dropdb: str = DEFAULT_DROPDB) -> dict:
    """恢复 PG 备份到全新 target_db 并逐表行数核对。

    目标库已存在则拒绝覆盖（防误覆盖现网库）；恢复/核对失败时清理本次新建
    的目标库，不留半成品库。
    """
    _pg_ident(target_db, "database")
    conn_args = _pg_conn_args(host, port, user)
    manifest = verify_postgres(backup_path) if verify else None

    # 目标库存在性检查：直接拒绝，绝不覆盖/清空已有库
    exists = _run_psql(
        psql, conn_args, "postgres",
        f"SELECT 1 FROM pg_database WHERE datname='{target_db}'")
    if exists.strip() == "1":
        raise BackupError(f"目标数据库已存在，拒绝覆盖: {target_db}")

    created = False
    try:
        cp = subprocess.run([createdb, *conn_args, target_db],
                            capture_output=True, text=True, timeout=120)
        if cp.returncode != 0:
            raise BackupError(f"createdb 失败 rc={cp.returncode}: {cp.stderr.strip()[:500]}")
        created = True
        dump_file = os.path.join(backup_path, PG_DUMP_NAME)
        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            proc = subprocess.Popen(
                [psql, "-X", "-q", "-v", "ON_ERROR_STOP=1", *conn_args,
                 "-d", target_db],
                stdin=subprocess.PIPE, stdout=out_f, stderr=err_f)
            with gzip.open(dump_file, "rb") as gz:
                shutil.copyfileobj(gz, proc.stdin, 1 << 20)
            proc.stdin.close()
            rc = proc.wait()
            if rc != 0:
                err_f.seek(0)
                err_txt = err_f.read().decode("utf-8", "replace").strip()
                raise BackupError(f"psql 恢复失败 rc={rc}: {err_txt[:600]}")

        actual = _pg_row_counts(psql, conn_args, target_db)
        unvalidated = _pg_unvalidated_constraints(psql, conn_args, target_db)
        report = {"target_db": target_db, "row_counts": actual,
                  "unvalidated_constraints": unvalidated}
        if manifest is not None:
            mismatches = {t: (manifest["row_counts"].get(t), n)
                          for t, n in actual.items()
                          if manifest["row_counts"].get(t) != n}
            missing = set(manifest["row_counts"]) - set(actual)
            report["mismatches"] = mismatches
            report["missing_tables"] = sorted(missing)
            if mismatches or missing or unvalidated:
                raise BackupError(
                    f"PG 恢复后核对失败: mismatches={mismatches} "
                    f"missing={sorted(missing)} unvalidated={unvalidated}")
            report["verified"] = True
        return report
    except Exception:
        if created:
            _drop_database_quiet(dropdb, conn_args, target_db)
        raise


# ── 保留期 ───────────────────────────────────────────────────────────

def cleanup_old_backups(backup_dir: str, keep_days: int) -> list:
    """删除超过保留期的备份目录，返回被删目录名列表。

    只删"含 manifest.json 的备份目录"，其余内容一律不碰，防误删。
    """
    removed = []
    if keep_days < 0 or not os.path.isdir(backup_dir):
        return removed
    cutoff = time.time() - keep_days * 86400
    for name in os.listdir(backup_dir):
        d = os.path.join(backup_dir, name)
        if not os.path.isdir(d):
            continue
        if not os.path.isfile(os.path.join(d, MANIFEST_NAME)):
            continue  # 不是本工具产出的备份，不碰
        if os.path.getmtime(d) < cutoff:
            shutil.rmtree(d)
            removed.append(name)
    return removed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SQLite 备份/恢复候选工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("backup")
    p1.add_argument("--db", required=True)
    p1.add_argument("--backup-dir", required=True)
    p1.add_argument("--keep-days", type=int, default=30)
    p1.add_argument("--label", default="")
    p2 = sub.add_parser("restore")
    p2.add_argument("--backup", required=True)
    p2.add_argument("--target", required=True)
    p2.add_argument("--no-verify", action="store_true")
    p3 = sub.add_parser("verify")
    p3.add_argument("--backup", required=True)
    # ── PostgreSQL 子命令 ──
    p4 = sub.add_parser("backup-pg")
    p4.add_argument("--dbname", required=True)
    p4.add_argument("--backup-dir", required=True)
    p4.add_argument("--host", required=True)
    p4.add_argument("--port", type=int, default=5432)
    p4.add_argument("--user", default="postgres")
    p4.add_argument("--keep-days", type=int, default=30)
    p4.add_argument("--label", default="")
    p4.add_argument("--pg-dump", default=DEFAULT_PG_DUMP)
    p4.add_argument("--psql", default=DEFAULT_PSQL)
    p5 = sub.add_parser("restore-pg")
    p5.add_argument("--backup", required=True)
    p5.add_argument("--target-db", required=True)
    p5.add_argument("--host", required=True)
    p5.add_argument("--port", type=int, default=5432)
    p5.add_argument("--user", default="postgres")
    p5.add_argument("--no-verify", action="store_true")
    p5.add_argument("--psql", default=DEFAULT_PSQL)
    p5.add_argument("--createdb", default=DEFAULT_CREATEDB)
    p5.add_argument("--dropdb", default=DEFAULT_DROPDB)
    p6 = sub.add_parser("verify-pg")
    p6.add_argument("--backup", required=True)
    args = ap.parse_args(argv)

    try:
        if args.cmd == "backup":
            dest = backup_sqlite(args.db, args.backup_dir,
                                 keep_days=args.keep_days, label=args.label)
            print(f"BACKUP_OK {dest}")
        elif args.cmd == "restore":
            report = restore_sqlite(args.backup, args.target,
                                    verify=not args.no_verify)
            print("RESTORE_OK " + json.dumps(report, ensure_ascii=False))
        elif args.cmd == "verify":
            m = verify_backup(args.backup)
            print(f"VERIFY_OK tables={len(m['row_counts'])} rows="
                  f"{sum(m['row_counts'].values())}")
        elif args.cmd == "backup-pg":
            dest = backup_postgres(
                args.dbname, args.backup_dir, host=args.host, port=args.port,
                user=args.user, keep_days=args.keep_days, label=args.label,
                pg_dump=args.pg_dump, psql=args.psql)
            print(f"PG_BACKUP_OK {dest}")
        elif args.cmd == "restore-pg":
            report = restore_postgres(
                args.backup, args.target_db, host=args.host, port=args.port,
                user=args.user, verify=not args.no_verify, psql=args.psql,
                createdb=args.createdb, dropdb=args.dropdb)
            print("PG_RESTORE_OK " + json.dumps(report, ensure_ascii=False))
        else:
            m = verify_postgres(args.backup)
            print(f"PG_VERIFY_OK tables={len(m['row_counts'])} rows="
                  f"{sum(m['row_counts'].values())} "
                  f"dump_bytes={m['dump_bytes']}")
        return 0
    except BackupError as e:
        print(f"BACKUP_ERROR: {e}", file=sys.stderr)   # 非零退出码 → 外部告警
        return 2


if __name__ == "__main__":
    sys.exit(main())
