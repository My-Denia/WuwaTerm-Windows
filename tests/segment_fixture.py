from wuwaterm_client import segmentation as seg


def alignment_rows(doc):
    """Compare trusted native occurrences against the imported workfile ranges."""
    def span(text, bounds):
        a, b = bounds
        return {"start": a, "end": b, "text": text[a:b]}

    return [{"source": span(doc.source, row["source"]),
             "target": span(doc.target, row["target"]) if row["trusted"] else None}
            for row in doc.query("memory")]


def _materialize(rows):
    return [
        seg.SegmentPair(idx, status, hard_cut, seg.Region(*src), seg.Region(*tgt))
        for idx, status, hard_cut, src, tgt in rows
    ]


def pair_segments(source, target, limit=seg.SEGMENT_LIMIT, alignments=None):
    return _materialize(seg._native_kernel.pair_segments(source, target, limit, alignments))


def pair_segments_with_gaps(source, target, limit=seg.SEGMENT_LIMIT, alignments=None):
    rows, version = seg._native_kernel.pair_segments_with_gaps(source, target, limit, alignments)
    return _materialize(rows), str(version)
