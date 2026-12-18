"""Adapter for published metric-based RCA methods from RCAEval
(https://github.com/phamquiluan/RCAEval): BARO, N-Sigma, epsilon-Diagnosis,
CIRCA and PC-PageRank. RCD is left out: it needs RCAEval's patched
causal-learn fork, which is not on PyPI.

Optional: needs ``pip install RCAEval numpy pandas scikit-learn
causal-learn scikit-network``. Methods are imported lazily, and
one that fails to import or crashes on a case returns no ranking (scored as
a miss) instead of stopping the run.

Each method gets a DataFrame with a ``time`` column (seconds) and one column
per ``<service>_<metric>`` (metric names shortened, see COLUMN_NAMES), plus the same metrics-detected incident start the
other baselines use (never the ground-truth injection time). The ranking of
metric columns is collapsed to services by first appearance.
"""
from __future__ import annotations

import importlib
import io
import warnings
from contextlib import redirect_stderr, redirect_stdout

from midnight_ghost.baselines.methods import SCORED_METRICS, Telemetry

METHODS = {
    'baro': ('RCAEval.e2e', 'baro'),
    'nsigma': ('RCAEval.e2e', 'nsigma'),
    'e_diagnosis': ('RCAEval.e2e', 'e_diagnosis'),
    'circa': ('RCAEval.e2e.circa', 'circa'),
    'pc_pagerank': ('RCAEval.e2e.pc_pagerank', 'pc_pagerank'),
}


def available() -> bool:
    try:
        importlib.import_module('RCAEval.e2e')
        importlib.import_module('pandas')
        return True
    except Exception:
        return False


# RCAEval expects single-token metric names (it splits columns on "_").
COLUMN_NAMES = {
    'cpu_usage': 'cpu',
    'memory_usage': 'mem',
    'connections_active': 'conn',
    'error_rate': 'err',
    'latency_multiplier': 'latency',
}


def to_dataframe(tel: Telemetry):
    import pandas as pd

    cols: dict[str, dict[int, float]] = {}
    for svc in tel.services:
        for metric in SCORED_METRICS:
            series = tel.metrics.get(svc, {}).get(metric, [])
            if series:
                cols[f'{svc}_{COLUMN_NAMES[metric]}'] = dict(series)
    times = sorted({t for c in cols.values() for t in c})
    df = pd.DataFrame({name: [c.get(t, float('nan')) for t in times]
                       for name, c in cols.items()})
    df = df.ffill().fillna(0.0)
    df.insert(0, 'time', [t / 1000.0 for t in times])
    return df


def _service_of(column: str, services: list[str]) -> str | None:
    for svc in sorted(services, key=len, reverse=True):
        if column.startswith(svc + '_'):
            return svc
    return None


def make_method(name: str):
    mod_name, fn_name = METHODS[name]

    def run(tel: Telemetry) -> list[str]:
        try:
            fn = getattr(importlib.import_module(mod_name), fn_name)
        except Exception:
            return []
        df = to_dataframe(tel)
        inject = tel.alert_ms / 1000.0
        try:
            with warnings.catch_warnings(), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                warnings.simplefilter('ignore')
                out = fn(df, inject_time=inject, dataset='midnight_ghost')
        except Exception:
            return []
        ranking: list[str] = []
        for col in out.get('ranks', []):
            svc = _service_of(str(col), tel.services)
            if svc and svc not in ranking:
                ranking.append(svc)
        return ranking

    run.__name__ = name
    return run


RCAEVAL_BASELINES = {f'rcaeval_{n}': make_method(n) for n in METHODS}
