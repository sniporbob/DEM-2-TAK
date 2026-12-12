# Changelog

## 1.7.0

- Add `--canopy-format obj` for georeferenced vegetation meshes packaged for TAKX 3D model import. Existing split jobs can export OBJ on resume.
- Add opt-in split-mode roof inference from connected planar class 1 returns. Route inferred roof returns into the SQLite and exclude them from the vegetation 3TZ.
- Prefer lidar elevations in all modes. Mixed folders and lists use TIFFs to fill lidar gaps. In split mode, class 6 roofs overlay class 2 lidar ground, and canopy inference uses the same ground priority as the terrain. To apply the change to an older split pair, build to a new output filename.
- Read the LAS/LAZ coordinate system from PDAL's reader metadata when the summary omits it. Use the tagged vertical units when combining lidar with elevation TIFFs.
- Register local transformation grids before measuring source footprints. Resume older jobs with their saved footprints when the source files and native georeferencing still match.

## 1.6.0-rc10

- Use `--workers` to process canopy source files and spatial blocks in parallel, including vegetation selection and mesh generation. Write the indexed 3TZ in source and block order.

## 1.6.0-rc9

- Keep the configured worker count for all download hosts, including Rockyweb.
- Retry HTTP 429s automatically with a shared cooldown that grows from 30 seconds to five minutes. Honor longer server retry hints and reset the backoff when a download starts successfully.

## 1.6.0-rc8

- Reorganize the README around conversion routes and move detailed options to the usage reference.

## 1.6.0-rc7

- Serialize downloads from rockyweb.usgs.gov while allowing other hosts to overlap. Show elapsed time, filename and attempt for each start and throttle response.

## 1.6.0-rc6

- Stagger file request starts, share HTTP 429 cooldowns across download workers, and fall back to a single active transfer after repeated throttling.

## 1.6.0-rc5

- Repackage the regular-shell PDAL installer fixes under a fresh filename.

## 1.6.0-rc4

- Clarify the Ubuntu point-cloud prerequisites and add `tools/install_pdal.sh` to install or locate PDAL for a regular shell or an active virtual environment.

- Add optional split mode. Bake class 6 roof heights over a supplied DEM or class 2 ground. Write a matching indexed 3TZ with one opaque green tetrahedron per selected vegetation return.
- Prefer class 3/4/5 labels. Offer per-source inference, a local height ceiling, configurable marker radius and a marker-count limit. Keep the original point positions without thinning.
- Report class counts and a size estimate during planning. Resume interrupted companion exports using the frozen job settings. Require separate rebuilds for split pairs.

## 1.6.0-rc3

- Automatically choose the maximum zoom for new LAS/LAZ jobs from retained return density, raster spacing and latitude. Support an explicit numeric override or `--max-zoom auto`.
- Keep zoom 16 for raster-only builds and preserve the stored zoom on resume/update. Report the decision before planning tiles.
- Cache return counts alongside cloud rasters. Backfill older caches on demand without modifying registered TIFFs or SQLite fingerprints.

## 1.6.0-rc2

- Add optional `--despike METERS` for LAS/LAZ surface rasters. Preserve unfiltered behavior and cache keys by default.
- Document limits of height grids and the Knoxville spike investigation. A user confirmed successful phone import of the rc1 surface sample.

## 1.6.0-rc1

- Accept USGS HTTPS lists alongside existing local inputs. Cache completed downloads and resume validated byte ranges.
- Grid LAS/LAZ with the optional PDAL CLI, in surface mode by default or explicit ground mode. Allow a DEM fallback. Convert tagged units, report density and valid coverage, and cache immutable TIFFs.
- Retain frozen raster snapshots on resume. Replace the original cloud footprint on update. The terrain sampler, encoder and database format are unchanged.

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
