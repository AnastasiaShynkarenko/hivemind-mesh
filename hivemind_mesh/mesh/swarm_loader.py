from __future__ import annotations

import json
from pathlib import Path

from ..domain import Drone, DroneType, GeoPoint, TopologyKind
from .builders import DEFAULT_HIVE_RANGE_M, DEFAULT_RADIO_RANGE_M, TopologyBuilder
from .topology import MeshTopology


def load_swarm(path: str | Path, build: bool = True) -> tuple[MeshTopology, TopologyBuilder, dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))

    hive_loc = GeoPoint.from_dict(data["hiveLocation"]) if data.get("hiveLocation") else None
    topo = MeshTopology(hive_id=data["hiveId"], hive_location=hive_loc)

    for item in data.get("drones", []):
        topo.add_drone(
            Drone(
                drone_id=item["droneId"],
                drone_type=DroneType(item["droneType"]),
                host=item.get("host", "127.0.0.1"),
                port=int(item.get("port", 0)),
                location=GeoPoint.from_dict(item["location"]) if item.get("location") else None,
                height=float(item.get("height", 100.0)),
            )
        )

    builder = TopologyBuilder(
        topo,
        radio_range_m=float(data.get("radioRangeM", DEFAULT_RADIO_RANGE_M)),
        hive_range_m=float(data.get("hiveRangeM", DEFAULT_HIVE_RANGE_M)),
    )
    if build:
        builder.build(TopologyKind(data.get("topology", TopologyKind.PROXIMITY.value)))
    return topo, builder, data
