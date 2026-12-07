# DropKeeper API — endpoints

Base URL: `https://keeper.dropgrams.com`. This is its own server (no proxy to tonapi.io, no testnet): Python + SQLite `keeper.db` + the telesrv database.

## What the app calls (from `tonapi_used.txt`: 32 endpoints)

| Calls | Method | Path | Operation | How it is answered |
|---|---|---|---|---|
| 91 | GET | `/v2/status` | status | server status |
| 23 | GET | `/v2/rates` | getRates | TON price (`TON_USD`, default 1.36) in the requested currencies |
| 13 | GET | `/v2/accounts/{account_id}` | getAccount | balance = DropGram balance if the wallet is linked, else keeper.db |
| 8 | POST | `/v2/accounts/_bulk` | getAccounts | same, many addresses |
| 5 | GET | `/v2/accounts/{account_id}/events/{event_id}` | getAccountEvent | event from keeper.db (by event id or message hash) |
| 4 | GET | `/v2/wallet/{account_id}/seqno` | getAccountSeqno | seqno from keeper.db |
| 3 | GET | `/v2/events/{event_id}` | getEvent | event from keeper.db |
| 2 | POST | `/v2/gasless/estimate/{master_id}` | gaslessEstimate | not available (400) |
| 2 | POST | `/v2/gasless/send` | gaslessSend | not available (400) |
| 2 | GET | `/v2/liteserver/get_time` | getRawTime | server time |
| 2 | POST | `/v2/migration/wallets` | getMigrationWallets | empty |
| 1 | GET | `/v2/accounts/{account_id}/dns/expiring` | getAccountDnsExpiring | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/accounts/{account_id}/events` | getAccountEvents | history from keeper.db |
| 1 | GET | `/v2/accounts/{account_id}/jettons` | getAccountJettonsBalances | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/accounts/{account_id}/jettons/{jetton_id}` | getAccountJettonBalance | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/accounts/{account_id}/jettons/{jetton_id}/history` | getAccountJettonHistoryByID | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/accounts/{account_id}/nfts` | getAccountNftItems | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/accounts/{account_id}/publickey` | getAccountPublicKey | public key registered for the wallet |
| 1 | GET | `/v2/blockchain/config` | getBlockchainConfig | placeholder |
| 1 | POST | `/v2/blockchain/message` | sendBlockchainMessage | decodes the signed wallet message (v3r2/v4r2/v5r1), checks signature, seqno, validity, applies the transfers |
| 1 | POST | `/v2/wallet/emulate` | emulateMessageToWallet | decodes the signed message, returns the would-be event, changes nothing |
| 1 | GET | `/v2/gasless/config` | gaslessConfig | empty |
| 1 | GET | `/v2/jettons/{account_id}` | getJettonInfo | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/jettons/{jetton_id}/transfer/{account_id}/payload` | getJettonTransferPayload | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | POST | `/v2/migration/prepare` | prepareMigration | not available (400) |
| 1 | GET | `/v2/nfts/{account_id}` | getNftItemByAddress | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | POST | `/v2/nfts/_bulk` | getNftItemsByAddresses | empty list / 404 (no jettons, NFTs or DNS on DropKeeper) |
| 1 | GET | `/v2/staking/nominator/{account_id}/pools` | getAccountNominatorsPools | empty |
| 1 | GET | `/v2/staking/pools` | getStakingPools | empty |
| 1 | GET | `/v2/pubkeys/{public_key}/wallets` | getWalletsByPublicKey | wallets of that key known to keeper.db |
| 1 | GET | `/v2/wallet/{account_id}` | getWalletInfo | wallet info |
| 1 | POST | `/v2/pubkeys/wallets/_bulk` | getWalletsByPublicKeyBulk | same, many keys |

The other endpoints of `tonapi_used.txt` (calls = 0) are not served.

## Besides `/v2`

| Path | What |
|---|---|
| `GET /v2/sse/accounts/transactions`, `/v2/sse/accounts/traces` | live updates when a transfer touches a watched address |
| `GET /keys/all`, `/api/keys/all` | boot config of the app (hosts, flags) |
| `GET /api/stories`, `/banners`, `/notifications`, `/my/ip`, `/apps/popular`, `/currencies`, `/fiat/methods`, `/v1/scam/domains` | small app APIs (empty) |
| `GET /bridge/events`, `POST /bridge/message` | TON Connect bridge, used by the app and the DropFrag connect page |
| `/static/ton.png`, `/images/jetton.jpg`, `/health` | icon, liveness |

## Internal (127.0.0.1:8090, DropFrag only, not in the tunnel)

| Path | What |
|---|---|
| `POST /dropkeeper/internal/keeper-connect` | verifies a TON Connect proof and links the wallet to the DropGram account (`keeper_account_links`) |
| `POST /dropkeeper/internal/migrate` | nothing to move: a linked wallet uses the account balance directly |
| `POST /dropkeeper/internal/exchange` | not enabled (501) |
| `POST /dropkeeper/internal/credit` | top up a wallet that is NOT linked (manual grant) |
| `GET /dropkeeper/internal/balance?address=` | what the ledger shows for an address |

## Money model

* A wallet linked to a DropGram account spends and receives the account's TON balance (`ton_balances`, with `ton_transactions` rows written exactly like telesrv's own wallet transfers (reason `transfer`, peer, comment)). DropKeeper and DropFrag/DropGram therefore always show the same balance.
* A wallet that is not linked has a local balance in `keeper.db`.
* Not covered: jettons, NFTs, DNS, staking, swap, battery/gasless, Tron, testnet. They are switched off in `/keys/all`.
