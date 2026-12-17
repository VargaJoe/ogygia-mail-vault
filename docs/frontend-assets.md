# Frontend asset baseline

The frontend uses Tailwind CSS 4.3.3 and its separately packaged CLI, pinned to
the same version. Install both before compiling the stylesheet.

`ogygia/static/src/input.css` imports Tailwind 4 and explicitly loads
`tailwind.config.js`. Automatic project-wide scanning is disabled. Only HTML
under `ogygia/static/src` and JavaScript under its `js` directory supply classes;
generated bundles, tests and documentation do not add utilities. Directory/glob
sources also work around a reproduced Windows scanner failure where registering
individual source filenames emitted only Preflight.

The configuration retains the existing vault, gray and status colors. The
stylesheet preserves the prior border, placeholder and button cursor defaults,
and the transparent focus outline used by the current form classes. Responsive
utilities retain the 640, 768 and 1024px breakpoints. Tailwind 4 still supplies its
current compiler and other defaults, including the changed `space-y-*` sibling
selector; this is not a claim of pixel-identical migration for every UI state.

A scoped npm override pins `@parcel/watcher` to 2.6.0 for the CLI. Check both
one-shot builds and watch mode after dependency updates.

## Reproduce and verify

From the repository root, with Node.js 22:

```sh
npm ci
npm run build:assets
node --test tests/test_frontend_styles.mjs
npm audit
python build.py
```

The style tests invoke the installed CLI into a unique directory under `.build`.
They check actual HTML and JavaScript utility output, exact brand/dark/error
colors, responsive widths/visibility, the focus outline, and exclusion of an
unrelated test-only utility. Generated `ogygia/static/app.css` and vendored
Font Awesome assets are tracked and must be rebuilt before packaging. The
Dockerfile builds the assembled HTML with Python and consumes this compiled CSS.

For a running-app smoke, check the branded login/loading screen and mailbox at
320px and desktop width, then focus a login input with the keyboard. Confirm
colors, pane visibility and readable focus indication. Provider connectivity,
installed clients and physical-device rendering remain separate checks.

## Primary sources

- [Tailwind CLI installation](https://tailwindcss.com/docs/installation/tailwind-cli)
- [Tailwind 4 upgrade contracts and defaults](https://tailwindcss.com/docs/upgrade-guide)
- [Explicit source registration](https://tailwindcss.com/docs/detecting-classes-in-source-files)
