"""Provider-bound OAuth credentials for mail transports, inside SQLCipher."""
from __future__ import annotations

import http.client
import json
import os
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

from .vault_runtime import vault_runtime


@dataclass(frozen=True)
class Provider:
    authorize: str
    token_host: str
    token_path: str
    scope: str
    imap: str
    smtp: tuple[tuple[str, int, str], ...]


PROVIDERS = {
    "gmail": Provider(
        "https://accounts.google.com/o/oauth2/v2/auth",
        "oauth2.googleapis.com", "/token", "https://mail.google.com/", "imap.gmail.com",
        (("smtp.gmail.com", 465, "ssl"), ("smtp.gmail.com", 587, "starttls"))),
    "outlook": Provider(
        "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "login.microsoftonline.com", "/common/oauth2/v2.0/token",
        "offline_access https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send",
        "outlook.office365.com",
        (("smtp.office365.com", 587, "starttls"), ("smtp-mail.outlook.com", 587, "starttls"))),
}


class OAuthError(ValueError):
    """Fixed diagnostics only. Never include a response, code or bearer credential."""


class OAuthUnavailable(OAuthError):
    """Retryable failure before the mail transport authenticated."""


def client_id(provider):
    key = f"OGYGIA_{provider.upper()}_CLIENT_ID"
    value = os.getenv(key, "").strip()
    if not value:
        raise OAuthError(f"Configure {key} on the vault host before signing in.")
    return value


def validate_account(account, provider):
    if (provider not in PROVIDERS or not account or account.get("source_kind") == "smtp_capture"
            or account["imap_host"].lower() != PROVIDERS[provider].imap
            or account["imap_port"] != 993 or not account["use_ssl"]
            or account.get("oauth_provider") not in ("", provider)):
        raise OAuthError("Use the provider's IMAP host with SSL/TLS on port 993.")
    user = account["imap_user"]
    if not user.isascii() or "@" not in user or any(ord(c) <= 32 or ord(c) == 127 for c in user):
        raise OAuthError("Use the full email address as the IMAP username.")


