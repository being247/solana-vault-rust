#!/usr/bin/env python3
"""Race-mode VAULT watcher with free speed upgrades.

- WebSocket accountSubscribe (processed commitment) for instant detection,
  with a 2s processed polling fallback.
- A fully pre-signed transaction is kept ready in memory; its blockhash is
  refreshed every 20s, so a trigger needs no build/sign round-trips.
- On a source gain above the fee: broadcast immediately (no simulation);
  small gains keep the simulation gate.
- Parallel WebSocket subscriptions on two hosts, persistent pre-warmed
  HTTPS connections for broadcast, and an optional Jito bundle path
  (JITO_TIP_LAMPORTS > 0) submitting [claim tx, tip tx] to Frankfurt and
  Amsterdam block engines alongside the regular RPC broadcast. The claim
  signature is identical on both paths, so only one can land; the tip is
  paid only if the bundle lands.
- Keys are read from wallets/*.json on this machine only; never printed.
"""
import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.request

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BASE = os.path.dirname(os.path.abspath(__file__))
SOURCE = "2iPrATJ5PoWnMacppzuwnGKsYxhrnEJJhHfyDEctpWDV"
RECEIVER = os.environ.get("RECIPIENT_ADDRESS", "7BF6xCbLUtdBtYsf8jrrwm9BjLNjnWRnEeeZ54ryG8TB")
AUTHORITY = "F6hryaUENxTidBb35KtqBpRRK8EUj4AhmZx6j1pe2pnz"
GAS_WALLET = "H5d7PL6quDfgq9dcfmtkpGu1XMwTo9izTbESv6B93chG"
PROGRAM = "VAULTkV5rgY9WqZtvaMHvctrKMwQw8bCfSJF4nga2D4"
COMPUTE_BUDGET = "ComputeBudget111111111111111111111111111111"
CU_LIMIT = int(os.environ.get("COMPUTE_UNIT_LIMIT", "2176"))
CU_PRICE = int(os.environ.get("COMPUTE_UNIT_PRICE_MICRO_LAMPORTS", "17300000"))
RPCS = ["https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"]
JITO_TIP = int(os.environ.get("JITO_TIP_LAMPORTS", "0"))
JITO_HOSTS = ["frankfurt.mainnet.block-engine.jito.wtf",
              "amsterdam.mainnet.block-engine.jito.wtf",
              "london.mainnet.block-engine.jito.wtf",
              "dublin.mainnet.block-engine.jito.wtf"]
SYSTEM_PROGRAM = "11111111111111111111111111111111"
# Helius Sender (SWQOS-only): when HELIUS_TIP_LAMPORTS > 0 and helius.env
# exists beside this file, the claim tx itself carries a tip transfer to a
# Helius tip account and is also submitted via Sender. One claim signature
# on every path, so it can only land (and pay) once.
HELIUS_TIP = int(os.environ.get("HELIUS_TIP_LAMPORTS", "0"))
HELIUS_TIP_ACCOUNT = "4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE"
HELIUS_KEY = ""
try:
    with open(os.path.join(BASE, "helius.env")) as _f:
        HELIUS_KEY = _f.read().strip()
except Exception:
    pass
HELIUS_ON = HELIUS_TIP > 0 and bool(HELIUS_KEY)
WS_HOSTS = ["api.mainnet-beta.solana.com", "solana-rpc.publicnode.com"]
STATE_PATH = os.path.join(BASE, "watcher-state.json")

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def log(msg):
    now = time.time()
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}."
          f"{int(now % 1 * 1000):03d}] {msg}", flush=True)


def b58decode(s):
    n = 0
    for c in s:
        n = n * 58 + B58.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def b58encode(raw):
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    pad = len(raw) - len(raw.lstrip(b"\x00"))
    return "1" * pad + out


