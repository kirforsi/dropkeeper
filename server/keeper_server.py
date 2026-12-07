#!/usr/bin/env python3
"""DropKeeper server  (keeper.dropgrams.com): the backend of the DropKeeper wallet app.

It is its own small TON-style ledger, not a proxy:
  * keeper.db (SQLite)  - accounts, seqno, events (history) of every DropKeeper wallet
  * telesrv Postgres    - the balance. A wallet linked to a DropGram account spends and receives the account's own
                          TON balance (ton_balances), so DropKeeper and DropFrag/DropGram always show the same money.
                          Wallets that are not linked keep a local balance in keeper.db.
  * wallets sign real TON messages (v3r2 / v4r2 / v5r1); the server decodes them, checks signature, seqno and
    validity, and applies the transfers to the ledger.

Public listener   (PUBLIC_PORT, behind the Cloudflare tunnel): /v2/* (the endpoints of tonapi_used.txt), /bridge/*, /keys/all, /api/*
Internal listener (INTERNAL_PORT, 127.0.0.1 only):             /dropkeeper/internal/* (called by DropFrag)
"""
import asyncio, base64, hashlib, json, logging, os, sqlite3, struct, time, zlib
from contextlib import asynccontextmanager
from aiohttp import web

log = logging.getLogger("dropkeeper")


def env(name, default=""):
    return os.environ.get(name, default)


PUBLIC_BASE = env("PUBLIC_BASE", "https://keeper.dropgrams.com").rstrip("/")
DB_PATH = env("KEEPER_DB", "/opt/dropkeeper/keeper.db")
ALLOWED_DOMAINS = {d.strip() for d in env("ALLOWED_DOMAINS", "fragment.dropgrams.com").split(",") if d.strip()}
FEE_NANO = int(env("KEEPER_FEE_NANO", "0"))          # network fee taken from the sender of every message
TON_USD = float(env("TON_USD", "1.36"))              # price shown in the app (same constant as the DropFrag site)
PROOF_MAX_AGE = 15 * 60
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*",
        "Access-Control-Allow-Methods": "GET,POST,PUT,DELETE,OPTIONS", "Access-Control-Max-Age": "86400"}
FX = {"USD": 1.0, "EUR": 0.92, "RUB": 90.0, "GBP": 0.79, "UAH": 41.0, "KZT": 480.0, "TRY": 34.0, "CNY": 7.2, "JPY": 150.0,
      "INR": 83.0, "BRL": 5.0, "CAD": 1.36, "AUD": 1.5, "CHF": 0.88, "PLN": 4.0, "AED": 3.67, "IDR": 15800.0, "KRW": 1350.0,
      "NGN": 1500.0, "VND": 25000.0, "THB": 35.0, "ILS": 3.7, "BYN": 3.3, "GEL": 2.7, "UZS": 12700.0, "AMD": 390.0}

