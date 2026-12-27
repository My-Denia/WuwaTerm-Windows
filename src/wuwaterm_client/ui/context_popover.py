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
    ("senses", "义项", ("surface", "en_norm", "field_role")),
    ("phrases", "固定短语", ("phrase_zh", "phrase_en")),
    ("relations", "关系", ("relation_type", "related_zh", "related_en")),
    ("examples", "官方双语例句", ("zh", "en")),
)


def inspect_selection(view):
    if not view._input_ready():
        return
    editor = view.target_edit if view._last_side == "target" else view.source_edit
    if not editor.selected_raw_text().strip():
        editor = view.source_edit if editor is view.target_edit else view.target_edit
    surface = editor.selected_raw_text().strip()
    if not surface or len(surface) > 200:
        view.status_label.setText(strings.MANUSCRIPT_LOOKUP_NO_SELECTION if not surface else "请选取不超过 200 字的词句")
        return
    start = editor.raw_offset_at_position(editor.textCursor().selectionStart())
    excerpt = editor.raw_text()[max(0, start - 100):start + 300]
    from_target = editor is view.target_edit
    destination = view.source_edit if from_target else view.target_edit
    document_direction = view._payload["direction"]
    direction = ({"en": "zh", "zh": "en"}[document_direction] if from_target else document_direction)
    revision = view._controller.edits.document_revision
    dialog = view.context_dialog = QDialog(view)
    dialog.setWindowTitle("查证选区")
    dialog.resize(480, 420)
    layout = QVBoxLayout(dialog)
    report = QPlainTextEdit(dialog)
    report.setReadOnly(True)
    report.setPlainText(surface + "\n正在查证…")
    layout.addWidget(report)
    choices = QComboBox(dialog)
    choices.setEditable(True)
    choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    choices.setEnabled(False)
    choices.lineEdit().setPlaceholderText("选择或输入译法")
    layout.addWidget(choices)
    actions = QHBoxLayout()
    layout.addLayout(actions)
    adopt = QPushButton("采用到原文" if from_target else "采用到译文", dialog)
    save = QPushButton(strings.TERMBASE_PROMOTE_BUTTON, dialog)
    for button in (adopt, save):
        button.setAutoDefault(False)
        button.setEnabled(False)
        actions.addWidget(button)

    def apply(save_term):
        target = choices.currentText().strip()
        if not target or not view._input_ready():
            return
        if revision != view._controller.edits.document_revision:
            report.setPlainText("稿件已变化，请重新选取词句。")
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
        lines = [surface]
        for target in dict.fromkeys(local_choices(view, surface, document_direction, from_target)):
            lines.append("用户确认 · " + target)
            choices.addItem(target)
        try:
            data = await evidence(view._api_client, surface, direction, excerpt)
            if view.context_dialog is not dialog:
                return
            official = data.get("official")
            state = data.get("provenance")
            if state == "official_confirmed" and official:
                lines.append("\n官方确认")
                for key, label in zip(("zh", "en", "ja", "ko"), ("中", "英", "日", "韩")):
                    lines.append(f"{label}  {official.get(key) or '—'}")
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
            for key, title, fields in _SECTIONS:
                rows = data.get(key, ())
                if rows:
                    lines.append("\n" + title)
                for row in rows:
                    lines.append(" · ".join(row[k] for k in fields if row.get(k)))
                    if key in ("dossiers", "candidates", "phrases", "senses"):
                        target = row.get(direction) or row.get("phrase_" + direction)
                        if key == "senses" and direction == "en":
                            target = row.get("en_norm")
                        if target and choices.findText(target) < 0:
                            choices.addItem(target)
            if data.get("knowledge_status") != "unavailable" and not data.get("examples_available"):
                lines.append("\n暂无双语语料")
            if data.get("truncated"):
                lines.append("仅显示部分资料")
        except (ClientError, KeyError, ValueError, TypeError, AttributeError):
            lines.append("查证暂不可用，请稍后重试。")
        if view.context_dialog is dialog:
            report.setPlainText("\n".join(lines))
            choices.setEnabled(True)
            adopt.setEnabled(not destination.isReadOnly())
            save.setEnabled(True)

    task = dialog.lookup_task = asyncio.ensure_future(lookup())

    def finish():
        view.context_dialog = None
        task.cancel()
        dialog.deleteLater()

    dialog.finished.connect(finish)
    dialog.open()