def exchange(provider, app_id, **params):
    """Use a fixed HTTPS endpoint. Never follow redirects with credentials."""
    spec = PROVIDERS[provider]
    params["client_id"] = app_id
    if provider == "gmail" and os.getenv("OGYGIA_GMAIL_CLIENT_SECRET"):
        params["client_secret"] = os.environ["OGYGIA_GMAIL_CLIENT_SECRET"]
    conn = http.client.HTTPSConnection(spec.token_host, timeout=10)
    try:
        conn.request("POST", spec.token_path, urlencode(params),
                     {"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        if response.status in (408, 429) or 500 <= response.status < 600:
            raise OAuthUnavailable("The OAuth provider is temporarily unavailable.")
        if response.status != 200:
            raise OAuthError("OAuth authorization failed. Check the client settings and sign in again.")
        raw = response.read(65537)
        if len(raw) > 65536:
            raise ValueError
        data = json.loads(raw)
        access, refresh = data["access_token"], data.get("refresh_token", params.get("refresh_token"))
        if (str(data["token_type"]).lower() != "bearer" or
                not all(isinstance(s, str) and 0 < len(s) <= 32768 and s.isascii()
                        and s.isprintable() and " " not in s for s in (access, refresh))):
            raise ValueError
        lifetime = int(data["expires_in"])
        if not 60 < lifetime <= 86400:
            raise ValueError
        return access, refresh, int(time.time()) + lifetime
    except OAuthError:
        raise
    except ssl.SSLError:
        raise OAuthError("The OAuth TLS connection could not be verified.") from None
    except (OSError, http.client.HTTPException):
        raise OAuthUnavailable("The OAuth provider could not be reached.") from None
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise OAuthError("Unable to obtain OAuth credentials. Check connectivity and sign in again.") from None
    finally:
        conn.close()


def sasl(user, access):
    # Both libraries apply base64 themselves. Answer error challenges with an empty response.
    initial = f"user={user}\x01auth=Bearer {access}\x01\x01"
    sent = False

    def respond(challenge=None):
        nonlocal sent
        if sent or challenge:
            return ""
        sent = True
        return initial

    return respond


def imap_auth(imap, user, access):
    response = sasl(user, access)
    imap.authenticate("XOAUTH2", lambda challenge: response(challenge).encode("ascii"))


def bind(vault, account, provider="", app_id="", tokens=None):
    """Atomically switch credentials only if the original account is unchanged."""
    conn = vault._get_conn()
    if provider:
        validate_account(account, provider)
    try:
        changed = conn.execute(
            """UPDATE accounts SET oauth_provider=?, imap_pass='', auth_revision=auth_revision+1,
               idle_enabled=CASE WHEN ?='' THEN 0 ELSE idle_enabled END
               WHERE id=? AND auth_revision=? AND imap_user=? AND imap_host=? AND imap_port=?
               AND use_ssl=? AND source_kind != 'smtp_capture'""",
            (provider, provider, account["id"], account["auth_revision"], account["imap_user"],
             account["imap_host"], account["imap_port"], account["use_ssl"]))
        if changed.rowcount != 1:
            raise OAuthError("Account changed. Reopen its settings.")
        if provider:
            conn.execute("INSERT OR REPLACE INTO mail_oauth VALUES (?,?,?,?,?)",
                         (account["id"], app_id, *tokens))
        else:
            conn.execute("DELETE FROM mail_oauth WHERE account_id=?", (account["id"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@dataclass(frozen=True)
class Credential:
    """A comparable reference for SMTP/APPEND revalidation, never a token snapshot."""
    vault: object = field(repr=False)
    account_id: int
    provider: str
    user: str
    revision: int

    @classmethod
    def for_account(cls, vault, account):
        provider = account["oauth_provider"]
        validate_account(account, provider)
        return cls(vault, account["id"], provider, account["imap_user"], account["auth_revision"])

    def check_smtp(self, host, port, tls):
        if (host.lower(), port, tls) not in PROVIDERS[self.provider].smtp:
            raise OAuthError("Use the provider's secure SMTP host, port and TLS mode.")

    def access(self):
        # Serialize refresh across independent sync, IDLE and outbound handles.
        gate = f"mail-oauth:{vault_runtime.path(self.vault)}:{self.account_id}"
        with vault_runtime.gate(gate):
            conn = self.vault._get_conn()
            row = conn.execute(
                """SELECT client_id, access_token, refresh_token, expires_at FROM mail_oauth
                   JOIN accounts ON accounts.id=mail_oauth.account_id
                   WHERE account_id=? AND oauth_provider=? AND auth_revision=? AND imap_user=?""",
                (self.account_id, self.provider, self.revision, self.user)).fetchone()
            if not row or row[0] != client_id(self.provider):
                raise OAuthError("OAuth account or application changed. Sign in again.")
            if row[3] > time.time() + 60:
                return row[1]
            tokens = exchange(self.provider, row[0], grant_type="refresh_token", refresh_token=row[2])
            try:
                changed = conn.execute(
                    """UPDATE mail_oauth SET access_token=?, refresh_token=?, expires_at=?
                       WHERE account_id=? AND refresh_token=? AND EXISTS
                       (SELECT 1 FROM accounts WHERE id=? AND auth_revision=?)""",
                    (*tokens, self.account_id, row[2], self.account_id, self.revision))
                if changed.rowcount != 1:
                    raise OAuthError("Authorization changed during refresh.")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return tokens[0]


def smtp_credentials(vault, account):
    if account.get("source_kind") == "smtp_capture":
        raise ValueError("Capture accounts require separate outgoing SMTP authentication.")
    result = {"username": account["imap_user"], "password": account["imap_pass"]}
    if account.get("oauth_provider"):
        result["oauth"] = Credential.for_account(vault, account)
    return result
