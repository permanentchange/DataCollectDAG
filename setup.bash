#!/usr/bin/env bash

set -euo pipefail

# Run consistently even if invoked from outside the repository root.
cd "$(dirname -- "${BASH_SOURCE[0]}")"

# Usage: bash setup.bash [base|yolo|yolo-arm|dev|yolo-dev]
# The default install never installs or changes inference packages.
MODE="${1:-base}"
WHEEL_DIR="${DCD_WHEEL_DIR:-$HOME/wheels}"

# Require a unique local wheel unless an explicit file is selected.
pick_arm_wheel() {
    local package="$1"
    local selected="${2:-}"
    if [[ -z "$selected" ]]; then
        local candidates=()
        shopt -s nullglob
        candidates=( "$WHEEL_DIR"/"$package"-*.whl )
        shopt -u nullglob
        if (( ${#candidates[@]} != 1 )); then
            echo "Expected exactly one $package wheel in $WHEEL_DIR, found ${#candidates[@]}." >&2
            echo "Provide a wheel explicitly with DCD_${package^^}_WHEEL." >&2
            return 1
        fi
        selected="${candidates[0]}"
    fi

    if [[ ! -f "$selected" ]]; then
        echo "Missing $package wheel: $selected" >&2
        return 1
    fi
    case "${selected##*/}" in
        "$package"-*.whl) ;;
        *)
            echo "Not a $package wheel: $selected" >&2
            return 1
            ;;
    esac
    printf '%s\n' "$selected"
}

case "$MODE" in
    base)
        echo "Installing the base DataCollectDAG runtime (no inference packages)..."
        python -m pip install --no-build-isolation -e .
        ;;
    yolo|dev|yolo-dev)
        echo "Installing DataCollectDAG in $MODE mode..."
        python -m pip install --no-build-isolation -e ".[$MODE]"
        ;;
    yolo-arm)
        echo "Installing ARM YOLO with Jetson PyTorch wheels from $WHEEL_DIR..."
        if [[ ! -d "$WHEEL_DIR" ]]; then
            echo "ARM wheel directory does not exist: $WHEEL_DIR" >&2
            exit 1
        fi
        # Resolve *both* wheels before uninstalling existing packages.
        torch_wheel=$(pick_arm_wheel torch "${DCD_TORCH_WHEEL:-}")
        torchvision_wheel=$(pick_arm_wheel torchvision "${DCD_TORCHVISION_WHEEL:-}")

        echo "Using torch wheel: $torch_wheel"
        echo "Using torchvision wheel: $torchvision_wheel"
        # Constrain the source files, not just versions: even an index wheel
        # with the same version must never replace the selected Jetson build.
        constraint_file=$(mktemp)
        trap 'rm -f "$constraint_file"' EXIT
        python - "$constraint_file" "$torch_wheel" "$torchvision_wheel" <<'PY'
from pathlib import Path
import sys

from pip._vendor.packaging.tags import sys_tags
try:
    from pip._vendor.packaging.utils import InvalidWheelFilename, parse_wheel_filename
except ImportError:
    # Noetic pip may vendor packaging without the wheel-filename helper.
    from itertools import product
    from pip._vendor.packaging.tags import Tag
    class InvalidWheelFilename(ValueError):
        pass
    def parse_wheel_filename(filename):
        parts = filename[:-4].split("-") if filename.endswith(".whl") else []
        if len(parts) not in (5, 6) or any(not part for part in parts):
            raise InvalidWheelFilename(filename)
        tags = {Tag(*items) for items in product(*(part.split(".") for part in parts[-3:]))}
        return parts[0], parts[1], (), tags

if sys.version_info[:2] not in ((3, 8), (3, 10)):
    sys.exit("The installer requires Python 3.8 or 3.10")
supported = set(sys_tags())
constraints = []
for package, filename in zip(("torch", "torchvision"), sys.argv[2:]):
    wheel = Path(filename).resolve()
    try:
        name, _, _, tags = parse_wheel_filename(wheel.name)
    except InvalidWheelFilename as exc:
        sys.exit(str(exc))
    if name != package or tags.isdisjoint(supported):
        sys.exit(f"Incompatible {package} wheel for this Python and platform: {wheel}")
    constraints.append(f"{package} @ {wheel.as_uri()}")
Path(sys.argv[1]).write_text("\n".join(constraints) + "\n", encoding="utf-8")
PY
        python -m pip uninstall -y torch torchvision
        # Install only the local wheels before resolving any YOLO dependencies.
        python -m pip install --no-deps "$torch_wheel" "$torchvision_wheel"
        python -m pip install --no-build-isolation --constraint "$constraint_file" \
            --no-binary=psutil --find-links "$WHEEL_DIR" -e ".[yolo-arm]"
        ;;
    *)
        echo "Usage: bash setup.bash [base|yolo|yolo-arm|dev|yolo-dev]" >&2
        exit 1
        ;;
esac

echo "Installed. Export bundled configs with: data_collect_dag init DIR [--car-id CAR_ID]. Supply model weights separately."
