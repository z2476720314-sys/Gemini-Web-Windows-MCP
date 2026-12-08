"""Exercise Gemini connector OAuth through its FastMCP HTTP routes."""

import base64
import hashlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit

from fastmcp import FastMCP
from starlette.testclient import TestClient

from connector_oauth import (
    BODY_LIMIT,
    REGISTRATIONS_PER_MINUTE,
    GeminiOAuthProvider,
    OAuthState,
)

BASE = "https://bridge.example"
RESOURCE = BASE + "/mcp"
CALLBACK = "https://oauth-redirect.googleusercontent.com/r/gemini-bridge"
CALLBACKS = [
    f"https://oauth-redirect{environment}.googleusercontent.com/{family}/gemini-bridge"
    for environment in ("", "-test", "-sandbox")
    for family in ("r", "a")
]
VERIFIER = "A" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "simulated Gemini", "version": "1"},
    },
}


class ConnectorOAuthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="oauth-test-", dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.sqlite3"
        self.state = OAuthState(self.path)
        self.http = self.open_server()

    def open_server(self, base_url=BASE):
        server = FastMCP("Test MCP", auth=GeminiOAuthProvider(base_url, OAuthState(self.path)))
        app = server.http_app(path="/mcp", stateless_http=True, json_response=True)
        client = TestClient(app, base_url=base_url, follow_redirects=False)
        self.enterContext(client)
        return client

    def register(self, redirects=None, **kwargs):
        return self.http.post("/register", json={
            "redirect_uris": redirects if redirects is not None else CALLBACKS,
            "token_endpoint_auth_method": "client_secret_post",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            **kwargs,
        })

    def authorization(self, client, **kwargs):
        return self.http.get("/authorize", params={
            "client_id": client["client_id"],
            "redirect_uri": CALLBACK,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            "state": "gemini+#state",
            **kwargs,
        })

    def issue_code(self, client, **kwargs):
        pending = self.authorization(client, **kwargs)
        self.assertEqual(pending.status_code, 302, pending.text)
        pair_url = pending.headers["location"]
        self.assertEqual(urlsplit(pair_url).path, "/oauth/pair")
        page = self.http.get(pair_url)
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="pairing_code"', page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(page.headers["referrer-policy"], "same-origin")
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        fields = dict(parse_qsl(urlsplit(pair_url).query))
        invalid = self.http.post("/oauth/pair", data={**fields, "pairing_code": "invalid"})
        self.assertEqual(invalid.status_code, 400)
        pairing_code = self.state.new_pairing_code()
        cross_origin = self.http.post(
            "/oauth/pair", headers={"Origin": "https://unrelated.example"},
            data={**fields, "pairing_code": pairing_code},
        )
        self.assertEqual(cross_origin.status_code, 403)
        paired = self.http.post("/oauth/pair", data={**fields, "pairing_code": pairing_code})
        self.assertEqual(paired.status_code, 303, paired.text)
        self.assertEqual(paired.headers["referrer-policy"], "no-referrer")
        reused = self.http.post("/oauth/pair", data={**fields, "pairing_code": pairing_code})
        self.assertEqual(reused.status_code, 400)
        other = self.authorization(client)
        second_fields = dict(parse_qsl(urlsplit(other.headers["location"]).query))
        reused = self.http.post("/oauth/pair", data={**second_fields, "pairing_code": pairing_code})
        self.assertEqual(reused.status_code, 400)
        callback = urlsplit(paired.headers["location"])
        self.assertEqual(f"{callback.scheme}://{callback.netloc}{callback.path}", CALLBACK)
        response = parse_qs(callback.query)
        self.assertEqual(response["state"], ["gemini+#state"])
        self.assertEqual(response["iss"], [self.http.get("/.well-known/oauth-authorization-server").json()["issuer"]])
        return response["code"][0], pairing_code

    @staticmethod
    def client_fields(client):
        return {field: client[field] for field in ("client_id", "client_secret")}

    def exchange(self, client, code, **kwargs):
        return self.http.post("/token", data={
            "grant_type": "authorization_code",
            **self.client_fields(client),
            "redirect_uri": CALLBACK,
            "code": code,
            "code_verifier": VERIFIER,
            "resource": RESOURCE,
            **kwargs,
        })

    def refresh(self, client, refresh_token, **kwargs):
        return self.http.post("/token", data={
            "grant_type": "refresh_token",
            **self.client_fields(client),
            "refresh_token": refresh_token,
            "resource": RESOURCE,
            **kwargs,
        })

    def mcp(self, token=None):
        headers = {"Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = "Bearer " + token
        return self.http.post("/mcp", json=INITIALIZE, headers=headers)

    def test_discovery_and_unauthenticated_mcp_challenge(self):
        response = self.mcp()
        self.assertEqual(response.status_code, 401)
        self.assertIn(BASE + "/.well-known/oauth-protected-resource/mcp", response.headers["www-authenticate"])
        protected = self.http.get("/.well-known/oauth-protected-resource/mcp").json()
        metadata = self.http.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(protected["resource"], RESOURCE)
        self.assertEqual(protected["authorization_servers"], [metadata["issuer"]])
        self.assertEqual(metadata["registration_endpoint"], BASE + "/register")
        self.assertEqual(metadata["revocation_endpoint"], BASE + "/revoke")
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(metadata["authorization_response_iss_parameter_supported"])

    def test_rejects_wrong_callback_families_and_registration_metadata(self):
        callback = urlsplit(CALLBACK)
        invalid_userinfo = callback._replace(netloc=f"fixture-user@{callback.netloc}").geturl()
        invalid = (
            "https://evil.example/r/callback",
            "https://oauth-redirect.googleusercontent.com.evil.example/r/callback",
            "http://oauth-redirect.googleusercontent.com/r/callback",
            invalid_userinfo,
            "https://oauth-redirect.googleusercontent.com:8443/r/callback",
            "https://oauth-redirect.googleusercontent.com/other/callback",
            "https://oauth-redirect.googleusercontent.com/r/callback?next=https://evil.example",
            "https://oauth-redirect.googleusercontent.com/r/callback#fragment",
            "https://oauth-redirect.googleusercontent.com/r/*",
            "https://oauth-redirect.googleusercontent.com/r/ne%2fxt",
        )
        for redirect in invalid:
            with self.subTest(redirect=redirect):
                result = self.register([CALLBACK, redirect])
                self.assertEqual(result.status_code, 400)
                self.assertEqual(result.json()["error"], "invalid_redirect_uri")
        self.assertEqual(self.register(token_endpoint_auth_method="none").status_code, 400)
        registration = self.register()
        self.assertEqual(registration.status_code, 201)
        self.assertEqual(registration.headers["cache-control"], "no-store")
        client = registration.json()
        for overrides in (
            {"redirect_uri": CALLBACK + "-unregistered"},
            {"code_challenge_method": "plain"},
            {"code_challenge_method": ""},
            {"code_challenge": "short"},
            {"resource": BASE + "/some-other-endpoint"},
        ):
            with self.subTest(overrides=overrides):
                response = self.authorization(client, **overrides)
                self.assertNotIn("/oauth/pair", response.headers.get("location", ""))

    def test_pair_pkce_token_refresh_restart_and_remote_revocation(self):
        client = self.register().json()
        code, pairing_code = self.issue_code(client)
        self.assertEqual(self.exchange(client, code, client_secret="bad").status_code, 401)
        self.assertEqual(self.exchange(client, code, code_verifier="B" * 43).json()["error"], "invalid_grant")
        self.assertEqual(self.exchange(client, code, redirect_uri=CALLBACKS[1]).json()["error"], "invalid_request")
        self.assertEqual(self.exchange(client, code, resource=BASE + "/other").json()["error"], "invalid_target")
        exchange = self.exchange(client, code)
        self.assertEqual(exchange.status_code, 200, exchange.text)
        tokens = exchange.json()
        self.assertEqual(self.exchange(client, code).json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 200)
        for secret in (pairing_code, code, tokens["access_token"], tokens["refresh_token"]):
            self.assertNotIn(secret.encode(), self.path.read_bytes())

        self.http = self.open_server()
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 200)
        self.assertEqual(self.refresh(client, tokens["refresh_token"], resource=BASE + "/other").json()["error"], "invalid_target")
        exchange = self.refresh(client, tokens["refresh_token"])
        self.assertEqual(exchange.status_code, 200, exchange.text)
        fresh = exchange.json()
        self.assertEqual(fresh["refresh_token"], tokens["refresh_token"])
        self.assertNotEqual(fresh["access_token"], tokens["access_token"])
        revoked = self.http.post("/revoke", data={
            **self.client_fields(client),
            "token": fresh["access_token"],
        })
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 401)
        self.assertEqual(self.mcp(fresh["access_token"]).status_code, 401)
        self.assertEqual(self.refresh(client, fresh["refresh_token"]).json()["error"], "invalid_grant")

    def test_local_revocation_and_new_origin(self):
        client = self.register().json()
        code, _ = self.issue_code(client)
        tokens = self.exchange(client, code).json()
        self.http = self.open_server("https://other.example")
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 401)
        self.http = self.open_server()
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 200)
        self.state.revoke_all()
        self.assertEqual(self.mcp(tokens["access_token"]).status_code, 401)
        self.assertEqual(self.refresh(client, tokens["refresh_token"]).status_code, 401)
        self.assertEqual(self.register().status_code, 201)


    def test_registration_and_pending_requests_are_bounded(self):
        registration = self.http.post("/register", content=b" " * (BODY_LIMIT + 1))
        self.assertEqual(registration.status_code, 413)
        exchange = self.http.post("/token", content=b" " * (BODY_LIMIT + 1))
        self.assertEqual(exchange.status_code, 413)
        for _ in range(REGISTRATIONS_PER_MINUTE):
            registration = self.register()
            self.assertEqual(registration.status_code, 201)
        self.assertEqual(self.register().status_code, 400)

        client = registration.json()
        for _ in range(8):
            consent = self.authorization(client)
            self.assertEqual(urlsplit(consent.headers["location"]).path, "/oauth/pair")
        limited = self.authorization(client)
        self.assertEqual(parse_qs(urlsplit(limited.headers["location"]).query)["error"], ["temporarily_unavailable"])

    def test_authorization_code_has_one_concurrent_exchange_winner(self):
        client = self.register().json()
        code, _ = self.issue_code(client)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.exchange(client, code), range(2)))
        self.assertEqual(sum(result.status_code == 200 for result in results), 1)
        self.assertEqual([result.json()["error"] for result in results if result.status_code != 200], ["invalid_grant"])
