"""Web Push for landing and needs-your-decision notifications: RFC 8291 (aes128gcm) + RFC 8292 VAPID (ES256).

Uses optional `cryptography` and urllib. The tick launches bounded delivery outside its lock;
each subscription carries a durable cursor per stream (`last_landing_id`, `last_needs_you_id`) so a row
advances after delivery; interrupted sends may be retried with the same notification tag.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import quote, urlparse
import urllib.request


from .config import FactoryConfig
from .state import FactoryStore

PUSH_SERVICE_HOST_SUFFIXES = (
    "push.apple.com",
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "notify.windows.com",
)
MAX_SUBSCRIPTION_BODY_BYTES = 4096
MAX_SUBSCRIPTIONS = 16
MAX_ENDPOINT_CHARS = 1024
VAPID_KEY_FILENAME = "web-push-vapid.pem"
# RFC 8292 `sub`: a contact URL for the push service operator (the project's public site).
VAPID_CONTACT = "https://runmelody.dev"
VAPID_TTL_SEC = 12 * 3600
PUSH_TTL_SEC = 24 * 3600
SEND_TIMEOUT_SEC = 5.0
MAX_SEND_ATTEMPTS = 3
RETRY_BACKOFF_SEC = 15 * 60
MAX_LANDINGS_PER_TICK = 3
NOTIFY_BUDGET_SEC = 20.0
MAX_BODY_CHARS = 240
# Feed route; item notifications link directly to their item.
FEED_PATH = "/feed"

Sender = Callable[[dict[str, Any], dict[str, Any]], int]


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _public_point_bytes(public_key: ec.EllipticCurvePublicKey) -> bytes:
    from cryptography.hazmat.primitives import hashes, serialization
    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def is_push_service_host(host: str) -> bool:
    cleaned = host.lower().rstrip(".")
    return any(cleaned == suffix or cleaned.endswith("." + suffix) for suffix in PUSH_SERVICE_HOST_SUFFIXES)


def validate_endpoint(endpoint: Any) -> str:
    if not isinstance(endpoint, str) or not endpoint or len(endpoint) > MAX_ENDPOINT_CHARS:
        raise ValueError("endpoint must be a non-empty string")
    if any(ord(c) <= 0x20 or ord(c) >= 0x7F for c in endpoint):
        raise ValueError("endpoint must be printable ASCII")
    parsed = urlparse(endpoint)
    if parsed.scheme != "https":
        raise ValueError("endpoint must be https")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint port is invalid") from exc
    if parsed.username is not None or parsed.password is not None or port not in (None, 443):
        raise ValueError("endpoint must not carry credentials or a custom port")
    if not is_push_service_host(parsed.hostname or ""):
        raise ValueError("endpoint host is not a known push service")
    return endpoint


def validate_subscription(data: Any) -> tuple[str, str, str]:
    """Return `(endpoint, p256dh, auth)` from a browser `PushSubscription.toJSON()` or raise ValueError."""
    from cryptography.hazmat.primitives.asymmetric import ec
    if not isinstance(data, dict):
        raise ValueError("subscription must be a JSON object")
    endpoint = validate_endpoint(data.get("endpoint"))
    keys = data.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("subscription keys missing")
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not isinstance(p256dh, str) or not isinstance(auth, str):
        raise ValueError("subscription keys must be strings")
    try:
        point, secret = b64url_decode(p256dh), b64url_decode(auth)
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
    except ValueError as exc:
        raise ValueError("subscription keys are not valid base64url P-256 material") from exc
    if len(point) != 65 or len(secret) != 16:
        raise ValueError("subscription keys have the wrong length")
    return endpoint, b64url_encode(point), b64url_encode(secret)


def load_or_create_vapid_key(state_dir: Path) -> ec.EllipticCurvePrivateKey:
    """Load the VAPID signing key from the state dir, generating it once (0600, never in git)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key_path = Path(state_dir) / VAPID_KEY_FILENAME
    if not key_path.is_file():
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        key_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = key_path.with_name(f"{key_path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(pem)
            try:
                os.link(tmp_path, key_path)  # atomic and never overwrites a key another process just wrote
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp_path)
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError(f"{key_path} is not a P-256 private key")
    return key


def vapid_public_key_b64(key: ec.EllipticCurvePrivateKey) -> str:
    return b64url_encode(_public_point_bytes(key.public_key()))


