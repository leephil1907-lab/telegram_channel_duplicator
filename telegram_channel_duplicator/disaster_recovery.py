"""Encrypted, off-site workspace backups with isolated restore verification.

Cloudflare R2 is accessed through its S3-compatible API. Archives are encrypted
before upload using independently configured AES-256-GCM key material. Restore
verification extracts only into a temporary directory and never writes to the
live data directory.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import struct
import tarfile
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.config import Config
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"RELAY-R2-BACKUP\x01"
CHUNK_SIZE = 4 * 1024 * 1024
EXCLUDED_DIRS = {".backup-tmp", ".backups", "__pycache__"}
STATUS_FILE = "backup-status.json"


class BackupError(RuntimeError):
    pass


def _utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_key():
    raw = os.environ.get("BACKUP_ENCRYPTION_KEY", "").strip()
    if not raw:
        raise BackupError("BACKUP_ENCRYPTION_KEY is not configured")
    try:
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except Exception:
        raise BackupError("BACKUP_ENCRYPTION_KEY must be URL-safe base64") from None
    if len(key) != 32:
        raise BackupError("BACKUP_ENCRYPTION_KEY must decode to exactly 32 bytes")
    return key


def _client_config():
    names = ("R2_ENDPOINT_URL", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
    missing = [name for name in names if not os.environ.get(name, "").strip()]
    if missing:
        raise BackupError("Missing R2 settings: " + ", ".join(missing))
    return {
        "endpoint_url": os.environ["R2_ENDPOINT_URL"].strip(),
        "bucket": os.environ["R2_BUCKET"].strip(),
        "access_key": os.environ["R2_ACCESS_KEY_ID"].strip(),
        "secret_key": os.environ["R2_SECRET_ACCESS_KEY"].strip(),
        "region": os.environ.get("R2_REGION", "auto").strip() or "auto",
    }


def _s3():
    cfg = _client_config()
    client = boto3.client(
        "s3", endpoint_url=cfg["endpoint_url"],
        aws_access_key_id=cfg["access_key"],
        aws_secret_access_key=cfg["secret_key"],
        region_name=cfg["region"],
        config=Config(signature_version="s3v4", retries={"max_attempts": 5, "mode": "standard"}),
    )
    return client, cfg["bucket"]


def _sqlite_snapshot(source: Path, target: Path):
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(str(target), timeout=30)
    try:
        src.backup(dst, pages=256, sleep=0.05)
        result = dst.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise BackupError(f"SQLite integrity check failed for {source.name}")
    finally:
        dst.close()
        src.close()


def _copy_consistent_tree(root: Path, destination: Path):
    destination.mkdir(mode=0o700)
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS
                   and not (current_path / d).is_symlink()]
        relative = current_path.relative_to(root)
        out_dir = destination / relative
        out_dir.mkdir(parents=True, exist_ok=True)
        for filename in files:
            source = current_path / filename
            if (source.is_symlink() or filename == STATUS_FILE
                    or filename.endswith(("-wal", "-shm", "-journal"))):
                # The SQLite online-backup API below already folds committed WAL
                # contents into the standalone snapshot; never copy live sidecars.
                continue
            target = out_dir / filename
            if source.suffix.lower() in (".db", ".sqlite", ".sqlite3", ".session"):
                _sqlite_snapshot(source, target)
            else:
                shutil.copy2(source, target)
                try:
                    target.chmod(0o600)
                except OSError:
                    pass


def _encrypt_file(source: Path, destination: Path, key: bytes):
    aes = AESGCM(key)
    prefix = os.urandom(8)
    with source.open("rb") as src, destination.open("wb") as dst:
        dst.write(MAGIC + prefix)
        counter = 0
        while True:
            chunk = src.read(CHUNK_SIZE)
            if not chunk:
                break
            if counter >= 2**32:
                raise BackupError("Backup archive exceeds supported encryption size")
            nonce = prefix + struct.pack(">I", counter)
            aad = MAGIC + struct.pack(">I", counter)
            encrypted = aes.encrypt(nonce, chunk, aad)
            dst.write(struct.pack(">I", len(encrypted)))
            dst.write(encrypted)
            counter += 1
        dst.write(struct.pack(">I", 0))
        dst.flush()
        os.fsync(dst.fileno())


def _decrypt_file(source: Path, destination: Path, key: bytes):
    aes = AESGCM(key)
    with source.open("rb") as src, destination.open("wb") as dst:
        header = src.read(len(MAGIC) + 8)
        if len(header) != len(MAGIC) + 8 or not header.startswith(MAGIC):
            raise BackupError("Backup archive header is invalid")
        prefix = header[len(MAGIC):]
        counter = 0
        while True:
            length_raw = src.read(4)
            if len(length_raw) != 4:
                raise BackupError("Backup archive is truncated")
            length = struct.unpack(">I", length_raw)[0]
            if length == 0:
                if src.read(1):
                    raise BackupError("Backup archive has trailing data")
                break
            if length > CHUNK_SIZE + 16 or counter >= 2**32:
                raise BackupError("Backup archive chunk is invalid")
            encrypted = src.read(length)
            if len(encrypted) != length:
                raise BackupError("Backup archive is truncated")
            nonce = prefix + struct.pack(">I", counter)
            aad = MAGIC + struct.pack(">I", counter)
            try:
                plain = aes.decrypt(nonce, encrypted, aad)
            except Exception:
                raise BackupError("Backup archive authentication failed") from None
            dst.write(plain)
            counter += 1
        dst.flush()
        os.fsync(dst.fileno())


def _safe_extract(archive: Path, destination: Path):
    root = destination.resolve()
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if not members or len(members) > 100000:
            raise BackupError("Backup archive has an invalid file count")
        total_size = 0
        for member in members:
            total_size += max(0, member.size)
            if total_size > 5 * 1024 * 1024 * 1024:
                raise BackupError("Backup archive exceeds the 5 GiB restore-verification limit")
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts or member.issym() or member.islnk() or member.isdev():
                raise BackupError("Backup archive contains an unsafe path")
            resolved = (root / path).resolve()
            if resolved != root and root not in resolved.parents:
                raise BackupError("Backup archive path escapes the restore directory")
            if not (member.isfile() or member.isdir()):
                raise BackupError("Backup archive contains an unsupported file type")
        tar.extractall(destination, members=members)


def verify_encrypted_archive(encrypted: Path, key: bytes, workdir: Path):
    archive = workdir / "restore-check.tar.gz"
    extracted = workdir / "restore-check"
    extracted.mkdir(mode=0o700, parents=True)
    _decrypt_file(encrypted, archive, key)
    _safe_extract(archive, extracted)
    db_count = 0
    for path in extracted.rglob("*"):
        if path.is_file() and path.suffix.lower() in (".db", ".sqlite", ".sqlite3", ".session"):
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
            try:
                check = conn.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise BackupError(f"Restore verification failed for {path.name}")
                db_count += 1
            finally:
                conn.close()
    if not any(extracted.iterdir()):
        raise BackupError("Backup restore verification found an empty archive")
    return {"sqlite_databases_verified": db_count, "files_restored_to_isolated_test": sum(1 for p in extracted.rglob("*") if p.is_file())}


class DisasterRecovery:
    def __init__(self, data_dir: str, *, retention_days: int = 30):
        self.data_dir = Path(data_dir).resolve()
        self.retention_days = max(7, min(int(retention_days), 365))
        self._run_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._status_path = self.data_dir / STATUS_FILE
        self._status = self._read_status()

    def _read_status(self):
        try:
            value = json.loads(self._status_path.read_text("utf8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def status(self):
        with self._status_lock:
            return dict(self._status)

    def _save_status(self, value):
        safe = dict(value)
        with self._status_lock:
            self._status = safe
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(safe, indent=2), encoding="utf8")
            try:
                tmp.chmod(0o600)
            except OSError:
                pass
            os.replace(tmp, self._status_path)

    def run_backup(self):
        if not self._run_lock.acquire(blocking=False):
            raise BackupError("A backup is already running")
        started = _utc()
        try:
            key = _load_key()
            client, bucket = _s3()
            with tempfile.TemporaryDirectory(prefix="relay-backup-") as tmp:
                work = Path(tmp)
                snapshot = work / "snapshot"
                _copy_consistent_tree(self.data_dir, snapshot)
                manifest = {
                    "format": 1, "created_at": started,
                    "application": "Relay Telegram workspace",
                    "includes": ["all workspace directories", "workspace YAML configuration",
                                 "workspace SQLite state", "user account database",
                                 "Telegram and recovery session files"],
                    "excludes": ["backup status metadata", "temporary files", "symbolic links"],
                }
                (snapshot / "BACKUP-MANIFEST.json").write_text(json.dumps(manifest, indent=2), "utf8")
                archive = work / "snapshot.tar.gz"
                with tarfile.open(archive, "w:gz") as tar:
                    tar.add(snapshot, arcname="relay-data", recursive=True)
                encrypted = work / "snapshot.rlyenc"
                _encrypt_file(archive, encrypted, key)
                digest = _file_sha256(encrypted)
                object_key = "relay-backups/" + datetime.now(timezone.utc).strftime("%Y/%m/%d/") + uuid.uuid4().hex + ".rlyenc"
                client.upload_file(str(encrypted), bucket, object_key, ExtraArgs={
                    "ContentType": "application/octet-stream",
                    "Metadata": {"sha256": digest, "format": "relay-aes256gcm-v1"},
                })
                # Read the remote object back and perform a real isolated restore drill.
                downloaded = work / "remote-copy.rlyenc"
                client.download_file(bucket, object_key, str(downloaded))
                remote_digest = _file_sha256(downloaded)
                if not hmac.compare_digest(digest, remote_digest):
                    raise BackupError("Remote backup checksum does not match")
                verification = verify_encrypted_archive(downloaded, key, work / "verification")
                result = {
                    "state": "success", "last_success_at": _utc(),
                    "last_attempt_at": started, "object_key": object_key,
                    "bucket": bucket, "encrypted_bytes": encrypted.stat().st_size,
                    "sha256": digest, "verification": verification,
                    "retention_days": self.retention_days,
                    "message": "Uploaded, downloaded, decrypted and verified in an isolated restore directory.",
                }
                self._save_status(result)
                try:
                    self._apply_retention(client, bucket)
                except Exception:
                    result["retention_warning"] = "Backup verified, but old-object cleanup failed."
                    self._save_status(result)
                return result
        except Exception as exc:
            result = {"state": "failed", "last_attempt_at": started,
                      "last_success_at": self._status.get("last_success_at"),
                      "error": str(exc)[:500]}
            self._save_status(result)
            raise BackupError(str(exc)[:500]) from None
        finally:
            self._run_lock.release()

    def _apply_retention(self, client, bucket):
        cutoff = time.time() - self.retention_days * 86400
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix="relay-backups/"):
            for item in page.get("Contents", []):
                modified = item.get("LastModified")
                if modified and modified.timestamp() < cutoff:
                    client.delete_object(Bucket=bucket, Key=item["Key"])


class BackupScheduler:
    def __init__(self, service: DisasterRecovery, interval_hours: int = 24):
        self.service = service
        self.interval = max(1, min(int(interval_hours), 168)) * 3600
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="relay-backup-scheduler", daemon=True)

    def start(self):
        if not self._thread.is_alive():
            self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                self.service.run_backup()
            except BackupError:
                # Failure details are persisted in the status record; never log secrets.
                pass
            if self._stop.wait(self.interval):
                break

    def close(self):
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=10)
