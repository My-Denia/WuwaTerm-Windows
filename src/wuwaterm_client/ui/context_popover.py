"""Selection evidence. Only explicit actions can change the manuscript or glossary."""
import asyncio
from dataclasses import asdict

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from .. import strings
from ..api import CAPABILITY_INSPECT
from ..errors import ClientError


async def evidence(client, surface, direction, excerpt):
    if CAPABILITY_INSPECT in await client.get_capabilities():
        return await client.inspect_knowledge(surface, direction, excerpt)
    terms = await client.lookup_terms(surface)
    exact = next((m for m in terms.matches if m.reason == "exact" or
                  surface.casefold() in (m.zh.casefold(), m.en.casefold())), None)
    candidates = [asdict(m) for m in terms.matches if m != exact]
    status = "unavailable"
    try:
        result = await client.query_knowledge(surface)
        status = "available"
        if not result.abstained:
            candidates.extend(asdict(hit) for hit in result.hits)
    except ClientError:
        pass  # Old installations can serve the dictionary without a knowledge DB.
    return {
        "official": asdict(exact) if exact else None,
        "provenance": "official_confirmed" if exact else (
            "retrieval_candidate" if candidates else None
        ),
        "knowledge_status": status, "candidates": candidates,
    }


def local_choices(view, surface, direction, from_target):
    store = view._termbase_store
    if store.usable:
        for entry in store.entries:
            source = entry["source"]
            target = source if entry["kind"] == "do_not_translate" else entry["target"]
            if entry["direction"] == direction and (target if from_target else source) == surface:
                yield source if from_target else target
    memory = view._translation_memory
    if memory is not None and memory.usable:
        try:
            if from_target:
                yield from memory.sources_for_target(surface, direction)
                return
            matches = memory.lookup_segment(surface, direction)
        except ValueError:
            return
        for match in matches:
            if match.entry.source_text == surface:
                yield match.entry.target_text


_SECTIONS = (
    ("candidates", "检索候选", ("zh", "en", "context_gloss")),
    ("dossiers", "档案", ("zh", "en", "pronoun", "summary")),
    ("senses", "英文用法（忽略大小写）", ("en_norm",)),
    ("phrases", "固定短语", ("phrase_zh", "phrase_en")),
    ("relations", "相关条目", ("related_zh", "related_en")),
    ("examples", "官方双语例句", ("zh", "en")),
)


def supplied_for_selection(view, side, start, surface, direction):
    """Only matching references sent for this exact live delivery."""
    if not view._segment_prompt_refs:
        return []
    doc = view._controller.edits.ownership
    focus = doc.native.focus(side, start)
    row = (focus or {}).get("row")
    record = view._segment_prompt_refs.get(row["receipt"]) if row else None
    if not record or not record.references:
        return []
    a, b = row[side]
    if not a <= start < start + len(surface) <= b or record.is_stale(
        source_text=doc.read_slice("source", *row["source"]),
        target_text=doc.read_slice("target", *row["target"]),
    ):
        return []
    refs = record.references
    lang = direction if side == "target" else ("en" if direction == "zh" else "zh")
    key = surface.lower()
    related = []
    for item in refs.items:
        if key != getattr(item, lang).strip().lower() and not (side == "source" and key == item.source.strip().lower()):
            continue
        if any(refs.calls[i].outcome == "response_received" for i in item.call_indexes):
            label = strings.PROMPT_REFS_GROUP_TITLE[item.kind]
            related.append(f"{label} · {item.zh} · {item.en}")
    return ["翻译这段时给模型的参考", *related, "译文可能没用到，也可能在这里另有所指。", ""] if related else []


