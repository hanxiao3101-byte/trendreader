"""Encrypted delivery receipts for the owner's investment journal."""
import base64
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

PUBLIC_KEY = b"""-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAyPCampMzFSfCdB7go5Ox
j5pr5Xo2TjO2unh6zgkpkQgI76VNrGLTat4J3BGfmAh3hhKytStGxGUCEqEqNLfA
hrALujsG/5PLPO6/WdrgYaLsWbPKHkpxCX+EX2RPdPAN2L0EQ0klC7wfXTAIbf6r
/I34fzYxh5WHKzheDRBzUM1+Vcrut10yfE1M8+r0OMdLgS2v8F7rOhhyVva/ca1W
SpXYAaMheI32BhVf6TQCzQ4JwZO6uW/Z3YSvlrYRPxIAV7j2NWuvF+ygcUjlaWFy
GIMEeekjq9JY0l2+kUMWKlnyT3H+yFkThPMUvDgLx9Es1Mmt5zYcEJC0Z+zEwMmv
yQIDAQAB
-----END PUBLIC KEY-----
"""


def envelope(message):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    aad = None
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
    key = serialization.load_pem_public_key(PUBLIC_KEY)
    algorithm = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    def encode(value):
        return base64.b64encode(value).decode("ascii")
    return {"v": 1, "key": encode(key.encrypt(raw, algorithm)), "iv": encode(nonce),
            "content": encode(AESGCM(raw).encrypt(nonce, payload, aad))}


def record_delivery(title, body, part):
    directory = os.environ.get("GUANSHI_RECEIPTS")
    if not directory:
        return
    try:
        run = os.environ["GITHUB_RUN_ID"]
        fingerprint = json.dumps([run, title, part, body], ensure_ascii=False)
        key = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        message = {"id": key, "title": title, "body": body, "at": datetime.now(timezone.utc).isoformat()}
        encrypted = envelope(message)
        (path / (key + ".json")).write_text(json.dumps(encrypted), encoding="utf-8")
    except Exception as exc:
        # A journal issue must not retry a notification already accepted by Bark.
        print(f"::warning::观市早报归档失败 ({type(exc).__name__})")
