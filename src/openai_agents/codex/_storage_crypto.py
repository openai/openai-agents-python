"""Authenticated payloads for opt-in SQLite encryption; requires the encrypt extra."""

import base64
import hashlib
import hmac
import json

from cryptography.fernet import Fernet, InvalidToken


class StorageCipher:
    def __init__(self, key: str | bytes) -> None:
        self._fernet = Fernet(key)
        self._digest_key = base64.urlsafe_b64decode(key)

    def seal(self, value: str, context: str) -> str:
        return self._fernet.encrypt(json.dumps([context, value]).encode()).decode()

    def open(self, value: str, context: str) -> str:
        try:
            stored_context, plaintext = json.loads(self._fernet.decrypt(value.encode()))
        except InvalidToken:
            raise ValueError("Encrypted storage authentication failed") from None
        if stored_context != context:
            raise ValueError("Encrypted storage payload belongs to a different record")
        return str(plaintext)

    def digest(self, value: bytes) -> str:
        return hmac.new(
            self._digest_key, b"agents.sqlite.fingerprint.v1\0" + value, hashlib.sha256
        ).hexdigest()