def inspect_selection(view):
    if not view._input_ready():
        return
    editor = view.target_edit if view._last_side == "target" else view.source_edit
    raw = editor.selected_raw_text()
    if not raw.strip():
        editor = view.source_edit if editor is view.target_edit else view.target_edit
        raw = editor.selected_raw_text()
    selection = editor.raw_selection()
    surface = raw.strip()
    if not selection or not surface or len(surface) > 200:
        view.status_label.setText(strings.MANUSCRIPT_LOOKUP_NO_SELECTION if not surface else "请选取不超过 200 字的词句")
        return
    start = selection[0] + len(raw) - len(raw.lstrip())
    doc = view._controller.edits.ownership
    excerpt = doc.read_slice(editor.side, max(0, start - 100), min(doc.text_len(editor.side), start + 300))
    from_target = editor is view.target_edit
    destination = view.source_edit if from_target else view.target_edit
    document_direction = view._controller.edits.meta("direction")
    direction = ({"en": "zh", "zh": "en"}[document_direction] if from_target else document_direction)
    revision = view._controller.edits.document_revision
    view._open_inspector(view.reference_scroll)
    dialog = view.context_dialog = QDialog(view)
    dialog.setWindowTitle("查证选区")
    dialog.resize(480, 420)
    layout = QVBoxLayout(dialog)
    report = QPlainTextEdit(dialog)
    report.setReadOnly(True)
    lines = [surface, *supplied_for_selection(view, editor.side, start, surface, document_direction)]
    report.setPlainText("\n".join([*lines, "正在查证…"]))
    layout.addWidget(report)
    choices = QComboBox(dialog)
    choices.setEditable(True)
    choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    choices.setEnabled(False)
    prompt = "反查原文或输入原词" if from_target else "选择或输入译法"
    choices.setAccessibleName(prompt)
    choices.lineEdit().setPlaceholderText(prompt)
    layout.addWidget(choices)
    actions = QHBoxLayout()
    layout.addLayout(actions)
    location = destination.textCursor()
    side_label = "原文" if from_target else "译文"
    adopt = QPushButton(f"替换{side_label}选区" if location.hasSelection() else f"插入{side_label}光标处", dialog)
    save = QPushButton(strings.TERMBASE_PROMOTE_BUTTON, dialog)
    for button in (adopt, save):
        button.setAutoDefault(False)
        button.setEnabled(False)
        actions.addWidget(button)

    def current():
        if not view._input_ready():
            return False
        if revision != view._controller.edits.document_revision or selection != editor.raw_selection():
            report.setPlainText("稿件或选区已变化，请重新选取词句。")
            return False
        return True

    def correct():
        if not current() or editor.isReadOnly():
            return
        if not editor.select_raw_span({"start": start, "end": start + len(surface), "text": surface}):
            return
        dialog.accept()
        bar = view.find_bar
        bar.open_bar(replace=True, side="target")
        bar.find_replace_edit.setText(surface)
        bar.find_replace_edit.setFocus()
        bar.find_replace_edit.selectAll()

    if from_target and not editor.isReadOnly() and "\n" not in surface and "\r" not in surface:
        edit = QPushButton("改这处译文", dialog)
        edit.setAutoDefault(False)
        edit.clicked.connect(correct)
        edit.setObjectName("primaryButton")
        layout.insertWidget(layout.indexOf(choices), edit)
        dialog.setTabOrder(report, edit)
        dialog.setTabOrder(edit, choices)

    def apply(save_term):
        target = choices.currentText().strip()
        if not target or not current():
            return
        cursor = destination.textCursor()
        if not save_term and (cursor.position(), cursor.anchor()) != (location.position(), location.anchor()):
            report.setPlainText("插入位置已变化，请重新选取词句。")
            return
        dialog.accept()
        if save_term:
            source, translation = (target, surface) if from_target else (surface, target)
            view.show_termbase_dialog(source=source, target=translation, direction=document_direction)
        elif not destination.isReadOnly():
            destination.insertPlainText(target)
            destination.setFocus()

    adopt.clicked.connect(lambda: apply(False))
    save.clicked.connect(lambda: apply(True))

    async def lookup():
        for target in dict.fromkeys(local_choices(view, surface, document_direction, from_target)):
            lines.append("用户确认 · " + target)
            choices.addItem(target)
        try:
            data = await evidence(view._api_client, surface, direction, excerpt)
            if view.context_dialog is not dialog:
                return
            official = data.get("official")
            state = data.get("provenance")
            owners: dict[str, None] = {}
            if state == "official_confirmed" and official:
                lines.extend(("\n官方对照", f"{official['zh']} · {official['en']}"))
                if official.get("category") == "skill":
                    # Search relations can mix namesakes. Use only the bilingual card.
                    owners = dict.fromkeys(
                        " · ".join(filter(None, (r.get("label_zh"), r.get("label_en"))))
                        for d in data.get("dossiers", ())
                        if d.get("entity_type") == "combat_skill"
                        and d.get("zh") == official["zh"] and d.get("en") == official["en"]
                        for r in d.get("relations", ()) if r.get("relation_type") == "skill_of"
                    )
                    if names := " / ".join(filter(None, owners)):
                        lines.append(f"技能归属  {names}")
                for key, label in (("ja", "日"), ("ko", "韩")):
                    if official.get(key):
                        lines.append(f"{label}  {official[key]}")
                if choices.findText(official[direction]) < 0:
                    choices.addItem(official[direction])
            elif state == "retrieval_candidate":
                lines.append("检索候选")
            elif state == "unrecorded_model" and not choices.count():
                lines.append("未收录·模型译法")
            elif state is None and not choices.count():
                lines.append("未找到确切词条")
            if data.get("knowledge_status") == "unavailable":
                lines.append("知识库暂不可用")
            lookup_side = "en" if direction == "zh" else "zh"
            for key, title, fields in _SECTIONS:
                rows = data.get(key, ())
                section = []
                for row in rows:
                    same_card = key == "dossiers" and official and len(rows) == 1 and (
                        row.get("zh"), row.get("en")
                    ) == (official["zh"], official["en"])
                    shown = ("pronoun", "summary") if same_card else fields
                    text = " · ".join(row[k] for k in shown if row.get(k))
                    if text and not (key == "relations" and text in owners):
                        section.append(text)
                    # Folded usage strings and longer phrases are evidence.
                    # Only offer display spellings for the selected expression.
                    if key == "phrases" and row.get("phrase_" + lookup_side) == surface:
                        target = row.get("phrase_" + direction)
                    elif key in ("dossiers", "candidates"):
                        target = row.get(direction)
                    else:
                        continue
                    if target and choices.findText(target) < 0:
                        choices.addItem(target)
                if section:
                    lines.extend(("\n" + title, *dict.fromkeys(section)))
            if data.get("knowledge_status") != "unavailable" and not data.get("examples_available"):
                lines.append("\n暂无官方双语例句")
            if data.get("truncated"):
                lines.append("仅显示部分资料")
        except (ClientError, KeyError, ValueError, TypeError, AttributeError):
            lines.append("查证暂不可用，请稍后重试。")
        if view.context_dialog is dialog and current():
            report.setPlainText("\n".join(lines))
            if choices.count() > 1:
                choices.setCurrentIndex(-1)
            choices.setEnabled(True)

            def actions_for(text):
                filled = bool(text.strip())
                adopt.setEnabled(filled and not destination.isReadOnly())
                save.setEnabled(filled)

            choices.currentTextChanged.connect(actions_for)
            actions_for(choices.currentText())

    task = dialog.lookup_task = asyncio.ensure_future(lookup())

    def finish():
        view.context_dialog = None
        task.cancel()
        dialog.deleteLater()

    dialog.finished.connect(finish)
    dialog.open()
