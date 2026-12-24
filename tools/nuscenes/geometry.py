"""Geometry for delivered base-frame clouds and observation-time camera poses."""
from typing import Any, Dict, Sequence, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from data_collect_dag.opencv_compat import load_cv2
from data_collect_dag.transforms import invert_transform, quaternion_to_rotation_matrix


def transform(record: Dict[str, Any]) -> np.ndarray:
    """Read a delivery transform; delivery quaternions are w,x,y,z."""
    q = np.asarray(record["rotation"], dtype=np.float64)
    translation = np.asarray(record["translation"], dtype=np.float64)
    if q.shape != (4,) or translation.shape != (3,) or not np.isfinite(q).all() or not np.isfinite(translation).all() or not np.any(q):
        raise ValueError("invalid translation or w,x,y,z quaternion")
    matrix = np.eye(4)
    matrix[:3, :3] = quaternion_to_rotation_matrix(q[[1, 2, 3, 0]])
    matrix[:3, 3] = translation
    return matrix


def observation_pose(observation: Dict[str, Any], poses: Dict[str, Any], recording: str) -> Dict[str, Any]:
    pose = poses.get(observation.get("ego_pose_token"))
    if pose is None:
        raise ValueError("observation pose missing")
    if pose.get("recording_token") != recording:
        raise ValueError("observation pose belongs to another recording")
    if int(pose["timestamp_ns"]) != int(observation["timestamp_ns"]):
        raise ValueError("observation and pose timestamps differ")
    return pose


def camera_transform(calibration: Dict[str, Any], lidar: Dict[str, Any], camera: Dict[str, Any],
                     poses: Dict[str, Any], recording: str) -> np.ndarray:
    lidar_pose = observation_pose(lidar, poses, recording)
    camera_pose = observation_pose(camera, poses, recording)
    if lidar_pose["pose_segment"] != camera_pose["pose_segment"]:
        raise ValueError("pose segment boundary")
    # base_L -> odom -> base_C -> camera. The fusion is already in base_L.
    return (invert_transform(transform(calibration)) @ invert_transform(transform(camera_pose))
            @ transform(lidar_pose))


def project_points(points: np.ndarray, calibration: Dict[str, Any], base_to_camera: np.ndarray,
                   width: int, height: int) -> Tuple[np.ndarray, np.ndarray, Dict[str, int]]:
    """Return image pixels and their source point indices, including distortion."""
    matrix = np.asarray(calibration["camera_intrinsic"], dtype=np.float64)
    distortion = np.asarray(calibration["camera_distortion"], dtype=np.float64)
    model = calibration["camera_model"]
    # Read both the V1.2 names and older delivery packages.
    model = {"opencv_fisheye": "fisheye", "opencv_pinhole": "pinhole",
             "opencv_rational": "rational"}.get(model, model)
    counts = {"fisheye": (4,), "pinhole": (4, 5), "rational": (8,)}
    if model not in counts:
        raise ValueError("unsupported camera model: " + str(model))
    if (matrix.shape != (3, 3) or not np.isfinite(matrix).all()
            or distortion.ndim != 1 or distortion.size not in counts[model]
            or not np.isfinite(distortion).all()):
        raise ValueError("invalid camera intrinsics or distortion")
    camera = points @ base_to_camera[:3, :3].T + base_to_camera[:3, 3]
    indices = np.flatnonzero(np.isfinite(camera).all(axis=1))
    indices = indices[camera[indices, 2] > 0]
    if len(indices):
        cv2 = load_cv2()
        visible = np.ascontiguousarray(camera[indices], dtype=np.float64).reshape(-1, 1, 3)
        try:
            if model == "fisheye":
                pixels = cv2.fisheye.projectPoints(visible, np.zeros(3), np.zeros(3), matrix, distortion)[0]
            else:
                pixels = cv2.projectPoints(visible, np.zeros(3), np.zeros(3), matrix, distortion)[0]
        except cv2.error as exc:
            raise ValueError("camera projection failed: " + str(exc)) from exc
        pixels = np.rint(pixels.reshape(-1, 2))
        inside = (np.isfinite(pixels).all(axis=1) & (pixels[:, 0] >= 0) & (pixels[:, 0] < width)
                  & (pixels[:, 1] >= 0) & (pixels[:, 1] < height))
        selected, pixels = indices[inside], pixels[inside].astype(np.int32)
    else:
        selected, pixels = indices, np.empty((0, 2), dtype=np.int32)
    return pixels, selected, {"input_points": len(points), "points_in_front": len(indices),
                              "points_in_image": len(selected)}


