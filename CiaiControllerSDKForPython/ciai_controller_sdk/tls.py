"""PKCS#12 HTTPS and client identity checks, scoped to the local listener."""
from __future__ import annotations

from pathlib import Path
import re
import secrets
import ssl
from tempfile import TemporaryDirectory

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12


def _store(settings, name):
    if not settings.get("path"):
        raise ValueError(f"server.{name}.path: required for HTTPS")
    if str(settings.get("type", "PKCS12")).lower() not in ("pkcs12", "pfx", "p12"):
        raise ValueError(f"server.{name}.type: expected PKCS12")
    try:
        password = settings.get("password", "")
        store = pkcs12.load_pkcs12(Path(settings["path"]).read_bytes(), password.encode() or None)
    except (AttributeError, TypeError, ValueError, OSError, UnsupportedAlgorithm):
        raise ValueError(f"server.{name}: cannot open PKCS12 file, check path and password") from None
    if name == "certificate":
        if not store.key or not store.cert:
            raise ValueError("server.certificate: certificate and private key required")
        alias = settings.get("alias")
        if alias and store.cert.friendly_name != str(alias).encode():
            raise ValueError("server.certificate.alias: no matching key")
    return store


def _tls_policy(context, policy):
    versions = {"TLSv1.2": ssl.TLSVersion.TLSv1_2}
    if ssl.HAS_TLSv1_3:
        versions["TLSv1.3"] = ssl.TLSVersion.TLSv1_3
    protocol = policy.get("protocol", "TLSv1.2")
    enabled = policy.get("enabledProtocols", [protocol])
    if not isinstance(protocol, str) or protocol not in versions:
        raise ValueError("server.ssl.protocol: unsupported TLS version")
    if not isinstance(enabled, list) or not enabled or any(
            not isinstance(v, str) or v not in versions for v in enabled):
        raise ValueError("server.ssl.enabledProtocols: unsupported TLS version")
    context.minimum_version = min(versions[v] for v in enabled)
    context.maximum_version = max(versions[v] for v in enabled)

    ciphers = policy.get("ciphers", [])
    if not isinstance(ciphers, list):
        raise ValueError("server.ssl.ciphers: expected list")
    if ciphers:
        allowed = {c["name"] for c in context.get_ciphers() if c["protocol"] == "TLSv1.2"}
        if "TLSv1.3" in enabled or any(not isinstance(c, str) or c not in allowed for c in ciphers):
            raise ValueError("server.ssl.ciphers: only runtime-enabled TLS 1.2 OpenSSL names are supported")
        context.set_ciphers(":".join(ciphers))


def _mode(server):
    auth = server.get("clientAuth")
    if auth is None or not auth.get("enabled", True):
        return "none"
    mode = str(auth.get("mode", "need")).lower()
    if mode not in ("none", "want", "need"):
        raise ValueError("server.clientAuth.mode: unsupported")
    return mode


def _pins(auth, key):
    values = auth.get(key, [])
    if not isinstance(values, list):
        raise ValueError(f"server.clientAuth.{key}: expected list")
    result = set()
    for value in values:
        pin = re.sub(r"[:\s-]", "", value).lower() if isinstance(value, str) else ""
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", pin):
            raise ValueError(f"server.clientAuth.{key}: expected SHA-1 or SHA-256 fingerprint")
        result.add(pin)
    return result


def build_ssl_context(server: dict) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    _tls_policy(context, server.get("ssl", {}))
    cert = _store(server.get("certificate", {}), "certificate")
    pem = serialization.Encoding.PEM
    # ssl.load_cert_chain only accepts filenames. Never persist an unencrypted key.
    password = secrets.token_hex(32).encode()
    try:
        with TemporaryDirectory() as folder:
            path = Path(folder, "chain.pem")
            path.write_bytes(b"".join(item.certificate.public_bytes(pem)
                                      for item in [cert.cert, *cert.additional_certs])
                             + cert.key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                                      serialization.BestAvailableEncryption(password)))
            context.load_cert_chain(path, password=password)
    except (OSError, ValueError, UnsupportedAlgorithm):
        raise ValueError("server.certificate: cannot load TLS key or certificate chain") from None

    mode = _mode(server)
    if mode != "none":
        auth = server["clientAuth"]
        _pins(auth, "trustedThumbprints")
        _pins(auth, "trustedIssuers")
        trust = _store(server["trustStore"], "trustStore") if "trustStore" in server else cert
        anchors = [item.certificate for item in [trust.cert, *trust.additional_certs] if item]
        if not anchors:
            raise ValueError("server.trustStore: no trusted certificates")
        try:
            context.load_verify_locations(cadata=b"".join(c.public_bytes(pem) for c in anchors).decode())
        except ssl.SSLError:
            raise ValueError("server.trustStore: cannot load trusted certificates") from None
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        context.verify_mode = ssl.CERT_REQUIRED if mode == "need" else ssl.CERT_OPTIONAL
        # Python <3.13 cannot return a verified chain. Retain the trusted issuers
        # to verify a directly issued leaf without reading files on each request.
        context._ciai_anchors = anchors
    return context


def _matches(cert, pins):
    return any(cert.fingerprint(digest).hex() in pins for digest in (hashes.SHA256(), hashes.SHA1()))


def _issuer_matches(peer, leaf, pins):
    if hasattr(peer, "get_verified_chain"):
        return any(_matches(x509.load_der_x509_certificate(der), pins)
                   for der in peer.get_verified_chain()[1:])
    for issuer in peer.context._ciai_anchors:
        if issuer != leaf and _matches(issuer, pins):
            try:
                leaf.verify_directly_issued_by(issuer)
                return True
            except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm):
                continue
    return False


def verify_peer(server: dict, ssl_object) -> None:
    """Apply optional pin restrictions after the TLS layer verifies trust."""
    mode = _mode(server)
    if mode == "none":
        return
    if ssl_object is None:
        raise ssl.SSLCertVerificationError("Missing secure transport")
    der = ssl_object.getpeercert(binary_form=True)
    if not der:
        if mode == "need":
            raise ssl.SSLCertVerificationError("Client certificate required")
        return
    auth = server["clientAuth"]
    leaf = x509.load_der_x509_certificate(der)
    clients = _pins(auth, "trustedThumbprints")
    issuers = _pins(auth, "trustedIssuers")
    if clients and not _matches(leaf, clients):
        raise ssl.SSLCertVerificationError("Client certificate fingerprint mismatch")
    if issuers and not _issuer_matches(ssl_object, leaf, issuers):
        raise ssl.SSLCertVerificationError("Client issuer fingerprint mismatch")
