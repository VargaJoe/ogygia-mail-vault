# Mail providers in alpha.6

The development build migrates existing encrypted vaults to schema 22.
First keep a whole-vault backup that the earlier application can open.
Existing accounts retain their passwords, sync policy and SMTP configuration.
IDLE starts disabled. SMTP test accounts have no upstream IMAP connection.
IMAP over TLS checks the certificate chain and hostname for both password and
OAuth connections. Private mail servers need a certificate trusted by the host.

## Connect a mailbox

Sign-in uses a desktop OAuth client and a system browser on the same machine
as the running vault process. The browser must reach the process's loopback
interface. A remote browser or a container with isolated networking cannot
receive this callback. For a headless deployment, provision the encrypted
vault locally first and configure the same OAuth client on the destination
before using it there. Avoid running two independent copies against the same
rotating grant.

Register your own application. Set these environment variables on the host
before starting Ogygia. Keep configuration out of the source tree.

| Provider | Client configuration | IMAP with TLS | SMTP with IMAP authentication |
| --- | --- | --- | --- |
| Gmail | Google Desktop app, `OGYGIA_GMAIL_CLIENT_ID` and `OGYGIA_GMAIL_CLIENT_SECRET` if issued | imap.gmail.com, 993 | smtp.gmail.com, 465 TLS or 587 STARTTLS |
| Outlook | Microsoft public desktop client, `OGYGIA_OUTLOOK_CLIENT_ID`, register `http://localhost` and support the intended personal or organizational accounts | outlook.office365.com, 993 | smtp-mail.outlook.com or smtp.office365.com, 587 STARTTLS |

Google requires the [full mail scope](https://developers.google.com/workspace/gmail/imap/xoauth2-protocol)
for these protocols. Check app verification and test-user restrictions.
Microsoft uses [delegated mail permissions](https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth)
for IMAP.AccessAsUser.All and SMTP.Send, plus offline_access.
Mailbox and tenant policies must allow the requested protocols, including SMTP AUTH.

1. In **Settings → Accounts → Receive (IMAP)** save the full email address,
   IMAP host, port and SSL/TLS. For a new OAuth account leave the password blank.
2. As owner choose the provider, follow **Continue in browser**, approve the
   matching mailbox and return within five minutes. Keep the editor open.
   The app checks mailbox access before replacing the IMAP credential.
3. For sending, open **Send (SMTP)** and enter the matching endpoint. Choose
   **Reuse IMAP authentication (OAuth or password)**, configure the sender
   identity and save. Use the saved connection test to check login without
   sending. Existing separate SMTP passwords remain independent. For optional
   Sent filing use IMAP TLS on port 993. Check whether the provider already
   files sent mail before enabling another copy.
4. Sign in again if consent expires or the configured client changes.
   **Disconnect OAuth** deletes the local grant and disables IDLE. Revoke
   access separately at the provider. Enter a replacement password before
   resuming password-based sync.

The [Google](https://developers.google.com/identity/protocols/oauth2/native-app)
and [Microsoft](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow)
authorization flows use a random state, S256 PKCE and a temporary loopback
listener. The initiating owner session redeems the code. Access and refresh
tokens live in a separate SQLCipher table, outside account responses, and
are included in encrypted whole-vault backups. Refresh runs on demand within
one minute of expiry. A rotated refresh token replaces the previous one.
The IMAP and SMTP transports restrict XOAUTH2 to verified provider endpoints.

The Android client can use a mailbox connected on the vault host. Manage
OAuth on the host. To configure IDLE remotely, open an existing account on
an alpha.6 server. Older servers continue to accept password settings.

## Watch the INBOX

Enable **Watch INBOX with IMAP IDLE** on an enabled account and save.
[Background services](background-services.md) must have access to the vault.
Locking the interactive UI leaves approved service work running. Disable the
watch, the account or background services to stop it. Reopen account settings
to check the latest state. A paused watch needs an active account and service.
If the server does not advertise IDLE, use manual sync or configure autosync.

Each watch uses one additional read-only connection. On first connection,
reconnect and new EXISTS notifications, Ogygia queues an INBOX scan through
the normal sync job service. Bursts are combined. These scans honor the
message limit and never mark read or archive on the provider. Other folders
and ordinary scheduled jobs retain their own policies. The client refreshes
the inbox on its next sync status check. Connections renew after 25 minutes
within the [RFC 2177](https://www.rfc-editor.org/rfc/rfc2177.html) interval.
Failures back off from five seconds to five minutes. Shutdown interrupts
listening sockets. A connection or token request in progress can delay exit.

Run `python -m unittest tests.test_mail_oauth tests.test_imap_idle` for local
provider doubles, socket pairs and disposable encrypted vaults. These checks
do not validate a live provider registration or tenant policy.
