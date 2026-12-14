# Development, tests and publishing

## Layout

| File / directory | Purpose |
| --- | --- |
| `dem_to_atak.py` | Public DEM conversion, update and resume CLI. |
| `canopy.py` | Split manifest, LAS processing, canopy selection and staged companion publication. |
| `canopy_mesh.py` | Indexed textured tetrahedra, spatial hierarchy and 3TZ encoding. |
| `canopy_obj.py` | Streaming Wavefront model and georeferenced TAK ZIP placement. |
| `cloud_zoom.py` | Geographic sample spacing and area-weighted zoom selection. |
| `source_prep.py` | Discovery, download, cached cloud summaries, staged preparation and PDAL rasterization. |
| `source_catalog.py` | Native source records, raster inspection, projected grid extents and prepared raster views. |
| `source_reference.py` | Header interpretation, height evidence and legacy unit handling. |
| `usgs_metadata.py` | USGS catalog, exact product folders, metadata cache and FGDC XML. |
| `elevation_resolution.py` | Reconcile file, product, survey and explicit height evidence. |
| `input_diagnostics.py` | Report multiple failing inputs by survey with their original list positions. |
| `ground_check.py` | Compare bounded class 2 samples against verified overlapping bare-earth DEMs. |
| `terrain_core.py` | Numerical sampling, coordinate transforms and native PNG encoding. |
| `sqlite_io.py` | Consistent VFS connections and interrupted-journal recovery. |
| `check_output.py` | Standard-library-only destination write/locking probe. |
| `pack_terrain.py` | Lower-level native PNG validation/packing and closed-database inspection. |
| `tests/` | Numerical, mixed-CRS, update/resume, parallel, VFS and regression tests. |
| `tools/` | Environment checker, pinned test-grid fetcher and optional PowerShell TIFF downloader. |
| `docs/` | Network storage, format, development and validation notes. |

Use the Ubuntu environment in the root README. There is no pip GDAL build,
custom SQLite extension, mandatory Docker image or large bundled dataset.
The Python code requires Python 3.10+ and pyproj 3.6+; the documented setup
pins pyproj 3.7.1 for Ubuntu 22.04/24.04 consistency. Do not upgrade a working
conversion environment mid-job.

## Source preparation

`acquire` retains the first list position, URL and local path. A survey directory is a hint only. `identify` builds a source record for each native file. The metadata holds the native elevation interpretation, evidence for each decision, any defaulted fields, band encoding and cloud grid geometry. The file fingerprint describes the sampled view. A cloud's native Z units can differ from its normalized raster units.

For new cropped builds, `preflight_inputs` removes nonintersecting padded footprints and checks operations before gridding clouds. `materialize` shares each native record across split-mode passes. Final planning checks the actual raster views, since writing a GeoTIFF can change the CRS representation. Updates keep moved inputs until the previous coverage is cleared. Resumes reopen saved raster fingerprints without downloading or inspecting raw cloud headers.

The header cache stores evidence independently of the command's fallback settings. Bump its schema key when changing the evidence collected. Keep the raster cache and saved job interpretation versioned when changing numerical rules. Alpha 10 records the map projection, height reference, unit scale, band encoding, and original evidence in a frozen per-file resolution. Both split rasters share the original LAS/LAZ resolution. The raster stores elevations in meters. The canopy converts raw lidar returns with the saved resolution and uses the same terrain sampler for ground. Cache keys include the numerical interpretation, independently of list positions and other provenance. The split raster stores the checksum of its class manifest. Jobs save the manifest and the checksum of any roof index.

New resumes verify the registered files and reopen the saved PROJ pipelines using grids with the original checksums. Jobs created by older releases keep their original interpretation and cache format. `test_frozen_resolution.py` covers split heights, cache consistency, provenance-only updates, and resuming through a metadata refresh.

The offline fixtures in `tests/fixtures/metadata` cover nine OPR crops, six public lidar headers and two synthetic lidar cases. Two older lidar headers lack reliable map information and must stop. `tests/test_survey_metadata.py` covers ambiguous surveys, offline reuse, XML selection, scaled integer samples, masking and resume. The sampler masks raw NoData before applying band scale, offset and the unit conversion.

The compressed catalog in `data/WESM.csv.gz` is a gzip copy of the official USGS WESM CSV. To refresh the bundled data, validate the entire table and check all fixture matches before replacing it. Regenerate the source checksums after changes.

Preflight collects header, cloud size and transformation problems before rasterization. If the operation cannot cover the union of clipped footprints, preflight tests the individual contributing footprints before suggesting separate builds. The sparse ground check compares matching samples after both sources are converted to HAE. It reports discrepancies without altering metadata resolution or terrain sampling.

