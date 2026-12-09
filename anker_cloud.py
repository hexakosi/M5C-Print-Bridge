"""
AnkerMake-Cloud: Login und Geraeteliste (fuer das Einstellungsfenster der Bridge).

Ablauf wie die Login-Seite des Studios (community.ankermake.com/passport-ct):
  1. Server-Domain zur E-Mail abfragen (make-extend.ankermake.com/domain/<email>)
  2. POST /v2/passport/login, Passwort per ECDH (P-256) + AES-256-CBC verschluesselt
  3. POST /v1/app/query_fdm_list -> Seriennummer, Name, MQTT-Schluessel, P2P-DUID, IP

Das Passwort wird nur fuer den Login verwendet und nirgends gespeichert.
"""
import base64
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid

from Crypto.Cipher import AES
from Crypto.Protocol.DH import key_agreement
from Crypto.PublicKey import ECC
from Crypto.Util.Padding import pad

# Oeffentlicher Server-Schluessel aus der Login-Seite (P-256, unkomprimiert)
SERVER_PUBLIC_KEY = ("04c5c00c4f8d1197cc7c3167c52bf7acb054d722f0ef08dcd7e0883236e0d72a"
                     "3868d9750cb47fa4619248f3d83f0f662671dadc6e2d31c2f41db0161651c7c076")
DOMAIN_LOOKUP = "https://make-extend.ankermake.com/domain/"
REGION_DOMAINS = {"eu": "make-app-eu.ankermake.com", "us": "make-app.ankermake.com"}
TIMEOUT = 20


class CloudError(Exception):
    """Fehler der Anker-API mit lesbarer Meldung."""

    def __init__(self, message, code=None, data=None):
        super().__init__(message)
        self.code = code
        self.data = data or {}


class CaptchaRequired(CloudError):
    """Server verlangt ein Captcha; data enthaelt captcha_id und das Bild."""


def encrypt_password(password, server_pub_hex=SERVER_PUBLIC_KEY):
    """Passwort wie die Login-Seite verschluesseln.

    Rueckgabe: (Base64-Passwort, eigener oeffentlicher Schluessel als Hex).
    AES-Schluessel = ECDH-Geheimnis (32 Bytes), IV = erste 16 Bytes davon.
    """
    priv = ECC.generate(curve="P-256")
    server = ECC.import_key(bytes.fromhex(server_pub_hex), curve_name="P-256")
    shared = key_agreement(static_priv=priv, static_pub=server, kdf=lambda z: z)
    cipher = AES.new(shared, AES.MODE_CBC, iv=shared[:16])
    encrypted = cipher.encrypt(pad(password.encode("utf-8"), 16))
    public_hex = priv.public_key().export_key(format="raw").hex()
    return base64.b64encode(encrypted).decode("ascii"), public_hex


class AnkerCloud:
    """Minimaler Client fuer Login und Geraeteliste."""

    def __init__(self, region="eu"):
        self.domain = REGION_DOMAINS.get(region, REGION_DOMAINS["eu"])
        self.openudid = str(uuid.uuid4())
        self.auth_token = None
        self.user_id = None
        self.email = None

    @property
    def region(self):
        return "eu" if "-eu" in self.domain else "us"

    def _headers(self):
        headers = {
            "Content-Type": "application/json",
            "App_name": "anker_make",
            "Model_type": "PC",
            "App_version": "14",
            "Country": "DE",
            "Language": "de",
            "Openudid": self.openudid,
            "Os_type": "Windows",
            "Os_version": "10",
        }
        if self.auth_token:
            headers["X-Auth-Token"] = self.auth_token
        if self.user_id:
            headers["Gtoken"] = hashlib.md5(self.user_id.encode()).hexdigest()
        return headers

    def _request(self, url, body=None, method="POST"):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise CloudError(f"Server antwortet mit HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise CloudError(f"Keine Verbindung zum Anker-Server: {e.reason}") from e
        except ValueError as e:
            raise CloudError("Unerwartete Antwort vom Anker-Server") from e
        return payload

    def _api(self, path, body=None):
        payload = self._request(f"https://{self.domain}{path}", body if body is not None else {})
        code = payload.get("code")
        if code != 0:
            data = payload.get("data") or {}
            msg = payload.get("msg") or f"Fehlercode {code}"
            if isinstance(data, dict) and data.get("captcha_id"):
                raise CaptchaRequired(msg, code, data)
            raise CloudError(msg, code, data)
        return payload.get("data")

    def lookup_domain(self, email):
        """Server-Domain zum Konto abfragen; bei Fehler bleibt die Regions-Domain."""
        try:
            payload = self._request(DOMAIN_LOOKUP + urllib.parse.quote(email), method="GET")
        except CloudError:
            return self.domain
        data = payload.get("data") if isinstance(payload, dict) else None
        domain = data.get("domain") if isinstance(data, dict) else data
        if isinstance(domain, str) and domain:
            self.domain = domain.replace("https://", "").replace("http://", "").strip("/")
        return self.domain

    def login(self, email, password, captcha_id="", captcha_answer=""):
        """Anmelden; setzt auth_token und user_id."""
        email = email.strip().lower()
        self.lookup_domain(email)
        enc_password, public_hex = encrypt_password(password)
        body = {
            "email": email,
            "password": enc_password,
            "ab": "",
            "login_id": "",
            "verify_code": "",
            "captcha_id": captcha_id,
            "answer": captcha_answer,
            "client_secret_info": {"public_key": public_hex},
        }
        data = self._api("/v2/passport/login", body)
        self.auth_token = data.get("auth_token")
        self.user_id = data.get("user_id")
        self.email = data.get("email") or email
        if data.get("domain"):
            self.domain = data["domain"].replace("https://", "").strip("/")
        if not self.auth_token or not self.user_id:
            raise CloudError("Login-Antwort ohne Token")
        return data

    def printers(self):
        """Geraeteliste: je Drucker sn, name, secret_key, p2p_did, ip."""
        data = self._api("/v1/app/query_fdm_list") or []
        result = []
        for p in data:
            result.append({
                "printer_sn": p.get("station_sn", ""),
                "printer_name": p.get("station_name", ""),
                "secret_key": p.get("secret_key", ""),
                "p2p_duid": p.get("p2p_did", ""),
                "printer_ip": p.get("ip_addr", ""),
                "model": p.get("station_model", ""),
            })
        return result
