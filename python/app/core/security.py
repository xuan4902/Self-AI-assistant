"""安全模块：校验账号凭据、处理 bcrypt 密码和 JWT 令牌。"""

from __future__ import annotations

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
    """签发并校验 JWT 访问令牌。"""

    def __init__(self, secret: str, ttl_hours: int = 168, issuer: str = "agi-assistant") -> None:
        """设置签名密钥、有效期和签发方。"""
        if len(secret.encode("utf-8")) < 32:
            raise ValueError("JWT secret must contain at least 32 bytes")
        self.secret = secret
        self.ttl = timedelta(hours=ttl_hours if ttl_hours > 0 else 168)
        self.issuer = issuer or "agi-assistant"

    def sign(self, user: User) -> tuple[str, datetime]:
        """为指定用户签发访问令牌。"""
        now = datetime.now(timezone.utc)
        expires_at = now + self.ttl
        payload = {
            "sub": str(user.id),
            "username": user.username,
            "iat": now,
            "exp": expires_at,
            "iss": self.issuer,
        }
        return jwt.encode(payload, self.secret, algorithm="HS256"), expires_at

    def verify(self, token: str) -> dict:
        """校验令牌并返回其中的声明。"""
        try:
            return jwt.decode(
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


class AuthService:
    """编排用户注册、登录和令牌签发。"""

    def __init__(self, users: UserRepository, issuer: TokenIssuer) -> None:
        """绑定用户仓储和令牌签发器。"""
        self.users = users
        self.issuer = issuer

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

    def _issue(self, user: User) -> LoginResult:
        """把用户信息和新令牌封装为登录结果。"""
        token, expires_at = self.issuer.sign(user)
        return LoginResult(token, expires_at, user.id, user.username)
