"""Choose one geographic tile zoom from retained lidar returns, without raster I/O."""
import math

from terrain_core import TILE_SIZE


def sample_spacing(zoom, latitude):
    """WGS84 parallel/meridian lengths at latitude; adjacent tiles share endpoints."""
    lat = math.radians(latitude)
    e2 = 0.0066943799901413165
    d = 1 - e2 * math.sin(lat)**2
    step = math.pi / ((TILE_SIZE - 1) * 2**zoom)
    n = 6378137 / math.sqrt(d)
    return step * n * math.cos(lat), step * n * (1 - e2) / d


def weighted_median(pairs):
    """On an exact 50/50 split prefer the larger (coarser) spacing."""
    pairs = sorted(pairs)
    half = math.fsum(w for _, w in pairs) / 2
    running = 0.
    for value, weight in pairs:
        running += weight
        if running > half and not math.isclose(running, half, rel_tol=1e-12):
            return value
    return pairs[-1][0]


def select(samples, cell, minimum):
    """Samples are (spacing in meters, area weight, mid-latitude in degrees)."""
    spacing = weighted_median((s, w) for s, w, _ in samples)
    latitude = math.fsum(w*lat for _, w, lat in samples) / math.fsum(w for _, w, _ in samples)
    target = max(spacing, cell)
    # Use equal-area square spacing. Compare ratios because each zoom halves spacing.
    x, y = sample_spacing(0, latitude)
    ideal = math.log2(math.sqrt(x*y) / target)
    zoom = min(22, max(minimum, math.ceil(ideal - 0.5)))
    dx, dy = sample_spacing(zoom, latitude)
    return zoom, (f"Auto max zoom {zoom} from {len(samples):,} cloud(s). Area-weighted median "
                  f"return spacing {spacing:.3f} m, raster {cell:g} m, target {target:.3f} m. "
                  f"ATAK sample spacing {dx:.3f} x {dy:.3f} m at {latitude:.3f} degrees.")
