# DropKeeper server

Backend of the DropKeeper Android app at `https://keeper.dropgrams.com`. Its own ledger, not a proxy.

- `keeper_server.py` — the whole server (Python, aiohttp, SQLite). Public listener `127.0.0.1:8120` (Cloudflare tunnel), internal listener `127.0.0.1:8090` (DropFrag only).
- `keeper.db` (created in `/opt/dropkeeper`) — wallets, seqno, history.
- Balance — the telesrv `ton_balances` of the linked DropGram account; unlinked wallets use `keeper.db`.
- `ENDPOINTS.md` — every endpoint (from `tonapi_used.txt`).
- `schema_keeper.sql` — adds the columns the link needs to `keeper_account_links`.
- `test_keeper.py <tonapi_used.txt>` — signs real v3r2/v4r2/v5r1 messages and runs them through the server.

Settings in `/opt/dropkeeper/dropkeeper.env`: `DATABASE_URL`, `KEEPER_DB`, `PUBLIC_BASE`, `ALLOWED_DOMAINS` (sites that may ask for a wallet proof), `PUBLIC_PORT`, `INTERNAL_PORT`, `TON_USD` (price shown in the app), `KEEPER_FEE_NANO` (fee per transfer, default 0).

Linking: the DropFrag page opens `tc://` with bridge `https://keeper.dropgrams.com/bridge`, the app signs a TON Connect proof, DropFrag posts it to `/dropkeeper/internal/keeper-connect`, the server checks it and links the wallet to the DropGram account.
