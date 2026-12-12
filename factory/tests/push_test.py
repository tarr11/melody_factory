"""Landing Web Push: RFC 8291 encryption, VAPID, the subscribe endpoint, and once-only tick delivery."""

from __future__ import annotations

from contextlib import closing, redirect_stderr
from dataclasses import replace
import html as html_lib
import http.client
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from factory import push
from factory.bandit import PoolQuotaSnapshot
from factory.config import FactoryConfig, _parse_web_extra_hosts
from factory.dispatcher import Dispatcher
from factory.state import FactoryStore
from factory.web import create_web_server


def _private_key_from_b64(text: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(push.b64url_decode(text), "big"), ec.SECP256R1())


def _decrypt(message: bytes, ua_private: ec.EllipticCurvePrivateKey, auth_secret: bytes) -> bytes:
    """Receiver side of RFC 8291: parse the aes128gcm header, derive keys from the UA private key, open the record."""
    salt, record_size, key_len = message[:16], int.from_bytes(message[16:20], "big"), message[20]
    as_public, ciphertext = message[21 : 21 + key_len], message[21 + key_len :]
    assert record_size == 4096 and key_len == 65
    ecdh_secret = ua_private.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ua_public = push._public_point_bytes(ua_private.public_key())
    cek, nonce = push.derive_content_keys(ecdh_secret, auth_secret, ua_public, as_public, salt)
    padded = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert padded.endswith(b"\x02")
    return padded[:-1]


def _browser_subscription(host: str = "fcm.googleapis.com", suffix: str = "abc") -> tuple[dict, ec.EllipticCurvePrivateKey]:
    ua_private = ec.generate_private_key(ec.SECP256R1())
    sub = {
        "endpoint": f"https://{host}/fcm/send/{suffix}",
        "keys": {
            "p256dh": push.b64url_encode(push._public_point_bytes(ua_private.public_key())),
            "auth": push.b64url_encode(bytes(range(16))),
        },
    }
    return sub, ua_private


