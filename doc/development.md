# Development

## Dev Stack (Live Reload)

Run the development compose file to bind-mount `./app` with `uvicorn --reload`:

```bash
docker compose -f docker-compose.dev.yml up -d
```

## Running Tests

```bash
docker compose exec -T ddltower python3 -m pytest -p no:cacheprovider -v app/tests/test*
```

## Seed Demo Source

Seed `Demo-Source` (idempotent, pass `--force` to recreate):

```bash
docker compose exec -T ddltower python3 - < scripts/init_demo_source.py
```
