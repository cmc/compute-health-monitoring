# Contributing

Thanks for taking a look. This is a small project; keep changes focused and
explain the "why" in the pull request.

## Development setup

```sh
# backend
cd backend
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'

# frontend
cd frontend
npm ci
```

## Before opening a pull request

```sh
cd backend && pytest -q
cd frontend && npm test && npm run build
thermalctl validate
```

CI runs the same three jobs (see `.github/workflows/ci.yml`).

## Conventions

- **Parsers are pure functions.** `backend/thermal/parsers/` takes command
  output as text and returns dataclasses; add a fixture file and a test rather
  than touching the collector when the output format changes.
- **Rules are evaluated against a snapshot.** If you add a rule, give it an
  open/close pair through `_reconcile` so events are deduplicated and pushed
  once.
- **The config is the API.** New knobs belong in `config/hosts.example.yaml`
  with a comment, read in `config.py`, and exercised in `tests/test_config.py`.
- **The page works without a backend.** `?mock=1` renders `frontend/src/mockData.ts`;
  keep it in sync when the API response changes.
- **Screenshots** are regenerated from `?mock=1` at 1900×1200; include new ones
  when the layout changes.

## Reporting a bug

Include the output of `thermalctl doctor`, your `config/hosts.yaml` with secrets
removed, and the relevant `docker compose logs thermal` lines.
