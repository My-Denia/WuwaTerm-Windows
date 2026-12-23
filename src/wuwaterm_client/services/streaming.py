"""Order previews by source scalar offsets. Only a terminal result leaves this call."""
from ..knowledge import CAPABILITY_STREAM


async def translate_with_preview(client, capabilities, render, text, **options):
    if render and CAPABILITY_STREAM in (capabilities or ()):
        parts = {}

        def preview(start, end, translated):
            # Drafts (including shorter retries) and checked segments share one source span.
            parts[start, end] = translated
            render("".join(parts[key] for key in sorted(parts)))

        options["on_preview"] = preview
    result = await client.translate(text, **options)
    if render:
        render(None)
    return result
