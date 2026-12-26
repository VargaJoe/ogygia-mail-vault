# Ogygia 0.2.0-alpha.4 tester guide

This alpha includes the encrypted mail client, archive and recovery tools,
background services and unified SMTP test accounts.

Check the downloaded bytes against the release checksums before extracting.

## Back up before upgrading

With the old app, create an encrypted whole-vault backup in **Settings → Archive
& Recovery**. Keep its password and an untouched copy outside the app folder.
Preserve the old application separately. Prefer a disposable vault for the
first test.

Alpha.2 and other older builds may not have Archive & Recovery. In that case,
stop the app/server and preserve a complete cold copy of its encrypted vault
data directory, including `.cbox`, key sidecars and service identity. Keep the
old app and passwords. Do not copy a live database piecemeal.

This version uses **vault schema 21**. Opening an older vault may migrate it;
an older application cannot safely open that migrated file. Downgrade only by
restoring a separate copy of the pre-upgrade backup with the matching old app.
Do not overwrite an existing vault during a restore.

## Windows portable

1. Use 64-bit Windows 10/11 with Microsoft Edge WebView2 Runtime and .NET
   Framework 4.8 installed. Python and SQLCipher are included.
2. Extract the entire ZIP into a writable folder. Keep `Ogygia.exe`, `_internal`,
   notices and the other files together. Do not run from inside the ZIP.
3. Start `Ogygia.exe`. The executable is not Authenticode-signed. Create a
   disposable vault under **Local / This device**, lock it and reopen it.
4. For a remote vault, choose **Remote server** and enter your own Ogygia server
   URL, vault name and owner password or scoped API key. The UI stays local;
   mailbox operations use that server's API. Use HTTPS for non-loopback access.
5. Sign-in is remembered only when explicitly selected. **Forget saved sign-in**
   removes the saved profile; it does not delete server mail.

Local vaults default to `data/` next to the EXE. Logs default to `logs/`.
Per-user saved remote profiles use Windows DPAPI. Background running and
persistent local access are separate, default-off choices. The hosting process
must remain running for SMTP reception, scheduled sync and queued sending.

## Docker / self-hosted web access

The deployment ZIP contains Compose, an environment template and instructions
pinned to `vargajoe/ogygia-mail-vault:0.2.0-alpha.4`. Copy `.env.example` to
`.env`, choose a fresh data directory and a free HTTP port, then follow its
README. Check the registry manifest for the image digest and supported platforms.

Keep the data directory when replacing a container. Back up first. The example
publishes HTTP; arrange your own HTTPS/authenticated network boundary before
exposing it beyond a trusted environment. SMTP test listeners also require an
explicitly published port and appropriate TLS/network configuration for LAN
use. The application does not provide a hosted cloud inbox.

## Five-minute synthetic test

1. Create a new vault, add a disabled IMAP account and check the Receive/Send
   panels without entering real provider credentials.
2. Add two SMTP test accounts on one **loopback-only** host/port. Use their
   different generated submit credentials to capture synthetic mail. Both
   accounts should receive only their own submissions.
3. Inspect the original envelope, a text/HTML message and an attachment. Test
   archive export/import, then encrypted backup validation and restore into a
   new vault. Reopen the restored vault and compare the messages.
4. Relay starts disabled. If testing it, configure only a disposable local
   SMTP sink and synthetic `example.test` targets. Check manual forwarding.
   Automatic relay is opt-in and applies only to mail received after enabling;
   it never backfills historical captures. Turning it off must stop new auto
   forwarding. Policies constrain actual SMTP envelope recipients; original
   visible From/To/Cc/Reply-To/Subject/Message-ID are retained.
5. For remote access, repeat a read and export with a scoped key. Confirm an
   account outside its scope is unavailable. Close/reopen and test Lock and
   Forget with a disposable profile.

Do not use real SMTP delivery for this smoke test. See
[shared SMTP setup and policy](unified-smtp-accounts.md) for the complete account
and relay controls.

## Alpha.5 development checks

Use a fresh environment and a disposable copy of a vault. Run
`python scripts/check_sqlcipher_runtime.py` to verify the loaded engine and search.
Run `python scripts/check_large_vault.py` separately with 8 GiB of temporary
free space to check page integrity across the 4 GiB boundary. This creates
and removes a synthetic file. Use `python scripts/diagnose_sqlcipher_wal.py`
with a fresh `--output` directory to exercise process termination and recovery.

Alpha.5 decodes incoming headers without inserting spaces between adjacent
encoded words. Previously indexed subjects are not rewritten.

## Known limits and reports

This guide covers Windows portable and Docker. Linux desktop and physical
Android devices require separate testing. Android is a remote client. Preserve
the application identity and signing key for in-place updates.

In alpha.4, some RFC2047-encoded subjects can display extra spaces at decoded fragment
boundaries. Stored original EML and relayed Subject headers remain unchanged.

Report the app version, source commit from `build-info.json`, OS/runtime,
steps, expected/actual result and a synthetic sample if needed. Do not send
passwords, API keys, private mail, vaults or unreviewed logs.

Keep both project licenses and third-party notices supplied with your specific build. See its code and artwork terms before sharing it.
