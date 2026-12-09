"""Password verification and signed admin sessions."""

import collections
import hashlib
import hmac
import math
import secrets
import threading
import time

import fastapi
import pydantic

from ..config import data

COOKIE_NAME = "npps4_admin_session"
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
LOGIN_FAILURE_LIMIT = 5
LOGIN_WINDOW_SECONDS = 60
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAX_MEMORY = 128 * 1024**2
SCRYPT_KEY_BYTES = 32


def _scrypt(password: str, salt: bytes, cost: int, block_size: int, parallelism: int, length: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=cost,
        r=block_size,
        p=parallelism,
        maxmem=SCRYPT_MAX_MEMORY,
        dklen=length,
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(32)
    key = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_KEY_BYTES)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${key.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, cost, block_size, parallelism, salt_hex, key_hex = encoded.split("$")
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(key_hex)
        if algorithm != "scrypt" or not salt or not 16 <= len(expected) <= 64:
            return False
        actual = _scrypt(password, salt, int(cost), int(block_size), int(parallelism), len(expected))
    except (ValueError, OverflowError):
        return False
    return hmac.compare_digest(actual, expected)


class LoginRequest(pydantic.BaseModel):
    password: str


class AdminAuth:
    def __init__(self, config: data._AdminAPI):
        self.config = config
        self.secret = (config.session_secret or secrets.token_hex(32)).encode("utf-8")
        self.failures: dict[str, collections.deque[float]] = {}
        self.login_lock = threading.Condition()
        self.active_logins: set[str] = set()

    def _verify_login(self, password: str, client_ip: str) -> None:
        if not self.config.admin_password_hash:
            raise fastapi.HTTPException(503, "Admin password is not configured")

        # Serialize attempts from the same IP while letting other IPs verify concurrently.
        with self.login_lock:
            self.login_lock.wait_for(lambda: client_ip not in self.active_logins)
            now = time.monotonic()
            threshold = now - LOGIN_WINDOW_SECONDS
            for address, attempts in list(self.failures.items()):
                while attempts and attempts[0] <= threshold:
                    attempts.popleft()
                if not attempts:
                    del self.failures[address]

            attempts = self.failures.get(client_ip)
            if attempts is not None and len(attempts) >= LOGIN_FAILURE_LIMIT:
                retry_after = math.ceil(attempts[0] + LOGIN_WINDOW_SECONDS - now)
                raise fastapi.HTTPException(
                    429, "Too many failed login attempts", headers={"Retry-After": str(retry_after)}
                )
            self.active_logins.add(client_ip)

        verified = None
        try:
            verified = verify_password(password, self.config.admin_password_hash)
        finally:
            with self.login_lock:
                if verified is False:
                    self.failures.setdefault(client_ip, collections.deque()).append(time.monotonic())
                self.active_logins.remove(client_ip)
                self.login_lock.notify_all()

        if not verified:
            raise fastapi.HTTPException(401, "Invalid password")

    def _sign(self, payload: str) -> str:
        return hmac.digest(self.secret, payload.encode("utf-8"), "sha256").hex()

    def create_token(self) -> tuple[str, int]:
        expires_at = int(time.time()) + self.config.session_ttl_seconds
        payload = f"{expires_at}.{secrets.token_hex(32)}"
        return f"{payload}.{self._sign(payload)}", expires_at

    def token_expiry(self, token: str) -> int | None:
        try:
            expiry, nonce, signature = token.split(".")
            if not expiry.isascii() or not expiry.isdecimal() or len(expiry) > 20 or len(nonce) != 64:
                return None
            if not signature.isascii() or not hmac.compare_digest(self._sign(f"{expiry}.{nonce}"), signature):
                return None
            expires_at = int(expiry)
        except ValueError:
            return None
        return expires_at if expires_at > int(time.time()) else None

    def authenticate(self, request: fastapi.Request) -> int:
        scheme, _, credential = request.headers.get("Authorization", "").partition(" ")
        via_bearer = scheme.lower() == "bearer"
        token = credential if via_bearer else request.cookies.get(COOKIE_NAME, "")
        expires_at = self.token_expiry(token)
        if expires_at is None or not self.config.admin_password_hash:
            raise fastapi.HTTPException(401, "Not authenticated")
        if (
            not via_bearer
            and request.method in MUTATING_METHODS
            and request.headers.get("X-Requested-With") != "XMLHttpRequest"
        ):
            raise fastapi.HTTPException(403, "Missing or invalid CSRF header")
        return expires_at

    def login(self, body: LoginRequest, request: fastapi.Request, response: fastapi.Response) -> dict:
        self._verify_login(body.password, request.client.host if request.client else "")
        token, expires_at = self.create_token()
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=self.config.session_ttl_seconds,
            httponly=True,
            secure=self.config.cookie_secure,
            samesite="lax",
            path="/",
        )
        return {"authenticated": True, "expires_at": expires_at}

    def logout(self, response: fastapi.Response) -> dict:
        response.delete_cookie(COOKIE_NAME, httponly=True, secure=self.config.cookie_secure, samesite="lax", path="/")
        return {"authenticated": False}
