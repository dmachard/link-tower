# Agent instructions

## Project

- DDLtower/LinkTower is a FastAPI application with SQLite/SQLAlchemy, scheduled scraping, download management, RSS, CLI commands, and a vanilla JavaScript frontend.
- Preserve the existing architecture:
  - API routes belong in `app/api/`.
  - Reusable business logic belongs in `app/services/` or `app/core/`.
  - SQLAlchemy models belong in `app/db/models.py`.
  - Frontend modules belong in `app/static/js/`.
- Keep changes small and focused. Follow existing patterns and do not refactor unrelated code.

## Configuration and security

- Never commit API keys, tokens, passwords, or private URLs.
- Use environment variables or ignored local files for secrets.
- Do not expose internal paths or implementation details through API responses unless required.

## Protected behavior

- Never modify quality scores in `app/core/utils.py` or library organization logic in `app/services/library_service.py` without explicit user consent.
- Preserve existing parser behavior unless a parser change is explicitly requested.
- Verify that parser changes do not break existing test cases.

## Testing

After every code modification, run the narrowest relevant tests, then the full suite when possible.

Docker test command:

```bash
docker compose exec -T ddltower python3 -m pytest -p no:cacheprovider -v app/tests/test*
```

Local test command:

```bash
python3 -m pytest -p no:cacheprovider -v app/tests
```

Report the exact test command and result after any modification.
