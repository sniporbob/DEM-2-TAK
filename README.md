# DEM-2-TAK

Build offline elevation layers for ATAK from USGS elevation GeoTIFFs or LAS/LAZ point clouds. The converter runs on the computer. Import the finished files onto the phone.

<img src=Readme_Images/DTEDL2vs1mDEM.png>

Trees point clouds can be generated using `split` mode from lidar data:

<img src=Readme_Images/LidarGroundBuildingTrees.png>

## KNOWN ISSUES

There is a bug with a certain version of ATAK 5.7. If ATAK crashes during terrain import, upgrade to a more recent 5.7 build, or use a newer version of ATAK.

## New

In V1.7.0 Alpha 5 - Adding `--canopy-format obj` to a command using `--cloud split` will export 3D models used for vegetation as .obj that can be used with TAKX. For an existing split build, repeat the original build command with `--resume --canopy-format obj` to export vegetation without rebuilding the SQLite. 3TZ remains the default.

In TAKX, use 3D Model Import on each ZIP in the generated *_vegetation_obj folder. Keep each ZIP intact because its comment carries the map position and absolute height.

## 1. Choose what to build

| What you want in ATAK | Use | Files to import |
| --- | --- | --- |
| Bare-earth terrain (used for <a href=https://github.com/sniporbob/TAK-Building-Converter>TAK-Building-Converter</a> | [Ground elevation](#ground-elevation) from a 1-meter DEM or ground-classified LAS/LAZ | SQLite |
| Terrain with roofs and tree canopy baked into elevation | [Surface elevation](#surface-elevation) from LAS/LAZ | SQLite |
| Ground and roofs with vegetation you can turn on or off separately | [Terrain and separate vegetation](#terrain-and-separate-vegetation) from LAS/LAZ, optionally with a bare-earth DEM | SQLite and, if generated, 3TZ or georeferenced OBJ |

Terrain imports have worked on ATAK 5.6.0. If terrain import crashes on an affected ATAK 5.7 build, try a later ATAK build.

## 2. Set up the converter

From the project folder, run `python3 tools/check_environment.py`. If it passes, use that interpreter throughout. The examples use `python3`.

For a new **Ubuntu 22.04** system Python setup, install the system packages and the required pyproj wheel.

```bash
sudo apt update
sudo apt install python3-gdal python3-numpy python3-pip ca-certificates
python3 -m pip install --user --only-binary=:all: -r requirements.txt
python3 tools/check_environment.py
```

On Ubuntu 24.04, or if your Python reports an externally managed environment, see the [virtual environment setup](docs/USAGE.md#virtual-environment-setup).

**To process LAS/LAZ**, install PDAL.

```bash
sudo apt install curl bzip2
bash tools/install_pdal.sh
```

The installer prints the PDAL version. Existing installations can also be selected with `--pdal /path/to/pdal`.

**To generate split mode terrain**, add the vegetation dependencies.

```bash
sudo apt install python3-scipy
python3 -m pip install --user --only-binary=:all: -r requirements-split.txt
```

Inside an active virtual environment, omit `--user` from the pip command.

## 3. Get your data

In the [USGS National Map Downloader](https://apps.nationalmap.gov/downloader/), select **1-meter DEM** for GeoTIFFs or **Lidar Point Cloud (LPC)** for LAS/LAZ. Choose a small area for your first build.

- **Download through DEM-2-TAK.** Pass a `.txt` file with one direct USGS download URL per line. The converter downloads and caches the files. Use `--cache-dir /folder/for/downloads` if they should be stored separately from the generated files.
- **Use files you already downloaded.** Pass a folder, a single file, or a `.txt` list of local paths. Relative paths in a list resolve from that list’s folder. Use `--recursive` to include subfolders.
- **Combine LAS/LAZ and a DEM.** In split mode, a folder can contain both. For ground or surface mode with a DEM fallback, list both types in one `.txt` file. The list can mix local paths and supported URLs.

## 4. Run the route you chose

Run from the project folder. Substitute your folder or URL list for the example input. These commands assume the source elevations use NAVD88 and meters. For other data, see [height settings](docs/USAGE.md#height-settings).

To check coverage and tile counts first, add `--plan` to your command. A plan can download files and prepare cloud rasters. Run again without `--plan` to build the output.

**To speed up processing**, append `--workers 7` to the below commands. Substitute 7 with a number close to the number of CPU threads on your computer. 7 is a good number for a quad core with hyperthreading (8 threads total).

### Ground elevation

For a downloaded USGS bare-earth DEM, point the converter at the TIFF folder or use its URL list.

```bash
python3 dem_to_atak.py ./DEMs Ground.sqlite --download-grids
or
python3 dem_to_atak.py geotiff_url_list.txt Ground.sqlite --download-grids
```

If your input is a point cloud, select the ground-classified returns with `--cloud ground`.

```bash
python3 dem_to_atak.py ./LAZ Ground_from_cloud.sqlite --cloud ground --download-grids
or
python3 dem_to_atak.py lidar_url_list.txt Ground_from_cloud.sqlite --cloud ground --download-grids
```

Import the resulting SQLite.

### Surface elevation

Use a LAS/LAZ folder or a URL list. Roof and canopy heights become part of ATAK’s terrain elevation readings.

```bash
python3 dem_to_atak.py ./LAZ Surface.sqlite --cloud surface --download-grids
or
python3 dem_to_atak.py lidar_url_list.txt Surface.sqlite --cloud surface --download-grids
```

Import `Surface.sqlite`. If wires or narrow spikes dominate the result, see [surface cleanup](docs/USAGE.md#surface-cleanup).

### Terrain and separate vegetation

Put matching LAS/LAZ and bare-earth TIFFs in one folder or combine their URLs in one list. With LAS/LAZ alone, split mode uses ground-classified returns for the base. Split mode uses class 6 building labels by default. Add `--infer-roofs` to try recovering coherent roof planes from unclassified returns. Vegetation can come from source labels or an estimate, depending on the data.

```bash
python3 dem_to_atak.py ./project-data Terrain_and_roofs.sqlite --cloud split --download-grids
or
python3 dem_to_atak.py lidar_and_geotiff_urls.txt Terrain_and_roofs.sqlite --cloud split --download-grids
```

For ATAK, import `Terrain_and_roofs.sqlite` and its companion `Terrain_and_roofs.3tz` if generated. For TAKX, add `--canopy-format obj` and use **3D Model Import** on the ZIP files in `Terrain_and_roofs_vegetation_obj`. Keep the model ZIPs intact for map placement. You can [export OBJ from an existing split job](docs/USAGE.md#obj-vegetation-for-takx) without rebuilding terrain.

Large areas can produce large overlays. Use `--bbox WEST SOUTH EAST NORTH` to crop in longitude and latitude degrees, and `--canopy-limit` to cap the number of vegetation markers. See the [small split-mode example](docs/USAGE.md#split-mode).

`--workers` controls parallel processing for both terrain and vegetation. See [split-mode storage](docs/USAGE.md#split-mode) for temporary disk requirements.

## 5. Import the finished files

Copy the finished SQLite to the phone and import it in ATAK. For split mode, import the companion 3TZ as well. Turn off overlapping terrain layers when checking the new layer. Tilt the map to inspect the relief and any vegetation overlay.

It is recommended to use the files in place during import. This prevents extra copies of large files. If you choose **Use in place**, keep the files at their imported locations. Moving or deleting them removes them from ATAK. The finished files work offline.

## Continue a job or get help

- **Interrupted build.** Repeat the original command with `--resume` once the output SQLite exists. If the job stopped before creating it, repeat the original command. Keep the source files and cache in place.
- **Add coverage.** Ordinary ground and surface databases support `--update`. Split layers are rebuilt as a pair when coverage changes. See [resume and update](docs/USAGE.md#resume-and-update).
- **HTTP 429.** The downloader pauses new requests and retries automatically. See [downloads and cache](docs/USAGE.md#downloads-and-cache).
- **NAS or database locking.** See [CIFS setup and recovery](docs/CIFS.md).

Run `python3 dem_to_atak.py --help` for CLI help. The [usage reference](docs/USAGE.md) covers all flags, storage, and troubleshooting. See [validation results](docs/VALIDATION.md) for sample outputs and field reports.
