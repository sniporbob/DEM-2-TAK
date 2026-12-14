# Third-party software and data

The MIT license in this repository covers the project code and documentation.
It does not relicense dependencies or downloaded elevation/grid data.

| Component | Project / license information | Use here |
| --- | --- | --- |
| ATAK Building Converter | [MIT notice](docs/BUILDING_CONVERTER_LICENSE.txt) | Archive and texture conventions adapted for split-mode point markers. |
| [laspy](https://github.com/laspy/laspy) and [lazrs](https://github.com/laz-rs/laz-rs) | See upstream licenses | Stream LAS/LAZ for split mode. Installed separately. |
| [SciPy](https://scipy.org/) | See upstream license | Local searches for canopy inference. Installed separately. |
| PDAL | [PDAL project and license](https://github.com/PDAL/PDAL) | Optional external CLI for gridding LAS/LAZ clouds. |
| GDAL | [GDAL project](https://gdal.org/), [license notices](https://github.com/OSGeo/gdal/blob/master/LICENSE.TXT) | Read georeferenced rasters and masks. Installed separately. |
| NumPy | [NumPy license](https://numpy.org/doc/stable/license.html) | Raster interpolation and array operations. Installed separately. |
| pyproj | [pyproj project](https://pyproj4.github.io/pyproj/), [license](https://github.com/pyproj4/pyproj/blob/main/LICENSE) | Python coordinate-transformation interface. Installed separately. |
| PROJ | [PROJ project](https://proj.org/), [license](https://github.com/OSGeo/PROJ/blob/master/COPYING) | Coordinate/datum transformation implementation and database. Supplied by the environment or pyproj wheel. |
| SQLite | [SQLite copyright](https://sqlite.org/copyright.html) | Database storage through Python's standard library. |
| USGS DEMs and point clouds | [USGS 3DEP](https://www.usgs.gov/3d-elevation-program) | User-supplied source elevations. Small USGS test extracts and header records appear in the metadata fixtures. Retain source product metadata/credits when sharing derived terrain. |
| NOAA/other PROJ grids | [PROJ-data](https://github.com/OSGeo/PROJ-data), [CDN index](https://cdn.proj.org/) | Downloaded separately as required; consult each grid's source/license metadata. Production automatic downloads require PROJ to identify them as open-license and directly downloadable. |

`tests/fixtures/nadcon_convergence.json` contains a small numerical regression
case sampled from a publicly downloadable USGS DEM. It contains no original
local file paths or database identifiers. Test grid binaries are not bundled;
`tools/download_test_grids.py` downloads pinned fixtures from the PROJ CDN.

`data/WESM.csv.gz` contains the public USGS [3DEP Work Unit Extent Spatial Metadata CSV](https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/metadata/WESM.csv) for offline survey lookup. The uncompressed snapshot includes 3,317 records and has SHA-256 `8f4249d21492f9151a48130dfc57ff7576a962a8644ff868f3e7e9b58870a116`.

This project is not affiliated with or endorsed by USGS, NOAA, the TAK
Product Center, or the dependency maintainers.
