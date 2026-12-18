"""Compare Midnight Ghost against baseline RCA methods.

For every scenario x seed (optionally with fault jitter) this generates the
telemetry once, runs every method on it, and scores rankings against the
strict ground truth (true root causes only).

Metrics
-------
AC@k   fraction of runs where a true root cause is in the top k.
Avg@5  mean of AC@1..AC@5 (the usual RCA summary metric).

The random baseline is computed analytically: with |S| candidate services
and |R| root causes, AC@k = 1 - C(|S|-|R|, k) / C(|S|, k).

    python3 -m midnight_ghost.evaluation.compare --seeds 5 --jitter 0.2
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from math import comb

from simulator.scenarios import list_scenarios

from midnight_ghost.analysis.orchestrator import run_rca
from midnight_ghost.baselines import BASELINES, load_telemetry
from midnight_ghost.baselines import rcaeval_adapter
from midnight_ghost.evaluation.metrics import (
    extract_ground_truth_targets,
    has_red_herrings,
)
from midnight_ghost.evaluation.multiseed import generate
from midnight_ghost.query.api import QueryAPI

KS = (1, 2, 3, 4, 5)
OURS = 'midnight_ghost'


def midnight_ghost_ranking(scenario_dir: str, services: list[str]) -> list[str]:
    with open(os.path.join(scenario_dir, 'scenario_config.json')) as f:
        cfg = json.load(f)
    api = QueryAPI(os.path.join(scenario_dir, 'event_store'),
                   os.path.join(scenario_dir, 'indexes'))
    report = run_rca(api, cfg, scenario_dir)
    ranking = [report.root_cause.service]
    ranking += [c.service for c in report.candidates if c.service not in ranking]
    # Services the pipeline never considered go last, in a fixed order.
    ranking += [s for s in services if s not in ranking]
    return ranking


def ac_at_k(ranking: list[str], roots: set[str]) -> dict[int, bool]:
    return {k: any(s in roots for s in ranking[:k]) for k in KS}


def random_ac(n_services: int, n_roots: int) -> dict[int, float]:
    out = {}
    for k in KS:
        k_eff = min(k, n_services)
        miss = comb(n_services - n_roots, k_eff) / comb(n_services, k_eff)
        out[k] = 1 - miss
    return out


def score_variant(name: str, scenario_dir: str, methods: dict) -> list[dict]:
    with open(os.path.join(scenario_dir, 'ground_truth.json')) as f:
        gt = json.load(f)
    roots = extract_ground_truth_targets(gt)
    noisy = has_red_herrings(gt)

    tel = load_telemetry(scenario_dir)
    services = tel.services

    rows = []
    rankings = {OURS: midnight_ghost_ranking(scenario_dir, services)}
    for method, fn in methods.items():
        rankings[method] = fn(tel)

    for method, ranking in rankings.items():
        acc = ac_at_k(ranking, roots)
        rows.append({
            'scenario': name, 'method': method, 'noisy': noisy,
            'top1': ranking[0] if ranking else '-', 'expected': sorted(roots),
            **{f'ac{k}': float(v) for k, v in acc.items()},
        })

    r = random_ac(len(services), len(roots & set(services)))
    rows.append({
        'scenario': name, 'method': 'random', 'noisy': noisy,
        'top1': '-', 'expected': sorted(roots),
        **{f'ac{k}': v for k, v in r.items()},
    })
    return rows


def aggregate(rows: list[dict]) -> dict:
    """Per method: AC@k and Avg@5 overall / clean / noisy, as mean +/- std
    across seeds (each seed's value is the mean over its scenarios)."""
    out: dict[str, dict] = {}
    methods = sorted({r['method'] for r in rows})
    for method in methods:
        mrows = [r for r in rows if r['method'] == method]
        res = {}
        for subset, filt in (('all', lambda r: True),
                             ('clean', lambda r: not r['noisy']),
                             ('noisy', lambda r: r['noisy'])):
            by_seed: dict[int, list[dict]] = defaultdict(list)
            for r in mrows:
                if filt(r):
                    by_seed[r['seed']].append(r)
            if not by_seed:
                continue
            stats = {}
            for key in [f'ac{k}' for k in KS] + ['avg5']:
                per_seed = []
                for rs in by_seed.values():
                    if key == 'avg5':
                        vals = [sum(r[f'ac{k}'] for k in KS) / len(KS) for r in rs]
                    else:
                        vals = [r[key] for r in rs]
                    per_seed.append(sum(vals) / len(vals))
                mean = statistics.mean(per_seed)
                std = statistics.stdev(per_seed) if len(per_seed) > 1 else 0.0
                stats[key] = {'mean': mean, 'std': std}
            res[subset] = stats
        out[method] = res
    return out


def per_scenario_table(rows: list[dict]) -> dict[str, dict[str, float]]:
    table: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        table[r['scenario']][r['method']].append(r['ac1'])
    return {sc: {m: sum(v) / len(v) for m, v in d.items()} for sc, d in sorted(table.items())}


def print_report(agg: dict, table: dict, seeds: int, jitter: float, methods: dict,
                 hard: bool = False) -> None:
    order = [OURS] + list(methods) + ['random']
    print()
    print('=' * 93)
    print(f'  METHOD COMPARISON  seeds={seeds}  jitter={jitter}  hard={hard}  (strict ground truth)')
    print('=' * 93)
    print(f'  {"method":<22s} {"AC@1":>13s} {"AC@3":>13s} {"Avg@5":>13s} '
          f'{"AC@1 clean":>12s} {"AC@1 noisy":>12s}')
    for m in order:
        if m not in agg:
            continue
        a = agg[m]

        def f(sub, key):
            if sub not in a:
                return 'n/a'
            return f'{a[sub][key]["mean"]:.1%}±{a[sub][key]["std"]:.1%}'
        print(f'  {m:<22s} {f("all", "ac1"):>13s} {f("all", "ac3"):>13s} '
              f'{f("all", "avg5"):>13s} {f("clean", "ac1"):>12s} {f("noisy", "ac1"):>12s}')
    print()
    short = {OURS: 'ours', 'error_count': 'errc', 'error_origin': 'orig',
             'robust_z': 'rz', 'first_anomaly': 'first', 'span_latency': 'lat',
             'trace_pagerank': 'pr',
             'deploy_first': 'dep', 'random': 'rand',
             'rcaeval_baro': 'baro', 'rcaeval_nsigma': 'nsig',
             'rcaeval_e_diagnosis': 'eps', 'rcaeval_circa': 'circa',
             'rcaeval_pc_pagerank': 'pcpr'}
    print('  AC@1 per scenario')
    print(f'  {"scenario":<26s}' + ''.join(f'{short[m]:>7s}' for m in order))
    for sc, d in table.items():
        print(f'  {sc:<26s}' + ''.join(f'{d.get(m, float("nan")):>7.0%}' for m in order))
    print('=' * 93)


def main() -> None:
    parser = argparse.ArgumentParser(description='Compare RCA methods')
    parser.add_argument('--seeds', type=int, default=5)
    parser.add_argument('--seed-base', type=int, default=1000)
    parser.add_argument('--jitter', type=float, default=0.0)
    parser.add_argument('--filter', '-f', default=None)
    parser.add_argument('--work-dir', default='output_multiseed')
    parser.add_argument('--results', '-r', default='eval_results/comparison')
    parser.add_argument('--hard', action='store_true',
                        help='Add strong but harmless red herrings (simulator.hard_mode)')
    parser.add_argument('--decoys', default=None,
                        help='With --hard: comma-separated subset of decoys '
                             '(quiet_latency, memory_creep, innocent_deploy, offpath_latency)')
    parser.add_argument('--no-rcaeval', action='store_true',
                        help='Skip RCAEval methods even if installed')
    args = parser.parse_args()

    decoys = tuple(args.decoys.split(',')) if args.decoys else None
    if decoys and not args.hard:
        parser.error('--decoys needs --hard')
    hard_tag = ('_hard' + ('-' + '-'.join(decoys) if decoys else '')) if args.hard else ''

    methods = dict(BASELINES)
    if not args.no_rcaeval:
        if rcaeval_adapter.available():
            methods.update(rcaeval_adapter.RCAEVAL_BASELINES)
        else:
            print('RCAEval not installed: skipping its methods', file=sys.stderr)

    names = list_scenarios()
    if args.filter:
        wanted = set(args.filter.split(','))
        names = [n for n in names if n in wanted]
        if not names:
            print(f'No matching scenarios for filter: {args.filter}', file=sys.stderr)
            sys.exit(1)

    seeds = list(range(args.seed_base, args.seed_base + args.seeds))
    rows: list[dict] = []
    t0 = time.monotonic()
    for seed in seeds:
        out_root = os.path.join(args.work_dir,
                                f'cmp_seed_{seed}_j{args.jitter}{hard_tag}')
        for name in names:
            scenario_dir = generate(name, seed, args.jitter, out_root,
                                    hard=args.hard, decoys=decoys)
            for r in score_variant(name, scenario_dir, methods):
                r['seed'] = seed
                rows.append(r)
            shutil.rmtree(scenario_dir, ignore_errors=True)
            print(f'  seed={seed} {name}', flush=True)
        shutil.rmtree(out_root, ignore_errors=True)

    agg = aggregate(rows)
    table = per_scenario_table(rows)
    print_report(agg, table, len(seeds), args.jitter, methods, args.hard)
    print(f'  Total time: {time.monotonic() - t0:.0f}s')

    os.makedirs(args.results, exist_ok=True)
    tag = f'seeds{len(seeds)}_jitter{args.jitter}{hard_tag}'
    with open(os.path.join(args.results, f'{tag}.json'), 'w') as f:
        json.dump({
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'seeds': seeds, 'jitter': args.jitter, 'hard': args.hard,
            'decoys': list(decoys) if decoys else None,
            'aggregate': agg, 'per_scenario_ac1': table, 'rows': rows,
        }, f, indent=2)
    with open(os.path.join(args.results, f'{tag}_summary.csv'), 'w') as f:
        f.write('method,subset,ac1,ac1_std,ac3,ac3_std,avg5,avg5_std\n')
        for m, a in agg.items():
            for sub, st in a.items():
                f.write(f'{m},{sub},{st["ac1"]["mean"]:.4f},{st["ac1"]["std"]:.4f},'
                        f'{st["ac3"]["mean"]:.4f},{st["ac3"]["std"]:.4f},'
                        f'{st["avg5"]["mean"]:.4f},{st["avg5"]["std"]:.4f}\n')
    print(f'  Results saved to {args.results}/{tag}.json')


if __name__ == '__main__':
    main()
