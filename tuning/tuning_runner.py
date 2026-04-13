"""Automated tuning runner for BScraper chunk parameter sweep.

Runs the Phase 1, Phase 2, and Phase 3 test matrices defined in issue #21.
Loads the existing scraping session from output/scraping_session.json (no
re-scraping) and runs full summarize + traits pipelines for each configuration
combination, logging results to tuning/tuning_results.csv and a per-run log.

Usage:
    python tuning/tuning_runner.py                    # Run Phase 1 (default)
    python tuning/tuning_runner.py --phase 1          # Phase 1: sweep max_chars_per_chunk
    python tuning/tuning_runner.py --phase 2          # Phase 2: sweep traits_per_chunk
    python tuning/tuning_runner.py --phase 3          # Phase 3: sweep chunk_summary_words
    python tuning/tuning_runner.py --phase all        # Run all 3 phases
    python tuning/tuning_runner.py --config myconfig.yaml

Results are appended to tuning/tuning_results.csv and printed to stdout.
Each run also produces per-run essay/traits in tuning/runs/<run_id>/.
"""

import argparse
import csv
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

# Ensure the project root is on the path when running from the tuning/ subdir
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.config_loader import ConfigLoader
from utils.logger import setup_logger
from scraper.models import BlogPost, ScrapingSession
from processor.deduplicator import ContentDeduplicator
from processor.aggregator import ContentAggregator
from ai_engine.ollama_client import OllamaClient
from ai_engine.summarizer import EssaySummarizer
from ai_engine.trait_extractor import PersonalityTraitExtractor

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_DIR = PROJECT_ROOT / 'tuning' / 'logs'
LOG_DIR.mkdir(parents=True, exist_ok=True)
logger = setup_logger('tuning_runner', str(LOG_DIR / 'tuning_runner.log'))

# ---------------------------------------------------------------------------
# Test matrices (matching issue #21)
# ---------------------------------------------------------------------------

# Phase 1: sweep max_chars_per_chunk (traits_per_chunk=5, chunk_summary_words=200 fixed)
PHASE1_CONFIGS: List[Dict[str, Any]] = [
    {'max_chars_per_chunk': 40000, 'traits_per_chunk': 5, 'chunk_summary_words': 200},  # R1 baseline
    {'max_chars_per_chunk': 25000, 'traits_per_chunk': 5, 'chunk_summary_words': 200},  # R2
    {'max_chars_per_chunk': 20000, 'traits_per_chunk': 5, 'chunk_summary_words': 200},  # R3
    {'max_chars_per_chunk': 15000, 'traits_per_chunk': 5, 'chunk_summary_words': 200},  # R4
    {'max_chars_per_chunk': 10000, 'traits_per_chunk': 5, 'chunk_summary_words': 200},  # R5
    {'max_chars_per_chunk':  7500, 'traits_per_chunk': 5, 'chunk_summary_words': 200},  # R6
]

# Phase 2: sweep traits_per_chunk at best chunk size from Phase 1
# Best value is populated at runtime from Phase 1 results; default to 20000
PHASE2_TRAITS_PER_CHUNK: List[int] = [3, 5, 8, 10]

# Phase 3: sweep chunk_summary_words at best config from Phase 2
PHASE3_SUMMARY_WORDS: List[int] = [100, 200, 300, 400]

# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------
RESULTS_CSV = PROJECT_ROOT / 'tuning' / 'tuning_results.csv'
CSV_FIELDS = [
    'run_id', 'phase', 'run_label',
    'max_chars_per_chunk', 'traits_per_chunk', 'chunk_summary_words',
    'chunks_summarizer', 'chunks_traits',
    'total_time_s', 'summarize_time_s', 'traits_time_s',
    'essay_word_count', 'traits_identified', 'avg_confidence', 'top_trait_confidence',
    'timeout_errors', 'parse_errors', 'status', 'notes',
]


