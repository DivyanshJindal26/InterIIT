"""Baseline RCA methods for comparison.

Every baseline reads the simulator's raw output (metrics, traces, k8s events)
directly, so it is independent of the Midnight Ghost ingestion pipeline, and
returns services ranked most-suspect first.
"""
from midnight_ghost.baselines.methods import BASELINES, Telemetry, load_telemetry

__all__ = ['BASELINES', 'Telemetry', 'load_telemetry']
