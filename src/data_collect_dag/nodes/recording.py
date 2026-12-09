"""Prepare a complete output batch from the sample graph."""
from data_collect_dag.models import NodeOutcome, NodeResult, PointCloudFrame
from data_collect_dag.nodes.base import BaseNode
from data_collect_dag.recording_files import MediaBatch


class RecordingGateNode(BaseNode):
    """Non-blocking DAG admission check; RecordingRuntime owns the state."""

    def run(self, sample) -> NodeOutcome:
        recording = self.session.recording
        if not recording.allows_sample(sample.metadata.get("input_generation")):
            return NodeOutcome(NodeResult.SKIP_SAMPLE, "recording_gate_closed")
        return self.ok()


class RecordGroupNode(BaseNode):
    def run(self, sample) -> NodeOutcome:
        frames = {key: sample.get(self.inputs[key]) for key in self.config["sources"]}
        if any(frame.meta.topic_key != key for key, frame in frames.items()):
            return NodeOutcome(NodeResult.FAIL_SAMPLE, "record_source_mismatch")
        if any(isinstance(frame, PointCloudFrame) and (frame.raw_msg_ref is None or frame.points_xyz is not None)
               for frame in frames.values()):
            return NodeOutcome(NodeResult.FAIL_SAMPLE, "record_group_requires_raw_cloud")
        poses = ()
        source = self.config.get("pose_source")
        if source:
            stamps = [frame.meta.source_timestamp_ns for frame in frames.values()]
            padding = int(self.config.get("pose_padding_ms", 80) * 1e6)
            poses, reason = self.session.cache.wait_span(
                source, min(stamps) - padding, max(stamps) + padding,
                int(self.config.get("pose_max_gap_ms", 30) * 1e6),
                sample.metadata["received_monotonic"] + self.config.get("wait_timeout_ms", 400) / 1000,
                sample.metadata["input_generation"],
            )
            if reason:
                sample.metadata.setdefault("missing_inputs", {})[source] = reason
                return NodeOutcome(NodeResult.SKIP_SAMPLE, reason)
        sample.metadata["media_batch"] = MediaBatch(frames, sample.metadata.get("sync_references", {}), poses)
        return self.ok()