def rpc(url, method, params, timeout=8):
    req = urllib.request.Request(
        url,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        d = json.load(resp)
    if "error" in d:
        raise RuntimeError(f"{method} error: {d['error']}")
    return d["result"]


class WarmConn:
    """One persistent HTTPS connection, kept warm so a broadcast does not
    pay DNS + TCP + TLS setup inside the race."""

    def __init__(self, host, path="/"):
        self.host, self.path = host, path
        self.conn = None
        self.lock = threading.Lock()

    def _post(self, body, timeout):
        if self.conn is None:
            self.conn = http.client.HTTPSConnection(self.host, timeout=timeout)
        self.conn.request("POST", self.path, body=body,
                          headers={"Content-Type": "application/json"})
        resp = self.conn.getresponse()
        data = resp.read()
        return resp.status, data

    def call(self, method, params, timeout=10):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                           "params": params}).encode()
        with self.lock:
            try:
                status, data = self._post(body, timeout)
            except Exception:
                self.conn = None
                status, data = self._post(body, timeout)
            if status == 429:
                raise RuntimeError(f"{method} HTTP 429")
            d = json.loads(data)
            if "error" in d:
                raise RuntimeError(f"{method} error: {d['error']}")
            return d["result"]

    def warm(self):
        try:
            self.call("getHealth", [], timeout=5)
        except Exception:
            pass


WARM = {url: WarmConn(url.split("://", 1)[1]) for url in RPCS}
HELIUS_WARM = (
    WarmConn("mainnet.helius-rpc.com",
             f"/fast?api-key={HELIUS_KEY}&swqos_only=true")
    if HELIUS_ON else None
)
JITO_WARM = {h: WarmConn(h, "/api/v1/bundles") for h in JITO_HOSTS}


def warmer():
    while True:
        for w in list(WARM.values()):
            w.warm()
        time.sleep(15)


def rpc_any(method, params, timeout=8):
    last = None
    for url in RPCS:
        try:
            return rpc(url, method, params, timeout)
        except Exception as e:
            last = e
    raise last


def get_balance(addr):
    return rpc_any("getBalance", [addr, {"commitment": "processed"}])["value"]


def load_key(path, expected_pub):
    with open(path) as f:
        raw = bytes(json.load(f))
    seed, pub = raw[:32], raw[32:64]
    if b58encode(pub) != expected_pub:
        raise RuntimeError(f"keypair {path} does not match {expected_pub}")
    return Ed25519PrivateKey.from_private_bytes(seed)


GAS_KEY = load_key(os.path.join(BASE, "wallets/gas-wallet.json"), GAS_WALLET)
AUTH_KEY = load_key(os.path.join(BASE, "wallets/authority.json"), AUTHORITY)