## Split exports

The saved split format is the default on resume. An explicit format request does not change the frozen job signature. Workers select vegetation once per block and share a single mesh between the requested encodings. The parent consumes bounded batches in order. The 3TZ directory and spatial index still grow with the number of models. Both writers stage files beside the SQLite and publish only after checking the sources. Writer failures are isolated. Input failures and marker limits stop the entire pass.

## Run tests

Install the optional split dependencies from the README for real split-cloud tests.

Put the PDAL CLI on PATH to include the LAS and LAZ integration tests. The download tests use simulated HTTP responses and run without PDAL.

From the project root, fetch the two small legacy grid fixtures (about
5.7 MiB), then run the suite:

```bash
python tools/download_test_grids.py
python -m unittest discover -s tests -v
```

The two real NAD83(2011) regression tests are skipped unless their additional
grids are available. To include them, fetch all five grids (about 93 MiB
total) and repeat:

```bash
python tools/download_test_grids.py --nad83-2011
python -m unittest discover -s tests -v
```

All downloaded fixtures are checksum-verified and ignored by Git. To reuse
an existing local directory containing all required grids:

```bash
ATAK_TEST_GRIDS="$HOME/.cache/atak-terrain/proj_grids" python -m unittest discover -s tests -v
```

Tests without those grids still run; grid-dependent cases report a skip.
The full suite is intentionally exercised before a release. Tests generate
small raster/database fixtures in temporary directories; they do not process
your registered terrain collection.

The fixture downloader accepts `--destination PATH` to choose another cache,
`--nad83-2011` to include the three larger regression grids, and `-h`/`--help`.
For example:

```bash
python tools/download_test_grids.py --destination /tmp/atak-test-grids --nad83-2011
ATAK_TEST_GRIDS=/tmp/atak-test-grids python -m unittest discover -s tests -v
```

## Useful checks

```bash
python tools/check_environment.py
python dem_to_atak.py --help
python dem_to_atak.py --version
python check_output.py /tmp/atak-output-check --verbose
```

`check_environment.py` checks the current interpreter, imports GDAL/NumPy/
pyproj, reports their versions plus runtime PROJ/SQLite, and verifies the
required CRS API exists. It takes no positional arguments; `--help` displays
its purpose. It does not certify a particular source datum or network mount.

The destination probe's complete CLI is:

| Argument / flag | Default | Purpose and example |
| --- | --- | --- |
| `folder` | Required | Probe the intended directory: `python check_output.py /mnt/atak/output`. |
| `--sqlite-vfs` | `default` | Match the converter lock protocol: `--sqlite-vfs unix-dotfile`. |
| `--verbose` | Off | Print each stage to locate a failure: `--verbose`. |
| `-h`, `--help` | — | `python check_output.py --help`. |

## Closed-file inspection / low-level packer

After all conversion/viewer connections have closed:

```bash
python pack_terrain.py inspect Terrain.sqlite
```

This runs a full SQLite integrity check, counts stored tiles, checks the first
three native PNGs and prints metadata. It can be slow on a multi-gigabyte NAS
file and does not inspect every elevation sample. Do not run it against a
live output using a different lock protocol. `--plan` or the conversion's
own progress messages are the supported way to inspect an ongoing plan.

The developer-only packing path consumes already encoded `z/x/y.png` terrain
tiles plus `config.json`; it does not turn imagery/GeoTIFFs into elevations:

```bash
python pack_terrain.py pack encoded_tiles Packed.sqlite --title "Prepared terrain"
```

Packing refuses an existing output. The `pack` subcommand takes
`tile_directory`, `output_sqlite`, and optional `--title` (default: tile config
title, then output filename stem). The `inspect` subcommand takes `database`
and has no additional flags. Root/subcommand `-h`/`--help` are available, e.g.
`python pack_terrain.py pack --help`. Ordinary users should use the main DEM
converter, which retains the source history needed for incremental updates.

## Contributing

For a bug report, include the converter version, output of the environment
checker, relevant command/options, source CRS/vertical reference/units and a
short error log. If a sampling report was generated, its small JSON file is
usually more useful than an entire TIFF collection. Remove private paths, coordinates, tile names and source URLs before posting. A small reproducible source crop is welcome when
licensing permits it; do not commit large terrain outputs.

Changes to sampling or the native format should preserve numerical regression
tests and serial/parallel output equality. Changes to persistent state must
account for older checkpoints. When a public flag/default changes, update
the flag table in `docs/USAGE.md` and the release notes.
