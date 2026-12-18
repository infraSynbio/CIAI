"""Real TLS handshakes via memory BIO: no listener, no OS certificate changes."""
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from ciai_controller_sdk import tls


def issue(name, issuer=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject)
            .issuer_name(issuer[1].subject if issuer else subject)
            .serial_number(x509.random_serial_number()).public_key(key.public_key())
            .not_valid_before(now - timedelta(minutes=10)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=not issuer, path_length=None), critical=True)
            .sign(issuer[0] if issuer else key, hashes.SHA256()))
    return key, cert


def handshake(server, client):
    a, b = ssl.MemoryBIO(), ssl.MemoryBIO()
    left = server.wrap_bio(a, b, server_side=True)
    right = client.wrap_bio(b, a, server_hostname="localhost")
    for _ in range(20):
        ready = True
        for peer in (left, right):
            try:
                peer.do_handshake()
            except ssl.SSLWantReadError:
                ready = False
        if ready:
            return left
    raise AssertionError("handshake stalled")


class TlsTest(unittest.TestCase):
    def setUp(self):
        self.tls = tls
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        ca = issue("CA")
        self.ca = ca[1]
        server = issue("localhost", ca)
        client, self.leaf = issue("client", ca)
        encrypt = serialization.BestAvailableEncryption(b"test")
        (root / "server.p12").write_bytes(pkcs12.serialize_key_and_certificates(
            b"sdk", *server, None, encrypt))
        (root / "ca.p12").write_bytes(pkcs12.serialize_key_and_certificates(
            None, None, None, [self.ca], encrypt))
        self.auth = {"enabled": True, "mode": "need"}
        self.server = dict(useHttps=True, clientAuth=self.auth,
                           certificate=dict(path=str(root / "server.p12"), password="test", alias="sdk"),
                           trustStore=dict(path=str(root / "ca.p12"), password="test"))
        pem = serialization.Encoding.PEM
        self.client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.client.load_verify_locations(cadata=self.ca.public_bytes(pem).decode())
        self.cert = root / "client.pem"
        self.cert.write_bytes(self.leaf.public_bytes(pem) + client.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, encrypt))

    def test_required_optional_and_disabled(self):
        context = self.tls.build_ssl_context(self.server)
        with self.assertRaises(ssl.SSLError):
            handshake(context, self.client)
        self.auth["mode"] = "want"
        peer = handshake(self.tls.build_ssl_context(self.server), self.client)
        self.tls.verify_peer(self.server, peer)
        self.auth["enabled"] = False
        self.assertEqual(ssl.CERT_NONE, self.tls.build_ssl_context(self.server).verify_mode)

    def test_pins_restrict_trusted_clients(self):
        self.client.load_cert_chain(self.cert, password="test")
        self.auth["trustedIssuers"] = [self.ca.fingerprint(hashes.SHA1()).hex()]
        self.auth["trustedThumbprints"] = [self.leaf.fingerprint(hashes.SHA256()).hex(":")]
        peer = handshake(self.tls.build_ssl_context(self.server), self.client)
        self.assertEqual("TLSv1.2", peer.version())
        self.tls.verify_peer(self.server, peer)
        for key in ("trustedThumbprints", "trustedIssuers"):
            saved = self.auth[key]
            self.auth[key] = ["00" * 32]
            with self.assertRaises(ssl.SSLCertVerificationError):
                self.tls.verify_peer(self.server, peer)
            self.auth[key] = saved

    def test_bad_policy_does_not_downgrade(self):
        for ssl_config in ({"protocol": "SSLv3"}, {"enabledProtocols": ["TLSv1.2", "bad"]},
                           {"ciphers": ["ECDHE-ECDSA-AES128-GCM-SHA256", "INVALID"]}):
            with self.assertRaisesRegex(ValueError, "server.ssl"):
                self.tls.build_ssl_context(dict(self.server, ssl=ssl_config))
        self.server["certificate"]["password"] = "secret!"
        with self.assertRaisesRegex(ValueError, "server.certificate") as exc:
            self.tls.build_ssl_context(self.server)
        self.assertNotIn("secret!", str(exc.exception))
