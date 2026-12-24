"""Synthetic document events for desktop transport and editor tests."""

import json

import httpx


def frame(name, **fields):
    return f"event: {name}\ndata: {json.dumps(fields)}\n\n".encode()


def begin(count, direction="en", request_id="r"):
    return frame("start", units=count, remaining=count, direction=direction, request_id=request_id)


def complete(count):
    return frame("complete", status="done", usage={"model_calls": count})


def spans(body):
    source = body["source"]
    done = {d["start"] for d in body["done"]}
    for scope in body.get("scope", [{"start": 0, "end": len(source)}]):
        a, b = scope["start"], scope["end"]
        text = source[a:b]
        if a not in done:
            yield dict(start=a, end=b, core_start=b - len(text.lstrip()), core_end=a + len(text.rstrip()))


def answer(request, text, *, kind="llm", request_id="r", direction="en", dictionary_miss=False, **extra):
    body = json.loads(request.content)
    units = list(spans(body))
    stream = begin(len(units), body.get("to", direction), request_id)
    for unit in units:
        source = body["source"][unit["core_start"] : unit["core_end"]]
        stream += frame("unit", **unit)
        stream += frame(
            "segment",
            **unit,
            text=text(source) if callable(text) else text,
            kind=kind,
            dictionary_miss=dictionary_miss,
            **extra,
        )
    return httpx.Response(200, content=stream + complete(len(units)))
