import asyncio, base64, hashlib, json, os, struct, sys, time
os.environ["PUBLIC_BASE"] = "https://keeper.dropgrams.com"
import keeper_server as ks
from keeper_server import Cell, to_boc
from aiohttp.test_utils import TestServer, TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

TON = 10 ** 9

# ---------------------------------------------------------------- tiny builders (independent of the server's parsing code)
def bits_of(v, n): return format(v, f"0{n}b")
def grams(v):
    if v == 0: return "0000"
    nb = (v.bit_length() + 7) // 8
    return bits_of(nb, 4) + bits_of(v, nb * 8)
def addr_bits(raw):
    wc, h = raw.split(":"); return "10" + "0" + bits_of(int(wc) & 0xff, 8) + bits_of(int(h, 16), 256)
def text_body(text):
    return Cell("0" * 32 + "".join(bits_of(b, 8) for b in text.encode())) if text else Cell()
def internal(dest, value, text=""):
    body = text_body(text)
    bits = "0" + "1" + "1" + "0" + "00" + addr_bits(dest) + grams(value) + "0" + grams(0) + grams(0) + "0" * 64 + "0" * 32 + "0" + "1"
    return Cell(bits, [body])

class Wallet:
    def __init__(self, version, seed=None):
        self.version = version
        self.priv = Ed25519PrivateKey.generate()
        self.pub = self.priv.public_key().public_bytes_raw()
        pubbits = bits_of(int.from_bytes(self.pub, "big"), 256)
        if version == "v5r1":
            data = Cell("1" + "0" * 32 + bits_of(0x7FFFFF11, 32) + pubbits)       # is_sig_allowed + seqno + wallet_id + key
        else:
            data = Cell("0" * 32 + bits_of(698983191, 32) + pubbits + "0")         # seqno + subwallet + key + plugins
        code = Cell(bits_of(int.from_bytes(os.urandom(8), "big"), 64))
        self.init = Cell("0" + "0" + "1" + "1" + "0", [code, data])
        self.addr_hash = self.init.hash()
        self.raw = "0:" + self.addr_hash.hex()

    def body(self, seqno, actions, valid_until=None, priv=None):
        valid_until = valid_until or int(time.time()) + 300
        priv = priv or self.priv
        if self.version == "v5r1":
            cur = Cell()
            for mode, msg in actions:
                cur = Cell(bits_of(0x0EC3C86D, 32) + bits_of(mode, 8), [cur, msg])
            head = bits_of(0x7369676E, 32) + bits_of(0x7FFFFF11, 32) + bits_of(valid_until, 32) + bits_of(seqno, 32) + "1" + "0"
            signed = Cell(head, [cur])
            sig = priv.sign(signed.hash())
            return Cell(head + "".join(bits_of(b, 8) for b in sig), [cur])
        inner = bits_of(698983191, 32) + bits_of(valid_until, 32) + bits_of(seqno, 32)
        if self.version == "v4r2": inner += bits_of(0, 8)
        for mode, msg in actions: inner += bits_of(mode, 8)
        signed = Cell(inner, [m for _, m in actions])
        sig = priv.sign(signed.hash())
        return Cell("".join(bits_of(b, 8) for b in sig) + inner, signed.refs)

    def boc(self, seqno, actions, with_init=None, **kw):
        body = self.body(seqno, actions, **kw)
        with_init = (seqno == 0) if with_init is None else with_init
        head = "10" + "00" + addr_bits(self.raw)[:0] + "10" + "0" + bits_of(0, 8) + bits_of(int.from_bytes(self.addr_hash, "big"), 256) + grams(0)
        if with_init: msg = Cell(head + "1" + "1" + "1", [self.init, body])
        else: msg = Cell(head + "0" + "1", [body])
        return base64.b64encode(to_boc(msg)).decode()

    def proof(self, user_id, domain="fragment.dropgrams.com", payload="abc"):
        ts = int(time.time()); dom = domain.encode()
        msg = b"ton-proof-item-v2/" + struct.pack(">i", 0) + self.addr_hash + struct.pack("<I", len(dom)) + dom + struct.pack("<Q", ts) + payload.encode()
        digest = hashlib.sha256(b"\xff\xff" + b"ton-connect" + hashlib.sha256(msg).digest()).digest()
        return {"user_id": user_id, "address": self.raw, "public_key": self.pub.hex(), "state_init": base64.b64encode(to_boc(self.init)).decode(),
                "timestamp": ts, "domain": domain, "payload": payload, "signature": base64.b64encode(self.priv.sign(digest)).decode()}


