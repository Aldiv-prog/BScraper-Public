"""
BScraper Autonomous Tuning Test Runner
======================================
Runs the three-phase parameter sweep described in GitHub issue #21.

Usage
-----
    python tuning/run_tuning_tests.py [--phase 1] [--config config.yaml]

Options
    --phase     Which test phase to run: 1, 2, 3, or 'all' (default: all)
    --config    Path to config.yaml (default: config.yaml)
    --dry-run   Print the test matrix without executing anything

What it does
------------
1. Backs up config.yaml → config.yaml.tuning_backup
2. For each test run:
   a. Writes a modified config.yaml with the test parameters
   b. Invokes main.py with the appropriate --phase flag
   c. Captures: wall-clock time, essay word count, trait count,
      avg/top confidence, timeout errors, chunks generated
3. Restores config.yaml from backup
4. Writes results to:
   - tuning/results/tuning_results.json  (full machine-readable data)
   - tuning/results/tuning_report.md     (markdown tables, ready to paste into issue #21)

Notes
-----
- Requires an existing scraping session (output/scraping_session.json).
  Run a full scrape first, then use this script for analysis phases only.
- Ollama must be running before the script is started.
- Phase 2 and 3 only test the parameter that was best in the previous phase.
  If you are running phases individually, pass --best-chunk and --best-traits
  on the command line (see --help).
"""

import argparse
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent          # repo root
CONFIG_PATH = ROOT / "config.yaml"
BACKUP_PATH = ROOT / "config.yaml.tuning_backup"
RESULTS_DIR = ROOT / "tuning" / "results"
JSON_RESULTS = RESULTS_DIR / "tuning_results.json"
MD_REPORT    = RESULTS_DIR / "tuning_report.md"
MAIN_PY      = ROOT / "main.py"
ESSAY_PATH   = ROOT / "output" / "essay.txt"
TRAITS_PATH  = ROOT / "output" / "traits.json"
LOG_PATH     = ROOT / "logs" / "scraper.log"

# ---------------------------------------------------------------------------
# Test matrices  (issue #21)
# ---------------------------------------------------------------------------
PHASE1_RUNS = [
    {"id": "R1", "max_chars_per_chunk": 40000},
    {"id": "R2", "max_chars_per_chunk": 25000},
    {"id": "R3", "max_chars_per_chunk": 20000},
    {"id": "R4", "max_chars_per_chunk": 15000},
    {"id": "R5", "max_chars_per_chunk": 10000},
    {"id": "R6", "max_chars_per_chunk":  7500},
]

PHASE2_RUNS = [
    {"id": "T1", "traits_per_chunk": 3},
    {"id": "T2", "traits_per_chunk": 5},
    {"id": "T3", "traits_per_chunk": 8},
    {"id": "T4", "traits_per_chunk": 10},
]

PHASE3_RUNS = [
    {"id": "S1", "chunk_summary_words": 100},
    {"id": "S2", "chunk_summary_words": 200},
    {"id": "S3", "chunk_summary_words": 300},
    {"id": "S4", "chunk_summary_words": 400},
]


# ---------------------------------------------------------------------------
# YAML helpers  — preserve comments as best we can via ruamel if available,
#                 fall back to plain PyYAML otherwise.
# ---------------------------------------------------------------------------

def _load_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _save_yaml(data: Dict[str, Any], path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)


def _patch_config(
    base: Dict[str, Any],
    max_chars_per_chunk: Optional[int] = None,
    chunk_summary_words: Optional[int] = None,
    traits_per_chunk: Optional[int] = None,
) -> Dict[str, Any]:
    """Return a deep-copied config with the specified fields overwritten."""
    cfg = copy.deepcopy(base)
    if max_chars_per_chunk is not None:
        cfg.setdefault("summarizer", {})["max_chars_per_chunk"] = max_chars_per_chunk
    if chunk_summary_words is not None:
        cfg.setdefault("summarizer", {})["chunk_summary_words"] = chunk_summary_words
    if traits_per_chunk is not None:
        cfg.setdefault("traits", {})["traits_per_chunk"] = traits_per_chunk
    return cfg


