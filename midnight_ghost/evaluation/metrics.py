from __future__ import annotations

from collections import defaultdict


def _fault_role(fault: dict) -> str:
    # Older ground_truth.json files carry no role: treat every non-rollback
    # fault as a root cause (the original, lenient behaviour).
    if 'role' in fault:
        return fault['role']
    return 'recovery' if fault.get('type') == 'rollback' else 'root_cause'


def extract_ground_truth_targets(ground_truth: dict) -> set[str]:
    """Strict targets: services hit by a root-cause fault only."""
    if 'root_causes' in ground_truth:
        return set(ground_truth['root_causes'])
    return {f['target'] for f in ground_truth.get('faults', [])
            if _fault_role(f) == 'root_cause'}


def extract_any_fault_targets(ground_truth: dict) -> set[str]:
    """Lenient targets: any service that had any fault injected, red herrings
    and induced faults included. Kept only to compare against the old metric."""
    return {f['target'] for f in ground_truth.get('faults', [])
            if _fault_role(f) != 'recovery'}


def derive_category(ground_truth: dict) -> str:
    fault_types = set()
    for fault in ground_truth.get('faults', []):
        if _fault_role(fault) == 'root_cause':
            fault_types.add(fault['type'])

    if 'config_change' in fault_types:
        return 'deployment'
    if 'memory_leak' in fault_types:
        return 'exhaustion'
    if 'kill' in fault_types and 'latency_spike' not in fault_types and 'error_injection' not in fault_types:
        return 'kill'
    if 'latency_spike' in fault_types and len(fault_types) == 1:
        return 'latency'
    if 'error_injection' in fault_types and len(fault_types) == 1:
        return 'error_injection'
    return 'compound'


def has_red_herrings(ground_truth: dict) -> bool:
    return any(_fault_role(f) in ('red_herring', 'induced')
               for f in ground_truth.get('faults', []))


def compute_aggregate_metrics(results: list[dict]) -> dict:
    total = len(results)
    correct = sum(1 for r in results if r['correct'])
    top3 = sum(1 for r in results if r['predicted_rank'] is not None and r['predicted_rank'] <= 3)

    reciprocal_ranks = []
    for r in results:
        if r['predicted_rank'] is not None:
            reciprocal_ranks.append(1.0 / r['predicted_rank'])
        else:
            reciprocal_ranks.append(0.0)
    mrr = sum(reciprocal_ranks) / max(len(reciprocal_ranks), 1)

    categories: dict[str, dict] = defaultdict(lambda: {'correct': 0, 'total': 0})
    for r in results:
        cat = r['category']
        categories[cat]['total'] += 1
        if r['correct']:
            categories[cat]['correct'] += 1
    for cat in categories:
        t = categories[cat]['total']
        categories[cat]['accuracy'] = categories[cat]['correct'] / t if t > 0 else 0.0

    cal = {
        'high': {'total': 0, 'correct': 0},
        'medium': {'total': 0, 'correct': 0},
        'low': {'total': 0, 'correct': 0},
    }
    for r in results:
        conf = r['confidence']
        if conf >= 0.8:
            bucket = 'high'
        elif conf >= 0.5:
            bucket = 'medium'
        else:
            bucket = 'low'
        cal[bucket]['total'] += 1
        if r['correct']:
            cal[bucket]['correct'] += 1
    for bucket in cal:
        t = cal[bucket]['total']
        cal[bucket]['accuracy'] = cal[bucket]['correct'] / t if t > 0 else None

    budgets = [r['budget_used'] for r in results]
    times = [r['time_seconds'] for r in results]

    failures = [r for r in results if not r['correct']]
    lenient = sum(1 for r in results if r.get('correct_lenient', r['correct']))

    noisy = [r for r in results if r.get('has_red_herrings')]
    clean = [r for r in results if not r.get('has_red_herrings')]

    def _acc(rs):
        return sum(1 for r in rs if r['correct']) / len(rs) if rs else None

    return {
        'total': total,
        'top1_accuracy': correct / total if total > 0 else 0.0,
        'top1_correct': correct,
        'top1_lenient_accuracy': lenient / total if total > 0 else 0.0,
        'top1_lenient_correct': lenient,
        'clean_accuracy': _acc(clean),
        'clean_total': len(clean),
        'noisy_accuracy': _acc(noisy),
        'noisy_total': len(noisy),
        'top3_accuracy': top3 / total if total > 0 else 0.0,
        'top3_correct': top3,
        'mrr': round(mrr, 3),
        'per_category': dict(categories),
        'confidence_calibration': cal,
        'budget': {
            'mean': round(sum(budgets) / len(budgets), 1) if budgets else 0,
            'max': max(budgets) if budgets else 0,
            'min': min(budgets) if budgets else 0,
        },
        'time': {
            'mean_seconds': round(sum(times) / len(times), 2) if times else 0,
            'max_seconds': round(max(times), 2) if times else 0,
        },
        'failures': failures,
    }
