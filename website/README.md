# Ogygia release website

Provider-independent English/Hungarian release presentation. The builder needs Node.js
22 or newer and only uses Node's built-in modules. It copies the approved brand
SVGs from `ogygia/static/brand/`; no font download or package install is needed.
Analytics is off unless a complete public environment configuration is supplied.
The optional Google tag loads only after consent. See [analytics.md](analytics.md)
for its privacy boundary, release gates and verification commands.

## Preview

From the repository root:

```powershell
node website/build.mjs --manifest website/release-manifest.json --output .build/release-website
node --test tests/test_release_website.mjs
node --test tests/test_website_analytics.mjs
```

The tracked manifest is an incomplete template. Preview mode shows a visible
preview banner and unavailable downloads until the build commit, byte counts,
SHA-256 digests and explicit URLs are complete. Invalid supplied data fails in
preview mode too. Serve the output with any static HTTP server; open `index.html`
through HTTP for normal clipboard support. No publishing command is included.

## Languages and domains

Every build emits a complete English root page plus static `/en/` and `/hu/`
pages. There is no JavaScript language redirect or intermediate chooser page.
The preferred English URL is `https://ogygia.vargajoe.eu/`; Hungarian uses
`https://ogygia.vargajoe.hu/`. Each language has its own root canonical and
Open Graph URL, with reciprocal EN/HU hreflang links and English x-default.
Final builds link the visible EN/HU switch to those two domain roots.

Final builds also generate localized `robots.txt` and `sitemap.xml` files.
The host-specific rewrites expose them at the root of each public domain.
Each sitemap lists just the canonical homepage. Update `searchFiles` in
`routing.mjs` and the release website tests when adding public pages.
Local preview builds and hosted branch or deploy previews omit these files.

The generated, provider-neutral `language-routes.json` describes exact-path
HTTP 200 rewrites for `/` and `/index.html` on each production origin to its
language's static page. The hosting adapter must apply these rules so both
domains serve the correct HTML immediately while keeping the root address.
The rewrites must override an existing index file. No redirect, catch-all,
browser language detection or cookie is required. Host/provider configuration
stays in the hosting project's build settings and operations notes.

Approved privacy builds also emit English/Hungarian `privacy.html` files and
exact host rewrites for `/privacy` (plus its slash/HTML aliases). The hosting
adapter must consume the complete generated map rather than hardcode the four
home-page routes. The reviewed `netlify-routes.mjs` adapter and replacement
Netlify build command are documented in [analytics.md](analytics.md); applying
that hosting setting remains part of separately approved publication.
The physical `/en/privacy.html` and `/hu/privacy.html` files
serve the host rewrites; direct language-prefixed URLs are excluded from analytics.

The old `/en/` and `/hu/` paths continue to serve their explicit language on
either host; they advertise the preferred domain root as canonical. Shared
assets, checksums and `release.json` remain reachable at their existing paths.
An unconfigured static host serves English at the root. Preview-mode builds
keep language switches relative, so both languages work locally (including a
subdirectory) without navigating to production. Builds do not change DNS,
the personal mail application endpoint or hosting settings themselves.

## Link previews

The root and legacy language pages include static Open Graph and Twitter card
metadata. With the host rewrites applied, each public domain root immediately
returns the matching product title, description and image, without JavaScript.
Preview metadata and images use the preferred domain for the page's language.

The builder copies the committed 1200 x 630 PNG from
`assets/ogygia-social-preview.png`. Its absolute public HTTPS URL is included in
every page's head, together with image dimensions, type and localized alt text.
Normal builds require no image renderer. After changing the approved brand,
regenerate the image with optional Python Playwright tooling and local Edge:

```powershell
python scripts/build_website_social_image.py
```

After publication, verify that the public image URL returns `image/png` and that
the root and both language pages contain the expected metadata before testing
a new link preview in Teams.

## Final release

Keep a versioned final manifest under `website/releases/` from the reviewed
release artifacts. Set
`sourceCommit` to the full 40-character source commit and each asset's `bytes`
and `sha256` to the actual file size and SHA-256 digest. The manifest identifies
the already built application commit; a later website commit can therefore
record it without a self-referential application hash.
The template lists the exact versioned filenames; `SHA256SUMS` is unversioned.
Each asset has `id`, `title`, `platform`, `filename`, `bytes` and `sha256`.
The five platform records describe Windows, deployment, release documents,
and the deferred Linux/Android downloads. Notices and checksums use the
`resources` platform. Exactly four public asset IDs are accepted: `windows`,
`deployment`, `notices` and `checksums`.

