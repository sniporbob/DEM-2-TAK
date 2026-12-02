#!/usr/bin/env python3
"""Fetch pinned NOAA/PROJ grid fixtures for the automated tests, not the source DEMs."""
import argparse
import hashlib
from pathlib import Path
import tempfile
import urllib.request

GRIDS = {
    "us_noaa_g1999u07.tif": "e4440be31dd0cc714d9b87466d86d1e9aca5a508b4ea5723a97ec183854ec21c",
    "us_noaa_nadcon5_nad83_1986_nad83_harn_conus.tif": "e12ac2e886edafe616e0994c610ad3daa01db17c00d0e9938145d956f249fc2f",
    "us_noaa_nadcon5_nad83_2007_nad83_2011_conus.tif": "560d65e871afdcfed3d736074f5b3b82cb2fd74d25f988cc556824eceeafce96",
    "us_noaa_nadcon5_nad83_fbn_nad83_2007_conus.tif": "73ea6609fcdbc971771dc0481be19f4d6aa5118ddbd3e0734ff1cf0facf0f40a",
    "us_noaa_nadcon5_nad83_harn_nad83_fbn_conus.tif": "703434db8e87dd5c35579151410a9e5892d5769f4f2f9c6b0e2b700ae537e2ff",
}


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024*1024):
            digest.update(block)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=Path(__file__).resolve().parent.parent/"tests/proj_grids",
                        help="Fixture directory (default: tests/proj_grids)")
    parser.add_argument("--nad83-2011", action="store_true", help="Include the three larger grids for the reproduced Conus Albers regression")
    args = parser.parse_args()
    args.destination.mkdir(parents=True, exist_ok=True)
    selected = list(GRIDS) if args.nad83_2011 else list(GRIDS)[:2]
    for name in selected:
        target = args.destination/name
        if target.is_file() and sha256(target) == GRIDS[name]:
            print("Verified:", name)
            continue
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=args.destination, suffix=".partial", delete=False) as output:
                temporary = Path(output.name)
                with urllib.request.urlopen("https://cdn.proj.org/"+name, timeout=60) as response:
                    total = 0
                    while block := response.read(1024*1024):
                        total += len(block)
                        if total > 200*1024*1024:
                            raise ValueError("Unexpectedly large grid response")
                        output.write(block)
            if sha256(temporary) != GRIDS[name]:
                raise ValueError("Checksum mismatch for " + name + "; fixture changed or download is incomplete")
            temporary.replace(target)
            print("Downloaded:", name)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
