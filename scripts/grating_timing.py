"""Check frame quantization using only the saved drifting-grating metadata."""
import argparse
import json
import math
from decimal import Decimal
from pathlib import Path

import sstim
from rdflib import Literal, Namespace


def timing(metadata, base):
    if metadata["protocol_name"] != "drifting_gratings":
        raise ValueError("Expected drifting_gratings metadata")
    config = metadata["protocol_configuration"]
    rate = metadata["system_configuration"]["screen"]["refresh_rate_hz"]
    frames = config["stimulus_frame_count"]
    requested = config["stim_duration_sec"]
    hz = config["temporal_frequency_hz"]
    degrees = config["starting_phase_deg"]
    if type(frames) is not int or frames < 1:
        raise ValueError("Expected a positive integer frame count")
    for value in (requested, rate, hz, degrees):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("Expected finite numeric grating settings")
    if min(requested, rate, hz) <= 0:
        raise ValueError("Duration, refresh rate and temporal frequency must be positive")

    planned = frames / rate
    spec = sstim.Stimulus(
        base, label="Drifting grating temporal component",
        description=f"Requested {requested} s. Planned {frames} frames at {rate} Hz.",
    )
    spec.channel(
        "Grating at coordinate origin", signal=spec.signal(hz=hz, shape="sine"),
        seconds=planned, modality="visual", medium="visual-light", placement="eyes",
        parameter="luminance", mechanism="direct-presentation",
    )
    graph = spec.graph()
    stim = Namespace(sstim.TERM_NAMESPACE + "#")
    exposure = Namespace(sstim.TERM_NAMESPACE + "/exposure#")
    channel, = graph.objects(None, stim.hasStimulusChannel)
    phase = Decimal(str(degrees % 360)) / 360
    graph.add((channel, exposure.hasInitialPhase, Literal(phase)))
    return graph, planned, planned - requested


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--base", required=True)
    args = parser.parse_args()
    graph, seconds, delta = timing(json.loads(args.metadata.read_text(encoding="utf-8")), args.base)
    report = sstim.validate(graph, profile="full", version="0.22.0")
    if not report.ok:
        parser.error(str(report))
    with args.output.open("x", encoding="utf-8") as output:
        output.write(graph.serialize(format="turtle"))
    print(f"Planned {seconds:.6f} s, difference from request {delta * 1000:+.3f} ms")
