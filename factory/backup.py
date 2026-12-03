"""WAL-safe online SQLite snapshotter and Cloudflare R2 (S3 SigV4) backup & restore verifier.

Safety invariants:
  - Never copies live WAL files directly; uses `sqlite3.Connection.backup()` into a `0o600` snapshot.
  - Runs `PRAGMA integrity_check` before publishing any snapshot and during restore verification.
  - Deduplicates identical database bytes by SHA-256 (`mtime=0` deterministic gzip).
  - Pure Python stdlib AWS SigV4 (`region='auto'`, `service='s3'`) for Cloudflare R2 — zero external CLI deps.
  - Never prints or embeds secret keys or tokens in return payloads, logs, or exception messages.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

KEY_TABLES: tuple[str, ...] = (
    "work_items",
    "runs",
    "reviews",
    "chair_rulings",
    "proxy_decisions",
    "factory_landing_receipts",
    "plan_releases",
    "plan_batches",
    "plan_items",
    "debt_items",
    "plan_obligations",
    "imported_plan_reviews",
)


@dataclass(frozen=True)
class R2Config:
    endpoint: str
    bucket: str
    access_key_id: str = ""
    secret_access_key: str = ""
    api_token: str = ""
    account_id: str = ""
    auth_mode: str = "s3_sigv4"  # "s3_sigv4" | "cf_api"
    prefix: str = "factory-sqlite"
    region: str = "auto"

    def __repr__(self) -> str:
        return (
            f"R2Config(mode={self.auth_mode!r}, endpoint={self.endpoint!r}, "
            f"bucket={self.bucket!r}, prefix={self.prefix!r}, credentials='***')"
        )


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse `KEY=VALUE` / `export KEY='VALUE'` lines without shell evaluation."""
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key:
            env[key] = val
    return env


def load_r2_config(env_file: Path | None = None, environ: dict[str, str] | None = None) -> R2Config | None:
    """Load Cloudflare R2 credentials (S3 SigV4 or Cloudflare API Bearer token); return `None` if unconfigured."""
    merged: dict[str, str] = {}
    if env_file is not None:
        if env_file.is_file():
            merged.update(parse_env_file(env_file))
    else:
        for fname in ("cloudflare-r2.env", "cloudflare.env"):
            cand = Path.home() / ".config" / "melodydb" / fname
            if cand.is_file():
                for k_fb, v_fb in parse_env_file(cand).items():
                    merged.setdefault(k_fb, v_fb)

    src_env = environ if environ is not None else dict(os.environ)
    for k in (
        "R2_ENDPOINT",
        "CLOUDFLARE_API_BASE",
        "CLOUDFLARE_ACCOUNT_ID",
        "CF_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN",
        "CF_API_TOKEN",
        "R2_BUCKET",
        "R2_ACCESS_KEY_ID",
        "AWS_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "R2_PREFIX",
    ):
        if src_env.get(k):
            merged[k] = src_env[k]

    acct = (merged.get("CLOUDFLARE_ACCOUNT_ID") or merged.get("CF_ACCOUNT_ID") or "").strip()
    if not acct and env_file is not None and env_file.is_file():
        cf_fallback = Path.home() / ".config" / "melodydb" / "cloudflare.env"
        if cf_fallback.is_file():
            fb = parse_env_file(cf_fallback)
            acct = (fb.get("CLOUDFLARE_ACCOUNT_ID") or fb.get("CF_ACCOUNT_ID") or "").strip()

    prefix = (merged.get("R2_PREFIX") or "factory-sqlite").strip().strip("/") or "factory-sqlite"
    ak = (merged.get("R2_ACCESS_KEY_ID") or merged.get("AWS_ACCESS_KEY_ID") or "").strip()
    sk = (merged.get("R2_SECRET_ACCESS_KEY") or merged.get("AWS_SECRET_ACCESS_KEY") or "").strip()
    endpoint = merged.get("R2_ENDPOINT", "").strip().rstrip("/")
    if not endpoint and acct:
        endpoint = f"https://{acct}.r2.cloudflarestorage.com"

    bucket = merged.get("R2_BUCKET", "").strip()
    if endpoint and bucket and ak and sk:
        return R2Config(
            endpoint=endpoint,
            bucket=bucket,
            access_key_id=ak,
            secret_access_key=sk,
            account_id=acct,
            auth_mode="s3_sigv4",
            prefix=prefix,
        )

    api_tok = (merged.get("CLOUDFLARE_API_TOKEN") or merged.get("CF_API_TOKEN") or "").strip()
    if api_tok and acct:
        cf_base = (merged.get("CLOUDFLARE_API_BASE") or "https://api.cloudflare.com/client/v4").strip().rstrip("/")
        return R2Config(
            endpoint=cf_base,
            bucket=bucket or "melody-factory-backups",
            api_token=api_tok,
            account_id=acct,
            auth_mode="cf_api",
            prefix=prefix,
        )
    return None