def _ensure_csv_header() -> None:
    if not RESULTS_CSV.exists():
        RESULTS_CSV.parent.mkdir(parents=True, exist_ok=True)
        with open(RESULTS_CSV, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()


def _append_result(row: Dict[str, Any]) -> None:
    with open(RESULTS_CSV, 'a', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writerow({k: row.get(k, '') for k in CSV_FIELDS})


# ---------------------------------------------------------------------------
# Session loading (reuses existing session - no re-scraping)
# ---------------------------------------------------------------------------

def _load_text_clear_posts(
    session_file: str,
) -> tuple[List[BlogPost], ScrapingSession]:
    """Load, deduplicate, and return text_clear posts from a saved session."""
    session = ScrapingSession.load_from_file(session_file)
    if not session:
        raise RuntimeError(f"Could not load scraping session from {session_file}")

    posts = [
        BlogPost(
            post_id=p['post_id'],
            title=p.get('title'),
            content=p.get('content', ''),
            tags=p.get('tags', []),
            created_at=datetime.fromisoformat(p['created_at']) if p.get('created_at') else None,
            url=p.get('url'),
            content_type=p.get('content_type', 'unknown'),
        )
        for p in session.posts_scraped
    ]

    deduplicator = ContentDeduplicator()
    unique_posts = deduplicator.deduplicate(posts)

    aggregator = ContentAggregator()
    aggregated, _ = aggregator.aggregate(unique_posts)

    text_clear = [p for p in unique_posts if p.content_type == 'text_clear']
    if not text_clear:
        text_clear = [p for p in unique_posts if p.content_type == 'quiz_question']

    return text_clear, aggregated, session


# ---------------------------------------------------------------------------
# Single run
# ---------------------------------------------------------------------------

def run_single(
    run_id: str,
    phase_label: str,
    run_label: str,
    text_clear_posts: List[BlogPost],
    aggregated,
    ollama_client: OllamaClient,
    cfg: Dict[str, Any],
    output_config: Dict[str, Any],
    traits_config: Dict[str, Any],
    run_output_dir: Path,
) -> Dict[str, Any]:
    """Execute one full summarize+traits run with the given config and return a result row."""

    max_chars = cfg['max_chars_per_chunk']
    traits_per_chunk = cfg['traits_per_chunk']
    chunk_summary_words = cfg['chunk_summary_words']

    result: Dict[str, Any] = {
        'run_id': run_id,
        'phase': phase_label,
        'run_label': run_label,
        'max_chars_per_chunk': max_chars,
        'traits_per_chunk': traits_per_chunk,
        'chunk_summary_words': chunk_summary_words,
        'timeout_errors': 0,
        'parse_errors': 0,
        'status': 'ok',
        'notes': '',
    }

    run_output_dir.mkdir(parents=True, exist_ok=True)
    tags = list(aggregated.unique_tags)

    # ---- Summarization ------------------------------------------------
    summarize_start = time.monotonic()
    essay = ''
    chunks_summarizer = 0
    try:
        summarizer = EssaySummarizer(
            ollama_client=ollama_client,
            target_words=output_config.get('essay_word_count', 750),
            max_chars_per_chunk=max_chars,
            chunk_summary_words=chunk_summary_words,
        )
        from utils.chunker import chunk_posts
        chunks_summarizer = len(chunk_posts(text_clear_posts, max_chars))
        essay = summarizer.summarize(posts=text_clear_posts, tags=tags)
        essay_path = run_output_dir / 'essay.txt'
        essay_path.write_text(essay, encoding='utf-8')
    except Exception as exc:
        result['status'] = 'error_summarize'
        result['notes'] += f'summarize error: {exc}; '
        if 'timeout' in str(exc).lower() or 'timed out' in str(exc).lower():
            result['timeout_errors'] = int(result.get('timeout_errors', 0)) + 1
        logger.error(f"[{run_id}] Summarize failed: {exc}")
    summarize_time = time.monotonic() - summarize_start

    # ---- Trait extraction ----------------------------------------
    traits_start = time.monotonic()
    traits: List[Dict[str, Any]] = []
    chunks_traits = 0
    try:
        extractor = PersonalityTraitExtractor(
            ollama_client=ollama_client,
            base_traits=traits_config.get('base_traits', []),
            custom_traits=traits_config.get('custom_traits', []),
            confidence_threshold=output_config.get('traits_confidence_threshold', 50),
            max_chars_per_chunk=max_chars,
            traits_per_chunk=traits_per_chunk,
        )
        from utils.chunker import chunk_posts
        chunks_traits = len(chunk_posts(text_clear_posts, max_chars))
        extractor.generate_traits_from_content(posts=text_clear_posts, tags=tags)
        traits = extractor.extract_traits()
        traits_path = run_output_dir / 'traits.json'
        traits_path.write_text(
            json.dumps({'traits': traits, 'generated_at': datetime.now().isoformat()},
                       indent=2, ensure_ascii=False),
            encoding='utf-8',
        )
    except Exception as exc:
        if result['status'] == 'ok':
            result['status'] = 'error_traits'
        result['notes'] += f'traits error: {exc}; '
        if 'timeout' in str(exc).lower() or 'timed out' in str(exc).lower():
            result['timeout_errors'] = int(result.get('timeout_errors', 0)) + 1
        logger.error(f"[{run_id}] Traits failed: {exc}")
    traits_time = time.monotonic() - traits_start

    total_time = summarize_time + traits_time

    # ---- Metrics -------------------------------------------------------
    essay_words = len(essay.split()) if essay else 0
    confidences = [t.get('confidence', 0) for t in traits]
    avg_conf = round(sum(confidences) / len(confidences), 1) if confidences else 0
    top_conf = max(confidences) if confidences else 0

    result.update({
        'chunks_summarizer': chunks_summarizer,
        'chunks_traits': chunks_traits,
        'total_time_s': round(total_time, 1),
        'summarize_time_s': round(summarize_time, 1),
        'traits_time_s': round(traits_time, 1),
        'essay_word_count': essay_words,
        'traits_identified': len(traits),
        'avg_confidence': avg_conf,
        'top_trait_confidence': top_conf,
    })

    logger.info(
        f"[{run_id}] {run_label} | {total_time:.1f}s total | "
        f"{essay_words} words | {len(traits)} traits | avg_conf={avg_conf}"
    )
    return result


# ---------------------------------------------------------------------------
# Phase runners
# ---------------------------------------------------------------------------

def run_phase1(
    text_clear_posts, aggregated, ollama_client, output_config, traits_config
) -> List[Dict[str, Any]]:
    print("\n" + "=" * 60)
    print("PHASE 1: Sweep max_chars_per_chunk")
    print("=" * 60)
    results = []
    for i, cfg in enumerate(PHASE1_CONFIGS, 1):
        run_id = f"P1_R{i}_{datetime.now().strftime('%H%M%S')}"
        run_label = f"R{i} max_chars={cfg['max_chars_per_chunk']}"
        run_dir = PROJECT_ROOT / 'tuning' / 'runs' / run_id
        print(f"\nRunning {run_label} ...", flush=True)
        row = run_single(
            run_id, 'phase1', run_label,
            text_clear_posts, aggregated, ollama_client,
            cfg, output_config, traits_config, run_dir,
        )
        results.append(row)
        _append_result(row)
        _print_row(row)
    return results


def run_phase2(
    text_clear_posts, aggregated, ollama_client, output_config, traits_config,
    best_max_chars: int,
) -> List[Dict[str, Any]]:
    print("\n" + "=" * 60)
    print(f"PHASE 2: Sweep traits_per_chunk (max_chars={best_max_chars})")
    print("=" * 60)
    results = []
    for i, tpc in enumerate(PHASE2_TRAITS_PER_CHUNK, 1):
        cfg = {'max_chars_per_chunk': best_max_chars, 'traits_per_chunk': tpc, 'chunk_summary_words': 200}
        run_id = f"P2_T{i}_{datetime.now().strftime('%H%M%S')}"
        run_label = f"T{i} traits_per_chunk={tpc}"
        run_dir = PROJECT_ROOT / 'tuning' / 'runs' / run_id
        print(f"\nRunning {run_label} ...", flush=True)
        row = run_single(
            run_id, 'phase2', run_label,
            text_clear_posts, aggregated, ollama_client,
            cfg, output_config, traits_config, run_dir,
        )
        results.append(row)
        _append_result(row)
        _print_row(row)
    return results


def run_phase3(
    text_clear_posts, aggregated, ollama_client, output_config, traits_config,
    best_max_chars: int, best_traits_per_chunk: int,
) -> List[Dict[str, Any]]:
    print("\n" + "=" * 60)
    print(f"PHASE 3: Sweep chunk_summary_words (max_chars={best_max_chars}, traits_per_chunk={best_traits_per_chunk})")
    print("=" * 60)
    results = []
    for i, csw in enumerate(PHASE3_SUMMARY_WORDS, 1):
        cfg = {
            'max_chars_per_chunk': best_max_chars,
            'traits_per_chunk': best_traits_per_chunk,
            'chunk_summary_words': csw,
        }
        run_id = f"P3_S{i}_{datetime.now().strftime('%H%M%S')}"
        run_label = f"S{i} chunk_summary_words={csw}"
        run_dir = PROJECT_ROOT / 'tuning' / 'runs' / run_id
        print(f"\nRunning {run_label} ...", flush=True)
        row = run_single(
            run_id, 'phase3', run_label,
            text_clear_posts, aggregated, ollama_client,
            cfg, output_config, traits_config, run_dir,
        )
        results.append(row)
        _append_result(row)
        _print_row(row)
    return results


# ---------------------------------------------------------------------------
# Pretty print
# ---------------------------------------------------------------------------

def _print_row(row: Dict[str, Any]) -> None:
    print(
        f"  {row['run_label']:<40} | "
        f"time={row.get('total_time_s', '?'):>6}s | "
        f"essay={row.get('essay_word_count', '?'):>5}w | "
        f"traits={row.get('traits_identified', '?'):>3} | "
        f"avg_conf={row.get('avg_confidence', '?'):>5} | "
        f"status={row.get('status', '?')}"
    )


def _best_row_by(
    results: List[Dict[str, Any]], key: str, maximize: bool = True
) -> Optional[Dict[str, Any]]:
    """Pick the run with the best value for a given metric, ignoring error rows."""
    ok = [r for r in results if r.get('status') == 'ok']
    if not ok:
        return None
    return max(ok, key=lambda r: r.get(key, 0)) if maximize else min(ok, key=lambda r: r.get(key, 0))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description='BScraper automated tuning runner (issue #21)'
    )
    parser.add_argument(
        '--phase', default='1',
        choices=['1', '2', '3', 'all'],
        help='Which test phase(s) to run (default: 1)',
    )
    parser.add_argument(
        '--config', default='config.yaml',
        help='Path to BScraper config file (default: config.yaml)',
    )
    parser.add_argument(
        '--session-file', default='output/scraping_session.json',
        help='Path to saved scraping session (default: output/scraping_session.json)',
    )
    parser.add_argument(
        '--best-max-chars', type=int, default=None,
        help='Override best max_chars_per_chunk for Phase 2/3 (auto-detected from Phase 1 otherwise)',
    )
    parser.add_argument(
        '--best-traits-per-chunk', type=int, default=None,
        help='Override best traits_per_chunk for Phase 3 (auto-detected from Phase 2 otherwise)',
    )
    args = parser.parse_args()

    config_path = PROJECT_ROOT / args.config
    session_path = PROJECT_ROOT / args.session_file

    # ---- Config --------------------------------------------------------
    logger.info(f"Loading config from {config_path}")
    config = ConfigLoader(str(config_path))
    summarizer_config = config.get_summarizer_config()
    traits_config = config.get_traits_config()
    output_config = config.get_output_config()

    # ---- Session -------------------------------------------------------
    logger.info(f"Loading scraping session from {session_path}")
    if not session_path.exists():
        print(f"ERROR: Session file not found: {session_path}")
        print("Run a full scrape first to generate the session file.")
        return 1

    text_clear_posts, aggregated, session = _load_text_clear_posts(str(session_path))
    total_chars = sum(len(p.content) for p in text_clear_posts)
    print(f"Loaded session: {session.blog_name} | {len(text_clear_posts)} text_clear posts | {total_chars} chars")

    # ---- Ollama --------------------------------------------------------
    ollama_client = OllamaClient(
        base_url=summarizer_config.get('ollama_url', 'http://localhost:11434'),
        model=summarizer_config.get('ollama_model', 'gemma-3-4b-it-uncensored-v2-gguf:q5_k_m'),
        timeout=summarizer_config.get('timeout', 300),
    )
    logger.info("Checking Ollama connection...")
    ollama_client.check_connection()
    print(f"Ollama connected. Model: {summarizer_config.get('ollama_model')}")

    # ---- CSV header ----------------------------------------------------
    _ensure_csv_header()
    print(f"Results will be appended to: {RESULTS_CSV}")

    # ---- Run phases ----------------------------------------------------
    p1_results, p2_results, p3_results = [], [], []
    best_max_chars = args.best_max_chars
    best_traits_per_chunk = args.best_traits_per_chunk

    if args.phase in ('1', 'all'):
        p1_results = run_phase1(text_clear_posts, aggregated, ollama_client, output_config, traits_config)

        # Auto-detect best max_chars from Phase 1:
        # Scoring = traits_identified * avg_confidence / total_time_s
        # (maximize traits quality per second)
        if best_max_chars is None:
            def p1_score(r):
                t = r.get('total_time_s', 9999)
                return (r.get('traits_identified', 0) * r.get('avg_confidence', 0)) / max(t, 1)

            ok_p1 = [r for r in p1_results if r.get('status') == 'ok']
            if ok_p1:
                best_p1 = max(ok_p1, key=p1_score)
                best_max_chars = best_p1['max_chars_per_chunk']
                print(f"\nAuto-selected best max_chars_per_chunk={best_max_chars} "
                      f"(score={p1_score(best_p1):.3f} from {best_p1['run_label']})")
            else:
                best_max_chars = 20000  # safe fallback
                print(f"\nAll Phase 1 runs errored; using fallback max_chars={best_max_chars}")

    if args.phase in ('2', 'all'):
        if best_max_chars is None:
            best_max_chars = summarizer_config.get('max_chars_per_chunk', 20000)
            print(f"No Phase 1 data; using config max_chars_per_chunk={best_max_chars} for Phase 2")
        p2_results = run_phase2(
            text_clear_posts, aggregated, ollama_client, output_config, traits_config,
            best_max_chars=best_max_chars,
        )

        if best_traits_per_chunk is None:
            ok_p2 = [r for r in p2_results if r.get('status') == 'ok']
            if ok_p2:
                best_p2 = max(ok_p2, key=lambda r: r.get('avg_confidence', 0))
                best_traits_per_chunk = best_p2['traits_per_chunk']
                print(f"\nAuto-selected best traits_per_chunk={best_traits_per_chunk} "
                      f"(avg_conf={best_p2['avg_confidence']} from {best_p2['run_label']})")
            else:
                best_traits_per_chunk = 5
                print(f"\nAll Phase 2 runs errored; using fallback traits_per_chunk={best_traits_per_chunk}")

    if args.phase in ('3', 'all'):
        if best_max_chars is None:
            best_max_chars = summarizer_config.get('max_chars_per_chunk', 20000)
        if best_traits_per_chunk is None:
            best_traits_per_chunk = traits_config.get('traits_per_chunk', 5)
        p3_results = run_phase3(
            text_clear_posts, aggregated, ollama_client, output_config, traits_config,
            best_max_chars=best_max_chars,
            best_traits_per_chunk=best_traits_per_chunk,
        )

    # ---- Summary -------------------------------------------------------
    all_results = p1_results + p2_results + p3_results
    print(f"\n{'=' * 60}")
    print(f"TUNING COMPLETE — {len(all_results)} runs finished")
    print(f"Full results: {RESULTS_CSV}")
    if all_results:
        ok = [r for r in all_results if r.get('status') == 'ok']
        errs = [r for r in all_results if r.get('status') != 'ok']
        print(f"  Successful: {len(ok)} | Errors: {len(errs)}")
        if ok:
            fastest = min(ok, key=lambda r: r.get('total_time_s', 9999))
            print(f"  Fastest:  {fastest['run_label']} ({fastest['total_time_s']}s)")
            most_traits = max(ok, key=lambda r: r.get('traits_identified', 0))
            print(f"  Most traits: {most_traits['run_label']} ({most_traits['traits_identified']} traits)")
            best_conf = max(ok, key=lambda r: r.get('avg_confidence', 0))
            print(f"  Best avg confidence: {best_conf['run_label']} ({best_conf['avg_confidence']})")
    return 0


if __name__ == '__main__':
    sys.exit(main())