class PushCryptoTest(unittest.TestCase):
    def test_encrypted_payload_decrypts_with_the_subscription_private_key(self) -> None:
        sub, ua_private = _browser_subscription()
        plaintext = json.dumps({"title": "Landed on master", "body": "Blog comments (abc1234)"}).encode("utf-8")
        message = push.encrypt_payload(plaintext, push.b64url_decode(sub["keys"]["p256dh"]), bytes(range(16)))
        self.assertNotIn(b"Landed", message)
        self.assertEqual(_decrypt(message, ua_private, bytes(range(16))), plaintext)

    def test_rfc8291_appendix_a_vector(self) -> None:
        message = push.encrypt_payload(
            b"When I grow up, I want to be a watermelon",
            push.b64url_decode("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"),
            push.b64url_decode("BTBZMqHH6r4Tts7J_aSIgg"),
            as_private=_private_key_from_b64("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"),
            salt=push.b64url_decode("DGv6ra1nlYgDCS1FRnbzlw"),
        )
        self.assertEqual(
            push.b64url_encode(message),
            "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_"
            "yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN",
        )

    def test_vapid_jwt_verifies_with_the_published_public_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            key = push.load_or_create_vapid_key(Path(tmp))
            key_file = Path(tmp) / push.VAPID_KEY_FILENAME
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
            again = push.load_or_create_vapid_key(Path(tmp))
            self.assertEqual(push.vapid_public_key_b64(again), push.vapid_public_key_b64(key))

            header = push.vapid_authorization(key, "https://fcm.googleapis.com/fcm/send/abc", now=1_000_000.0)
            self.assertTrue(header.startswith("vapid t="))
            token, public_b64 = header[len("vapid t=") :].split(", k=")
            head_b64, claims_b64, sig_b64 = token.split(".")
            self.assertEqual(json.loads(push.b64url_decode(head_b64)), {"typ": "JWT", "alg": "ES256"})
            claims = json.loads(push.b64url_decode(claims_b64))
            self.assertEqual(claims["aud"], "https://fcm.googleapis.com")
            self.assertEqual(claims["exp"], 1_000_000 + push.VAPID_TTL_SEC)
            self.assertLessEqual(push.VAPID_TTL_SEC, 24 * 3600)
            self.assertTrue(claims["sub"].startswith(("https://", "mailto:")))
            signature = push.b64url_decode(sig_b64)
            self.assertEqual(len(signature), 64)
            public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.b64url_decode(public_b64))
            der = encode_dss_signature(int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big"))
            public_key.verify(der, f"{head_b64}.{claims_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))

    def test_send_push_posts_decryptable_body_with_vapid_headers(self) -> None:
        sub, ua_private = _browser_subscription()
        stored = {"endpoint": sub["endpoint"], **sub["keys"]}
        seen: dict = {}

        class _Resp:
            status = 201

            def __enter__(self) -> "_Resp":
                return self

            def __exit__(self, *exc: object) -> None:
                return None

        def fake_open(request, timeout):  # noqa: ANN001
            seen["request"], seen["timeout"] = request, timeout
            return _Resp()

        with mock.patch.object(push._OPENER, "open", fake_open):
            status = push.send_push(stored, {"title": "Landed on master"}, ec.generate_private_key(ec.SECP256R1()))
        self.assertEqual(status, 201)
        request = seen["request"]
        self.assertEqual(request.full_url, sub["endpoint"])
        self.assertEqual(request.get_header("Content-encoding"), "aes128gcm")
        self.assertTrue(request.get_header("Authorization").startswith("vapid t="))
        self.assertEqual(request.get_header("Ttl"), str(push.PUSH_TTL_SEC))
        self.assertLessEqual(seen["timeout"], 5.0)
        self.assertEqual(json.loads(_decrypt(request.data, ua_private, bytes(range(16)))), {"title": "Landed on master"})


class PushSubscribeEndpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = replace(
            FactoryConfig.default_for_root(Path(self._tmp.name)),
            web_extra_hosts=_parse_web_extra_hosts(["Factory.Example.ts.net:8443"]),
        )
        self.server = create_web_server(self.cfg, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        status, body = self._request("GET", "/push/config")
        self.assertEqual(status, 200)
        self.push_config = json.loads(body)

    def _request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()

    def _post_json(self, path: str, data: object, **extra: str) -> tuple[int, bytes]:
        headers = {"Content-Type": "application/json", "X-Factory-CSRF": self.push_config["csrf"], **extra}
        return self._request("POST", path, json.dumps(data).encode("utf-8"), headers)

    def _stored(self) -> list[dict]:
        store = FactoryStore(self.cfg.state_db_path)
        try:
            return store.list_push_subscriptions()
        finally:
            store.close()

    def test_pwa_shell_is_served(self) -> None:
        status, page = self._request("GET", "/")
        self.assertEqual(status, 200)
        html = page.decode("utf-8")
        for needle in ('rel="manifest" href="/manifest.webmanifest"', 'name="theme-color"', 'name="apple-mobile-web-app-capable"', 'id="push-btn"', "visibilitychange", "location.reload()"):
            self.assertIn(needle, html)
        self.assertNotIn("<form", html)
        status, manifest = self._request("GET", "/manifest.webmanifest")
        self.assertEqual(status, 200)
        parsed = json.loads(manifest)
        self.assertEqual(parsed["display"], "standalone")
        for icon in parsed["icons"]:
            icon_status, png = self._request("GET", icon["src"])
            self.assertEqual(icon_status, 200)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        status, worker = self._request("GET", "/sw.js")
        self.assertEqual(status, 200)
        self.assertIn(b"showNotification", worker)
        self.assertIn(b"notificationclick", worker)
        self.assertIn(b"skipWaiting", worker)  # an edited worker must replace the installed one
        # The page hands the browser the same VAPID public key the sender signs with.
        key = push.load_or_create_vapid_key(self.cfg.state_db_path.parent)
        self.assertEqual(self.push_config["public_key"], push.vapid_public_key_b64(key))

    def test_valid_subscription_is_stored_and_can_be_removed(self) -> None:
        sub, _ = _browser_subscription("web.push.apple.com")
        self.assertEqual(self._post_json("/push/subscribe", sub)[0], 200)
        self.assertEqual(self._post_json("/push/subscribe", sub)[0], 200)
        rows = self._stored()
        self.assertEqual([r["endpoint"] for r in rows], [sub["endpoint"]])
        self.assertEqual(rows[0]["p256dh"], sub["keys"]["p256dh"])
        self.assertEqual(self._post_json("/push/unsubscribe", {"endpoint": sub["endpoint"]})[0], 200)
        self.assertEqual(self._stored(), [])

    def test_bad_subscriptions_are_rejected_and_nothing_is_stored(self) -> None:
        good, _ = _browser_subscription()
        cases = {
            "unknown host": {**good, "endpoint": "https://evil.example.com/push/abc"},
            "suffix lookalike": {**good, "endpoint": "https://evilfcm.googleapis.com.attacker.net/x"},
            "not https": {**good, "endpoint": "http://fcm.googleapis.com/fcm/send/abc"},
            "credentials": {**good, "endpoint": "https://user:pw@fcm.googleapis.com/fcm/send/abc"},
            "custom port": {**good, "endpoint": "https://fcm.googleapis.com:8443/fcm/send/abc"},
            "short auth": {**good, "keys": {**good["keys"], "auth": "AAAA"}},
            "bad point": {**good, "keys": {**good["keys"], "p256dh": push.b64url_encode(b"\x04" + bytes(64))}},
            "missing keys": {"endpoint": good["endpoint"]},
            "not an object": ["nope"],
        }
        for label, data in cases.items():
            with self.subTest(label):
                self.assertEqual(self._post_json("/push/subscribe", data)[0], 400)
        oversize = {**good, "padding": "x" * push.MAX_SUBSCRIPTION_BODY_BYTES}
        self.assertEqual(self._post_json("/push/subscribe", oversize)[0], 413)
        self.assertEqual(self._request("POST", "/push/subscribe", b"{not json", {"Content-Type": "application/json", "X-Factory-CSRF": self.push_config["csrf"]})[0], 400)
        self.assertEqual(self._stored(), [])

    def test_subscribe_keeps_the_ui_origin_and_csrf_protections(self) -> None:
        good, _ = _browser_subscription()
        body = json.dumps(good).encode("utf-8")
        json_headers = {"Content-Type": "application/json", "X-Factory-CSRF": self.push_config["csrf"]}
        self.assertEqual(self._request("POST", "/push/subscribe", body, {"Content-Type": "application/json"})[0], 403)
        self.assertEqual(self._request("POST", "/push/subscribe", body, {**json_headers, "X-Factory-CSRF": "wrong"})[0], 403)
        self.assertEqual(self._request("POST", "/push/subscribe", body, {**json_headers, "Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self._post_json("/push/subscribe", good, Origin="https://evil.example.com")[0], 403)
        self.assertEqual(self._post_json("/push/subscribe", good, **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self._post_json("/push/subscribe", good, Host="evil.example.com")[0], 403)
        self.assertEqual(self._stored(), [])
        # The configured HTTPS front (web_extra_hosts) is accepted as Host and Origin; nothing else new is.
        fronted = {"Host": "factory.example.ts.net:8443", "Origin": "https://factory.example.ts.net:8443"}
        self.assertEqual(self._request("GET", "/api/health", headers={"Host": fronted["Host"]})[0], 200)
        self.assertEqual(self._request("GET", "/api/health", headers={"Host": "factory.example.ts.net"})[0], 403)
        self.assertEqual(self._post_json("/push/subscribe", good, **fronted)[0], 200)
        self.assertEqual(len(self._stored()), 1)

    def test_every_other_post_is_still_refused(self) -> None:
        for path in ("/", "/feed", "/action/approve", "/push", "/push/subscribe/extra", "/push/config", "/api/status"):
            with self.subTest(path):
                self.assertEqual(self._post_json(path, {"item": "x"})[0], 405)

    def test_feed_lists_landings_newest_first_with_exactly_the_pushed_text(self) -> None:
        pushed: list[dict] = []
        store = FactoryStore(self.cfg.state_db_path)
        try:
            store.upsert_item("R1-01.01", "Internal title", human_summary="Readers can <b>comment</b> & reply")
            store.upsert_item("R1-01.02", "Faster page loads")
            endpoint, p256dh, auth = push.validate_subscription(_browser_subscription()[0])
            store.upsert_push_subscription(endpoint=endpoint, p256dh=p256dh, auth=auth, max_subscriptions=4)
            landings = (
                (["R1-01.01", "unknown-item"], "a" * 40, 0),
                (["R1-01.01"], None, 1),  # failed gate: not a landing
                (["R1-01.02"], "b" * 40, 0),
            )
            for items, sha, rc in landings:
                store.record_landing(candidate_sha=sha or "c" * 40, landed_sha=sha, items=items, gate_exit_code=rc, duration_sec=1.0)
            push.notify_landings(self.cfg, store, sender=lambda _sub, message: pushed.append(message) or 201)
        finally:
            store.close()
        bodies = [message["body"] for message in pushed]
        self.assertEqual(bodies, ["Readers can <b>comment</b> & reply; unknown-item (aaaaaaa)", "Faster page loads (bbbbbbb)"])
        self.assertEqual([message["url"] for message in pushed], ["/item/R1-01.01", "/item/R1-01.02"])

        status, raw = self._request("GET", "/feed")
        self.assertEqual(status, 200)
        page = raw.decode("utf-8")
        self.assertIn('<a href="/feed" class="active">Feed</a>', page)
        feed = page.split("<h2>Landed on Master</h2>", 1)[1].split('id="push-btn"', 1)[0]
        self.assertNotIn("<b>", feed)  # item text is escaped, never markup
        import re
        entries = [html_lib.unescape(re.sub(r"<[^>]*>", "", chunk.split("</div>", 1)[0].split("<p>", 1)[0].split(">", 1)[1]))
                   for chunk in feed.split("overflow-wrap:anywhere;")[1:]]
        self.assertIn("href='/item/R1-01.01'", feed)
        self.assertIn("href='/item/R1-01.02'", feed)
        self.assertNotIn("href='/item/unknown-item'", feed)
        self.assertEqual(entries, bodies[::-1])  # newest first, the failed gate absent, text identical to the push
        self.assertNotIn("ccccccc", feed)

    def test_feed_shows_open_needs_you_items_escaped_above_landings(self) -> None:
        store = FactoryStore(self.cfg.state_db_path)
        try:
            store.upsert_item("R5-91.03-S2", "Choose scope", requires_spec=False)
            store.update_item_state("R5-91.03-S2", status="parked_for_doug", park_reason="Pick <script>x</script> & go")
            store.add_inbox_event(category="needs_you", item="R5-91.03-S2", summary="Pick <script>x</script> & go", detail="", push_notify=True)
            done = store.add_inbox_event(category="needs_you", item="FX-01", summary="Already decided", detail="")
            store.resolve_inbox_event(done, "ok")
            store.add_inbox_event(category="budget_trip", item="FX-02", summary="Not a decision", detail="")
            store.record_landing(candidate_sha="a" * 40, landed_sha="a" * 40, items=["L-1"], gate_exit_code=0, duration_sec=1.0)
        finally:
            store.close()
        page = self._request("GET", "/feed")[1].decode("utf-8")
        card = page.split("<h2>Needs Your Decision</h2>", 1)[1].split("<h2>Landed on Master</h2>", 1)
        self.assertEqual(len(card), 2)  # needs-you card sits above the landings card
        self.assertIn("R5-91.03-S2: Pick &lt;script&gt;x&lt;/script&gt; &amp; go", card[0])
        self.assertNotIn("<script>x", page)
        self.assertNotIn("Already decided", page)
        self.assertNotIn("Not a decision", page)
        self.assertIn("L-1 (aaaaaaa)", card[1])

    def test_subscription_count_is_capped(self) -> None:
        for n in range(push.MAX_SUBSCRIPTIONS):
            self.assertEqual(self._post_json("/push/subscribe", _browser_subscription(suffix=f"dev{n}")[0])[0], 200)
        self.assertEqual(self._post_json("/push/subscribe", _browser_subscription(suffix="one-too-many")[0])[0], 409)
        self.assertEqual(len(self._stored()), push.MAX_SUBSCRIPTIONS)

    def test_extra_hosts_config_rejects_urls(self) -> None:
        self.assertEqual(_parse_web_extra_hosts(None), ())
        for bad in ("https://factory.example.ts.net", "factory.example.ts.net/path", "a b"):
            with self.subTest(bad), self.assertRaises(ValueError):
                _parse_web_extra_hosts([bad])


class _PushFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = FactoryConfig.default_for_root(Path(self._tmp.name))
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_item("R1-01.01", "Internal title", human_summary="Readers can   comment on blog posts")
        self.store.upsert_item("R1-01.02", "Faster page loads")
        self.sent: list[tuple[str, dict]] = []
        self.statuses: list[object] = []

    def _sender(self, sub: dict, message: dict) -> int:
        self.sent.append((sub["endpoint"], message))
        outcome = self.statuses.pop(0) if self.statuses else 201
        if isinstance(outcome, Exception):
            raise outcome
        return int(outcome)  # type: ignore[call-overload]

    def _subscribe(self, suffix: str = "abc") -> str:
        endpoint, p256dh, auth = push.validate_subscription(_browser_subscription(suffix=suffix)[0])
        self.assertTrue(self.store.upsert_push_subscription(endpoint=endpoint, p256dh=p256dh, auth=auth, max_subscriptions=4))
        return endpoint

    def _land(self, items: list[str], *, sha: str | None = "0123456789abcdef0123456789abcdef01234567", rc: int = 0) -> int:
        return self.store.record_landing(candidate_sha=sha or "f" * 40, landed_sha=sha, items=items, gate_exit_code=rc, duration_sec=1.0)


class LandingNotificationTest(_PushFixture):

    def _notify(self) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stderr(err):
            delivered = push.notify_landings(self.cfg, self.store, sender=self._sender)
        return delivered, err.getvalue()

    def test_landing_is_pushed_exactly_once_with_plain_english_body(self) -> None:
        self._land(["R1-01.02"])  # landed before the device subscribed: never replayed
        endpoint = self._subscribe()
        self._land(["R1-01.01"], sha=None, rc=1)  # failed gate: not a landing
        landing_id = self._land(["R1-01.01", "R1-01.02", "unknown-item"])
        self.assertEqual(self._notify()[0], 1)
        self.assertEqual(
            self.sent,
            [
                (
                    endpoint,
                    {
                        "title": "Landed on master",
                        "body": "Readers can comment on blog posts; Faster page loads; unknown-item (0123456)",
                        "tag": f"landing-{landing_id}",
                        "url": "/item/R1-01.01",
                    },
                )
            ],
        )
        self.assertEqual(self._notify(), (0, ""))
        self.assertEqual(len(self.sent), 1)

    def test_each_device_gets_each_landing_once_across_ticks(self) -> None:
        first, second = self._subscribe("one"), self._subscribe("two")
        for n in range(push.MAX_LANDINGS_PER_TICK + 1):
            self._land(["R1-01.02"], sha=f"{n:040x}")
        self._notify()
        self._notify()
        self._notify()
        tags = lambda endpoint: [m["tag"] for e, m in self.sent if e == endpoint]  # noqa: E731
        self.assertEqual(len(tags(first)), push.MAX_LANDINGS_PER_TICK + 1)
        self.assertEqual(len(set(tags(first))), push.MAX_LANDINGS_PER_TICK + 1)
        self.assertEqual(sorted(tags(first)), sorted(tags(second)))

    def test_failed_send_remains_pending_and_retries_after_backoff(self) -> None:
        self._subscribe()
        self._land(["R1-01.01"])
        self.statuses = [TimeoutError("timed out"), 503, 500]
        logs = []
        for _ in range(push.MAX_SEND_ATTEMPTS):
            delivered, log = self._notify()
            self.assertEqual(delivered, 0)
            logs.append(log)
        self.assertIn("attempt 1/3", logs[0])
        self.assertIn("TimeoutError", logs[0])
        self.assertIn("HTTP 503", logs[1])
        self.assertIn("still pending after 3 attempts", logs[2])
        self.assertEqual(len(self.sent), push.MAX_SEND_ATTEMPTS)
        self.assertEqual(self._notify(), (0, ""))
        self.assertEqual(len(self.sent), push.MAX_SEND_ATTEMPTS)
        receipts=self.store._conn.execute('SELECT http_status FROM push_attempts ORDER BY id').fetchall()
        self.assertEqual([r[0] for r in receipts],[0,503,500])
        self.assertEqual(self.store.list_push_subscriptions()[0]['failures'],3)
        self.statuses=[201]
        with mock.patch('factory.push.time.time',return_value=push.time.time()+push.RETRY_BACKOFF_SEC+1):
            self.assertEqual(self._notify()[0],1)
        self.assertEqual(self._notify()[0],0)
        self.assertEqual(self.store._conn.execute('SELECT http_status FROM push_attempts ORDER BY id DESC LIMIT 1').fetchone()[0],201)

    def test_failed_landing_does_not_block_later_landing(self):
        self._subscribe()
        self._land(["R1-01.01"])
        self._land(["R1-01.02"],sha="a"*40)
        self.statuses=[503,201]
        self.assertEqual(self._notify()[0],1)
        failed_tag=self.sent[0][1]['tag'];good_tag=self.sent[1][1]['tag']
        self.statuses=[201]
        self.assertEqual(self._notify()[0],1)
        self.assertEqual(self.sent[-1][1]['tag'],failed_tag)
        self.assertEqual(sum(m['tag']==good_tag for _,m in self.sent),1)
        self.assertEqual(self._notify()[0],0)

    def test_gone_subscription_is_removed(self) -> None:
        for status in (404, 410):
            with self.subTest(status):
                self._subscribe(f"gone{status}")
                self._land(["R1-01.01"])
                self.statuses = [status]
                delivered, log = self._notify()
                self.assertEqual(delivered, 0)
                self.assertIn("removed expired subscription", log)
                self.assertEqual(self.store.list_push_subscriptions(), [])

    def test_tick_launches_delivery_without_network_and_survives_launch_failure(self):
        self._subscribe()
        self._land(["R1-01.01"])
        quotas = {"codex": PoolQuotaSnapshot("codex", 90.0, 4.0), "agy": PoolQuotaSnapshot("agy", 90.0, 4.0)}
        with mock.patch("subprocess.Popen") as launch, mock.patch.object(push, "send_push") as send:
            Dispatcher(self.cfg, self.store).tick(quotas=quotas)
            send.assert_not_called()
            self.assertTrue(launch.call_args.kwargs["close_fds"])
            self.assertTrue(launch.call_args.kwargs["start_new_session"])
        err = io.StringIO()
        with mock.patch.object(push, "spawn_delivery", side_effect=OSError("boom")), redirect_stderr(err):
            Dispatcher(self.cfg, self.store).tick(quotas=quotas)
        self.assertIn("push launch failed", err.getvalue())

    def test_slow_first_device_does_not_starve_later_devices(self):
        first = self._subscribe("first")
        second = self._subscribe("second")
        self._land(["R1-01.01"])
        clock = [0.0]
        seen = []
        def slow(sub, message):
            seen.append(sub["endpoint"])
            clock[0] += push.NOTIFY_BUDGET_SEC + 1
            return 503
        with mock.patch.object(push.time, "monotonic", side_effect=lambda: clock[0]):
            push.notify_landings(self.cfg, self.store, sender=slow)
            push.notify_landings(self.cfg, self.store, sender=slow)
        self.assertEqual(seen, [first, second])


class NeedsYouNotificationTest(_PushFixture):
    def _needs(self, item: str = "R5-91.03-S2", summary: str = "Product Proxy parked a gap repair", *, notify: bool = True, category: str = "needs_you") -> int:
        self.store.upsert_item(item, item, requires_spec=False)
        self.store.update_item_state(item, status="parked_for_doug", park_reason=summary)
        return self.store.add_inbox_event(category=category, item=item, summary=summary, detail="d", push_notify=notify)

    def _notify_needs(self) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stderr(err):
            delivered = push.notify_needs_you(self.cfg, self.store, sender=self._sender)
        return delivered, err.getvalue()

    def test_new_event_is_pushed_once_per_subscription(self) -> None:
        first, second = self._subscribe("one"), self._subscribe("two")
        event_id = self._needs(summary="Product   Proxy parked\na gap repair")
        self.assertEqual(self._notify_needs()[0], 2)
        expected = {"title": "Needs your decision", "body": "R5-91.03-S2: Product Proxy parked a gap repair", "tag": f"needs-you-{event_id}", "url": "/item/R5-91.03-S2"}
        self.assertEqual(self.sent, [(first, expected), (second, expected)])
        self.assertEqual(self._notify_needs(), (0, ""))
        self.assertEqual(len(self.sent), 2)

    def test_newly_blocking_older_question_is_delivered_after_newer_question(self):
        self._subscribe()
        self.store.upsert_item('dep', 'Dependency', requires_spec=False)
        self.store.upsert_item('early', 'Early spec')
        self.store.set_item_edges('early', depends_on=['dep'])
        with self.store._conn:
            self.store._conn.execute("UPDATE work_items SET spec_text='current' WHERE item='early'")
        early = self.store.add_inbox_event(category='needs_you', item='early',
            summary='Approve Acceptance Spec for early', detail='current', push_notify=True)
        late = self._needs('late')
        self.assertEqual(self._notify_needs()[0], 1)
        self.assertEqual(self.sent[-1][1]['tag'], f'needs-you-{late}')
        self.store.update_item_state('dep', status='landed')
        self.assertEqual(self._notify_needs()[0], 1)
        self.assertEqual(self.sent[-1][1]['tag'], f'needs-you-{early}')
        self.assertEqual(self._notify_needs()[0], 0)

    def test_long_summary_is_truncated(self) -> None:
        self._subscribe()
        self._needs(summary="x" * 1000)
        self._notify_needs()
        body = self.sent[0][1]["body"]
        self.assertEqual(len(body), push.MAX_BODY_CHARS)
        self.assertTrue(body.endswith("…"))

    def test_unflagged_other_category_old_and_resolved_events_are_not_pushed(self) -> None:
        self._needs("FX-00", "old open decision")  # existed before subscribe
        self._subscribe()
        self._needs("A", notify=False)
        self._needs("B", category="budget_trip")
        self.store.resolve_inbox_event(self._needs("C"), "resolved before the tick")
        self.assertEqual(self._notify_needs(), (0, ""))
        self.assertEqual(self.sent, [])
        self._needs("D")
        self.assertEqual(self._notify_needs()[0], 1)
        self.assertEqual([m["body"].split(":")[0] for _, m in self.sent], ["D"])

    def test_existing_subscription_at_deploy_never_replays_old_events(self) -> None:
        endpoint = self._subscribe()
        self._needs("FX-00", "weeks-old open decision")
        # Simulate a pre-deploy row: the migration adds the column as NULL; reopening backfills the cursor.
        self.store._conn.execute("UPDATE push_subscriptions SET last_needs_you_id = NULL, needs_you_start_id = NULL")
        self.store._conn.commit()
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.assertEqual(self._notify_needs(), (0, ""))
        self._needs("NEW")
        self.assertEqual(self._notify_needs()[0], 1)
        self.assertEqual(self.sent[0][0], endpoint)

    def test_migration_preserves_attempts_for_an_unfinished_legacy_send(self):
        self._subscribe()
        event = self._needs()
        self.statuses = [503, 503, 503]
        self._notify_needs()
        self._notify_needs()
        with self.store._conn:
            self.store._conn.execute('DELETE FROM push_decision_deliveries')
            self.store._conn.execute('UPDATE push_subscriptions SET needs_you_start_id=NULL')
        self.store.close()
        self.store = FactoryStore(self.cfg.state_db_path)
        self.addCleanup(self.store.close)
        self.assertIn('still pending after 3 attempts', self._notify_needs()[1])
        self.assertEqual(self._notify_needs()[0], 0)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.store.list_push_subscriptions()[0]['last_needs_you_id'], event-1)
        self.assertEqual(self.store.list_pending_decision_pushes(self.store.list_push_subscriptions()[0]['endpoint'])[0]['id'],event)

    def test_cooling_decisions_do_not_hide_newer_decision(self):
        self._subscribe()
        for name in ('one','two','three'):self._needs(name)
        self.statuses=[503]*9
        for _ in range(3):self._notify_needs()
        fourth=self._needs('four')
        self.statuses=[201]
        self.assertEqual(self._notify_needs()[0],1)
        self.assertEqual(self.sent[-1][1]['tag'],f'needs-you-{fourth}')

    def test_sender_failure_is_retried_and_gone_subscription_removed(self) -> None:
        self._subscribe()
        self._needs()
        self.statuses = [OSError("down"), 201]
        delivered, log = self._notify_needs()
        self.assertEqual(delivered, 0)
        self.assertIn("attempt 1/3", log)
        self.assertEqual(self._notify_needs()[0], 1)
        self.assertEqual(self._notify_needs(), (0, ""))
        self._needs("GONE")
        self.statuses = [410]
        self.assertIn("removed expired subscription", self._notify_needs()[1])
        self.assertEqual(self.store.list_push_subscriptions(), [])

    def test_delivery_handles_both_streams_and_retries(self):
        self._subscribe()
        self._needs()
        self._land(["R1-01.01"])
        with mock.patch.object(push, "send_push", side_effect=lambda sub, msg, key: self._sender(sub, msg)):
            push.deliver_pending(self.cfg.state_db_path)
            push.deliver_pending(self.cfg.state_db_path)
        self.assertEqual(sorted(m["title"] for _, m in self.sent), ["Landed on master", "Needs your decision"])

    def test_resolved_failed_event_does_not_spend_next_events_retries(self):
        self._subscribe()
        old = self._needs("A")
        self.statuses = [503, 503, 503, 201]
        self._notify_needs()
        self._notify_needs()
        self.store.resolve_inbox_event(old, "answered")
        new = self._needs("B")
        self._notify_needs()
        sub = self.store.list_push_subscriptions()[0]
        self.assertEqual(sub["needs_you_failures"], 1)
        self.assertLess(sub["last_needs_you_id"], new)
        self.assertEqual(self._notify_needs()[0], 1)


if __name__ == "__main__":
    unittest.main()
