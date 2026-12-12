"""Detect supported roof planes among unclassified LAS returns."""

import numpy as np


BATCH_SIZE = 8192
MIN_PLANE_POINTS = 35
MAX_ROOF_SLOPE = np.cos(np.deg2rad(60))
PLANE_RESIDUAL = 0.14  # meters perpendicular to the surface
NORMAL_AGREEMENT = np.cos(np.deg2rad(12))
EDGE_EXTENSION = 1.45


def supported_planes(points, single_return):
    """Find connected planar surfaces and return a mask in point order."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from scipy.spatial import cKDTree

    roof = np.zeros(len(points), dtype=bool)
    if len(points) < MIN_PLANE_POINTS:
        return roof

    tree = cKDTree(points)
    normals = np.full(points.shape, np.nan)
    for start in range(0, len(points), BATCH_SIZE):
        stop = min(start + BATCH_SIZE, len(points))
        centers = points[start:stop]
        _, neighbors = tree.query(centers, k=12, distance_upper_bound=2.5)
        enough = (neighbors != len(points)).sum(axis=1) >= 9
        offsets = points[np.where(neighbors == len(points), np.arange(start, stop)[:, None], neighbors)]
        offsets -= centers[:, None, :]
        mean = offsets.mean(axis=1)
        offsets -= mean[:, None, :]
        variances, axes = np.linalg.eigh(offsets.transpose(0, 2, 1) @ offsets / offsets.shape[1])
        normal = axes[:, :, 0]
        normal[normal[:, 2] < 0] *= -1
        planar = (enough & (normal[:, 2] >= MAX_ROOF_SLOPE) & (variances[:, 0] <= .085**2)
                  & (variances[:, 1] >= .24**2)
                  & (np.abs((mean * normal).sum(axis=1)) <= PLANE_RESIDUAL))
        normals[start:stop][planar] = normal[planar]

    seeds = np.flatnonzero(np.isfinite(normals[:, 2]))
    if len(seeds) < MIN_PLANE_POINTS:
        return roof
    positions = points[seeds]
    seed_normals = normals[seeds]
    seed_tree = cKDTree(positions)
    edges = []
    for start in range(0, len(seeds), BATCH_SIZE):
        stop = min(start + BATCH_SIZE, len(seeds))
        _, neighbors = seed_tree.query(positions[start:stop], k=12, distance_upper_bound=1.65)
        rows = np.broadcast_to(np.arange(start, stop)[:, None], neighbors.shape)
        valid = (neighbors != len(seeds)) & (neighbors != rows)
        left, right = rows[valid], neighbors[valid]
        delta = positions[right] - positions[left]
        agree = (
            ((seed_normals[left] * seed_normals[right]).sum(axis=1) >= NORMAL_AGREEMENT)
            & (np.abs((seed_normals[left] * delta).sum(axis=1)) <= .19)
            & (np.abs((seed_normals[right] * delta).sum(axis=1)) <= .19)
        )
        edges.append((left[agree], right[agree]))
    left, right = (np.concatenate(side) for side in zip(*edges))
    graph = coo_matrix((np.ones(len(left), dtype=bool), (left, right)), shape=(len(seeds), len(seeds)))
    _, labels = connected_components(graph, directed=False)

    order = np.argsort(labels, kind="stable")
    for group in np.split(order, np.flatnonzero(np.diff(labels[order])) + 1):
        if len(group) < MIN_PLANE_POINTS:
            continue
        members = seeds[group]
        patch = points[members]
        center = patch.mean(axis=0)
        centered = patch - center
        variances, axes = np.linalg.eigh(centered.T @ centered / len(patch))
        normal = axes[:, 0]
        if (abs(normal[2]) < MAX_ROOF_SLOPE or variances[0] > .1**2 or variances[1] < .85**2
                or np.mean(single_return[members]) < .75):
            continue
        # Recover eaves and ridges that lacked enough neighbors for a seed fit.
        # Only extend a short distance from measured support on the same plane.
        radius = np.linalg.norm(centered, axis=1).max() + EDGE_EXTENSION
        adjacent = np.asarray(tree.query_ball_point(center, radius), dtype=np.intp)
        residual = np.abs((points[adjacent] - center) @ normal)
        adjacent = adjacent[residual <= PLANE_RESIDUAL]
        distance, _ = cKDTree(patch).query(points[adjacent], distance_upper_bound=EDGE_EXTENSION)
        roof[adjacent[np.isfinite(distance)]] = True
    return roof


def infer_indices(cloud, xy_scale, z_scale):
    """Select class 1 points above nearby class 2 ground in the same cloud."""
    from scipy.spatial import cKDTree

    classes = np.asarray(cloud.classification)
    available = np.asarray(cloud.withheld) == 0
    ground = np.flatnonzero((classes == 2) & available)
    candidates = np.flatnonzero((classes == 1) & available)
    if len(ground) < 3 or len(candidates) < MIN_PLANE_POINTS:
        return candidates[:0]

    def positions(indices):
        return np.column_stack([(np.asarray(axis[indices]) - offset) * scale for axis, offset, scale
                                in zip((cloud.x, cloud.y, cloud.z), cloud.header.offsets,
                                       (xy_scale, xy_scale, z_scale))])

    ground_xyz = positions(ground)
    candidate_xyz = positions(candidates)
    ground_tree = cKDTree(ground_xyz[:, :2])
    above = np.zeros(len(candidates), dtype=bool)
    for start in range(0, len(candidates), BATCH_SIZE):
        stop = min(start + BATCH_SIZE, len(candidates))
        xyz = candidate_xyz[start:stop]
        _, neighbors = ground_tree.query(xyz[:, :2], k=min(8, len(ground)), distance_upper_bound=18)
        valid = neighbors < len(ground)
        heights = np.where(valid, ground_xyz[np.minimum(neighbors, len(ground) - 1), 2], -np.inf)
        above[start:stop] = (valid.sum(axis=1) >= 3) & (xyz[:, 2] - heights.max(axis=1) > 1.5)

    single_return = np.asarray(cloud.number_of_returns[candidates[above]]) == 1
    roof = supported_planes(candidate_xyz[above], single_return)
    return candidates[above][roof]


def classify_file(source, destination, xy_scale, z_scale):
    """Stage a LAS copy for rasterization and return the original point indices."""
    import laspy

    cloud = laspy.read(source)
    indices = infer_indices(cloud, xy_scale, z_scale)
    if len(indices):
        cloud.classification[indices] = 6
        cloud.write(destination)
    return indices
