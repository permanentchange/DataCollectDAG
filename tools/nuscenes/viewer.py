#!/usr/bin/env python3
"""Generate an offline multi-camera and BEV viewer from a Custom nuScenes delivery."""
import argparse
from pathlib import Path
import sys
import webbrowser

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


def positive_int(value: str) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if result < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path, help="exported delivery directory with seven JSON tables")
    parser.add_argument("-o", "--output", type=Path, help="new preview directory (default: DATASET_viewer beside dataset)")
    parser.add_argument("--bev-range", nargs=4, type=float, metavar=("XMIN", "XMAX", "YMIN", "YMAX"),
                        default=(-20., 30., -20., 20.))
    parser.add_argument("--z-range", nargs=2, type=float, metavar=("ZMIN", "ZMAX"), default=(-2., 3.),
                        help="BEV height filter only (default: -2 3)")
    parser.add_argument("--resolution", type=float, default=0.1, help="BEV meters per pixel (default: 0.1)")
    parser.add_argument("--pcd-range", nargs=6, type=float, default=(-50.,50.,-50.,50.,-3.,5.),
                        metavar=("XMIN","XMAX","YMIN","YMAX","ZMIN","ZMAX"), help="initial HTML projection range in base coordinates")
    parser.add_argument("--color-by", choices=("x","y","z","d"), default="d")
    parser.add_argument("--color-range", nargs=2, type=float, default=(0.,70.), metavar=("MIN","MAX"))
    parser.add_argument("--point-size", type=float, default=1, help="initial projection diameter in screen pixels (0.5–8)")
    parser.add_argument("--workers", type=positive_int, default=4,
                        help="frame preprocessing threads (default: 4; use 1 for serial; higher values use more memory)")
    parser.add_argument("--open", action="store_true", help="open the completed local HTML in a browser")
    args = parser.parse_args()
    try:
        from tools.nuscenes.preview import generate_preview
        index = generate_preview(args.dataset, args.output, args.bev_range, args.z_range, args.resolution,
                                 args.pcd_range, args.color_by, args.color_range, args.point_size,
                                 args.workers)
    except (ValueError, OSError, ImportError, RuntimeError, KeyError, TypeError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 1
    print("Preview: " + str(index))
    if args.open:
        webbrowser.open(index.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
