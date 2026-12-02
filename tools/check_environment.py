#!/usr/bin/env python3
"""Check the Python environment before starting a long terrain conversion."""
import importlib
import argparse
import sqlite3
import sys


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    print("Python:", sys.version.split()[0], "at", sys.executable)
    if sys.version_info < (3, 10):
        print("ERROR: Python 3.10 or newer is required.")
        return 1
    modules = {}
    for name, package in (("osgeo.gdal", "python3-gdal"), ("numpy", "python3-numpy"), ("pyproj", "pyproj")):
        try:
            modules[name] = importlib.import_module(name)
        except ImportError as error:
            print(f"ERROR: Cannot import {name}: {error}")
            print(f"See README.md for the {package} installation steps and activate the project environment.")
            return 1
    gdal, numpy, pyproj = (modules[name] for name in ("osgeo.gdal", "numpy", "pyproj"))
    print(gdal.VersionInfo("--version"))
    print("NumPy:", numpy.__version__)
    print("pyproj:", pyproj.__version__, " / PROJ:", pyproj.proj_version_str)
    print("SQLite:", sqlite3.sqlite_version)
    if not hasattr(pyproj.CRS, "to_2d"):
        print("ERROR: pyproj 3.6+ is required. Ubuntu 22.04's stock python3-pyproj is too old; see README.md.")
        return 1
    print("Environment check passed. Input metadata and datum grids are checked during conversion.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
