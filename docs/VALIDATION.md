# Validation and reported results

## 1.7.0-rc3

The test suite covers metadata detection, mixed units, scaled and masked rasters, downloads, missing grids, resume, updates, split exports and SQLite recovery.

| Check | Result |
| --- | --- |
| Dual vegetation export | Verified one selection pass and shared mesh generation. Checked both archives across the mesh batch boundary and compared decoded marker centers within 0.1 mm per axis. This tests encoding consistency and says nothing about survey accuracy. |
| Recovery | Simulated an OBJ size failure and a 3TZ index failure. The other output remained readable. Resume regenerated only the missing format. |
| RC2 compatibility | Used a synthetic LAZ with 4,600 labeled returns. RC3 added each missing format to an RC2 job without changing the original archive or terrain. |
| Alpha 6 cache | Replayed a real Oregon LAZ and TIFF through the Alpha 6 downloader using local HTTP response fixtures. A new build in another directory and a resumed Alpha 6 job both finished with network requests blocked. Download hashes and modification times stayed unchanged. |
| Nine USGS OPR examples | All nine plans agreed with the builds. Sample heights matched the reference values within 1 cm. A mixed build from the nine 32 × 32 extracts produced 12 terrain tiles. |
| Lidar headers | Four public headers and two synthetic cases resolved. The Idaho and Washington examples lacked reliable projection information and stopped during both planning and conversion. |
| OPR update | Preserved all 12 original terrain payloads. The resulting 62 tiles matched a fresh build. |

[Release validation data](../release_validation.json) records the environment and representative heights. These are software regression checks. Device imports of this candidate remain unverified.

## 1.6.0-rc4

All 116 tests passed on Linux with PDAL, laspy 2.7.0, lazrs 0.8.2, SciPy and the NOAA grid fixtures. Split tests cover labeled points, unclassified inference, block halos, empty roofs, withheld points, mesh indices, texture, archive offsets, terrain pause/resume, marker-limit recovery and output collision protection.

The user confirmed phone rendering of the standalone per-return prototype, with opacity ignored. The integrated release uses the same green, opaque, 0.54 m radius geometry. The integrated files have been checked on the computer and await separate phone verification.

### Knoxville split builds

Both runs used the included hybrid list, automatic zoom (17), an inferred height ceiling of 28 m, and a 0.5 m roof raster. The source has 888,293 classified building returns and zero vegetation labels. All exported markers represent inferred class 1 returns.

| Crop | Terrain | Companion | Markers | Model tiles |
| --- | ---: | ---: | ---: | ---: |
| Small README trial | 96 KiB | 0.85 MiB | 5,238 | 4 |
| Downtown, 2.30 km² | 4.50 MiB | 229.01 MiB | 1,425,883 | 272 |

The small geographic crop differs slightly from the prototype's projected square. The inference now uses height above the local DEM and can use neighboring points outside the crop. The downtown bounds were -83.942, 35.957, -83.919, 35.967. Both SQLite integrity checks passed. The power-line coordinate read 229.95 m HAE in both. The downtown Sunsphere test read 312.09 m HAE. Independent decoding checked all model triangles, archive entries and marker centers. Each center matched a transformed original class 1 point within 0.01 mm of encoding precision. This checks serialization only. It cannot establish vegetation identity or survey accuracy.

## 1.6.0-rc3

All 112 tests passed on Linux using PDAL and the NOAA grid fixtures. New tests cover latitude, resolution, zoom limits, area weighting, crops, cached counts and legacy cache migration. Real LAZ integration tests cover separate surface and ground estimates, numeric overrides, resume and updates.

For the downtown Knoxville hybrid example with no zoom override, retained spacing was 0.484 m and the raster cell size was 0.5 m. The selected zoom was 17, with 0.486 × 0.598 m sample spacing. The older cache was counted once without rewriting the registered raster. With the original label, all 227 native tile payloads matched the earlier manually selected zoom-17 database byte for byte. SQLite integrity passed. The candidate itself has not been phone tested.

