"""Multi-seed robustness evaluation.

Regenerates every scenario under N seeds (optionally with fault-magnitude and
fault-onset jitter), ingests, runs RCA, scores with the strict metric, and
reports mean +/- std across seeds. Raw telemetry is deleted after each run
unless --keep is given (one full seed is ~550 MB).

    python3 -m midnight_ghost.evaluation.multiseed --seeds 10 --jitter 0.2
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import statistics
import sys
import time
from collections import defaultdict
from contextlib import redirect_stdout
from datetime import datetime, timezone

from simulator.engine import SimulationEngine
from simulator.hard_mode import harden
from simulator.models import ScenarioConfig
from simulator.scenarios import list_scenarios, get_scenario

from midnight_ghost.evaluation.__main__ import evaluate_scenario, run_ingestion

# Fault parameters that set a fault's magnitude, and the value meaning "off".
MAGNITUDE_PARAMS = {
    'multiplier': 1,
    'error_rate': 0.0,
    'leak_rate_mb_per_sec': 0,
    'connection_pool_size': None,
    'rate_multiplier': 1,
}


def apply_jitter(scenario: ScenarioConfig, rng: random.Random, jitter: float) -> None:
    """Scale every fault magnitude by U(1-j, 1+j) and shift the whole fault
    timeline by a common offset of up to j * (first fault onset).

    The timeline moves as one block so onset/recovery pairs never reorder;
    "off" values (multiplier=1, error_rate=0) are left alone so recoveries
    still recover.
    """
    if jitter <= 0 or not scenario.faults:
        return
    first = min(f.time_ms for f in scenario.faults)
    max_shift = int(first * jitter)
    shift = rng.randint(-max_shift, max_shift) if max_shift > 0 else 0
    for f in scenario.faults:
        f.time_ms = max(0, f.time_ms + shift)
        for key, off in MAGNITUDE_PARAMS.items():
            if key not in f.params or f.params[key] == off:
                continue
            val = f.params[key]
            scaled = val * rng.uniform(1 - jitter, 1 + jitter)
            if key == 'error_rate':
                scaled = min(max(scaled, 0.01), 1.0)
            elif key in ('multiplier', 'rate_multiplier'):
                scaled = max(scaled, 1.5)
            if isinstance(val, int) and not isinstance(val, bool):
                scaled = int(round(scaled))
            f.params[key] = scaled


def generate(name: str, seed: int, jitter: float, out_root: str, hard: bool = False,
             decoys: tuple[str, ...] | None = None) -> str:
    """Simulate and ingest one scenario variant; returns its directory."""
    scenario = get_scenario(name)
    scenario.seed = seed
    apply_jitter(scenario, random.Random(f'{name}:{seed}'), jitter)
    if hard:
        harden(scenario, random.Random(f'{name}:{seed}:hard'), decoys)

    with open(os.devnull, 'w') as devnull, redirect_stdout(devnull):
        engine = SimulationEngine(scenario)
        engine.run()
        engine.write_output(out_root)
        scenario_dir = os.path.join(out_root, name)
        run_ingestion(scenario_dir)
    return scenario_dir


def run_one(name: str, seed: int, jitter: float, out_root: str) -> dict:
    scenario_dir = generate(name, seed, jitter, out_root)
    result = evaluate_scenario(name, scenario_dir)
    result['seed'] = seed
    result['jitter'] = jitter
    return result


def _mean_std(xs: list[float]) -> tuple[float, float]:
    if not xs:
        return float('nan'), float('nan')
    return statistics.mean(xs), (statistics.stdev(xs) if len(xs) > 1 else 0.0)


def summarize(results: list[dict]) -> dict:
    by_seed: dict[int, list[dict]] = defaultdict(list)
    by_scenario: dict[str, list[dict]] = defaultdict(list)
    for r in results:
        by_seed[r['seed']].append(r)
        by_scenario[r['scenario']].append(r)

    def acc(rs, key='correct', filt=None):
        rs = [r for r in rs if filt is None or filt(r)]
        return sum(1 for r in rs if r[key]) / len(rs) if rs else None

    per_seed = {
        seed: {
            'strict': acc(rs),
            'lenient': acc(rs, 'correct_lenient'),
            'clean': acc(rs, filt=lambda r: not r['has_red_herrings']),
            'noisy': acc(rs, filt=lambda r: r['has_red_herrings']),
        }
        for seed, rs in sorted(by_seed.items())
    }

    overall = {}
    for key in ('strict', 'lenient', 'clean', 'noisy'):
        vals = [v[key] for v in per_seed.values() if v[key] is not None]
        m, s = _mean_std(vals)
        overall[key] = {'mean': m, 'std': s}

    per_scenario = {}
    for name, rs in sorted(by_scenario.items()):
        preds = defaultdict(int)
        for r in rs:
            preds[r['predicted']] += 1
        per_scenario[name] = {
            'accuracy': acc(rs),
            'n': len(rs),
            'expected': rs[0]['expected'],
            'has_red_herrings': rs[0]['has_red_herrings'],
            'category': rs[0]['category'],
            'predictions': dict(sorted(preds.items(), key=lambda kv: -kv[1])),
        }

    return {'overall': overall, 'per_seed': per_seed, 'per_scenario': per_scenario}


def print_report(summary: dict, n_seeds: int, jitter: float) -> None:
    o = summary['overall']
    print()
    print('=' * 72)
    print(f'  MULTI-SEED EVALUATION  seeds={n_seeds}  jitter={jitter}')
    print('=' * 72)
    for key, label in (('strict', 'Top-1 strict'), ('lenient', 'Top-1 lenient'),
                       ('clean', '  clean scenarios'), ('noisy', '  red-herring scenarios')):
        print(f'  {label:<24s} {o[key]["mean"]:.1%} +/- {o[key]["std"]:.1%}')
    print()
    print(f'  {"scenario":<28s} {"acc":>6s}  {"expected":<26s} predictions')
    for name, s in summary['per_scenario'].items():
        flag = '*' if s['has_red_herrings'] else ' '
        preds = ', '.join(f'{k}:{v}' for k, v in s['predictions'].items())
        print(f' {flag}{name:<28s} {s["accuracy"]:>6.0%}  {",".join(s["expected"]):<26s} {preds}')
    print('  (* = has red-herring or induced faults)')
    print('=' * 72)


def main() -> None:
    parser = argparse.ArgumentParser(description='Multi-seed robustness evaluation')
    parser.add_argument('--seeds', type=int, default=10, help='Number of seeds (default 10)')
    parser.add_argument('--seed-base', type=int, default=1000, help='First seed (default 1000)')
    parser.add_argument('--jitter', type=float, default=0.0,
                        help='Relative fault magnitude/onset jitter, e.g. 0.2 (default 0)')
    parser.add_argument('--filter', '-f', default=None, help='Comma-separated scenario names')
    parser.add_argument('--work-dir', default='output_multiseed',
                        help='Scratch directory for generated telemetry')
    parser.add_argument('--results', '-r', default='eval_results/multiseed',
                        help='Where to write results (default eval_results/multiseed)')
    parser.add_argument('--keep', action='store_true', help='Keep generated telemetry')
    args = parser.parse_args()

    names = list_scenarios()
    if args.filter:
        wanted = set(args.filter.split(','))
        names = [n for n in names if n in wanted]
        if not names:
            print(f'No matching scenarios for filter: {args.filter}', file=sys.stderr)
            sys.exit(1)

    seeds = list(range(args.seed_base, args.seed_base + args.seeds))
    results = []
    t0 = time.monotonic()
    for seed in seeds:
        out_root = os.path.join(args.work_dir, f'seed_{seed}')
        for name in names:
            r = run_one(name, seed, args.jitter, out_root)
            results.append(r)
            status = 'PASS' if r['correct'] else 'FAIL'
            print(f'  [{status}] seed={seed} {name:<28s} predicted={r["predicted"]:<12s} '
                  f'expected={",".join(r["expected"])}', flush=True)
            if not args.keep:
                shutil.rmtree(os.path.join(out_root, name), ignore_errors=True)
        if not args.keep:
            shutil.rmtree(out_root, ignore_errors=True)

    summary = summarize(results)
    print_report(summary, len(seeds), args.jitter)
    print(f'  Total time: {time.monotonic() - t0:.0f}s')

    os.makedirs(args.results, exist_ok=True)
    tag = f'seeds{len(seeds)}_jitter{args.jitter}'
    with open(os.path.join(args.results, f'{tag}.json'), 'w') as f:
        json.dump({
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'seeds': seeds,
            'jitter': args.jitter,
            'summary': summary,
            'runs': results,
        }, f, indent=2, default=str)
    with open(os.path.join(args.results, f'{tag}_per_scenario.csv'), 'w') as f:
        f.write('scenario,category,has_red_herrings,accuracy,n,expected\n')
        for name, s in summary['per_scenario'].items():
            f.write(f'{name},{s["category"]},{s["has_red_herrings"]},{s["accuracy"]:.4f},'
                    f'{s["n"]},{"|".join(s["expected"])}\n')
    print(f'  Results saved to {args.results}/{tag}.json')


if __name__ == '__main__':
    main()
