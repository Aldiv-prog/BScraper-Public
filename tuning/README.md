# BScraper Tuning Test Runner

Autonomous parameter sweep for `max_chars_per_chunk`, `traits_per_chunk`, and `chunk_summary_words` — see [GitHub issue #21](https://github.com/Aldiv-prog/BScraper-Public/issues/21) for the full test plan.

---

## Prerequisites

1. A completed scraping session must exist at `output/scraping_session.json`.
2. Ollama must be running (`ollama serve`) before the script is started.
3. Install dependencies (if not already): `pip install pyyaml`

---

## Quick Start

```bash
# Run all three phases (full sweep — may take 1-3 hours)
python tuning/run_tuning_tests.py

# Dry run: print the test matrix without executing anything
python tuning/run_tuning_tests.py --dry-run

# Run Phase 1 only
python tuning/run_tuning_tests.py --phase 1

# Run Phase 2 only, with a known best chunk size
python tuning/run_tuning_tests.py --phase 2 --best-chunk 20000

# Run Phase 3 only, with known best values from Phases 1 & 2
python tuning/run_tuning_tests.py --phase 3 --best-chunk 20000 --best-traits 5
```

---

## What the Script Does

1. **Backs up** `config.yaml` → `config.yaml.tuning_backup`
2. For each run in the test matrix:
   - Overwrites `config.yaml` with the test parameters
   - Invokes `main.py --phase all|summarize|traits` (non-interactively)
   - Captures wall-clock time, essay word count, trait count, avg/top confidence, chunk count, timeout errors
3. **Restores** `config.yaml` from backup (even if the script crashes)
4. Writes results to:
   - `tuning/results/tuning_results.json` — full machine-readable data
   - `tuning/results/tuning_report.md` — markdown tables ready to paste into issue #21

---

## Test Matrix

### Phase 1 — `max_chars_per_chunk` sweep

| Run | max_chars_per_chunk | Expected chunks (~73k chars) |
|-----|--------------------|---------------------------------|
| R1  | 40 000             | ~2                              |
| R2  | 25 000             | ~3                              |
| R3  | 20 000             | ~4                              |
| R4  | 15 000             | ~5                              |
| R5  | 10 000             | ~8                              |
| R6  | 7 500              | ~10                             |

### Phase 2 — `traits_per_chunk` sweep (at best chunk size)

| Run | traits_per_chunk |
|-----|------------------|
| T1  | 3                |
| T2  | 5                |
| T3  | 8                |
| T4  | 10               |

### Phase 3 — `chunk_summary_words` sweep (at best chunk + traits)

| Run | chunk_summary_words |
|-----|---------------------|
| S1  | 100                 |
| S2  | 200                 |
| S3  | 300                 |
| S4  | 400                 |

---

## Output Files

| File | Description |
|------|-------------|
| `tuning/results/tuning_results.json` | Full results for all runs, machine-readable |
| `tuning/results/tuning_report.md` | Markdown tables for issue #21 |
| `config.yaml.tuning_backup` | Backup of your original config (auto-restored) |

---

## Best-Value Selection Logic

- **Phase 1 winner**: highest `(traits_count × avg_confidence) / total_time_s` ratio
- **Phase 2 winner**: highest `avg_confidence`
- Both can be overridden via `--best-chunk` and `--best-traits` CLI flags

---

## Notes

- Phase 2 uses `--phase traits` (skips re-summarization) so it runs faster
- Phase 3 uses `--phase summarize` (skips trait extraction)
- The script feeds an empty stdin to `main.py` so interactive menus are bypassed — this means it always picks **Re-analyze existing data** automatically from the session file
- If a run fails (timeout, crash), the script records the failure and continues with the next run
