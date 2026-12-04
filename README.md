# ATAK Lidar Elevation Model Converter

Convert elevation GeoTIFFs into one offline terrain `.sqlite` file for ATAK.

<img src=https://github.com/sniporbob/DEM-2-TAK/blob/main/Readme_Images/DTEDL2vs1mDEM.png>

Designed around USGS 3DEP bare-earth DEMs, including the 1-metre UTM and
Conus Albers sources used in Tennessee. Each TIFF keeps its own horizontal
coordinate system: mixed UTM zones and diagonal tile boundaries do not need
separate mosaics or a giant VRT.

The output contains **elevation**, not imagery, using TAK Terrain-RGB tiles
with WGS84 ellipsoidal heights. It was successfully imported as offline
terrain in **ATAK 5.6.0**. DSM Manager is not required. This is an independent
community tool; compatibility with other TAK versions or plugins is not yet
confirmed but is fully expected. Raw LAS/LAZ point clouds must first be made 
into a DEM elsewhere.

Version **1.5.0** uses stable script names.
Check version with `python dem_to_atak.py --version`

## -----COMPATIBILITY ISSUES-----
**KNOWN INCOMPATIBILITY with a specific version of ATAK 5.7.** If you experience
a crash when importing the terrain, upgrade to a later version of ATAK 5.7,
or to a later release of ATAK.

## 1. Install on Ubuntu 22.04 or 24.04
Developed on Ubuntu 22.04. This is almost certainly compatible with other OS's but
that is an exercise left to the user.

Start in a local copy of the downloaded/cloned project folder. Keep the code
and virtual environment local; large TIFFs and the SQLite can live on a NAS.
Install **prebuilt GDAL and
NumPy with apt**; compiling Python GDAL with pip is unnecessary.

```bash
sudo apt update
sudo apt install python3-gdal python3-numpy python3-venv gdal-bin ca-certificates
/usr/bin/python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt
python tools/check_environment.py
```

The virtual environment deliberately uses `--system-site-packages` so it can
see Ubuntu's GDAL/NumPy bindings. `requirements.txt` installs the pyproj 3.7.1
wheel, which supports Ubuntu 22.04's Python 3.10. Ubuntu 22.04's stock
`python3-pyproj` is too old for this converter. `gdal-bin` provides the optional
`gdalinfo` inspection command. Python's SQLite, multiprocessing and PNG
packaging code need no additional pip packages.

If apt cannot find the packages, enable Ubuntu's Universe repository with
`sudo add-apt-repository universe`, then repeat `sudo apt update` and the
install command. Use Ubuntu's `/usr/bin/python3` when creating the environment,
not a separately installed Python with different GDAL bindings.

For a later terminal session, activate it again:

```bash
source .venv/bin/activate
```

Keep the same Python/GDAL/pyproj environment while resuming or updating a
database. Existing version, pipeline and grid-hash checks can reject changes.

Dependency summary:

| Dependency | Install source | Use |
| --- | --- | --- |
| Python 3.10+ | Ubuntu Python | Run the converter and standard-library SQLite/multiprocessing code. |
| GDAL Python bindings | `apt install python3-gdal` | Read georeferenced rasters. |
| NumPy | `apt install python3-numpy` | Elevation array/interpolation operations. |
| Python environment support | `apt install python3-venv` | Create the documented isolated environment. |
| pyproj 3.7.1 | `pip install -r requirements.txt` inside that environment | Coordinate/datum transformations; includes PROJ in the documented wheel. |
| CA certificates | `apt install ca-certificates` | Verify HTTPS grid downloads. |
| GDAL CLI (optional) | `apt install gdal-bin` | Inspect sources with `gdalinfo`. |
| CIFS helper (optional) | `apt install cifs-utils` | Mount an SMB/NAS share. |
| Wget (optional) | `apt install wget` | Download source URLs on Ubuntu. |

## 2. Get source DEMs

