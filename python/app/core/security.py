"""安全模块：校验账号凭据、处理 bcrypt 密码和 JWT 令牌。"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Protocol

import bcrypt
import jwt


class AuthError(Exception):
    """携带稳定错误码的认证异常。"""

    def __init__(self, code: str, message: str = "") -> None:
        """保存错误码和对外提示。"""
        self.code = code
        self.message = message or code
        super().__init__(self.message)


@dataclass(frozen=True)
class User:
    id: int
    username: str
    password_hash: str


@dataclass(frozen=True)
class LoginResult:
    token: str
    expires_at: datetime
    user_id: int
    username: str
    refresh_token: str = ""
    refresh_expires_at: datetime | None = None


class SessionStore(Protocol):
    """refresh 会话的持久化接口，便于内存与 PostgreSQL 实现互换。"""

    def create(self, session_id: str, user_id: int, digest: str, expires_at: datetime) -> None: ...

    def rotate(self, session_id: str, old_digest: str, new_digest: str, expires_at: datetime) -> bool: ...

    def revoke(self, session_id: str) -> bool: ...

    def active(self, session_id: str) -> bool: ...


class UserRepository(Protocol):
    """定义认证服务所需的用户仓储接口。"""

    def create(self, username: str, password_hash: str) -> User:
        """创建用户并返回持久化结果。"""
        ...

    def find_by_username(self, username: str) -> User | None:
        """按用户名查找用户。"""
        ...

    def touch_last_login(self, user_id: int) -> None:
        """更新用户的最近登录时间。"""
        ...


def validate_credentials(username: str, password: str) -> None:
    """校验用户名字符数和密码字节数。"""
    if len(username) < 3:
        raise AuthError("invalid_input", "用户名长度需 ≥ 3 字符")
    if len(username) > 32:
        raise AuthError("invalid_input", "用户名长度需 ≤ 32 字符")
    size = len(password.encode("utf-8"))
    if size < 8:
        raise AuthError("invalid_input", "密码长度需 ≥ 8 字节")
    if size > 64:
        raise AuthError("invalid_input", "密码长度需 ≤ 64 字节")


def hash_password(password: str) -> str:
    """使用 bcrypt 生成密码摘要。"""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password_hash: str, password: str) -> bool:
    """验证明文密码是否匹配摘要。"""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return False


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """缓存虚拟摘要，避免用户不存在时泄露时序差异。"""
    return hash_password("placeholder-not-a-real-password-do-not-rely-on")


class TokenIssuer:
    """签发并校验 JWT 访问令牌与 refresh 令牌。"""

    def __init__(self, secret: str, ttl_hours: int = 168, issuer: str = "agi-assistant",
                 access_ttl_minutes: int = 60, refresh_ttl_days: int = 30) -> None:
        """设置签名密钥、有效期和签发方。"""
        if len(secret.encode("utf-8")) < 32:
            raise ValueError("JWT secret must contain at least 32 bytes")
        self.secret = secret
        self.ttl = timedelta(hours=ttl_hours if ttl_hours > 0 else 168)
        self.access_ttl = timedelta(minutes=max(1, access_ttl_minutes))
        self.refresh_ttl = timedelta(days=max(1, refresh_ttl_days))
        self.issuer = issuer or "agi-assistant"

    def _sign(self, user: User, token_type: str, session_id: str, ttl: timedelta) -> tuple[str, datetime]:
        now = datetime.now(timezone.utc)
        expires_at = now + ttl
        payload = {
            "sub": str(user.id),
            "username": user.username,
            "iat": now,
            "exp": expires_at,
            "iss": self.issuer,
            "type": token_type,
            "jti": uuid.uuid4().hex,
            "sid": session_id,
        }
        return jwt.encode(payload, self.secret, algorithm="HS256"), expires_at

    def sign(self, user: User, session_id: str | None = None) -> tuple[str, datetime]:
        """为指定用户签发访问令牌；保留旧调用方式。"""
        return self.sign_access(user, session_id or uuid.uuid4().hex)

    def sign_access(self, user: User, session_id: str) -> tuple[str, datetime]:
        """签发短生命周期 access token，携带会话 ID。"""
        return self._sign(user, "access", session_id, self.access_ttl)

    def sign_refresh(self, user: User, session_id: str) -> tuple[str, datetime]:
        """签发 refresh token，服务端只存摘要并支持撤销。"""
        return self._sign(user, "refresh", session_id, self.refresh_ttl)

    def verify(self, token: str, expected_type: str | None = None) -> dict:
        """校验令牌并返回其中的声明；可强制检查 access/refresh 类型。"""
        try:
            claims = jwt.decode(
                token,
                self.secret,
                algorithms=["HS256"],
                issuer=self.issuer,
                options={"require": ["exp", "iss", "sub"]},
            )
        except jwt.ExpiredSignatureError as error:
            raise AuthError("token_expired", "访问令牌已过期") from error
        except jwt.PyJWTError as error:
            raise AuthError("invalid_token", "无效的访问令牌") from error
        if expected_type and claims.get("type") != expected_type:
            raise AuthError("invalid_token", "令牌类型不匹配")
        return claims


class MemorySessionStore:
    """单进程会话存储，仅用于测试和本地无数据库模式。"""

    def __init__(self) -> None:
        self._rows: dict[str, dict] = {}

    def create(self, session_id: str, user_id: int, digest: str, expires_at: datetime) -> None:
        self._rows[session_id] = {"user_id": user_id, "digest": digest,
                                  "expires_at": expires_at, "revoked": False}

    def rotate(self, session_id: str, old_digest: str, new_digest: str, expires_at: datetime) -> bool:
        row = self._rows.get(session_id)
        if not row or row["revoked"] or row["digest"] != old_digest:
            return False
        if row["expires_at"] <= datetime.now(timezone.utc):
            return False
        row["digest"] = new_digest
        row["expires_at"] = expires_at
        return True

    def revoke(self, session_id: str) -> bool:
        row = self._rows.get(session_id)
        if not row:
            return False
        row["revoked"] = True
        return True

    def active(self, session_id: str) -> bool:
        row = self._rows.get(session_id)
        return bool(row and not row["revoked"] and row["expires_at"] > datetime.now(timezone.utc))


class AuthService:
    """编排用户注册、登录、刷新和撤销令牌。"""

    def __init__(self, users: UserRepository, issuer: TokenIssuer, sessions: SessionStore | None = None) -> None:
        """绑定用户仓储、令牌签发器和 refresh 会话存储。"""
        self.users = users
        self.issuer = issuer
        self.sessions = sessions or MemorySessionStore()

    def register(self, username: str, password: str) -> LoginResult:
        """创建新用户并返回登录结果。"""
        validate_credentials(username, password)
        user = self.users.create(username, hash_password(password))
        return self._issue(user)

    def login(self, username: str, password: str) -> LoginResult:
        """验证凭据并返回登录结果。"""
        validate_credentials(username, password)
        user = self.users.find_by_username(username)
        if user is None:
            verify_password(_dummy_hash(), password)
            raise AuthError("invalid_credentials", "用户名或密码错误")
        if not verify_password(user.password_hash, password):
            raise AuthError("invalid_credentials", "用户名或密码错误")
        self.users.touch_last_login(user.id)
        return self._issue(user)

    def refresh(self, refresh_token: str) -> LoginResult:
        """轮换 refresh token：旧令牌立即失效，返回新的 access + refresh。"""
        claims = self.issuer.verify(refresh_token, "refresh")
        session_id = str(claims.get("sid") or "")
        user = self.users.find_by_username(str(claims.get("username") or ""))
        if not user or str(user.id) != str(claims.get("sub")) or not session_id:
            raise AuthError("invalid_token", "无效的刷新令牌")
        old_digest = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
        new_refresh, refresh_expires = self.issuer.sign_refresh(user, session_id)
        if not self.sessions.rotate(session_id, old_digest,
                                     hashlib.sha256(new_refresh.encode("utf-8")).hexdigest(), refresh_expires):
            raise AuthError("invalid_token", "刷新令牌已失效")
        access, access_expires = self.issuer.sign_access(user, session_id)
        return LoginResult(access, access_expires, user.id, user.username, new_refresh, refresh_expires)

    def revoke(self, refresh_token: str) -> bool:
        """撤销 refresh 会话，access token 则等待其短生命周期自然过期。"""
        try:
            claims = self.issuer.verify(refresh_token, "refresh")
        except AuthError:
            return False
        session_id = str(claims.get("sid") or "")
        return self.sessions.revoke(session_id) if session_id else False

    def _issue(self, user: User) -> LoginResult:
        """创建 refresh 会话并签发一对令牌。"""
        session_id = uuid.uuid4().hex
        refresh_token, refresh_expires = self.issuer.sign_refresh(user, session_id)
        self.sessions.create(session_id, user.id, hashlib.sha256(refresh_token.encode("utf-8")).hexdigest(),
                             refresh_expires)
        token, expires_at = self.issuer.sign_access(user, session_id)
        return LoginResult(token, expires_at, user.id, user.username, refresh_token, refresh_expires)
