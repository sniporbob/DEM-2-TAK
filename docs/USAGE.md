# DEM-2-TAK usage reference

The [README](../README.md) walks through setup, choosing a route, building the files, and importing them into ATAK.

## Virtual environment setup

Run these commands from the project folder on Ubuntu 22.04 or 24.04.

```bash
sudo apt update
sudo apt install python3-gdal python3-numpy python3-venv ca-certificates
/usr/bin/python3 -m venv --system-site-packages .venv
source .venv/bin/activate
python -m pip install --only-binary=:all: -r requirements.txt
python tools/check_environment.py
```

The virtual environment can access GDAL and NumPy from apt. Activate it in each new terminal if you use this setup. If apt cannot find the dependencies, enable Ubuntu’s Universe repository. Install `gdal-bin` separately if you want `gdalinfo`.

For LAS/LAZ, run `bash tools/install_pdal.sh` after installing `curl`, `bzip2`, and `ca-certificates` with apt. The helper can reuse PDAL or install the tested conda-forge build of PDAL 2.10.2 under `$HOME/pdal-cli`. It links to the active virtual environment or `$HOME/.local/bin`. The converter can find the latter even when the directory is outside PATH.

For split mode, also install `python3-scipy` with apt and run `python -m pip install --only-binary=:all: -r requirements-split.txt` in the virtual environment.

## Height settings

Check source metadata before conversion. The defaults describe NAVD88 heights in meters. WGS84 ellipsoidal heights in meters are written to the output. ATAK can show a different value when displaying MSL.

| Source height reference | Flag |
| --- | --- |
| NAVD88 | `--vertical-crs EPSG:5703` |
| EGM96 | `--vertical-crs EPSG:5773` |
| Heights above the source CRS’s ellipsoid | `--vertical-crs HAE` |

Use `--height-units feet` for international feet or `--height-units us-survey-feet` for US survey feet. TIFF elevations must match that setting. LAS/LAZ inputs require a projected horizontal CRS. The converter normalizes tagged point heights to the job’s units and rejects a conflicting tagged vertical datum. For an untagged vertical CRS, supply the input datum and units from the source metadata. Non-meter XY with untagged Z requires explicit height units.

Use `--download-grids` to fetch missing supported datum grids. Grids are stored in `~/.cache/atak-terrain/proj_grids` by default, or under `$XDG_CACHE_HOME`. Once sources and required grids are available locally, builds can run offline.

## Downloads and cache