async def main():
    h = ks.parse_boc(base64.b64decode("te6ccgEBAQEAAgAAAA==")).hash()
    assert h.hex() == "96a296d224f285c67bee93c30f8a309157f0daa35dc5b87e410b78630a09cfc7"
    print("ok cell hash = known constant")

    tel = ks.MemTel(); led = ks.Ledger(":memory:", tel)
    pub = TestClient(TestServer(ks.public_app(led, tel))); await pub.start_server()
    inn = TestClient(TestServer(ks.internal_app(led, tel))); await inn.start_server()

    A, B, L = Wallet("v5r1"), Wallet("v4r2"), Wallet("v3r2")
    async def bal(w): return (await (await pub.get(f"/v2/accounts/{w.raw}")).json())["balance"]
    async def send(w, seqno, actions, **kw):
        r = await pub.post("/v2/blockchain/message", json={"boc": w.boc(seqno, actions, **kw)}); return r.status, await r.json()

    # top up A locally (internal API), L is linked to DropGram user 77 whose balance is 3 TON
    r = await inn.post("/dropkeeper/internal/credit", json={"address": A.raw, "nano": 5 * TON}); assert r.status == 200
    r = await inn.post("/dropkeeper/internal/keeper-connect", json=L.proof(77)); j = await r.json(); assert r.status == 200 and j["address"] == L.raw, j
    tel.bal[77] = 3 * TON
    assert await bal(L) == 3 * TON and (await (await pub.get(f"/v2/accounts/{A.raw}")).json())["status"] == "uninit"
    print("ok link registers the wallet and its balance IS the DropGram balance")

    # 1) A (v5, first message with state_init) -> B, with a comment
    st, j = await send(A, 0, [(3, internal(B.raw, 1 * TON, "привет"))]); assert st == 200, j
    assert await bal(A) == 4 * TON and await bal(B) == 1 * TON
    a = await (await pub.get(f"/v2/accounts/{A.raw}")).json()
    assert a["status"] == "active" and (await (await pub.get(f"/v2/wallet/{A.raw}/seqno")).json())["seqno"] == 1
    pk = await (await pub.get(f"/v2/accounts/{A.raw}/publickey")).json(); assert pk["public_key"] == A.pub.hex()
    print("ok v5 wallet sends, balances and seqno move")

    # 2) replay, bad signature, expired, not enough money
    st, j = await send(A, 0, [(3, internal(B.raw, 1, ""))], with_init=False); assert st == 400 and "seqno" in j["error"].lower(), j
    st, j = await send(A, 1, [(3, internal(B.raw, 1, ""))], priv=Ed25519PrivateKey.generate()); assert st == 400, j
    st, j = await send(A, 1, [(3, internal(B.raw, 1, ""))], valid_until=int(time.time()) - 10); assert st == 400, j
    st, j = await send(A, 1, [(3, internal(B.raw, 99 * TON, ""))]); assert st == 400 and "средств" in j["error"], j
    assert await bal(A) == 4 * TON
    print("ok replay / forged signature / expired / overdraft are refused")

    # 3) A -> linked L: the DropGram balance grows; L (v3) -> B: the DropGram balance shrinks
    st, j = await send(A, 1, [(3, internal(L.raw, TON // 2, "для L"))]); assert st == 200, j
    assert tel.bal[77] == 3 * TON + TON // 2 and await bal(A) == 4 * TON - TON // 2
    st, j = await send(L, 0, [(3, internal(B.raw, 2 * TON, "")), (3, internal(A.raw, TON // 4, "два перевода"))]); assert st == 200, j
    assert tel.bal[77] == 3 * TON + TON // 2 - 2 * TON - TON // 4, tel.bal
    assert await bal(B) == 3 * TON and any(r[1] < 0 and r[2] == "два перевода" or r[1] < 0 for r in tel.log) and any(r[2] == "для L" and r[1] > 0 for r in tel.log)
    print("ok v3 wallet linked to DropGram spends/receives the account balance (2 actions in one message)")

    # 4) B (v4) sends everything (mode 128)
    st, j = await send(B, 0, [(128, internal(A.raw, 0, ""))]); assert st == 200, j
    assert await bal(B) == 0
    print("ok v4 wallet, send-all mode")

    # 5) events: list, by id, by alias, other side, global event
    ev = await (await pub.get(f"/v2/accounts/{A.raw}/events?limit=10")).json()
    assert len(ev["events"]) >= 3 and ev["events"][0]["lt"] > ev["events"][-1]["lt"]
    first = ev["events"][-1]
    assert first["actions"][0]["TonTransfer"]["comment"] == "привет" and first["extra"] == 0
    r = await pub.get(f"/v2/accounts/{B.raw}/events/{first['event_id']}"); jb = await r.json(); assert r.status == 200 and jb["account"]["address"] == B.raw
    r = await pub.get(f"/v2/events/{first['event_id']}"); jg = await r.json(); assert jg["value_flow"] and jg["actions"][0]["type"] == "TonTransfer"
    assert (await pub.get(f"/v2/events/{'00' * 32}")).status == 404
    page = await (await pub.get(f"/v2/accounts/{A.raw}/events?limit=1")).json(); assert page["next_from"] != 0
    print("ok event history, lookups and paging")

    # 6) emulate does not change anything and reports the amount
    bef = await bal(A)
    r = await pub.post("/v2/wallet/emulate", json={"boc": A.boc(2, [(3, internal(B.raw, TON, "x"))])}); je = await r.json()
    assert r.status == 200 and je["risk"]["ton"] == TON and je["event"]["actions"][0]["type"] == "TonTransfer" and await bal(A) == bef
    print("ok emulate")

    # 7) public key -> wallets, rates, status, time, friendly addresses
    j = await (await pub.get(f"/v2/pubkeys/{A.pub.hex()}/wallets")).json(); assert j["accounts"][0]["address"] == A.raw and j["accounts"][0]["interfaces"] == ["wallet_v5r1"]
    j = await (await pub.post("/v2/pubkeys/wallets/_bulk", json={"public_keys": [A.pub.hex()]})).json(); assert j["items"][0]["wallets"]
    j = await (await pub.get("/v2/rates?tokens=ton&currencies=USD,EUR")).json(); assert j["rates"]["TON"]["prices"]["USD"] == 1.36
    friendly = base64.urlsafe_b64encode(b"\x51\x00" + A.addr_hash + b"\x00\x00").decode()
    assert (await (await pub.get(f"/v2/accounts/{friendly}")).json())["address"] == A.raw
    j = await (await pub.post("/v2/accounts/_bulk", json={"account_ids": [A.raw, B.raw]})).json(); assert len(j["accounts"]) == 2
    assert (await (await pub.get("/v2/status")).json())["rest_online"] is True
    print("ok pubkey lookups, rates, friendly addresses, bulk")

    # 8) every endpoint of tonapi_used.txt (count > 0) answers with JSON
    rows = [l.split("\t") for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if l.strip()]
    used = [r for r in rows if int(r[4]) > 0]
    subs = {"{account_id}": A.raw, "{event_id}": first["event_id"], "{jetton_id}": "0:" + "ab" * 32, "{master_id}": "0:" + "cd" * 32,
            "{public_key}": A.pub.hex()}
    bodies = {"/v2/accounts/_bulk": {"account_ids": [A.raw]}, "/v2/pubkeys/wallets/_bulk": {"public_keys": [A.pub.hex()]}, "/v2/nfts/_bulk": {"account_ids": []},
              "/v2/migration/wallets": {"account_ids": [A.raw]}, "/v2/migration/prepare": {"from": A.raw, "to": B.raw}, "/v2/gasless/estimate/{master_id}": {},
              "/v2/gasless/send": {"boc": ""}, "/v2/blockchain/message": {"boc": A.boc(2, [(3, internal(B.raw, 1, ""))])},
              "/v2/wallet/emulate": {"boc": A.boc(2, [(3, internal(B.raw, 1, ""))])}}
    seen = 0
    for g, method, path, opid, cnt in used:
        url = path
        for k, v in subs.items(): url = url.replace(k, v)
        r = await pub.request(method, url, json=bodies.get(path, {}) if method == "POST" else None)
        assert r.status in (200, 400, 404), (path, r.status)
        assert isinstance(await r.json(), dict), path
        seen += 1
    assert seen == len(used) == 32, (seen, len(used))
    print("ok all", seen, "endpoints of tonapi_used.txt answer")

    # 9) live updates reach a subscriber when a transfer touches the address
    r = await pub.get("/v2/sse/accounts/transactions", params={"accounts": B.raw}); buf = b""
    async def read_msg():
        nonlocal buf
        async for ch in r.content.iter_any():
            buf += ch
            if b"event: message" in buf: return
    t = asyncio.create_task(read_msg()); await asyncio.sleep(0.2)
    sq = (await (await pub.get(f"/v2/wallet/{A.raw}/seqno")).json())["seqno"]
    st, j = await send(A, sq, [(3, internal(B.raw, 1000, ""))]); assert st == 200, j
    await asyncio.wait_for(t, 3); assert B.raw.encode() in buf; r.close()
    print("ok live update (SSE)")

    # 10) bridge
    a_id, b_id = "aa" * 32, "bb" * 32
    async def listen(cid):
        r = await pub.get("/bridge/events", params={"client_id": cid}); b = b""
        async for ch in r.content.iter_any():
            b += ch
            if b"event: message" in b: break
        r.close(); return b.decode()
    t = asyncio.create_task(listen(b_id)); await asyncio.sleep(0.2)
    r = await pub.post("/bridge/message", params={"client_id": a_id, "to": b_id, "ttl": 60}, data=b"aGVsbG8="); assert (await r.json())["statusCode"] == 200
    assert "aGVsbG8=" in await asyncio.wait_for(t, 3)
    print("ok bridge")

    # 11) config for the app has every key it requires and nothing testnet-specific
    cfg = await (await pub.get("/keys/all")).json()
    for k in ["supportLink","NFTOnExplorerUrl","transactionExplorer","accountExplorer","mercuryoSecret","tonapiMainnetHost","tonapiTestnetHost","stonfiUrl",
              "tonNFTsMarketplaceEndpoint","directSupportUrl","tonkeeperNewsUrl","tonCommunityUrl","tonCommunityChatUrl","tonApiV2Key","flags","faq_url",
              "aptabaseEndpoint","aptabaseAppKey","stakingInfoUrl","stories","region","privacy_policy","terms_of_use","faq_tron_fee_url"]:
        assert k in cfg["mainnet"], k
    assert "tonapi.io" not in json.dumps(cfg) and "shuzagram" not in json.dumps(cfg)
    print("ok app config")

    # 12) connect refuses bad proofs
    W = Wallet("v4r2")
    bad = {"other site": W.proof(5, domain="evil.com"), "other address": {**W.proof(5), "address": "0:" + "11" * 32},
           "other key": {**W.proof(5), "public_key": "22" * 32}, "forged": {**W.proof(5), "signature": base64.b64encode(b"\x00" * 64).decode()}}
    for name, p in bad.items():
        r = await inn.post("/dropkeeper/internal/keeper-connect", json=p); assert r.status == 400, (name, r.status)
    r = await inn.post("/dropkeeper/internal/keeper-connect", json={**L.proof(99)}); assert r.status == 409      # L already belongs to user 77
    r = await inn.post("/dropkeeper/internal/migrate", json={}); assert (await r.json())["shared"] is True
    print("ok connect refuses bad proofs and double linking")
    for c in (pub, inn): await c.close()

if __name__ == '__main__':
    asyncio.run(main())
