# Terrain format and conversion notes

The output is an OSMDroid-style SQLite terrain database understood by the
tested ATAK elevation loader. It is not a DTED hierarchy, imagery overlay,
GeoPackage, or standard Mapbox MBTiles database.

## Core tables

```sql
CREATE TABLE tiles (key INTEGER PRIMARY KEY, provider TEXT, tile BLOB);
CREATE TABLE ATAK_catalog
    (key INTEGER PRIMARY KEY, access INTEGER, expiration INTEGER, size INTEGER);
CREATE TABLE ATAK_metadata (key TEXT, value TEXT);
```

The converter also retains source/configuration/checkpoint tables for
incremental updates. They are needed on the master database; no user schema
editing is required to import the finished file into ATAK.

For geographic EPSG:4326 zoom z, the grid has `2^(z+1)` columns and `2^z` rows,
with north-origin y. Tiles span `180 / 2^z` degrees in each direction. The
SQLite key is:

```python
key = (((z << z) + x) << z) + y
```

Each tile is a 256×256 RGBA PNG with a TAK `tAKa` metadata chunk identifying
its SRID, z/x/y, height reference and source label. Heights are encoded at
0.1 m intervals using `-10000 + 0.1*(R*65536 + G*256 + B)`. Alpha 0 marks
missing elevation. The content MIME is `application/vnd.mapbox-terrain-rgb`.
Output heights are WGS84 ellipsoidal HAE in metres. Quantization is distinct
from survey/model accuracy.

## Sampling

Source horizontal CRSs are read independently; no common UTM zone or full
mosaic is needed. Points are inverse-mapped into the source raster and
bilinearly sampled at full resolution. Source masks/nodata are respected;
nonzero-weight nodata neighbors are not interpolated across. Only the outer
half-pixel edge uses the nearest value. Pixel samples remain unchanged when
sparse reads are grouped by TIFF block for efficiency.

Two passes account for height dependence in the coordinate pipeline. PROJ
operations must cover the area, must be non-ballpark, and must contain a real
vertical grid shift when converting orthometric heights. Required grids are
fingerprinted by SHA-256 for subsequent jobs.

For the known NOAA NADCON5 biquadratic grid method, a large forward/reverse
datum discrepancy is distinguished from the convergence of the source
sampling position. PROJ intentionally follows NOAA NCAT's non-iterative
reverse method near interpolation windows. A repeated inverse query with
the latest HAE must move the source sample no more than 2 cm. Other pipelines
retain the original round-trip check. No interpolation mode or datum grid is
changed to bypass that validation. See the reproduced case in
`tests/fixtures/nadcon_convergence.json` and
[PROJ's implementation](https://github.com/OSGeo/PROJ/blob/9.5.1/src/transformations/gridshift.cpp#L646).

## Updates and reproducibility

Clouds take precedence over ordinary rasters. Within either group, new/replaced sources have priority, followed by retained sources in their
saved order. A replaced path marks both its old and new footprint dirty so
obsolete elevations can be deleted. Nodata can fall back to lower-priority
sources. Dirty tiles are rebuilt at every stored zoom. Bounds may expand;
arbitrary shrinking, removal and relocation are not implemented.

An unfinished job freezes its source snapshot and numerical settings. The
single writer commits tile changes and the ordered cursor together. Compute
workers own their own GDAL handles and pyproj transformers; they never write
SQLite. Bounded pending batches limit buffered results. Source fingerprints
cover paths, timestamps, sizes, raster metadata and file dependencies rather
than hashing every DEM byte. Treat originals as immutable while paused.

The SQLite contains conversion provenance, including local source paths.
Review that metadata if publishing generated terrain files. The source-code
repository does not need DEMs, databases, grid binaries or diagnostic logs.