The downloader accepts direct HTTPS TIFF/LAS/LAZ URLs on supported USGS and National Map domains and the `prd-tnm` and `usgs-lidar-public` S3 buckets. For other sources, download locally and pass the resulting files. A [Windows PowerShell downloader](../tools/README.md#windows-powershell-tiff-url-list-downloader) is available for TIFF lists.

The default cache is `.dem2tak` beside the SQLite. Use a persistent `--cache-dir` outside the input tree. Completed downloads are reused by URL. When the server provides matching strong ETags and valid byte ranges, partial downloads can resume. A plan can download and rasterize missing sources. Cropping limits the output area and may still require full input files.

At most four workers run by default, with five seconds between starts. Rockyweb and other supported hosts can use all available workers. After an HTTP 429, the downloader pauses new requests and logs the earliest time they can start. It keeps retrying until the server accepts the request or you stop the job. The automatic cooldown doubles from 30 seconds up to five minutes and honors longer server `Retry-After` values. A successful download start resets the next cooldown to 30 seconds. Use `--download-workers 1` for serial downloads or increase `--download-start-interval` to space attempts further apart.

## Cloud inputs and zoom

Clouds default to surface mode. In all modes, a folder or text list can contain both LAS/LAZ and elevation TIFFs. Valid lidar elevations take priority over TIFFs regardless of input order. Ground mode grids class 2 returns. Surface mode uses the highest retained returns. Each mode samples the TIFF wherever its gridded lidar elevation is missing. Supply sources with compatible datums and units.

The finest zoom defaults to 16 for raster-only jobs. For LAS/LAZ, auto zoom uses the retained return spacing, the cloud raster cell size and the latitude. Older cached rasters may need one pass to count returns. Override the choice with `--max-zoom 17` or another integer. Each extra zoom can roughly quadruple the number of finest-level tiles. The point spacing estimate and height encoding precision do not establish survey accuracy.

Allow space for downloaded sources, cached GeoTIFFs, the final output, and SQLite journals. `--plan` reports candidate tiles. On low-memory machines, try `--workers 1 --gdal-cache-mb 64` and `--cloud-workers 1`. The GDAL cache setting is per worker. [Storage benchmarks](VALIDATION.md) and [NAS setup](CIFS.md) are documented separately.

## Surface cleanup

Use `--despike 12` to lower narrow peaks more than 12 meters above the local reference in a surface job. The filter may also remove genuine thin features such as poles or tree tips. Build a small comparison first. Surface terrain stores one height per horizontal position, so roofs and canopy affect elevation readings.

## Split mode

Split mode grids non-withheld class 2 lidar returns to build the ground surface. Wherever that surface has no valid elevation, including gaps within a cloud footprint, it uses a supplied bare-earth DEM if available. The SQLite overlays non-withheld class 6 building heights on that ground. Vegetation inference measures height above the same ground surface. The companion contains one opaque green tetrahedron per selected return and defaults to 3TZ. Bridge decks are excluded from the building raster.

Add `--infer-roofs` to try recovering unclassified roofs. It looks for connected planar patches among class 1 returns above nearby class 2 ground in the same LAS/LAZ file. It preserves existing labels. Accepted roof returns go into the SQLite and are excluded from vegetation inference. The detector can miss small, sparse, curved, or tile-edge roofs. Other planar objects can resemble roofs, so check a small crop first. The extra pass loads one cloud per raster worker and can temporarily write an uncompressed LAS in the cache. Reduce `--cloud-workers` if memory or disk space is limited. Use a new output filename to enable inference on a previously built area.

| `--vegetation` | Selection per input file |
| --- | --- |
| `auto` | Use vegetation classes 3–5 when present. Otherwise infer from unclassified returns. |
| `classified` | Use vegetation classes 3–5 only. |
| `infer` | Include labeled vegetation and infer additional vegetation. |

Inference can pick up wires or other objects and miss some trees. `--canopy-max-height` limits the height above local ground for inferred points. If no vegetation is selected, the converter writes only the SQLite.

Try the included public sample with a roughly 120 m crop. It downloads the full source files. The 28 m cutoff is specific to the trial and removes known wires along with any inferred vegetation above the cutoff.

```bash
python3 dem_to_atak.py tools/Knoxville_Hybrid.txt Knoxville.sqlite --cloud split \
  --bbox -83.92057 35.95772 -83.91921 35.95882 --canopy-max-height 28 --download-grids
```

Import both files. Look near latitude 35.958435, longitude −83.919757. For a surface-only trial, use `tools/Knoxville_LPC.txt` with the surface command from the README.

For 3TZ, budget about 160 MiB per million selected returns plus archive overhead. A plan shows an upper estimate based on full inputs, so cropped output can be much smaller. Set `TMPDIR` to a writable disk with room for temporary point data. A marker cap via `--canopy-limit` stops the export when it exceeds the limit. Increase the cap and resume if you want to complete that export.

Canopy export uses `--workers` to read multiple cloud files and process spatial blocks in parallel. One process writes the companion. More workers can keep more files' temporary point data in `TMPDIR` and use more memory. You can change `--workers` when resuming an unfinished canopy export.

### OBJ vegetation for TAKX

Add `--canopy-format obj` to a new split job. To export OBJ from a completed split SQLite, use the original input path and run with `--resume`. Keep the original lidar and cached rasters available.

```bash
python3 dem_to_atak.py tools/Knoxville_Hybrid.txt Knoxville.sqlite --resume --canopy-format obj
```

Use TAKX **3D Model Import** on `Knoxville_vegetation_obj.zip`. This one ZIP contains the full vegetation OBJ, its material and texture, and the absolute placement in the ZIP comment. Keep it intact and import the terrain SQLite as usual. TAKX loads the OBJ as one model. Large exports can require more memory, and the ZIP writer caps the uncompressed OBJ at about 2 GiB. Use a smaller crop if the model is too large.

## Resume and update

Wait for the shell prompt after Ctrl+C. Repeat the original conversion command with `--resume` once the SQLite exists. Keep the same input and output paths, datum settings, cached rasters, grid files, and SQLite VFS. Split mode retries an incomplete vegetation export from the start while keeping completed terrain.

Use `--update` to extend a completed terrain-only database with new TIFFs.

```bash
python3 dem_to_atak.py new_DEMs Ground.sqlite --update --download-grids
```

For a cloud update, repeat the original cloud mode and raster settings. Keep all registered TIFFs and sidecars at their original paths, including cloud rasters in the cache. Back up the completed database before updating. A replaced source uses the same path. Removing an item from a list leaves its existing coverage registered. A fixed `--bbox` can expand, and zoom or datum changes require a new database. Split pairs require a fresh build when inputs change.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `No module named osgeo` | Install the matching apt GDAL bindings and run `python3 tools/check_environment.py` with the interpreter you use for conversion. |
| PDAL missing | Run `bash tools/install_pdal.sh`, or set `--pdal /absolute/path/to/pdal`. |
| Missing PROJ grids | Add `--download-grids` to the build command. Keep grids on a local path without colons. |
| Readonly or locked SQLite on a share | Use a kernel CIFS mount and probe it with `check_output.py`. See [CIFS and recovery](CIFS.md). |
| Input fingerprint changed | Restore the original sources and environment to resume. Use `--update` for supported changes after the job finishes. |
| Sampling convergence error | The converter can save a `*.sampling-error-*.json` report beside the SQLite. Include it when reporting the issue. |

## Command-line reference

`python3 dem_to_atak.py INPUT OUTPUT.sqlite [OPTIONS]`

The defaults below apply to new jobs. Resume and update inherit stored database settings.

| Argument / flag | New-job default | Purpose | Example use |
| --- | --- | --- | --- |
| `INPUT` | Required | Folder, single raster/cloud, or UTF-8 list of paths or USGS HTTPS URLs. | `python dem_to_atak.py data Terrain.sqlite` |
| `OUTPUT` | Required | New terrain SQLite path. Existing outputs require resume or update. | `python dem_to_atak.py data /mnt/atak/output/Terrain.sqlite` |
| `-h`, `--help` | — | Show built-in usage. | `python dem_to_atak.py --help` |
| `--version` | — | Print the converter version and exit. | `python dem_to_atak.py --version` |
| `--cloud` | Surface for clouds | Choose ground, surface, or split mode. All three use available TIFFs to fill lidar gaps. | `--cloud ground` |
| `--infer-roofs` | Off | Split mode. Infer roofs from supported planar class 1 returns above local class 2 ground. | `--cloud split --infer-roofs` |
| `--vegetation` | `auto` | Split selection by file. Choose `auto`, `classified` or `infer`. | `--cloud split --vegetation classified` |
| `--canopy-radius` | 0.54 m | Split pyramid center-to-vertex distance, 0.01–10 meters. | `--cloud split --canopy-radius 0.4` |
| `--canopy-format` | `3tz` | Split vegetation format. Choose `3tz` or a georeferenced `obj` model ZIP. Resume uses the original choice unless overridden. | `--cloud split --canopy-format obj` |
| `--canopy-max-height` | Unlimited | Maximum inferred height above local ground in meters. Labeled points are unaffected. | `--cloud split --canopy-max-height 28` |
| `--canopy-limit` | 0 (unlimited) | Abort export above this marker count. Increase on resume. | `--cloud split --canopy-limit 5000000` |
| `--despike` | Off | Lower narrow surface peaks exceeding a local difference in meters. May remove real objects. | `--despike 12` |
| `--resolution` | `0.5` | Cloud raster cell spacing in meters. | `--resolution 1` |
| `--window-size` | 3, or 1 for split roofs | PDAL fallback distance in cells, 0–16. | `--window-size 0` |
| `--pdal` | `pdal` on PATH | Path to the PDAL CLI required for LAS/LAZ inputs. | `--pdal "$HOME/pdal-cli/bin/pdal"` |
| `--cache-dir` | `.dem2tak` beside output | Persistent downloads and cloud rasters. | `--cache-dir /mnt/TAK/cache` |
| `--download-start-interval` | `5` seconds | Minimum time between file starts, including retries. Zero disables start spacing. | `--download-start-interval 15` |
| `--download-workers` | `4` | Concurrent file downloads, 1–32. | `--download-workers 8` |
| `--cloud-workers` | `2` | Concurrent PDAL processes, 1–32. | `--cloud-workers 1` |
| `--vertical-crs` | `EPSG:5703` | Select `EPSG:5703` (NAVD88), `EPSG:5773` (EGM96), or `HAE` to match the input. | `--vertical-crs HAE` |
| `--height-units` | `meters` | Set input units to `meters`, `feet` (international foot), or `us-survey-feet`. Output is always meters. | `--height-units us-survey-feet` |
| `--title` | Output filename stem | Dataset/provider label used in ATAK. Inherited on resume/update. | `--title "East Tennessee lidar"` |
| `--bbox WEST SOUTH EAST NORTH` | Source-footprint union | Crop in geographic longitude/latitude degrees, regardless of source projection. Updates may expand but cannot shrink it. | `--bbox -84.1 35.9 -83.8 36.1` |
| `--min-zoom` | `8` | Lowest stored geographic tile zoom. Allowed range is 0–22, no greater than max zoom. | `--min-zoom 10` |
| `--max-zoom` | `auto` | Use cloud density, 16 for rasters, or saved zoom on update/resume. An integer sets the finest zoom explicitly. | `--max-zoom 17` |
| `--recursive` | Off | Search source subdirectories. Newly downloaded files wait until a later update if a job is frozen. | `--recursive` |
| `--plan` | Off | Prepare/cache inputs, read metadata and count affected candidate tiles without modifying output. Use a new output name, or combine with resume/update for an existing output. | `--update --plan` |
| `--resume` | Off | Continue the frozen unfinished job from its last committed checkpoint. Use the original input argument/path. Can retry a split companion export. | `--resume` |
| `--update` | Off | Add or replace inputs in a completed terrain-only database. | `--update` |
| `--workers N` | Up to 4, with one CPU reserved | Terrain and canopy compute processes, 1–256. More workers also use more RAM and concurrent I/O. | `--workers 8` |
| `--gdal-cache-mb N` | `256` | GDAL raster-block cache **per worker** in MiB. Use a positive integer. Does not include all process memory. | `--gdal-cache-mb 512` |
| `--open-files N` | `4` | Maximum cached source raster handles per worker. Use a positive integer. | `--open-files 8` |
| `--batch-size N` | `8` | Maximum tiles/source-contribution work budget per task. Heavy coarse tiles run individually. Positive integer. | `--batch-size 4` |
| `--prefetch-factor N` | `4` | Bound queued batches to workers × this value. Higher values can keep workers busy behind slow ordered tasks but buffer more results. | `--prefetch-factor 8` |
| `--commit-every N` | `250` | Checkpoint after this many completed candidate tiles; positive integer. Empty candidates also count. | `--commit-every 100` |
| `--checkpoint-seconds N` | `30` | Also checkpoint a completed prefix after this interval. `0` disables the timer. It cannot save an unfinished tile. | `--checkpoint-seconds 15` |
| `--stop-after N` | `0` (finish) | Pause cleanly after N new candidate tiles in this invocation. Continue with resume. | `--stop-after 1000` |
| `--tile-limit N` | `0` (no cap) | Refuse a conversion/update whose total affected candidate count exceeds N. Nonnegative integer. | `--tile-limit 100000` |
| `--grids-dir PATH` | Local user cache | Directory for PROJ transformation grids. Keep it outside colon-containing GVFS paths. | `--grids-dir "$HOME/.cache/atak-terrain/proj_grids"` |
| `--download-grids` | Off | Fetch missing supported open-license grids before conversion. Omit for an entirely offline run once cached. | `--download-grids` |
| `--sqlite-vfs MODE` | `default` | Use `default` normally. Use `unix-dotfile` on a Unix NAS mount that passes its matching probe. See CIFS guide. | `--sqlite-vfs unix-dotfile` |

See [development and tests](DEVELOPMENT.md), [format](FORMAT.md), and the [changelog](../CHANGELOG.md).
