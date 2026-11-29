"""CLI entry point for the headless end-to-end gamer simulation suite."""

from __future__ import annotations

import os
import sys

# Ensure headless vgamepad compatibility is active before importing main
os.environ.setdefault("VGAMEPAD_SKIP_VIGEMBUS_INSTALL", "1")

from sim.scenarios import run_all_scenarios


def main() -> int:
    print("=" * 72)
    print("  xbox-control Headless End-to-End Gamer Simulation Suite")
    print("=" * 72)

    results = run_all_scenarios()
    total_violations = 0

    for res in results:
        status = "PASS" if res.passed else "FAIL"
        print(
            f"[{status}] {res.name:<52} "
            f"sim={res.virtual_duration_sec:6.1f}s  wall={res.wall_duration_sec:5.2f}s  "
            f"frames={res.committed_frames}"
        )
        for note in res.notes:
            print(f"       note: {note}")
        for v in res.violations:
            total_violations += 1
            t_str = f" (t={v.virtual_time:.3f}s)" if v.virtual_time is not None else ""
            print(f"       [{v.severity}] {v.title}{t_str}: {v.detail}")

    print("-" * 72)
    passed_count = sum(1 for r in results if r.passed)
    print(
        f"Summary: {passed_count}/{len(results)} scenarios passed, "
        f"{total_violations} invariant violation(s)."
    )
    return 0 if total_violations == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
