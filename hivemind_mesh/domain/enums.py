from __future__ import annotations

from enum import Enum


class DroneType(str, Enum):
    SCOUT = "Scout"
    STRIKER = "Striker"
    RELAY = "Relay"


class HiveState(str, Enum):
    STOP = "Stop"
    MOVE = "Move"
    ERROR = "Error"


class LinkState(str, Enum):
    ACTIVE = "Active"
    DEGRADED = "Degraded"
    DOWN = "Down"


class CommandType(str, Enum):
    STOP = "Stop"
    MOVE = "Move"
    GET_TELEMETRY = "GetTelemetry"
    FOLLOW_HIVE = "FollowHive"
    SET_TOPOLOGY = "SetTopology"
    UPDATE_EW_ZONES = "UpdateEwZones"
    CONNECT_PEER = "ConnectPeer"
    DISCONNECT_PEER = "DisconnectPeer"


class TopologyKind(str, Enum):
    STAR = "star"
    DOUBLE_STAR = "double_star"
    TREE = "tree"
    PROXIMITY = "proximity"
