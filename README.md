# DEM-2-TAK

Build offline terrain for ATAK or TAKX from elevation GeoTIFFs or LAS/LAZ lidar. Run the converter on your computer, then import the finished files.

![DTED Level 2 and 1-meter DEM terrain comparison](Readme_Images/DTEDL2vs1mDEM.png)

## 1. Choose your output

| What you want | Input | What to import |
| --- | --- | --- |
| Bare ground | A bare-earth DEM, or lidar with ground classifications | SQLite |
| Ground, roofs and treetops in one elevation layer | Lidar in surface mode | SQLite |
| Ground and roofs with a separate vegetation layer | Lidar in split mode | SQLite plus 3TZ for ATAK, an OBJ ZIP for TAKX, or both if vegetation is found |

With lidar, you can include bare-earth DEMs in the same folder or list in **any mode**. Lidar takes priority wherever it supplies elevations. DEMs fill gaps. For use with [TAK-Building-Converter](https://github.com/sniporbob/TAK-Building-Converter), choose bare ground.

## 2. Install on Ubuntu

Run these commands from the project folder on **Ubuntu 22.04**. For **Ubuntu 24.04** or an externally managed Python installation, follow the [virtual environment setup](docs/USAGE.md#virtual-environment-setup) instead.

```bash
sudo apt update
sudo apt install python3-gdal python3-numpy python3-pip ca-certificates
python3 -m pip install --user --only-binary=:all: -r requirements.txt
python3 tools/check_environment.py
```

**For lidar**, also install PDAL.

```bash
sudo apt install curl tar bzip2
bash tools/install_pdal.sh
```

**For split mode**, add the vegetation dependencies.

```bash
sudo apt install python3-scipy
python3 -m pip install --user --only-binary=:all: -r requirements-split.txt
```

## 3. Choose your input

In the [USGS National Map Downloader](https://apps.nationalmap.gov/downloader/), select **1-meter DEM** for bare ground or **Lidar Point Cloud (LPC)** for lidar. Start with a few tiles. Save the list of direct download URLs.

- **Let the converter download the tiles.** Use `urls.txt` as the input, with one USGS HTTPS URL per line.
- **Already downloaded them with uGet or another tool?** Replace `urls.txt` in the commands below with your folder, such as `./tiles`. Keep the original filenames and add `--source-urls urls.txt` for survey lookup. This reads local tiles only. Add `--recursive` for subfolders.
- **Reusing an older download cache?** Use the same URLs and point `--cache-dir` at the old cache folder. See [reuse existing downloads](docs/USAGE.md#reuse-existing-downloads).

A single file or a text list of local paths also works. If the converter cannot verify heights, [check the source metadata](docs/USAGE.md#troubleshooting). Avoid guessing units.

## 4. Run one command

Use a new output filename. Add `--plan` to check the inputs and estimate the tile count first. Planning can download files and prepare lidar rasters. Remove `--plan` to build.

### Bare ground

For a bare-earth DEM, use your GeoTIFF folder or replace `./DEMs` with the URL list.

```bash
python3 dem_to_atak.py ./DEMs Ground.sqlite --download-grids
```

For lidar, select ground-classified points. This example uses a USGS list.

```bash
python3 dem_to_atak.py urls.txt Ground.sqlite --cloud ground --download-grids
```

### Surface

Surface mode is the default for lidar. Roofs, trees and even wires can affect elevation readings.

```bash
python3 dem_to_atak.py urls.txt Surface.sqlite --cloud surface --download-grids
```

### Terrain and separate vegetation

Split mode uses building classifications for roofs. If buildings are missing, try `--infer-roofs` on a small area. Include a bare-earth DEM if the lidar lacks ground classifications.

![Split terrain with a separate green vegetation layer](Readme_Images/LidarGroundBuildingTrees.png)

For **ATAK**, use the default 3TZ format.

```bash
python3 dem_to_atak.py urls.txt Terrain.sqlite --cloud split --download-grids
```

For **TAKX only**, add `--canopy-format obj`. For **both apps**, generate both vegetation files in one pass.

```bash
python3 dem_to_atak.py urls.txt Terrain.sqlite --cloud split --canopy-format both --download-grids
```

Use `--bbox WEST SOUTH EAST NORTH` in decimal degrees to limit the output. The converter still downloads whole source files. See the [small split example](docs/USAGE.md#split-mode) or [add a missing format to an existing split build](docs/USAGE.md#both-vegetation-formats).

## 5. Import and check

Import the finished `.sqlite` as terrain. For split mode, also import `Terrain.3tz` in ATAK or open `Terrain_vegetation_obj.zip` with **3D Model Import** in TAKX. Leave the ZIP intact. If you choose **Use in place**, keep the files at their imported locations.

Check a known location with the new layer enabled. If an older ATAK 5.7 build crashes during import, try a later build.

## Continue a job

- **Interrupted conversion** — Repeat the command with `--resume` if the SQLite exists. Otherwise, repeat it unchanged. Keep the inputs, cache and grids in place.
- **Adding coverage** — Use [`--update`](docs/USAGE.md#resume-and-update) for ground or surface. Rebuild split outputs together under a new name.
- **Slow downloads or HTTP 429** — The downloader retries rate-limited requests automatically. Try `--download-workers 1` for serial downloads.

[All options](docs/USAGE.md#command-line-reference) · [Troubleshooting](docs/USAGE.md#troubleshooting) · [NAS setup](docs/CIFS.md) · [Validation](docs/VALIDATION.md)
