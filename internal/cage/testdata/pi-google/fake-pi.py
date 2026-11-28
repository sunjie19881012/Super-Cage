#!/usr/bin/env python3
"""A stand-in for pi with the parts Cage drives: --version, auth check and the
Google AI Ultra plan sign-in of `pi auth login google-ai-plan`.

It behaves like pi's own flow (packages/ai/src/auth/oauth/google-ai-plan.ts):
a loopback callback server on 127.0.0.1 at a free port under /oauth2callback,
PKCE S256, a state check, the browser opened with `xdg-open` from PATH (pi
does not read $BROWSER), the code exchanged at the token endpoint, and the
credential written to $PI_CODING_AGENT_DIR/auth.json (0600, folder 0700) under
the provider id. Its client id is a fake: no real Google client is used.

Environment:
  FAKE_PI_PROVIDERS         providers it knows (default google-ai-plan)
  FAKE_PI_LOG               append one JSON line per call
  FAKE_GOOGLE_AUTHORIZE_URL authorization endpoint (default Google's)
  FAKE_GOOGLE_TOKEN_URL     token endpoint (required for login)
  FAKE_PI_TIMEOUT           seconds to wait for the browser (default 60)
"""
import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

VERSION = "1.7.0"
QUOTA_SCOPE = "https://www.googleapis.com/auth/generative-language.peruserquota"


def agent_dir():
    return Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi/agent")


def log(event):
    path = os.environ.get("FAKE_PI_LOG")
    if path:
        with open(path, "a") as fh:
            fh.write(json.dumps(event) + "\n")


def providers():
    return [p for p in os.environ.get("FAKE_PI_PROVIDERS", "google-ai-plan").split(",") if p]


def auth_check(args):
    provider = args[args.index("--provider") + 1]
    folder = agent_dir()
    log({"call": "check", "provider": provider, "dir": str(folder), "dir_entries": sorted(os.listdir(folder)) if folder.is_dir() else None})
    if os.environ.get("FAKE_PI_INVALID") == "1":
        print(json.dumps({"status": "invalid", "provider": provider, "reason": "invalid_state"}))
        return 2
    reason = "credentials_not_configured" if provider in providers() else "provider_not_found"
    print(json.dumps({"status": "not_ready", "provider": provider, "reason": reason}))
    return 1


def b64url(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def login(provider):
    if provider not in providers():
        print(f'Unknown provider "{provider}".', file=sys.stderr)
        return 1
    verifier = b64url(secrets.token_bytes(32))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state, nonce = b64url(secrets.token_bytes(16)), b64url(secrets.token_bytes(16))
    result = {}
    done = threading.Event()

    class Callback(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(url.query)
            if url.path != "/oauth2callback":
                self.send_error(404)
                return
            if query.get("state", [""])[0] != state:
                self.send_error(400, "State mismatch.")
                return
            result["code"] = query.get("code", [""])[0]
            result["callback_host"] = self.headers.get("Host", "")
            body = b"<html><body>Signed in to Google. You may now close this page.</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Callback)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    redirect = f"http://127.0.0.1:{server.server_address[1]}/oauth2callback"
    params = {
        "client_id": "fake-pi-desktop-client", "redirect_uri": redirect, "response_type": "code",
        "scope": f"openid email profile {QUOTA_SCOPE}", "code_challenge": challenge,
        "code_challenge_method": "S256", "state": state, "nonce": nonce,
    }
    url = os.environ.get("FAKE_GOOGLE_AUTHORIZE_URL", "https://accounts.google.com/o/oauth2/v2/auth") + "?" + urllib.parse.urlencode(params)
    print(f"Open this URL to sign in:\n  {url}", flush=True)
    log({"call": "login", "provider": provider, "dir": str(agent_dir()), "redirect": redirect})
    subprocess.Popen(["xdg-open", url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, cwd="/")
    if not done.wait(float(os.environ.get("FAKE_PI_TIMEOUT", "60"))):
        server.shutdown()
        print("Failed to log in to Google AI Ultra plan: Google sign-in timed out", file=sys.stderr)
        return 1
    server.shutdown()
    form = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": result["code"], "code_verifier": verifier,
        "redirect_uri": redirect, "client_id": "fake-pi-desktop-client",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(os.environ["FAKE_GOOGLE_TOKEN_URL"], data=form), timeout=10) as reply:
        tokens = json.loads(reply.read())
    if QUOTA_SCOPE not in tokens.get("scope", "").split():
        print("Google did not grant access to the Google AI Ultra plan.", file=sys.stderr)
        return 1
    folder = agent_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / "auth.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    data[provider] = {
        "type": "oauth", "access": tokens["access_token"], "refresh": tokens["refresh_token"],
        "expires": int(time.time() * 1000) + int(tokens.get("expires_in", 3599)) * 1000,
        "dpopKey": {"kty": "EC", "crv": "P-256", "x": "fake-x", "y": "fake-y", "d": "fake-d"},
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    log({"call": "login-done", "provider": provider, "callback_host": result["callback_host"], "auth": str(path)})
    print(f"Logged in to Google AI Ultra plan. Credentials saved to {path}", flush=True)
    return 0


def main(args):
    if args[:1] == ["--version"]:
        print(VERSION)
        return 0
    if args[:2] == ["auth", "check"]:
        return auth_check(args)
    if args[:2] == ["auth", "login"] and len(args) >= 3:
        return login(args[2])
    print("fake pi: unsupported arguments " + " ".join(args), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
