# Replicating the VAULT programme action in Rust

This replicates the instruction from Solscan transaction
`2MWo9Gwj686X9Pc5q84kLPSfyEZSXkFL1KpMiw5GfpD2cc8wHHrSzM3bXpYYgarNU1WxAswtdZ2fgDDSvB3yiXMd`.

What happened in that transaction: a custom programme
(`VAULTkV5rgY9WqZtvaMHvctrKMwQw8bCfSJF4nga2D4`) was called with one byte of
data (`0x01`) and three writable accounts. The visible effect was
0.0015 SOL (1,500,000 lamports) moving from
`2iPrATJ5PoWnMacppzuwnGKsYxhrnEJJhHfyDEctpWDV` to
`DABpor3GapYfX3cpxU9HtPrFirFGUjrxFFVCqp2bZram`.

**Important caveat:** the amount is not encoded in the instruction data.
The programme or its account state decides how much moves, so replaying
the instruction does not guarantee another 0.0015 SOL. After the original
transaction the source account held only 332,175 lamports, so the same
amount could not move from it again unless it has been topped up since.
The script checks this before simulating.

## Run it (simulate only, no keys needed)

```bash
cargo run -- --simulate-unsigned
```

This builds the same instruction with the original public keys, asks the
RPC to simulate it with signature verification off, and prints the
post-simulation source and recipient balances. Nothing is signed or sent.

For a signed simulation:

```bash
AUTHORITY_KEYPAIR=/path/to/authority.json cargo run --
```

`AUTHORITY_KEYPAIR` must be the keypair for
`F6hryaUENxTidBb35KtqBpRRK8EUj4AhmZx6j1pe2pnz`, the signer passed to the
programme. Never commit or share that file.

## Send it

```bash
AUTHORITY_KEYPAIR=/path/to/authority.json cargo run -- --send
```

The original transaction used a separate sponsored fee payer
(`4k8VC8WvXzhguPt7r18xnKJGh9trJTRYHL7W4Y2pf6ZM`) because the authority
account held 0 SOL. If your authority still holds 0 SOL, supply a funded
fee payer:

```bash
AUTHORITY_KEYPAIR=/path/to/authority.json \
FEE_PAYER_KEYPAIR=/path/to/fee-payer.json \
cargo run -- --send
```

Optional: set `SOLANA_RPC_URL` to use your own RPC endpoint instead of
`https://api.mainnet-beta.solana.com`.

The script always simulates first and only submits with `--send`.

## Configured receiver

The receiver in `src/main.rs` has been changed, at the user's request, to
`7BF6xCbLUtdBtYsf8jrrwm9BjLNjnWRnEeeZ54ryG8TB`. The original transaction's
recipient was `DABpor3GapYfX3cpxU9HtPrFirFGUjrxFFVCqp2bZram`. The programme
may expect a specific recipient account, so verify with
`cargo run -- --simulate-unsigned` before any signed send.

## Configured gas wallet

The gas / fee-payer wallet in `src/main.rs` is configured to
`H5d7PL6quDfgq9dcfmtkpGu1XMwTo9izTbESv6B93chG`. Override it for a run with
`GAS_WALLET_ADDRESS=<public address>`. For a real send, the signing keypair
for the gas wallet is supplied separately via
`FEE_PAYER_KEYPAIR=/path/to/gas-wallet.json`; never commit or share that file.

## Low-fee configuration

The priority fee now defaults to 0, so the transaction costs only the base
fee: 5,000 lamports per signature (10,000 lamports with a separate gas
wallet, 5,000 if the authority pays its own fee). A fee budget of 40,000
lamports in the gas wallet therefore covers several attempts. Override with
`COMPUTE_UNIT_PRICE_MICRO_LAMPORTS` if a priority fee is ever needed, and
`EXPECTED_LAMPORTS` to change the source-balance warning threshold; a low
source balance now only warns, and the simulation shows what would move.

Update: at the user's request the priority fee is set to use a 40,000-lamport
total fee budget (13,700,000 micro-lamports/CU over a 2,176 CU limit =
29,812 lamports priority + 10,000 base = 39,812 estimated total).

## Deposit watcher

`watcher.py` polls the source balance every 5 seconds. On a deposit that
brings the source to at least 1,500,000 lamports (`MIN_SOURCE_LAMPORTS`), it
runs a signed simulation and only sends if the simulation shows the receiver
gaining lamports. It runs on the VPS as the systemd service
`solana-vault-watcher` (`systemctl status|stop solana-vault-watcher`,
`journalctl -u solana-vault-watcher -f`).

## Race watcher (current)

`race_watcher.py` races competing claimants for the same VAULT programme
instruction when the source account gains lamports:

- Detection: Helius WebSocket logs-mentions (blind-fire, 1s cooldown) plus
  public account/logs WebSockets and 200ms polling fallback.
- Submission: pre-signed transaction broadcast via 2 public RPCs, Helius
  Sender (SWQOS-only, tip inside the claim tx) and Jito bundles to
  Frankfurt/Amsterdam/London/Dublin (tip paid only if the bundle lands).
- Re-arms with a fresh signature immediately after every broadcast.
- Simulation gate: gains above the fee broadcast immediately; tiny gains
  are simulated first and never chase less than the fee.
- Keys and the Helius API key live only on the host (`wallets/`,
  `helius.env`, both gitignored), imported with hidden input via
  `import_base58_key.py` / `import_helius_key.py`. Never commit them.

`race-pool/update_pool.py` (read-only) tallies who won each race, amount,
fee and slots after deposit into `POOL.md`/`pool.json`.
