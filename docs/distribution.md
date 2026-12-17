# Distribution checks

Keep the code and artwork terms with every copy. Third-party rights and
any separate agreements still apply. Never include user vaults, credentials
or signing keys.

## Local checks

- Run `python -m unittest discover -s tests -p test_distribution_terms.py`
  and `node --test tests/test_release_website.mjs`. Build the web UI with
  `npm ci`, `npm run build:assets` and `python build.py`. The app serves
  the combined frontend notices at `/static/terms.txt`.
- Use `scripts/build_windows_portable.ps1 -OutputRoot .build/<fresh-name>`
  or `python scripts/build_linux_portable.py` on the target system.
  Keep the original ZIP or tarball and build records. Recheck with
  `python scripts/distribution_terms.py --archive <file>`. The Linux build
  is for local testing pending native review.
- Run `npm run android:build:debug`. The Gradle check compares selected
  dependencies with the checked-in inventory. Inspect transitive notices,
  bundled fonts and native code separately before a public Android release.
- To check Python packages, build the UI first, then run
  `python -I -m build` with the build frontend installed. Inspect both
  archives for the exact project version, license expression, license files,
  generated UI, editable browser sources and third-party texts.
- The production Docker stage runs compiled Python modules. Bytecode can be
  inspected and does not provide secrecy. Preserve dependency sources in
  notices. Inspect all saved image layers before sharing and run
  `python scripts/distribution_terms.pyc --image` inside the image.
  Never publish the regression stage.

## Before distribution

Match the build commit, dependency inventories and image digest. Preserve
required attribution, license texts and any applicable notices of changes.
For each covered dependency, check the exact license version, distribution
method and corresponding source requirements. Include the build materials,
replacement or relinking instructions and permissions that apply. Verify
the delivery route from a recipient's perspective.

Review application and component source archives separately. For images,
match each component archive to the actual platform packages and provide
source access alongside the distribution. Include any further materials required
by the relevant component terms. See [third-party notices](../THIRD_PARTY_NOTICES.md).

For Linux desktop, verify native libraries actually collected by PyInstaller,
including Qt, Shiboken, Chromium credits, codecs and GTK as applicable.
Review the corresponding sources and test library replacement before release.
The installed-package inventory is a starting point for that review.
