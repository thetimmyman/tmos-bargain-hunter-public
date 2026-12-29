# <img src="src/bargain_hunter/web/static/hunters.svg" width="40" height="40" alt=""> Bargain hunter

Self-hosted deal alerts from the official eBay Browse API. Saved searches,
deterministic filtering, hardware-aware scoring with labelled provenance, ntfy
push alerts, and a small dashboard. It never bids or buys anything.


## Run locally (offline, synthetic data)

```bash
docker run -d --name bh-pg -e POSTGRES_USER=bh -e POSTGRES_PASSWORD=bh -e POSTGRES_DB=bh -p 127.0.0.1:15434:5432 postgres:16
uv venv -p 3.12 && uv pip install -e '.[test]'
export BH_DATABASE_URL=postgresql://bh:bh@127.0.0.1:15434/bh
BH_SOURCE=fixture BH_FIXTURE_PATH=examples/demo-listings.json .venv/bin/bargain-hunter worker &
.venv/bin/bargain-hunter web   # http://127.0.0.1:8760
```

`examples/demo-listings.json` is re-read on every poll, so you can add items
while the worker runs.

## Tests

```bash
BH_TEST_DATABASE_URL=postgresql://bh:bh@127.0.0.1:15434/bh .venv/bin/pytest
```

The database tests drop and recreate the `public` schema of that database, so
point it at a throwaway one. Without `BH_TEST_DATABASE_URL`, only the pure unit
tests run.
