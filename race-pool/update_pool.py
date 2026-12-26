#!/usr/bin/env python3
"""Race pool: reconcile source-wallet history into a win/loss ledger.

Classifies every VAULT claim touching the source: who won (us / rival A /
rival B), amount, fee, slot distance from the deposit. Writes pool.json and
POOL.md next to this script. Read-only; sends nothing.
"""
import json, time, urllib.request, pathlib

SRC = "2iPrATJ5PoWnMacppzuwnGKsYxhrnEJJhHfyDEctpWDV"
US = "7BF6xCbLUtdBtYsf8jrrwm9BjLNjnWRnEeeZ54ryG8TB"
A = "DABpor3GapYfX3cpxU9HtPrFirFGUjrxFFVCqp2bZram"
B = "45vMHZv7tWzXtEYVmJLFf3WYWshFmvee5A6691pbivDw"
VAULT = "VAULTkV5rgY9WqZtvaMHvctrKMwQw8bCfSJF4nga2D4"
HERE = pathlib.Path(__file__).resolve().parent
ENDPOINTS = ["https://api.mainnet-beta.solana.com",
             "https://solana-rpc.publicnode.com"]

def rpc(method, params):
    last = None
    for ep in ENDPOINTS:
        for _ in range(3):
            try:
                req = urllib.request.Request(ep, data=json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": method,
                     "params": params}).encode(),
                    headers={"Content-Type": "application/json"})
                out = json.load(urllib.request.urlopen(req, timeout=25))
                if "result" in out:
                    return out["result"]
                last = out.get("error")
            except Exception as e:
                last = e
            time.sleep(1)
    raise RuntimeError(f"{method} failed: {last}")

def main(limit=80):
    sigs = rpc("getSignaturesForAddress", [SRC, {"limit": limit}])
    events = []  # chronological
    for s in reversed(sigs):
        tx = rpc("getTransaction", [s["signature"],
                 {"maxSupportedTransactionVersion": 1,
                  "encoding": "jsonParsed"}])
        if not tx:
            continue
        keys = [k["pubkey"] for k in tx["transaction"]["message"]["accountKeys"]]
        pre, post = tx["meta"]["preBalances"], tx["meta"]["postBalances"]
        delta = {keys[i]: post[i] - pre[i] for i in range(len(keys))}
        progs = [ix.get("programId") for ix in
                 tx["transaction"]["message"]["instructions"]]
        is_claim = VAULT in progs
        src_d = delta.get(SRC, 0)
        when = time.strftime("%Y-%m-%d %H:%M:%S EST",
                             time.gmtime((s.get("blockTime") or 0) - 5 * 3600))
        if is_claim:
            winner = ("us" if delta.get(US, 0) > 0 else
                      "A" if delta.get(A, 0) > 0 else
                      "B" if delta.get(B, 0) > 0 else "none")
            amount = max(delta.get(US, 0), delta.get(A, 0), delta.get(B, 0), 0)
            events.append({"type": "claim", "time": when, "slot": s["slot"],
                           "sig": s["signature"], "winner": winner,
                           "amount": amount, "fee": tx["meta"]["fee"],
                           "err": s["err"]})
        elif src_d > 0:
            events.append({"type": "deposit", "time": when, "slot": s["slot"],
                           "sig": s["signature"], "amount": src_d})
    # Pair claims to the most recent preceding deposit
    races, dep = [], None
    for e in events:
        if e["type"] == "deposit":
            dep = e
        elif e["winner"] != "none":
            races.append({**e, "deposit_slot": dep["slot"] if dep else None,
                          "slots_after_deposit":
                              e["slot"] - dep["slot"] if dep else None,
                          "deposit_amount": dep["amount"] if dep else None})
            dep = None
    (HERE / "pool.json").write_text(json.dumps(
        {"updated": time.strftime("%Y-%m-%d %H:%M:%S EST",
                                  time.gmtime(time.time() - 5 * 3600)),
         "events": events, "races": races}, indent=1))
    tally = {}
    for r in races:
        t = tally.setdefault(r["winner"], {"wins": 0, "lamports": 0})
        t["wins"] += 1; t["lamports"] += r["amount"]
    lines = ["# VAULT race pool", "",
             f"Updated {time.strftime('%Y-%m-%d %H:%M EST', time.gmtime(time.time()-5*3600))} "
             f"from last {limit} source signatures.", "",
             "| Who | Wins | Lamports won |", "|---|---|---|"]
    for who in ("us", "A", "B"):
        t = tally.get(who, {"wins": 0, "lamports": 0})
        lines.append(f"| {who} | {t['wins']} | {t['lamports']:,} |")
    lines += ["", "| Time (EST) | Winner | Amount | Fee | Slots after deposit |",
              "|---|---|---|---|---|"]
    for r in races:
        lines.append(f"| {r['time']} | {r['winner']} | {r['amount']:,} | "
                     f"{r['fee']:,} | {r['slots_after_deposit']} |")
    (HERE / "POOL.md").write_text("\n".join(lines) + "\n")
    print(json.dumps(tally))
    for r in races[-12:]:
        print(r["time"], r["winner"], r["amount"], "fee", r["fee"],
              "slots+", r["slots_after_deposit"])

if __name__ == "__main__":
    main()
