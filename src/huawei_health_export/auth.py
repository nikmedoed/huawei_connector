import secrets
import time
from urllib.parse import parse_qs, urlencode, urlparse

from .storage import read_json, write_json

AUTHORIZE_URL = "https://oauth-login.cloud.huawei.com/oauth2/v3/authorize"
TOKEN_URL = "https://oauth-login.cloud.huawei.com/oauth2/v3/token"


class Auth:
    def __init__(self, config, http):
        self.config = config
        self.http = http
        self.path = config.state / "tokens.json"

    def start(self):
        state = secrets.token_urlsafe(32)
        write_json(
            self.config.state / "oauth-pending.json",
            {
                "state": state,
                "created_at": time.time(),
                "client_id": self.config.client_id,
                "redirect_uri": self.config.redirect_uri,
            },
        )
        return (
            AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": self.config.client_id,
                    "redirect_uri": self.config.redirect_uri,
                    "scope": " ".join(self.config.scopes),
                    "access_type": "offline",
                    "state": state,
                }
            )
        )

    def finish(self, callback):
        pending_path = self.config.state / "oauth-pending.json"
        pending = read_json(pending_path, {})
        actual, expected = (
            urlparse(callback.strip()),
            urlparse(self.config.redirect_uri),
        )
        if (actual.scheme, actual.netloc, actual.path) != (
            expected.scheme,
            expected.netloc,
            expected.path,
        ):
            raise ValueError("Callback URL не совпадает с HUAWEI_REDIRECT_URI")
        query = parse_qs(actual.query)
        if (
            not pending
            or time.time() - pending["created_at"] > 600
            or pending["client_id"] != self.config.client_id
            or pending["redirect_uri"] != self.config.redirect_uri
            or not secrets.compare_digest(query.get("state", [""])[0], pending["state"])
        ):
            raise ValueError("OAuth state неверен или истёк; повторите auth-start")
        if "error" in query or not query.get("code"):
            raise ValueError("Huawei не выдал код авторизации; повторите вход и согласие")
        self.exchange(
            {
                "grant_type": "authorization_code",
                "code": query["code"][0],
                "redirect_uri": self.config.redirect_uri,
            },
            {},
        )
        pending_path.unlink()

    def exchange(self, fields, previous):
        # Do not automatically retry code/token exchange: a rotating token may be single-use.
        response = self.http.post(
            TOKEN_URL,
            data={
                **fields,
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
            },
        )
        if not response.is_success:
            raise RuntimeError(
                f"OAuth HTTP {response.status_code}; проверьте доступы или повторите авторизацию"
            )
        value = response.json()
        if not isinstance(value, dict) or not value.get("access_token"):
            raise RuntimeError("OAuth не вернул access_token; требуется повторная авторизация")
        refresh = value.get("refresh_token") or previous.get("refresh_token")
        if not refresh:
            raise RuntimeError("Нет refresh_token: требуется авторизация с access_type=offline")
        token = {
            "access_token": value["access_token"],
            "refresh_token": refresh,
            "expires_at": time.time() + float(value.get("expires_in", 3600)) - 60,
            "client_id": self.config.client_id,
            "session": previous.get("session") or secrets.token_hex(16),
        }
        write_json(self.path, token)
        return token

    def token(self, force=False):
        token = read_json(self.path, {})
        if not token or token.get("client_id") != self.config.client_id:
            raise RuntimeError("Сначала выполните auth-start и auth-finish для этого client_id")
        if force or token["expires_at"] <= time.time():
            token = self.exchange(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                },
                token,
            )
        return token["access_token"]
