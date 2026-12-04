# Benchy public website

Static, dependency-free marketing site and docs for Benchy. No build step, no
runtime JavaScript dependency, no external fonts, and no tracking.

## Preview

```bash
cd /mnt/c/Users/hkhan/evalops
python3 -m http.server 4173 --directory website
# http://127.0.0.1:4173/
```

A static server is required for the copy buttons to use the clipboard API and
for correct relative paths. The pages also open from `file://`, but clipboard
behavior varies by browser.

## Routes

| File | Route |
|---|---|
| `index.html` | `/` — landing |
| `how-it-works.html` | `/how-it-works` — pipeline, gates, isolation, status |
| `demo.html` | `/demo` — verified acceptance run |
| `benchmarks.html` | `/benchmarks` — families, fixtures, harness status |
| `docs/index.html` | `/docs` — install, onboarding, runs, monitoring |
| `docs/evidence.html` | `/docs/evidence` — bundles, verification, repair, CI |
| `docs/reference.html` | `/docs/reference` — self-hosting, CLI, API |
| `changelog.html` | `/changelog` — shipped work and roadmap |
| `404.html` | static-host not-found page |

## Demo data provenance

`demo/bundle/` is a real bundle generated with:

```bash
.venv/bin/benchy demo --home /tmp/opencode/benchy-website-demo
```

on 2026-11-13. It is the built-in fixture benchmark
(`terminal-bench-lite 2.0.0`, deterministic `fixture-model`), not a real model
leaderboard entry. It contains no secrets.

On 2026-12-04 the reproduce line was updated inside the committed renders
(`report.md`, `report.html`) and in `reproduce.txt` so it carries the required
`--model` / `--trials` flags (the generator has emitted them since the
reproduce-command fix). `report.json`, `events.jsonl` and every non-report
artifact blob are byte-identical to the previous bundle; the two
`kind: "report"` blobs were replaced because the reproduce line is rendered into
them, and the manifest was re-sealed. The bundle digest moved from
`ce56a532…` to `562463ff…`.

The copied bundle verifies with:

```bash
.venv/bin/benchy verify website/demo/bundle --json
# ok: true, artifacts_checked: 18, warnings: []
```

`demo/benchy-demo-bundle.zip` contains the same files under a top-level
`benchy-demo-bundle/` directory so a visitor can run:

```bash
unzip benchy-demo-bundle.zip
benchy verify benchy-demo-bundle
```

### Refresh the demo

1. Run `benchy demo` with a clean `--home`.
2. Copy the generated `runs/<run-id>/bundle` over `website/demo/bundle`.
3. Rebuild the zip with a top-level `benchy-demo-bundle/` folder.
4. Verify the copy and the unzipped copy with `benchy verify`.
5. Update the values on `demo.html` (score, counts, hashes, costs, generated
   timestamp) from `report.json` — do not hand-edit the bundle.

The site intentionally shows a fixture run. When a real agent PASS exists, add it
as a separate example instead of relabeling the fixture.

## Deploy

The site is plain static files.

- **Cloudflare Pages**: root directory `website`, no build command, output
  directory `.`. `_headers` applies the security headers and cache rules.
- **Vercel**: framework preset "Other", root `website`, no build command.
- **GitHub Pages**: publish the `website/` directory once the repository is
  public. `_headers` is ignored by GitHub Pages.
- **Any static host**: copy the `website/` directory.

There is no domain decision yet. Do not add a sitemap or canonical URLs until the
domain is chosen.

## Art direction and motion

The site is intentionally dependency-free but not static-looking:

- oversized gradient typography, an animated ticker, a rotating verified seal,
  a scanline terminal, a bento trust grid, micro-visualizations, a CTA
  watermark, and an outlined footer wordmark;
- a trailing cursor ring, pointer spotlight on cards, subtle terminal tilt,
  scroll progress, and count-up statistics — all in vanilla JS;
- every motion path is disabled under `prefers-reduced-motion`, and touch
  devices get the normal cursor;
- no animation library, WebGL, video, external font, or tracking script.

## Constraints

- **No fake data.** The demo is real output. Deferred capabilities are labeled
  deferred. Real harness failures are shown as failures.
- **No GitHub CTA yet.** The repository is private until the OSS launch. The
  footer says so instead of linking to a 404.
- **No build step** for the site or the product console.
- **No tracking, cookies, external fonts, or CDN dependencies.**
- Keep the product console (`benchy/web/`) separate; this site does not import
  its JavaScript or styles.

## Checks

```bash
# every internal link resolves
python3 - <<'PY'
import re, pathlib
root = pathlib.Path("website")
bad = []
for page in root.rglob("*.html"):
    text = page.read_text()
    for href in re.findall(r'(?:href|src)="([^"]+)"', text):
        if href.startswith(("http", "#", "mailto:", "data:")):
            continue
        target = (page.parent / href.split("#")[0]).resolve()
        if not target.exists():
            bad.append(f"{page}: {href}")
print("broken:", bad)
PY

# verify the shipped bundle
.venv/bin/benchy verify website/demo/bundle --json
```
