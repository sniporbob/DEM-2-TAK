# Changelog

## 1.5.0 — Public release preparation

- Use stable script/module names, with versioned release folders and `--version`.
- New projects default to NAVD88 heights in metres, geographic zooms 8–16,
  output-filename labels, up to four workers, 256 MiB cache per worker, and
  250-tile/30-second checkpoints. Saved settings still inherit on resume/update.
- Use a local XDG/user grid cache by default; download grids separately instead
  of bundling large data files in the source repository.
- Add fresh Ubuntu setup, complete flag/examples reference, vertical-datum
  explanation, ATAK import, source/size guidance, and CIFS/locking recovery.
- Keep tests in `tests/`, add dependency/fixture helpers and a GitHub Actions
  workflow, MIT licensing, notices, and data/credential ignore rules.
- Remove synthetic/demo outputs, old version copies, private NAS launchers,
  original diagnostic paths and large sample/data binaries from the public tree.
- Retain V1.4.4's numerical sampler, native terrain encoder, incremental source
  registry, frozen checkpoints and explicit SQLite VFS support.

## 1.4.4 — Confirmed end-to-end terrain conversion

- Fix the reproduced NADCON5 biquadratic convergence false alarm by checking
  the actual inverse sampling-position update for that known method.
- Preserve source pixel values, height transformations and the 2 cm sampling
  iteration limit. Genuine errors retain diagnostic JSON reports.

## Earlier development

- 1.4.3: detailed sampling error reports.
- 1.4.2: sparse native-block reads, weighted batches, timed checkpoints and
  clearer worker progress.
- 1.4.1: `unix-dotfile` locking and interrupted-journal recovery support.
- 1.4: spawned compute workers and CIFS output checks.
- 1.3: incremental additions/replacements and frozen update/resume jobs.
- 1.2: initial resumable source registry. Complete older jobs before migration.

Old development archives and generated terrain are not part of this repository.