Supply public HTTPS download URLs through exactly these environment names.
The three ZIP links can open public file pages. Set the checksum value to
`/SHA256SUMS`; the generated button always points to that file on the current
origin. Existing public HTTPS checksum environment values remain accepted for
build compatibility, but are not used as the button's destination:

| Asset ID | Build environment variable |
| --- | --- |
| `windows` | `OGYGIA_DOWNLOAD_WINDOWS_URL` |
| `deployment` | `OGYGIA_DOWNLOAD_DEPLOYMENT_URL` |
| `notices` | `OGYGIA_DOWNLOAD_NOTICES_URL` |
| `checksums` | `OGYGIA_DOWNLOAD_CHECKSUMS_URL` |

```powershell
# Set the four variables to the public ZIP file pages and website checksum file.
node website/build.mjs --manifest website/releases/0.2.0-alpha.4.json --output .build/release-website --require-downloads
```

Only these four values affect release downloads. Separate optional analytics and
privacy settings are documented in [analytics.md](analytics.md). URLs and their fragments are
intentionally public once included in the site; never supply an account token
or private management URL. Fragment-based public file links are preserved.
HTTP, credentials, control characters, IP literals, local names, reserved
example domains and nonstandard HTTPS ports are rejected. Validation checks
syntax, not live availability: the release owner must open all four public links
without signing in and verify that their downloaded bytes match the manifest.

The builder generates `SHA256SUMS` from exactly the Windows, deployment and
notices ZIP records, sorted by filename. Each UTF-8 line is the lowercase
SHA-256 digest, two spaces and the filename, followed by LF; the file ends in
LF. The checksum file never lists itself. `publicChecksumContents(assets)` is
exported from `build.mjs` to derive the same bytes when preparing the final
manifest. Set the checksum asset's `bytes` and `sha256` from these generated
bytes. A mismatch fails validation before output changes. Preview omits this
file until all three ZIP byte counts and digests are complete; its download
stays unavailable until the checksum asset metadata and URL are complete too.

Final mode fails if any required metadata or download URL is missing. Validation
finishes before any output change. A valid build stages the complete site, then
replaces the previous builder-owned output. Nonempty directories without the
builder's marker and symlinked output paths are refused. Repository output is
restricted to known ignored build directories. The generated `release.json`
contains only explicitly selected public release metadata, never raw input or
arbitrary environment values. No provider settings, account identifiers, host
configuration or generated website files belong in Git.

## Git-connected website builds

The repository's `netlify.toml` builds from `website` and publishes `dist`
relative to that base. Use Node.js 22 or newer and supply the four public URL
environment values in the hosting project's configuration. The Git build produces
the static presentation using the existing application packages.

Keep provider account identifiers, branch/publishing controls and domain setup
in operations notes rather than repository files. Git builds and publication
must follow the owner's current project settings; do not substitute a manually
uploaded archive for a repository build.

The page includes no repository link or screenshots. Its decorative vault diagram is
explicitly a conceptual illustration. Linux binaries and Android APK downloads
are deferred; do not add links until those release artifacts are accepted.

## Privacy

`privacy.en.md` and `privacy.hu.md` contain the short website privacy notice.
Set `OGYGIA_PRIVACY_APPROVED=true` when including it in the published website.
Both language texts must be present. An optional local preview is available with:

```powershell
node website/build.mjs --manifest website/release-manifest.json --output .build/privacy-review --preview-privacy
```

The preview option is incompatible with `--require-downloads` and hosted Netlify
build contexts. Analytics requires the privacy pages to be included.

## Visual and publication check

At desktop width and 390 CSS pixels, inspect both languages in the preview
**and** final site:

1. Confirm the approved lockup, usable navigation and readable cards without
   horizontal page overflow. Keyboard focus and the skip link must be visible.
   Check root language selection and both directions of the language switch.
2. Select/copy each full SHA-256 value; it must contain all 64 hexadecimal
   characters. A clipboard restriction still leaves the value selected for
   manual copying.
3. Confirm the three ZIP links and the generated checksum download in a
   signed-out browser. The checksum file must have exactly those three ZIP
   entries, and its own digest must match its card. No Linux/Android download
   should appear.
4. Check the alpha/migration warning and the pending owner/physical-device
   acceptance statements. The page must not imply those checks have passed.
5. Publish only the generated output after the final build and owner approval;
   do not upload the repository, `.env`, input manifest or local artifacts.

The footer links to the current website code and artwork terms. Downloaded packages retain the terms shipped with each version. The site build includes the original Outfit attribution and keeps the application source archive outside the download manifest.
