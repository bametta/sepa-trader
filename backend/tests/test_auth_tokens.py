"""Session tokens: signed and checked with PyJWT. Pins what login depends on: round trips, expiry, tampering, the fixed
algorithm, and that tokens signed the way the old library did still verify (so the swap logs nobody out)."""
import base64
import hashlib
import hmac
import json
import time
import types
import unittest
from datetime import timedelta

try:
    import bcrypt, pyotp, jwt                                  # noqa: E401  (present in the real image, not on every dev machine)
    HAVE_DEPS = True
except ImportError:
    HAVE_DEPS = False

from tests._loader import load

SECRET = "test-secret-key-0123456789abcdef-0123456789"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def hand_signed(payload: dict, secret: str = SECRET, alg: str = "HS256", digest=hashlib.sha256) -> str:
    """A compact JWT built by hand, the way any standards-following library (including the old one) produces it."""
    head = b64(json.dumps({"alg": alg, "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), digest).digest()
    return f"{head}.{body}.{b64(sig)}"


@unittest.skipUnless(HAVE_DEPS, "needs PyJWT, bcrypt and pyotp (installed in the real image)")
class TokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = types.ModuleType("app.config")
        cfg.settings = types.SimpleNamespace(secret_key=SECRET)
        cls.auth = load("auth", {"app.config": cfg})

    def test_access_token_round_trip(self):
        claims = self.auth.decode_token(self.auth.create_access_token(7, "admin"))
        self.assertEqual((claims["sub"], claims["role"], claims["type"]), ("7", "admin", "access"))

    def test_refresh_and_2fa_tokens_keep_their_type(self):
        self.assertEqual(self.auth.decode_token(self.auth.create_refresh_token(3))["type"], "refresh")
        self.assertEqual(self.auth.decode_token(self.auth.create_2fa_token(3))["type"], "2fa_pending")

    def test_expired_token_is_rejected(self):
        old = self.auth._make_token({"sub": "1", "type": "access"}, timedelta(seconds=-5))
        with self.assertRaises(self.auth.JWTError):
            self.auth.decode_token(old)

    def test_tampered_token_is_rejected(self):
        head, body, sig = self.auth.create_access_token(1, "user").split(".")
        forged = b64(json.dumps({"sub": "1", "role": "admin", "type": "access",
                                 "exp": int(time.time()) + 3600}).encode())
        with self.assertRaises(self.auth.JWTError):
            self.auth.decode_token(f"{head}.{forged}.{sig}")                      # edited claims, old signature

    def test_token_signed_with_another_secret_is_rejected(self):
        bad = hand_signed({"sub": "1", "type": "access", "exp": int(time.time()) + 600}, secret="someone-elses-secret-key-0123456789")
        with self.assertRaises(self.auth.JWTError):
            self.auth.decode_token(bad)

    def test_unsigned_token_is_rejected(self):
        head = b64(json.dumps({"alg": "none", "typ": "JWT"}).encode())
        body = b64(json.dumps({"sub": "1", "role": "admin", "type": "access", "exp": int(time.time()) + 600}).encode())
        with self.assertRaises(self.auth.JWTError):
            self.auth.decode_token(f"{head}.{body}.")

    def test_only_hs256_is_accepted(self):
        other = hand_signed({"sub": "1", "type": "access", "exp": int(time.time()) + 600}, alg="HS512", digest=hashlib.sha512)
        with self.assertRaises(self.auth.JWTError):
            self.auth.decode_token(other)

    def test_garbage_is_rejected_not_crashed_on(self):
        for junk in ("", "abc", "a.b.c", "....", "x" * 500):
            with self.subTest(junk=junk[:10]), self.assertRaises(self.auth.JWTError):
                self.auth.decode_token(junk)

    def test_hostile_payloads_are_rejected_not_crashed_on(self):
        """Unauthenticated callers control the token text, so nothing in it may raise anything but a JWT error
        (older PyJWT raised RecursionError on a deeply nested payload before the signature was even checked)."""
        head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        nested = b64(("[" * 100000 + "]" * 100000).encode())
        huge = b64(b"A" * 5_000_000)
        for name, body in (("deeply nested", nested), ("huge", huge)):
            with self.subTest(name), self.assertRaises(self.auth.JWTError):
                self.auth.decode_token(f"{head}.{body}.{b64(b'sig')}")

    def test_a_token_signed_the_old_way_still_verifies(self):
        """HS256, integer exp, string sub: exactly what the previous library issued. Existing sessions survive the swap."""
        old = hand_signed({"sub": "1", "role": "admin", "type": "access", "exp": int(time.time()) + 600})
        self.assertEqual(self.auth.decode_token(old)["sub"], "1")


if __name__ == "__main__":
    unittest.main()