def projection_colors(points: np.ndarray, mode: str, limits: Sequence[float]) -> np.ndarray:
    values = np.linalg.norm(points, axis=1) if mode == "d" else points[:, {"x": 0, "y": 1, "z": 2}[mode]]
    ratio = np.clip((values-limits[0])/(limits[1]-limits[0]), 0, 1)
    palette = np.array([[20,60,255], [0,210,230], [60,210,80], [255,210,0], [240,50,40]])
    return np.column_stack([np.interp(ratio, np.linspace(0,1,len(palette)), palette[:, i])
                            for i in range(3)]).round().astype(np.uint8)


def crop_points(points: np.ndarray, bounds: Sequence[float]) -> np.ndarray:
    low, high = np.asarray(bounds)[[0,2,4]], np.asarray(bounds)[[1,3,5]]
    points = points[np.isfinite(points).all(axis=1)]
    return points[(points >= low).all(axis=1) & (points <= high).all(axis=1)]


def overlay_image(points: np.ndarray, pixels: np.ndarray, indices: np.ndarray,
                  width: int, height: int, color_range: Sequence[float],
                  color_by: str = "d", point_size: int = 1) -> Image.Image:
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    colors = np.column_stack((projection_colors(points[indices], color_by, color_range),
                              np.full(len(indices), 255, dtype=np.uint8)))
    for dx in range(-(point_size//2), point_size-point_size//2):
        for dy in range(-(point_size//2), point_size-point_size//2):
            x, y = pixels[:, 0]+dx, pixels[:, 1]+dy
            inside = (x >= 0) & (x < width) & (y >= 0) & (y < height)
            rgba[y[inside], x[inside]] = colors[inside]
    return Image.fromarray(rgba, "RGBA")


def bev_grid(points: np.ndarray, bounds: Sequence[float], resolution: float,
             z_range: Sequence[float]) -> Tuple[np.ndarray, int]:
    """Highest point per cell, with forward (+x) up and left (+y) left."""
    xmin, xmax, ymin, ymax = bounds
    zmin, zmax = z_range
    width, height = int(np.ceil((ymax-ymin)/resolution)), int(np.ceil((xmax-xmin)/resolution))
    grid = np.full(width*height, -np.inf)
    mask = (np.isfinite(points).all(axis=1) & (points[:, 0] >= xmin) & (points[:, 0] <= xmax)
            & (points[:, 1] >= ymin) & (points[:, 1] <= ymax)
            & (points[:, 2] >= zmin) & (points[:, 2] <= zmax))
    selected = points[mask]
    px = np.clip(((ymax-selected[:, 1])/resolution).astype(int), 0, width-1)
    py = np.clip(((xmax-selected[:, 0])/resolution).astype(int), 0, height-1)
    np.maximum.at(grid, py*width+px, selected[:, 2])
    return grid.reshape(height, width), len(selected)


def bev_image(points: np.ndarray, bounds: Sequence[float], resolution: float,
              z_range: Sequence[float]) -> Tuple[Image.Image, int]:
    grid, count = bev_grid(points, bounds, resolution, z_range)
    occupied = np.isfinite(grid)
    rgb = np.zeros((*grid.shape, 3), dtype=np.uint8)
    levels = np.rint(80+175*np.clip((grid[occupied]-z_range[0])/(z_range[1]-z_range[0]), 0, 1)).astype(np.uint8)
    rgb[occupied] = levels[:, None]
    margin = 48
    image = Image.new("RGB", (grid.shape[1]+margin*2, grid.shape[0]+margin*2), (13, 22, 33))
    image.paste(Image.fromarray(rgb), (margin, margin))
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
    xmin, xmax, ymin, ymax = bounds
    width, height = grid.shape[1]-1, grid.shape[0]-1
    for fraction in np.linspace(0, 1, 5):
        x, y = margin+round(width*fraction), margin+round(height*fraction)
        draw.line((x, margin, x, margin+height), fill=(50, 64, 76))
        draw.line((margin, y, margin+width, y), fill=(50, 64, 76))
        draw.text((4, y-4), "{:g}".format(xmax-(xmax-xmin)*fraction), fill="white", font=font)
        draw.text((x-10, margin+height+8), "{:g}".format(ymax-(ymax-ymin)*fraction), fill="white", font=font)
    if xmin <= 0 <= xmax and ymin <= 0 <= ymax:
        x = margin+round(ymax/(ymax-ymin)*width)
        y = margin+round(xmax/(xmax-xmin)*height)
        draw.ellipse((x-4, y-4, x+4, y+4), fill="#8de0c1")
        draw.line((x, y, x, y-22), fill="white", width=2)
        draw.line((x-4, y-16, x, y-22, x+4, y-16), fill="white", width=2)
    draw.text((margin, 12), "+x forward / up (m)     +y left (m)", fill="white", font=font)
    draw.text((margin, image.height-19), "Height: dark {:g} m -> bright {:g} m".format(*z_range), fill="white", font=font)
    return image, count
