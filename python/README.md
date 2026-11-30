# AGI-saber Python backend (migration in progress)

This directory contains the first stage of the Go-to-Python backend migration. The current Python service implements configuration loading, health checks, and the existing authentication endpoints. The Go process remains the production backend until the other modules reach feature parity.

## Run locally

Use Python 3.12 or newer and an existing AGI-saber PostgreSQL database with the `users` table created by the Go backend.

```powershell
cd python
python -m pip install -e '.[test]'
$env:JWT_SECRET = 'replace-with-at-least-32-bytes-secret'
python -m uvicorn agi_saber.app:create_default_app --factory --port 8090
```

The service reads `../config/config.yaml`. Its current routes are `/healthz`, `/readyz`, `/api/auth/register`, `/api/auth/login`, and `/api/auth/me`.

Run the tests with `python -m pytest tests -q`. The database integration test is pending until PostgreSQL or Docker is available in the development environment.
