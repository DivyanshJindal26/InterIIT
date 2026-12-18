"""Baseline root-cause localization methods.

All methods share one signature: ``method(tel: Telemetry) -> list[str]``,
returning every candidate service ranked most-suspect first. They see only
what a production RCA tool would: metrics, traces, k8s events and the static
call graph. The incident start is detected from metrics (first time any
service's error rate exceeds ALERT_THRESHOLD), never taken from ground truth.

Methods
-------
error_count      Most erroring service: number of ERROR spans in the incident.
error_origin     Deepest erroring span: ERROR spans with no ERROR child span,
                 i.e. where errors originate rather than propagate.
robust_z         BARO-style: per metric, robust z-score of incident values
                 against the pre-incident period (median / IQR, as sklearn's
                 RobustScaler); service score is the max over its metrics.
first_anomaly    Temporal: the service whose metrics leave normal range first.
span_latency     Trace latency: ratio of a service's median exclusive span time
                 (span duration minus its children's) in the incident to the
                 pre-incident median. Catches slow services that never error.
trace_pagerank   MicroRank-style personalized PageRank on the caller->callee
                 error graph built from traces: blame flows from callers to
                 the callees whose spans errored.
deploy_first     Change-aware heuristic: services with a deploy/config event
                 near the incident first, then by error_count.
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass, field

# Wall-clock origin used by the simulator (engine._wall_time).
BASE_EPOCH_MS = 1705329000000
ALERT_THRESHOLD = 0.10
SCORED_METRICS = ('cpu_usage', 'memory_usage', 'connections_active',
                  'error_rate', 'latency_multiplier')
CHANGE_REASONS = {'DeploymentUpdated', 'ConfigChanged', 'RollingUpdate',
                  'ScalingReplicaSet', 'Deployed'}


@dataclass
class Telemetry:
    services: list[str]
    call_graph: dict[str, list[str]]
    metrics: dict[str, dict[str, list[tuple[int, float]]]]
    spans: list[dict]
    k8s_events: list[dict]
    alert_ms: int
    end_ms: int
    children: dict[str, list[dict]] = field(default_factory=dict)


def _iter_spans(path: str):
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            doc = json.loads(line)
            for rs in doc.get('resourceSpans', []):
                attrs = {a['key']: a['value'].get('stringValue')
                         for a in rs.get('resource', {}).get('attributes', [])}
                svc = attrs.get('service.name', '')
                for ss in rs.get('scopeSpans', []):
                    for sp in ss.get('spans', []):
                        yield {
                            'service': svc,
                            'trace_id': sp['traceId'],
                            'span_id': sp['spanId'],
                            'parent_id': sp.get('parentSpanId', ''),
                            'error': sp.get('status', {}).get('code') != 'STATUS_CODE_OK',
                            't_ms': int(sp['startTimeUnixNano']) // 1_000_000 - BASE_EPOCH_MS,
                            'dur_ms': (int(sp['endTimeUnixNano'])
                                       - int(sp['startTimeUnixNano'])) / 1e6,
                        }


def _detect_alert(metrics, end_ms: int) -> int:
    first = None
    for per_metric in metrics.values():
        for t, v in per_metric.get('error_rate', []):
            if v > ALERT_THRESHOLD:
                if first is None or t < first:
                    first = t
                break
    return first if first is not None else end_ms // 2


def load_telemetry(scenario_dir: str) -> Telemetry:
    with open(os.path.join(scenario_dir, 'scenario_config.json')) as f:
        cfg = json.load(f)
    services = list(cfg['services'].keys())
    call_graph = cfg.get('call_graph', {})

    metrics: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    with open(os.path.join(scenario_dir, 'metrics', 'metrics.jsonl')) as f:
        for line in f:
            m = json.loads(line)
            metrics[m['service']][m['metric']].append((m['timestamp_ms'], m['value']))
    for per in metrics.values():
        for series in per.values():
            series.sort()

    spans = list(_iter_spans(os.path.join(scenario_dir, 'traces', 'traces.jsonl')))

    k8s = []
    k8s_path = os.path.join(scenario_dir, 'k8s_events', 'events.jsonl')
    if os.path.exists(k8s_path):
        with open(k8s_path) as f:
            k8s = [json.loads(l) for l in f if l.strip()]

    end_ms = int(cfg.get('duration_ms', 0))
    alert_ms = _detect_alert(metrics, end_ms)

    children: dict[str, list[dict]] = defaultdict(list)
    for s in spans:
        if s['parent_id']:
            children[s['parent_id']].append(s)

    return Telemetry(services, call_graph, metrics, spans, k8s, alert_ms, end_ms, children)


def _rank(scores: dict[str, float], services: list[str]) -> list[str]:
    # Ties keep the scenario's service order, so the result is deterministic.
    order = {s: i for i, s in enumerate(services)}
    return sorted(services, key=lambda s: (-scores.get(s, 0.0), order[s]))


def _incident_spans(tel: Telemetry):
    return (s for s in tel.spans if s['t_ms'] >= tel.alert_ms)


def error_count(tel: Telemetry) -> list[str]:
    scores: dict[str, float] = defaultdict(float)
    for s in _incident_spans(tel):
        if s['error']:
            scores[s['service']] += 1
    return _rank(scores, tel.services)


def error_origin(tel: Telemetry) -> list[str]:
    scores: dict[str, float] = defaultdict(float)
    for s in _incident_spans(tel):
        if not s['error']:
            continue
        if any(c['error'] for c in tel.children.get(s['span_id'], [])):
            continue
        scores[s['service']] += 1
    return _rank(scores, tel.services)


def _robust_scores(tel: Telemetry, svc: str) -> dict[str, list[tuple[int, float]]]:
    """Per metric, the robust-scaled incident series for one service."""
    out = {}
    for metric in SCORED_METRICS:
        series = tel.metrics.get(svc, {}).get(metric, [])
        if not series:
            continue
        base = [v for t, v in series if t < tel.alert_ms]
        if len(base) < 3:
            base = [v for _, v in series[:3]]
        base = sorted(base)
        n = len(base)
        med = base[n // 2]
        iqr = base[min(n - 1, (3 * n) // 4)] - base[n // 4]
        scale = iqr if iqr > 0 else 1.0  # sklearn RobustScaler convention
        out[metric] = [(t, abs(v - med) / scale) for t, v in series if t >= tel.alert_ms]
    return out


def robust_z(tel: Telemetry) -> list[str]:
    scores = {}
    for svc in tel.services:
        per = _robust_scores(tel, svc)
        scores[svc] = max((max((z for _, z in s), default=0.0) for s in per.values()),
                          default=0.0)
    return _rank(scores, tel.services)


def first_anomaly(tel: Telemetry) -> list[str]:
    # A service is anomalous at time t if its error rate exceeds the alert
    # threshold, its latency doubles, or it stops being healthy.
    first: dict[str, int] = {}
    for svc in tel.services:
        m = tel.metrics.get(svc, {})
        times = []
        for metric, test in (('error_rate', lambda v: v > ALERT_THRESHOLD),
                             ('latency_multiplier', lambda v: v > 2.0),
                             ('status', lambda v: v >= 2)):
            for t, v in m.get(metric, []):
                if test(v):
                    times.append(t)
                    break
        if times:
            first[svc] = min(times)
    big = 10 ** 12
    scores = {s: -(first.get(s, big)) for s in tel.services}
    return _rank(scores, tel.services)


def span_latency(tel: Telemetry) -> list[str]:
    excl: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for s in tel.spans:
        child = sum(c['dur_ms'] for c in tel.children.get(s['span_id'], []))
        excl[s['service']].append((s['t_ms'], max(0.0, s['dur_ms'] - child)))

    def median(xs):
        xs = sorted(xs)
        return xs[len(xs) // 2] if xs else 0.0

    scores = {}
    for svc in tel.services:
        pts = excl.get(svc, [])
        before = [d for t, d in pts if t < tel.alert_ms]
        after = [d for t, d in pts if t >= tel.alert_ms]
        if not after:
            continue
        if len(before) < 3:
            # Few healthy spans survive tail sampling: fall back to the
            # service's fastest decile as its normal latency.
            allv = sorted(d for _, d in pts)
            before = allv[:max(1, len(allv) // 10)]
        scores[svc] = median(after) / max(median(before), 1e-3)
    return _rank(scores, tel.services)


def trace_pagerank(tel: Telemetry, damping: float = 0.85, iters: int = 100) -> list[str]:
    span_by_id = {s['span_id']: s for s in tel.spans}
    edge_total: dict[tuple[str, str], int] = defaultdict(int)
    edge_err: dict[tuple[str, str], int] = defaultdict(int)
    err_count: dict[str, float] = defaultdict(float)
    for s in _incident_spans(tel):
        if s['error']:
            err_count[s['service']] += 1
        parent = span_by_id.get(s['parent_id'])
        if not parent or parent['service'] == s['service']:
            continue
        key = (parent['service'], s['service'])
        edge_total[key] += 1
        if s['error']:
            edge_err[key] += 1

    nodes = tel.services
    out_w: dict[str, dict[str, float]] = defaultdict(dict)
    for (a, b), tot in edge_total.items():
        w = edge_err[(a, b)] / tot
        if w > 0:
            out_w[a][b] = w

    total_err = sum(err_count.values())
    if total_err == 0:
        pers = {n: 1 / len(nodes) for n in nodes}
    else:
        pers = {n: err_count.get(n, 0) / total_err for n in nodes}

    rank = dict(pers)
    for _ in range(iters):
        nxt = {n: (1 - damping) * pers[n] for n in nodes}
        for a in nodes:
            outs = out_w.get(a)
            if outs:
                z = sum(outs.values())
                for b, w in outs.items():
                    nxt[b] += damping * rank[a] * w / z
            else:
                # Dangling node (no erroring callees): it keeps its own mass,
                # which is what makes leaf-most erroring services accumulate.
                nxt[a] += damping * rank[a]
        rank = nxt
    return _rank(rank, nodes)


def deploy_first(tel: Telemetry) -> list[str]:
    window_start = tel.alert_ms - 10 * 60 * 1000
    changed = {e['service'] for e in tel.k8s_events
               if e.get('reason') in CHANGE_REASONS
               and window_start <= e.get('timestamp_ms', 0) <= tel.end_ms}
    base = error_count(tel)
    return [s for s in base if s in changed] + [s for s in base if s not in changed]


BASELINES = {
    'error_count': error_count,
    'error_origin': error_origin,
    'robust_z': robust_z,
    'first_anomaly': first_anomaly,
    'span_latency': span_latency,
    'trace_pagerank': trace_pagerank,
    'deploy_first': deploy_first,
}
