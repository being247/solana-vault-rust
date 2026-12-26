#!/usr/bin/env python3
"""Import a base58 Solana private key (Phantom/Solflare export) as a
Solana CLI keypair JSON file, verifying it matches an expected public key.

The private key is read with a hidden prompt and never printed.
Usage:
  python3 import_base58_key.py <expected_public_key> <output_file>
"""
import getpass
import json
import os
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode(text: str) -> bytes:
    text = text.strip()
    if not text:
        raise ValueError("empty input")
    n = 0
    for ch in text:
        idx = ALPHABET.find(ch)
        if idx < 0:
            raise ValueError(f"invalid base58 character: {ch!r}")
        n = n * 58 + idx
    leading = len(text) - len(text.lstrip("1"))
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * leading + body


def b58encode(data: bytes) -> str:
    leading = len(data) - len(data.lstrip(b"\x00"))
    n = int.from_bytes(data, "big")
    chars = ""
    while n:
        n, rem = divmod(n, 58)
        chars = ALPHABET[rem] + chars
    return "1" * leading + chars


def keypair_bytes(secret: bytes) -> bytes:
    """Return the 64-byte Solana keypair (seed || public key)."""
    if len(secret) == 64:
        seed, embedded_pub = secret[:32], secret[32:]
    elif len(secret) == 32:
        seed, embedded_pub = secret, None
    else:
        raise ValueError(
            f"decoded key is {len(secret)} bytes; expected 64 (Phantom/Solflare "
            "export) or 32 (raw seed)"
        )
    pub = Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    if embedded_pub is not None and embedded_pub != pub:
        raise ValueError("key's embedded public key does not match its seed")
    return seed + pub


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    expected_pub, out_path = sys.argv[1], sys.argv[2]

    secret_b58 = getpass.getpass(
        f"Paste the base58 private key for {expected_pub} (input hidden): "
    )
    try:
        kp = keypair_bytes(b58decode(secret_b58))
    except ValueError as e:
        print(f"Error: {e}")
        return 1
    finally:
        del secret_b58

    actual_pub = b58encode(kp[32:])
    if actual_pub != expected_pub:
        print(f"Error: that key is for {actual_pub}, not {expected_pub}. Nothing written.")
        return 1

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(list(kp), f)
    os.chmod(out_path, 0o600)
    print(f"Saved keypair for {actual_pub} to {out_path} (permissions 600).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
