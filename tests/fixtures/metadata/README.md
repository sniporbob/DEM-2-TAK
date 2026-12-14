# USGS metadata fixtures

Run with the normal test suite. The 32 × 32 TIFF extracts are zipped so recursive directory scans cannot mistake them for terrain inputs. These files are for tests only.


- `cases.json` lists the original [USGS 3DEP](https://www.usgs.gov/3d-elevation-program/3dep-spatial-metadata) original product resolution DEM URLs, sample pixel positions (zero-based column and row), raw values and expected interpretations. The TIFFs were cropped and re-encoded using GDAL without resampling. The crops retain the height metadata behavior under test. The original files have different extents and may have additional metadata.
- `clouds.json` contains six public USGS header extracts with source links and two synthetic PDAL summaries. The synthetic cases use invented bounds and counts to exercise an unnamed HARN datum and a projection stored only in nested reader metadata. No point data are included.
- `catalog_excerpt.csv` contains selected columns of ten records from the [USGS WESM CSV](https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/metadata/WESM.csv). Two rows reference the same Nebraska directory. Preserve both to test ambiguity. The full snapshot had SHA-256 `8f4249d21492f9151a48130dfc57ff7576a962a8644ff868f3e7e9b58870a116`.
- All nine TIFFs must use the expected interpretation. Six lidar headers resolve and two with inadequate location evidence must stop.
- The examples were selected to exercise different metadata conventions. They do not estimate national error rates.