def inspect_sqlite_integrity_and_counts(db_path: Path) -> tuple[bool, str, dict[str, int]]:
    """Run `PRAGMA integrity_check` and return `(ok, status_msg, table_row_counts)`."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    try:
        chk = conn.execute("PRAGMA integrity_check").fetchone()
        msg = str(chk[0]) if chk else "missing"
        if msg.lower() != "ok":
            return (False, msg, {})
        existing_tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        counts: dict[str, int] = {}
        for tbl in KEY_TABLES:
            if tbl in existing_tables:
                row = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                counts[tbl] = int(row[0]) if row else 0
        return (True, "ok", counts)
    finally:
        conn.close()


def _write_deterministic_gzip(src_bytes: bytes, dst_path: Path) -> None:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(f".{dst_path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as raw_fh:
            with gzip.GzipFile(filename="factory.sqlite3", mode="wb", fileobj=raw_fh, compresslevel=6, mtime=0) as gz:
                gz.write(src_bytes)
        tmp_path.replace(dst_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def verify_snapshot_gzip(gz_path: Path, *, expected_sqlite_sha256: str | None = None) -> dict[str, Any]:
    """Decompress `.sqlite3.gz` into a `0o600` temp DB, verify SHA-256 and `PRAGMA integrity_check`."""
    if not gz_path.is_file():
        raise FileNotFoundError(f"backup file not found: {gz_path}")
    with gzip.open(gz_path, "rb") as gz:
        raw_sqlite = gz.read()
    actual_sha = hashlib.sha256(raw_sqlite).hexdigest()
    if expected_sqlite_sha256 and actual_sha != expected_sqlite_sha256:
        raise ValueError(f"restored SQLite sha256 mismatch: expected {expected_sqlite_sha256}, got {actual_sha}")

    fd, tmp_name = tempfile.mkstemp(prefix="factory-restore-verify-", suffix=".sqlite3")
    tmp_db = Path(tmp_name)
    try:
        os.chmod(tmp_db, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_sqlite)
        ok, msg, counts = inspect_sqlite_integrity_and_counts(tmp_db)
        if not ok:
            raise RuntimeError(f"restored SQLite failed PRAGMA integrity_check: {msg}")
        return {
            "ok": True,
            "sqlite_sha256": actual_sha,
            "gzip_sha256": hashlib.sha256(gz_path.read_bytes()).hexdigest(),
            "uncompressed_bytes": len(raw_sqlite),
            "compressed_bytes": gz_path.stat().st_size,
            "table_counts": counts,
        }
    finally:
        tmp_db.unlink(missing_ok=True)


def create_wal_safe_snapshot(
    state_db_path: Path,
    backup_dir: Path,
    *,
    keep_local: int = 48,
    now: float | None = None,
) -> dict[str, Any]:
    """Create a WAL-consistent online SQLite snapshot via `sqlite3.Connection.backup`."""
    if not state_db_path.is_file():
        raise FileNotFoundError(f"SQLite state DB does not exist: {state_db_path}")
    ts = time.time() if now is None else now
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    snapshots_dir = backup_dir / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    fd, tmp_name = tempfile.mkstemp(prefix=".factory-online-snap-", suffix=".sqlite3", dir=str(backup_dir))
    os.close(fd)
    tmp_snap = Path(tmp_name)
    os.chmod(tmp_snap, 0o600)

    try:
        src_conn = sqlite3.connect(str(state_db_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(tmp_snap), timeout=30.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        ok, msg, counts = inspect_sqlite_integrity_and_counts(tmp_snap)
        if not ok:
            raise RuntimeError(f"online snapshot failed PRAGMA integrity_check: {msg}")

        raw_bytes = tmp_snap.read_bytes()
    finally:
        tmp_snap.unlink(missing_ok=True)

    sqlite_sha = hashlib.sha256(raw_bytes).hexdigest()
    latest_gz = backup_dir / "latest.sqlite3.gz"
    latest_manifest_path = backup_dir / "latest.manifest.json"

    if latest_manifest_path.is_file() and latest_gz.is_file():
        try:
            prev = json.loads(latest_manifest_path.read_text(encoding="utf-8"))
            if prev.get("sqlite_sha256") == sqlite_sha and Path(str(prev.get("snapshot_path", ""))).is_file():
                return {
                    **prev,
                    "deduplicated_local": True,
                }
        except (OSError, json.JSONDecodeError):
            pass

    stamp = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snap_name = f"factory-{stamp}-{sqlite_sha[:12]}.sqlite3.gz"
    snap_gz = snapshots_dir / snap_name
    _write_deterministic_gzip(raw_bytes, snap_gz)
    _write_deterministic_gzip(raw_bytes, latest_gz)
    gz_sha = hashlib.sha256(snap_gz.read_bytes()).hexdigest()

    manifest: dict[str, Any] = {
        "created_at": ts,
        "created_utc": stamp,
        "snapshot_name": snap_name,
        "snapshot_path": str(snap_gz),
        "latest_path": str(latest_gz),
        "sqlite_sha256": sqlite_sha,
        "gzip_sha256": gz_sha,
        "uncompressed_bytes": len(raw_bytes),
        "compressed_bytes": snap_gz.stat().st_size,
        "table_counts": counts,
        "deduplicated_local": False,
    }
    tmp_mf = latest_manifest_path.with_name(f".latest.manifest.{os.getpid()}.tmp")
    tmp_mf.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp_mf, 0o600)
    tmp_mf.replace(latest_manifest_path)

    if keep_local > 0:
        existing_snaps = sorted(snapshots_dir.glob("factory-*.sqlite3.gz"), key=lambda p: p.stat().st_mtime)
        while len(existing_snaps) > keep_local:
            oldest = existing_snaps.pop(0)
            if oldest != snap_gz:
                oldest.unlink(missing_ok=True)

    return manifest


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date_stamp: str, region: str, service: str) -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret).encode("utf-8"), date_stamp)
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def s3_sigv4_request(
    r2: R2Config,
    *,
    method: str,
    object_key: str,
    payload: bytes = b"",
    content_type: str = "application/octet-stream",
    now: datetime | None = None,
    timeout_sec: float = 30.0,
) -> bytes:
    """Execute a signed path-style S3 request (`PUT` or `GET`) against Cloudflare R2."""
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parsed_ep = urlparse(r2.endpoint)
    if parsed_ep.scheme not in {"https", "http"} or not parsed_ep.netloc:
        raise ValueError(f"invalid R2 endpoint URL: {r2.endpoint!r}")

    clean_key = object_key.lstrip("/")
    canonical_uri = "/" + quote(r2.bucket, safe="-_.~") + "/" + quote(clean_key, safe="/-_.~")
    url = f"{parsed_ep.scheme}://{parsed_ep.netloc}{canonical_uri}"
    payload_hash = hashlib.sha256(payload).hexdigest()
    host_hdr = parsed_ep.netloc

    headers_to_sign: dict[str, str] = {
        "host": host_hdr,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if method == "PUT":
        headers_to_sign["content-type"] = content_type

    signed_names = sorted(headers_to_sign.keys())
    canonical_headers = "".join(f"{k}:{headers_to_sign[k]}\n" for k in signed_names)
    signed_headers_str = ";".join(signed_names)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers_str,
            payload_hash,
        ]
    )
    credential_scope = f"{date_stamp}/{r2.region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    sig = hmac.new(
        _signing_key(r2.secret_access_key, date_stamp, r2.region, "s3"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={r2.access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={sig}"
    )

    req_headers = {
        "Host": host_hdr,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": auth_header,
    }
    if method == "PUT":
        req_headers["Content-Type"] = content_type
        req_headers["Content-Length"] = str(len(payload))

    req = Request(url, data=(payload if method == "PUT" else None), headers=req_headers, method=method.upper())
    try:
        with urlopen(req, timeout=timeout_sec) as resp:
            return resp.read()
    except HTTPError as exc:
        body_snip = ""
        try:
            body_snip = exc.read().decode("utf-8", errors="replace")[:200]
        except OSError:
            pass
        raise RuntimeError(f"R2 {method} s3://{r2.bucket}/{clean_key} failed HTTP {exc.code}: {body_snip}") from None
    except URLError as exc:
        raise RuntimeError(f"R2 {method} s3://{r2.bucket}/{clean_key} connection error: {exc.reason}") from None


def ensure_cf_r2_bucket(r2: R2Config, *, timeout_sec: float = 15.0) -> None:
    """Idempotently ensure `r2.bucket` exists when using Cloudflare REST API (`auth_mode == 'cf_api'`)."""
    if r2.auth_mode != "cf_api":
        return
    buckets_url = f"{r2.endpoint}/accounts/{quote(r2.account_id, safe='')}/r2/buckets"
    chk_req = Request(
        f"{buckets_url}/{quote(r2.bucket, safe='-_.~')}",
        headers={"Authorization": f"Bearer {r2.api_token}"},
        method="GET",
    )
    try:
        with urlopen(chk_req, timeout=timeout_sec):
            return
    except HTTPError as exc:
        if exc.code != 404:
            body_snip = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"Cloudflare R2 bucket check failed HTTP {exc.code}: {body_snip}") from None

    create_req = Request(
        buckets_url,
        data=json.dumps({"name": r2.bucket}).encode("utf-8"),
        headers={"Authorization": f"Bearer {r2.api_token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(create_req, timeout=timeout_sec):
            return
    except HTTPError as exc:
        body_snip = exc.read().decode("utf-8", errors="replace")[:200]
        if exc.code == 409 or "10007" in body_snip:
            return
        raise RuntimeError(f"Cloudflare R2 bucket create failed HTTP {exc.code}: {body_snip}") from None


def r2_object_request(
    r2: R2Config,
    *,
    method: str,
    object_key: str,
    payload: bytes = b"",
    content_type: str = "application/octet-stream",
    timeout_sec: float = 30.0,
) -> bytes:
    """Upload or download an R2 object via either Cloudflare Bearer v4 REST API or S3 SigV4."""
    if r2.auth_mode != "cf_api":
        return s3_sigv4_request(
            r2,
            method=method,
            object_key=object_key,
            payload=payload,
            content_type=content_type,
            timeout_sec=timeout_sec,
        )
    clean_key = object_key.lstrip("/")
    url = (
        f"{r2.endpoint}/accounts/{quote(r2.account_id, safe='')}"
        f"/r2/buckets/{quote(r2.bucket, safe='-_.~')}/objects/{quote(clean_key, safe='/-_.~')}"
    )
    headers = {"Authorization": f"Bearer {r2.api_token}"}
    if method.upper() == "PUT":
        headers["Content-Type"] = content_type
        headers["Content-Length"] = str(len(payload))
    req = Request(url, data=(payload if method.upper() == "PUT" else None), headers=headers, method=method.upper())
    try:
        with urlopen(req, timeout=timeout_sec) as resp:
            return resp.read()
    except HTTPError as exc:
        body_snip = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"Cloudflare R2 {method} {r2.bucket}/{clean_key} failed HTTP {exc.code}: {body_snip}") from None
    except URLError as exc:
        raise RuntimeError(f"Cloudflare R2 {method} {r2.bucket}/{clean_key} connection error: {exc.reason}") from None


def run_backup_cycle(
    *,
    state_db_path: Path,
    backup_dir: Path,
    env_file: Path | None = None,
    require_r2: bool = False,
    verify_r2: bool = False,
    keep_local: int = 48,
    now: float | None = None,
) -> dict[str, Any]:
    """Create WAL-safe local snapshot, verify local restore integrity, and upload to Cloudflare R2 if configured."""
    snap = create_wal_safe_snapshot(state_db_path, backup_dir, keep_local=keep_local, now=now)
    local_verify = verify_snapshot_gzip(
        Path(snap["snapshot_path"]),
        expected_sqlite_sha256=str(snap["sqlite_sha256"]),
    )

    r2 = load_r2_config(env_file=env_file)
    if r2 is None:
        if require_r2:
            raise RuntimeError(
                f"Cloudflare R2 credentials not configured (checked {env_file or 'environment'}); "
                "set R2_ENDPOINT (or CLOUDFLARE_ACCOUNT_ID), R2_BUCKET, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY"
            )
        return {
            **snap,
            "local_restore_verified": local_verify["ok"],
            "r2_status": "skipped_unconfigured",
            "r2_bucket": None,
            "r2_keys": [],
            "r2_roundtrip_verified": False,
        }

    # Skip redundant R2 upload if latest.manifest.json already recorded R2 upload for this exact gzip_sha256
    latest_manifest_path = backup_dir / "latest.manifest.json"
    snap_bytes = Path(snap["snapshot_path"]).read_bytes()
    snap_key = f"{r2.prefix}/snapshots/{snap['snapshot_name']}"
    latest_key = f"{r2.prefix}/latest.sqlite3.gz"
    manifest_key = f"{r2.prefix}/latest.manifest.json"

    already_uploaded = bool(snap.get("r2_uploaded_gzip_sha256") == snap["gzip_sha256"]) and not verify_r2
    if not already_uploaded:
        ensure_cf_r2_bucket(r2)
        r2_object_request(r2, method="PUT", object_key=snap_key, payload=snap_bytes, content_type="application/gzip")
        r2_object_request(r2, method="PUT", object_key=latest_key, payload=snap_bytes, content_type="application/gzip")
        mf_payload = {
            **snap,
            "r2_bucket": r2.bucket,
            "r2_uploaded_gzip_sha256": snap["gzip_sha256"],
            "r2_keys": [snap_key, latest_key, manifest_key],
        }
        mf_bytes = (json.dumps(mf_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        r2_object_request(r2, method="PUT", object_key=manifest_key, payload=mf_bytes, content_type="application/json")
        latest_manifest_path.write_bytes(mf_bytes)

    r2_verified = False
    if verify_r2:
        downloaded = r2_object_request(r2, method="GET", object_key=latest_key)
        fd, dl_name = tempfile.mkstemp(prefix="factory-r2-dl-", suffix=".sqlite3.gz")
        dl_path = Path(dl_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(downloaded)
            dl_check = verify_snapshot_gzip(dl_path, expected_sqlite_sha256=str(snap["sqlite_sha256"]))
            r2_verified = bool(dl_check["ok"])
        finally:
            dl_path.unlink(missing_ok=True)

    return {
        **snap,
        "local_restore_verified": local_verify["ok"],
        "r2_status": "deduplicated" if already_uploaded else "uploaded",
        "r2_bucket": r2.bucket,
        "r2_keys": [snap_key, latest_key, manifest_key],
        "r2_roundtrip_verified": r2_verified,
    }
