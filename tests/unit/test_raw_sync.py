from types import SimpleNamespace

import pytest

from data_collect_dag.raw_sync import match_group


EPOCH = 1_782_380_245_000_000_000


def frame(timestamp, received=0):
    return SimpleNamespace(meta=SimpleNamespace(source_timestamp_ns=timestamp, receive_timestamp_ns=received))


@pytest.mark.parametrize("lower,upper", [(-20,20),(-30,10),(-50,0),(0,30),(-50,-10),(10,30),(0,0)])
def test_signed_windows_include_exact_nanosecond_boundaries(lower,upper):
    root=frame(EPOCH)
    sync={"reference_key":"root","rules":{"camera":{"reference_key":"root",
        "min_offset_ms":lower,"max_offset_ms":upper}}}
    for offset,valid in [(lower*1_000_000,True),(upper*1_000_000,True),
                         (lower*1_000_000-1,False),(upper*1_000_000+1,False)]:
        candidate=frame(EPOCH+offset)
        selected,missing=match_group({"camera":[candidate]},root,sync)
        assert (not missing)==valid
        if valid: assert selected["camera"] is candidate


def test_nearest_tie_prefers_earlier_source_time_not_receipt_time():
    sync={"reference_key":"root","rules":{"camera":{"reference_key":"root",
        "min_offset_ms":-30,"max_offset_ms":30}}}
    late,early=frame(EPOCH+10_000_000,0),frame(EPOCH-10_000_000,10**20)
    selected,missing=match_group({"camera":[late,early]},frame(EPOCH),sync)
    assert not missing and selected["camera"] is early
    nearer=frame(EPOCH+5_000_000)
    assert match_group({"camera":[early,nearer]},frame(EPOCH),sync)[0]["camera"] is nearer


def test_child_window_uses_selected_parent_and_can_accumulate_offsets():
    sync={"reference_key":"camera","rules":{
        "top":{"reference_key":"camera","min_offset_ms":0,"max_offset_ms":50},
        "corner":{"reference_key":"top","min_offset_ms":0,"max_offset_ms":20}}}
    top,corner=frame(EPOCH+50_000_000),frame(EPOCH+70_000_000)
    selected,missing=match_group({"top":[top],"corner":[corner]},frame(EPOCH),sync)
    assert not missing and selected["corner"] is corner
    assert set(match_group({"corner":[corner]},frame(EPOCH),sync)[1])=={"top","corner"}


def test_segment_watermark_excludes_observations_before_boundary():
    sync={"reference_key":"root","rules":{"camera":{"reference_key":"root",
        "min_offset_ms":-30,"max_offset_ms":30}}}
    assert match_group({"camera":[frame(EPOCH-1)]},frame(EPOCH),sync,EPOCH)[1]==["camera"]


def test_fractional_nanosecond_window_does_not_expand_bounds():
    sync={"reference_key":"root","rules":{"camera":{"reference_key":"root",
        "min_offset_ms":0.0000005,"max_offset_ms":0.0000015}}}
    for offset in (0,1,2):
        _,missing=match_group({"camera":[frame(EPOCH+offset)]},frame(EPOCH),sync)
        assert (not missing)==(offset==1)
