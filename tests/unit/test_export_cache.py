import numpy as np
import pytest

from data_collect_dag import nuscenes_export as exporter
from tests.unit.test_lidar_export import raw_session


def export(source, output, **kwargs):
    return exporter.export_dataset(source, output, min_scene_sec=0,
                                   lidar_calibration_map={"top_lidar": "/rslidar_points"}, **kwargs)


def test_pointclouds_are_read_and_fused_once_and_cached_pcd_bytes_are_unchanged(raw_session, tmp_path, monkeypatch):
    reads, fusions, writes = [], [], []
    load, fuse, write = exporter.load_raw_cloud, exporter._static_cloud, exporter._binary_pcd

    def load_once(path):
        reads.append(path)
        return load(path)

    def fuse_once(*args):
        fusions.append(1)
        return fuse(*args)

    def write_once(path, points):
        writes.append(path)
        return write(path, points)

    monkeypatch.setattr(exporter, "load_raw_cloud", load_once)
    monkeypatch.setattr(exporter, "_static_cloud", fuse_once)
    monkeypatch.setattr(exporter, "_binary_pcd", write_once)
    before = {p: p.read_bytes() for p in raw_session.rglob("*") if p.is_file()}
    result = export(raw_session, tmp_path / "delivery")
    assert len(reads) == len(fusions) == 10  # Two groups, five lidars; no second pass.
    assert len(writes) == 2 and all(".prepared" in p.parts for p in writes)
    reference = tmp_path / "reference.pcd"
    write(reference, np.array([[i-2, 11, 23] for i in range(5)]))
    clouds = list((tmp_path / "delivery").rglob("*.pcd"))
    assert len(clouds) == 2
    assert all(p.read_bytes() == reference.read_bytes() for p in clouds)
    assert not (tmp_path / "delivery/.prepared").exists()
    assert before == {p: p.read_bytes() for p in raw_session.rglob("*") if p.is_file()}
    reads.clear()
    fusions.clear()
    writes.clear()
    dry = export(raw_session, tmp_path / "dry", dry_run=True)
    assert dry == result
    assert len(reads) == len(fusions) == 10 and not writes
    assert not (tmp_path / "dry.partial").exists() and not (tmp_path / "dry.report.json").exists()


@pytest.mark.parametrize("corrupt", ["pcd", "missing_group", "invalid_json"])
def test_cache_fault_is_fatal_and_never_falls_back_to_recomputation(raw_session, tmp_path, monkeypatch, corrupt):
    reads = []
    load = exporter.load_raw_cloud

    def tracked(path):
        reads.append(path)
        return load(path)

    monkeypatch.setattr(exporter, "load_raw_cloud", tracked)
    modified = False

    def damage(event):
        nonlocal modified
        if event.get("stage") == "write" and not modified:
            modified = True
            cache = tmp_path / "delivery.partial/.prepared/1"
            if corrupt == "pcd":
                (cache / "0.pcd").unlink()
            else:
                (cache / "groups.jsonl").write_text("" if corrupt == "missing_group" else "not json\n")

    with pytest.raises((ValueError, OSError)):
        export(raw_session, tmp_path / "delivery", progress=damage)
    assert len(reads) == 10
    assert (tmp_path / "delivery.partial").exists()
    assert not (tmp_path / "delivery").exists() and not (tmp_path / "delivery.report.json").exists()
