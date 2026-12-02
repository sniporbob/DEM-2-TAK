# Validation and reported results

## Completed field workflow

The initial development workflow was verified by a user with ATAK **5.6.0**
and USGS terrain covering Tennessee/East Tennessee. The final V1.4.4 run used
347 source TIFFs, reported as approximately **108 GB**, and produced an
approximately **34 GB** SQLite at a final reported **36.8 tiles/s**. The user
confirmed the file loaded into ATAK and behaved as intended.

The conversion ran on Ubuntu 22.04 with 16 available CPUs, 64 GB RAM and 15
workers, using a kernel CIFS mount to a TrueNAS VM backed by eight HDDs. The
confirmed environment included GDAL 3.4.1, NumPy 1.21.5, pyproj 3.7.1 and PROJ
9.5.1. The NAS required the successfully probed `unix-dotfile` VFS.

These figures are user reports, not controlled comparative benchmarks.
Input/output sizes are approximate. Different areas, zooms, source data,
storage/caching, processors and memory limits can change results substantially.
V1.5.0 keeps the numerical sampler/native encoder and changes packaging,
documentation and new-project defaults. It has not separately been field
tested on every ATAK version/device.

## Reproduced NADCON5 regression

A real source, `S1M_n1580e1040_20260414.tif`, exposed a validation false alarm
around z=11/x=1089/y=607. Its maximum datum round-trip discrepancy was
0.0851960278 m, but the source sampling-position update was below 0.000001 m.
The problem was reproduced under PROJ 9.5.1 and 9.6.0. V1.4.4 corrected the
validation test without changing the heights.

All eight reported HAE/source samples matched exactly when resampled from a
600×400 crop of the actual public USGS TIFF. A genuine V1.4.3 failure on that
crop was resumed through completion using V1.4.4; all 33 native terrain PNGs
matched the historical two-pass calculation, and SQLite integrity passed.
The baseline V1.4.4 suite passed 90 tests, including real grid regression,
mixed CRSs, serial/parallel equality, update/resume and locking/recovery.

## Public-release checks

V1.5.0 adds coverage for new defaults and preservation of explicitly saved
legacy settings, public CLI/documentation consistency, and stable filenames.
The current test command and grid-fixture setup are in
[DEVELOPMENT.md](DEVELOPMENT.md). `release_validation.json` records the checks
actually run for the prepared archive. The GitHub Actions workflow is provided
for Ubuntu 22.04 and 24.04; it will run on GitHub once the repository is
published. Configuration of that workflow is not a claim that hosted CI has
already run.
