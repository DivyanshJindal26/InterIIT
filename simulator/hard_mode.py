"""Hard mode: add strong but harmless red herrings to any scenario.

The hand-written red herrings in scenarios.py are mostly much smaller than
the real faults, so "pick the biggest anomaly" sees through them. In
production the misleading signals are often loud and unrelated. ``harden``
adds four such decoys around the first root-cause onset T, each labelled
``red_herring`` and each chosen so that it cannot affect user requests:

innocent_deploy   A deploy (version bump only, no config change) on a
                  non-root service on the request path, 3 s before T.
                  Misleads change-aware methods.
quiet_latency     A latency spike on a non-root backend sized to stay under
                  the 100 ms caller timeout, so callers never fail. Gives a
                  big latency anomaly on the request path. Never placed on a
                  callee of a root cause: load from the fault can push it
                  over the timeout there.
offpath_latency   A 300x latency spike on the monitoring service, which no
                  request calls. Biggest metric anomaly in the system.
memory_creep      A memory leak on a non-root service that grows memory by
                  about 0.45 over the run but never reaches OOM.

Use ``validate_harmless`` (or ``python -m simulator.hard_mode``) to check
that hardening leaves user-facing error counts unchanged.
"""
from __future__ import annotations

import random

from simulator.models import FaultEvent, ScenarioConfig, SERVICE_DEFAULTS
from simulator.scenarios import resolve_role

ON_PATH = ["gateway", "payments", "auth", "redis", "db", "user-store"]
BACKENDS = ["redis", "db", "user-store"]
OFF_PATH = "monitoring"
# Callee latency above this makes callers time out (engine physics/traces).
CALLER_TIMEOUT_MS = 100
QUIET_LATENCY_MS = 60

_BASE_LATENCY = {c.name: c.base_latency_ms for c in SERVICE_DEFAULTS}


def _roots(scenario: ScenarioConfig) -> set[str]:
    return {f.target for f in scenario.faults if resolve_role(f) == "root_cause"}


def _onset(scenario: ScenarioConfig) -> int:
    times = [f.time_ms for f in scenario.faults if resolve_role(f) == "root_cause"]
    return min(times) if times else scenario.duration_ms // 4


def _rh(time_ms: int, target: str, fault_type: str, params: dict) -> FaultEvent:
    return FaultEvent(time_ms=max(0, time_ms), target=target,
                      fault_type=fault_type, params=params, role="red_herring")


def _rec(time_ms: int, target: str, fault_type: str, params: dict) -> FaultEvent:
    return FaultEvent(time_ms=time_ms, target=target, fault_type=fault_type,
                      params=params, role="recovery")


DECOYS = ("quiet_latency", "memory_creep", "innocent_deploy", "offpath_latency")


def harden(scenario: ScenarioConfig, rng: random.Random,
           decoys: tuple[str, ...] | None = None) -> ScenarioConfig:
    """Add decoys (default: all of DECOYS) to ``scenario`` in place."""
    decoys = DECOYS if decoys is None else tuple(decoys)
    unknown = set(decoys) - set(DECOYS)
    if unknown:
        raise ValueError(f"unknown decoys: {sorted(unknown)}; choose from {DECOYS}")
    roots = _roots(scenario)
    t = _onset(scenario)
    dur = scenario.duration_ms
    extra: list[FaultEvent] = []

    # Pick targets so that no decoy hits a root-cause service and no two
    # decoys share a service (one clear lure per signal type).
    used: set[str] = set(roots)

    def pick(pool: list[str]) -> str | None:
        options = [s for s in pool if s not in used]
        if not options:
            return None
        choice = rng.choice(options)
        used.add(choice)
        return choice

    root_callees = {d for c in SERVICE_DEFAULTS if c.name in roots for d in c.dependencies}
    svc = pick([b for b in BACKENDS if b not in root_callees])
    if svc and "quiet_latency" in decoys:
        mult = max(2, int(QUIET_LATENCY_MS / _BASE_LATENCY[svc]))
        end = min(dur - 1000, t + 40_000)
        extra.append(_rh(t - 2_000, svc, "latency_spike", {"multiplier": mult}))
        extra.append(_rec(end, svc, "latency_spike", {"multiplier": 1}))

    svc = pick([s for s in ON_PATH if s != "payments"])  # avoid Java GC side effects
    if svc and "memory_creep" in decoys:
        run_s = max(1.0, (dur - max(0, t - 5_000)) / 1000)
        rate = round(0.45 / run_s * 1000, 2)  # ~+0.45 memory by the end
        extra.append(_rh(t - 5_000, svc, "memory_leak", {"leak_rate_mb_per_sec": rate}))

    svc = pick(ON_PATH)
    if svc and "innocent_deploy" in decoys:
        extra.append(_rh(t - 3_000, svc, "config_change", {"version": "v2.5.0-hotfix"}))

    if "offpath_latency" in decoys:
        end = min(dur - 1000, t + 30_000)
        extra.append(_rh(t, OFF_PATH, "latency_spike", {"multiplier": 300}))
        extra.append(_rec(end, OFF_PATH, "latency_spike", {"multiplier": 1}))

    scenario.faults = sorted(scenario.faults + extra, key=lambda f: f.time_ms)
    return scenario


def validate_harmless(name: str, seeds=(1, 2, 3)) -> tuple[float, float]:
    """Mean user-facing error spans (gateway) without vs with hardening."""
    from simulator.engine import SimulationEngine
    from simulator.scenarios import get_scenario

    totals = [0, 0]
    for seed in seeds:
        for i, hard in enumerate((False, True)):
            sc = get_scenario(name)
            sc.seed = seed
            if hard:
                harden(sc, random.Random(f"{name}:{seed}:hard"))
            eng = SimulationEngine(sc)
            eng.run()
            totals[i] += sum(1 for s in eng.all_spans
                             if s.service_name == "gateway" and s.is_error)
    return totals[0] / len(seeds), totals[1] / len(seeds)


if __name__ == "__main__":
    from simulator.scenarios import list_scenarios

    print(f"{'scenario':<28s} {'base':>7s} {'hard':>7s} {'delta':>7s}")
    for n in list_scenarios():
        b, h = validate_harmless(n)
        d = (h - b) / max(b, 1)
        print(f"{n:<28s} {b:>7.0f} {h:>7.0f} {d:>+7.1%}")