Download elevation GeoTIFFs for your area from the
[USGS National Map Download Client](https://apps.nationalmap.gov/downloader/).
For fine ground relief, choose an available **1-meter DEM**, not an imagery
layer or a raw lidar point cloud. USGS bare-earth DEMs describe the ground;
they do not supply tree-canopy or building-roof heights.

USGS can supply a text file with a list of all chosen geotiff URLs.
USGS recommends uGet to download the files. There is an included powershell
script for Windows if you prefer to not install uGet. The
PowerShell URL-list downloader is included in
[`tools/`](tools/README.md).

For the URL list on Ubuntu, Wget provides a basic resumable
download path:

```bash
sudo apt install wget
wget --continue --input-file=urls.txt --directory-prefix=data
```

Place `.tif`/`.tiff` files in a directory such as `data/`. The converter also
accepts one TIFF/VRT or a UTF-8 `.txt` list of **local filenames**, one per
line. Relative filenames are resolved against the list's directory; omit
quotes around individual lines. This list is different from a list of URLs.

Inspect a source without modifying it:

```bash
gdalinfo data/example.tif
```

Horizontal coordinates are read from each file automatically. Elevation
units and the **vertical datum** must match the settings described below.

## 3. Convert

For ordinary **CONUS USGS DEMs with NAVD88 heights in meters**, defaults are
enough. First count candidate tiles without creating the output:

```bash
python dem_to_atak.py data East_TN.sqlite --plan
```

Then convert, allowing an initial download of required datum grids:

```bash
python dem_to_atak.py data East_TN.sqlite --download-grids
```

New-database defaults are NAVD88/meters, zooms **8–16**, a label from the output
filename, up to **4 workers**, **256 MiB of GDAL cache per worker**,
and a checkpoint every **250 candidate tiles or 30 seconds of completed work**.
One process writes SQLite. Caches are not a limit on total RAM;
other process memory is additional.

For a low-memory machine, start with `--workers 1 --gdal-cache-mb 64`.

`--download-grids` fetches missing open-license NOAA/PROJ transformation grids
over HTTPS, then restarts once before writing terrain. They are cached under
`~/.cache/atak-terrain/proj_grids`, or the corresponding `XDG_CACHE_HOME` path.
The required grids depend on the source CRS and area; Conus Albers sources
can require roughly 90 MiB. No large grid binaries are bundled in this repo.
After the grids are present, conversion can run without internet access.
**The finished phone terrain works entirely offline.**

The plan reports metadata and tile counts only. It does not read every DEM
pixel, validate/download datum grids, or predict exact output size/runtime.

## What does `--vertical-crs` mean?

A horizontal CRS describes **where** a point is. A vertical CRS describes
**what zero elevation means**. It is separate from meters versus feet.

| Input height reference | Setting | When to use it |
| --- | --- | --- |
| NAVD88 orthometric heights | `--vertical-crs EPSG:5703` | Default for this USGS CONUS workflow; verify the product metadata. |
| EGM96 orthometric heights | `--vertical-crs EPSG:5773` | Only when source metadata identifies EGM96. Required operations/grids must cover the area. |
| Ellipsoidal heights above the source CRS's ellipsoid | `--vertical-crs HAE` | Only for DEMs already containing ellipsoidal heights. |

NAVD88 is an elevation reference commonly associated with sea-level-based
heights; HAE uses a mathematical ellipsoid. They are **not interchangeable**.
The converter uses PROJ datum/geoid grids to calculate **WGS84 HAE in meters**
for the output. It does not just change the label. `--vertical-crs` always
describes the **input**, never the desired output.

For example, a 300 m NAVD88 elevation in Tennessee can be around 269 m HAE.
The difference varies by location. ATAK may display an MSL value after its
own height-reference conversion, so its displayed value can differ from the
stored HAE. Source and display geoid models can also differ.

The default is a convenience for the documented USGS CONUS use case, not an
automatic detection of every TIFF's vertical datum. Other regions/products
may use a different datum; NGVD29 and local datums are not direct CLI choices.
Verify those sources or convert them to a supported reference first.
All inputs in one job must use the selected vertical datum and height units.

Example for a source in **US survey feet** with NAVD88 heights:

```bash
python dem_to_atak.py data Terrain.sqlite --height-units us-survey-feet --download-grids
```

## All converter arguments and flags

General form: `python dem_to_atak.py INPUT OUTPUT.sqlite [OPTIONS]`.
The examples in the last column are options to append to that base command,
unless a complete command is shown. For resume/update, numerical settings
inherit the saved values; new defaults do not replace an existing job's settings.

| Argument / flag | New-job default | Purpose | Example use |
| --- | --- | --- | --- |
| `INPUT` | Required | TIFF folder, single TIFF/VRT, or UTF-8 local-filename list. | `python dem_to_atak.py data Terrain.sqlite` |
| `OUTPUT` | Required | New terrain SQLite path; existing files require resume/update. | `python dem_to_atak.py data /mnt/atak/output/Terrain.sqlite` |
| `-h`, `--help` | — | Show built-in usage and exit. | `python dem_to_atak.py --help` |
| `--version` | — | Print the converter version and exit. | `python dem_to_atak.py --version` |
| `--vertical-crs` | `EPSG:5703` | Input reference: `EPSG:5703` (NAVD88), `EPSG:5773` (EGM96), or `HAE`. See above. | `--vertical-crs HAE` |
| `--height-units` | `meters` | Input heights: `meters`, `feet` (international foot), or `us-survey-feet`. Output is always meters. | `--height-units us-survey-feet` |
| `--title` | Output filename stem | Dataset/provider label used in ATAK. Inherited on resume/update. | `--title "East Tennessee lidar"` |
| `--bbox WEST SOUTH EAST NORTH` | Source-footprint union | Crop in geographic longitude/latitude degrees, regardless of source projection. Updates may expand but cannot shrink it. | `--bbox -84.1 35.9 -83.8 36.1` |
| `--min-zoom` | `8` | Lowest stored geographic tile zoom. Allowed range is 0–22, no greater than max zoom. | `--min-zoom 10` |
| `--max-zoom` | `16` | Finest stored zoom. Higher values increase storage/work and can oversample the DEM. 16 is the typical limit before oversampling. | `--max-zoom 17` |
| `--recursive` | Off | Search source subdirectories. Newly downloaded files wait until a later update if a job is frozen. | `--recursive` |
| `--plan` | Off | Read metadata and count affected candidate tiles without modifying output. Use a new output name, or combine with resume/update for an existing output. | `--update --plan` |
| `--resume` | Off | Continue the frozen unfinished job from its last committed checkpoint. Use the original input argument/path. A complete job is a no-op. | `--resume` |
| `--update` | Off | Add new TIFFs or replace changed ones at their existing paths; regenerate affected tiles at every stored zoom. Existing output is required. | `--update` |
| `--workers N` | Up to 4; reserve one CPU | Separate compute processes, 1–256. More workers also mean more RAM and concurrent I/O; one SQLite writer remains. | `--workers 8` |
| `--gdal-cache-mb N` | `256` | GDAL raster-block cache **per worker** in MiB; positive integer. Does not include all process memory. | `--gdal-cache-mb 512` |
| `--open-files N` | `4` | Maximum cached source raster handles per worker; positive integer. | `--open-files 8` |
| `--batch-size N` | `8` | Maximum tiles/source-contribution work budget per task; heavy coarse tiles run individually. Positive integer. | `--batch-size 4` |
| `--prefetch-factor N` | `4` | Bound queued batches to workers × this value. Higher values can keep workers busy behind slow ordered tasks but buffer more results. | `--prefetch-factor 8` |
| `--commit-every N` | `250` | Checkpoint after this many completed candidate tiles; positive integer. Empty candidates also count. | `--commit-every 100` |
| `--checkpoint-seconds N` | `30` | Also checkpoint a completed prefix after this interval. `0` disables the timer. It cannot save an unfinished tile. | `--checkpoint-seconds 15` |
| `--stop-after N` | `0` (finish) | Pause cleanly after N new candidate tiles in this invocation. Continue with resume. | `--stop-after 1000` |
| `--tile-limit N` | `0` (no cap) | Refuse a conversion/update whose total affected candidate count exceeds N. Nonnegative integer. | `--tile-limit 100000` |
| `--grids-dir PATH` | Local user cache | Directory for PROJ transformation grids. Keep it outside colon-containing GVFS paths. | `--grids-dir "$HOME/.cache/atak-terrain/proj_grids"` |
| `--download-grids` | Off | Fetch missing supported open-license grids before conversion. Omit for an entirely offline run once cached. | `--download-grids` |
| `--sqlite-vfs MODE` | `default` | SQLite lock protocol: `default` normally; `unix-dotfile` for use with a Unix NAS mount that passes its matching probe. See NAS/CIFS sections below. | `--sqlite-vfs unix-dotfile` |

`--_grids-reloaded` is an internal restart marker hidden from help; do not
set it manually. Exit codes: 0 = completed/planned/cleanly paused/no change;
1 = conversion error; 2 = invalid CLI syntax; 130 = interrupted with Ctrl+C.

## Resume and expand an existing database

Ctrl+C stops computation, rolls back uncommitted writes, and keeps the last
checkpoint. Wait for the shell prompt before opening another writer. Repeat
the original input/output paths with `--resume`:

```bash
python dem_to_atak.py data East_TN.sqlite --resume
```

`--resume` takes priority if `--update` is present, so an earlier `--update`
can remain in a repeated command without admitting extra files mid-job.
Finish a frozen job before starting the next update. Worker/cache/batch/checkpoint settings may change. Heights, label, zooms,
source paths, grid hashes and chosen operations must remain consistent.
Keep the same `--grids-dir` and `--sqlite-vfs` when using non-default values.

To add newly downloaded TIFFs after the job completes:

```bash
python dem_to_atak.py data East_TN.sqlite --update --download-grids
```

Or supply just the new TIFF folder/list; the database retains its original
source registry. New/changed inputs have priority over retained sources,
with fallback where the preferred source has nodata. A replacement must use
the original file path. Removing a file from the input list does not remove
its coverage. Arbitrary source removal/path relocation is not implemented.

**Keep the original TIFFs and their sidecars at their recorded paths.** Updates
need them to rebuild overlapping and boundary tiles. Fingerprints include
paths, sizes, timestamps, raster metadata and dependencies, not full input
hashes. Do not move/edit registered files during an unfinished job. Additional
downloads are ignored by resume and admitted by the next update.

Automatic bounds grow as sources are added. If the original job used a fixed
`--bbox`, explicitly supply a larger containing box to expand it; shrinking
or changing zooms/datum requires a separate rebuild. Do not change an input
folder/list argument's resolved path while resuming an unfinished job.

## Import into ATAK

After conversion exits successfully, copy the **finished `.sqlite`** to an
accessible location on the phone and import it through ATAK's import tools.
For maximum visual impact, preposition the view somewhere with complex elevation
changes before using the import tool. The import should be fairly rapid and obvious!
This is a native terrain/elevation source, not a DTED folder tree or an imagery
MBTiles file. Confirm a known location with Red X/elevation tools and check
the relief in 3D.

ATAK offers **Use in place**, which avoids another full-size copy. Keep the
imported source file available: ATAK will continue reading it from that
location. Move/Copy import behavior and paths can vary. The phone needs no
TIFFs, PROJ grids, Python or converter source files. Keep those on the computer
for future updates; update the .sqlite from the computer, then transfer/reimport the
new complete sqlite.

Allow room for the SQLite and any import copy. The destination filesystem
must support the file size; a FAT32 card cannot hold a 34 GB file. Optionally
compare checksums after a large transfer. A paused update can contain mixed
old/new coverage; you should only distribute a completed generation.

## Store sources/output on a NAS with CIFS

Use a real kernel CIFS mount, not a file-manager path under
`/run/user/.../gvfs/smb-share:...`. A working `touch` command does not establish
that SQLite locking and rollback work. Install the mount helper and mount
your actual server/share (the password is prompted):

```bash
sudo apt install cifs-utils
sudo mkdir -p /mnt/atak
sudo mount -t cifs "//nas.example/TAK" /mnt/atak -o "username=YOUR_NAS_USER,uid=$(id -u),gid=$(id -g),vers=3.1.1,cache=strict"
findmnt -T /mnt/atak
python check_output.py /mnt/atak/output --verbose
```

If the probe reports **database is locked** despite ordinary file writes
working, test directory-based locking:

```bash
python check_output.py /mnt/atak/output --sqlite-vfs unix-dotfile --verbose
python dem_to_atak.py /mnt/atak/DEM /mnt/atak/output/Terrain.sqlite --download-grids --sqlite-vfs unix-dotfile
```

If check_output.py only works with the `--sqlite-vfs unix-dotfile` setting then
you must use use it whenever you run `dem_to_atak.py`. During conversion keep
other database viewers/converters closed; different VFS lock protocols do
not coordinate. After closing, the SQLite is ordinary and ATAK needs no VFS
setting. Journaling/locking stay enabled. The probe tests basic behavior,
not resilience to a server crash or network disconnect.

See **[CIFS and recovery guide](docs/CIFS.md)** for credentials, persistent
mounts, unmatched-quote prompts, readonly errors and stale-lock recovery.

## Storage, speed and limitations

A completed Tennessee run with 347 TIFFs was reported as **108 GB of inputs →
about 34 GB of SQLite**, at a final reported **36.8 tiles/s**, using zooms 8–16,
15 workers on a 16-CPU/64-GB Ubuntu server and a TrueNAS HDD share. The network
utilization for disk reads of tiffs began above 150MB/s. This would max out a gigabit
ethernet connection. The network usage dropped as smaller tiles were generated.
Total processing time was approximately 5 hours.

Output size depends on area, zoom, nodata and terrain complexity. Raising the
maximum zoom by one roughly quadruples finest-level tile counts over the
same area. Around Tennessee, z16 sample spacing is roughly 1.0 × 1.2 m; z17
is roughly half that and oversamples a 1 m DEM. PNG height encoding has a
0.1 m step; this does not create 0.1 m survey accuracy.

The converter avoids a giant mosaic or local output staging file. Allow NAS
space for the output, SQLite journals and any backup; updates may need more
temporary room than their final size increase. Deleted pages can be reused,
so replacing terrain need not shrink the SQLite. No automatic full-size
VACUUM runs after updates.

Low zooms touch many TIFFs and can start slowly. Full-resolution TIFF blocks
are sampled; overviews do not replace the source pixels. Different tiles run
in parallel, while one tile's sources are visited sequentially. Results enter
SQLite in deterministic order. Waiting messages show the current tile/source
and ready-batch count, not the whole pool's progress. Saved counts include
empty candidate tiles; terrain-tile counts exclude them. Printed tiles/s is
the average for that invocation, including startup, not an instantaneous rate.

If CPU is partly idle, inspect network, NAS disk/queue latency, and queued results
before adding workers. More workers can increase contention. A 512 MiB cache
across 15 workers permits 7.5 GiB of block caches **plus** other memory;
these settings are configurable rather than tied to one server's RAM.

## Typical full usage

For a new conversion of USGS NAVD88 DEMs in meters, assume the project is in
`~/atak-lidar-converter/` and use this folder layout:

| Folder | What goes there |
| --- | --- |
| `~/atak-lidar-converter/` | Converter scripts and your existing `.venv/`. |
| `~/atak-lidar-converter/data/` | Downloaded source `.tif`/`.tiff` files. |
| `~/atak-lidar-converter/output/` | The generated terrain `.sqlite`. |
| `~/.cache/atak-terrain/proj_grids/` | Datum grids, downloaded automatically when needed. |
| Phone: `Internal storage/atak/` | A copy of the finished `.sqlite`. |

With the source TIFFs in `data/`, run:

```bash
cd "~/atak-lidar-converter"
source .venv/bin/activate
mkdir -p output
python dem_to_atak.py data output/East_TN.sqlite --plan
python dem_to_atak.py data output/East_TN.sqlite --download-grids --title "East Tennessee lidar"
```

After conversion completes, copy **only `output/East_TN.sqlite`** to
**`Internal storage/atak/East_TN.sqlite`** on the phone. Import that file in
ATAK and select **Use in place** to avoid another full-size copy. Keep it there
after import; the TIFFs, grids and Python files stay on the computer.

## Uninstallation from ATAK

As long as the option to use the .sqlite file in place was selected, simply delete the .sqlite file from the phone. For temporary uninstallation, move the file to a different folder. Note that as soon as ATAK launches and is unable to locate the file in the expected location, it will cease attempting to load it in the future even if you restore it to the original location. The import tool must be used on the file again.

## Troubleshooting and development

| Symptom | Next step |
| --- | --- |
| `No module named osgeo` | Use the apt GDAL bindings with the documented system-site-packages environment; run `python tools/check_environment.py`. |
| `CRS` has no `to_2d` | Install the pinned pyproj wheel in that environment; Ubuntu 22.04's stock pyproj is older. |
| Missing PROJ grids | Run once with `--download-grids`, using a local `--grids-dir`; `--plan` alone does not fetch grids. |
| Grids exist but remain unavailable | Check the actual grid directory and remove `:`/path-list delimiters from its path; use the local cache. |
| Readonly/locked SQLite on a share | Follow the CIFS probe and matching VFS workflow above, rather than just testing file permissions. |
| Configuration/source fingerprint changed | Restore the original environment/files for resume. After completion use `--update` for replacements; use a separate output for changed numerical settings. |
| Sampling convergence error | Use 1.5.0 or 1.4.4+, which fixes the reproduced NADCON5 validation false alarm. Genuine errors still create a small `*.sampling-error-*.json` beside the SQLite; attach it with an issue. It includes paths and sample coordinates. |

No synthetic elevation layer, generated SQLite, large DEM, datum grid binary,
private NAS launcher or credentials are included in this source release.
See [development/tests](docs/DEVELOPMENT.md), [format details](docs/FORMAT.md),
[validation notes](docs/VALIDATION.md), and [changelog](CHANGELOG.md).

Code is provided under the [MIT license](LICENSE). GDAL, NumPy, pyproj, PROJ,
source DEMs and downloaded grid files retain their own licenses/attributions.
See [third-party notices](THIRD_PARTY_NOTICES.md).
