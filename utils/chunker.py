"""Post-boundary content chunker for AI engine phases."""

from typing import List, Tuple
from scraper.models import BlogPost
from utils.logger import setup_logger

logger = setup_logger('utils.chunker', 'logs/ai_engine.log')


def chunk_posts(
    posts: List[BlogPost],
    max_chars_per_chunk: int = 40000,
) -> List[List[BlogPost]]:
    """
    Split a list of BlogPost objects into chunks that respect post boundaries.

    Each chunk is a contiguous sub-list of posts whose combined content length
    stays UNDER max_chars_per_chunk **unless** a single post already exceeds
    that limit (in which case the post gets its own chunk rather than being
    dropped or truncated).

    Args:
        posts:              Ordered list of BlogPost objects to chunk.
        max_chars_per_chunk: Soft character ceiling per chunk. Splitting always
                             happens at a post boundary, so the actual size of a
                             chunk may exceed this value when a single post is
                             longer than the limit.

    Returns:
        List of chunks, where each chunk is a List[BlogPost].
        Returns a single chunk containing all posts if the total content fits
        within max_chars_per_chunk.
    """
    if not posts:
        return []

    total_chars = sum(len(p.content) for p in posts)

    if total_chars <= max_chars_per_chunk:
        logger.info(
            f"chunker: {len(posts)} posts / {total_chars} chars "
            f"fit in one chunk (limit={max_chars_per_chunk})"
        )
        return [posts]

    chunks: List[List[BlogPost]] = []
    current_chunk: List[BlogPost] = []
    current_size = 0

    for post in posts:
        post_size = len(post.content)

        if current_chunk and current_size + post_size > max_chars_per_chunk:
            # Seal the current chunk before adding this post
            chunks.append(current_chunk)
            current_chunk = []
            current_size = 0

        current_chunk.append(post)
        current_size += post_size

    if current_chunk:
        chunks.append(current_chunk)

    chunk_sizes = [sum(len(p.content) for p in c) for c in chunks]
    logger.info(
        f"chunker: {len(posts)} posts split into {len(chunks)} chunks "
        f"(sizes: {chunk_sizes}, limit={max_chars_per_chunk})"
    )
    return chunks


def posts_to_text(posts: List[BlogPost]) -> Tuple[str, List[str]]:
    """
    Convert a list of BlogPost objects into a single raw-text string and a
    flat list of all their tags, replicating the format used by ContentAggregator.

    Args:
        posts: List of BlogPost objects.

    Returns:
        Tuple of (raw_text, all_tags).
    """
    text_parts: List[str] = []
    all_tags: List[str] = []

    for post in posts:
        if post.title:
            text_parts.append(f"## {post.title}\n")
        text_parts.append(post.content)
        text_parts.append("\n")
        all_tags.extend(post.tags)

    return "\n".join(text_parts), all_tags