# ---------------------------------------------------------------------------
# Metric extraction helpers
# ---------------------------------------------------------------------------

def _count_words(path: Path) -> int:
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8", errors="replace")
    return len(text.split())


def _read_traits(path: Path) -> Tuple[int, float, int]:
    """Return (trait_count, avg_confidence, top_confidence)."""
    if not path.exists():
        return 0, 0.0, 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        traits = data.get("traits", [])
        if not traits:
            return 0, 0.0, 0
        confidences = [t.get("confidence", 0) for t in traits]
        return (
            len(traits),
            round(sum(confidences) / len(confidences), 1),
            max(confidences),
        )
    except Exception:
        return 0, 0.0, 0


def _count_chunks_from_log(log_path: Path, run_start_ts: float) -> int:
    """
    Parse the Ollama trait-chunk log lines written *after* run_start_ts to
    count how many chunks were generated in this specific run.
    Pattern: 'Traits chunk N/M | ...'
    """
    if not log_path.exists():
        return 0
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    max_chunk = 0
    run_dt = datetime.fromtimestamp(run_start_ts)
    for line in lines:
        # Lines start with e.g. '2026-04-13 11:00:00,123 - ai_engine.traits - INFO - Traits chunk 2/4 |'
        m = re.search(r"Traits chunk (\d+)/(\d+)", line)
        if m:
            # Try to parse the timestamp from the log line to filter only this run
            ts_m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
            if ts_m:
                try:
                    line_dt = datetime.strptime(ts_m.group(1), "%Y-%m-%d %H:%M:%S")
                    if line_dt >= run_dt.replace(microsecond=0):
                        total = int(m.group(2))
                        max_chunk = max(max_chunk, total)
                except ValueError:
                    pass
    return max_chunk


def _count_timeout_errors(log_path: Path, run_start_ts: float) -> int:
    """Count Ollama timeout errors in the log after run_start_ts."""
    if not log_path.exists():
        return 0
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    errors = 0
    run_dt = datetime.fromtimestamp(run_start_ts)
    for line in lines:
        if "Read timed out" not in line and "timeout" not in line.lower():
            continue
        ts_m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
        if ts_m:
            try:
                line_dt = datetime.strptime(ts_m.group(1), "%Y-%m-%d %H:%M:%S")
                if line_dt >= run_dt.replace(microsecond=0):
                    errors += 1
            except ValueError:
                pass
    return errors


# ---------------------------------------------------------------------------
# Single run executor
# ---------------------------------------------------------------------------

def _run_pipeline(phase_flag: str, timeout_s: int = 1800) -> Tuple[float, int, str]:
    """
    Invoke main.py with --phase <phase_flag>.

    Returns:
        (elapsed_seconds, return_code, combined_stderr_tail)
    """
    cmd = [sys.executable, str(MAIN_PY), "--phase", phase_flag]
    start = time.time()
    try:
        result = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            # Feed empty stdin so interactive prompts don't block
            input="",
        )
        elapsed = time.time() - start
        tail = (result.stdout + result.stderr)[-2000:]
        return elapsed, result.returncode, tail
    except subprocess.TimeoutExpired:
        elapsed = time.time() - start
        return elapsed, -1, "[subprocess timeout — exceeded hard limit]"
    except Exception as exc:
        elapsed = time.time() - start
        return elapsed, -2, str(exc)


# ---------------------------------------------------------------------------
# Core test runner
# ---------------------------------------------------------------------------

