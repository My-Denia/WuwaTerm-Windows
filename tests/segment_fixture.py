from wuwaterm_client.segmentation import SEGMENT_LIMIT, Segment, _check_limit, _native_kernel


def segment_text(text: str, limit: int = SEGMENT_LIMIT) -> list[Segment]:
    """Cut ``text`` into segments of at most ``limit`` scalars of core."""
    _check_limit(limit)
    return [Segment(*row) for row in _native_kernel.segment_text(text, limit)]


def alignment_rows(doc):
    """Compare trusted native occurrences against the imported workfile ranges."""
    def span(text, bounds):
        a, b = bounds
        return {"start": a, "end": b, "text": text[a:b]}

    return [{"source": span(doc.source, row["source"]),
             "target": span(doc.target, row["target"]) if row["trusted"] else None}
            for row in doc.query("memory")]