# =============================================================== cells and BOC (bit-exact)
class Cell:
    __slots__ = ("bits", "refs", "_h", "_d")

    def __init__(self, bits="", refs=()):
        self.bits, self.refs, self._h, self._d = bits, list(refs), None, None

    def depth(self):
        if self._d is None:
            self._d = 0 if not self.refs else 1 + max(r.depth() for r in self.refs)
        return self._d

    def data_bytes(self):
        b = self.bits
        if len(b) % 8:
            b += "1" + "0" * (7 - len(b) % 8)
        return int(b, 2).to_bytes(len(b) // 8, "big") if b else b""

    def descriptors(self):
        n = len(self.bits)
        return bytes([len(self.refs), n // 8 + (n + 7) // 8])

    def hash(self):
        if self._h is None:
            rep = (self.descriptors() + self.data_bytes() + b"".join(struct.pack(">H", r.depth()) for r in self.refs)
                   + b"".join(r.hash() for r in self.refs))
            self._h = hashlib.sha256(rep).digest()
        return self._h


def parse_boc(data):
    if data[:4] != bytes.fromhex("b5ee9c72"):
        raise ValueError("not a BOC")
    flags = data[4]
    has_idx, size = bool(flags & 0x80), flags & 7
    off = data[5]
    p = 6
    cells_n = int.from_bytes(data[p:p + size], "big"); p += size
    roots_n = int.from_bytes(data[p:p + size], "big"); p += size
    p += size
    tot = int.from_bytes(data[p:p + off], "big"); p += off
    root_idx = [int.from_bytes(data[p + i * size:p + (i + 1) * size], "big") for i in range(roots_n)]
    p += roots_n * size
    if has_idx:
        p += cells_n * off
    end, raw = p + tot, []
    while p < end and len(raw) < cells_n:
        d1, d2 = data[p], data[p + 1]
        refs, exotic = d1 & 7, bool(d1 & 8)
        if refs > 4 or exotic:
            raise ValueError("unsupported cell")
        dlen = (d2 + 1) // 2
        body = data[p + 2:p + 2 + dlen]
        q = p + 2 + dlen
        ridx = [int.from_bytes(data[q + i * size:q + (i + 1) * size], "big") for i in range(refs)]
        bits = bin(int.from_bytes(body, "big"))[2:].zfill(dlen * 8) if dlen else ""
        if d2 % 2:                      # not byte aligned: drop the completion tag
            bits = bits[:bits.rindex("1")]
        raw.append((bits, ridx))
        p = q + refs * size
    if len(raw) != cells_n or not root_idx:
        raise ValueError("bad BOC")
    cells = [None] * cells_n
    for i in range(cells_n - 1, -1, -1):
        bits, ridx = raw[i]
        if any(r <= i for r in ridx):
            raise ValueError("bad BOC order")
        cells[i] = Cell(bits, [cells[r] for r in ridx])
    return cells[root_idx[0]]


def to_boc(root):
    """serialize a cell tree (used by the tests; wallets send their own BOCs)"""
    order, seen = [], {}
    def visit(c):
        for r in c.refs:
            visit(r)
        if id(c) not in seen:
            seen[id(c)] = None; order.append(c)
    visit(root); order.reverse()
    idx = {id(c): i for i, c in enumerate(order)}
    body = b""
    for c in order:
        body += c.descriptors() + c.data_bytes() + b"".join(bytes([idx[id(r)]]) for r in c.refs)
    return (bytes.fromhex("b5ee9c72") + bytes([0x01, 0x02, len(order), 1, 0]) + struct.pack(">H", len(body)) + b"\x00" + body)


class Slice:
    def __init__(self, cell):
        self.c, self.p, self.r = cell, 0, 0

    def left(self):
        return len(self.c.bits) - self.p

    def read(self, n):
        if n > self.left():
            raise ValueError("cell underflow")
        v = int(self.c.bits[self.p:self.p + n] or "0", 2); self.p += n
        return v

    def read_int(self, n):
        v = self.read(n)
        return v - (1 << n) if v >> (n - 1) else v

    def read_bits(self, n):
        if n > self.left():
            raise ValueError("cell underflow")
        b = self.c.bits[self.p:self.p + n]; self.p += n
        return b

    def ref(self):
        if self.r >= len(self.c.refs):
            raise ValueError("no more refs")
        self.r += 1
        return self.c.refs[self.r - 1]

    def rest(self):
        return Cell(self.c.bits[self.p:], self.c.refs[self.r:])

    def grams(self):
        return self.read(self.read(4) * 8)

# =============================================================== addresses
def parse_address(addr):
    """raw 'wc:hex' or friendly base64 -> (workchain, hash32)"""
    addr = addr.strip()
    if ":" in addr:
        wc, hx = addr.split(":", 1)
        h = bytes.fromhex(hx)
        if len(h) != 32:
            raise ValueError("bad address")
        return int(wc), h
    raw = base64.urlsafe_b64decode(addr + "=" * (-len(addr) % 4))
    if len(raw) != 36:
        raise ValueError("bad address")
    return struct.unpack(">b", raw[1:2])[0], raw[2:34]


def norm(addr):
    wc, h = parse_address(addr)
    return f"{wc}:{h.hex()}"


def aa(addr, wallet=True):
    return {"address": addr, "is_scam": False, "is_wallet": wallet}

# =============================================================== wallet messages
def read_addr(s):
    t = s.read(2)
    if t == 0:
        return None
    if t == 2:
        if s.read(1):
            raise ValueError("anycast is not supported")
        wc = s.read_int(8)
        return wc, s.read(256).to_bytes(32, "big")
    raise ValueError("unsupported address")


def read_state_init(s):
    """returns (state_init_cell, data_cell)"""
    p0, r0 = s.p, s.r
    if s.read(1):
        s.read(5)
    if s.read(1):
        s.read(2)
    code = s.ref() if s.read(1) else None
    data = s.ref() if s.read(1) else None
    if s.read(1):
        s.ref()
    return Cell(s.c.bits[p0:s.p], s.c.refs[r0:s.r]), data


def parse_external(boc):
    root = parse_boc(boc)
    s = Slice(root)
    if s.read(2) != 2:
        raise ValueError("not an external-in message")
    if s.read(2) != 0:
        raise ValueError("bad source")
    dest = read_addr(s)
    if dest is None:
        raise ValueError("no destination")
    s.grams()
    init = None
    if s.read(1):
        if s.read(1):
            init = read_state_init(Slice(s.ref()))
        else:
            init = read_state_init(s)
    body = s.ref() if s.read(1) else s.rest()
    # the "normalized" hash (no state_init, no import fee): what explorers and wallets call the message hash
    nbits = "10" + "00" + "10" + "0" + format(dest[0] & 0xff, "08b") + format(int.from_bytes(dest[1], "big"), "0256b") + "0000" + "0" + "1"
    return {"dest": dest, "init": init, "body": body, "hash": root.hash(), "norm_hash": Cell(nbits, [body]).hash()}


def decode_wallet_body(body):
    """-> dict(version, signature, signed_hash, seqno, valid_until, actions=[(mode, message_cell)])"""
    bits, refs = body.bits, body.refs
    if len(bits) >= 32 + 512 and int(bits[:32], 2) == 0x7369676E:            # wallet v5: signature is the last 512 bits
        signed = Cell(bits[:-512], refs)
        s = Slice(signed); s.read(32); s.read(32)
        valid_until, seqno = s.read(32), s.read(32)
        cur = s.ref() if s.read(1) else None
        if s.read(1):
            raise ValueError("extended wallet actions are not supported")
        acts = []
        while cur is not None and (cur.bits or cur.refs):
            cs = Slice(cur); prev = cs.ref()
            if cs.read(32) != 0x0EC3C86D:
                raise ValueError("unsupported wallet action")
            mode = cs.read(8)
            acts.append((mode, cs.ref())); cur = prev
        acts.reverse()
        return {"version": "v5r1", "signature": int(bits[-512:], 2).to_bytes(64, "big"), "signed_hash": signed.hash(),
                "seqno": seqno, "valid_until": valid_until, "actions": acts}
    n, r = len(bits), len(refs)
    if n == 608 + 8 * r:
        ver = "v3r2"
    elif n == 616 + 8 * r:
        ver = "v4r2"
    else:
        raise ValueError("unknown wallet message")
    signed = Cell(bits[512:], refs)
    s = Slice(signed); s.read(32)
    valid_until, seqno = s.read(32), s.read(32)
    if ver == "v4r2" and s.read(8) != 0:
        raise ValueError("unsupported wallet operation")
    acts = []
    for _ in range(r):
        mode = s.read(8); acts.append((mode, s.ref()))
    return {"version": ver, "signature": int(bits[:512], 2).to_bytes(64, "big"), "signed_hash": signed.hash(),
            "seqno": seqno, "valid_until": valid_until, "actions": acts}


def comment_of(body):
    """text comment of a transfer body (op 0 + utf-8, continued in refs), '' if there is none"""
    try:
        s = Slice(body)
        if s.left() < 32 or s.read(32) != 0:
            return ""
        out, cur = b"", s
        while True:
            n = cur.left() // 8
            out += int(cur.read_bits(n * 8) or "0", 2).to_bytes(n, "big") if n else b""
            if cur.r >= len(cur.c.refs):
                break
            cur = Slice(cur.ref())
        return out.decode("utf-8", "replace")[:500]
    except Exception:
        return ""


def decode_internal(msg):
    s = Slice(msg)
    if s.read(1) != 0:
        raise ValueError("not an internal message")
    s.read(3)
    read_addr(s)
    dest = read_addr(s)
    if dest is None:
        raise ValueError("transfer without destination")
    value = s.grams()
    if s.read(1):
        raise ValueError("extra currencies are not supported")
    s.grams(); s.grams(); s.read(64); s.read(32)
    if s.read(1):
        read_state_init(Slice(s.ref()) if s.read(1) else s)
    body = s.ref() if s.read(1) else s.rest()
    return {"dest": f"{dest[0]}:{dest[1].hex()}", "value": value, "comment": comment_of(body)}


def verify_sig(pub, sig, digest):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
    try:
        Ed25519PublicKey.from_public_bytes(pub).verify(sig, digest)
        return True
    except (InvalidSignature, ValueError):
        return False


def pubkey_candidates(data_cell):
    """wallet data cells keep the 256-bit key at a fixed place: v1/v2 after the seqno, v3/v4 after seqno+subwallet, v5 one bit later"""
    out = []
    for off in (32, 64, 65):
        if data_cell is not None and len(data_cell.bits) >= off + 256:
            out.append(int(data_cell.bits[off:off + 256], 2).to_bytes(32, "big"))
    return out

# =============================================================== telesrv side (Postgres) and an in-memory twin for tests
class PgTel:
    def __init__(self, pool):
        self.pool = pool

    async def user_of(self, addr):
        return await self.pool.fetchval("SELECT user_id FROM keeper_account_links WHERE keeper_address = $1 ORDER BY linked_at LIMIT 1", addr)

    async def balance(self, uid):
        return int(await self.pool.fetchval("SELECT balance_nanoton FROM ton_balances WHERE user_id = $1", uid) or 0)

    async def link(self, user_id, address, public_key):
        async with self.pool.acquire() as c:
            owner = await c.fetchval("SELECT user_id FROM keeper_account_links WHERE keeper_address = $1", address)
            if owner is not None and owner != user_id:
                return "taken"
            await c.execute("INSERT INTO keeper_account_links (user_id, keeper_address, public_key) VALUES ($1, $2, $3) "
                            "ON CONFLICT (user_id, keeper_address) DO UPDATE SET public_key = EXCLUDED.public_key", user_id, address, public_key)
        return "ok"

    @asynccontextmanager
    async def tx(self):
        async with self.pool.acquire() as c:
            async with c.transaction():
                yield PgTx(c)


class PgTx:
    """writes the ledger exactly like telesrv's own wallet transfers do (reason 'transfer', peer = the other DropGram user, comment)"""
    def __init__(self, c):
        self.c = c

    async def debit(self, uid, n, now, comment="", peer=None):
        if n <= 0:
            return True
        res = await self.c.execute("UPDATE ton_balances SET balance_nanoton = balance_nanoton - $2, updated_at = now() "
                                   "WHERE user_id = $1 AND balance_nanoton >= $2", uid, n)
        if not res.endswith(" 1"):
            return False
        await self.c.execute("INSERT INTO ton_transactions(user_id, amount_nanoton, reason, peer_type, peer_id, date, comment) "
                             "VALUES ($1, $2, 'transfer', $3, $4, $5, $6)", uid, -n, "user" if peer else None, peer, now, comment)
        return True

    async def credit(self, uid, n, now, comment="", peer=None):
        if n <= 0:
            return
        await self.c.execute("INSERT INTO ton_balances(user_id, balance_nanoton, granted, updated_at) VALUES ($1, $2, false, now()) "
                             "ON CONFLICT (user_id) DO UPDATE SET balance_nanoton = ton_balances.balance_nanoton + EXCLUDED.balance_nanoton, updated_at = now()", uid, n)
        await self.c.execute("INSERT INTO ton_transactions(user_id, amount_nanoton, reason, peer_type, peer_id, date, comment) "
                             "VALUES ($1, $2, 'transfer', $3, $4, $5, $6)", uid, n, "user" if peer else None, peer, now, comment)


class MemTel:  # tests
    def __init__(self):
        self.links, self.bal, self.log = {}, {}, []

    async def user_of(self, addr):
        return self.links.get(addr)

    async def balance(self, uid):
        return self.bal.get(uid, 0)

    async def link(self, user_id, address, public_key):
        if self.links.get(address, user_id) != user_id:
            return "taken"
        self.links[address] = user_id
        return "ok"

    @asynccontextmanager
    async def tx(self):
        snap = dict(self.bal)
        try:
            yield self
        except BaseException:
            self.bal = snap
            raise

    async def debit(self, uid, n, now, comment="", peer=None):
        if self.bal.get(uid, 0) < n:
            return False
        self.bal[uid] -= n; self.log.append((uid, -n, comment, peer)); return True

    async def credit(self, uid, n, now, comment="", peer=None):
        self.bal[uid] = self.bal.get(uid, 0) + n; self.log.append((uid, n, comment, peer))

# =============================================================== ledger (keeper.db + telesrv)
class LedgerError(Exception):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(address TEXT PRIMARY KEY, pubkey TEXT, version TEXT, seqno INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'uninit', balance INTEGER NOT NULL DEFAULT 0, last_activity INTEGER NOT NULL DEFAULT 0,
  last_lt INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS accounts_pubkey ON accounts(pubkey);
CREATE TABLE IF NOT EXISTS events(lt INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, ts INTEGER NOT NULL,
  src TEXT NOT NULL, fee INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS events_src ON events(src, lt);
CREATE TABLE IF NOT EXISTS actions(lt INTEGER NOT NULL, idx INTEGER NOT NULL, dst TEXT NOT NULL, amount INTEGER NOT NULL,
  comment TEXT NOT NULL DEFAULT '', PRIMARY KEY(lt, idx));
CREATE INDEX IF NOT EXISTS actions_dst ON actions(dst, lt);
CREATE TABLE IF NOT EXISTS event_alias(alias TEXT PRIMARY KEY, lt INTEGER NOT NULL);
"""


class Ledger:
    def __init__(self, path, tel):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.tel, self.lock, self.subs = tel, asyncio.Lock(), {}

    # ---- reading
    def account(self, addr):
        return self.db.execute("SELECT * FROM accounts WHERE address = ?", (addr,)).fetchone()

    async def balance(self, addr):
        uid = await self.tel.user_of(addr) if self.tel else None
        if uid is not None:
            return await self.tel.balance(uid)
        row = self.account(addr)
        return row["balance"] if row else 0

    async def view(self, addr):
        """everything the API shows about an address"""
        row = self.account(addr)
        bal = await self.balance(addr)
        linked = self.tel is not None and await self.tel.user_of(addr) is not None
        status = "active" if row and row["status"] == "active" else ("uninit" if (bal > 0 or row or linked) else "nonexist")
        return {"address": addr, "balance": bal, "status": status, "seqno": row["seqno"] if row else 0,
                "last_activity": row["last_activity"] if row else 0, "last_lt": row["last_lt"] if row else 0,
                "pubkey": row["pubkey"] if row else None, "version": row["version"] if row else None,
                "is_wallet": bool(row or linked)}

    def register(self, addr, pubkey, version=None):
        now = int(time.time())
        if self.account(addr):
            self.db.execute("UPDATE accounts SET pubkey = COALESCE(pubkey, ?), version = COALESCE(?, version) WHERE address = ?", (pubkey, version, addr))
        else:
            self.db.execute("INSERT INTO accounts(address, pubkey, version, created) VALUES (?,?,?,?)", (addr, pubkey, version, now))

    # ---- the message pipeline
    def prepare(self, boc):
        ext = parse_external(boc)
        dec = decode_wallet_body(ext["body"])
        acts = []
        for mode, msg in dec["actions"]:
            m = decode_internal(msg); m["mode"] = mode; acts.append(m)
        return ext, dec, acts

    async def send(self, boc, simulate=False):
        """apply a signed external message to the ledger. Returns the event row dict."""
        ext, dec, acts = self.prepare(boc)
        wc, h = ext["dest"]
        sender = f"{wc}:{h.hex()}"
        now = int(time.time())
        async with self.lock:
            row = self.account(sender)
            pub = bytes.fromhex(row["pubkey"]) if row and row["pubkey"] else None
            if pub is None or ext["init"]:
                if not ext["init"]:
                    raise LedgerError("Кошелёк ещё не активирован")
                init_cell, data_cell = ext["init"]
                if init_cell.hash() != h:
                    raise LedgerError("state_init не соответствует адресу кошелька")
                if pub is None:
                    pub = next((k for k in pubkey_candidates(data_cell) if verify_sig(k, dec["signature"], dec["signed_hash"])), None)
                    if pub is None:
                        raise LedgerError("Подпись не прошла проверку")
            if not simulate and not verify_sig(pub, dec["signature"], dec["signed_hash"]):
                raise LedgerError("Подпись не прошла проверку")
            seqno = row["seqno"] if row else 0
            if not simulate:
                if dec["seqno"] != seqno:
                    raise LedgerError("Неверный seqno: обновите кошелёк и повторите")
                if dec["valid_until"] and dec["valid_until"] < now:
                    raise LedgerError("Срок действия подписи истёк")
            if not acts:
                raise LedgerError("В сообщении нет переводов")
            have = await self.balance(sender)
            plan, spent = [], 0
            for a in acts:
                if a["mode"] & 128:
                    value = max(have - spent - FEE_NANO, 0)
                else:
                    value = a["value"]
                plan.append({**a, "value": value}); spent += value
            fee = FEE_NANO * len(plan)
            if spent + fee > have:
                raise LedgerError("Недостаточно средств")
            ev = {"event_id": ext["norm_hash"].hex(), "alias": ext["hash"].hex(), "ts": now, "src": sender, "fee": fee,
                  "actions": plan, "seqno": seqno, "version": dec["version"], "extra": -fee,
                  "transfer_all": any(a["mode"] & 128 for a in acts)}
            if simulate:
                ev["lt"] = (self.db.execute("SELECT COALESCE(MAX(lt),0) FROM events").fetchone()[0] or 0) + 1
                return ev
            await self._apply(ev, pub)
            return ev

    async def _apply(self, ev, pub):
        sender, now = ev["src"], ev["ts"]
        tel_user = {}
        for a in {sender, *[x["dest"] for x in ev["actions"]]}:
            tel_user[a] = await self.tel.user_of(a) if self.tel else None
        local = {}   # address -> delta for wallets that are not linked
        async with (self.tel.tx() if self.tel else _null_ctx()) as t:
            su = tel_user[sender]
            debit_total = sum(x["value"] for x in ev["actions"]) + ev["fee"]
            if su is None:
                local[sender] = local.get(sender, 0) - debit_total
            else:
                for x in ev["actions"]:
                    if not await t.debit(su, x["value"], now, x["comment"], tel_user[x["dest"]]):
                        raise LedgerError("Недостаточно средств")
                if ev["fee"] and not await t.debit(su, ev["fee"], now, "network fee", None):
                    raise LedgerError("Недостаточно средств")
            for x in ev["actions"]:
                du = tel_user[x["dest"]]
                if du is not None:
                    await t.credit(du, x["value"], now, x["comment"], su)
                else:
                    local[x["dest"]] = local.get(x["dest"], 0) + x["value"]
            self.db.execute("BEGIN")
            try:
                for addr, delta in local.items():
                    if not self.account(addr):
                        self.db.execute("INSERT INTO accounts(address, created) VALUES (?, ?)", (addr, now))
                    self.db.execute("UPDATE accounts SET balance = balance + ?, last_activity = ? WHERE address = ?", (delta, now, addr))
                    if delta < 0 and self.account(addr)["balance"] < 0:
                        raise LedgerError("Недостаточно средств")
                cur = self.db.execute("INSERT INTO events(event_id, ts, src, fee) VALUES (?,?,?,?)", (ev["event_id"], now, sender, ev["fee"]))
                lt = cur.lastrowid
                ev["lt"] = lt
                for i, x in enumerate(ev["actions"]):
                    self.db.execute("INSERT INTO actions(lt, idx, dst, amount, comment) VALUES (?,?,?,?,?)", (lt, i, x["dest"], x["value"], x["comment"]))
                self.db.execute("INSERT OR IGNORE INTO event_alias(alias, lt) VALUES (?, ?)", (ev["alias"], lt))
                self.register(sender, pub.hex(), ev["version"])
                self.db.execute("UPDATE accounts SET seqno = seqno + 1, status = 'active', last_activity = ?, last_lt = ? WHERE address = ?", (now, lt, sender))
                for x in ev["actions"]:
                    if self.account(x["dest"]):
                        self.db.execute("UPDATE accounts SET last_activity = ?, last_lt = ? WHERE address = ?", (now, lt, x["dest"]))
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        self.db.execute("COMMIT")
        for a in {sender, *[x["dest"] for x in ev["actions"]]}:
            for q in list(self.subs.get(a, ())):
                q.put_nowait({"account_id": a, "lt": ev["lt"], "tx_hash": ev["event_id"]})

    # ---- events
    def event_by_id(self, event_id):
        row = self.db.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        if row is None:
            al = self.db.execute("SELECT lt FROM event_alias WHERE alias = ?", (event_id,)).fetchone()
            row = self.db.execute("SELECT * FROM events WHERE lt = ?", (al["lt"],)).fetchone() if al else None
        return self._with_actions(row)

    def events_of(self, addr, limit, before_lt):
        rows = self.db.execute(
            "SELECT DISTINCT e.* FROM events e LEFT JOIN actions a ON a.lt = e.lt WHERE (e.src = ? OR a.dst = ?) AND e.lt < ? ORDER BY e.lt DESC LIMIT ?",
            (addr, addr, before_lt, limit)).fetchall()
        return [self._with_actions(r) for r in rows]

    def _with_actions(self, row):
        if row is None:
            return None
        ev = dict(row)
        ev["actions"] = [dict(r) for r in self.db.execute("SELECT dst, amount, comment FROM actions WHERE lt = ? ORDER BY idx", (row["lt"],))]
        return ev

    def accounts_by_pubkey(self, pub):
        return [r["address"] for r in self.db.execute("SELECT address FROM accounts WHERE pubkey = ?", (pub,))]


@asynccontextmanager
async def _null_ctx():
    class T:
        async def debit(self, *a, **k): return True
        async def credit(self, *a, **k): return None
    yield T()

# =============================================================== JSON the app expects (shapes taken from its generated TonAPI models)
def fmt_ton(n):
    return f"{n / 1e9:.9f}".rstrip("0").rstrip(".")


def action_json(ev_src, dst, amount, comment, tx):
    tr = {"sender": aa(ev_src), "recipient": aa(dst), "amount": amount}
    if comment:
        tr["comment"] = comment
    return {"type": "TonTransfer", "status": "ok", "TonTransfer": tr,
            "simple_preview": {"name": "Ton Transfer", "description": f"Transferring {fmt_ton(amount)} TON",
                               "value": f"{fmt_ton(amount)} TON", "accounts": [aa(ev_src), aa(dst)]},
            "base_transactions": [tx]}


def account_event_json(ev, addr):
    mine = [a for a in ev["actions"] if ev["src"] == addr or a["dst"] == addr]
    return {"event_id": ev["event_id"], "account": aa(addr), "timestamp": ev["ts"],
            "actions": [action_json(ev["src"], a["dst"], a["amount"], a["comment"], ev["event_id"]) for a in mine],
            "is_scam": False, "lt": ev["lt"], "in_progress": False, "extra": -ev["fee"] if ev["src"] == addr else 0, "progress": 1.0}


def event_json(ev):
    flow = {ev["src"]: [-sum(a["amount"] for a in ev["actions"]) - ev["fee"], ev["fee"]]}
    for a in ev["actions"]:
        f = flow.setdefault(a["dst"], [0, 0]); f[0] += a["amount"]
    return {"event_id": ev["event_id"], "timestamp": ev["ts"],
            "actions": [action_json(ev["src"], a["dst"], a["amount"], a["comment"], ev["event_id"]) for a in ev["actions"]],
            "value_flow": [{"account": aa(k), "ton": v[0], "fees": v[1]} for k, v in flow.items()],
            "is_scam": False, "lt": ev["lt"], "in_progress": False, "progress": 1.0}


def interfaces_of(v):
    return [f"wallet_{v['version']}"] if v.get("version") else None


def account_json(v):
    out = {"address": v["address"], "balance": v["balance"], "last_activity": v["last_activity"], "status": v["status"],
           "get_methods": ["seqno", "get_public_key"] if v["is_wallet"] else [], "is_wallet": v["is_wallet"]}
    if interfaces_of(v):
        out["interfaces"] = interfaces_of(v)
    return out


def wallet_json(v):
    out = {"address": v["address"], "is_wallet": True, "balance": v["balance"],
           "stats": {"nfts_count": 0, "jettons_count": 0, "multisig_count": 0, "staking_count": 0}, "plugins": [],
           "status": v["status"], "last_activity": v["last_activity"], "last_lt": v["last_lt"]}
    if interfaces_of(v):
        out["interfaces"] = interfaces_of(v)
    return out


def fake_transaction(addr, ev, end_balance):
    return {"hash": ev["event_id"], "lt": ev["lt"], "account": aa(addr), "success": True, "utime": ev["ts"], "orig_status": "active",
            "end_status": "active", "total_fees": ev["fee"], "end_balance": end_balance, "transaction_type": "TransOrd",
            "state_update_old": "0" * 64, "state_update_new": "0" * 64, "out_msgs": [], "block": "(0,0,0)", "aborted": False,
            "destroyed": False, "raw": ""}

# =============================================================== API handlers
def jerr(status, msg):
    return web.json_response({"error": msg}, status=status, headers=CORS)


def jok(data):
    return web.json_response(data, headers=CORS)


def cors_preflight(h):
    async def w(request):
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=CORS)
        try:
            return await h(request)
        except web.HTTPException:
            raise
        except ValueError as e:
            return jerr(400, str(e))
    return w


def acct_of(request):
    try:
        return norm(request.match_info["account_id"])
    except Exception:
        raise ValueError("bad account address")


async def h_status(request):
    return jok({"rest_online": True, "indexing_latency": 0, "last_known_masterchain_seqno": int(time.time())})


async def h_time(request):
    return jok({"time": int(time.time())})


async def h_rates(request):
    q = request.rel_url.query
    tokens = [t.strip() for v in q.getall("tokens", []) for t in v.split(",") if t.strip()]
    cur = [c.strip().upper() for v in q.getall("currencies", ["USD"]) for c in v.split(",") if c.strip()] or ["USD"]
    rates = {}
    for t in tokens:
        if t.lower() == "ton":
            rates["TON"] = {"prices": {c: round(TON_USD * FX.get(c, 1.0), 6) for c in cur},
                            "diff_24h": {c: "0.00%" for c in cur}, "diff_7d": {c: "0.00%" for c in cur}, "diff_30d": {c: "0.00%" for c in cur}}
    return jok({"rates": rates})


async def h_account(request):
    return jok(account_json(await request.app["ledger"].view(acct_of(request))))


async def h_accounts_bulk(request):
    body = await request.json()
    ids = body.get("account_ids", [])
    led = request.app["ledger"]
    return jok({"accounts": [account_json(await led.view(norm(a))) for a in ids[:1000]]})


async def h_wallet(request):
    return jok(wallet_json(await request.app["ledger"].view(acct_of(request))))


async def h_seqno(request):
    return jok({"seqno": (await request.app["ledger"].view(acct_of(request)))["seqno"]})


async def h_pubkey(request):
    v = await request.app["ledger"].view(acct_of(request))
    if not v["pubkey"]:
        return jerr(404, "public key is not known")
    return jok({"public_key": v["pubkey"]})


async def wallets_of_pubkey(led, pub):
    return [wallet_json(await led.view(a)) for a in led.accounts_by_pubkey(pub.lower())]


async def h_pubkey_wallets(request):
    return jok({"accounts": await wallets_of_pubkey(request.app["ledger"], request.match_info["public_key"])})


async def h_pubkeys_bulk(request):
    body = await request.json()
    led = request.app["ledger"]
    return jok({"items": [{"public_key": p, "wallets": await wallets_of_pubkey(led, p)} for p in body.get("public_keys", [])]})


async def h_account_events(request):
    q = request.rel_url.query
    addr = acct_of(request)
    limit = max(1, min(int(q.get("limit", "20")), 100))
    before = int(q.get("before_lt", "0") or 0) or (1 << 62)
    evs = request.app["ledger"].events_of(addr, limit, before)
    return jok({"events": [account_event_json(e, addr) for e in evs], "next_from": evs[-1]["lt"] if len(evs) == limit else 0})


async def h_account_event(request):
    addr = acct_of(request)
    ev = request.app["ledger"].event_by_id(request.match_info["event_id"].lower())
    if ev is None or not (ev["src"] == addr or any(a["dst"] == addr for a in ev["actions"])):
        return jerr(404, "event not found")
    return jok(account_event_json(ev, addr))


async def h_event(request):
    ev = request.app["ledger"].event_by_id(request.match_info["event_id"].lower())
    return jerr(404, "event not found") if ev is None else jok(event_json(ev))


async def h_message(request):
    body = await request.json()
    boc = body.get("boc")
    if not boc:
        return jerr(400, "boc is required")
    try:
        await request.app["ledger"].send(base64.b64decode(boc + "=" * (-len(boc) % 4)))
    except LedgerError as e:
        return jerr(400, str(e))
    except (ValueError, KeyError, IndexError) as e:
        log.info("bad message: %r", e)
        return jerr(400, "Некорректное сообщение кошелька")
    return jok({})


async def h_emulate(request):
    body = await request.json()
    boc = body.get("boc", "")
    led = request.app["ledger"]
    try:
        ev = await led.send(base64.b64decode(boc + "=" * (-len(boc) % 4)), simulate=True)
    except LedgerError as e:
        # emulation still shows the user what the transfer looks like; the send itself will be refused with the same text
        return jerr(400, str(e))
    except (ValueError, KeyError, IndexError):
        return jerr(400, "Некорректное сообщение кошелька")
    v = await led.view(ev["src"])
    total = sum(a["value"] for a in ev["actions"])
    e = {"event_id": ev["event_id"], "account": aa(ev["src"]), "timestamp": ev["ts"], "lt": ev["lt"], "is_scam": False, "in_progress": False,
         "extra": ev["extra"], "progress": 1.0,
         "actions": [action_json(ev["src"], a["dest"], a["value"], a["comment"], ev["event_id"]) for a in ev["actions"]]}
    return jok({"trace": {"transaction": fake_transaction(ev["src"], ev, max(v["balance"] - total - ev["fee"], 0)), "interfaces": [f"wallet_{ev['version']}"]},
                "risk": {"transfer_all_remaining_balance": ev["transfer_all"], "ton": total, "jettons": [], "nfts": []}, "event": e})


async def h_config(request):
    return jok({"raw": "", "0": "0" * 64, "1": "0" * 64, "2": "0" * 64, "4": "0" * 64, "44": {"accounts": [], "suspended_until": 0}})


async def h_gasless_config(request):
    return jok({"relay_address": "", "gas_jettons": []})


def static(payload, status=200):
    async def h(request):
        return web.json_response(payload, status=status, headers=CORS)
    return h


def nf(msg):
    return static({"error": msg}, 404)

# ---- live updates (the app opens these streams to refresh balances)
async def sse_accounts(request):
    led = request.app["ledger"]
    addrs = []
    for a in request.rel_url.query.get("accounts", "").split(","):
        try:
            addrs.append(norm(a))
        except Exception:
            pass
    resp = web.StreamResponse(status=200, headers={**CORS, "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    q = asyncio.Queue()
    for a in addrs:
        led.subs.setdefault(a, set()).add(q)
    try:
        await resp.write(b"event: heartbeat\ndata: heartbeat\n\n")
        while True:
            try:
                m = await asyncio.wait_for(q.get(), timeout=15)
                if request.path.endswith("traces"):
                    m = {"accounts": [m["account_id"]], "hash": m["tx_hash"]}
                await resp.write(f"event: message\ndata: {json.dumps(m)}\n\n".encode())
            except asyncio.TimeoutError:
                await resp.write(b"event: heartbeat\ndata: heartbeat\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        for a in addrs:
            s = led.subs.get(a)
            if s:
                s.discard(q)
                if not s:
                    del led.subs[a]
    return resp

# =============================================================== TON Connect bridge
class Bridge:
    MAX_PER_CLIENT = 200

    def __init__(self):
        self.next_id = int(time.time() * 1000)
        self.stored, self.waiters = {}, {}

    def push(self, to, sender, message_b64, ttl):
        self.next_id += 1
        ev = (self.next_id, time.time() + ttl, json.dumps({"from": sender, "message": message_b64}))
        lst = self.stored.setdefault(to, []); lst.append(ev); del lst[:-self.MAX_PER_CLIENT]
        for q in list(self.waiters.get(to, ())):
            q.put_nowait(ev)

    def backlog(self, cid, last):
        now = time.time()
        lst = [e for e in self.stored.get(cid, []) if e[1] > now]
        self.stored[cid] = lst
        return [e for e in lst if e[0] > last]

    def gc(self):
        now = time.time()
        for cid in list(self.stored):
            self.stored[cid] = [e for e in self.stored[cid] if e[1] > now]
            if not self.stored[cid] and not self.waiters.get(cid):
                del self.stored[cid]


def sse_event(ev):
    return f"event: message\nid: {ev[0]}\ndata: {ev[2]}\n\n".encode()


async def bridge_events(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=CORS)
    ids = [c for c in request.query.get("client_id", "").split(",") if c]
    if not ids:
        return web.json_response({"message": "client_id is required", "statusCode": 400}, status=400, headers=CORS)
    last = request.query.get("last_event_id") or request.headers.get("Last-Event-ID") or "0"
    last = int(last) if last.isdigit() else 0
    bridge = request.app["bridge"]
    resp = web.StreamResponse(status=200, headers={**CORS, "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    q = asyncio.Queue()
    for cid in ids:
        bridge.waiters.setdefault(cid, set()).add(q)
    try:
        await resp.write(b"event: heartbeat\ndata: heartbeat\n\n")
        for cid in ids:
            for ev in bridge.backlog(cid, last):
                await resp.write(sse_event(ev))
        while True:
            try:
                await resp.write(sse_event(await asyncio.wait_for(q.get(), timeout=15)))
            except asyncio.TimeoutError:
                await resp.write(b"event: heartbeat\ndata: heartbeat\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        for cid in ids:
            s = bridge.waiters.get(cid)
            if s:
                s.discard(q)
                if not s:
                    del bridge.waiters[cid]
    return resp


async def bridge_message(request):
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=CORS)
    sender, to, ttl = request.query.get("client_id", ""), request.query.get("to", ""), request.query.get("ttl", "300")
    if not sender or not to or not ttl.isdigit():
        return web.json_response({"message": "client_id, to and ttl are required", "statusCode": 400}, status=400, headers=CORS)
    msg = (await request.read())[:1 << 20].decode("ascii", "ignore").strip()
    if not msg:
        return web.json_response({"message": "empty body", "statusCode": 400}, status=400, headers=CORS)
    request.app["bridge"].push(to, sender, msg, min(int(ttl), 600))
    return web.json_response({"message": "OK", "statusCode": 200}, headers=CORS)

# =============================================================== app config and the small app APIs
def make_config():
    base = PUBLIC_BASE
    return {
        "supportLink": "https://t.me/dropgram", "NFTOnExplorerUrl": base + "/explorer/%s", "transactionExplorer": base + "/explorer/tx/%s",
        "accountExplorer": base + "/explorer/%s", "mercuryoSecret": "", "tonapiMainnetHost": base, "tonapiTestnetHost": base,
        "ton_connect_bridge": base, "stonfiUrl": "https://dropgrams.com", "tonNFTsMarketplaceEndpoint": "https://dropgrams.com",
        "directSupportUrl": "https://t.me/dropgram", "tonkeeperNewsUrl": "https://t.me/dropgram", "tonCommunityUrl": "https://t.me/dropgram",
        "tonCommunityChatUrl": "https://t.me/dropgram", "tonApiV2Key": "dropkeeper", "featured_play_interval": 3000,
        "flags": {"disable_swap": True, "disable_exchange_methods": True, "disable_tron": True, "disable_battery": True, "disable_gaseless": True,
                  "disable_usde": True, "disable_native_swap": True, "disable_onboarding_story": True, "disable_staking": True,
                  "disable_nfts": True, "disable_dapps": False},
        "faq_url": "https://dropgrams.com", "aptabaseEndpoint": base + "/aptabase", "aptabaseAppKey": "A-DK-0000000000",
        "batteryHost": base, "batteryTestnetHost": base, "battery_beta": False, "disable_battery_send": True,
        "disable_battery_iap_module": True, "disable_battery_crypto_recharge_module": True, "disable_battery_promo_module": True,
        "stakingInfoUrl": "https://dropgrams.com", "tonapi_sse_endpoint": base, "tonapi_sse_testnet_endpoint": base,
        "tonapi_sse_endpoint_v2": base, "tonapi_sse_testnet_endpoint_v2": base, "iap_packages": [], "stories": [], "region": "ZZ",
        "enabled_staking": [], "qr_scanner_extends": [], "tonkeeper_api_url": base + "/api", "privacy_policy": "https://dropgrams.com",
        "terms_of_use": "https://dropgrams.com", "faq_tron_fee_url": "https://dropgrams.com", "earn_url": "", "earn_featured_vaults": [],
        "web_swaps_url": base, "tron_api_url": base + "/tron", "multichain": {"domain": base + "/multi", "realtime": ""},
        "trading": {"domain": base + "/trading"},
    }


async def keys_all(request):
    return jok({"mainnet": make_config(), "testnet": make_config()})


async def my_ip(request):
    return jok({"ip": request.headers.get("CF-Connecting-IP", request.remote or ""), "country": request.headers.get("CF-IPCountry", "ZZ")})


async def sink(request):
    return jok({})


def png(size=128):
    rows, c, r = [], (size - 1) / 2, size / 2 - 3
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            d = ((x - c) ** 2 + (y - c) ** 2) ** 0.5
            row += bytes((255, 255, 255, 255) if d <= r * 0.62 else (0, 136, 204, 255) if d <= r else (0, 0, 0, 0))
        rows.append(bytes(row))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


PNG = png()


async def icon(request):
    return web.Response(body=PNG, content_type="image/png", headers={**CORS, "Cache-Control": "public, max-age=86400"})


async def index(request):
    return jok({"name": "DropKeeper API", "host": PUBLIC_BASE, "status": PUBLIC_BASE + "/v2/status", "bridge": PUBLIC_BASE + "/bridge",
                "config": PUBLIC_BASE + "/keys/all"})


async def health(request):
    return web.json_response({"ok": True})

# =============================================================== TON Connect proof (DropFrag asks the wallet to prove it owns an address)
def verify_proof(p):
    """-> (raw_address, public_key_hex, error)"""
    try:
        domain = str(p.get("domain", ""))
        if domain not in ALLOWED_DOMAINS:
            return None, None, "Кошелёк подписал запрос для другого сайта"
        ts = int(p.get("timestamp", 0))
        if abs(time.time() - ts) > PROOF_MAX_AGE:
            return None, None, "Подпись устарела: подключите кошелёк заново"
        wc, ah = parse_address(str(p.get("address", "")))
        pub = bytes.fromhex(str(p.get("public_key", "")))
        if len(pub) != 32:
            return None, None, "Некорректный публичный ключ"
        si = str(p.get("state_init", ""))
        if not si:
            return None, None, "Кошелёк не передал state_init"
        init_cell, data_cell = read_state_init(Slice(parse_boc(base64.b64decode(si + "=" * (-len(si) % 4)))))
        if init_cell.hash() != ah:
            return None, None, "Адрес не соответствует state_init кошелька"
        if pub not in pubkey_candidates(data_cell):
            return None, None, "Публичный ключ не принадлежит этому кошельку"
        dom = domain.encode()
        msg = (b"ton-proof-item-v2/" + struct.pack(">i", wc) + ah + struct.pack("<I", len(dom)) + dom + struct.pack("<Q", ts)
               + str(p.get("payload", "")).encode())
        digest = hashlib.sha256(b"\xff\xff" + b"ton-connect" + hashlib.sha256(msg).digest()).digest()
        if not verify_sig(pub, base64.b64decode(str(p.get("signature", ""))), digest):
            return None, None, "Подпись не прошла проверку"
        return f"{wc}:{ah.hex()}", pub.hex(), None
    except Exception as e:
        log.info("proof rejected: %r", e)
        return None, None, "Некорректный запрос подключения"

# =============================================================== internal API (127.0.0.1 only; called by DropFrag)
async def i_connect(request):
    app = request.app
    if app["tel"] is None:
        return web.json_response({"error": "База данных недоступна"}, status=503)
    try:
        body = await request.json()
        user_id = int(body["user_id"])
    except Exception:
        return web.json_response({"error": "Некорректный запрос"}, status=400)
    address, pub, err = verify_proof(body)
    if err:
        return web.json_response({"error": err}, status=400)
    if await app["tel"].link(user_id, address, pub) == "taken":
        return web.json_response({"error": "Этот кошелёк уже привязан к другому аккаунту"}, status=409)
    app["ledger"].register(address, pub)
    log.info("linked %s to user %s", address, user_id)
    return web.json_response({"ok": True, "address": address})


async def i_migrate(request):
    # nothing to move: a linked wallet spends and receives the DropGram account's own balance
    return web.json_response({"ok": True, "shared": True, "moved": 0})


async def i_exchange(request):
    return web.json_response({"error": "Обмен TON ↔ USDT пока не включён"}, status=501)


async def i_credit(request):
    """local top-up of a wallet that is NOT linked (for tests / manual grants): {"address": "...", "nano": 1000000000}"""
    body = await request.json()
    addr, nano = norm(body["address"]), int(body["nano"])
    led = request.app["ledger"]
    if request.app["tel"] is not None and await request.app["tel"].user_of(addr) is not None:
        return web.json_response({"error": "wallet is linked: change the DropGram balance instead"}, status=409)
    async with led.lock:
        led.register(addr, None)
        led.db.execute("UPDATE accounts SET balance = balance + ?, last_activity = ? WHERE address = ?", (nano, int(time.time()), addr))
    return web.json_response({"ok": True, "balance": (await led.view(addr))["balance"]})


async def i_balance(request):
    return web.json_response(await request.app["ledger"].view(norm(request.query["address"])))

# =============================================================== wiring
async def bridge_gc(app):
    async def loop():
        while True:
            await asyncio.sleep(60); app["bridge"].gc()
    t = asyncio.create_task(loop())
    yield
    t.cancel()


def public_app(ledger=None, tel=None):
    app = web.Application(client_max_size=4 << 20)
    app["ledger"], app["tel"], app["bridge"] = ledger, tel, Bridge()
    app.cleanup_ctx.append(bridge_gc)
    r, w = app.router, cors_preflight

    def route(method, path, handler):
        r.add_route(method, path, w(handler)); r.add_route("OPTIONS", path, w(handler))
    # --- the 33 endpoints of tonapi_used.txt
    route("GET", "/v2/status", h_status)
    route("GET", "/v2/rates", h_rates)
    route("GET", "/v2/accounts/{account_id}", h_account)
    route("POST", "/v2/accounts/_bulk", h_accounts_bulk)
    route("GET", "/v2/accounts/{account_id}/events", h_account_events)
    route("GET", "/v2/accounts/{account_id}/events/{event_id}", h_account_event)
    route("GET", "/v2/events/{event_id}", h_event)
    route("GET", "/v2/wallet/{account_id}", h_wallet)
    route("GET", "/v2/wallet/{account_id}/seqno", h_seqno)
    route("POST", "/v2/wallet/emulate", h_emulate)
    route("POST", "/v2/blockchain/message", h_message)
    route("GET", "/v2/blockchain/config", h_config)
    route("GET", "/v2/liteserver/get_time", h_time)
    route("GET", "/v2/accounts/{account_id}/publickey", h_pubkey)
    route("GET", "/v2/pubkeys/{public_key}/wallets", h_pubkey_wallets)
    route("POST", "/v2/pubkeys/wallets/_bulk", h_pubkeys_bulk)
    route("GET", "/v2/accounts/{account_id}/jettons", static({"balances": []}))
    route("GET", "/v2/accounts/{account_id}/jettons/{jetton_id}", nf("jetton wallet not found"))
    route("GET", "/v2/accounts/{account_id}/jettons/{jetton_id}/history", static({"events": [], "next_from": 0}))
    route("GET", "/v2/jettons/{account_id}", nf("jetton not found"))
    route("GET", "/v2/jettons/{jetton_id}/transfer/{account_id}/payload", nf("jetton not found"))
    route("GET", "/v2/accounts/{account_id}/nfts", static({"nft_items": []}))
    route("GET", "/v2/nfts/{account_id}", nf("nft not found"))
    route("POST", "/v2/nfts/_bulk", static({"nft_items": []}))
    route("GET", "/v2/accounts/{account_id}/dns/expiring", static({"items": []}))
    route("GET", "/v2/staking/pools", static({"pools": [], "implementations": {}}))
    route("GET", "/v2/staking/nominator/{account_id}/pools", static({"pools": []}))
    route("GET", "/v2/gasless/config", h_gasless_config)
    route("POST", "/v2/gasless/estimate/{master_id}", static({"error": "gasless transfers are not available"}, 400))
    route("POST", "/v2/gasless/send", static({"error": "gasless transfers are not available"}, 400))
    route("POST", "/v2/migration/wallets", static({"wallets": []}))
    route("POST", "/v2/migration/prepare", static({"error": "wallet migration is not available"}, 400))
    # live updates
    r.add_get("/v2/sse/accounts/transactions", sse_accounts)
    r.add_get("/v2/sse/accounts/traces", sse_accounts)
    # TON Connect bridge, app config, small app APIs
    r.add_route("*", "/bridge/events", bridge_events)
    r.add_route("*", "/bridge/message", bridge_message)
    for p in ("/keys/all", "/api/keys/all"):
        r.add_get(p, keys_all)
    for path, payload in (("/api/stories", {"stories": []}), ("/api/banners", {"banners": []}), ("/api/notifications", {"notifications": []}),
                          ("/api/staking/ethena", {}), ("/api/apps/popular", {"data": {"categories": [], "apps": []}}),
                          ("/api/currencies", {"currencies": []}), ("/v1/scam/domains", {"items": []}),
                          ("/api/fiat/methods", {"data": {"layoutByCountry": [], "categories": [], "defaultLayout": {"methods": []}, "buy": [], "sell": []}}),
                          ("/v2/onramp/currencies", {"items": []}), ("/v2/onramp/payment_methods", {"items": []}), ("/v2/onramp/merchants", {"items": []})):
        r.add_get(path, static(payload))
    r.add_get("/api/stories/{id}", static({"pages": [], "is_auto_show": False}))
    r.add_get("/api/my/ip", my_ip)
    r.add_route("*", "/aptabase/{tail:.*}", sink)
    r.add_get("/static/ton.png", icon)
    r.add_get("/images/jetton.jpg", icon)
    r.add_get("/health", health)
    r.add_get("/", index)
    return app


def internal_app(ledger=None, tel=None):
    app = web.Application(client_max_size=1 << 20)
    app["ledger"], app["tel"] = ledger, tel
    p = "/dropkeeper/internal/"
    app.router.add_post(p + "keeper-connect", i_connect)
    app.router.add_post(p + "migrate", i_migrate)
    app.router.add_post(p + "exchange", i_exchange)
    app.router.add_post(p + "credit", i_credit)
    app.router.add_get(p + "balance", i_balance)
    app.router.add_get("/health", health)
    return app


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    tel, pool = None, None
    if env("DATABASE_URL"):
        import asyncpg
        pool = await asyncpg.create_pool(env("DATABASE_URL"), min_size=1, max_size=6)
        tel = PgTel(pool)
    else:
        log.warning("DATABASE_URL is not set: wallets cannot be linked to DropGram accounts, balances are local")
    ledger = Ledger(DB_PATH, tel)
    runners = []
    for app, host, port in ((public_app(ledger, tel), env("PUBLIC_HOST", "127.0.0.1"), int(env("PUBLIC_PORT", "8120"))),
                            (internal_app(ledger, tel), "127.0.0.1", int(env("INTERNAL_PORT", "8090")))):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        runners.append(runner)
        log.info("listening on %s:%s", host, port)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
