#!/usr/bin/env python3
"""Race-mode VAULT watcher with free speed upgrades.

- WebSocket accountSubscribe (processed commitment) for instant detection,
  with a 2s processed polling fallback.
- A fully pre-signed transaction is kept ready in memory; its blockhash is
  refreshed every 20s, so a trigger needs no build/sign round-trips.
- On a source gain: simulate the pre-signed tx (gate: receiver must gain),
  then broadcast via multiple RPC endpoints in parallel (skipPreflight).
- Keys are read from wallets/*.json on this machine only; never printed.
"""
import base64
import hashlib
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
RPCS = ["https://solana-rpc.publicnode.com", "https://api.mainnet-beta.solana.com"]
WS_HOSTS = ["api.mainnet-beta.solana.com", "solana-rpc.publicnode.com"]
STATE_PATH = os.path.join(BASE, "watcher-state.json")

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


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
    keys = [GAS_WALLET, AUTHORITY, RECEIVER, SOURCE, COMPUTE_BUDGET, PROGRAM]
    msg = bytes([2, 0, 2])  # required sigs, readonly signed, readonly unsigned
    msg += shortvec(len(keys)) + b"".join(b58decode(k) for k in keys)
    msg += b58decode(blockhash_b58)
    ixs = [
        (4, [], bytes([2]) + struct.pack("<I", CU_LIMIT)),
        (4, [], bytes([3]) + struct.pack("<Q", CU_PRICE)),
        (5, [1, 2, 3], bytes([0x01])),
    ]
    msg += shortvec(len(ixs))
    for prog_idx, accts, data in ixs:
        msg += bytes([prog_idx]) + shortvec(len(accts)) + bytes(accts)
        msg += shortvec(len(data)) + data
    sigs = GAS_KEY.sign(msg) + AUTH_KEY.sign(msg)
    return shortvec(2) + sigs + msg


class Presigned:
    def __init__(self):
        self.lock = threading.Lock()
        self.tx = None
        self.built_at = 0

    def refresh(self):
        bh = rpc_any("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]
        tx = build_signed_tx(bh)
        with self.lock:
            self.tx, self.built_at = tx, time.time()
        return tx

    def get(self):
        with self.lock:
            tx, age = self.tx, time.time() - self.built_at
        if tx is None or age > 45:
            return self.refresh()
        return tx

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
            results[url] = rpc(
                url,
                "sendTransaction",
                [payload, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}],
                timeout=10,
            )
        except Exception as e:
            results[url] = f"error: {e}"

    threads = [threading.Thread(target=send, args=(u,), daemon=True) for u in RPCS]
    for t in threads:
        t.start()
    # Do not wait for slow endpoints: the tx is already on its way.
    deadline = time.time() + 3
    while time.time() < deadline and len(results) < len(RPCS):
        time.sleep(0.05)
    log(f"Broadcast via {len(RPCS)} RPCs: {results}")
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


# --- Minimal WebSocket client (stdlib only) ----------------------------------

def ws_connect(host):
    raw = socket.create_connection((host, 443), timeout=15)
    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET / HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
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


def ws_loop(watcher):
    host_idx = 0
    while True:
        host = WS_HOSTS[host_idx % len(WS_HOSTS)]
        host_idx += 1
        try:
            sock, rest = ws_connect(host)
            reader = WSReader(sock, rest)
            subs = {}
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
            log(f"WebSocket connected to {host}; subscribing (processed)...")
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
                    subs[msg["result"]] = [SOURCE, RECEIVER][msg["id"] - 1]
                    log(f"Subscribed to {subs[msg['result']][:8]}... (sub {msg['result']})")
                elif msg.get("method") == "accountNotification":
                    sub = msg["params"]["subscription"]
                    lamports = msg["params"]["result"]["value"]["lamports"]
                    addr = subs.get(sub)
                    if addr == SOURCE:
                        watcher.handle_source_balance(lamports, "websocket")
                    elif addr == RECEIVER:
                        watcher.receiver_balance = lamports
        except Exception as e:
            try:
                stop_ping.set()
            except Exception:
                pass
            log(f"WebSocket error ({host}): {e}; reconnecting in 3s (poll fallback active)")
            time.sleep(3)


def poll_loop(watcher):
    while True:
        try:
            watcher.handle_source_balance(get_balance(SOURCE), "poll")
        except Exception as e:
            log(f"Poll error: {e}")
        time.sleep(2)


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
    PRESIGNED.refresh()
    log("Pre-signed transaction ready.")
    threading.Thread(target=PRESIGNED.refresher, daemon=True).start()
    threading.Thread(target=poll_loop, args=(watcher,), daemon=True).start()
    ws_loop(watcher)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