def run_test(
    run_id: str,
    phase_flag: str,
    config_overrides: Dict[str, Any],
    base_config: Dict[str, Any],
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Apply config_overrides, execute main.py, collect and return metrics.
    """
    label_parts = [f"{k}={v}" for k, v in config_overrides.items()]
    label = ", ".join(label_parts)
    print(f"\n{'='*60}")
    print(f"  Run {run_id}  |  {label}")
    print(f"{'='*60}")

    if dry_run:
        print("  [dry-run] skipping execution")
        return {"id": run_id, "dry_run": True, **config_overrides}

    # Write patched config
    patched = _patch_config(base_config, **config_overrides)
    _save_yaml(patched, CONFIG_PATH)
    print(f"  Config written. Overrides: {config_overrides}")

    run_start_ts = time.time()
    elapsed, rc, tail = _run_pipeline(phase_flag)

    # Collect metrics
    essay_words = _count_words(ESSAY_PATH)
    trait_count, avg_conf, top_conf = _read_traits(TRAITS_PATH)
    chunks = _count_chunks_from_log(LOG_PATH, run_start_ts)
    timeout_errors = _count_timeout_errors(LOG_PATH, run_start_ts)

    result = {
        "id": run_id,
        "phase_flag": phase_flag,
        "config_overrides": config_overrides,
        "total_time_s": round(elapsed, 1),
        "return_code": rc,
        "essay_word_count": essay_words,
        "traits_count": trait_count,
        "avg_confidence": avg_conf,
        "top_confidence": top_conf,
        "chunks_generated": chunks,
        "timeout_errors": timeout_errors,
        "success": rc == 0,
        "log_tail": tail,
        "timestamp": datetime.now().isoformat(),
    }

    status = "✓ OK" if rc == 0 else f"✗ FAILED (rc={rc})"
    print(f"  {status} | {elapsed:.0f}s | {essay_words} words | "
          f"{trait_count} traits | avg_conf={avg_conf} | chunks={chunks} | "
          f"timeouts={timeout_errors}")
    return result


# ---------------------------------------------------------------------------
# Phase runners
# ---------------------------------------------------------------------------

def run_phase1(base_config: Dict, dry_run: bool) -> List[Dict]:
    print("\n" + "#" * 60)
    print("# PHASE 1 — Sweep max_chars_per_chunk")
    print("#" * 60)
    results = []
    for run in PHASE1_RUNS:
        r = run_test(
            run_id=run["id"],
            phase_flag="all",
            config_overrides={"max_chars_per_chunk": run["max_chars_per_chunk"]},
            base_config=base_config,
            dry_run=dry_run,
        )
        results.append(r)
    return results


def run_phase2(base_config: Dict, best_chunk: int, dry_run: bool) -> List[Dict]:
    print("\n" + "#" * 60)
    print(f"# PHASE 2 — Sweep traits_per_chunk  (max_chars_per_chunk={best_chunk})")
    print("#" * 60)
    results = []
    for run in PHASE2_RUNS:
        r = run_test(
            run_id=run["id"],
            phase_flag="traits",
            config_overrides={
                "max_chars_per_chunk": best_chunk,
                "traits_per_chunk": run["traits_per_chunk"],
            },
            base_config=base_config,
            dry_run=dry_run,
        )
        results.append(r)
    return results


def run_phase3(base_config: Dict, best_chunk: int, best_traits: int, dry_run: bool) -> List[Dict]:
    print("\n" + "#" * 60)
    print(f"# PHASE 3 — Sweep chunk_summary_words  "
          f"(max_chars_per_chunk={best_chunk}, traits_per_chunk={best_traits})")
    print("#" * 60)
    results = []
    for run in PHASE3_RUNS:
        r = run_test(
            run_id=run["id"],
            phase_flag="summarize",
            config_overrides={
                "max_chars_per_chunk": best_chunk,
                "chunk_summary_words": run["chunk_summary_words"],
            },
            base_config=base_config,
            dry_run=dry_run,
        )
        results.append(r)
    return results


# ---------------------------------------------------------------------------
# Best-value selectors
# ---------------------------------------------------------------------------

def _best_chunk_from_phase1(results: List[Dict]) -> int:
    """
    Select the max_chars_per_chunk value that gives the best
    traits_count × avg_confidence / total_time_s ratio among successful runs.
    Falls back to the baseline (40000) if no successful runs exist.
    """
    successful = [r for r in results if r.get("success") and r.get("traits_count", 0) > 0]
    if not successful:
        print("  [warning] No successful Phase 1 runs — using baseline chunk size 40000")
        return 40000
    def score(r):
        t = r["total_time_s"] or 1
        return (r["traits_count"] * r["avg_confidence"]) / t
    best = max(successful, key=score)
    val = best["config_overrides"]["max_chars_per_chunk"]
    print(f"\n  → Best max_chars_per_chunk from Phase 1: {val}  "
          f"(score={score(best):.3f}, run={best['id']})")
    return val


def _best_traits_from_phase2(results: List[Dict]) -> int:
    """
    Select traits_per_chunk with the best avg_confidence among successful runs.
    """
    successful = [r for r in results if r.get("success") and r.get("traits_count", 0) > 0]
    if not successful:
        print("  [warning] No successful Phase 2 runs — using baseline traits_per_chunk 5")
        return 5
    best = max(successful, key=lambda r: r["avg_confidence"])
    val = best["config_overrides"]["traits_per_chunk"]
    print(f"\n  → Best traits_per_chunk from Phase 2: {val}  "
          f"(avg_confidence={best['avg_confidence']}, run={best['id']})")
    return val


# ---------------------------------------------------------------------------
# Report generator
# ---------------------------------------------------------------------------

def _md_table(headers: List[str], rows: List[List[str]]) -> str:
    col_w = [max(len(h), max((len(str(r[i])) for r in rows), default=0))
             for i, h in enumerate(headers)]
    sep = "|-" + "-|-".join("-" * w for w in col_w) + "-|"
    header_row = "| " + " | ".join(h.ljust(col_w[i]) for i, h in enumerate(headers)) + " |"
    lines = [header_row, sep]
    for row in rows:
        lines.append("| " + " | ".join(str(row[i]).ljust(col_w[i]) for i in range(len(headers))) + " |")
    return "\n".join(lines)


def write_report(
    phase1: List[Dict],
    phase2: List[Dict],
    phase3: List[Dict],
    best_chunk: int,
    best_traits: int,
) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    # JSON dump
    all_results = {
        "generated_at": datetime.now().isoformat(),
        "best_max_chars_per_chunk": best_chunk,
        "best_traits_per_chunk": best_traits,
        "phase1": phase1,
        "phase2": phase2,
        "phase3": phase3,
    }
    JSON_RESULTS.write_text(json.dumps(all_results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n  JSON results → {JSON_RESULTS}")

    # Markdown report
    lines = [
        "# BScraper Tuning Test Results",
        f"\n_Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_",
        "\n---",
        "\n## Phase 1 — max_chars_per_chunk sweep",
        "",
        _md_table(
            ["Run", "max_chars_per_chunk", "chunks", "total_time_s", "essay_words",
             "traits_count", "avg_confidence", "top_confidence", "timeout_errors", "ok"],
            [
                [
                    r["id"],
                    r["config_overrides"].get("max_chars_per_chunk", ""),
                    r.get("chunks_generated", ""),
                    r.get("total_time_s", ""),
                    r.get("essay_word_count", ""),
                    r.get("traits_count", ""),
                    r.get("avg_confidence", ""),
                    r.get("top_confidence", ""),
                    r.get("timeout_errors", ""),
                    "✓" if r.get("success") else "✗",
                ]
                for r in phase1
            ],
        ),
        f"\n**Best:** `max_chars_per_chunk = {best_chunk}`",
    ]

    if phase2:
        lines += [
            "\n---",
            "\n## Phase 2 — traits_per_chunk sweep",
            f"_(max_chars_per_chunk = {best_chunk})_",
            "",
            _md_table(
                ["Run", "traits_per_chunk", "total_time_s", "traits_count",
                 "avg_confidence", "top_confidence", "timeout_errors", "ok"],
                [
                    [
                        r["id"],
                        r["config_overrides"].get("traits_per_chunk", ""),
                        r.get("total_time_s", ""),
                        r.get("traits_count", ""),
                        r.get("avg_confidence", ""),
                        r.get("top_confidence", ""),
                        r.get("timeout_errors", ""),
                        "✓" if r.get("success") else "✗",
                    ]
                    for r in phase2
                ],
            ),
            f"\n**Best:** `traits_per_chunk = {best_traits}`",
        ]

    if phase3:
        lines += [
            "\n---",
            "\n## Phase 3 — chunk_summary_words sweep",
            f"_(max_chars_per_chunk = {best_chunk}, traits_per_chunk = {best_traits})_",
            "",
            _md_table(
                ["Run", "chunk_summary_words", "total_time_s", "essay_words", "ok"],
                [
                    [
                        r["id"],
                        r["config_overrides"].get("chunk_summary_words", ""),
                        r.get("total_time_s", ""),
                        r.get("essay_word_count", ""),
                        "✓" if r.get("success") else "✗",
                    ]
                    for r in phase3
                ],
            ),
        ]

    lines += [
        "\n---",
        "\n## Recommended Config",
        "",
        "```yaml",
        "summarizer:",
        f"  max_chars_per_chunk: {best_chunk}",
        "traits:",
        f"  traits_per_chunk: {best_traits}",
        "```",
    ]

    MD_REPORT.write_text("\n".join(lines), encoding="utf-8")
    print(f"  Markdown report → {MD_REPORT}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="BScraper autonomous tuning test runner (issue #21)"
    )
    parser.add_argument(
        "--phase", default="all",
        choices=["all", "1", "2", "3"],
        help="Which test phase(s) to run (default: all)",
    )
    parser.add_argument(
        "--config", default=str(CONFIG_PATH),
        help="Path to config.yaml (default: config.yaml in repo root)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print the test matrix without executing anything",
    )
    parser.add_argument(
        "--best-chunk", type=int, default=None,
        help="Override best max_chars_per_chunk for Phase 2/3 (skips auto-select)",
    )
    parser.add_argument(
        "--best-traits", type=int, default=None,
        help="Override best traits_per_chunk for Phase 3 (skips auto-select)",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(f"ERROR: config file not found: {config_path}")
        return 1

    session_file = ROOT / "output" / "scraping_session.json"
    if not session_file.exists() and not args.dry_run:
        print(
            "ERROR: No scraping session found at output/scraping_session.json.\n"
            "Run a full scrape first, then re-run this script."
        )
        return 1

    # ── Backup original config ──────────────────────────────────────────────
    if not args.dry_run:
        shutil.copy2(config_path, BACKUP_PATH)
        print(f"Config backed up to {BACKUP_PATH}")

    base_config = _load_yaml(config_path)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    phase1_results: List[Dict] = []
    phase2_results: List[Dict] = []
    phase3_results: List[Dict] = []
    best_chunk = args.best_chunk
    best_traits = args.best_traits

    try:
        if args.phase in ("all", "1"):
            phase1_results = run_phase1(base_config, args.dry_run)
            if best_chunk is None:
                best_chunk = _best_chunk_from_phase1(phase1_results) if not args.dry_run else 20000

        if args.phase in ("all", "2"):
            if best_chunk is None:
                print("ERROR: --best-chunk is required when running --phase 2 alone")
                return 1
            phase2_results = run_phase2(base_config, best_chunk, args.dry_run)
            if best_traits is None:
                best_traits = _best_traits_from_phase2(phase2_results) if not args.dry_run else 5

        if args.phase in ("all", "3"):
            if best_chunk is None or best_traits is None:
                print("ERROR: --best-chunk and --best-traits are required when running --phase 3 alone")
                return 1
            phase3_results = run_phase3(base_config, best_chunk, best_traits, args.dry_run)

    finally:
        # ── Always restore original config ──────────────────────────────────
        if not args.dry_run and BACKUP_PATH.exists():
            shutil.copy2(BACKUP_PATH, config_path)
            print(f"\nOriginal config restored from {BACKUP_PATH}")

    # ── Write report ────────────────────────────────────────────────────────
    if not args.dry_run:
        write_report(
            phase1_results,
            phase2_results,
            phase3_results,
            best_chunk or 40000,
            best_traits or 5,
        )

    print("\nDone.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