## 1.6.0-rc2

The user confirmed phone import of the rc1 Knoxville surface SQLite. Phone import of rc2 remains untested. All 107 tests ran with PDAL and the NOAA fixtures, including checks of filter behavior, block boundaries, cache separation and updates.

For the same 0.5 m Knoxville surface grid, `--despike 12` lowered 36,093 of 10,379,648 valid cells (0.35%) before reprojection. Manual SQLite integrity checks passed. At 35.95827, -83.91989, the original zoom-17 surface interpolated to 259.14 m HAE. The filtered result was 230.51 m and the standalone bare-earth DEM was 229.95 m. Near the Sunsphere the value was unchanged at 312.38 m. This spot check does not establish that every removed peak was noise or every building was preserved.

The unclassified high returns form lines consistent with suspended wires. The profile uses native NAVD88 elevations converted to meters. The orange points are above 290 m NAVD88, a display cutoff independent of the filter. The vertical axis is different from the SQLite's WGS84 ellipsoidal reference.

![Cross-section of original Knoxville lidar returns](../Readme_Images/Knoxville_Lidar_Profile.png)

## 1.6.0-rc1

Based on DEM-2-TAK main at `38538f62e59fb3c6b2f3fd31d9ebaa93810f4da9`. All 104 tests passed on Linux with Python 3.13.5, GDAL 3.10.3, NumPy 2.2.4, pyproj 3.7.1 and PDAL 2.10.2, including the full NOAA grid fixtures. The [historical validation record](validation_v1.5.0.json) describes 1.5.0. The Knoxville surface sample was subsequently imported successfully on a phone.

### Downtown Knoxville

The [hybrid source list](../tools/Knoxville_Hybrid.txt) pairs USGS 2016 tile 2570597SE (11,101,578 returns) with the same project's x23y399 DEM. The cloud uses EPSG:6576 and NAVD88 US survey feet. The DEM uses EPSG:26917 and NAVD88 meters. The original DEM-2-TAK PROJ pipeline chooses the geoid transformation. In this environment it used GEOID99 via NAD83(HARN), while the cloud metadata references GEOID12B. Spacing and point-to-DEM agreement do not measure absolute accuracy.

The README hybrid example uses a 0.5 m grid, window 3 and zooms 8–17. At zoom 17 the stated crop contains 7,931,247 grid samples, counting shared tile borders once. For each mode, every valid cloud height matched the standalone cloud conversion exactly. Every remaining height matched the standalone DEM conversion exactly. SQLite integrity checks passed.

| Cloud mode | Retained returns in entire tile | Valid cloud samples in crop | Heights filled from DEM | Coverage after fallback |
| --- | ---: | ---: | ---: | ---: |
| Surface | 11,099,068 | 7,911,158 (99.75%) | 20,089 | 100% |
| Ground | 5,670,890 | 6,813,568 (85.91%) | 1,117,679 | 100% |

Near the [Sunsphere](https://myeasttn.com/landmarks/knoxville/sunsphere.html), at **35.961742, -83.923279**, the surface sample was **312.4 m HAE** and the DEM was **231.0 m HAE**. The difference was **81.4 m**. ATAK may show MSL. Isolate the sample from other overlapping elevation packages during testing. The comparison image in the README shows the encoded heights on a shared color scale.

Among valid ground-cloud samples in the crop, 95% were within 0.2 m of the DEM, but the largest absolute difference was 56.8 m. DEM fallback leaves valid outliers in place. The surface intentionally includes non-ground features. Neither result is a survey accuracy certification.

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
[DEVELOPMENT.md](DEVELOPMENT.md). The [1.5.0 validation record](validation_v1.5.0.json)
covers the checks for that archive. The GitHub Actions workflow is provided
for Ubuntu 22.04 and 24.04; it will run on GitHub once the repository is
published. Configuration of that workflow is not a claim that hosted CI has
already run.
