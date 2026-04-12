"""Essay summarization engine."""

from typing import List, Optional
from ai_engine.ollama_client import OllamaClient
from scraper.models import BlogPost
from utils.chunker import chunk_posts, posts_to_text
from utils.logger import setup_logger

logger = setup_logger('ai_engine.summarizer', 'logs/ai_engine.log')


class EssaySummarizer:
    """Generates personal essay from aggregated blog content.

    Chunking strategy
    -----------------
    When the total content of the supplied posts exceeds *max_chars_per_chunk*,
    the list is split into sub-lists at post boundaries (never mid-post).  Each
    chunk is summarised independently into a short partial summary of at most
    *chunk_summary_words* words.  The partial summaries are then concatenated
    and returned as the final output.

    NOTE: A second-pass synthesis (summarising the partial summaries into a
    single polished essay) is intentionally NOT implemented here but is the
    natural next step if the concatenated output feels fragmented.
    """

    def __init__(
        self,
        ollama_client: OllamaClient,
        target_words: int = 750,
        max_chars_per_chunk: int = 40000,
        chunk_summary_words: int = 200,
    ):
        """
        Args:
            ollama_client:       Configured Ollama client.
            target_words:        Word-count target for single-chunk (full-content)
                                 summarisation.  Not used in multi-chunk mode;
                                 kept for backward compatibility and future
                                 second-pass use.
            max_chars_per_chunk: Soft character ceiling per chunk.  Splitting
                                 always happens at a post boundary.
            chunk_summary_words: Word-count target for each per-chunk partial
                                 summary when chunking is active.
        """
        self.ollama = ollama_client
        self.target_words = target_words
        self.max_chars_per_chunk = max_chars_per_chunk
        self.chunk_summary_words = chunk_summary_words

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def summarize(self, posts: List[BlogPost], tags: list) -> str:
        """
        Generate a personal essay (or concatenated partial summaries) from a
        list of BlogPost objects.

        Args:
            posts: Ordered list of text_clear BlogPost objects.
            tags:  Global tag list for the blog (passed as context).

        Returns:
            Generated essay / concatenated partial summaries as a string.
        """
        if not posts:
            logger.warning("summarizer: no posts supplied")
            return ""

        tags_str = ", ".join(tags) if tags else "no tags"
        chunks = chunk_posts(posts, self.max_chars_per_chunk)

        if len(chunks) == 1:
            raw_text, _ = posts_to_text(chunks[0])
            logger.info(
                f"Single-pass summarization | {len(raw_text)} chars | "
                f"target {self.target_words} words"
            )
            return self._call_ollama(raw_text, tags_str, self.target_words)

        # Multi-chunk path
        logger.info(
            f"Multi-chunk summarization | {len(chunks)} chunks | "
            f"{sum(len(p.content) for p in posts)} total chars | "
            f"target {self.chunk_summary_words} words/chunk"
        )
        partial_summaries: List[str] = []
        for i, chunk in enumerate(chunks, 1):
            raw_text, _ = posts_to_text(chunk)
            logger.info(
                f"Summarizing chunk {i}/{len(chunks)} | "
                f"{len(raw_text)} chars | {len(chunk)} posts"
            )
            partial = self._call_ollama(raw_text, tags_str, self.chunk_summary_words)
            partial_summaries.append(partial)

        # TODO (future): implement a second-pass synthesis prompt here that
        # takes `partial_summaries` and produces a single coherent essay.
        # For now, concatenate with a separator.
        essay = "\n\n---\n\n".join(partial_summaries)
        word_count = len(essay.split())
        logger.info(f"Multi-chunk essay assembled: {word_count} words from {len(chunks)} chunks")
        return essay

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _call_ollama(self, raw_content: str, tags_str: str, target_words: int) -> str:
        """Build the prompt and call Ollama; return the generated text."""
        prompt = (
            f"Analyze this blog content and write a personal essay ({target_words} words):\n\n"
            f"BLOG CONTENT:\n{raw_content}\n\n"
            f"TAGS: {tags_str}\n\n"
            "INSTRUCTIONS:\n"
            "- Write in first person as if the author is reflecting on their own worldview\n"
            "- The essay should synthesize the key themes, values, and personality from the blog\n"
            f"- Aim for {target_words} words (\u00b110% acceptable)\n"
            "- Use a thoughtful, introspective tone\n"
            "- Structure with clear paragraphs exploring major themes\n"
            "- Do NOT include meta-commentary about the analysis\n\n"
            "Begin the essay now:"
        )

        system_prompt = (
            "You are an expert at analyzing personal blogs and synthesizing their themes "
            "into coherent personal essays. "
            "You understand nuance, subtext, and the deeper meaning behind expressed ideas "
            "and interests. "
            "Write essays that are authentic, insightful, and reflect the true voice of the author."
        )

        result = self.ollama.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=0.7,
            top_p=0.9,
        )

        word_count = len(result.split())
        logger.info(f"Essay generated: {word_count} words")
        return result
