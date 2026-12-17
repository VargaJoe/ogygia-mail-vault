# Ogygia visual identity

The mark combines a folded **O** and an envelope flap. The editable
master is [`ogygia-mark.svg`](../../ogygia/static/brand/ogygia-mark.svg), with
cobalt `#3366FF`, light blue `#5C8CFF`, a dark folded edge `#2353DB`, and graphite
`#0B1020` icon backgrounds. The inner counter stays transparent. The complete
horizontal [`ogygia-lockup.svg`](../../ogygia/static/brand/ogygia-lockup.svg)
combines the mark with the geometric **Ogygia / MAIL VAULT** wordmark.
Login, connection and header surfaces use this lockup,
with accessible image text (and a login heading); small platform icons use the mark.

The same geometry supplies the login and header marks, SVG/ICO browser favicon,
touch icon, Windows executable icon, Android adaptive/legacy/round/themed icons,
and Android launch surfaces. Adaptive foregrounds remain within Android's safe
circle. The monochrome variant keeps the O and flap without colored fold details.

Generated platform assets are committed: normal builds do not need an image
generator, Playwright, a browser download or an external service. After editing
the SVG, regenerate with optional Playwright tooling and a local browser:

```powershell
# Optional tooling; do not update the production lockfile for asset regeneration.
npm install --no-save --package-lock=false playwright
node scripts/build_branding.mjs --channel msedge
npm run android:sync
```

Alternatively pass `--playwright-module <absolute path to playwright/index.mjs>`
to use already installed tooling. On platforms without Edge, omit `--channel`
and install Playwright's Chromium first. The script replaces only named branding
resources under `ogygia/static/brand` and `android/app/src/main/res`.

The outlined wordmark uses Outfit 700/400, distributed with its SIL OFL license
in `fonts/`. Source: [Google Fonts Outfit](https://github.com/google/fonts/tree/main/ofl/outfit).
The committed `Outfit.ttf` SHA256 is
`fc7287273e66929776e2ba54f144fe699080bec29f61bf649d70d871468aeade`.
After changing the mark or wordmark, regenerate the lockup with optional
`fonttools==4.66.1` tooling and `python scripts/build_wordmark.py`.
The SVG contains paths only; fonts and fontTools are not required at runtime.

## Remembered sign-in UX

Startup shows a neutral branded loading surface while native saved-login state
is checked. With a remembered owner password or delegated key it changes to
**Kapcsolódás a vaulthoz…**, and the login form stays inert until the mailbox is
ready. Without a remembered credential the form is revealed. Foreground return
uses the same loading surface. **Másik belépés** cancels restoration and reveals
the form; late replies cannot re-enter or overwrite a newer sign-in. After eight
seconds the hint explains that the connection is taking longer. Errors reveal
the form with the existing error message. Offline failures retain saved login;
explicit lock and Forget retain their prior suppression/removal behavior.

## Browser checks

After `npm run android:sync`, start these in separate local terminals using a
SQLCipher-capable Python environment and a fresh ignored fixture directory:

```powershell
python scripts/delegated_client_fixture.py --directory .build/branding-smoke --port 8782
python scripts/delegated_client_ui_server.py --port 8783
node scripts/branding_browser_smoke.cjs .build/branding-smoke
```

The browser script uses optional Playwright (or `PLAYWRIGHT_MODULE_PATH`) and
Edge by default (`PLAYWRIGHT_CHANNEL` can override it). It verifies real owner
HTTP sign-in, first-paint/foreground without a login-form flash, cancellation of
a late owner reply, and web/packaged asset URLs; screenshots and its receipt stay
in the ignored fixture directory. Run `node --test tests/*.mjs` for delayed bridge,
pending-profile lifecycle and newer-login ownership regressions.

## Manual checks

1. Refresh the deployed site: browser tab favicon, login mark and vault header
   should show the folded O; login/loading/header also show the geometric
   **Ogygia / MAIL VAULT** lockup. Check at narrow/mobile width too.
2. Update the Android app **in place with the same signing key**. Check the home
   screen icon, round/adaptive mask, launch screen and in-app marks. On Android
   13+ enable themed icons and check the monochrome O.
3. Remember a successful owner or API-key sign-in. Close/reopen and background/
   foreground: see the branded connection screen, then mailbox, without flashing
   the password form. A profile without a saved secret should reveal the form.
4. During a slow connection choose **Másik belépés**: the form must stay visible
   even if the old request completes. Offline/error should show the form and an
   explanation. Reconnect must still work with the saved credential.
5. Lock manually: stay at the form. Use **Forget saved sign-in**, reopen: no
   automatic connection. Open the Windows portable package and check its EXE
   icon and the same UI marks/remembered-login transition.

Original marks, icons, artwork and generated variants are covered by the [artwork terms](../../licenses/Ogygia-artwork.txt). The generator code uses the [code terms](../../LICENSE). The Outfit font retains its own terms.
