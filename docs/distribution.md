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

## Stage an alpha release

Use the application commit for the release tag. The website may be built
from a later commit that records the package hashes. Run
`python scripts/prepare_alpha_release.py --help` for the required inputs.
Use `--source-checkout` to select the clean application checkout when
preparing the website in a separate working directory.

1. Run the full CI checks on that commit. Build the Windows portable package
   and run both packaged archive and SMTP checks on the same extracted files.
2. With the version tag checked out locally, run `scripts/publish_docker_image.ps1`
   with the CI receipt and `-CollectSources`. Omit `-Push` for local tests.
3. Pass those receipts, the Windows package and the component source directory
   to the preparer with `--local-candidate` and a fresh output under `.build/`.
   The four files in `candidate/` are for verification only. The script keeps
   source archives separate and makes no registry or GitHub changes.
4. For a release that precedes the manual Docker build, use `--image-by-tag`
   with the tested local image and its component sources. Compose uses the
   version name. The deployment metadata omits the local image digest.
   For a release with a published image, omit both flags and provide the
   verified registry receipt and matching component sources. Compare the four
   files in `upload/` with the website manifest. If the image digest or package
   bytes differ, regenerate the manifest and test the site again.
5. Attach the three versioned ZIPs and `SHA256SUMS` to the matching GitHub
   release. Arrange the required component source access described below.
   Verify each download against the signed-out GitHub response before
   deploying the [release site](../website/README.md).

Run **Build and Publish Docker Image** manually on `develop` for `preview`
and on `main` for `latest`. The main run also creates the version tag if the
matching Git tag is an ancestor with unchanged application files and the
registry version is absent. It reuses the multi-platform image built for
`latest`. Run the [local checks](local-ci-and-docker.md) before committing.
Check the workflow's component inventory against the published sources and
provide any additional sources required by the actual build.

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
