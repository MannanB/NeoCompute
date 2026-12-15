"""A hyperparameter sweep: many small CPU jobs at once, wherever they're cheapest.

    python examples/sweep.py                # 24 trials
    python examples/sweep.py --trials 100 --plan

Shows: ``Image.pip_install``, ``Function.map`` with ``return_exceptions`` and
``max_concurrency``, ``nc.plan`` and ``nc.quotas`` to see where jobs would go and
what free credit is left, before running any;
``max_attempts``, and what a sweep cost afterwards (``ncpt spend --by function``).

Runs on any provider, including this machine (``provider = "local"``, with
scikit-learn installed here).
"""

from __future__ import annotations

import argparse
import random

import neocompute as nc

app = nc.App("sweep", image=nc.Image.python().pip_install("scikit-learn>=1.5"))


@app.function(cpu=2, memory=4, timeout=600, max_attempts=2)
def trial(params: dict) -> dict:
    """Train one model and score it with 3-fold cross-validation."""
    from sklearn.datasets import load_digits
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.model_selection import cross_val_score

    if params["learning_rate"] > 0.9:
        raise ValueError("learning rate too high: this trial fails on purpose, to show return_exceptions")
    x, y = load_digits(return_X_y=True)
    model = HistGradientBoostingClassifier(**params, random_state=0)
    scores = cross_val_score(model, x, y, cv=3)
    return {**params, "accuracy": float(scores.mean())}


def sample(rng: random.Random) -> dict:
    return {
        "learning_rate": round(10 ** rng.uniform(-2.5, 0), 4),
        "max_depth": rng.choice([3, 5, 8, None]),
        "max_leaf_nodes": rng.choice([15, 31, 63]),
        "l2_regularization": round(10 ** rng.uniform(-4, 0), 5),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trials", type=int, default=24)
    parser.add_argument("--parallel", type=int, default=8, help="jobs running at once")
    parser.add_argument("--plan", action="store_true", help="show where the jobs would run, then stop")
    args = parser.parse_args()

    if args.plan:
        # Submits nothing: the ranked offers, then every rejected one and why.
        print(nc.plan(cpu=2, memory=4, timeout=600).explain())
        for q in nc.quotas():  # free credits, and what running jobs hold
            print(f"{q.provider}/{q.name}: ${q.remaining:.2f} of ${q.limit:.2f} left")
        return

    rng = random.Random(0)
    grid = [sample(rng) for _ in range(args.trials)]
    results = trial.map(grid, return_exceptions=True, max_concurrency=args.parallel)

    ok = sorted((r for r in results if isinstance(r, dict)), key=lambda r: -r["accuracy"])
    failed = [r for r in results if isinstance(r, BaseException)]
    print(f"{len(ok)} trials finished, {len(failed)} failed")
    for exc in failed[:3]:
        print(f"  {type(exc).__name__}: {exc}".splitlines()[0])
    for r in ok[:5]:
        print(f"  {r['accuracy']:.4f}  {r}")
    print("\nWhat it cost: ncpt spend --by function")


if __name__ == "__main__":
    main()
