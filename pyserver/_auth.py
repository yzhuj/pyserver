"""Browser identities and short-lived sessions for a single public origin."""
import base64
import secrets
import time

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils


MAX_PENDING = 1024


def public_key(value):
    """Parse exactly the P-256 SPKI format exported by Web Crypto."""
    try:
        if not isinstance(value, str) or len(value) > 256:
            raise ValueError
        raw = base64.b64decode(value, validate=True)
        key = serialization.load_der_public_key(raw)
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise ValueError
        canonical = key.public_bytes(serialization.Encoding.DER,
                                     serialization.PublicFormat.SubjectPublicKeyInfo)
        if base64.b64encode(canonical).decode() != value:
            raise ValueError
        return key
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise ValueError("Paste the complete browser public key.") from exc


class BrowserAuth:
    """Each listener has its own challenges and sessions, with shared user grants."""
    def __init__(self, settings, origin, cookie):
        self.origin = origin
        self.cookie = cookie
        self.settings = settings
        self.pending = {}
        self.sessions = {}

    def purge(self):
        now = time.monotonic()
        for table in (self.pending, self.sessions):
            for ticket, (expires, key) in list(table.items()):
                if expires <= now or not self.settings.owner(key):
                    del table[ticket]

    def challenge(self, key):
        if not self.settings.owner(key):
            raise ValueError("Browser is not authorized.")
        # The gateway removes expired entries every second.
        if len(self.pending) >= MAX_PENDING:
            raise ValueError("Too many pending challenges. Try again in a minute.")
        text = f"pyserver login {self.origin} {secrets.token_urlsafe(32)}"
        self.pending[text] = (time.monotonic() + 60, key)
        return text

    def verify(self, challenge, signature):
        entry = self.pending.pop(challenge, None) if isinstance(challenge, str) else None
        if (not entry or entry[0] <= time.monotonic() or not self.settings.owner(entry[1])
                or not isinstance(signature, str) or len(signature) != 88):
            raise ValueError("Invalid or expired challenge.")
        _, key = entry
        try:
            raw = base64.b64decode(signature, validate=True)
            if len(raw) != 64:
                raise ValueError
            der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"),
                                             int.from_bytes(raw[32:], "big"))
            public_key(key).verify(der, challenge.encode(), ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError) as exc:
            raise ValueError("Invalid browser signature.") from exc
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (time.monotonic() + self.settings.lifetime, key)
        return token

    def user(self, token):
        session = self.sessions.get(token)
        if session and session[0] > time.monotonic():
            return self.settings.owner(session[1])
        return None

    def allowed(self, token, app):
        name = self.user(token)
        return name is not None and app in self.settings.apps_for(name)
