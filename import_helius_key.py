#!/usr/bin/env python3
"""Save a Helius API key on this machine with hidden input (600 perms)."""
import getpass, os, sys
key = getpass.getpass("Paste Helius API key (hidden): ").strip()
if len(key) < 20:
    sys.exit("Key looks too short; nothing saved.")
path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "helius.env")
with open(path, "w") as f:
    f.write(key + "\n")
os.chmod(path, 0o600)
print(f"Saved to {path} (600). Key not printed.")
