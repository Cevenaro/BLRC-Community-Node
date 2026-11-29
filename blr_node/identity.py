"""Ed25519 identity for a node. The private key stays in data/ and is never sent."""
from __future__ import annotations

import hashlib
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

LABEL = b"blr-node-v5"
MAIN_URL = "ws://127.0.0.1:9010/node"


def code_for(public_hex: str) -> str:
    """Eight hex characters. Only the holder of this key can be approved for this code."""
    raw = bytes.fromhex(public_hex)
    return hashlib.sha256(raw).hexdigest()[:8].upper()


def _private_path(data_dir: Path) -> Path:
    return data_dir / "node.key"


def _public_path(data_dir: Path) -> Path:
    return data_dir / "node.pub"


def ensure(data_dir: Path) -> tuple[str, Ed25519PrivateKey]:
    """Returns (public key hex, private key), creating the pair on first use."""
    data_dir.mkdir(parents=True, exist_ok=True)
    priv_path, pub_path = _private_path(data_dir), _public_path(data_dir)
    if priv_path.exists():
        private = Ed25519PrivateKey.from_private_bytes(priv_path.read_bytes())
    else:
        private = Ed25519PrivateKey.generate()
        priv_path.write_bytes(private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))
        try:
            priv_path.chmod(0o600)
        except OSError:
            pass
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    if not pub_path.exists() or pub_path.read_text(encoding="utf-8").strip() != public:
        pub_path.write_text(public + "\n", encoding="utf-8")
    return public, private


def sign(private: Ed25519PrivateKey, nonce: str) -> str:
    return private.sign(LABEL + b"\n" + nonce.encode("utf-8")).hex()


def verify(public_hex: str, nonce: str, signature_hex: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_hex))
        key.verify(bytes.fromhex(signature_hex), LABEL + b"\n" + nonce.encode("utf-8"))
        return True
    except (InvalidSignature, ValueError):
        return False