def shortvec(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            out += bytes([b])
            return out


def build_signed_tx(blockhash_b58):
    # Accounts: 0 gas payer (signer,w), 1 authority (signer,w), 2 receiver (w),
    # 3 source (w), 4 compute budget (r), 5 vault program (r)
    # With Helius on: + 6 helius tip account (w), 7 system program (r), and
    # a tip transfer instruction from the gas wallet.
    # Account order must be: signer-writable, writable, readonly.
    if HELIUS_ON:
        keys = [GAS_WALLET, AUTHORITY, RECEIVER, SOURCE, HELIUS_TIP_ACCOUNT,
                COMPUTE_BUDGET, PROGRAM, SYSTEM_PROGRAM]
        cb_idx, vault_idx = 5, 6
    else:
        keys = [GAS_WALLET, AUTHORITY, RECEIVER, SOURCE, COMPUTE_BUDGET, PROGRAM]
        cb_idx, vault_idx = 4, 5
    readonly_unsigned = 3 if HELIUS_ON else 2
    msg = bytes([2, 0, readonly_unsigned])
    msg += shortvec(len(keys)) + b"".join(b58decode(k) for k in keys)
    msg += b58decode(blockhash_b58)
    ixs = [
        (cb_idx, [], bytes([2]) + struct.pack("<I", CU_LIMIT)),
        (cb_idx, [], bytes([3]) + struct.pack("<Q", CU_PRICE)),
        (vault_idx, [1, 2, 3], bytes([0x01])),
    ]
    if HELIUS_ON:
        ixs.append((7, [0, 4], struct.pack("<I", 2) + struct.pack("<Q", HELIUS_TIP)))
    msg += shortvec(len(ixs))
    for prog_idx, accts, data in ixs:
        msg += bytes([prog_idx]) + shortvec(len(accts)) + bytes(accts)
        msg += shortvec(len(data)) + data
    sigs = GAS_KEY.sign(msg) + AUTH_KEY.sign(msg)
    return shortvec(2) + sigs + msg


def build_tip_tx(blockhash_b58, tip_account, lamports):
    # Accounts: 0 gas payer (signer,w), 1 tip account (w), 2 system (r)
    keys = [GAS_WALLET, tip_account, SYSTEM_PROGRAM]
    msg = bytes([1, 0, 1])
    msg += shortvec(len(keys)) + b"".join(b58decode(k) for k in keys)
    msg += b58decode(blockhash_b58)
    data = struct.pack("<I", 2) + struct.pack("<Q", lamports)  # transfer
    msg += shortvec(1) + bytes([2]) + shortvec(2) + bytes([0, 1])
    msg += shortvec(len(data)) + data
    return shortvec(1) + GAS_KEY.sign(msg) + msg


TIP_ACCOUNTS = []


def fetch_tip_accounts():
    global TIP_ACCOUNTS
    for h in JITO_HOSTS:
        try:
            TIP_ACCOUNTS = JITO_WARM[h].call("getTipAccounts", [], timeout=8)
            log(f"Jito tip accounts fetched via {h}: {len(TIP_ACCOUNTS)}")
            return
        except Exception as e:
            log(f"getTipAccounts via {h} failed: {e}")


class Presigned:
    def __init__(self):
        self.lock = threading.Lock()
        self.tx = None
        self.tip_tx = None
        self.built_at = 0
        self.sent_tx = None
        self.sent_at = 0.0

    def refresh(self):
        bh = rpc_any("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]
        tx = build_signed_tx(bh)
        tip_tx = None
        if JITO_TIP > 0 and TIP_ACCOUNTS:
            tip_tx = build_tip_tx(bh, TIP_ACCOUNTS[0], JITO_TIP)
        with self.lock:
            self.tx, self.tip_tx, self.built_at = tx, tip_tx, time.time()
        return tx

    def _stale_locked(self):
        if self.tx is None or time.time() - self.built_at > 45:
            return True
        # A claim already broadcast with this exact tx/signature: the next
        # deposit needs a fresh blockhash, not a replay of a processed tx.
        return self.tx == self.sent_tx and time.time() - self.sent_at > 1.5

    def bundle(self):
        with self.lock:
            if not self._stale_locked():
                return self.tx, self.tip_tx
        self.refresh()
        with self.lock:
            return self.tx, self.tip_tx

    def get(self):
        with self.lock:
            tx, stale = self.tx, self._stale_locked()
        if stale:
            return self.refresh()
        return tx

    def mark_sent(self, tx):
        with self.lock:
            self.sent_tx, self.sent_at = tx, time.time()
        # Re-arm immediately with a fresh signature for the next deposit.
        def _rearm():
            try:
                self.refresh()
            except Exception as e:
                log(f"Pre-sign refresh after send failed: {e}")
        threading.Thread(target=_rearm, daemon=True).start()

    def refresher(self):
        while True:
            try:
                self.refresh()
            except Exception as e:
                log(f"Pre-sign refresh error: {e}")
            time.sleep(20)


PRESIGNED = Presigned()


def simulate_gain(tx, receiver_before):
    params = [
        base64.b64encode(tx).decode(),
        {
            "encoding": "base64",
            "sigVerify": True,
            "commitment": "processed",
            "accounts": {"encoding": "base64", "addresses": [SOURCE, RECEIVER]},
        },
    ]
    res = rpc_any("simulateTransaction", params, timeout=10)["value"]
    if res.get("err"):
        raise RuntimeError(f"simulation err: {res['err']} logs={res.get('logs')}")
    accts = res.get("accounts") or []
    recv_after = accts[1]["lamports"] if len(accts) > 1 and accts[1] else receiver_before
    return recv_after - receiver_before, res.get("unitsConsumed")


def broadcast(tx):
    payload = base64.b64encode(tx).decode()
    sig = b58encode(tx[1:65])
    results = {}

    def send(url):
        try:
            results[url] = WARM[url].call(
                "sendTransaction",
                [payload, {"encoding": "base64", "skipPreflight": True,
                           "maxRetries": 0}],
                timeout=10,
            )
        except Exception as e:
            results[url] = f"error: {e}"

    def send_bundle(host, bundle_txs):
        try:
            results[f"jito:{host}"] = JITO_WARM[host].call(
                "sendBundle",
                [[base64.b64encode(t).decode() for t in bundle_txs],
                 {"encoding": "base64"}],
                timeout=10,
            )
        except Exception as e:
            results[f"jito:{host}"] = f"error: {e}"

    def send_helius():
        try:
            results["helius-sender"] = HELIUS_WARM.call(
                "sendTransaction",
                [payload, {"encoding": "base64", "skipPreflight": True,
                           "maxRetries": 0}],
                timeout=10,
            )
        except Exception as e:
            results["helius-sender"] = f"error: {e}"

    threads = [threading.Thread(target=send, args=(u,), daemon=True) for u in RPCS]
    if HELIUS_ON:
        threads.append(threading.Thread(target=send_helius, daemon=True))
    if JITO_TIP > 0:
        claim, tip_tx = PRESIGNED.bundle()
        if tip_tx is not None and claim == tx:
            threads += [threading.Thread(target=send_bundle,
                                          args=(h, [claim, tip_tx]), daemon=True)
                        for h in JITO_HOSTS]
    for t in threads:
        t.start()

    def rebroadcast():
        for delay in (0.4, 0.8):
            time.sleep(delay)
            for url in RPCS:
                try:
                    WARM[url].call(
                        "sendTransaction",
                        [payload, {"encoding": "base64", "skipPreflight": True,
                                   "maxRetries": 0}],
                        timeout=5,
                    )
                except Exception:
                    pass

    threading.Thread(target=rebroadcast, daemon=True).start()
    # Do not wait for slow endpoints: the tx is already on its way.
    deadline = time.time() + 3
    while time.time() < deadline and len(results) < len(threads):
        time.sleep(0.02)
    log(f"Broadcast via {len(threads)} paths: {results}")
    return sig


def confirm(sig, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            st = rpc_any(
                "getSignatureStatuses", [[sig], {"searchTransactionHistory": True}]
            )["value"][0]
            if st:
                if st.get("err"):
                    return f"failed on-chain: {st['err']}"
                if st.get("confirmationStatus") in ("confirmed", "finalized"):
                    return st["confirmationStatus"]
        except Exception:
            pass
        time.sleep(1)
    return "not confirmed within timeout (may still land)"


class Watcher:
    def __init__(self):
        self.lock = threading.Lock()
        self.reference = None
        self.last_seen = None
        self.last_attempt = None
        self.receiver_balance = 0
        try:
            with open(STATE_PATH) as f:
                st = json.load(f)
            self.reference = st.get("last_balance")
            self.last_seen = st.get("last_seen_balance", self.reference)
            self.last_attempt = st.get("last_attempt_balance")
        except Exception:
            pass

    def persist(self):
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(
                {
                    "last_balance": self.reference,
                    "last_seen_balance": self.last_seen,
                    "last_attempt_balance": self.last_attempt,
                },
                f,
            )
        os.replace(tmp, STATE_PATH)

    def attempt(self, balance, source_gain=0):
        t0 = time.time()
        tx = PRESIGNED.get()
        fee = 10000 + (CU_LIMIT * CU_PRICE + 999999) // 1000000
        if source_gain > fee:
            # Maximum speed: competing claims land ~1 slot after a deposit,
            # so broadcast the pre-signed tx immediately with no simulation
            # round-trip. Accepted trade-off: if the programme moves 0, the
            # fee is spent anyway.
            log(
                f"Source gain {source_gain} > fee {fee}: broadcasting immediately "
                f"(no simulation)..."
            )
        else:
            # Small gain: keep the simulation gate so we never burn a fee
            # larger than what could be claimed.
            try:
                gain, units = simulate_gain(tx, self.receiver_balance)
            except Exception as e:
                log(f"Simulation failed ({e}); rebuilding fresh tx and retrying once...")
                tx = PRESIGNED.refresh()
                gain, units = simulate_gain(tx, self.receiver_balance)
            log(
                f"Simulation: receiver would gain {gain} lamports "
                f"(units {units}, {int((time.time()-t0)*1000)}ms)"
            )
            if gain <= 0:
                log("Receiver gains 0; not sending, no fee paid.")
                return False
        sig = broadcast(tx)
        PRESIGNED.mark_sent(tx)
        log(f"Sent! Signature {sig}  https://solscan.io/tx/{sig}")
        status = confirm(sig)
        log(f"Confirmation: {status}")
        return True

    def handle_source_balance(self, balance, via):
        with self.lock:
            if self.reference is None:
                self.reference = self.last_seen = balance
                log(f"Baseline source balance: {balance} lamports (via {via})")
                self.persist()
                return
            if balance == self.last_seen:
                return
            gain = balance - self.reference
            log(
                f"Source balance changed: {self.last_seen} -> {balance} lamports "
                f"(gain vs reference {self.reference}: {gain}, via {via})"
            )
            self.last_seen = balance
            if balance < self.reference:
                self.reference = balance
                self.persist()
                return
            if gain > 0 and balance != self.last_attempt:
                self.last_attempt = balance
                self.persist()
                try:
                    sent = self.attempt(balance, source_gain=gain)
                except Exception as e:
                    log(f"Attempt error: {e}")
                    sent = False
                if sent:
                    time.sleep(2)
                    try:
                        self.reference = self.last_seen = get_balance(SOURCE)
                        self.receiver_balance = get_balance(RECEIVER)
                    except Exception:
                        pass
                    self.last_attempt = None
                    log(
                        f"Post-send source: {self.reference}, "
                        f"receiver: {self.receiver_balance} lamports"
                    )
                else:
                    self.reference = balance
                self.persist()


    def handle_log_mention(self, signature, via):
        # A successful transaction mentioning the source that does not invoke
        # the VAULT programme is the deposit itself (observed deposits are
        # 320k-8.25M lamports, far above the fee). Fire the pre-signed claim
        # immediately with no balance round-trip; a 3s cooldown and signature
        # dedup stop double-fires. Accepted trade-off, same as the blind
        # broadcast Duke approved: if this mention was not a deposit, the
        # fee is spent for 0 movement.
        now = time.time()
        with self.lock:
            if signature in getattr(self, "seen_sigs", set()):
                return
            self.seen_sigs = getattr(self, "seen_sigs", set())
            self.seen_sigs.add(signature)
            if len(self.seen_sigs) > 500:
                self.seen_sigs = {signature}
            if now - getattr(self, "last_blind_fire", 0) < 1:
                return
            self.last_blind_fire = now
            reference = self.reference
        log(f"Deposit log mention {signature[:12]} via {via}: firing blind")
        try:
            sent = self.attempt(reference or 0, source_gain=10**9)
        except Exception as e:
            log(f"Blind attempt error: {e}")
            sent = False
        if sent:
            time.sleep(2)
            with self.lock:
                try:
                    self.reference = self.last_seen = get_balance(SOURCE)
                    self.receiver_balance = get_balance(RECEIVER)
                except Exception:
                    pass
                self.last_attempt = None
                log(f"Post-send source: {self.reference}, "
                    f"receiver: {self.receiver_balance} lamports")
                self.persist()


# --- Minimal WebSocket client (stdlib only) ----------------------------------

def ws_connect(host, path="/"):
    raw = socket.create_connection((host, 443), timeout=15)
    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("WS handshake closed")
        buf += chunk
    if b"101" not in buf.split(b"\r\n")[0]:
        raise RuntimeError(f"WS handshake failed: {buf[:200]}")
    return sock, buf.split(b"\r\n\r\n", 1)[1]


def ws_send(sock, payload: bytes, opcode=1):
    mask = os.urandom(4)
    header = bytes([0x80 | opcode])
    ln = len(payload)
    if ln < 126:
        header += bytes([0x80 | ln])
    elif ln < 65536:
        header += bytes([0x80 | 126]) + struct.pack(">H", ln)
    else:
        header += bytes([0x80 | 127]) + struct.pack(">Q", ln)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(header + mask + masked)


class WSReader:
    def __init__(self, sock, buf=b""):
        self.sock, self.buf = sock, buf

    def read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("WS closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def read_message(self):
        payload = b""
        while True:
            b0, b1 = self.read_exact(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self.read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self.read_exact(8))[0]
            if b1 & 0x80:
                mask = self.read_exact(4)
                data = bytes(c ^ mask[i % 4] for i, c in enumerate(self.read_exact(ln)))
            else:
                data = self.read_exact(ln)
            if opcode == 9:  # ping -> pong
                ws_send(self.sock, data, opcode=10)
                continue
            if opcode == 10:  # pong, ignore
                continue
            if opcode == 8:
                raise RuntimeError("WS close frame")
            payload += data
            if fin:
                return payload


def ws_loop(watcher, host, path="/", label=None):
    label = label or host
    while True:
        try:
            sock, rest = ws_connect(host, path)
            reader = WSReader(sock, rest)
            subs = {}
            ws_send(
                sock,
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "logsSubscribe",
                        "params": [
                            {"mentions": [SOURCE]},
                            {"commitment": "processed"},
                        ],
                    }
                ).encode(),
            )
            for i, addr in enumerate([SOURCE, RECEIVER], start=1):
                ws_send(
                    sock,
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": i,
                            "method": "accountSubscribe",
                            "params": [
                                addr,
                                {"encoding": "base64", "commitment": "processed"},
                            ],
                        }
                    ).encode(),
                )
            log(f"WebSocket connected to {label}; subscribing (processed)...")
            sock.settimeout(90)
            stop_ping = threading.Event()

            def pinger():
                while not stop_ping.wait(25):
                    try:
                        ws_send(sock, b"ping", opcode=9)
                    except Exception:
                        return

            threading.Thread(target=pinger, daemon=True).start()
            while True:
                msg = json.loads(reader.read_message())
                if "id" in msg and "result" in msg:
                    subs[msg["result"]] = [SOURCE, RECEIVER, "LOGS"][msg["id"] - 1]
                    log(f"Subscribed to {str(subs[msg['result']])[:8]}... (sub {msg['result']})")
                elif msg.get("method") == "accountNotification":
                    sub = msg["params"]["subscription"]
                    lamports = msg["params"]["result"]["value"]["lamports"]
                    addr = subs.get(sub)
                    if addr == SOURCE:
                        watcher.handle_source_balance(lamports, "websocket")
                    elif addr == RECEIVER:
                        watcher.receiver_balance = lamports
                elif msg.get("method") == "logsNotification":
                    val = msg["params"]["result"]["value"]
                    logs = val.get("logs") or []
                    if val.get("err") is None and not any(
                        PROGRAM in line for line in logs
                    ):
                        watcher.handle_log_mention(val.get("signature", ""), label)
        except Exception as e:
            try:
                stop_ping.set()
            except Exception:
                pass
            log(f"WebSocket error ({label}): {e}; reconnecting in 3s (poll fallback active)")
            time.sleep(3)


