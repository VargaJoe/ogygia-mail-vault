# Third-party software in Ogygia

The Ogygia Mail Vault Code License (LICENSE) and Artwork License
(licenses/Ogygia-artwork.txt, also supplied as Ogygia-artwork.txt in
notice bundles) apply only to the respective original project materials.
Dependencies retain their own licenses. The generated `notices/` directory contains original license
texts and `inventory.json`, recording the versions and hashes used for the
particular build. Keep that directory with the executable or image.

`python scripts/assemble_release_notices.py --output <fresh-directory>` assembles
the notices without network access. It copies license and notice files from
all installed Python distributions, including build/test dependencies as a
conservative superset. An inventory entry does not assert that PyInstaller
included every module of that distribution. The executable's own dependency
analysis remains the authority for which code is shipped.

## Encrypted storage and Python

- **SQLCipher Community Edition** is included under its BSD license. This
  product includes software developed by **Zetetic LLC** and the **SQLite
  Project**. Its license grant is reproduced in `notices/upstream/` for Windows,
  or the installed Debian copyright files under `notices/debian/` for Docker.
  [Zetetic licensing and attribution guidance](https://www.zetetic.net/sqlcipher/license/).
- **sqlcipher3 0.6.2** includes the Python binding's Gerhard Häring zlib-style
  license, SQLCipher 4.12.0 Community Edition and statically linked OpenSSL
  3.6.0. Its wheel metadata says MIT, but its actual license text is preserved
  without replacing it with that metadata label. The Linux **pysqlcipher3**
  binding uses the SQLCipher library provided by Debian.
  [Binding source and license](https://github.com/coleifer/sqlcipher3/tree/0.6.2),
  [wheel OpenSSL dependency](https://github.com/coleifer/sqlcipher3/blob/0.6.2/conanfile.py).
- **OpenSSL** is used by Python's TLS support, and by SQLCipher. This product
  includes software developed by the OpenSSL Project for use in the OpenSSL
  Toolkit. The audited Windows Python 3.12.1 DLLs use OpenSSL 3.0.11; the
  SQLCipher wheel separately includes 3.6.0. Both use Apache License 2.0.
  [OpenSSL licenses](https://openssl-library.org/source/license/).
- **Python** is included in the portable application under the PSF and
  historical licenses in its own `LICENSE` file. The Windows license also
  covers bzip2, libffi and Microsoft Distributable Code conditions; retain it.
  Supplementary upstream Python 3.12.1 third-party notices are included.
  Python is unmodified; freezing the application adds Ogygia's modules and its
  dependencies. [Python licenses](https://docs.python.org/3.12/license.html).
- **PyNaCl / libsodium** retain their Apache-2.0 and ISC license texts.
  **certifi** retains its MPL-2.0 notice. The assembly includes certifi's
  installed Python source and CA bundle under `notices/sources/certifi-*`,
  available for modification under MPL-2.0. Upstream source for each release:
  `https://pypi.org/project/certifi/<version>/#files`; see the exact version in
  the inventory. These rights apply to those files.
  [MPL distribution guidance](https://www.mozilla.org/en-US/MPL/2.0/FAQ/).

## Windows desktop components

- **pywebview**: BSD-3-Clause; **pythonnet** and **clr_loader**: MIT. The
  Microsoft .NET compatibility assemblies distributed in pythonnet retain
  the .NET Foundation MIT license and third-party notices. The audit matched
  80 reference DLLs exactly to NETStandard.Library 2.0.1; 16 compatibility
  DLLs are recorded as supplied by pythonnet, without claiming an exact
  source-package hash match for them. Their installed hashes are checked
  against the reviewed inventory before release assembly.
- **Microsoft WebView2 SDK 1.0.3856.49**: the bundled Core, WinForms and loader
  DLLs exactly match Microsoft's NuGet package. Its BSD license and complete
  `NOTICE.txt` are included. The Evergreen WebView2 **Runtime** is a system
  prerequisite and is not included in the portable archive. If a runtime
  installer or fixed runtime is added, review its separate distribution terms.
  [SDK package](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.3856.49),
  [runtime distribution](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution).
- **proxy_tools 0.1.0** has no installed license file and labels itself MIT
  in package metadata. Its upstream `LICENSE.txt` contains the Armin Ronacher
  and Jonathan Tushman BSD notice; that original notice is included as the
  conservative attribution. [Pinned upstream license](https://github.com/jtushman/proxy_tools/blob/ccd35a569b95bec271a59890780c7821756c548a/LICENSE.txt).
- **PyInstaller** is build tooling with a bootloader exception allowing the
  generated executable to retain the application's license. It does not
  require Ogygia to become GPL or to publish its own source. The included
  tooling license is informational; changes to separately distributed
  PyInstaller itself have their own terms.
  [Official exception](https://pyinstaller.org/en/stable/license.html).

## Frontend and branding

- **Tailwind CSS 4.3.3**: MIT. Its generated CSS keeps the upstream header;
  the full license is also included.
- **Font Awesome Free 6.5.1**: the included CSS uses MIT and the actual
  bundled fonts use SIL OFL 1.1. The original multi-part license is copied
  from `ogygia/static/vendor/fontawesome/LICENSE.txt`. Keep its copyright
  and reserved-name notices. No separate Font Awesome SVG/JS icon package
  is included in the desktop frontend.
- **Outfit**: SIL OFL 1.1. The repository's source font and OFL notice live
  in `docs/branding/fonts/`. The runtime wordmark consists of outlined SVG
  paths; no Outfit font binary is installed by the desktop build. Its OFL
  notice is included for attribution and source archives.
  [Outfit source](https://github.com/google/fonts/tree/main/ofl/outfit).
- Capacitor and the npm build tools are described by `package-lock.json`.
  They are not part of the Windows executable's runtime. Android debug
  packages carry the Capacitor licenses from the installed modules, Cordova
  Android 14.0.1 LICENSE and NOTICE from its npm tarball, the AndroidX license
  from the androidx.core:core:1.17.0 AAR and the Gradle runtime inventory
  under assets/public/notices. Review transitive components before release.
- Linux desktop builds are local test artifacts. Qt for Python / Shiboken,
  Qt WebEngine (including Chromium), GTK and other bundled native components
  retain their respective terms. The installed-file inventory alone does
  not establish source availability, replacement rights or complete credits.

## Docker image and corresponding source

The image retains Debian copyright files and the assembled `notices/debian/`
copies. `inventory.json` records exact Debian binary/source package versions
and source-browser URLs such as `https://sources.debian.org/src/<source>/<version>/`.
Python upstream source is available at `https://www.python.org/downloads/source/`;
Python package upstream locations are recorded in their metadata and inventory.

Redistributing a Docker image also redistributes its base-system packages.
Copyright files and internet source pointers alone do not prove that every
GPL/LGPL corresponding-source requirement has been fulfilled. A published image
must be accompanied by the exact corresponding-source delivery artifact and
build instructions for its actual package versions. Obtain exact Debian
source packages with `apt-get source --download-only --only-source <source>=<version>`
using the runtime's source-package inventory and publish the resulting `.dsc`,
original archives and Debian patches alongside the image. Keep the Dockerfile
and release scripts with that artifact. Failure to retrieve an exact source
version requires correcting the source repository or base version before image
publication, rather than silently substituting a later version.

Upstream license files and provenance are stored in
`packaging/licenses/upstream-sources.json`. Native component changes require
reviewing that inventory; the assembler rejects an unreviewed Windows SQLCipher,
OpenSSL, Python, pythonnet compatibility DLL or WebView2 SDK change.
