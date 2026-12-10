#!/usr/bin/env bash
# Make PDAL available to the current user or an active Python virtual environment.
set -euo pipefail

prefix="$HOME/pdal-cli"
bin_dir="$HOME/.local/bin"
if [[ -n "${VIRTUAL_ENV:-}" ]]; then
    bin_dir="$VIRTUAL_ENV/bin"
fi
link="$bin_dir/pdal"

if [[ -x "$link" ]]; then
    executable="$link"
elif executable=$(type -P pdal); then
    executable=$(realpath "$executable")
elif [[ -x "$prefix/bin/pdal" ]]; then
    executable="$prefix/bin/pdal"
else
    if [[ -e "$prefix" ]] && [[ -n "$(ls -A -- "$prefix")" ]]; then
        echo "$prefix already exists and has no runnable bin/pdal. Inspect it before installing there." >&2
        exit 1
    fi
    if ! mamba=$(type -P micromamba); then
        case "$(uname -s)/$(uname -m)" in
            Linux/x86_64) platform=linux-64 ;;
            Linux/aarch64) platform=linux-aarch64 ;;
            *) echo "Install PDAL for this platform and pass --pdal /path/to/pdal." >&2; exit 1 ;;
        esac
        for program in curl tar bzip2; do
            if ! command -v "$program" >/dev/null; then
                echo "Install the download tools with: sudo apt install curl tar bzip2 ca-certificates" >&2
                exit 1
            fi
        done
        tmp=$(mktemp -d)
        trap 'rm -rf -- "$tmp"' EXIT
        curl -fLsS --retry 3 "https://micro.mamba.pm/api/micromamba/$platform/latest" -o "$tmp/micromamba.tar.bz2"
        tar -xjf "$tmp/micromamba.tar.bz2" -C "$tmp" bin/micromamba
        mamba="$tmp/bin/micromamba"
    fi
    "$mamba" create --no-rc -y -p "$prefix" -c conda-forge 'libpdal-core=2.10.2'
    executable="$prefix/bin/pdal"
fi

"$executable" --version
if [[ "$executable" != "$link" ]] && { [[ -n "${VIRTUAL_ENV:-}" ]] || ! type -P pdal >/dev/null; }; then
    mkdir -p -- "$bin_dir"
    ln -sT -- "$executable" "$link"
fi

if command -v pdal >/dev/null; then
    echo "PDAL is available at $(command -v pdal)."
else
    echo "PDAL is available at $link."
    printf 'To run pdal by name in this shell: export PATH=%q:"$PATH"\n' "$bin_dir"
fi
