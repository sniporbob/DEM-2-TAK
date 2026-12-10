# Optional tools

## Check the converter environment

From the project root, use the same Python interpreter you use for conversion.

```bash
python tools/check_environment.py
```

It prints the interpreter and GDAL, NumPy, pyproj, runtime PROJ and SQLite
versions. It exits 1 if a required module/API is missing. `-h`/`--help` is
available. Install dependencies using the root README rather than compiling
GDAL with pip.

## Fetch pinned test grids

```bash
python tools/download_test_grids.py --nad83-2011
```

This is for developers/tests. Production conversion instead uses
`dem_to_atak.py --download-grids` to select grids for the actual source CRS.

| Flag | Default | Purpose and example |
| --- | --- | --- |
| `--destination PATH` | `tests/proj_grids` under the project | Fixture cache: `--destination /tmp/atak-grids`. |
| `--nad83-2011` | Off | Include the three larger Conus Albers regression grids: `--nad83-2011`. |
| `-h`, `--help` | — | `python tools/download_test_grids.py --help`. |

The downloader verifies SHA-256 before renaming a completed grid. Existing
files are reused only if they match the pinned checksum. Grids stay outside
Git; their original data licenses still apply.

## Windows PowerShell TIFF URL-list downloader

`Download_USGS_TIFFs.ps1` works with Windows PowerShell 5.1 or PowerShell 7
without extra modules. It reads **one HTTP/HTTPS URL per line**, ignores empty
lines and `#` comments, downloads sequentially, streams data to disk, and
continues past individual download failures. Different URLs with the same
filename are rejected before downloading to avoid ambiguity.

From the project root in PowerShell:

```powershell
.\tools\Download_USGS_TIFFs.ps1 -UrlList "C:\TAK\urls.txt" -DestinationFolder "D:\USGS\DEM"
```

The URL text file contains plain URLs, not Markdown `[label](URL)` links.
It is not the converter's local-filename list. For script documentation use
`Get-Help .\tools\Download_USGS_TIFFs.ps1 -Full`.

| Parameter | Default | Purpose | Example use |
| --- | --- | --- | --- |
| `-UrlList` | Required; position 0 | Text file containing URLs. | `-UrlList "C:\TAK\urls.txt"` |
| `-DestinationFolder` | Required; position 1 | Folder receiving TIFFs and any failure list. | `-DestinationFolder "D:\USGS\DEM"` |
| `-MaxRetries` | `4` | Additional attempts after the first, 0–20. | `-MaxRetries 8` |
| `-RetryDelaySeconds` | `5` | Initial retry delay, 0–300; exponential backoff is capped at 30 seconds. | `-RetryDelaySeconds 10` |
| `-TimeoutSeconds` | `120` | Header/progress timeout, 1–3600 seconds, not a whole-file duration limit. | `-TimeoutSeconds 300` |

Append optional parameters to the complete example above. Partial files use
`.part`; a response length (when supplied) and TIFF/BigTIFF header are checked
before the final rename. An interrupted partial file restarts from the
beginning; byte-range resume and concurrent downloads are not implemented.

Existing nonempty files with a recognizable TIFF header are skipped and
assumed complete. They are **not** checked against remote size/checksums, so
a manually damaged/truncated existing TIFF may need moving aside before
retrying. A failed-downloads text list is saved in the destination for retry.
Exit code 0 means all entries downloaded/skipped; 1 means one or more failed.

PowerShell's execution-policy behavior depends on your machine and how the
file arrived. Inspect the script and use your normal trusted-script workflow;
this project does not change machine-wide policy.