def vapid_authorization(key: ec.EllipticCurvePrivateKey, endpoint: str, *, now: float | None = None) -> str:
    """RFC 8292 `Authorization: vapid t=<ES256 JWT>, k=<public key>` for one push endpoint."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    ts = time.time() if now is None else now
    parsed = urlparse(endpoint)
    claims = {"aud": f"{parsed.scheme}://{parsed.netloc}", "exp": int(ts) + VAPID_TTL_SEC, "sub": VAPID_CONTACT}
    signing_input = ".".join(
        b64url_encode(json.dumps(part, separators=(",", ":")).encode("utf-8"))
        for part in ({"typ": "JWT", "alg": "ES256"}, claims)
    )
    r, s = decode_dss_signature(key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"vapid t={signing_input}.{b64url_encode(signature)}, k={vapid_public_key_b64(key)}"


def _hmac_sha256(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def derive_content_keys(ecdh_secret: bytes, auth_secret: bytes, ua_public: bytes, as_public: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """RFC 8291 section 3.4: `(content-encryption key, nonce)`; shared by encryption and the tests' decryption."""
    prk_key = _hmac_sha256(auth_secret, ecdh_secret)
    ikm = _hmac_sha256(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac_sha256(salt, ikm)
    cek = _hmac_sha256(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac_sha256(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    return cek, nonce


def encrypt_payload(
    plaintext: bytes,
    ua_public: bytes,
    auth_secret: bytes,
    *,
    as_private: ec.EllipticCurvePrivateKey | None = None,
    salt: bytes | None = None,
) -> bytes:
    """Encrypt one message as a single RFC 8188 `aes128gcm` record (key and salt are injectable for test vectors)."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    record_size = 4096
    if len(plaintext) > record_size - 17:
        raise ValueError("push payload too large for one record")
    sender_key = as_private or ec.generate_private_key(ec.SECP256R1())
    salt_bytes = salt or os.urandom(16)
    as_public = _public_point_bytes(sender_key.public_key())
    ecdh_secret = sender_key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public))
    cek, nonce = derive_content_keys(ecdh_secret, auth_secret, ua_public, as_public, salt_bytes)
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    return salt_bytes + record_size.to_bytes(4, "big") + bytes([len(as_public)]) + as_public + ciphertext


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def send_push(
    subscription: dict[str, Any],
    message: dict[str, Any],
    vapid_key: ec.EllipticCurvePrivateKey,
    *,
    timeout: float = SEND_TIMEOUT_SEC,
) -> int:
    """POST one encrypted message to the subscription's push service; returns the HTTP status."""
    endpoint = validate_endpoint(subscription["endpoint"])
    body = encrypt_payload(
        json.dumps(message, separators=(",", ":")).encode("utf-8"),
        b64url_decode(subscription["p256dh"]),
        b64url_decode(subscription["auth"]),
    )
    request = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": vapid_authorization(vapid_key, endpoint),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(PUSH_TTL_SEC),
            "Urgency": "normal",
        },
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return int(response.status)
    except HTTPError as exc:
        return int(exc.code)


def _truncate(text: str) -> str:
    if len(text) > MAX_BODY_CHARS:
        return text[: MAX_BODY_CHARS - 1].rstrip() + "…"
    return text


def landing_message(store: FactoryStore, landing: dict[str, Any]) -> dict[str, Any]:
    """The one owner of a landing's notification text; the web UI feed renders this same `body`."""
    summaries: list[str] = []
    for item_id in landing["items"]:
        row = store.get_item(str(item_id))
        text = ((row.human_summary or row.title) if row is not None else "") or str(item_id)
        summaries.append(" ".join(text.split()))
    body = _truncate("; ".join(summaries) or "Factory landing")
    return {
        "title": "Landed on master",
        "body": f"{body} ({landing['landed_sha'][:7]})",
        "tag": f"landing-{landing['id']}",
        "url": "/item/" + quote(str(landing["items"][0]), safe="") if landing["items"] else "/",
    }


def decision_url(event: dict[str, Any]) -> str:
    item = str(event.get("item") or "")
    return "/item/" + quote(item, safe="") if item and item != "_fleet" else "/"


def needs_you_message(event: dict[str, Any]) -> dict[str, Any]:
    """The one owner of a needs-you notification's text; the web UI feed renders this same `body`."""
    item = " ".join(str(event["item"]).split())
    summary = " ".join(str(event["summary"]).split())
    body = _truncate(f"{item}: {summary}" if item and summary else (item or summary or "A factory item needs you"))
    return {
        "title": "Needs your decision",
        "body": body,
        "tag": f"needs-you-{event['id']}",
        "url": decision_url(event),
    }


def _warn(text: str) -> None:
    print(f"warning: push: {text}", file=sys.stderr, flush=True)


def send_recorded(store: FactoryStore, subscription: dict[str, Any], *, stream: str,
                  event_id: int, message: dict[str, Any], sender: Sender) -> tuple[int, str]:
    """Keep push-service acceptance distinct from device display and failed delivery."""
    try:
        status = sender(subscription, message)
        error = "" if 200 <= status < 300 else f"HTTP {status}"
    except Exception as exc:
        status, error = 0, f"{type(exc).__name__}: {exc}"
    fingerprint = hashlib.sha256(str(subscription['endpoint']).encode()).hexdigest()
    with store._conn:
        store._conn.execute('INSERT INTO push_attempts(stream,event_id,subscription_hash,attempted_at,http_status,error) VALUES(?,?,?,?,?,?)',
            (stream,event_id,fingerprint,time.time(),status,error))
    return status,error


def pending_push_rows(store: FactoryStore, sub: dict[str, Any], stream: str) -> list[dict[str, Any]]:
    """Filter retry cooldowns before the send limit; failed rows cannot hide later events."""
    fingerprint = hashlib.sha256(str(sub['endpoint']).encode()).hexdigest()
    if stream == 'needs_you':
        candidates = store.list_pending_decision_pushes(str(sub['endpoint']), limit=None)
    else:
        candidates = []
        rows = store._conn.execute("""SELECT l.*, a.http_status AS last_status, a.attempted_at AS last_attempt
            FROM landings l LEFT JOIN push_attempts a ON a.id=(
              SELECT MAX(id) FROM push_attempts WHERE stream='landing' AND event_id=l.id AND subscription_hash=?)
            WHERE l.gate_exit_code=0 AND l.landed_sha IS NOT NULL AND l.landed_sha!=''
              AND ((l.id>? AND a.id IS NULL) OR (a.id IS NOT NULL AND
                (a.http_status<200 OR a.http_status>=300) AND a.http_status NOT IN (404,410) AND a.attempted_at>=?))
            ORDER BY l.id""", (fingerprint,int(sub['last_landing_id'] or 0),sub['created_at'])).fetchall()
        for row in rows:
            value=dict(row);value['items']=json.loads(value['items_json'])
            failures=store._conn.execute("""SELECT COUNT(*) FROM push_attempts WHERE stream='landing'
                AND event_id=? AND subscription_hash=? AND id>COALESCE((SELECT MAX(id) FROM push_attempts
                 WHERE stream='landing' AND event_id=? AND subscription_hash=? AND http_status>=200 AND http_status<300),0)""",
                 (value['id'],fingerprint,value['id'],fingerprint)).fetchone()[0]
            value['delivery_failures']=failures
            candidates.append(value)
    selected=[]
    for row in candidates:
        if int(row['delivery_failures'])>=MAX_SEND_ATTEMPTS:
            last=store._conn.execute('SELECT attempted_at FROM push_attempts WHERE stream=? AND event_id=? AND subscription_hash=? ORDER BY id DESC LIMIT 1',
                (stream,row['id'],fingerprint)).fetchone()
            if last and time.time()-last['attempted_at']<RETRY_BACKOFF_SEC:continue
        selected.append(row)
        if len(selected)>=MAX_LANDINGS_PER_TICK:break
    return selected


def _notify_stream(
    config: FactoryConfig,
    store: FactoryStore,
    *,
    stream: str,
    pending: Callable[[int], list[dict[str, Any]]],
    message: Callable[[dict[str, Any]], dict[str, Any]],
    sender: Sender | None,
) -> int:
    """Push every not-yet-notified row of one stream to every subscription; returns pushes delivered.

    Bounded per call (rows per subscription, per-request timeout, overall time budget). A row that fails
    `MAX_SEND_ATTEMPTS` times backs off without being marked delivered; 404/410 removes the subscription.
    """
    subscriptions = store.list_push_subscriptions()
    if not subscriptions:
        return 0
    position_key = f"push_next_subscription_{stream}"
    next_endpoint = store.get_flag(position_key)
    if next_endpoint:
        index = next((i for i, sub in enumerate(subscriptions) if sub["endpoint"] == next_endpoint), 0)
        subscriptions = subscriptions[index:] + subscriptions[:index]
    cursor_col, failures_col = FactoryStore.PUSH_STREAM_COLUMNS[stream]
    deadline = time.monotonic() + NOTIFY_BUDGET_SEC
    delivered = 0
    for sub_index, sub in enumerate(subscriptions):
        endpoint = str(sub["endpoint"])
        host = urlparse(endpoint).hostname
        failures = int(sub[failures_col])
        rows = pending_push_rows(store, sub, stream)
        for row in rows:
            if stream == "needs_you":
                if not store._decision_is_blocking(row):
                    continue
            failures = int(row["delivery_failures"])
            if time.monotonic() >= deadline:
                _warn(f"time budget used up; remaining {stream} pushes wait for the next tick")
                return delivered
            # Persist the next device before I/O so even killed delivery cannot starve it.
            store.set_flag(position_key, str(subscriptions[(sub_index + 1) % len(subscriptions)]["endpoint"]))
            if sender is None:
                vapid_key = load_or_create_vapid_key(config.state_db_path.parent)
                sender = lambda s, m: send_push(s, m, vapid_key)  # noqa: E731
            status,error = send_recorded(store, sub, stream=stream, event_id=row['id'],
                                         message=message(row), sender=sender)
            if status in (404, 410):
                store.delete_push_subscription(endpoint)
                _warn(f"removed expired subscription at {host} (HTTP {status})")
                break
            if not error:
                delivered += 1
                failures = 0
                if stream == "needs_you":
                    store.record_decision_push(endpoint, row["id"], failures=0, completed=True)
                else:
                    store.set_push_progress(endpoint, stream=stream, last_id=row["id"], failures=0)
                continue
            failures += 1
            if failures < MAX_SEND_ATTEMPTS:
                _warn(f"{stream} {row['id']} to {host} failed (attempt {failures}/{MAX_SEND_ATTEMPTS}): {error}")
                if stream == "needs_you":
                    store.record_decision_push(endpoint, row["id"], failures=failures, completed=False)
                else:
                    store.set_push_progress(endpoint, stream=stream, last_id=int(row["id"]) - 1, failures=failures)
                continue
            _warn(f"{stream} {row['id']} to {host} still pending after {failures} attempts; retry in 15 minutes: {error}")
            if stream == "needs_you":
                store.record_decision_push(endpoint, row["id"], failures=MAX_SEND_ATTEMPTS, completed=False)
            else:
                store.set_push_progress(endpoint, stream=stream, last_id=int(row["id"])-1, failures=MAX_SEND_ATTEMPTS)
            continue
    return delivered


def notify_landings(config: FactoryConfig, store: FactoryStore, *, sender: Sender | None = None) -> int:
    """Push every not-yet-notified successful landing to every subscription; returns pushes delivered."""
    return _notify_stream(
        config,
        store,
        stream="landing",
        pending=lambda after: store.list_successful_landings_after(after, limit=MAX_LANDINGS_PER_TICK),
        message=lambda landing: landing_message(store, landing),
        sender=sender,
    )


def notify_needs_you(config: FactoryConfig, store: FactoryStore, *, sender: Sender | None = None) -> int:
    """Push current blocking decisions once per device, including questions activated out of order.

    A fixed subscription baseline excludes old history; per-event receipts prevent duplicates.
    """
    return _notify_stream(
        config,
        store,
        stream="needs_you",
        pending=lambda after: store.list_open_needs_you(after_id=after, notify_only=True, limit=MAX_LANDINGS_PER_TICK),
        message=needs_you_message,
        sender=sender,
    )



def spawn_delivery(config: FactoryConfig, store: FactoryStore) -> None:
    """Delivery owns a separate process/lock; never retain the dispatcher's tick lock."""
    import subprocess

    if not store.list_push_subscriptions():
        return
    subprocess.Popen(
        [sys.executable, "-B", "-m", "factory.push", str(config.state_db_path.resolve())],
        cwd=Path(__file__).resolve().parent.parent,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def deliver_pending(state_db_path: Path) -> None:
    """Single delivery owner with a hard process deadline, including DNS and TLS stalls."""
    import fcntl
    import signal

    with (state_db_path.parent / "push.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(45)
        store = FactoryStore(state_db_path)
        try:
            config = FactoryConfig(state_db_path=state_db_path,
                worktrees_root=state_db_path.parent, score_gaps_dir=state_db_path.parent)
            streams = [notify_landings, notify_needs_you]
            if store.get_flag("push_first_stream") == "needs_you":
                streams.reverse()
            store.set_flag("push_first_stream", "landing" if streams[0] == notify_needs_you else "needs_you")
            for notify in streams:
                try:
                    notify(config, store)
                except Exception as exc:
                    _warn(f"delivery failed: {type(exc).__name__}: {exc}")
        finally:
            store.close()
            signal.alarm(0)


if __name__ == "__main__":
    deliver_pending(Path(sys.argv[1]))
