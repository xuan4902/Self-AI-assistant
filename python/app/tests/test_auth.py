from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
import pytest

from app.core.security import (
    AuthError,
    AuthService,
    TokenIssuer,
    User,
    hash_password,
    validate_credentials,
    verify_password,
)


class MemoryUsers:
    def __init__(self):
        self.users = {}

    def create(self, username, password_hash):
        if username in self.users:
            raise AuthError("user_exists")
        user = User(id=len(self.users) + 1, username=username, password_hash=password_hash)
        self.users[username] = user
        return user

    def find_by_username(self, username):
        return self.users.get(username)

    def touch_last_login(self, user_id):
        pass


@pytest.mark.parametrize(
    ("username", "password", "code"),
    [
        ("ab", "12345678", "invalid_input"),
        ("a" * 33, "12345678", "invalid_input"),
        ("alice", "1234567", "invalid_input"),
        ("alice", "a" * 65, "invalid_input"),
    ],
)
def test_rejects_go_credential_limits(username, password, code):
    with pytest.raises(AuthError) as error:
        validate_credentials(username, password)
    assert error.value.code == code


def test_username_counts_codepoints_and_password_counts_utf8_bytes():
    validate_credentials("张三甲", "密码密码")
    with pytest.raises(AuthError):
        validate_credentials("张三甲", "密密")


def test_password_hash_is_bcrypt_cost_12_and_verifies():
    password_hash = hash_password("secret-password")
    assert bcrypt.checkpw(b"secret-password", password_hash.encode())
    assert password_hash.startswith("$2b$12$")
    assert verify_password(password_hash, "secret-password")
    assert not verify_password(password_hash, "wrong-password")


def test_token_uses_go_compatible_claims_and_rejects_expiry():
    issuer = TokenIssuer("s" * 32, 168, "agi-assistant")
    token, expires_at = issuer.sign(User(id=7, username="alice", password_hash="hash"))
    claims = jwt.decode(token, "s" * 32, algorithms=["HS256"], issuer="agi-assistant")
    assert claims["sub"] == "7"
    assert claims["username"] == "alice"
    assert {"iat", "exp", "iss"} <= claims.keys()
    assert expires_at > datetime.now(timezone.utc)
    assert issuer.verify(token)["sub"] == "7"

    expired = jwt.encode(
        {"sub": "7", "username": "alice", "iss": "agi-assistant", "exp": datetime.now(timezone.utc) - timedelta(seconds=1)},
        "s" * 32,
        algorithm="HS256",
    )
    with pytest.raises(AuthError) as error:
        issuer.verify(expired)
    assert error.value.code == "token_expired"


def test_missing_user_and_wrong_password_share_failure():
    users = MemoryUsers()
    service = AuthService(users, TokenIssuer("s" * 32, 168, "agi-assistant"))
    service.register("alice", "secret-password")

    for username, password in [("nobody", "secret-password"), ("alice", "wrong-password")]:
        with pytest.raises(AuthError) as error:
            service.login(username, password)
        assert error.value.code == "invalid_credentials"


def test_refresh_rotation_is_single_use_and_revoke_blocks_session():
    service = AuthService(MemoryUsers(), TokenIssuer("s" * 32, 168, "agi-assistant"))
    first = service.register("alice", "secret-password")
    assert first.refresh_token

    second = service.refresh(first.refresh_token)
    assert second.refresh_token != first.refresh_token
    with pytest.raises(AuthError) as error:
        service.refresh(first.refresh_token)
    assert error.value.code == "invalid_token"

    assert service.revoke(second.refresh_token) is True
    with pytest.raises(AuthError):
        service.refresh(second.refresh_token)


def test_token_verify_rejects_wrong_kind():
    issuer = TokenIssuer("s" * 32, 168, "agi-assistant")
    access, _ = issuer.sign_access(User(id=1, username="alice", password_hash="h"), "sid")
    with pytest.raises(AuthError):
        issuer.verify(access, "refresh")
