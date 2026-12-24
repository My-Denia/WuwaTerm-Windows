from wuwaterm_client.segmentation import SEGMENT_LIMIT, Segment, _check_limit, _native_kernel


def segment_text(text: str, limit: int = SEGMENT_LIMIT) -> list[Segment]:
    """Cut ``text`` into segments of at most ``limit`` scalars of core."""
    _check_limit(limit)
    return [Segment(*row) for row in _native_kernel.segment_text(text, limit)]
