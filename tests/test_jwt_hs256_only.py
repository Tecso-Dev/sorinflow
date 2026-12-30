"""
The app's tokens are HS256 with the server's secret, and nothing else.

CI's pip-audit ignores python-jose's CVE-2026-85394 on exactly that ground:
HMAC accepts a DER-encoded public key as its secret, so whoever holds a
service's public key can forge HS256 tokens when the verifier does not pin the
algorithm. That needs a verifier that uses a public key. These tests fail the
day one appears, which is the day the exception in .github/workflows/ci.yml
stops being true.
"""
import ast
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SECRET_KEY", "0123456789abcdef0123456789abcdef")
os.environ.setdefault("LOGS_PATH", "/tmp")
os.environ.setdefault("IMAGES_PATH", "/tmp")

from cryptography.hazmat.primitives import serialization          # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa          # noqa: E402
from jose import JWTError, jwt                                     # noqa: E402

from app.auth import jwt as app_jwt                                # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _public_key_der() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


class TestTheVerifier:

    def test_its_own_token_passes(self):
        token = app_jwt.create_access_token({"sub": "someone"})
        assert app_jwt.decode_token(token)["sub"] == "someone"

    def test_a_token_hmac_signed_with_a_public_key_is_refused(self):
        """The CVE's forgery: HS256 with a DER public key as the HMAC secret.
        It only works against a verifier that holds that public key; ours
        holds the SECRET_KEY, so the signature does not match."""
        forged = jwt.encode({"sub": "root", "typ": app_jwt.TOKEN_ACCESS},
                            _public_key_der(), algorithm="HS256")
        with pytest.raises(JWTError):
            app_jwt.decode_token(forged)

    def test_other_algorithms_are_refused(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        rs256 = jwt.encode({"sub": "root"}, pem, algorithm="RS256")
        with pytest.raises(JWTError):
            app_jwt.decode_token(rs256)
        assert app_jwt.ALGORITHM == "HS256"


def _jose_decode_calls():
    """Every `<jwt or jose alias>.decode(...)` call under app/."""
    for path in (ROOT / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        aliases = {"jwt"}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("jose"):
                aliases |= {a.asname or a.name for a in node.names if a.name == "jwt"}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "decode" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in aliases):
                yield path.relative_to(ROOT), node


class TestNothingVerifiesWithAPublicKey:

    def test_every_jose_decode_pins_hs256_and_the_secret_key(self):
        calls = list(_jose_decode_calls())
        assert calls, "found no jwt.decode at all; the scan is broken"
        for path, call in calls:
            where = f"{path}:{call.lineno}"
            kw = {k.arg: k.value for k in call.keywords}
            assert "algorithms" in kw, f"{where} does not pin the algorithm"
            algs = kw["algorithms"]
            assert isinstance(algs, ast.List) and len(algs.elts) == 1, f"{where} allows more than one algorithm"
            only = algs.elts[0]
            assert ((isinstance(only, ast.Name) and only.id == "ALGORITHM")
                    or (isinstance(only, ast.Constant) and only.value == "HS256")), \
                f"{where} verifies with something other than HS256"
            key = call.args[1] if len(call.args) > 1 else kw.get("key")
            assert key is not None and ast.unparse(key) == "settings.secret_key", \
                f"{where} verifies with a key other than the SECRET_KEY"
