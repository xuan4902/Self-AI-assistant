# Python Foundation Implementation Plan

> **For agentic workers:** Use inline execution with the executing-plans skill. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Create a runnable FastAPI backend foundation with configuration, health endpoints, and Go-compatible authentication.

**Architecture:** Keep the Python service under `python/agi_saber`. Route handlers call focused auth and configuration modules; PostgreSQL remains the user store. This phase does not switch the production entrypoint because the remaining API modules still run in Go.

**Tech Stack:** Python 3.12+, FastAPI, Pydantic v2, Uvicorn, PyYAML, psycopg, bcrypt, PyJWT, pytest, HTTPX.

## Global Constraints

- Preserve `/api/auth/register`, `/api/auth/login`, `/api/auth/me`, `/healthz`, and `/readyz` paths.
- Preserve JSON fields `token`, `expires_at`, `user_id`, `username` and auth error fields `error`, `code`, `request_id`.
- Preserve bcrypt cost 12, JWT HS256 issuer/subject/expiry, username codepoint limits 3..32, and password UTF-8 byte limits 8..64.
- Do not overwrite or reset PostgreSQL user data. Keep the Go backend as the production entrypoint until all stages pass.

---

## File map

- `python/pyproject.toml`: package metadata, dependencies, test configuration.
- `python/agi_saber/config.py`: YAML and environment configuration.
- `python/agi_saber/auth.py`: credential validation, bcrypt, JWT, user protocol and service.
- `python/agi_saber/user_repo.py`: PostgreSQL user repository.
- `python/agi_saber/app.py`: FastAPI routes, middleware, lifespan and HTTP error mapping.
- `python/tests/test_config.py`, `test_auth.py`, `test_app.py`: behavioral tests.
- `python/README.md`: local run instructions and current migration state.

### Task 1: Configuration and health endpoints

**Files:** Create `python/pyproject.toml`, `python/agi_saber/__init__.py`, `python/agi_saber/config.py`, `python/agi_saber/app.py`, `python/tests/test_config.py`, `python/tests/test_app.py`.

**Interfaces:** `load_config(path: Path) -> Settings`; `create_app(settings: Settings, users: UserRepository | None = None) -> FastAPI`.

- [x] Write a failing test that loads the existing YAML and verifies `server.port == 8090`, `auth.jwt_issuer == "agi-assistant"`, and `JWT_SECRET` substitution.
- [x] Run `python -m pytest tests/test_config.py -q` and observe the missing implementation failure.
- [x] Implement `Settings` and YAML loading with `${NAME}` environment substitution. Reject a JWT secret shorter than 32 UTF-8 bytes at app construction.
- [x] Write a failing TestClient test for GET `/healthz` and `/readyz` returning HTTP 200 and `ok`.
- [x] Implement the routes and run both tests to green.

### Task 2: Go-compatible auth domain and service

**Files:** Create `python/agi_saber/auth.py`, `python/tests/test_auth.py`.

**Interfaces:** `validate_credentials(username: str, password: str) -> None`; `TokenIssuer.sign(user: User) -> tuple[str, datetime]`; `TokenIssuer.verify(token: str) -> dict`; `AuthService.register/login(...) -> LoginResult`.

- [x] Write failing tests for username codepoint and password byte limits, bcrypt verification, JWT HS256 claims, expired/invalid token handling, and consistent login failure.
- [x] Run `python -m pytest tests/test_auth.py -q` to verify failure for missing behavior.
- [x] Implement the smallest domain and service behavior to pass those tests. Keep unknown user login on a real bcrypt comparison path.
- [x] Run `python -m pytest tests/test_auth.py -q` and fix any failure.

### Task 3: PostgreSQL users and HTTP auth contract

**Files:** Create `python/agi_saber/user_repo.py`; extend `python/agi_saber/app.py` and `python/tests/test_app.py`.

**Interfaces:** `PostgresUserRepository.create/find_by_username/touch_last_login`; `create_app` injects a repository for tests and uses PostgreSQL by default.

- [x] Write failing TestClient tests for register/login/me success, duplicate username 409, invalid input 400, invalid credentials 401, missing/expired/invalid token 401, and `request_id` in auth errors.
- [x] Run `python -m pytest tests/test_app.py -q` to verify expected failures.
- [x] Implement the auth routes and repository with parameterized SQL against the existing `users` table; map unique violation via SQLSTATE 23505.
- [x] Run `python -m pytest tests -q` and inspect all failures.
- [ ] Where PostgreSQL is available, run an integration test against a disposable database without changing existing data.

### Task 4: Documentation and handoff

**Files:** Create `python/README.md`; update this plan checkboxes.

- [x] Document `pip install -e .`, the Uvicorn factory command, required `JWT_SECRET`, and the fact that production still uses Go.
- [x] Run `python -m pytest tests -q`, `python -m compileall -q agi_saber`, and `git diff --check`.
- [x] Review the diff against this plan and commit the independently verified foundation.

## Verification notes

- Python tests: 17 passed on Python 3.13.17; one upstream Starlette TestClient deprecation warning.
- `go test ./...` could not run because Go is not installed in this environment.
- PostgreSQL integration could not run because Docker is unavailable and port 5432 is closed. The database adapter therefore still needs an integration run before switching traffic.

## Next plans

After this foundation, write separate implementation plans for document/RAG, memory/outbox, Agent/tools, and final HTTP/deployment parity. Each plan must include contract tests derived from the Go behavior and a runnable deliverable.
