#!/usr/bin/env python3
"""Watch the source wallet for deposits and trigger the VAULT instruction.

Behaviour:
- Polls the source balance every POLL_SECONDS (default 5).
- When the balance has gained more than the gas fee (GAS_FEE_LAMPORTS,
  default 39,812) since the reference balance, it runs a signed simulation
  via ./run.sh. Smaller deposits accumulate toward that trigger.
- It only sends (./run.sh --send) if the simulation shows the receiver
  actually gaining lamports, so a no-op programme call never burns the fee.
- State is kept in watcher-state.json so restarts do not re-trigger on the
  same balance, and after a send it waits for the next deposit.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.environ.get("SOURCE_ADDRESS", "2iPrATJ5PoWnMacppzuwnGKsYxhrnEJJhHfyDEctpWDV")
RECEIVER = os.environ.get("RECIPIENT_ADDRESS", "7BF6xCbLUtdBtYsf8jrrwm9BjLNjnWRnEeeZ54ryG8TB")
RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "5"))
GAS_FEE_LAMPORTS = int(os.environ.get("GAS_FEE_LAMPORTS", "39812"))
STATE_PATH = os.path.join(BASE, "watcher-state.json")
RACE_MODE = os.environ.get("RACE_MODE", "0") == "1"


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def get_balance(address: str) -> int:
    req = urllib.request.Request(
        RPC_URL,
        data=json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "getBalance",
             "params": [address, {"commitment": "confirmed"}]}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.load(resp)["result"]["value"]


def load_state() -> dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def run_script(send: bool) -> subprocess.CompletedProcess:
    cmd = [os.path.join(BASE, "run.sh")] + (["--send"] if send else [])
    env = dict(os.environ, SOLANA_RPC_URL=RPC_URL, RECIPIENT_ADDRESS=RECEIVER)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=env)


def simulated_receiver_gain(output: str):
    before = re.search(r"^Recipient \S+: (\d+) lamports", output, re.M)
    after = re.search(r"^Recipient after simulation: (\d+) lamports", output, re.M)
    if not before or not after:
        return None
    return int(after.group(1)) - int(before.group(1))


def attempt(source_balance: int) -> bool:
    """Simulate, and send only if the receiver would gain. Returns True if sent."""
    if RACE_MODE:
        # Race mode: skip the watcher's pre-simulation to save time. The Rust
        # binary still simulates once internally before submitting.
        log(f"Deposit detected, source at {source_balance} lamports. RACE MODE: sending immediately...")
        sent = run_script(send=True)
        log(sent.stdout.strip())
        if sent.stderr.strip():
            log(sent.stderr.strip())
        return sent.returncode == 0
    log(f"Deposit detected, source at {source_balance} lamports. Simulating...")
    sim = run_script(send=False)
    log(sim.stdout.strip())
    if sim.stderr.strip():
        log(sim.stderr.strip())
    gain = simulated_receiver_gain(sim.stdout)
    if sim.returncode != 0 or gain is None:
        log("Simulation failed or unparsable; not sending.")
        return False
    if gain <= 0:
        log("Simulation shows receiver gains 0 lamports; not sending (would only burn the fee).")
        return False
    log(f"Simulation shows receiver gaining {gain} lamports. Sending...")
    sent = run_script(send=True)
    log(sent.stdout.strip())
    if sent.stderr.strip():
        log(sent.stderr.strip())
    if sent.returncode != 0:
        log("Send failed; will retry on next deposit / balance change.")
        return False
    log("Send confirmed by script output above.")
    return True


def main() -> int:
    once = "--once" in sys.argv
    state = load_state()
    reference = state.get("last_balance")       # balance deposits are measured from
    last_seen = state.get("last_seen_balance", reference)
    last_attempt_balance = state.get("last_attempt_balance")

    def persist():
        save_state({"last_balance": reference,
                    "last_seen_balance": last_seen,
                    "last_attempt_balance": last_attempt_balance})

    log(f"Watching source {SOURCE} -> receiver {RECEIVER} via {RPC_URL}")
    log(f"Trigger: source gains more than the gas fee ({GAS_FEE_LAMPORTS} lamports); "
        f"poll every {POLL_SECONDS}s")
    while True:
        try:
            balance = get_balance(SOURCE)
        except Exception as e:
            log(f"RPC error: {e}")
            if once:
                return 1
            time.sleep(max(POLL_SECONDS, 15))
            continue

        if reference is None:
            reference = last_seen = balance
            log(f"Baseline source balance: {balance} lamports")
            persist()
        elif balance != last_seen:
            gain = balance - reference
            log(f"Source balance changed: {last_seen} -> {balance} lamports "
                f"(gain vs reference {reference}: {gain})")
            last_seen = balance
            if balance < reference:
                reference = balance  # balance dropped; measure deposits from here
            elif gain > GAS_FEE_LAMPORTS and balance != last_attempt_balance:
                last_attempt_balance = balance
                persist()
                try:
                    sent = attempt(balance)
                except Exception as e:
                    log(f"Attempt error: {e}")
                    sent = False
                if sent:
                    time.sleep(2)
                    reference = last_seen = get_balance(SOURCE)
                    last_attempt_balance = None
                    log(f"Post-send source balance: {reference} lamports")
                else:
                    # Do not retry this same balance; next deposit above the
                    # gas fee (measured from here) triggers again.
                    reference = balance
            elif gain > 0:
                log(f"Gain of {gain} lamports is not above the gas fee "
                    f"({GAS_FEE_LAMPORTS}); waiting for more (small deposits accumulate).")
            persist()

        if once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
