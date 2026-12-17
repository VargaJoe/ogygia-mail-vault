# Ogygia website analytics

Analytics covers the public release website only. No analytics code is added to
the mail application, vault pages, desktop client or Android client. Measurement
is disabled by default and never falls back to a stream ID from source code.

## Configuration and publication

The following public settings are configured for Netlify production builds in
the repository's `netlify.toml`. They are read by the website builder:

```dotenv
GA4_STREAM_CONFIGURED=true
GA4_MEASUREMENT_ID=G-V26X7NBFRV
GA4_APP_NAME=ogygia
GA4_LINKER_DOMAINS=vargajoe.hu,vargajoe.eu
GA4_APP_HOSTS_JSON={"ogygia.vargajoe.eu":"ogygia","ogygia.vargajoe.hu":"ogygia"}
OGYGIA_ANALYTICS_PUBLIC_PAGES_JSON=[{"path":"/","lang":"en","title":"Home"},{"path":"/","lang":"hu","title":"Home"},{"path":"/privacy","lang":"en","title":"Privacy"},{"path":"/privacy","lang":"hu","title":"Privacy"}]
OGYGIA_PRIVACY_APPROVED=true
```

Missing or invalid configuration disables measurement. Only the two official
hosts and the generic Home/Privacy page metadata are accepted. `/index.html`
normalizes to `/`, and `/privacy.html` to `/privacy`. Direct `/en/`, `/hu/`, their
privacy files, other paths, non-HTTPS origins and `ogygia.netlify.app` do not run
the consent controller or load the Google tag.

Keep the shared stream's Enhanced Measurement disabled. This implementation
does not configure GA Admin. The explicit global and stream-level
`send_page_view:false` guards must both remain; changing only the stream config
previously caused duplicate live page views in the shared implementation.

The short HU/EN privacy notice covers optional analytics, withdrawal, hosting and
downloads. `OGYGIA_PRIVACY_APPROVED=true` includes it when publishing;
the builder only requires nonempty text in both languages. Complete analytics
settings require the privacy pages to be present. `--preview-privacy` is an
optional local preview mode. Merge and production deployment still follow the
owner's publication decision.

The generated `language-routes.json` includes host-specific `/privacy` rewrites
when privacy pages are present. The repository's `netlify.toml` runs the build
and converts that map to Netlify redirects from the `website` base directory:

```sh
node build.mjs --manifest releases/0.2.0-alpha.4.json --output dist --require-downloads && node netlify-routes.mjs dist
```

`netlify-routes.mjs` validates the complete set of exact home rewrites, optional
privacy rewrites and optional host-specific robots and sitemap rewrites before
writing `_redirects` in a builder-owned output.

Source, account configuration and input files
must stay outside the published output; use the existing Git-connected build.

## Consent and language switching

Before a grant and after an initial decline, no Google
tag or collect request is sent. Only analytics storage is granted; advertising
storage, advertising user data and personalization remain denied.

`consent.js` loads before the app adapter and owns the shared preference. The
180-day `vj-consent` and `vj-consent-explicit` cookies use the current parent
domain, Path=/, Secure and SameSite=Lax. Participating public sites share the
choice within .vargajoe.hu or .vargajoe.eu; the two parent domains stay separate.
One-time host-local legacy import cannot replace an existing shared denial.
An optional `vj-consent-legacy-denied` cookie protects an imported denial from
concurrent old grants; it expires by May 24, 2027. Explicit choices take precedence.
Local/HTTP/nonstandard-port UI uses separate `vj-consent-local*` host-only names.
Reads do not extend expiry. Old `vj_consent` URL markers are stripped without
granting consent, while `_gl`, other query fields and fragments are preserved.
Language links never export permission. Form decoration is off.

The page retains its origin-only cross-origin referrer policy. `gtag.js` itself
uses `no-referrer`. The footer's cookie preferences
link reopens the existing consent banner and shows the current choice. Decline
disables the Google tag for the current measurement ID and stops engagement
events. The footer link is revealed
only where the consent controller runs. Shared cookie changes are re-read on
focus, page lifecycle and interactions, with a polling fallback. Withdrawal
clears accessible analytics cookies and applies across the current parent domain.

## Events and data boundary

| Event | Explicit fields, besides the stream target |
| --- | --- |
| `page_view` | `app_name`, `lang`, generic `page_title`, official `page_location` without query/fragment, HTTP(S) referrer origin only |
| `download_click` | `app_name`, `lang`, `link_host`; `platform` and validated `version` only for Windows x64 and deployment packages |
| `outbound_click` | `app_name`, `lang`, `link_host` |

One explicit page view is queued per document after grant. There are no
hash/history listeners. Downloads use `data-download` or exact `mega.nz`; both
Windows CTAs carry `windows-x64`, and deployment carries `deployment`. Notices
and checksums omit platform/version. Deferred Linux/Android, copy buttons,
release metadata, section anchors and same-app language links do not emit clicks.
Left clicks and middle-button `auxclick` are supported. Full link URLs, filenames
and MEGA keys never enter the explicit event payloads.

The checksum button uses the current origin's `/SHA256SUMS`, including when a
legacy HTTPS checksum URL is still configured. Prefer
`OGYGIA_DOWNLOAD_CHECKSUMS_URL=/SHA256SUMS` for new builds.

The configured pages' CSP permits only the Google tag script path and the
Google Analytics collection origins used by this integration. No inline/eval,
advertising or Tag Assistant exceptions are enabled. Unconfigured pages retain
the original `connect-src 'none'` policy.

## Verification

```powershell
node --test tests/test_release_website.mjs tests/test_website_analytics.mjs
python scripts/test_website_analytics_browser.py --measurement-id G-V26X7NBFRV
```

The Node tests use synthetic data and no network. Local live-GA verification is
optional and is not a PR or release prerequisite; actual measurement acceptance
belongs on the hosted website after separately approved publication.
The optional Edge/Playwright
test serves generated fixtures through browser-local routes for both official
origins, loads the actual Google tag after consent, and intercepts collect
requests locally. It requires ordinary HTTPS/DNS access to the Google tag; an
existing network block is reported as blocked verification and is not bypassed.
Independent consent, excluded-route and visual checks still run. With the tag
available it checks separate language-domain choices, explicit acceptance, a single
page view over at least 20 seconds, consent cases, filtered click payloads, CSP,
excluded hosts/paths and mobile layout. Its receipt and screenshots are ignored
local test artifacts. A successful local test does not establish production
hosting, Google ingestion or owner visual/privacy acceptance.

After separately approved publication, perform the hosted checks on both official
hosts, including the privacy routes and a signed-out download check.

References: [Google manual page-view measurement](https://developers.google.com/analytics/devguides/collection/ga4/views),
[Google tag CSP guidance](https://developers.google.com/tag-platform/security/guides/csp),
[Google Analytics opt-out](https://developers.google.com/tag-platform/security/guides/privacy#turn_off_google_analytics).
