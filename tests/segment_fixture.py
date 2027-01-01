def alignment_rows(doc):
    """Compare trusted native occurrences against the imported workfile ranges."""
    def span(text, bounds):
        a, b = bounds
        return {"start": a, "end": b, "text": text[a:b]}

    return [{"source": span(doc.source, row["source"]),
             "target": span(doc.target, row["target"]) if row["trusted"] else None}
            for row in doc.query("memory")]