def poll_loop(watcher):
    idx = 0
    while True:
        url = RPCS[idx % len(RPCS)]
        idx += 1
        try:
            bal = WARM[url].call(
                "getBalance", [SOURCE, {"commitment": "processed"}], timeout=5
            )["value"]
            watcher.handle_source_balance(bal, "poll")
        except Exception as e:
            log(f"Poll error ({url}): {e}")
            time.sleep(1)
        time.sleep(0.2)


def main():
    if "--selftest" in sys.argv:
        tx = PRESIGNED.refresh()
        recv = get_balance(RECEIVER)
        src = get_balance(SOURCE)
        gain, units = simulate_gain(tx, recv)
        log(
            f"SELFTEST ok: pre-signed tx {len(tx)} bytes, source {src}, "
            f"receiver {recv}, simulated gain {gain}, units {units}. Nothing sent."
        )
        return 0
    watcher = Watcher()
    watcher.receiver_balance = get_balance(RECEIVER)
    log(
        f"Race watcher: source {SOURCE} -> receiver {RECEIVER}; "
        f"fee ~{10000 + (CU_LIMIT * CU_PRICE + 999999)//1000000} lamports; "
        f"websocket(processed) + 2s poll fallback + pre-signed tx + multi-RPC broadcast"
    )
    if HELIUS_ON:
        log(f"Helius Sender path ON: tip {HELIUS_TIP} lamports in claim tx")
    elif HELIUS_TIP > 0:
        log("Helius tip set but helius.env missing; Sender path OFF")
    if JITO_TIP > 0:
        fetch_tip_accounts()
        log(f"Jito bundle path ON: tip {JITO_TIP} lamports via {JITO_HOSTS}")
    PRESIGNED.refresh()
    log("Pre-signed transaction ready.")
    threading.Thread(target=PRESIGNED.refresher, daemon=True).start()
    threading.Thread(target=poll_loop, args=(watcher,), daemon=True).start()
    threading.Thread(target=warmer, daemon=True).start()
    for host in WS_HOSTS:
        threading.Thread(target=ws_loop, args=(watcher, host), daemon=True).start()
    if HELIUS_KEY:
        # Helius WebSocket: logsSubscribe/accountSubscribe at processed
        # commitment actually deliver here, unlike the public endpoints.
        threading.Thread(
            target=ws_loop,
            args=(watcher, "mainnet.helius-rpc.com",
                  f"/?api-key={HELIUS_KEY}", "helius-ws"),
            daemon=True,
        ).start()
    while True:
        time.sleep(3600)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
