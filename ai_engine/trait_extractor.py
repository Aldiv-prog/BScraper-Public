"""Personality trait extraction engine."""

import json
import os
import re
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
from ai_engine.ollama_client import OllamaClient
from scraper.models import BlogPost
from utils.chunker import chunk_posts, posts_to_text
from utils.exceptions import OllamaError
from utils.logger import setup_logger

logger = setup_logger('ai_engine.traits', 'logs/ai_engine.log')

RAW_LOG_PATH = os.path.join('logs', 'ai_engine_trait_response_raw.txt')


class TraitModel(BaseModel):
    """Data model for a personality trait."""
    name: str
    confidence: int = Field(ge=0, le=100)
    evidence: str
    quote: str


class TraitExtractionResponse(BaseModel):
    """Data model for trait extraction response."""
    traits: List[TraitModel]


def _write_raw_log(response_text: str, label: str = "RESPONSE") -> None:
    """Append a labelled block to the raw trait response log."""
    os.makedirs(os.path.dirname(RAW_LOG_PATH), exist_ok=True)
    with open(RAW_LOG_PATH, 'a', encoding='utf-8') as f:
        f.write(f'\n\n--- {label} ---\n')
        f.write(response_text)
        f.write(f'\n--- END {label} ---\n')


class PersonalityTraitExtractor:
    """Extracts personality traits from blog post content.

    Chunking strategy
    -----------------
    When the supplied posts exceed *max_chars_per_chunk* characters in total,
    the list is split into sub-lists at post boundaries.  Each chunk is sent to
    Ollama independently and is asked to return at most *traits_per_chunk*
    traits (default 10).  Keeping the per-chunk output small reduces the number
    of JSON tokens the model must generate per call, which dramatically lowers
    inference time and timeout risk.

    The resulting trait lists are then **merged by trait name**: for any trait
    that appears in multiple chunks, the entry with the highest confidence is
    kept.  This ensures no information is lost across chunk boundaries while
    keeping each Ollama call well within context and time limits.
    """

    def __init__(
        self,
        ollama_client: OllamaClient,
        base_traits: List[str],
        custom_traits: List[str],
        confidence_threshold: int = 50,
        max_chars_per_chunk: int = 40000,
        traits_per_chunk: int = 10,
    ):
        """
        Args:
            ollama_client:        Ollama client instance.
            base_traits:          Base psychological traits to evaluate.
            custom_traits:        Custom traits to evaluate.
            confidence_threshold: Minimum confidence to include trait (0-100).
            max_chars_per_chunk:  Soft character ceiling per chunk.  Splitting
                                  always happens at a post boundary.
            traits_per_chunk:     Maximum number of traits to request from
                                  Ollama per chunk.  Lower values produce
                                  shorter JSON output and faster inference.
                                  The merge step combines results across chunks
                                  so the final trait set is not limited to this
                                  number.  Default: 10.
        """
        self.ollama = ollama_client
        self.base_traits = base_traits
        self.custom_traits = custom_traits
        self.all_traits = base_traits + custom_traits
        self.confidence_threshold = confidence_threshold
        self.max_chars_per_chunk = max_chars_per_chunk
        self.traits_per_chunk = traits_per_chunk
        # In-memory store set by generate_traits_from_content(); read by extract_traits()
        self._last_traits: Optional[List[Dict[str, Any]]] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def generate_traits_from_content(
        self,
        posts: List[BlogPost],
        tags: List[str],
    ) -> None:
        """
        Generate personality traits from a list of BlogPost objects.

        Posts are split into chunks at post boundaries so that each Ollama call
        stays under *max_chars_per_chunk* characters.  Each chunk asks for at
        most *traits_per_chunk* traits.  Results from all chunks are merged
        before storage.

        The raw response for every chunk is appended to
        logs/ai_engine_trait_response_raw.txt for debugging.

        Parsed & validated traits are stored in self._last_traits so that
        extract_traits() can retrieve them without a file round-trip.

        Args:
            posts: Ordered list of text_clear BlogPost objects.
            tags:  Global tag list for context.
        """
        self._last_traits = None  # reset before new generation

        tags_str = ", ".join(tags) if tags else "no tags"
        chunks = chunk_posts(posts, self.max_chars_per_chunk)
        total_chars = sum(len(p.content) for p in posts)

        logger.info(
            f"Generating traits via Ollama (JSON format mode) for {len(self.all_traits)} traits | "
            f"{len(posts)} posts | {total_chars} chars | {len(chunks)} chunk(s) | "
            f"{self.traits_per_chunk} traits/chunk"
        )

        all_chunk_traits: List[Dict[str, Any]] = []

        for i, chunk in enumerate(chunks, 1):
            raw_text, _ = posts_to_text(chunk)
            chunk_chars = len(raw_text)
            logger.info(
                f"Traits chunk {i}/{len(chunks)} | {len(chunk)} posts | {chunk_chars} chars | "
                f"requesting top {self.traits_per_chunk} traits"
            )

            response_text = self.ollama.generate(
                prompt=self._build_prompt(raw_text, tags_str),
                system_prompt=self._system_prompt(),
                temperature=0.2,
                top_p=0.9,
                use_json_format=True,
            )

            _write_raw_log(response_text, label=f"CHUNK {i}/{len(chunks)}")
            logger.info(f"Raw trait response (chunk {i}) written to {RAW_LOG_PATH}")

            parsed = self._parse_json_response(response_text, allow_retry=True)
            if parsed is not None:
                all_chunk_traits.extend(parsed)
                logger.info(f"Chunk {i}: parsed {len(parsed)} traits")
            else:
                logger.warning(f"Chunk {i}: could not parse traits; skipping chunk.")

        if not all_chunk_traits:
            logger.warning(
                "generate_traits_from_content: no traits could be parsed from any chunk."
            )
            return

        merged = self._merge_traits(all_chunk_traits)
        self._last_traits = merged
        above = sum(1 for t in merged if t['confidence'] >= self.confidence_threshold)
        logger.info(
            f"Stored {len(merged)} merged traits in memory "
            f"(above threshold {self.confidence_threshold}: {above})"
        )

    def extract_traits(self) -> List[Dict[str, Any]]:
        """
        Return the extracted personality traits above the confidence threshold.

        Checks self._last_traits first (populated by generate_traits_from_content).
        Falls back to reading logs/ai_engine_trait_response_raw.txt only when
        _last_traits is not available (backward compatibility).

        Returns:
            List of trait dicts with name, confidence, evidence, quote.
        """
        if self._last_traits is not None:
            filtered = [
                t for t in self._last_traits
                if t['confidence'] >= self.confidence_threshold
            ]
            logger.info(
                f"extract_traits: returning {len(filtered)} traits from memory "
                f"(threshold={self.confidence_threshold})"
            )
            return filtered

        # --- Backward-compat file fallback ---
        logger.warning(
            "extract_traits: _last_traits is empty; falling back to raw log file."
        )
        if not os.path.exists(RAW_LOG_PATH):
            raise OllamaError(f"No raw trait response log found at {RAW_LOG_PATH}")

        try:
            with open(RAW_LOG_PATH, 'r', encoding='utf-8') as f:
                content = f.read()
        except UnicodeDecodeError:
            with open(RAW_LOG_PATH, 'r', encoding='windows-1252') as f:
                content = f.read()

        responses = content.split('--- NEW RESPONSE ---')
        last_resp = responses[-1].replace('--- END NEW RESPONSE ---', '').strip()

        traits = self._parse_response(last_resp)
        filtered = [t for t in traits if t['confidence'] >= self.confidence_threshold]
        logger.info(
            f"extract_traits: file fallback returned {len(filtered)} traits "
            f"above threshold={self.confidence_threshold}"
        )
        return filtered

    # ------------------------------------------------------------------
    # Prompt helpers
    # ------------------------------------------------------------------

    def _build_prompt(self, raw_content: str, tags_str: str) -> str:
        traits_list = "\n".join(f"- {t}" for t in self.all_traits)
        # Cap requested traits to traits_per_chunk so output JSON stays small
        requested = min(len(self.all_traits), self.traits_per_chunk)
        return (
            f"Analyze this blog content and identify personality traits present in the author.\n\n"
            f"BLOG CONTENT:\n{raw_content}\n\n"
            f"TAGS: {tags_str}\n\n"
            f"TRAITS TO EVALUATE:\n{traits_list}\n\n"
            f"TASK:\n"
            f"From the traits list above, identify the TOP {requested} traits "
            f"most strongly evidenced in this specific content chunk.\n\n"
            'Return a JSON object with this exact structure:\n'
            '{\n'
            '  "traits": [\n'
            '    {\n'
            '      "name": "Trait Name",\n'
            '      "confidence": 85,\n'
            '      "evidence": "brief explanation (max 20 words)",\n'
            '      "quote": "short direct quote (max 15 words)"\n'
            '    }\n'
            '  ]\n'
            '}\n\n'
            'Rules:\n'
            '- confidence is an integer from 0 to 100\n'
            '- evidence must be brief (max 20 words)\n'
            '- quote must be short (max 15 words), taken verbatim from the content\n'
            '- Return ONLY the JSON object, nothing else'
        )

    @staticmethod
    def _system_prompt() -> str:
        return (
            "You are an expert psychologist and personality analyst. "
            "You excel at identifying psychological traits from written content with nuance and accuracy. "
            "Provide balanced, evidence-based trait assessments. "
            "Always cite direct evidence from the text. "
            "Return ONLY valid JSON matching the requested schema."
        )

    # ------------------------------------------------------------------
    # Merge helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _merge_traits(
        traits: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """
        Merge trait entries from multiple chunks.

        For each unique trait name, keep the entry with the **highest
        confidence**.  The resulting list is sorted by confidence descending.

        Args:
            traits: Flat list of trait dicts, possibly from multiple chunks.

        Returns:
            Deduplicated and sorted list of trait dicts.
        """
        best: Dict[str, Dict[str, Any]] = {}
        for t in traits:
            name = t['name'].strip()
            if name not in best or t['confidence'] > best[name]['confidence']:
                best[name] = t
        merged = sorted(best.values(), key=lambda x: x['confidence'], reverse=True)
        logger.info(f"_merge_traits: {len(traits)} -> {len(merged)} unique traits after merge")
        return merged

    # ------------------------------------------------------------------
    # Primary JSON parser (format:json path)
    # ------------------------------------------------------------------

    def _parse_json_response(
        self,
        response_text: str,
        allow_retry: bool = True
    ) -> Optional[List[Dict[str, Any]]]:
        """
        Parse a response that was requested with format:json.

        Attempts json.loads() directly.  On JSONDecodeError, logs the raw
        response and falls back to the legacy parsers before giving up.

        Args:
            response_text: Raw text returned by Ollama.
            allow_retry:   Whether a legacy-parser fallback is permitted.

        Returns:
            List of validated trait dicts, or None if parsing failed entirely.
        """
        cleaned = re.sub(r'```[\w]*\n?', '', response_text).strip()
        cleaned = re.sub(r'```', '', cleaned).strip()

        try:
            data = json.loads(cleaned)
            return self._validate_traits_data(data)
        except json.JSONDecodeError as exc:
            logger.warning(f"JSONDecodeError on format:json response: {exc}")
            _write_raw_log(response_text, label="PARSE FAILURE")

            if allow_retry:
                traits = self._parse_response(response_text)
                if traits:
                    logger.info(
                        f"Legacy parser recovered {len(traits)} traits after JSON failure"
                    )
                    return traits

            logger.error(
                "_parse_json_response: all parsing strategies exhausted; skipping chunk."
            )
            return None

    def _validate_traits_data(self, data: Any) -> List[Dict[str, Any]]:
        """Validate parsed JSON data against TraitModel schema."""
        if isinstance(data, list):
            traits_data = data
        elif isinstance(data, dict) and "traits" in data:
            traits_data = data["traits"]
        else:
            raise ValueError(
                f"Unexpected JSON structure: expected dict with 'traits' key or list, "
                f"got {type(data)}"
            )

        validated: List[Dict[str, Any]] = []
        for item in traits_data:
            if not isinstance(item, dict):
                logger.warning(f"Skipping non-dict trait item: {item!r}")
                continue
            missing = [k for k in ("name", "confidence", "evidence", "quote") if k not in item]
            if missing:
                logger.warning(f"Skipping trait missing fields {missing}: {item!r}")
                continue
            try:
                trait = TraitModel(**item)
                validated.append(trait.dict())
            except Exception as exc:
                logger.warning(f"Pydantic validation failed for trait {item!r}: {exc}")
                continue

        logger.info(f"_validate_traits_data: {len(validated)} traits validated")
        return validated

    # ------------------------------------------------------------------
    # Legacy parsers (fallback path / file round-trip)
    # ------------------------------------------------------------------

    def _extract_json_object(self, text: str) -> Optional[str]:
        """Extract first valid JSON object or array from text using bracket/brace matching."""
        start = text.find('{')
        if start != -1:
            depth = 0
            in_string = False
            escape = False
            for i in range(start, len(text)):
                c = text[i]
                if c == '\\' and not escape:
                    escape = True
                    continue
                if c == '"' and not escape:
                    in_string = not in_string
                if not in_string:
                    if c == '{':
                        depth += 1
                    elif c == '}':
                        depth -= 1
                        if depth == 0:
                            return text[start:i + 1]
                escape = False

        start = text.find('[')
        if start != -1:
            depth = 0
            in_string = False
            escape = False
            for i in range(start, len(text)):
                c = text[i]
                if c == '\\' and not escape:
                    escape = True
                    continue
                if c == '"' and not escape:
                    in_string = not in_string
                if not in_string:
                    if c == '[':
                        depth += 1
                    elif c == ']':
                        depth -= 1
                        if depth == 0:
                            return text[start:i + 1]
                escape = False

        return None

    def _sanitize_json_string(self, json_str: str) -> str:
        """Remove control chars and fix common invalid JSON escape sequences."""
        json_str = ''.join(
            c for c in json_str
            if c.isprintable() or c in '\n\r\t'
        )
        json_str = json_str.replace('\u201c', '"').replace('\u201d', '"').replace('\u2018', "'").replace('\u2019', "'")
        json_str = json_str.replace('\u2026', '...').replace('\u2013', '-').replace('\u2014', '-')
        json_str = re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', json_str)
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        json_str = re.sub(r'([\]}\w"])\s*\n\s*"', r'\1,\n"', json_str)
        json_str = re.sub(r'([\]}\w"])\s+"(?=[^:]*:)', r'\1,"', json_str)
        json_str = re.sub(r'(?<![\"\w])traits(?=\s*:)', '"traits"', json_str)
        json_str = re.sub(r'(?<![\"\w])name(?=\s*:)', '"name"', json_str)
        json_str = re.sub(r'(?<![\"\w])confidence(?=\s*:)', '"confidence"', json_str)
        json_str = re.sub(r'(?<![\"\w])evidence(?=\s*:)', '"evidence"', json_str)
        json_str = re.sub(r'(?<![\"\w])quote(?=\s*:)', '"quote"', json_str)
        json_str = re.sub(r"'(.*?)'", r'"\1"', json_str)

        def escape_quotes_in_string(match):
            content = match.group(1)
            escaped = content.replace('"', '\\"')
            return f'"{escaped}"'

        json_str = re.sub(r'"([^"\\]*(?:\\.[^"\\]*)*)"', escape_quotes_in_string, json_str)
        return json_str

    def _parse_response(self, response_text: str) -> List[Dict[str, Any]]:
        """Legacy multi-strategy response parser (used as fallback)."""
        response_text = re.sub(r'```\w*\n?', '', response_text)
        response_text = re.sub(r'```', '', response_text)

        traits = self._parse_simple_text_format(response_text)
        if traits:
            logger.info(f"Legacy parser: simple text format yielded {len(traits)} traits")
            return traits

        traits = self._extract_traits_from_json_text(response_text)
        if traits:
            logger.info(f"Legacy parser: JSON-text extraction yielded {len(traits)} traits")
            return traits

        json_str = self._extract_json_object(response_text)
        if not json_str:
            logger.error("Legacy parser: no JSON object found in response")
            traits = self._extract_traits_with_regex(response_text)
            if traits:
                logger.warning(f"Legacy parser: regex fallback yielded {len(traits)} traits")
            return traits

        json_str = self._sanitize_json_string(json_str)

        try:
            data = json.loads(json_str)
            validated = self._validate_traits_data(data)
            logger.info(f"Legacy parser: JSON path yielded {len(validated)} traits")
            return validated
        except json.JSONDecodeError as exc:
            logger.warning(f"Legacy parser: JSON decode failed: {exc}")
            relaxed = json_str.replace('\n', '\\n').replace('\r', '\\r')
            try:
                data = json.loads(relaxed)
                validated = self._validate_traits_data(data)
                logger.info(f"Legacy parser: relaxed JSON yielded {len(validated)} traits")
                return validated
            except Exception as inner_exc:
                logger.error(f"Legacy parser: relaxed JSON also failed: {inner_exc}")

            traits = self._extract_traits_with_regex(response_text)
            logger.warning(f"Legacy parser: final regex fallback yielded {len(traits)} traits")
            return traits

        except ValueError as exc:
            logger.error(f"Legacy parser: validation error: {exc}")
            traits = self._extract_traits_with_regex(response_text)
            return traits

    def _extract_traits_with_regex(self, response_text: str) -> List[Dict[str, Any]]:
        """Extract traits using regex patterns as last-resort fallback."""
        traits = []
        trait_pattern = (
            r'"name"\s*:\s*[\u201c\u201d"]\s*([^\u201c\u201d"]+)\s*[\u201c\u201d"]'
            r'\s*,\s*"confidence"\s*:\s*(\d+)'
            r'\s*,\s*"evidence"\s*:\s*[\u201c\u201d"]\s*([^\u201c\u201d"]*)\s*[\u201c\u201d"]'
            r'\s*,\s*"quote"\s*:\s*[\u201c\u201d"]\s*([^\u201c\u201d"]*)\s*[\u201c\u201d"]'
        )
        for m in re.finditer(trait_pattern, response_text, re.DOTALL | re.IGNORECASE):
            traits.append({
                'name': m.group(1).strip(),
                'confidence': int(m.group(2)),
                'evidence': m.group(3).strip(),
                'quote': m.group(4).strip(),
            })
        logger.info(f"_extract_traits_with_regex: found {len(traits)} traits")
        return traits

    def _extract_traits_from_json_text(self, text: str) -> List[Dict[str, Any]]:
        """Extract traits from JSON-like text using robust regex patterns."""
        traits = []
        text = re.sub(r'```\w*\n?', '', text.strip())
        text = re.sub(r'```', '', text)
        trait_pattern = (
            r'\{\s*"name"\s*:\s*[\u201c\u201d"]\s*([^\u201c\u201d"]+)\s*[\u201c\u201d"]'
            r'\s*,\s*"confidence"\s*:\s*(\d+)'
            r'\s*,\s*"evidence"\s*:\s*[\u201c\u201d"]\s*([^\u201c\u201d"]*)\s*[\u201c\u201d"]'
            r'\s*,\s*"quote"\s*:\s*[\u201c\u201d"]\s*([^\u201c\u201d"]*)\s*[\u201c\u201d"]\s*\}'
        )
        for match in re.finditer(trait_pattern, text, re.DOTALL | re.IGNORECASE):
            traits.append({
                'name': match.group(1).strip(),
                'confidence': int(match.group(2)),
                'evidence': match.group(3).strip(),
                'quote': match.group(4).strip(),
            })
        logger.info(f"_extract_traits_from_json_text: found {len(traits)} traits")
        return traits

    def _parse_simple_text_format(self, response_text: str) -> List[Dict[str, Any]]:
        """Parse simple text format: TRAIT:/CONFIDENCE:/EVIDENCE:/QUOTE: blocks."""
        traits = []
        trait_blocks = re.split(r'TRAIT:\s*', response_text)
        for block in trait_blocks[1:]:
            lines = block.strip().split('\n')
            if len(lines) < 4:
                continue
            trait_dict: Dict[str, Any] = {}
            for line in lines[:4]:
                if line.startswith('TRAIT:'):
                    trait_dict['name'] = line.replace('TRAIT:', '').strip()
                elif line.startswith('CONFIDENCE:'):
                    m = re.search(r'(\d+)', line)
                    trait_dict['confidence'] = int(m.group(1)) if m else 50
                elif line.startswith('EVIDENCE:'):
                    trait_dict['evidence'] = line.replace('EVIDENCE:', '').strip()
                elif line.startswith('QUOTE:'):
                    trait_dict['quote'] = line.replace('QUOTE:', '').strip()
            if all(k in trait_dict for k in ('name', 'confidence', 'evidence', 'quote')):
                traits.append(trait_dict)
        return traits
