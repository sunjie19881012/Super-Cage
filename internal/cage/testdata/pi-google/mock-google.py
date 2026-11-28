#!/usr/bin/env python3
"""A local stand-in for Google's OAuth endpoints, for the fake pi sign-in.

  mock-google.py [--cert CERT --key KEY] [--events FILE]

Prints one JSON line {"http": PORT, "https": PORT|null} and serves until killed:
  GET  /o/oauth2/v2/auth  checks a loopback redirect_uri on /oauth2callback and
                          PKCE S256, then redirects there with a code and the state
  POST /token             checks the code, redirect_uri and code_verifier, and
                          returns tokens with the plan's quota scope
The HTTPS listener (with --cert) serves the same routes; a browser reaches it
through a host mapping for accounts.google.com. Nothing here talks to Google.
"""
import argparse
import base64
import hashlib
import http.server
import json
import secrets
import ssl
import sys
import threading
import urllib.parse

QUOTA_SCOPE = "https://www.googleapis.com/auth/generative-language.peruserquota"
codes = {}
lock = threading.Lock()
events_path = None


def record(event):
    if events_path:
        with lock, open(events_path, "a") as fh:
            fh.write(json.dumps(event) + "\n")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/o/oauth2/v2/auth":
            self.reply(404)
            return
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        redirect = urllib.parse.urlsplit(q.get("redirect_uri", ""))
        ok = (q.get("response_type") == "code" and q.get("code_challenge_method") == "S256" and q.get("code_challenge")
              and redirect.scheme == "http" and redirect.hostname == "127.0.0.1" and redirect.path == "/oauth2callback"
              and q.get("state") and QUOTA_SCOPE in q.get("scope", "").split())
        record({"event": "authorize", "ok": bool(ok), "host": self.headers.get("Host", ""), "tls": isinstance(self.connection, ssl.SSLSocket),
                "redirect_uri": q.get("redirect_uri", "")})
        if not ok:
            self.reply(400, b"bad authorization request")
            return
        code = "4/fake-" + secrets.token_urlsafe(12)
        with lock:
            codes[code] = {"challenge": q["code_challenge"], "redirect_uri": q["redirect_uri"]}
        target = q["redirect_uri"] + "?" + urllib.parse.urlencode({"state": q["state"], "code": code, "scope": q["scope"]})
        self.reply(302, headers=[("Location", target)])

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != "/token":
            self.reply(404)
            return
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()).items()}
        with lock:
            grant = codes.pop(form.get("code", ""), None)
        verifier = form.get("code_verifier", "")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        ok = grant is not None and grant["redirect_uri"] == form.get("redirect_uri") and grant["challenge"] == challenge
        record({"event": "token", "ok": ok})
        if not ok:
            self.reply(400, json.dumps({"error": "invalid_grant"}).encode(), [("Content-Type", "application/json")])
            return
        body = json.dumps({
            "access_token": "ya29.fake-" + secrets.token_urlsafe(16), "refresh_token": "1//fake-" + secrets.token_urlsafe(16),
            "expires_in": 3599, "scope": "openid email profile " + QUOTA_SCOPE, "token_type": "Bearer",
            "id_token": "fake.id.token",
        }).encode()
        self.reply(200, body, [("Content-Type", "application/json")])


def main():
    global events_path
    parser = argparse.ArgumentParser()
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--events")
    args = parser.parse_args()
    events_path = args.events
    plain = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=plain.serve_forever, daemon=True).start()
    tls_port = None
    if args.cert:
        secure = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.cert, args.key)
        secure.socket = context.wrap_socket(secure.socket, server_side=True)
        threading.Thread(target=secure.serve_forever, daemon=True).start()
        tls_port = secure.server_address[1]
    print(json.dumps({"http": plain.server_address[1], "https": tls_port}), flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
