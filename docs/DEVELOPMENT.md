# Development, tests and publishing

## Layout

| File / directory | Purpose |
| --- | --- |
| `dem_to_atak.py` | Public DEM conversion, update and resume CLI. |
| `canopy.py` | Split manifest, LAS processing, canopy selection and staged companion publication. |
| `canopy_mesh.py` | Indexed textured tetrahedra, spatial hierarchy and 3TZ encoding. |
| `cloud_zoom.py` | Geographic sample spacing and area-weighted zoom selection. |
| `source_prep.py` | USGS HTTPS download cache and optional PDAL cloud rasterization. |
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
usually more useful than an entire TIFF collection. Review local paths and
coordinates before posting. A small reproducible source crop is welcome when
licensing permits it; do not commit large terrain outputs.

Changes to sampling or the native format should preserve numerical regression
tests and serial/parallel output equality. Changes to persistent state must
account for older checkpoints. When a public flag/default changes, update
the README's flag table and the release notes.

## Publish the prepared tree

Create your GitHub repository, then add the contents of this release folder
as its root. Include `.github/` and `.gitignore`. DEMs, SQLite outputs, grid
binaries and credentials are excluded by the supplied ignore rules; the
prepared archive contains none of those files. Keep the README, MIT license,
notices, tests and tooling together.

For a local Git workflow, from this folder:

```bash
sudo apt install git
git init -b main
git add .
git status
git commit -m "Release ATAK Lidar Converter 1.5.0"
git tag v1.5.0
```

Then connect/push to the repository you created using your usual Git/GitHub
workflow. No remote has been created or published by preparing this archive.
The included workflow tests stock Ubuntu 22.04/24.04 apt bindings, avoiding
`actions/setup-python` because a separate Python could hide those bindings.
