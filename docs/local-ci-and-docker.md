# Local CI and Docker checks

## Direct local regression gate

Use PowerShell 7, Git, Node.js 22/npm, and Docker Desktop running Linux containers.
The test gate does not need Python installed on Windows. Run from the repository:

```powershell
pwsh -NoProfile -File scripts/check_local_ci.ps1
```

For a fixed output path, choose a **new** directory inside `.build`.

```powershell
pwsh -NoProfile -File scripts/check_local_ci.ps1 -OutputDirectory .build/local-ci-review
Get-Content .build/local-ci-review/ci-result.json
```

The default output is `.build/local-ci-<timestamp>-<PID>`, and the default image
tag is `ogygia-local-ci:<first-12-commit-characters>`. Override the tag with
`-ImageTag ogygia-local-ci:my-check` if needed. Output paths outside `.build`,
existing output directories, and paths traversing junctions/symlinks are rejected.
Each native command must exit successfully. A failed gate records the failing
step and error in `ci-result.json`, preserves its logs, and exits unsuccessfully.

The gate performs:

1. Check tool versions and Linux container support, then run `npm ci` and
   `npm run build:assets`.
2. Every `tests/*.mjs` Node regression and syntax checks for frontend JavaScript.
3. `docker compose config --quiet` and the production Docker build.
4. SQLCipher runtime checks, the full Python unittest discovery, and Python
   compile checks in a disposable container made from that production image.
5. `git diff --check`, plus verification that HEAD, tracked source contents, and
   the untracked-file list did not change during the run.

The stylesheet build uses `scripts/normalize_styles.mjs` to round generated
numeric OKLab components to five decimal places. The native CSS optimizer can
otherwise emit slightly different color decimals on Windows and Linux. Frontend
regressions compare the rebuilt stylesheet with the committed asset, so both
platforms must produce the same file before the source-stability gate can pass.

The test container has no host vault mount. Docker removes that container and
its anonymous volume after the run. The production image, daemon layer cache,
logs, and other runs are retained; the script never prunes Docker or clears
global state. npm uses its normal local download cache.

Inspect `ci-result.json` for the overall status, source revision, image tag
and working tree state. Run again from a clean checkout before packaging.

## Local Docker smoke test

Use a new data directory for the [deployment configuration](../deployment/README.md).
Check `/health` after startup, then follow the [synthetic test](alpha-testing.md#five-minute-synthetic-test).
For ARM64 builds, verify startup and vault reopening on the intended hardware.
