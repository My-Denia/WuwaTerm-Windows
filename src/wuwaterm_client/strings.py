"""Every user-facing literal in the WuwaTerm desktop client, in one place.

The ui/ package and errors.py import display-text constants from this module.
Text provided by Qt or returned by the service is handled separately.

The values are Chinese; the constant NAMES are a contract. Tests and the
error map identify a message by its name, so a name may never be renamed or
dropped to change wording - only its value moves.

The flat list makes the application's own wording easy to find. Mappings from
service values to text live in the views that consume them.

Two wordings here are not free choices:

* the cancellation lines must match what client/README.md pins down in
  English - cancelling ends the WAIT, not the work. A request the service
  already holds is finished and paid for whether or not anyone is still
  listening, so nothing here may promise that the request was stopped.
* the endpoint chip says "configured", never "connected". Nothing in this
  client has spoken to the server before its first successful request, so
  the stronger word would be a claim it cannot back.
"""

from __future__ import annotations

# -- Application chrome ----------------------------------------------------
# The product name stays as it is: it names the executable, the window in the
# taskbar and the service the operator hands out credentials for. It is an
# identifier the owner matches against, not a sentence to be read, and the
# design wireframes carry it untranslated for the same reason.

APP_TITLE = "WuwaTerm"

MENU_FILE = "文件(&F)"
MENU_CONNECT_SERVER = "设置词库与连接…"
MENU_QUIT = "退出"
MENU_HELP = "帮助(&H)"
MENU_ABOUT = "关于"
ABOUT_TEXT = "WuwaTerm 桌面客户端。调用 wuwaterm 的 HTTP 接口，并展示接口返回的结果。"
# 版本行由「关于」对话框从 wuwaterm_client.__version__ 填入：报告问题时先看它。
ABOUT_VERSION = "客户端版本 {version}"

STATUS_BAR_READY = "就绪"
STATUS_BAR_TRANSLATING = "正在翻译…"
STATUS_BAR_DONE = "完成"
STATUS_BAR_LAST_REQUEST_FAILED = "上次请求失败"
STATUS_BAR_NOT_CONFIGURED = "未配置"
STATUS_COPIED = "已复制到剪贴板。"

# -- Connection state (main window) ----------------------------------------
# Shown at all times: which server this client talks to, or that it has none.
# The unconfigured line names where to fix it, because the state it describes
# is reached without the owner doing anything - a missing or unreadable
# config.json puts the client here on the next launch. It must not offer a
# development address as an example: that is the substitution this whole
# state exists to stop being silent about.

ENDPOINT_CONFIGURED = "服务器地址：{base_url}"
ENDPOINT_NOT_CONFIGURED = (
    "服务器地址：尚未配置。请先在「文件 > 设置」中填写服务器地址，再发起请求。"
)

ENDPOINT_CHIP_CONFIGURED = "已配置"
ENDPOINT_CHIP_NOT_CONFIGURED = "未配置"
ENDPOINT_CHIP_NO_ADDRESS = "未设置地址"
ENDPOINT_CHIP_TOOLTIP_CONFIGURED = "本客户端的请求都会发往：{base_url}"
ENDPOINT_CHIP_TOOLTIP_NOT_CONFIGURED = (
    "尚未配置服务器地址，不会发出任何请求。可在「文件 > 设置」中填写。"
)

STATUS_UNKNOWN_VALUE = "未知"
STATUS_YES = "是"
STATUS_NO = "否"
STATUS_LOADING = "加载中…"

# -- Navigation and page titles --------------------------------------------
# The order the owner meets them in: term lookup first, because it is the
# reflex action; translation second, because it is the one that spends money;
# service status last, because it is only read when something looks wrong.

NAV_ITEM_TERMS = "查词"
NAV_ITEM_TRANSLATE = "短译"
NAV_ITEM_MANUSCRIPT = "稿件"

PAGE_TITLE_TERMS = "术语查词"
PAGE_TITLE_TRANSLATE = "文本翻译"

# -- Local manuscript workbench -----------------------------------------
MANUSCRIPT_REVIEW = "检查译文"
MANUSCRIPT_NEW = "新稿"
MANUSCRIPT_OPEN = "打开稿件"
MANUSCRIPT_SAVE = "保存稿件"
MANUSCRIPT_SAVE_AS = "另存稿件"
MANUSCRIPT_DISCARD = "放弃更改"
MANUSCRIPT_FILE_FILTER = "WuwaTerm 稿件 (*.json);;所有文件 (*)"
MANUSCRIPT_EXPORT_REPORT = "导出检查报告"
MANUSCRIPT_REPORT_FILTER = "Markdown 检查报告 (*.md);;所有文件 (*)"
MANUSCRIPT_EXPORT_DONE = "已导出检查报告。要继续编辑，请保存稿件。"
MANUSCRIPT_EXPORT_FAILED = "无法导出检查报告：{reason}"
MANUSCRIPT_EXPORT_OVER_MANUSCRIPT = "报告会覆盖当前稿件，请换一个文件名。"
MANUSCRIPT_REPORT_NOT_MANUSCRIPT = "这是检查报告。要继续编辑，请打开保存的稿件文件。"
MANUSCRIPT_REPLACEMENT = "替换为"
MANUSCRIPT_REPLACEMENT_HINT = "输入需要替换成的文本"
MANUSCRIPT_REPLACE = "替换这一处"
MANUSCRIPT_UNDO = "撤销修订"
MANUSCRIPT_REDO = "重做"
MANUSCRIPT_UNSAVED = "未保存"
MANUSCRIPT_NO_REPORT = "还没有检查结果"
MANUSCRIPT_REVIEWING = "正在检查…"
MANUSCRIPT_REVIEW_STOPPED = "已取消等待。可重新检查。"
MANUSCRIPT_REPORT_STALE = "报告已过期，请重新检查。"
MANUSCRIPT_REPORT_UNSAVEABLE = "报告不符合稿件保存格式，未使用该结果。"
MANUSCRIPT_CURRENT_REPORT = "术语检查：{count} 条，未评估 {not_evaluated} 条。"
MANUSCRIPT_SCOPED_REPORT = "仅检查了 {checked}/{total} 段：{count} 条，未评估 {not_evaluated} 条。"
MANUSCRIPT_REPORT_TRUNCATED = "仅显示部分结果，请分段检查。"
MANUSCRIPT_REPORT_NOTE = "这里只检查术语和基础结构。"
MANUSCRIPT_SCOPED_REPORT_NOTE = "仅检查了 {checked}/{total} 段，其余段落未检查。"
MANUSCRIPT_HISTORY = "这是文件里的旧报告，重新检查可看当前结果。"
MANUSCRIPT_LOCATED = "已定位两侧原文。"
MANUSCRIPT_PARTIAL_LOCATION = "部分位置无法精确定位；请手动查看。"
MANUSCRIPT_REPLACED = "已替换选中的一处；报告已过期。"
MANUSCRIPT_UNDONE = "已撤销，请重新检查。"
MANUSCRIPT_REDONE = "已重做，请重新检查。"
MANUSCRIPT_CHOICES_CONFLICT = "无法保存：多条历史选择在当前原文中对应同一位置。请选择一条移除；其他选择和历史报告会保留，可撤销。"
MANUSCRIPT_CHOICE_ITEM = "冲突组 {group} · 选择 {number}：{decision}；原文 {context}（位置 {start}–{end}）"
MANUSCRIPT_CHOICE_NOT_TERM = "不是术语"
MANUSCRIPT_CHOICE_OFFICIAL = "官方术语 {zh} ↔ {en}（{category}）"
MANUSCRIPT_REMOVE_CHOICE = "移除选中的冲突选择"
MANUSCRIPT_CHOICE_REMOVED = "已移除选中的选择；可以撤销。"
MANUSCRIPT_RESOLVE_CONFLICTS_SAVE = "移除冲突的历史选择并保存"
MANUSCRIPT_CONFLICTS_RESOLVED_SAVED = "已移除冲突的历史选择并保存当前稿件；移除操作可以撤销。"
MANUSCRIPT_EXPORT_PROSE = "仅导出当前正文 (.txt)"
MANUSCRIPT_PROSE_FILTER = "纯文本 (*.txt);;所有文件 (*)"
MANUSCRIPT_EXPORT_PROSE_DONE = "已导出原文和译文。稿件保存状态不变。"
MANUSCRIPT_EXPORT_PROSE_OVER_MANUSCRIPT = "不能把纯文本正文覆盖保存到当前打开的稿件文件，请换一个文件名。"
MANUSCRIPT_EXPORT_PROSE_FAILED = "无法导出正文：{reason}"
MANUSCRIPT_EXPORT_STRUCTURED = "导出为原格式"
MANUSCRIPT_EXPORT_STRUCTURED_NONE = ("当前稿件不是从 .srt/.csv/.tsv/键值 .json 导入的，没有可写回的原格式；"
                                    "请用「仅导出当前正文」或保存稿件。")
MANUSCRIPT_EXPORT_STRUCTURED_DONE = ("已导出原格式（{kind}）：编号与时间码、表格其他列、JSON 键与非翻译字段"
                                    "均按导入时原样写回，未改变稿件保存状态。")
MANUSCRIPT_EXPORT_STRUCTURED_OVER_MANUSCRIPT = "不能把原格式导出到当前打开的稿件文件，请换一个文件名。"
MANUSCRIPT_EXPORT_STRUCTURED_FAILED = "无法导出原格式：{reason}"
MANUSCRIPT_EXPORT_PROOFSHEET = "导出校对表…"
MANUSCRIPT_PROOFSHEET_FILTER = "CSV (*.csv);;TSV (*.tsv)"
MANUSCRIPT_PROOFSHEET_NONE = ("当前稿件不是从 .srt/.csv/.tsv/键值 .json 导入的，没有可导出的双语校对表；"
                              "请先导入结构化文件。")
MANUSCRIPT_PROOFSHEET_DONE = ("已导出双语校对表（{kind}）：包含原文、译文与逐段校对备注，"
                              "未改变稿件保存状态。")
MANUSCRIPT_PROOFSHEET_OVER_MANUSCRIPT = "不能把校对表导出到当前打开的稿件文件，请换一个文件名。"
MANUSCRIPT_PROOFSHEET_FAILED = "无法导出校对表：{reason}"
MANUSCRIPT_STRUCTURED_FILTERS = {
    "srt": "SRT 字幕 (*.srt);;所有文件 (*)",
    "csv": "CSV 表格 (*.csv);;所有文件 (*)",
    "tsv": "TSV 表格 (*.tsv);;所有文件 (*)",
    "json": "键值 JSON (*.json);;所有文件 (*)",
}
STRUCTURED_KIND_LABELS = {"srt": "SRT 字幕", "csv": "CSV 表格", "tsv": "TSV 表格", "json": "键值 JSON"}
STRUCTURED_COLUMNS = "切换表格待译列"
STRUCTURED_COLUMNS_SOURCE = "待译列（原文）"
STRUCTURED_COLUMNS_TARGET = "译文列"
STRUCTURED_COLUMNS_TARGET_NONE = "（没有：另外追加一列）"
STRUCTURED_COLUMNS_NOT_TABLE = "当前稿件不是从 .csv/.tsv 表格导入的，没有可切换的列。"
STRUCTURED_COLUMNS_UNCHANGED = "待译列与译文列没有变化，没有改动。"
STRUCTURED_COLUMNS_FAILED = "无法按所选列导入这张表：{reason}"
STRUCTURED_COLUMNS_CONFIRM_TITLE = "切换到另一列会替换当前正文"
STRUCTURED_COLUMNS_CONFIRM = ("当前正文已有未导出的改动（正文、术语选择或检查结果）。"
                               "按新的待译列重新导入会替换它们。继续吗？")
STRUCTURED_COLUMNS_CONFIRM_YES = "按新列重新导入"
STRUCTURED_COLUMNS_DONE = "已按新的待译列重新导入（{count} 段）；原格式导出会用新的译文列。"
MANUSCRIPT_SKELETON_RESTORED = "已恢复稿件的原格式导出骨架，可继续编辑并导出原格式。"
MANUSCRIPT_SKELETON_REJECTED = "稿件的原格式骨架与内容不符，已停用原格式导出；双语稿件照常打开，译文未丢失。"
# -- v7 entity profiles --------------------------------------------------------
ENTITY_PROFILES_TITLE = "人物档案"
ENTITY_PROFILES_HINT = ("角色名、译名、代词与称呼：翻译时让同一人物前后一致（最多 {count} 张，"
                       "四栏合计最多 {scalars} 字符）。")
ENTITY_PROFILES_EDIT = "人物档案（{count}）…"
ENTITY_PROFILES_ADD = "添加人物"
ENTITY_PROFILES_CLEAR = "清空"
ENTITY_PROFILES_REMOVE = "删除"
ENTITY_PROFILES_NAME = "名称"
ENTITY_PROFILES_RENDERING = "译名"
ENTITY_PROFILES_PRONOUN = "代词"
ENTITY_PROFILES_ADDRESS = "称呼"
ENTITY_PROFILES_BUDGET = "{count}/{limit_count} 张 · 已用 {used}/{limit} 字符"
ENTITY_PROFILES_PRONOUNS = (("", "未指定"), ("he", "he（他）"), ("she", "she（她）"),
                           ("it", "it（它）"), ("they", "they（TA）"))
ENTITY_PROFILES_EMPTY_NAME = "第 {index} 张人物档案缺少名称。"
ENTITY_PROFILES_FIELD_TOO_LONG = "第 {index} 张的{field}超过 {limit} 字符。"
ENTITY_PROFILES_UNSAFE_TEXT = "第 {index} 张含无法保存的字符（U+0000 或孤立代理项）。"
ENTITY_PROFILES_DUPLICATE_NAME = "第 {index} 张与前面的人物同名（按忽略 ASCII 大小写的名称判定）。"
ENTITY_PROFILES_OVER_BUDGET = "人物档案合计 {used} 字符，超过上限 {limit}；请精简后再保存。"
ENTITY_PROFILES_BACKEND_LEGACY = ("当前后端未启用人物档案背景（long-doc-ledger-v1）：档案仍随稿保存与恢复，"
                                 "但不会加入翻译提示。")
ENTITY_PROFILES_BACKEND_READY = "当前后端支持人物档案背景（long-doc-ledger-v1），开启「翻译和检查时沿用前面段落的译名和你的处理」翻译时会随稿件发送。"
ENTITY_PROFILES_SAVED = "已更新人物档案（{count} 张）；可撤销，保存稿件后写入文件。"
ENTITY_PROFILES_CLEARED = "已清空人物档案；可撤销。"
MANUSCRIPT_SAVE_COMPATIBLE_COPY = "另存兼容副本"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_TITLE = "另存兼容副本"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_QUESTION = (
    "兼容副本供旧版客户端打开，不含翻译进度、人工修改标记和人物档案，旧版再翻译可能重译或漏译；当前稿件的保存状态不变。选择要另存的格式："
)
MANUSCRIPT_SAVE_COMPATIBLE_COPY_V6 = "v6 兼容副本（保留原格式骨架与保护段）"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_V5 = "v5 及更早兼容副本（不含骨架与保护段）"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_FILTER = "WuwaTerm 稿件 (*.wuwaterm *.json);;所有文件 (*)"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_DONE = "已另存兼容副本（{format}）：{path}；当前稿件的保存状态不变。"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_FAILED = "无法另存兼容副本：{reason}"
MANUSCRIPT_SAVE_COMPATIBLE_COPY_V6_TOO_MANY_PROTECTED = (
    "受保护段落超过 512 段，v6 兼容副本存不下；请改选「v5 及更早兼容副本」（不含骨架与保护段），或直接保存为当前 v8 稿件。"
)
MANUSCRIPT_SAVE_COMPATIBLE_COPY_OVER_MANUSCRIPT = "不能把兼容副本写到当前打开的稿件文件，请换一个文件名。"
RECOVERY_DROPPED_CONFLICTS_NOTE = "（自动恢复时已移除 {count} 条位置冲突的历史选择以保全当前正文。）"
CREDENTIAL_NEEDS_SERVER_MESSAGE = "尚未配置服务器地址，请先在设置中填写服务器地址，再保存设备令牌。"
MANUSCRIPT_ALIGNMENTS_CLEARED = "正文已修改，旧的段落对应已清除；撤销修订可恢复。"
# Only the alignments an edit crossed, or whose source it deleted, leave the list.
MANUSCRIPT_ALIGNMENTS_PARTIAL = (
    "正文已修改：受这次编辑影响的 {invalidated} 条段落对应已取消，其余 {kept} 条已保留并随文本平移；"
    "撤销修订可恢复，或为受影响的部分重新选择范围。"
)
# A deleted translation keeps its source anchor (target: null) for re-translation.
MANUSCRIPT_ALIGNMENTS_TARGET_EMPTIED = "{count} 条段落对应的译文已删空，原文位置保留，可重新翻译这一段。"
MANUSCRIPT_AUTO_ALIGN = "使用自动对应"
MANUSCRIPT_AUTO_ALIGN_SET = "已选择自动对应；请重新检查。"
MANUSCRIPT_AUTO_ALIGN_KEPT = "列表已按自动对应显示，但翻译、重译和采用记忆仍按原来的对应处理（有段落还没译、原文改过还没重译，或两边段落对不上）。可以撤销。"
MANUSCRIPT_ENDPOINT_CHANGED = "已切换服务器。稿件已保留，请重新检查。"
MANUSCRIPT_EDIT_REJECTED = "无法准确映射这次编辑，已保留之前的正文。"
MANUSCRIPT_FINISH_INPUT = "请先完成或取消输入法中尚未确认的文字。"
MANUSCRIPT_UNSUPPORTED_TEXT = "稿件包含当前编辑器无法安全显示的字符。"
MANUSCRIPT_UNSAVED_TITLE = "稿件尚未保存"
MANUSCRIPT_UNSAVED_QUESTION = "当前稿件有未保存的更改。保存后再继续吗？"
MANUSCRIPT_SAVE_FAILED = "保存失败，稿件仍未保存：{reason}"
MANUSCRIPT_SAVE_DONE = "稿件已保存。"
MANUSCRIPT_SAVE_CHECKS_LEFT_OUT = "文件最多存 512 段的检查结果，多出的段重新打开后要再检查。"
MANUSCRIPT_OPEN_FAILED = "无法打开稿件，当前正文未更改：{reason}"
MANUSCRIPT_OPENED = "稿件已打开。"
MANUSCRIPT_SAVED_DETAILS = "{choices} 条历史选择待确认，另有 {history} 份历史报告。"
MANUSCRIPT_VERDICT_VERIFIED = "术语通过"
MANUSCRIPT_VERDICT_CONFLICT = "与所选词对冲突"
MANUSCRIPT_VERDICT_NEEDS_REVIEW = "待确认"
MANUSCRIPT_VERDICT_NOT_EVALUATED = "未评估"

# -- Direction selector ------------------------------------------------

DIRECTION_AUTO = "自动"
DIRECTION_TO_EN = "中译英"
DIRECTION_TO_ZH = "英译中"

# -- Translate tab -----------------------------------------------------

INPUT_LABEL = "原文"
INPUT_PLACEHOLDER = "输入要翻译的文本…"
DIRECTION_LABEL = "方向"
TRANSLATE_BUTTON = "翻译"
CANCEL_BUTTON = "取消"
CLOSE_BUTTON = "关闭"
RESULT_LABEL = "译文"
TRANSLATION_PREVIEW = "草稿 · 校验后写入"
RESULT_PLACEHOLDER = "翻译结果会显示在这里。"

KIND_LABEL_EXACT = "官方确认 · 词典精确匹配"
KIND_LABEL_FUZZY = "词典模糊匹配"
KIND_LABEL_LLM = "模型翻译"
KIND_LABEL_NOOP = "无需翻译"

DICTIONARY_MISS_NOTE = "未匹配到官方术语，该结果不具权威性。"
MODEL_MISS_BADGE = "未收录 · 模型译法"
DICTIONARY_MISS_BADGE = "未匹配官方术语"
REQUEST_ID_LABEL = "请求 ID：{request_id}"
REQUEST_ID_ROW_LABEL = "请求 ID"
REQUEST_ID_PLACEHOLDER = "—"
REQUEST_ID_COPY_BUTTON = "复制排查编号"

# -- Cancellation ----------------------------------------------------------
# client/README.md pins the semantics in English: cancelling ends this
# client's wait. Once the service holds the whole request it finishes it,
# records it as an ordinary completed request, and bills whatever the model
# call cost. A dictionary hit never reaches the model and costs nothing
# either way. So the wording below stops at "stopped waiting", and the note
# says the rest out loud instead of leaving the owner to assume a refund.

STATUS_CANCELLING = "正在取消…"
STATUS_CANCELLED = "已取消等待。"
STATUS_CANCELLED_NOTE = (
    "取消的是本机的等待：服务端可能仍在处理这次请求，已经产生的开销不会退回。"
)

# -- Term lookup tab -----------------------------------------------------

TERMS_QUERY_LABEL = "查询词"
TERMS_QUERY_PLACEHOLDER = "输入中文 / 英文 / 拼音，回车或点「搜索」"
TERMS_LOCALIZED_QUERY_PLACEHOLDER = "输入要精确匹配的术语（按所选语种）"
TERMS_LOCALIZED_CANDIDATES_QUERY_PLACEHOLDER = "输入所选语种的官方术语或部分关键词"
TERMS_MODE_LABEL = "查词方式"
TERMS_MODE_SMART = "中英查词"
TERMS_MODE_ZH = "四语对照（中文）"
TERMS_MODE_EN = "四语对照（英文）"
TERMS_MODE_JA = "四语对照（日文）"
TERMS_MODE_KO = "四语对照（韩文）"
TERMS_SEARCH_BUTTON = "搜索"
TERMS_COLUMN_ZH = "中文"
TERMS_COLUMN_EN = "英文"
TERMS_COLUMN_JA = "日文"
TERMS_COLUMN_KO = "韩文"
TERMS_COLUMN_CATEGORY = "分类"
TERMS_COLUMN_SCORE = "匹配度"
TERMS_COLUMN_REASON = "匹配方式"
TERMS_COLUMN_MATCH_KIND = "匹配方式"
TERMS_MATCH_KIND_EXACT = "精确"
TERMS_MATCH_KIND_PREFIX = "前缀"
TERMS_MATCH_KIND_CONTAINS = "包含"
TERMS_MATCH_KIND_OTHER = "其他"
TERMS_MISSING_SURFACE = "—"
TERMS_EMPTY = "没有找到匹配的术语。"
TERMS_LOCALIZED_EMPTY = "这个语种下没有完全匹配的术语。"
TERMS_SEARCHING = "正在搜索术语…"
TERMS_LOCALIZED_SEARCHING = "正在按所选语种精确查词…"

# The fourth trigger gate: a query long enough or broken enough to be a
# sentence is not sent to the term endpoint at all, and the panel says where
# such text belongs instead of returning an empty table.
TERMS_SENTENCE_HINT_TITLE = "这更像是一句话，而不是一个术语"
TERMS_SENTENCE_HINT_SUBTITLE = "查词只处理短术语。整句请改用文本翻译区。"
TERMS_TRANSLATE_BRIDGE_BUTTON = "前往文本翻译「{query}」"

# Four-language exact lookup: mode wording, the capability gate, and the
# per-language copy affordances. The selector states the language explicitly
# because a kanji query is valid Chinese AND Japanese - guessing from the
# script is exactly what Core's ADR 0027 forbids.
TERMS_LOCALIZED_IDLE_TITLE = "在所选语种中精确查词"
TERMS_LOCALIZED_IDLE_SUBTITLE = (
    "四语对照仅支持精确匹配。要模糊或拼音匹配，请选「中英查词」。"
)
TERMS_LOCALIZED_CANDIDATES_IDLE_SUBTITLE = (
    "四语对照优先显示精确匹配，也列出前缀和包含匹配。要模糊或拼音匹配，请选「中英查词」。"
)
TERMS_LOCALIZED_SUMMARY_EXACT = "已找到 {n} 条精确官方词条"
TERMS_LOCALIZED_SUMMARY_EXACT_WITH_CANDIDATES = (
    "已找到 {exact} 条精确官方词条，另附 {extra} 条相近候选"
)
TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY = (
    "未精确命中「{query}」，以下为 {n} 条相近官方词条"
)
TERMS_LOCALIZED_SUMMARY_EMPTY = "未精确命中「{query}」"
TERMS_COPY_CONCLUSION = "复制结论"
TERMS_ADD_PERSONAL_TERM = "加入我的术语…"
TERMS_MANUSCRIPT_CONTEXT_LABEL = "正在为稿件「{title}」（{direction}）查官方术语"
TERMS_MANUSCRIPT_RETURN_BUTTON = "返回稿件"
TERMS_ADOPT_PAIR_BUTTON = "选用此中英词对…"
TERMS_ADOPT_PAIR_TOOLTIP = "把选中的中英词对填入「我的术语」。"
TERMS_ADOPT_PAIR_CANDIDATE_NOTE = "这是相近候选，请确认后再采用。"
TERMS_PENDING_REVIEW_TITLE = "稍后查看（{n}）"
TERMS_PENDING_REVIEW_NOTE = "关闭应用后清空。"
TERMS_PENDING_REVIEW_ADD = "稍后查看"
TERMS_PENDING_REVIEW_ADDED = "已加入稍后查看"
TERMS_PENDING_REVIEW_RETRY = "重新查询"
TERMS_PENDING_REVIEW_COPY = "复制"
TERMS_PENDING_REVIEW_REMOVE = "移除"
TERMS_PENDING_REVIEW_ADDED_NOTICE = "已加入「稍后查看」。关闭应用后清空。"
TERMS_PENDING_REVIEW_REMOVED_NOTICE = "已从「稍后查看」移除。"
TERMS_LOCALIZED_UNAVAILABLE_TITLE = "四语官方术语不可用"
TERMS_LOCALIZED_UNAVAILABLE_DIRECT = (
    "本地词库还没有日文/韩文官方词面。请更新或导入新版词库后再查。"
)
TERMS_LOCALIZED_UNAVAILABLE_REMOTE = (
    "当前服务器没有启用四语官方词库。中英查词不受影响。"
)
TERMS_COPY_JA = "复制日文"
TERMS_COPY_KO = "复制韩文"
TERMS_COPY_HINT = "双击单元格可复制该语种。"

# The match-reason vocabulary, shown as a shape plus a word so the reason is
# readable in a grayscale screenshot and by a color-blind reader. The service
# currently emits exact / fuzzy / low-score; the pinyin words cover the
# remaining documented reasons without a second release.
REASON_LABEL_EXACT = "精确"
REASON_LABEL_PINYIN_FULL = "拼音全拼"
REASON_LABEL_PINYIN_INITIALS = "拼音缩写"
REASON_LABEL_PINYIN_PREFIX = "拼音前缀"
REASON_LABEL_PINYIN_CONTAINS = "拼音包含"
REASON_LABEL_FUZZY = "模糊"
REASON_LABEL_LOW_SCORE = "低相关"

# -- Status tab -----------------------------------------------------

STATUS_TAB_TITLE = "服务诊断"
STATUS_SERVICE_VERSION_LABEL = "服务版本"
STATUS_DATA_PROFILE_LABEL = "数据档位"
STATUS_DATA_COMMIT_LABEL = "数据提交号"
STATUS_TERM_COUNT_LABEL = "术语条数"
STATUS_MODEL_CONFIGURED_LABEL = "已配置翻译模型"
STATUS_REFRESH_BUTTON = "刷新"
STATUS_KEYRING_BACKEND_LABEL = "凭据存储后端"

# 接口版本对不上时的那一句。两个版本号都必须出现在文字里:只说「不兼容」的提示,
# 读的人既不知道对面是哪一版,也不知道自己这一版要的是哪一版,拿着它什么也做不了。
# 取值由 api.SUPPORTED_API_VERSIONS 与服务端 /v1/meta 的 api_version 填入 ——
# 与本模块其余「服务端取值 → 文案」的做法一致:文案在这里,取哪个值在消费它的视图里。
# 措辞停在「可能对不上」:这是一条警告,不是拒绝,客户端并不会因此停止工作,所以这里
# 不能写成一句「无法使用」。
STATUS_API_VERSION_UNSUPPORTED = (
    "服务端报告的接口版本是 {reported}，这个客户端支持的是 {supported}。"
    "下面的服务信息仍然照常显示，但两边不是同一个接口版本时，某些字段或功能可能对不上。"
    "请把客户端或服务端升级到相互匹配的版本。"
)

# 把若干取值排成一行时用的顿号。它只有一个字,但它是**显示出来的**一个字,而且是
# 中文标点 —— 换成英文逗号或斜杠,那一句读起来就不是中文了。放在这里的直接理由是
# ui/ 里不允许出现含中日韩字符的字面量(见本模块开头的第三条),间接理由与其余文案
# 相同:显示给人看的每一个字都应当在这一个文件里能被找到。
LIST_SEPARATOR = "、"

# -- Empty states ----------------------------------------------------------

EMPTY_TERMS_TITLE = "输入任意术语即可开始查询"
EMPTY_TERMS_SUBTITLE = "词典命中不会调用模型，也不会产生费用。"
EMPTY_TERMS_NO_MATCH_TITLE = "没有找到匹配的术语"
EMPTY_TERMS_NO_MATCH_SUBTITLE = "可以换一种写法，或者直接交给模型翻译。"
EMPTY_TERMS_FAILED_TITLE = "这次查询没有成功"
EMPTY_TERMS_FAILED_SUBTITLE = "上面写明了原因。修好之后再点一次「搜索」。"
EMPTY_STATUS_TITLE = "尚未获取服务信息"
EMPTY_STATUS_SUBTITLE = "点击「刷新」，向当前服务器地址询问版本与数据信息。"

# The three-step checklist for a client that has nothing configured. The
# state is read from the configuration and the credential store only - it
# costs no request to draw.
SETUP_STEPS_TITLE = "还差几步就能开始使用"
SETUP_STEP_BASE_URL = "① 填写服务器地址"
SETUP_STEP_TOKEN = "② 录入设备令牌"
STEP_DONE_MARK = "已完成"
SETUP_CARD_TITLE = "尚未连接 WuwaTerm Core 服务器"
SETUP_CARD_SUBTITLE = "填写服务器地址与 Core 设备令牌后即可使用查词、翻译与检查；本地稿件编辑无需连接。"
SETUP_CARD_CONNECT_BUTTON = "连接服务器 / 输入令牌"
SETUP_CARD_DISMISS_BUTTON = "暂不连接（离线编辑）"

# -- Endpoint change -------------------------------------------------------
# Changing the address clears all three areas. Without a word about it the
# owner reads the empty screen as data loss rather than as a deliberate
# discard of another server's answers.

ENDPOINT_CHANGED_BANNER = "服务器地址已更改，上一台服务器的结果已清除。"
ENDPOINT_CHANGED_TITLE = "已切换到新的服务器地址"
ENDPOINT_CHANGED_SUBTITLE = "重新发起请求即可获取新服务器的结果。"

# -- Banner actions and inline error surfaces ------------------------------

ACTION_RETRY = "重试"
ACTION_OPEN_SETTINGS = "打开设置"
ACTION_ENTER_TOKEN = "输入新令牌"
ACTION_DISMISS = "关闭"

# -- Standard dialog buttons -----------------------------------------------
# Qt supplies its own text for QDialogButtonBox and QMessageBox buttons, and
# that text is English unless a translator is installed. Nothing in this
# application sets it, so nothing in the static gate can see it either: the
# scan proves that every literal WE display comes from here, not that Qt's
# own defaults were replaced. These constants are what replaces them, and the
# screenshots are what proves it happened.

DIALOG_OK_BUTTON = "确定"
DIALOG_CANCEL_BUTTON = "取消"
DIALOG_YES_BUTTON = "确认"
DIALOG_NO_BUTTON = "取消"

# -- Unconfigured, said once per place -------------------------------------
# Three surfaces speak in the unconfigured state and each says a different
# thing: the chip says WHICH state, the global banner says what it COSTS, and
# the checklist says what to DO. An area's own empty card is a fourth voice,
# so it describes the area rather than repeating the checklist's heading -
# which is what it used to do, word for word, one card below it.

EMPTY_TERMS_UNCONFIGURED_TITLE = "查询结果会显示在这里"
EMPTY_STATUS_UNCONFIGURED_TITLE = "服务信息会显示在这里"
EMPTY_UNCONFIGURED_SUBTITLE = "请先在设置中填写服务器地址，再使用在线功能。"

# -- 凭据存储后端 -----------------------------------------------------------
# 这一行显示的原本是 keyring 库的**类名**,既不是这个程序写的字,也不在 Qt 自带
# 文案的范围里。看到它的人想知道的是「我的令牌存在哪儿」,不是哪个类实现了它,
# 所以显示中文,原始类名进 tooltip —— 排查 keyring 选错后端时一次悬停就能拿到。
# 类名到这些文案的映射在 ui/components.py,与本模块其余「服务端取值 → 文案」
# 的做法一致。

CREDENTIAL_BACKEND_WINDOWS = "Windows 凭据管理器"
CREDENTIAL_BACKEND_UNAVAILABLE = "不可用"
CREDENTIAL_BACKEND_TOOLTIP = "凭据存储实现：{backend}"

# -- 词条分类 ---------------------------------------------------------------
# 分类是服务端**数据**里的值,不是这个程序写的字 —— 所以它既不经过任何一次
# setText 的字面量检查,也不在 Qt 自带文案的范围里。改版做完、套件全绿、Qt
# 自带文案也修好之后,这一列仍然是 core_term / echo / weapon 这样的英文,
# 是逐屏看截图才发现的。
#
# 九个取值来自服务端的 CATEGORY_ORDER(src/wuwaterm/constants.py)与建库时的
# CategorySpec(src/wuwaterm/builder.py)。这里只放文案;哪个取值对应哪一条,
# 在 ui/terms_view.py 的 _CATEGORY_LABELS —— 与 _KIND_LABELS、_REASON_LABELS
# 同一处、同一形状。本模块不持有映射表,理由见模块开头。
#
# 未知分类回落到服务端给的原值(同上文件),服务端将来加一个分类,界面退化成
# 显示英文原值 —— 那是可读的,而空白或占位符不是。

CATEGORY_LABEL_CORE_TERM = "核心术语"
CATEGORY_LABEL_RESONATOR = "共鸣者"
CATEGORY_LABEL_WEAPON = "武器"
CATEGORY_LABEL_ECHO = "声骸"
CATEGORY_LABEL_SKILL = "技能"
CATEGORY_LABEL_SONATA_EFFECT = "合鸣效果"
CATEGORY_LABEL_LOCATION = "地区"
CATEGORY_LABEL_ITEM = "物品"
CATEGORY_LABEL_SPEAKER = "角色"

GLOBAL_BANNER_NOT_CONFIGURED = "尚未配置服务器地址，因此不会发出任何请求。"

FIELD_ERROR_EMPTY_INPUT = "请先输入内容。"
FIELD_ERROR_BASE_URL_REQUIRED = "请输入 Core 服务器地址。"
FIELD_ERROR_TOKEN_REQUIRED = "请输入设备令牌。"

TOOLTIP_NEEDS_ENDPOINT = "尚未配置服务器地址；请先在设置中填写。"

# -- Settings dialog -----------------------------------------------------

SETTINGS_TITLE = "设置"
SETTINGS_MENU_LABEL = "设置…"
SETTINGS_CONNECTION_SECTION_TITLE = "模型与连接"
SETTINGS_BASE_URL_LABEL = "服务器地址"
# A NEUTRAL example, deliberately. The field used to hint
# `http://127.0.0.1:8788`, which is the exact address `ClientConfig.load` used
# to substitute whenever the stored setting was missing - the substitution that
# turned "your settings are gone" into "the server is unreachable" on the
# owner's machine, and that the unconfigured state exists to have removed. A
# placeholder is not filled in and so cannot reproduce that defect, but it does
# put the deleted suggestion back in front of the person who is deciding what
# to type. The comment above ENDPOINT_NOT_CONFIGURED forbids exactly that for
# the line one dialog away; this field is held to the same rule.
#
# Loopback is still ACCEPTED (see ERROR_MSG_INSECURE_ENDPOINT, which names it
# while explaining the rule) - it is just not what the empty field suggests.
SETTINGS_BASE_URL_PLACEHOLDER = "https://example.com/wuwaterm-api"
SETTINGS_TIMEOUT_LABEL = "请求超时（秒）"
SETTINGS_CREDENTIAL_SECTION_TITLE = "设备凭据"
SETTINGS_ENTER_TOKEN_BUTTON = "输入令牌…"
SETTINGS_CHANGE_TOKEN_BUTTON = "更改令牌…"
SETTINGS_FORGET_TOKEN_BUTTON = "遗忘令牌"
SETTINGS_TOKEN_STATUS_STORED = "已保存设备凭据。"
SETTINGS_TOKEN_STATUS_MISSING = "尚未保存设备凭据。"
SETTINGS_APPEARANCE_SECTION_TITLE = "外观"
SETTINGS_THEME_LABEL = "主题"
THEME_OPTION_SYSTEM = "跟随系统"
THEME_OPTION_LIGHT = "亮色"
THEME_OPTION_DARK = "暗色"
CREDENTIAL_STORE_ERROR_MESSAGE = (
    "无法使用 Windows 凭据管理器，设备令牌没有保存。请在它可用之后重试。"
)
CREDENTIAL_STORE_FORGET_ERROR_MESSAGE = (
    "无法使用 Windows 凭据管理器，设备令牌可能仍然保存在本机。请在它可用之后重试。"
)
SETTINGS_NOT_SAVED_MESSAGE = (
    "这些设置在本次会话中已经生效，但没能写入磁盘，重启之后不会保留。"
)
SETTINGS_INVALID_BASE_URL_MESSAGE = (
    "该服务器地址不可用。纯 http:// 只允许指向本机，其他地址一律必须是 "
    "https://,以保证设备令牌绝不明文离开这台机器。例如 "
    "https://example.com/wuwaterm-api,或者 http://127.0.0.1:8788。"
)

CONFIRM_FORGET_TOKEN_TITLE = "遗忘设备凭据"
CONFIRM_FORGET_TOKEN_MESSAGE = "要从这台计算机上删除已保存的设备凭据吗？"

# -- Token entry (shared by first run and settings) -----------------------

TOKEN_DIALOG_TITLE = "输入设备令牌"
TOKEN_DIALOG_LABEL = "设备令牌"
TOKEN_DIALOG_MESSAGE = "输入新的设备令牌，替换当前保存的凭据。"
TOKEN_DIALOG_SAVE_BUTTON = "保存"
TOKEN_DIALOG_CANCEL_BUTTON = "取消"
TOKEN_SHOW_BUTTON = "显示"
TOKEN_HIDE_BUTTON = "隐藏"

# -- First-run / pairing wizard -----------------------------------------

FIRST_RUN_TITLE = "连接 WuwaTerm Core 服务器"
FIRST_RUN_HEADLINE = "连接 WuwaTerm Core 服务器"
FIRST_RUN_MESSAGE = (
    "输入 WuwaTerm Core 服务器地址与设备令牌，即可启用在线查词、翻译与检查"
    "（设备令牌由 Core 服务端签发，并非大模型 API Key；本地稿件编辑无需连接）。"
    "支持 https:// 地址与本机 http://127.0.0.1 / localhost。"
)
FIRST_RUN_STORAGE_NOTE = "设备令牌保存在 Windows 凭据管理器中，不会写进明文配置文件或日志。"
FIRST_RUN_TOKEN_PLACEHOLDER = "在此粘贴 Core 设备令牌"
FIRST_RUN_EXISTING_TOKEN_NOTE = "此服务器已保存设备凭据；留空将沿用已保存令牌，或输入新令牌覆盖。"
FIRST_RUN_TEST_BUTTON = "测试连接"
FIRST_RUN_TESTING_MESSAGE = "正在连接 WuwaTerm Core 服务器…"
FIRST_RUN_TEST_SUCCESS = "连接成功：服务端版本 {service_version} · 词典版本 {revision}（{term_count} 条术语）"
FIRST_RUN_TEST_VERSION_WARN = (
    "已连接服务端（版本 {service_version} · 词典版本 {revision}），"
    "但服务端接口版本 {reported} 与客户端支持的 {supported} 不一致。"
)
FIRST_RUN_CONTINUE_BUTTON = "保存并连接"
FIRST_RUN_QUIT_BUTTON = "取消"

# -- Error / status messages -----------------------------------------------
# Keys mirror the stable error codes in errors.py (server codes plus the
# client-only transport/cancellation states). Message text lives only here.
# Every one of them is worded differently from every other: two codes that
# read the same send the owner to the same action, and the point of keeping
# fifteen of them apart is that they do not.

ERROR_MSG_UNAUTHORIZED = "设备凭据不可用或被拒绝。请输入设备令牌。"
ERROR_MSG_FORBIDDEN = "这个设备凭据没有执行该操作的权限。"
ERROR_MSG_RATE_LIMITED = "请求过于频繁。请稍等片刻再试。"
ERROR_MSG_PAYLOAD_TOO_LARGE = "这段内容体积过大，无法发送。"
ERROR_MSG_INVALID_REQUEST = "这个请求不合法。"
ERROR_MSG_INPUT_TOO_LONG = "文本长度超过服务允许的上限。"
ERROR_MSG_LLM_UNAVAILABLE = "翻译模型当前不可用。"
ERROR_MSG_LLM_DETAIL_NOT_CONFIGURED = "尚未配置翻译模型，请检查接口地址、模型名称和 API 密钥。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_DETAIL_AUTH_FAILED = "模型接口鉴权失败（密钥错误或无权限），请检查 API 密钥是否正确及账户权限。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_DETAIL_INSUFFICIENT_BALANCE = "模型账户余额不足（402），请检查账单和账户余额。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_DETAIL_MODEL_NOT_FOUND = "模型名称不存在或接口不支持该模型（404），请检查模型名称和接口地址。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_DETAIL_INVALID_PARAMETERS = "模型接口拒绝了请求参数（400），请检查模型 API 地址、模型名称和模型厂商预设。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_DETAIL_TIMEOUT = "模型响应超时，请稍后重试，或换用响应更快的模型。连接自己部署的远程 Core 时，可调大服务器上的 WUWATERM_API_LLM_TIMEOUT_SECONDS。"
ERROR_MSG_LLM_DETAIL_TRUNCATED_OUTPUT = "模型输出被长度上限截断，请缩短内容后重试，或换用输出上限更高的模型。"
ERROR_MSG_LLM_DETAIL_UPSTREAM_ERROR = "模型服务端报错，请稍后重试或检查服务商状态。"
ERROR_MSG_LLM_DETAIL_INVALID_RESPONSE = "模型接口返回格式异常（如非 JSON 或缺少 choices），请检查接口地址是否完整（通常需含 /v1）及服务是否兼容 OpenAI 协议。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_DETAIL_CONNECTION_FAILED = "无法连接到模型接口，请检查接口地址、网络和代理设置。连接远程 Core 时请联系服务器管理员。"
ERROR_MSG_LLM_BUDGET_EXHAUSTED = "翻译模型的调用额度暂时已经用尽。"
ERROR_MSG_KNOWLEDGE_UNAVAILABLE = "知识库当前不可用（Knowledge base unavailable）。术语查词与翻译功能不受影响。"
ERROR_MSG_LOCALIZED_TERMS_UNAVAILABLE = (
    "四语官方术语暂不可用：当前词库没有日文/韩文官方词面。"
    "本机直连模式请更新本地词库，远程模式请确认服务端词库已升级。"
)
ERROR_MSG_INTERNAL = "服务报告了一个内部错误。"
ERROR_MSG_OFFLINE = "无法连接到服务器。请检查服务器地址与网络连接。"
ERROR_MSG_TIMEOUT = "请求超时。"
ERROR_MSG_CORE_DISCONNECTED = "与本地 Core 的连接中断，请重试。"
ERROR_MSG_CORE_START_FAILED = "本地 Core 没有启动成功。请在「设置 → 本地词库与 Core」重新连接。"
ERROR_MSG_UNSUPPORTED_CORE = "需要 Core 0.32.0 或更高版本。请升级 Core，并确认服务器提供完整的 API v1。"
ERROR_MSG_UNKNOWN = "发生了意料之外的错误。"
ERROR_MSG_INSECURE_ENDPOINT = (
    "该服务器地址会把设备令牌在没有传输保护的情况下送往另一台机器，因此"
    "没有发出任何请求。请改用 https:// 地址；http:// 只允许指向本机。"
)
ERROR_MSG_NOT_CONFIGURED = (
    "尚未配置服务器地址，因此没有发出任何请求。请在设置中填写服务器地址。"
)

# -- Workbench manuscript inspector ----------------------------------------
MANUSCRIPT_UNTITLED = "未命名稿件"
MANUSCRIPT_LOCAL_RECHECK = "已保留稿件，请使用本机词库重新检查。"
MANUSCRIPT_RESOURCES = "资料"
MANUSCRIPT_INSPECTOR_TITLE = "术语检查"
MANUSCRIPT_INSPECTOR_SHOW = "显示检查与资料"
MANUSCRIPT_INSPECTOR_HIDE = "收起检查与资料"
MANUSCRIPT_FINDING_PROMPT = "选择一条发现查看详情。"
MANUSCRIPT_CANDIDATES = "候选术语"
MANUSCRIPT_RULE = "检查规则：{rule}"
MANUSCRIPT_POSITION = "{side}位置：{start}–{end}"
MANUSCRIPT_MANUAL_EDIT = "无法精确定位译文，请在译文中手动查看和修改。"
MANUSCRIPT_FINDING_COUNT = "{current} / {total}"
MANUSCRIPT_DETAILS = "更多操作与诊断详情"

# -- Workbench navigation and details -------------------------------------
WORKBENCH_ENDPOINT_CONFIGURED = "服务器已配置"
WORKBENCH_ENDPOINT_UNCONFIGURED = "服务器未配置 · 连接"
WORKBENCH_ENDPOINT_NEEDS_TOKEN = "缺少设备令牌 · 连接"
WORKBENCH_DIAGNOSTICS = "服务诊断"
TERMS_DETAILS_TITLE = "术语详情"
TERMS_DETAILS_PROMPT = "选择一条术语查看详情。"
TERMS_COPY_ZH = "复制中文"
TERMS_COPY_EN = "复制英文"
TRANSLATE_COST_NOTE = "词典匹配不调用模型；需要模型时可能产生费用。"
STATUS_CONNECTED = "服务已响应"
TRANSLATE_DIAGNOSTICS = "诊断详情"
SETTINGS_TOKEN_STATUS_UNKNOWN = "无法读取凭据存储；凭据状态未知。"
MANUSCRIPT_SOURCE_PLACEHOLDER = "输入短句、粘贴长文，或拖入稿件"
MANUSCRIPT_TARGET_PLACEHOLDER = "在这里编辑译文"
MANUSCRIPT_REVIEW_LIMIT = "超过 2,000 字时按段检查。请在「段落」中处理无法配对的段落。"
MANUSCRIPT_RULE_TERM_PAIR = "术语配对"
TERMS_FILTER_ALL = "全部分类"
TERMS_FILTER_LABEL = "分类筛选"
TERMS_RESULTS_TITLE = "匹配结果"
SETTINGS_APPEARANCE_DESCRIPTION = "选择桌面客户端的外观。更改会立即预览，取消时恢复。"
SETTINGS_CONNECTION_DESCRIPTION = "查词只需本机词库。翻译和 AI 检查需选择模型并填写 API Key。"
SETTINGS_CREDENTIAL_DESCRIPTION = "设备令牌保存在系统凭据存储中；修改凭据会立即生效。"
SETTINGS_OPEN_PAIRING = "打开配对向导（一站式配置地址与令牌）…"
SETTINGS_OPEN_DIAGNOSTICS = "放弃未保存的设置并打开服务诊断"
SETTINGS_CATEGORY_LABEL = "设置分类"
MANUSCRIPT_NO_FINDINGS = "本次报告没有术语发现。"
TERMS_DETAILS_META = "{category} · 匹配度 {score} · {reason}"
TERMS_DETAILS_META_CATEGORY = "{category}"
TERMS_DETAILS_META_CATEGORY_MATCH = "{category} · {match_kind}"
TRANSLATE_COPY_RESULT = "复制译文"

# -- Manuscript semantic review (semantic-review-v1) ----------------------
# Model issues are suspicions, never verdicts: the wording says so, and the
# deterministic term track keeps its own name and group.
MANUSCRIPT_TRACK_TERMS = "术语检查 {count}"
MANUSCRIPT_TRACK_SEMANTIC = "AI 检查 {count}"
MANUSCRIPT_TRACK_SEGMENTS = "段落 {count}"
MANUSCRIPT_PANEL_TITLE = "检查与资料"
MANUSCRIPT_TERMS_NOTE = "比对官方术语，不调用模型。"
MANUSCRIPT_HINT_START = "填好原文和译文，点「检查译文」（Ctrl+Shift+R）。"
MANUSCRIPT_HINT_UNCONFIGURED = "可以先编辑和保存稿件。要检查译文，请在设置中连接服务器。"
MANUSCRIPT_SEMANTIC_NOTE = "模型给出，可能有误。"
MANUSCRIPT_SEMANTIC_EXPERIMENTAL = "实验性"
MANUSCRIPT_USE_PRECEDENTS = "翻译和检查时沿用前面段落的译名和你的处理"
MANUSCRIPT_SEMANTIC_EXPERIMENTAL_NOTE = "AI 检查由模型给出，可能有误。"
MANUSCRIPT_SEMANTIC_UNAVAILABLE = "此服务不支持 AI 检查，本次只检查术语。"
MANUSCRIPT_SEMANTIC_NOT_RUN = "尚未运行 AI 检查。"
MANUSCRIPT_SEMANTIC_PROMPT = "选择一条疑点查看详情。"
MANUSCRIPT_SEMANTIC_NONE = "检查过的段没有发现问题。"
MANUSCRIPT_SEMANTIC_PROGRESS = "AI 检查：已查 {done}/{total} 段，{pending} 条待处理"
MANUSCRIPT_SEGMENTS_PROGRESS = "已查 {done}/{total} 段"
MANUSCRIPT_SEMANTIC_RUNNING = "正在检查第 {index}/{count} 段，已查 {done}/{total} 段。"
MANUSCRIPT_SEMANTIC_STARTING = "正在准备 AI 检查，已查 {done}/{total} 段…"
MANUSCRIPT_SEMANTIC_PAUSED = "已暂停，已完成 {done}/{total} 段，可以继续。"
MANUSCRIPT_SEMANTIC_QUOTA = "服务暂时限额，已完成 {done}/{total} 段；稍后可以继续。"
MANUSCRIPT_SEMANTIC_FAILED_SEGMENTS = "{count} 段失败，点「继续检查」重试。"
MANUSCRIPT_SEMANTIC_DIRECTION_CHANGED = "已更改翻译方向，原 AI 检查结果已清除。"
MANUSCRIPT_REVIEW_CONTINUE = "继续检查"
MANUSCRIPT_REVIEW_PAUSE = "暂停"
MANUSCRIPT_CATEGORY = {
    "omission": "可能漏译",
    "unsupported_addition": "可能增译",
    "meaning_shift": "意思可能有偏差",
    "negation_change": "否定可能改变",
    "quantity_change": "数量可能改变",
    "reference_inconsistency": "指代可能不一致",
    "term_sense": "词义可能用错",
}
MANUSCRIPT_CONFIDENCE = {
    "high": "模型自评置信度：高",
    "medium": "模型自评置信度：中",
    "low": "模型自评置信度：低",
}
MANUSCRIPT_CONFIDENCE_NOTE = "置信度由模型自评，未经校准。"
MANUSCRIPT_ISSUE_STATE = {
    "pending": "待处理",
    "needs_reconfirm": "需重新确认",
    "stale": "需重新确认",
    "ignored_carried": "已忽略（沿用上次）",
    "accepted": "已采纳",
    "adjusted": "已调整",
    "ignored": "已忽略",
}
MANUSCRIPT_ISSUE_ITEM = "{state} · {category}\n{source} → {target}"
MANUSCRIPT_ISSUE_NO_SIDE = "（未定位）"
MANUSCRIPT_ISSUE_RATIONALE = "模型的理由：{rationale}"
MANUSCRIPT_ISSUE_SUGGESTION = "建议把“{old}”改为“{new}”"
MANUSCRIPT_ISSUE_ALTERNATIVE = "改用备选：“{new}”"
MANUSCRIPT_ISSUE_PRIMARY = "使用建议"
MANUSCRIPT_ISSUE_WITHHELD = "范围较长，请人工调整。"
MANUSCRIPT_ISSUE_NO_TARGET = "这条疑点只定位到原文，请在译文中手动修改。"
MANUSCRIPT_ISSUE_NO_SUGGESTION = "模型没有给出可直接采纳的修改。"
MANUSCRIPT_ISSUE_STALE = "这处译文改过，请重新确认或重查该段。"
MANUSCRIPT_ISSUE_RECONFIRM = "上次的决定（{decision}）不能自动沿用，需重新确认。"
MANUSCRIPT_ISSUE_PREVIOUSLY_APPLIED = "此处曾采纳建议，仍被报告。"
MANUSCRIPT_ISSUE_CARRIED = "沿用了上次的“忽略”：两侧位置和文字都没有变化。"
MANUSCRIPT_TERM_EFFECT = {
    "none": "",
    "alters_official_match": "此建议会改动一处官方译名匹配。如果这里是普通义（例如欢呼声 Encore），可以采纳。",
    "introduces_official_form": "此建议会引入一处官方译名形式；请确认这里确实指该概念。",
    "not_checked": "未检查此建议对官方译名匹配的影响。",
}
MANUSCRIPT_ACCEPT = "采纳"
MANUSCRIPT_ADJUST = "调整"
MANUSCRIPT_IGNORE = "忽略"
MANUSCRIPT_ADJUST_LABEL = "调整为"
MANUSCRIPT_ADJUST_APPLY = "应用调整"
MANUSCRIPT_ACCEPTED = "已采纳这条建议；可以撤销。"
MANUSCRIPT_ADJUSTED = "已按调整修改译文；可以撤销。"
MANUSCRIPT_IGNORED = "已忽略这条疑点；可以撤销。"
MANUSCRIPT_RECONFIRM_NEEDED = "当前译文与疑点记录的位置不一致，未执行替换；需重新确认。"
MANUSCRIPT_DECISIONS_FULL = "处理记录已满或稿件超过大小上限，这条决定没有记录；请先保存并整理稿件。"
MANUSCRIPT_ALL_HANDLED = "所有疑点都已处理。"
MANUSCRIPT_SEGMENTS_NOTE = "长稿按段检查，原文和译文每段各限 1,800 字。"
MANUSCRIPT_SEGMENT_ITEM = "第 {number} 段 · {status}（原文 {source} 字，译文 {target} 字）"
MANUSCRIPT_SEGMENT_STATUS = {
    "reviewed": "已检查",
    "saved": "已保存，待确认",
    "stale": "需重新检查",
    "pending": "未检查",
    "failed": "未完成",
    "not_reviewed": "模型输出无效，未检查",
    "needs_manual_split": "需要手动切分",
    "translating": "翻译中，等待配对",
    "untranslated": "尚未翻译",
    "unpaired_target": "译文多出一段",
}
MANUSCRIPT_SEGMENT_HARD_CUT = "，强制切分"
MANUSCRIPT_SEGMENT_HINT = {
    "needs_manual_split": "无法可靠地配对这一段：两侧段落或句子对不上。请在原文和译文的对应位置插入空行，再重新检查。",
    "translating": "这一段正在翻译，译文的段落还没写全。翻译结束后再判断两侧段落能否配对。",
    "untranslated": "这一段还没有译文，可以先翻译。",
    "unpaired_target": "译文多出一段，在原文里没有对应，可能是增译。这是确定性提示，没有调用模型。",
    "hard_cut": "此处为强制切分，边界附近可能误判。",
    "failed": "这一段的请求没有完成，继续检查时会重试。",
    "saved": "点「检查译文」。内容和词库版本没变时，沿用已保存的结果。",
    "stale": "词库、段落对应或术语选择有变，请重新检查。",
    "finished_recheck": "这一段已标记完成，结果需重新检查。",
    "not_reviewed": "模型这次的输出无法使用，这一段没有检查；继续检查时会重试。",
    "truncated": "这一段疑点较多，另有 {count} 条没有显示。",
    "dropped": "模型提出的 {count} 条疑点无法在正文中定位，已舍弃。",
}
MANUSCRIPT_TRANSLATE = "翻译"
MANUSCRIPT_TRANSLATE_SEGMENT = "翻译此段"
MANUSCRIPT_RETRANSLATE_SEGMENT = "重新翻译此段"
MANUSCRIPT_TRANSLATE_RESUME = "继续翻译"
TRANSLATE_RETRY_AFTER = "服务暂时限额，约 {seconds} 秒后自动继续。可以随时停止。"
MANUSCRIPT_TRANSLATING = "正在翻译第 {index}/{total} 段…"
MANUSCRIPT_TRANSLATE_RETRYING = "正在重试第 {index}/{total} 段…"
# Before any reuse decision the client may ask which dictionary the service is
# serving; on a slow link that wait is visible, and cancellable, like any other.
MANUSCRIPT_TRANSLATE_PROVENANCE = "正在确认词库版本，查找可复用的译文…"
MANUSCRIPT_TRANSLATE_PROVENANCE_CANCELLED = "已取消这次翻译：还没有发出模型请求。"
MANUSCRIPT_TRANSLATE_PAUSED = "翻译已暂停，已写入前 {done}/{total} 段，可以继续。"
MANUSCRIPT_TRANSLATE_QUOTA = "服务暂时限额，翻译已暂停，已写入前 {done}/{total} 段；稍后可以继续。"
MANUSCRIPT_TRANSLATE_FAILED = "第 {index}/{total} 段翻译失败：{reason} 已写入前 {done} 段，可以重试。"
# A single-segment run writes its pieces only when the whole segment is done.
MANUSCRIPT_TRANSLATE_SEGMENT_PAUSED = "翻译已暂停，这一段已译好 {done}/{total} 部分，可以继续。"
MANUSCRIPT_TRANSLATE_SEGMENT_QUOTA = "服务暂时限额，翻译已暂停，这一段已译好 {done}/{total} 部分，稍后可以继续。"
MANUSCRIPT_RETRANSLATE_FAILED = "重译失败：{reason} 原译文没有改动，可以重试。"
MANUSCRIPT_TRANSLATE_SEGMENT_EMPTY_FAILED = "此段翻译失败：{reason} 可以重试。"
MANUSCRIPT_TRANSLATE_SEGMENT_FAILED = "这一段第 {index}/{total} 部分翻译失败：{reason} 已译好的 {done} 部分已保留，可以重试。"
MANUSCRIPT_TRANSLATE_CONTINUE = "继续翻译"
MANUSCRIPT_TRANSLATE_RETRY = "重试"
MANUSCRIPT_TRANSLATED = "已填入译文，可撤销。"
MANUSCRIPT_RETRANSLATED = "已重新翻译此段，可撤销。"
RECOVERY_DRAFT_BANNER = "检测到上次未保存的草稿（{time}）。是否恢复？"
RECOVERY_DRAFT_BANNER_NO_TIME = "检测到上次未保存的草稿。是否恢复？"
RECOVERY_DRAFT_CORRUPT_BANNER = "本地恢复草稿已损坏或无法读取，无法恢复。"
RECOVERY_SAVE_FAILED = "自动保存失败：当前改动还没有备份，请尽快保存稿件。"
RECOVERY_RESTORE_BUTTON = "恢复草稿"
RECOVERY_DISCARD_BUTTON = "丢弃"
RECOVERY_NEXT_BUTTON = "下一份"
RECOVERY_OTHER_DRAFTS_NOTE = "（另有 {count} 份草稿。这一份开头是「{start}」）"
RECOVERY_OTHER_DRAFTS_COUNT_NOTE = "（另有 {count} 份草稿）"
RECOVERY_ANOTHER_DRAFT_NOTE = "（这是另一份，开头是「{start}」）"
RECOVERY_RESTORED_STATUS = "已恢复上次未保存的草稿。请检查后再保存或继续处理。"
MANUSCRIPT_TRANSLATE_ONLY_BLANK = "只翻译空白的译文或尚未翻译的段落，不会覆盖已有译文。"
# Fewer paragraphs of translation than of source: only the person knows which
# are missing. {unit} is a paragraph, or a line where they are lines of one.
MANUSCRIPT_MISSING_UNIT = {"paragraph": "段", "line": "行"}
MANUSCRIPT_CHECK_ORDER = "请核对这 {count} 组原文和译文。如有漏段或错位，请先调整。确认只保存对应关系，不写入翻译记忆。"
MANUSCRIPT_COMPARE_ORDER = "定位组号"
MANUSCRIPT_CONFIRM_ORDER = "确认按顺序对应"
MANUSCRIPT_MISSING_ASK = "原文第 {first}–{last} {unit}，译文只有 {count} {unit}。"
MANUSCRIPT_MISSING_LAST = "从第 {number} {unit}继续翻译"
MANUSCRIPT_MISSING_OTHER = "缺的不是最后{some}{unit}"
MANUSCRIPT_MISSING_SOME = ("一", "几")
MANUSCRIPT_MISSING_CHOOSE = "从第 {start} {unit}起，缺 {count} {unit}"
MANUSCRIPT_MISSING_START = "从哪{unit}起缺"
MANUSCRIPT_MISSING_COUNT = "缺几{unit}"
MANUSCRIPT_MISSING_WHOLE = "如果已经译完，请把译文也分成 {count} {unit}。"
MANUSCRIPT_TRANSLATE_WHOLE_PARAGRAPHS = (
    "请在原文里选中对应的完整段落再右键「翻译选区」。译文里另外补写过段落时，先删掉补写的文字，或右键「重新翻译整篇」。"
)
MANUSCRIPT_RETRANSLATE_PROTECTED_TITLE = "用新译文替换现有译文？"
MANUSCRIPT_RETRANSLATE_PROTECTED_QUESTION = "原文会重新翻译并替换现有译文，其中有你确认过或改过的 {count} 段。可以撤销。"
MANUSCRIPT_RETRANSLATE_HAND_QUESTION = "原文会重新翻译并替换现有译文，可以撤销。"
MANUSCRIPT_RETRANSLATE_PROTECTED_YES = "替换并翻译"
MANUSCRIPT_RETRANSLATE_PROTECTED_CANCELLED = "已取消重译，现有译文未改动。"
MANUSCRIPT_TRANSLATE_CHANGED = "稿件或授权已更改，翻译已停止。已写入的译文会保留。"
MANUSCRIPT_TRANSLATE_LEFT = "第 {line} 行起还没有译出，请再按一次“翻译”。"
MANUSCRIPT_TRANSLATE_MORE_NOTICES = "另有 {count} 处需核对。"
MANUSCRIPT_STATE_UNREADABLE = "翻译进度读不出，已按段落对应，请核对。"
MANUSCRIPT_SHORTCUTS = "快捷键：F8 / Shift+F8 下一条/上一条，Ctrl+Enter 采纳，Ctrl+Shift+E 调整，Ctrl+Shift+I 忽略，Ctrl+Shift+R 检查译文，Ctrl+Shift+T 翻译；按 F1 查看全部快捷键。"


# -- N2 file continuity --
MENU_EDIT = "编辑(&E)"
EDIT_PASTE_SOURCE = "粘贴为原文"
EDIT_PASTE_TARGET = "粘贴为译文"
EDIT_COPY_TARGET = "复制译文"
MANUSCRIPT_NEW_FROM_CLIPBOARD = "从剪贴板新建"
CLIPBOARD_EMPTY = "剪贴板里没有文本，没有改动。"
COPY_TARGET_DONE = "已复制译文。"
COPY_TARGET_EMPTY = "译文是空的，没有复制。"
IMPORT_ONE_FILE_ONLY = "一次只能拖入一个文件，没有改动。"
IMPORT_UNSUPPORTED_TYPE = ("只能拖入 .txt、.md 文本，.srt 字幕，.csv/.tsv 表格，或 .json 稿件/键值文件，没有改动。")
IMPORT_TOO_LARGE = "文件超过 1 MiB，没有导入。"
IMPORT_NOT_UTF8 = "文件不是 UTF-8 文本，没有导入。"
IMPORT_READ_FAILED = "无法读取文件，没有导入：{reason}"
IMPORT_UNCHANGED = "内容与当前相同，没有改动。"
IMPORT_REPLACED = {
    "source": "已替换原文。可以撤销。",
    "target": "已替换译文。可以撤销。",
}
IMPORT_STRUCTURED_DONE = ("已按 {kind} 原格式导入 {segments} 段：编辑器里只有可译文本，"
                          "导出时会按导入时的编号、时间码、表格列与 JSON 键原样写回。")
# One message per ``structured_*`` code the adapter raises, so a refused import
# and a refused export always say what to do next.
STRUCTURED_ERRORS = {
    "structured_empty_file": "文件里没有可翻译的文本，没有导入。",
    "structured_binary_content": "文件不是纯文本（含二进制控制字符），没有导入。",
    "structured_too_large": "文件超过 1 MiB，没有导入。",
    "structured_too_many_segments": "文件的可译段超过 512 段，没有导入。",
    "structured_too_deep": "JSON 嵌套超过 64 层，没有导入。",
    "structured_invalid_srt": "这不是有效的 SRT 字幕：块之间缺少空行，或时间码行格式不对，没有导入。",
    "structured_invalid_csv": "这不是有效的 CSV/TSV：引号未闭合或行列结构损坏，没有导入。",
    "structured_invalid_json": "这不是有效的键值 JSON 对象，没有导入。",
    "structured_no_segments": "文件里没有可翻译的文本，没有导入。",
    "structured_reserved_wuwaterm_json": ("这是 WuwaTerm 自己的稿件、词库、翻译记忆或检查报告文件，"
                                          "不能当作键值 JSON 导入。"),
    "structured_forbidden_key": "JSON 含保留键名（__proto__、constructor、prototype），没有导入。",
    "structured_unsupported_type": "只能导入 .srt、.csv、.tsv 与键值 .json 文件，没有改动。",
    "structured_alignments_unrepresentable": (
        "这张表格没能导入。只译了一部分的表格最多 64 行，每格限一段、2000 字以内；"
        "全部译完的表格，每格译文的段数要和原文一样。可以拆成小表格，或清空译文列后再导入。当前稿件没有改动。"
    ),
    "structured_export_alignment_mismatch": ("导出已取消，没有写入任何文件：当前译文与导入时的段落结构不再一一对应"
                                              "（段数或段落内容变了）。请按原段落逐段翻译、段与段之间留一个空行，"
                                              "或撤销这次改动后再导出。"),
    "structured_srt_blank_line": "导出已取消，没有写入任何文件：SRT 字幕译文块内部不能包含空行。",
}
RECENT_MENU = "最近打开(&R)"
RECENT_NONE = "无最近文件"
RECENT_MISSING_SUFFIX = "（文件不存在）"
RECENT_REMOVE_MISSING = "移除不存在的条目"
RECENT_CLEAR = "清除最近文件"
RECENT_FILE_MISSING = "文件已不存在，无法打开：{name}"


# -- Long manuscripts: resumable segment term review (manuscript v3 to v5) --
MANUSCRIPT_SAVED_REPORT = "已载入 {count} 条旧结果。点「检查译文」确认词库版本。"
MANUSCRIPT_REPORT_RECHECK = "其中 {count} 条所在的段落需重新检查。"
MANUSCRIPT_SEGMENTS_SAVED = "已保存 {count} 段结果。点「检查译文」确认可沿用的结果。"
MANUSCRIPT_SEGMENTS_RECHECK = "{count} 段需重新检查术语。"
MANUSCRIPT_SEGMENTS_FINISHED = "已标记完成 {count} 段。"
MANUSCRIPT_FINDING_CHOSEN = "已记录选择"
MANUSCRIPT_FINDING_RECONFIRM = "选择待重新确认"
MANUSCRIPT_FINDING_RECHECK = "需重新检查"
MANUSCRIPT_TERM_CHOICE_LABEL = "这一处的术语选择"
MANUSCRIPT_TERM_CHOICE_RECORD = "记录选择"
MANUSCRIPT_TERM_CHOICE_RECONFIRM = "重新确认"
MANUSCRIPT_TERM_CHOICE_REMOVE = "移除选择"
MANUSCRIPT_TERM_CHOICE_WAIT = "请先点「检查译文」确认已存结果，再记录选择。"
MANUSCRIPT_TERM_CHOICE_NONE = "还没有选择。记录后，重查该段生效。"
MANUSCRIPT_TERM_CHOICE_CHOSEN = "已记录：{choice}。"
MANUSCRIPT_TERM_CHOICE_UNCONFIRMED = "结果已变，请重新确认或移除选择：{choice}。"
MANUSCRIPT_TERM_CHOICE_RECORDED = "已记下，重查该段后生效。可撤销。"
MANUSCRIPT_TERM_CHOICE_REMOVED = "已移除这一处的术语选择；可以撤销。"
MANUSCRIPT_TERM_CHOICE_FAILED = "当前结果里已没有这一处或这个候选，选择没有记录。"
MANUSCRIPT_CHOICE_OFFICIAL_SHORT = "官方术语 {candidate}"
MANUSCRIPT_SEGMENT_FINISHED_MARK = "，已标记完成"
MANUSCRIPT_SEGMENT_TRUNCATED_MARK = "，发现多于显示的 {count} 条"
# Mention both the 128-finding count cap and the 64 KiB response cap, with split guidance.
MANUSCRIPT_SEGMENT_TERMS_TRUNCATED = (
    "第 {number} 段的术语发现已达单段上限（128 条或 64 KiB），只显示前 {count} 条。"
    "可记录选择，或拆分该段后再检查。"
)
MANUSCRIPT_DOCUMENT_TERMS_TRUNCATED = (
    "本次报告已达单次上限（128 条或 64 KiB），只显示前 {count} 条。"
    "请插入空行分段后再检查。"
)
MANUSCRIPT_CANDIDATES_TRUNCATED = "候选词对已截断：可能仍有未显示的官方候选。"
MANUSCRIPT_SEGMENT_CHOICES_MARK = "，选择 {count} 条"
MANUSCRIPT_SEGMENT_RECONFIRM_MARK = "（{count} 条待重新确认）"
# A pending segment's choices wait for its check, which realigns them: nothing to reconfirm yet.
# The Web's wording (semantic-messages ``choiceWaiting``).
MANUSCRIPT_SEGMENT_WAITING_MARK = "（重查该段后生效）"
MANUSCRIPT_SEGMENT_FINISH = "标记完成"
MANUSCRIPT_SEGMENT_UNFINISH = "取消完成"
MANUSCRIPT_SEGMENT_FINISHED = "已把这一段标记为完成；可以撤销。"
MANUSCRIPT_SEGMENT_UNFINISHED = "已取消这一段的完成标记；可以撤销。"
MANUSCRIPT_NEXT_PENDING = "下一处待处理"
MANUSCRIPT_NO_PENDING_SEGMENT = "没有待处理的段落。"
MANUSCRIPT_SEGMENT_CHOICES = "这一段的术语选择"
MANUSCRIPT_SEGMENT_CHOICE_ITEM = "{text} · {choice}"
MANUSCRIPT_SEGMENT_CHOICE_UNCONFIRMED = "{text} · {choice}（待重新确认）"
MANUSCRIPT_SEGMENT_CHOICE_WAITING = "{text} · {choice}" + MANUSCRIPT_SEGMENT_WAITING_MARK
MANUSCRIPT_SEGMENT_CHOICE_HISTORY = "{text} · {choice}（历史选择，可恢复）"
MANUSCRIPT_SEGMENT_CHOICE_RESTORE = "恢复选择"
MANUSCRIPT_SEGMENT_CHOICE_RESTORED = "已把历史选择恢复到这一段，待重新确认；可以撤销。"
MANUSCRIPT_TERM_RECHECK_COUNT = "{count} 段的术语结果需要重新检查。"
MANUSCRIPT_AUTO_ALIGN_RECHECK = "已恢复自动对应，{count} 段需重新检查术语。"
MANUSCRIPT_TERM_NOT_STORABLE = "缺少词典或匹配器版本，无法保存逐段结果。检查已停止。"
MANUSCRIPT_HISTORY_FULL = "无法保存：选择历史有 {count} 条，超过上限 {limit} 条。请选中不再需要的历史选择移除，直到不超过上限再保存；移除可以撤销。"
MANUSCRIPT_HISTORY_ITEM = "历史选择 {number}：{text} · {choice}"
MANUSCRIPT_REMOVE_HISTORY_CHOICE = "移除选中的历史选择"
MANUSCRIPT_HISTORY_CHOICE_REMOVED = "已移除选中的历史选择；可以撤销。"

# -- Manuscript v4: not_evaluated reasons, mismatch prompt & term groups ---
MANUSCRIPT_VERDICT_NOT_EVALUATED_REASON = "未评估（{reason}）"
MANUSCRIPT_NOT_EVALUATED_REASON = {
    "not_a_term": "已标记为非术语",
    "ordinary_word": "普通词义",
    "no_target_region": "无对应译文区域",
    "found_outside_region": "译名在对应区域外",
    "ambiguous_repeat": "同段重复出现",
    "ambiguous_mention": "可能是角色名的单字，待你确认",
}
MANUSCRIPT_NOT_EVALUATED_DETAIL = {
    "not_a_term": "未评估原因：此处已按“不是术语”记录，不按专有术语检查。",
    "ordinary_word": "未评估原因：上下文判定为普通词义，不按专有术语检查。",
    "no_target_region": "未评估原因：未找到与该处对应的译文句段，无法检查。",
    "found_outside_region": "未评估原因：官方译名出现在配对句段之外，两侧可能存在拆并句偏差。",
    "ambiguous_repeat": "未评估原因：同一区域内多次出现，无法唯一对应到具体译文位置。",
    "ambiguous_mention": "未评估原因：这个单字可能是角色名，也可能只是普通字，服务没有判断。",
}
MANUSCRIPT_NOT_EVALUATED_UNKNOWN = "未评估原因：{reason}"

# -- Layered review (manuscript v5, structure-check-v1) --------------------
# Layer 1 is deterministic and never saved; layer 2 is the experimental model
# review; layer 3 is a reserved place that sends and stores nothing.
MANUSCRIPT_LAYERS_TITLE = "检查项目"
MANUSCRIPT_L1_TITLE = "结构检查"
MANUSCRIPT_L1_NOTE = "检查空译文、数字、占位符、标签和换行。"
MANUSCRIPT_L1_NOTE_DETAIL = MANUSCRIPT_L1_NOTE + "在本机分批检查当前稿件中符合条件的各段，可离线使用。修改段落后需重新检查，结果不写入稿件。"
MANUSCRIPT_L1_RUN = "运行结构检查（{count} 段）"
MANUSCRIPT_L1_RERUN = "重新检查（{count} 段）"
MANUSCRIPT_L1_RUNNING = "正在检查结构…"
MANUSCRIPT_L1_NOT_RUN = "尚未检查。"
MANUSCRIPT_L1_CLEAN = "已检查 {checked} 段，没有发现结构问题。"
MANUSCRIPT_L1_SUMMARY = "已检查 {checked} 段：{segments} 段有结构问题，共 {count} 条。"
MANUSCRIPT_L1_OMITTED = "另有 {count} 条超过每段 16 条的上限，没有列出。"
MANUSCRIPT_L1_UNCHECKED = "{count} 段尚未检查，或检查后改动过。"
MANUSCRIPT_L1_SKIPPED = "{count} 段超过单段 2,000 字，无法检查。"
MANUSCRIPT_L1_FAILED = "结构检查没有完成：{reason}"
MANUSCRIPT_L1_NONE = "没有可检查的段落。"
MANUSCRIPT_L1_UNAVAILABLE = "本机缺少结构检查组件，请重新安装工作台。术语检查仍可使用。"
MANUSCRIPT_L1_LAYOUT = "第 {number} 段 · 段落 {sp} → {tp} · 非空行 {sl} → {tl}"
MANUSCRIPT_L1_ITEM = "第 {number} 段 · {rule}\n{side}：{text}"
MANUSCRIPT_L1_ITEM_SEGMENT = "第 {number} 段 · {rule}"
MANUSCRIPT_L1_SOURCE = "原文"
MANUSCRIPT_L1_TARGET = "译文"
MANUSCRIPT_L1_RULES = {
    "empty_target": "译文为空",
    "paragraph_count_mismatch": "段落数不一致",
    "line_count_mismatch": "行数不一致",
    "placeholder_missing": "译文缺少占位符或标签",
    "placeholder_unexpected": "译文多出占位符或标签",
    "tag_unbalanced": "标签没有正确闭合",
    "number_missing": "译文缺少数字",
    "number_unexpected": "译文多出数字",
}
MANUSCRIPT_L1_LIST = "结构问题"
MANUSCRIPT_CONSISTENCY_TITLE = "跨段一致性（{n} 项）"
MANUSCRIPT_CONSISTENCY_NOTE = "在本机检查。统一译名后可一次撤销。"
MANUSCRIPT_CONSISTENCY_TRUNCATED_NOTE = "稿件超出本地扫描上限，当前仅展示部分结果，自动统一已暂停。"
MANUSCRIPT_CONSISTENCY_OVERVIEW_NONE = "跨段一致性：0 项"
MANUSCRIPT_CONSISTENCY_OVERVIEW_COUNT = "跨段一致性：{n} 项冲突"
MANUSCRIPT_CONSISTENCY_BADGE_INCONSISTENCY = "跨段异译"
MANUSCRIPT_CONSISTENCY_BADGE_GLOSSARY = "未采用我的术语"
MANUSCRIPT_CONSISTENCY_SUMMARY_INCONSISTENCY = "「{source}」出现 {n} 种译法：{variants}"
MANUSCRIPT_CONSISTENCY_VARIANT_SUMMARY = "「{target}」（第 {segments} 段，{count} 次）"
MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY = "「{source}」在「我的术语」中为「{target}」，第 {segments} 段译文未采用。"
MANUSCRIPT_CONSISTENCY_SUMMARY_GLOSSARY_AVOID = "「{source}」在「我的术语」中标记为避用「{target}」，第 {segments} 段译文仍出现该词。"
MANUSCRIPT_CONSISTENCY_SEGMENT_JOINER = "、"
MANUSCRIPT_CONSISTENCY_SEGMENTS_TRUNCATED = "{shown} 等共 {total}"
MANUSCRIPT_CONSISTENCY_SEGMENTS_ELLIPSIS = "{shown}…"
MANUSCRIPT_CONSISTENCY_VARIANT_JOINER = "；"
MANUSCRIPT_CONSISTENCY_JUMP_SEGMENT = "第 {n} 段"
MANUSCRIPT_CONSISTENCY_JUMP_MORE = "另有 {n} 段"
MANUSCRIPT_CONSISTENCY_UNIFY_TO = "统一为「{target}」"
MANUSCRIPT_CONSISTENCY_APPLY_GLOSSARY = "统一应用「{target}」"
MANUSCRIPT_CONSISTENCY_APPLIED = "已将「{source}」统一为「{target}」：更新 {applied} 段（按「撤销」可单步恢复）。"
MANUSCRIPT_CONSISTENCY_PREVIEW_APPLIED_PARTS = "已将「{source}」统一为「{target}」：{parts}（按「撤销」可单步恢复）。"
MANUSCRIPT_CONSISTENCY_PREVIEW_PART_APPLIED = "更新 {n} 段"
MANUSCRIPT_CONSISTENCY_PREVIEW_PART_UNCHECKED = "未勾选 {n} 段"
MANUSCRIPT_CONSISTENCY_PREVIEW_PART_SKIPPED = "跳过 {n} 段"
MANUSCRIPT_CONSISTENCY_NONE_APPLIED = "「{source}」未能自动替换：跳过 {skipped} 段无法安全唯一定位的段落，请点击段号手动检查。"
MANUSCRIPT_CONSISTENCY_BLOCKED_OFFICIAL = "「{source}」与官方词库冲突（官方词优先），已阻止自动替换，不会覆盖官方译名。"
MANUSCRIPT_CONSISTENCY_STALE = "稿件刚刚发生改动，旧的一致性建议已失效，请等待刷新后再操作。"
MANUSCRIPT_CONSISTENCY_TRUNCATED = "当前稿件超出本地扫描上限，已暂停自动替换，请手动检查。"
MANUSCRIPT_CONSISTENCY_COLLISION_CHECKING = "正在检查「{source}」的官方词库冲突，请稍候完成后再应用。"
MANUSCRIPT_CONSISTENCY_APPLY_CHECKING = "正在检查官方词冲突…"
MANUSCRIPT_CONSISTENCY_COLLISION_FAILED = "「{source}」的官方词库冲突检查失败，已暂停自动应用以防误改。"
MANUSCRIPT_CONSISTENCY_COLLISION_UNREADY = "本地官方词库尚未就绪，暂无法核验「{source}」是否与官方术语冲突，已暂停自动应用。"
MANUSCRIPT_CONSISTENCY_RETRY_COLLISION = "重试检查"
MANUSCRIPT_CONSISTENCY_MORE_ISSUES = "仅显示前 {shown} 项，共 {total} 项。"
MANUSCRIPT_LOOKUP_OFFICIAL = "查官方术语"
MANUSCRIPT_LOOKUP_OFFICIAL_SMART = TERMS_MODE_SMART
MANUSCRIPT_LOOKUP_OFFICIAL_LANG = "按{lang}查官方术语"
MANUSCRIPT_LOOKUP_NO_SELECTION = "请先在原文或译文中选中需要查询的词。"
MANUSCRIPT_CONSISTENCY_PREVIEW_TITLE = "全稿补丁预览：「{source}」→「{target}」"
MANUSCRIPT_CONSISTENCY_PREVIEW_SUMMARY = "可应用 {applicable} 段（已选 {selected} 段）· 跳过 {skipped} 段"
MANUSCRIPT_CONSISTENCY_PREVIEW_ALREADY_MATCHING = " · 已有 {matching} 段符合"
MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM_SEGMENT = "第 {n} 段"
MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM_CHANGE = "旧译「{old}」→ 新译「{new}」"
MANUSCRIPT_CONSISTENCY_PREVIEW_ITEM_CONTEXT = "上下文：{context}"
MANUSCRIPT_CONSISTENCY_PREVIEW_LOCATE = "定位"
MANUSCRIPT_CONSISTENCY_PREVIEW_SELECT_ALL = "全选"
MANUSCRIPT_CONSISTENCY_PREVIEW_SELECT_NONE = "全不选"
MANUSCRIPT_CONSISTENCY_PREVIEW_APPLY = "应用所选（{n} 段）"
MANUSCRIPT_CONSISTENCY_PREVIEW_RECHECK = "重新检查"
MANUSCRIPT_CONSISTENCY_PREVIEW_CANCEL = "取消预览"
MANUSCRIPT_CONSISTENCY_PREVIEW_EMPTY = "当前稿件没有可安全自动应用的段落。"
MANUSCRIPT_CONSISTENCY_PREVIEW_STALE = "稿件或「我的术语」已发生变化，当前预览已作废，请点「重新检查」后再应用。"
MANUSCRIPT_CONSISTENCY_PREVIEW_TRUNCATED = "稿件或术语表超出单次检查上限，已暂停批量统一，建议按章节拆开再检查，或点「重新检查」。"
MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_PENDING = "正在检查「{source}」是否属于官方术语，完成后再开放应用。"
MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_FAILED = "「{source}」的官方术语冲突检查未完成，已禁用应用，请点「重新检查」。"
MANUSCRIPT_CONSISTENCY_PREVIEW_COLLISION_UNREADY = "本地官方词库尚未就绪，暂无法核验「{source}」是否与官方术语冲突；请等待词库就绪后点「重新检查」。"
MANUSCRIPT_CONSISTENCY_PREVIEW_OFFICIAL_BLOCK_WITH_TARGET = (
    "已知官方词优先：「{source}」对应官方译名「{official}」。"
    "无法自动替换，请点「前往术语检查」。"
)
MANUSCRIPT_CONSISTENCY_PREVIEW_OFFICIAL_BLOCK = (
    "已知官方词优先：「{source}」属于官方词库条目。"
    "无法自动替换，请点「前往术语检查」。"
)
MANUSCRIPT_CONSISTENCY_PREVIEW_GOTO_OFFICIAL = "前往术语检查"
MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_HEADING = "跳过明细（{n} 段）：{details}"
MANUSCRIPT_CONSISTENCY_PREVIEW_SKIPPED_GROUP = "{reason}（第 {segments} 段，{count} 段）"
MANUSCRIPT_CONSISTENCY_SKIP_REASONS = {
    "official_collision": "官方词冲突",
    "not_found": "未定位旧译",
    "protected": "受保护段",
    "ignored": "已忽略段",
    "ambiguous": "同段多处或歧义",
    "overlap": "与其他术语重叠",
    "stale_selection": "草稿或条目已变化",
    "truncated": "超出扫描上限",
    "request_limit": "超出单次规划上限",
    "empty_replacement": "替换译法为空",
    "not_applicable": "未命中原文",
}
MANUSCRIPT_CONSISTENCY_SKIP_REASON_UNKNOWN = "无法生成安全补丁"
MANUSCRIPT_CONSISTENCY_PREVIEW_AVOID_BLOCK = (
    "「{source}」是避用词，不支持自动批量替换。"
    "先改列出的这几段，再点检查会接着列后面的；有意保留的段会一直占在前面。"
)
MANUSCRIPT_CONSISTENCY_PREVIEW_DIRECTION_MISMATCH = "该术语条目方向与当前稿件方向不一致，未生成全稿补丁。"
MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED = "检查改动的 {n} 段"
MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_TOOLTIP = "只检查这次改动的 {n} 段。"
MANUSCRIPT_CONSISTENCY_REVIEW_CHANGED_STARTED = "正在检查改动的 {n} 段…"
MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE = "检查全文"
MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_TOOLTIP = "当前稿件只有一段，点击检查全文。"
MANUSCRIPT_CONSISTENCY_REVIEW_WHOLE_STARTED = "正在检查全文…"
SUBTITLE_QA_TITLE = "字幕质量检查"
SUBTITLE_QA_NOTE = ("纯本地确定性检查，不调用模型；按所选预设检查时间轴、阅读速度（CPS）、行宽与结构，"
                    "点击条目可跳转。")
SUBTITLE_QA_CHECKING = "正在检查当前字幕…"
SUBTITLE_QA_PRESET_LABEL = "预设"
SUBTITLE_QA_PRESET_CJK_STANDARD = "中文标准"
SUBTITLE_QA_PRESET_LATIN_STANDARD = "西文标准"
SUBTITLE_QA_PRESET_CJK_STRICT = "中文严格"
SUBTITLE_QA_PRESET_LATIN_STRICT = "西文严格"
SUBTITLE_QA_ERRORS_ONLY = "仅看错误"
SUBTITLE_QA_SUMMARY_COUNTS = "共 {cues} 条字幕 · 错误 {errors} · 警告 {warnings} · 峰值 {peak}"
SUBTITLE_QA_SUMMARY_PASS = "共 {cues} 条字幕 · 全部通过 · 峰值 {peak}"
SUBTITLE_QA_SUMMARY_UNTRANSLATED = "共 {cues} 条字幕 · 尚未翻译 · 峰值 {peak}"
SUBTITLE_QA_PEAK = "{value:.1f} CPS"
SUBTITLE_QA_PEAK_NONE = "—"
SUBTITLE_QA_FINDING = "#{cue} · {start}–{end} · {message}"
SUBTITLE_QA_ERROR = "无法检查当前字幕：{reason}"
SUBTITLE_QA_RULE_INVALID_DURATION = "时间轴无效：时长 {duration} 毫秒"
SUBTITLE_QA_RULE_TIMING_OVERLAP = "与第 {previous} 条字幕时间重叠：重叠 {overlap} 毫秒"
SUBTITLE_QA_RULE_DURATION_TOO_SHORT = "显示时间过短：{duration} 毫秒（下限 {threshold} 毫秒）"
SUBTITLE_QA_RULE_DURATION_TOO_LONG = "显示时间过长：{duration} 毫秒（上限 {threshold} 毫秒）"
SUBTITLE_QA_RULE_CPS_EXCEEDED = "阅读速度过快：{cps} 字符/秒（上限 {threshold} 字符/秒）"
SUBTITLE_QA_RULE_LINE_TOO_LONG = "单行过长：最长 {chars} 字符（上限 {threshold} 字符）"
SUBTITLE_QA_RULE_TOO_MANY_LINES = "行数过多：{lines} 行（上限 {threshold} 行）"
SUBTITLE_QA_RULE_BLANK_LINE = "译文包含空行，SRT 字幕不允许空行"
SUBTITLE_QA_RULE_EMPTY_TARGET = "译文没有可见文字"
SUBTITLE_QA_RULE_TAG_MISSING = "译文缺少标签 {token}"
SUBTITLE_QA_RULE_TAG_UNEXPECTED = "译文多出标签 {token}"
SUBTITLE_QA_RULE_TAG_UNBALANCED = "标签未正确闭合：{token}"
SUBTITLE_QA_RULE_TAG_MISMATCH = "标签与原文不一致"
SUBTITLE_QA_RULE_PLACEHOLDER_MISSING = "译文缺少占位符 {token}"
SUBTITLE_QA_RULE_PLACEHOLDER_UNEXPECTED = "译文多出占位符 {token}"
SUBTITLE_QA_RULE_PLACEHOLDER_UNBALANCED = "占位符未正确配对：{token}"
SUBTITLE_QA_RULE_PLACEHOLDER_MISMATCH = "占位符与原文不一致"
SUBTITLE_QA_RULE_UNTRANSLATED_CUE = "这一条尚未翻译"
SUBTITLE_QA_RULE_UNKNOWN = "这一条待确认"
PROOFSHEET_NOTE_INCONSISTENCY = "跨段异译：「{source}」有 {n} 种译法"
PROOFSHEET_NOTE_GLOSSARY = "未采用我的术语：「{source}」应为「{target}」"
PROOFSHEET_NOTE_GLOSSARY_AVOID = "我的术语要求避用：「{source}」仍出现「{target}」"
PROOFSHEET_NOTE_LAYOUT = "结构检查：段落 {sp}→{tp}，行数 {sl}→{tl}"
PROOFSHEET_NOTE_STRUCTURE = "结构检查：{rules}"
PROOFSHEET_NOTE_JOINER = "；"
MANUSCRIPT_L2_NOTE = "低置信度建议已折叠，可在列表末尾展开。"
MANUSCRIPT_L2_COVERED = "{count} 条已在结构检查中列出，这里不再重复提醒。"
MANUSCRIPT_L2_LOW_SHOW = "展开低置信度建议（{count} 条）"
MANUSCRIPT_L2_LOW_HIDE = "收起低置信度建议（{count} 条）"
MANUSCRIPT_L2_HANDLED_SHOW = "显示已处理疑点（{count} 条）"
MANUSCRIPT_L2_HANDLED_HIDE = "隐藏已处理疑点（{count} 条）"
MANUSCRIPT_L2_OVERVIEW = "AI 检查 · 高置信 {high} · 中置信 {medium} · 低置信 {low}（已折叠）"
# -- Targeted review & repair preview (ADR 0024) ---------------------------
MANUSCRIPT_TARGET_REASONS = {
    "structure": "结构异常",
    "numeric_attribution": "数值归属疑似错配",
    "negation_polarity": "否定极性差异",
    "term_ambiguity": "术语待确认",
    "extreme_length_ratio": "长度比例异常",
}
MANUSCRIPT_TARGET_TOOLTIP = "优先关注 P{priority}：{reasons}"
MANUSCRIPT_SEGMENT_TARGET_MARK = " · 优先 P{priority}"
MANUSCRIPT_SEGMENT_TARGET_CLEAN = " · 无风险触发"
MANUSCRIPT_REPAIR_PREVIEW = "预检修复"
MANUSCRIPT_REPAIR_PREVIEW_RUNNING = "正在预检候选修复…"
MANUSCRIPT_REPAIR_PREVIEW_SAFE = "预检通过（可安全应用，需人工确认）"
MANUSCRIPT_REPAIR_PREVIEW_UNSAFE = "预检未通过（存在风险，已阻止应用）"
MANUSCRIPT_REPAIR_PREVIEW_NEW_L1 = "新增结构问题：{rules}"
MANUSCRIPT_REPAIR_PREVIEW_RESOLVED_L1 = "修复结构问题：{rules}"
MANUSCRIPT_REPAIR_PREVIEW_ATTRIBUTION = "数值归属疑似错配已消除"
MANUSCRIPT_REPAIR_PREVIEW_FAILED = "修复预检失败：{reason}"
MANUSCRIPT_REPAIR_UNSAFE_REFUSED = "预检未通过，已阻止应用该候选修复。"

# -- Ambiguous single characters (review-v2 ambiguous-mention-v1) ---------
MANUSCRIPT_AMBIGUOUS_SHOW = "歧义单字 · {count}（展开）"
MANUSCRIPT_AMBIGUOUS_HIDE = "歧义单字 · {count}（收起）"
MANUSCRIPT_AMBIGUOUS_NOTE = (
    "这些单字可能是角色名，也可能只是普通字，服务没有判断，因此不计入冲突、问题和术语组数。"
    "采纳候选词对后，下次检查时按这对词判断；忽略则按普通字处理。"
)
MANUSCRIPT_AMBIGUOUS_ITEM = "“{text}” · 第 {number} 段"
MANUSCRIPT_AMBIGUOUS_ITEM_DOCUMENT = "“{text}” · 原文 {start}–{end}"
MANUSCRIPT_AMBIGUOUS_CANDIDATE = "候选词对"
MANUSCRIPT_AMBIGUOUS_ADOPT_BUTTON = "采纳这对词"
MANUSCRIPT_AMBIGUOUS_IGNORE = "忽略（按普通字处理）"
MANUSCRIPT_AMBIGUOUS_ADOPTED = "已采纳 {zh} / {en}，下次检查时按这对词判断。"
MANUSCRIPT_AMBIGUOUS_IGNORED = "已标记“{text}”不是术语，下次检查时按普通字处理。"
MANUSCRIPT_AMBIGUOUS_STAGED = "下次检查时发送"
MANUSCRIPT_AMBIGUOUS_NONE = "尚未选择。采纳或忽略后，重查该段生效。"
MANUSCRIPT_AMBIGUOUS_LIST = "歧义单字"

MANUSCRIPT_TRANSLATED_MISMATCH = (
    "已写入机器翻译；有 {count} 段因两侧段落或句数不一致需手动切分（已原样保留段落，未强行合并错位）。"
)
MANUSCRIPT_JUMP_MISMATCH = "定位首处待切分段"
MANUSCRIPT_MISMATCH_JUMPED = "已定位到第 {number} 段（需要手动切分）。请在原文和译文对应位置插入空行后再检查。"

MANUSCRIPT_TERM_VIEW_LABEL = "术语视图"
MANUSCRIPT_TERM_VIEW_GROUPED = "按术语分组"
MANUSCRIPT_TERM_VIEW_ORDER = "按分段顺序"
MANUSCRIPT_TERM_FILTER_LABEL = "状态筛选"
MANUSCRIPT_TERM_FILTER_UNHANDLED = "未确认"
MANUSCRIPT_TERM_FILTER_ALL = "全部"
MANUSCRIPT_TERM_FILTER_INCONSISTENT = "不一致/冲突"
MANUSCRIPT_TERM_FILTER_PENDING = "待处理"
MANUSCRIPT_TERM_FILTER_NOT_EVALUATED = "未评估"
MANUSCRIPT_TERM_FILTER_CONFIRMED = "已确认"
MANUSCRIPT_TERM_GROUP_STATUS = {
    "inconsistent": MANUSCRIPT_TERM_FILTER_INCONSISTENT,
    "pending": "待处理",
    "not_evaluated": "含未评估",
    "confirmed": MANUSCRIPT_TERM_FILTER_CONFIRMED,
}
# A saved result was computed under a basis this session has not checked against
# the live server yet, so no label may read as verified (已确认) before that check.
MANUSCRIPT_TERM_SAVED_NOTE = "已保存，还没按当前词典检查"
MANUSCRIPT_TERM_GROUP_STATUS_SAVED = MANUSCRIPT_SEGMENT_STATUS["saved"]
MANUSCRIPT_TERM_GROUP_HEADER = "> {surface}（{count} 处） · {status}\n   {distribution}"
MANUSCRIPT_TERM_GROUP_UNVERIFIED = "另有 {count} 段需重新检查：{segments}"
MANUSCRIPT_TERM_OCCURRENCE_ROW = "#{segment} · {summary}\n原文：{source_context}\n译文：{target_context}"
MANUSCRIPT_TERM_OCCURRENCE_TOOLTIP = "第 {segment} 段 · {summary}\n原文上下文：{source_context}\n译文上下文：{target_context}"
MANUSCRIPT_TERM_TARGET_MISS = "未命中"
MANUSCRIPT_TERM_DISTRIBUTION_ITEM = "{label} ×{count}"
MANUSCRIPT_TERM_FILTER_EMPTY = "当前筛选条件下没有匹配的术语条目。"
MANUSCRIPT_TERM_FILTER_UNHANDLED_EMPTY = "已隐藏 {count} 条已确认项，没有待处理项。"

# -- The five review states (ui/review_states.py) -----------------------
REVIEW_STATE_VERIFIED = MANUSCRIPT_VERDICT_VERIFIED
REVIEW_STATE_CONFLICT = "冲突"
REVIEW_STATE_NEEDS_CHECK = MANUSCRIPT_VERDICT_NEEDS_REVIEW
REVIEW_STATE_STALE = MANUSCRIPT_FINDING_RECHECK
REVIEW_STATE_UNEVALUATED = "未评估"

# -- Keyboard navigation in the workbench -------------------------------
MANUSCRIPT_SEGMENT_FIRST = "已经是第一段。"
MANUSCRIPT_SEGMENT_LAST = "已经是最后一段。"
MANUSCRIPT_NO_SEGMENTS = "还没有可以跳转的段落。"
MANUSCRIPT_NO_TERM_PROBLEMS = "没有冲突或待确认的术语。"
MANUSCRIPT_TERM_PROBLEM_AT = "术语问题 {current}/{count}"
MANUSCRIPT_SEMANTIC_TRACK_UNAVAILABLE = "此服务不支持 AI 检查。"

# -- Status bar ------------------------------------------------------------
STATUS_BAR_CHARS = "原文 {source} 字 · 译文 {target} 字"
STATUS_BAR_SEGMENTS = "{count} 段"
STATUS_BAR_SEGMENT_AT = "第 {current}/{count} 段"
STATUS_BAR_SEGMENTS_PENDING = "分段计算中"
STATUS_BAR_DICTIONARY = "词典已读取"
STATUS_BAR_DICTIONARY_UNKNOWN = "词典 未读取"
STATUS_BAR_DICTIONARY_TOOLTIP = "术语数：{count}"
STATUS_BAR_DICTIONARY_UNKNOWN_TOOLTIP = "检查一次或在「服务诊断」中刷新后查看词典信息。"
STATUS_BAR_SCROLL_SYNC = "同步滚动"
STATUS_BAR_SCROLL_SYNC_ON = "同步滚动 开"
STATUS_BAR_SCROLL_SYNC_OFF = "同步滚动 关"
STATUS_BAR_SCROLL_SYNC_TOOLTIP = "原文与译文编辑器同步滚动（点按开关）"

# -- Keyboard shortcut sheet (F1) -------------------------------------------
MENU_SHORTCUTS = "快捷键速查表"
SHORTCUT_SHEET_TITLE = "快捷键 · Keyboard shortcuts"
SHORTCUT_SHEET_KEYS = "按键 Keys"
SHORTCUT_SHEET_ACTION_ZH = "操作"
SHORTCUT_SHEET_ACTION_EN = "Action"
SHORTCUT_SHEET_NOTE = "快捷键不会改动输入法的组字；输入法正在组字时，切换编辑器和跳段要等这次输入完成。"
SHORTCUT_SHEET_NOTE_EN = "Shortcuts never touch an input-method composition; finish it before switching editors or segments."

# -- My terms (reference): the local user termbase ---------------------------
# The wording follows Web's "My terms (reference)" panel. The one thing every
# line here keeps saying: a match is the person's own reference, never the
# official dictionary; by default nothing is sent anywhere, and only the
# person's explicit opt-in lets a match ride along as translation reference.
# It never takes part in term locking or review.
TERMBASE_TITLE = "我的术语"
TERMBASE_MENU = "我的术语…"
TERMBASE_DIALOG_TITLE = "我的术语"
TERMBASE_ENTRY_COUNT = "{n} 条"
TERMBASE_HIT_COUNT = "命中 {n}"
TERMBASE_FILE_NOTE = "仅保存在本机，与设备凭据分开，不写入稿件。默认不发送。显式开启「发送个人参考」后，翻译时会把命中条目和备注发给模型端点或 API 服务端。"
TERMBASE_REFERENCE_NOTE = "仅供参考，不影响官方术语检查。开启「发送个人参考」后，翻译时会发送命中条目和备注。"
TERMBASE_HIT_BADGE = "我的术语（非官方词典）"
TERMBASE_MATCH_BASIS = "按当前方向匹配：{direction}。"
TERMBASE_DIRECTION_EN = "中文 → 英文"
TERMBASE_DIRECTION_ZH = "英文 → 中文"
TERMBASE_HITS_NONE = "当前文本没有命中。"
TERMBASE_HITS_EMPTY_BASE = "还没有条目。点「管理」添加或导入。"
TERMBASE_HIT_OCCURRENCES = "出现 {n} 次"
TERMBASE_HITS_MORE = "另有 {n} 条命中，未列出。"
TERMBASE_HITS_TRUNCATED = "文本较长，只检查了前 {n} 个字符。"
TERMBASE_MANAGE = "管理…"
TERMBASE_COLLAPSE = "收起我的术语"
TERMBASE_EXPAND = "展开我的术语"
TERMBASE_LIST_TITLE = "全部条目"
TERMBASE_LIST_EMPTY = "还没有条目。可以在下面添加，或导入 wuwaterm-termbase-v1 文件。"
TERMBASE_ADD_TITLE = "添加条目"
TERMBASE_EDIT_TITLE = "编辑条目 {id}"
TERMBASE_FIELD_SOURCE = "原文"
TERMBASE_FIELD_TARGET = "参考译法"
TERMBASE_FIELD_DIRECTION = "方向"
TERMBASE_FIELD_KIND = "类型"
TERMBASE_FIELD_NOTE = "备注（可选）"
TERMBASE_FIELD_NOTE_SHORT = "备注"
TERMBASE_DIRECTION_OPTION_EN = "中文 → 英文（读中文原文）"
TERMBASE_DIRECTION_OPTION_ZH = "英文 → 中文（读英文原文）"
TERMBASE_KIND_COMMUNITY = "社区用语"
TERMBASE_KIND_PREFERRED = "偏好译法"
TERMBASE_KIND_DO_NOT_TRANSLATE = "保留不译"
TERMBASE_ADD = "添加条目"
TERMBASE_UPDATE = "更新条目"
TERMBASE_SAVE_AND_PREVIEW = "保存并预览全稿"
TERMBASE_SAVE_AND_PREVIEW_TOOLTIP = "保存当前「我的术语」条目，并预览可在当前稿件中安全统一的段落（不会立即改稿）"
TERMBASE_CANCEL_EDIT = "取消编辑"
TERMBASE_EDIT = "编辑"
TERMBASE_REMOVE = "删除"
TERMBASE_REMOVE_CONFIRM = "删除「{source}」这一条？"
TERMBASE_IMPORT = "导入术语表…"
TERMBASE_EXPORT = "导出术语表…"
TERMBASE_FILE_FILTER = "WuwaTerm 术语表 (*.json);;所有文件 (*)"
TERMBASE_IMPORT_TITLE = "导入术语表"
TERMBASE_EXPORT_TITLE = "导出术语表"
TERMBASE_EXPORT_DEFAULT_NAME = "wuwaterm-termbase.json"
TERMBASE_REPLACE_PROMPT = "导入会替换当前的 {n} 条条目，并保存到本机。"
TERMBASE_REPLACE_UNUSABLE_PROMPT = "导入会用这 {n} 条条目覆盖本机无法使用的术语表文件。"
TERMBASE_REPLACE_CONFIRM = "替换"
TERMBASE_REPLACE_KEEP = "保留当前"
TERMBASE_CLOSE = "关闭"
TERMBASE_NOTICE_IMPORTED = "已导入 {n} 条。"
TERMBASE_NOTICE_EXPORTED = "已导出 {n} 条。"
TERMBASE_NOTICE_ADDED = "已添加。"
TERMBASE_NOTICE_UPDATED = "已更新。"
TERMBASE_NOTICE_REMOVED = "已删除。"
TERMBASE_ERROR_NOT_JSON = "这不是有效的 UTF-8 JSON 文件。"
TERMBASE_ERROR_TOO_LARGE = "术语表文件超过 1 MiB（1,048,576 字节）。"
TERMBASE_ERROR_TOO_MANY = "术语表最多 2,000 条。"
TERMBASE_ERROR_DUPLICATE_KEY = "文件里有重复的键。"
TERMBASE_ERROR_FORBIDDEN_KEY = "文件里有不允许的键（__proto__、constructor 或 prototype）。"
TERMBASE_ERROR_NUL = "文件里含有 NUL 字符。"
TERMBASE_ERROR_SURROGATE = "文件里含有不成对的 UTF-16 代理项。"
TERMBASE_ERROR_NON_FINITE = "文件里含有 NaN、Infinity 或超出范围的数字。"
TERMBASE_ERROR_INVALID_CONTENT = "文件不符合 wuwaterm-termbase-v1 格式。"
TERMBASE_ERROR_LOCATION = "位置：{detail}"
TERMBASE_IMPORT_FAILED = "未导入，当前术语表保持原样。"
TERMBASE_FIELD_REQUIRED = "请填写「{field}」。"
TERMBASE_FIELD_TOO_LONG = "「{field}」最多 {max} 个字符。"
TERMBASE_PREFILL_TOO_LONG = (
    "「{field}」当前为 {current} 个字符，超过「我的术语」的 {max} 个字符上限；"
    "已完整预填，请先精简再保存。"
)
TERMBASE_PREFILL_KEPT_DRAFT = (
    "当前已有未保存的修改或正在编辑条目，没有覆盖现有草稿；请先保存或取消编辑后再试。"
)
TERMBASE_FIELD_INVALID = "「{field}」含有不能保存的字符。"
TERMBASE_LIST_FULL = "术语表已满，最多 2,000 条。"
TERMBASE_LIST_TOO_LARGE = "术语表已接近 1 MiB 的上限，不能再添加或加长条目。"
TERMBASE_FILE_UNREADABLE = "本机的术语表文件无法使用：{reason} 文件保持原样，不会被覆盖。"
TERMBASE_FILE_UNREADABLE_IO = "文件读取失败。"
TERMBASE_RESET = "重置为空术语表…"
TERMBASE_RESET_PROMPT = "重置会用一份空术语表覆盖本机的术语表文件。"
TERMBASE_SAVE_FAILED = "没有保存成功，术语表保持原样：{reason}"
TERMBASE_EXPORT_FAILED = "没有导出：{reason}"
TERMBASE_IMPORT_UNREADABLE = "文件读取失败。"
TERMBASE_PROMOTE_BUTTON = "加入我的术语…"
TERMBASE_PROMOTE_TOOLTIP = "将当前译法预填到「我的术语」（确认后保存，不会自动批量替换）"
TERMBASE_OFFICIAL_COLLISION_BADGE = "官方词优先"
TERMBASE_OFFICIAL_COLLISION_NOTE = "官方词优先：翻译提示中将采用官方译名，个人覆写不会覆盖官方术语。"
TERMBASE_OFFICIAL_COLLISION_NOTE_WITH_TARGET = "官方词优先：翻译提示中将采用官方译名「{official}」，个人覆写不会覆盖官方术语。"
TERMBASE_OFFICIAL_COLLISION_TABLE_COUNT = "当前列表中有 {n} 条与已加载官方词碰撞（选中条目可查看官方译名）。"

# -- In-editor search and scoped replace ------------------------------------
FIND_BAR_QUERY_PLACEHOLDER = "查找原文或译文…"
FIND_BAR_QUERY_LABEL = "查找内容"
FIND_BAR_REPLACE_PLACEHOLDER = "替换为…"
FIND_BAR_REPLACE_LABEL = "替换内容"
FIND_BAR_SIDE_TARGET = "译文"
FIND_BAR_SIDE_SOURCE = "原文"
FIND_BAR_SIDE_LABEL = "查找范围"
FIND_BAR_CASE_SENSITIVE = "区分大小写"
FIND_BAR_SCOPE_SEGMENT = "仅限当前段"
FIND_BAR_PREV = "上一个匹配（Shift+Enter）"
FIND_BAR_NEXT = "下一个匹配（Enter）"
FIND_BAR_TOGGLE_REPLACE = "替换"
FIND_BAR_CLOSE = "关闭查找栏（Esc）"
FIND_BAR_COUNT = "{current} / {total}"
FIND_BAR_COUNT_NONE = "0 / 0"
FIND_BAR_REPLACE_ONE = "替换当前"
FIND_BAR_REPLACE_SEGMENT = "替换本段全部"
FIND_BAR_REPLACE_SEGMENT_TOOLTIP = "仅替换当前所在段落中的匹配项，不会跨段全局替换"
FIND_BAR_REPLACED_ONE = "已替换当前匹配；可以撤销。"
FIND_BAR_REPLACED_SEGMENT = "已在本段替换 {count} 处；可以撤销。"
FIND_BAR_NO_SEGMENT = "请先将光标放到段落内再使用段内替换。"
FIND_BAR_NO_MATCH = "当前没有可替换的匹配项。"

# -- Translation memory: confirmed translations ------------------------------
# Only confirmed pairs enter, and every line here says so. A match is a
# reference with its provenance; a changed number, another terms revision or
# another game version is a reason to look again, not a certificate.
TM_DIALOG_TITLE = "翻译记忆（已确认）"
TM_BADGE = "只收已确认的译文。默认不发送，开启后仅作翻译参考。"
TM_FILE_NOTE = "保存在本机用户配置目录的 SQLite 文件（tm.sqlite3），与设备凭据分开；不写入稿件。默认不发送；仅当你显式开启「发送个人参考」后，已确认的句对才可能随翻译请求发送到你配置的模型端点或 API 服务端，作为只读参考。"
TM_ENTRY_COUNT = "{n} 条"
TM_FILTERED_COUNT = "{n} / {total} 条"
TM_SEARCH_LABEL = "搜索原文或译文"
TM_SEARCH_PLACEHOLDER = "输入文字筛选…"
TM_DIRECTION_ANY = "全部方向"
TM_DIRECTION_EN = "中文 → 英文"
TM_DIRECTION_ZH = "英文 → 中文"
TM_DIRECTION_OPTION_EN = "中文 → 英文（读中文原文）"
TM_DIRECTION_OPTION_ZH = "英文 → 中文（读英文原文）"
TM_TABLE_SOURCE = "原文"
TM_TABLE_TARGET = "译文"
TM_TABLE_DIRECTION = "方向"
TM_TABLE_USE = "使用次数"
TM_TABLE_NOTE = "备注"
TM_LIST_TITLE = "已确认的译文"
TM_LIST_EMPTY = "没有符合条件的条目。可以清除筛选，或在下面添加。"
TM_ADD_TITLE = "添加已确认译文"
TM_EDIT_TITLE = "编辑条目 {id}"
TM_FIELD_SOURCE = "原文"
TM_FIELD_TARGET = "确认译法"
TM_FIELD_DIRECTION = "方向"
TM_FIELD_TERMS_REVISION = "术语库版本（可选）"
TM_FIELD_GAME_VERSION = "游戏版本（可选）"
TM_FIELD_NOTE = "备注（可选）"
TM_FIELD_NOTE_SHORT = "备注"
TM_REVISION_PLACEHOLDER = "例如 r14"
TM_ADD = "添加"
TM_UPDATE = "更新"
TM_CANCEL_EDIT = "取消编辑"
TM_EDIT = "编辑"
TM_REMOVE = "删除"
TM_REMOVE_CONFIRM = "删除这条已确认译文「{source}」？"
TM_DETAILS = "来源：{origin} · 术语库版本：{revision} · 游戏版本：{game} · 使用次数：{count} · 更新：{updated_at}{context}"
TM_DETAILS_CONTEXT = " · 带上下文（前一段/后一段匹配）"
TM_DETAILS_NONE = "选中一条可以查看来源、版本和使用次数。"
TM_ORIGIN_HUMAN = "人工确认"
TM_ORIGIN_IMPORTED = "导入确认"
TM_NOT_RECORDED = "未记录"
TM_IMPORT = "导入记忆…"
TM_EXPORT = "导出记忆…"
TM_CLEAR = "清空记忆…"
TM_CLOSE = "关闭"
TM_FILE_FILTER = "WuwaTerm 翻译记忆 (*.json);;所有文件 (*)"
TM_IMPORT_TITLE = "导入翻译记忆"
TM_EXPORT_TITLE = "导出翻译记忆"
TM_EXPORT_DEFAULT_NAME = "wuwaterm-tm.json"
TM_CLEAR_PROMPT = "清空会删除本机这 {n} 条已确认译文，且不能撤销。"
TM_CLEAR_CONFIRM = "清空"
TM_CLEAR_KEEP = "保留"
TM_NOTICE_IMPORTED = "已合并 {n} 条。"
TM_NOTICE_EXPORTED = "已导出 {n} 条。"
TM_NOTICE_ADDED = "已添加。"
TM_NOTICE_UPDATED = "已更新。"
TM_NOTICE_REMOVED = "已删除。"
TM_NOTICE_CLEARED = "已清空。"
TM_NOTICE_DUPLICATE = "已存在相同的原文、上下文与译法，未保存修改（未合并）。"
TM_ERROR_NOT_JSON = "这不是有效的 UTF-8 JSON 文件。"
TM_ERROR_TOO_LARGE = "翻译记忆文件超过 8 MiB（8,388,608 字节）。"
TM_ERROR_TOO_MANY = "翻译记忆最多 10,000 条。"
TM_ERROR_DUPLICATE_KEY = "文件里有重复的键。"
TM_ERROR_FORBIDDEN_KEY = "文件里有不允许的键（__proto__、constructor 或 prototype）。"
TM_ERROR_NUL = "文件里含有 NUL 字符。"
TM_ERROR_SURROGATE = "文件里含有不成对的 UTF-16 代理项。"
TM_ERROR_NON_FINITE = "文件里含有 NaN、Infinity 或超出范围的数字。"
TM_ERROR_INVALID_CONTENT = "文件不符合 wuwaterm-tm-v1 格式。"
TM_ERROR_UNCONFIRMED_ORIGIN = "文件里有未经确认的来源；翻译记忆只收人工确认或导入确认的译文。"
TM_ERROR_SCHEMA_MISMATCH = "本机文件不是这个客户端创建的翻译记忆（wuwaterm-tm-v1），或版本不受支持。"
TM_ERROR_UNREADABLE = "本机文件无法作为 SQLite 数据库读取。"
TM_ERROR_UNAVAILABLE = "本机文件所在的位置不支持 SQLite 的 WAL 日志模式。"
TM_ERROR_STORE_ERROR = "本机翻译记忆文件读写失败。"
TM_ERROR_LOCATION = "位置：{detail}"
TM_IMPORT_FAILED = "未导入，当前翻译记忆保持原样。"
TM_FIELD_REQUIRED = "请填写「{field}」。"
TM_FIELD_TOO_LONG = "「{field}」最多 {max} 个字符。"
TM_FIELD_INVALID = "「{field}」含有不能保存的字符。"
TM_LIST_FULL = "翻译记忆已满，最多 10,000 条。"
TM_FILE_UNREADABLE = "本机的翻译记忆文件无法使用：{reason} 文件保持原样，不会被覆盖。"
TM_FILE_UNREADABLE_IO = "文件读取失败。"
TM_SAVE_FAILED = "没有保存成功，翻译记忆保持原样：{reason}"
TM_EXPORT_FAILED = "没有导出：{reason}"
TM_IMPORT_UNREADABLE = "文件读取失败。"

# The workbench panel: the same store, read for the segment at the caret.
TM_MENU = "翻译记忆…"
TM_PANEL_TITLE = "翻译记忆（已确认）"
TM_PANEL_BADGE = "只收已确认的译文；仅上下文一致且版本已核验的匹配可进入可信批量复用，其余仅供参考。采用后可以 Ctrl+Z 撤销。"
TM_PANEL_COUNT = "本机 {n} 条已确认译文"
TM_PANEL_MATCH_COUNT = "本段 {n} 条匹配"
TM_PANEL_MANAGE = "管理…"
TM_PANEL_COLLAPSE = "收起翻译记忆"
TM_PANEL_EXPAND = "展开翻译记忆"
TM_PANEL_NO_MEMORY = "这次没有打开翻译记忆，这一栏不会保存任何内容。"
TM_PANEL_UNUSABLE = "本机的翻译记忆文件无法使用：{reason} 文件保持原样，不会被覆盖。"
TM_PANEL_NO_SEGMENT = "把光标放到一段上，这里列出这一段已确认的译文。"
TM_PANEL_NO_SOURCE = "这一段没有原文（只有译文），没有可以查询的原文。"
TM_PANEL_SOURCE_TOO_LONG = "这一段原文有 {length} 字，超过翻译记忆的上限 {max} 字，没有可查询的匹配。"
TM_PANEL_NO_MATCH = "这一段还没有已确认的译文。确认这一段之后就会出现在这里。"
TM_MATCH_CONTEXT_EXACT = "上下文匹配"
TM_MATCH_EXACT = "精确匹配"
TM_MATCH_NUMERIC = "数值变化参考"
TM_MATCH_NORMALIZED = "规范化匹配"
TM_BADGE_TRUSTED_REUSE = "可信复用"
TM_BADGE_REFERENCE_ONLY = "仅供参考（上下文不同）"
TM_STALE_TERMS = "词库版本变化"
TM_STALE_GAME = "游戏版本变化"
TM_STALE_NUMERIC = "数值已变更，需检查"
TM_STALE_PROVENANCE_UNKNOWN = "版本未知，需检查"
TM_MATCH_DETAIL = "用过 {count} 次 · {origin}"
TM_MATCH_APPLY = "采用此译文"
TM_MATCH_RECHECK = "采用前请检查：{reasons}"
TM_PANEL_CONFIRM = "确认当前段存入记忆"
TM_PANEL_CONFIRM_TOOLTIP = "把当前段的原文与译文存进本机翻译记忆。只收已确认的译文，不保存机器翻译。"
TM_PANEL_CHECK = "检查记忆复用"
TM_PANEL_CHECK_TOOLTIP = "按当前分段统计有多少段可信复用（上下文一致且版本已核验）、多少段仅供参考；只读，不改稿件。"
TM_PANEL_CONFIRMED = "已存入翻译记忆（这一条用过 {count} 次）。"
TM_PANEL_CONFIRM_NOT_READY = "这一处还没有完整对应，无法确认存入记忆，也没有加保护。"
TM_PANEL_CONFIRMED_PROTECTED_ONLY = "已保护当前段；超过 {max} 字，未存入翻译记忆。"
TM_PANEL_CONFIRM_EMPTY = "当前段的原文或译文为空，没有可以确认的内容。"
TM_PANEL_CONFIRM_NO_SEGMENT = "没有选中的段落：先把光标放到一段上。"
TM_PANEL_CONFIRM_FAILED = "没有存入，翻译记忆保持原样：{reason}"
TM_PANEL_APPLIED = "已把记忆里的译文填入当前段；Ctrl+Z 可以撤销。"
TM_PANEL_APPLIED_RECHECK = "已填入，但这一条只是参考：{reasons} 请检查后再确认。"
TM_PANEL_APPLY_NO_SEGMENT = "没有选中的段落：先把光标放到一段上。"
TM_PANEL_APPLY_NOT_PAIRED = "这一段的译文没有完整对应，没有替换。请先点「翻译」配对；仍不行，就清空这一段的译文或删掉多写的段落，再试一次。"
TM_PANEL_CHECK_SUMMARY = "复用检查：{fresh} 段可信复用（上下文一致且版本已核验），{stale} 段仅供参考（上下文不同、版本未知或已过期），{unmatched} 段没有匹配。"
TM_PANEL_CHECK_EMPTY = "还没有分好段，无法检查复用。"
TM_PANEL_CHECK_NO_SOURCE = "所有段落都没有原文（只有译文），无法检查复用。"
TM_PANEL_CHECK_SKIPPED = "有 {n} 段原文为空或超过 {max} 字，未查询；其余段落照常检查。"
TM_PANEL_CHECK_FILL = "按可信复用填入 {n} 段空译文（可撤销）"
TM_PANEL_CHECK_FILLED = "已按可信复用填入 {n} 段空译文；Ctrl+Z 可以撤销。"
TM_AUTO_CHECK_RUNNING = "正在自动运行结构检查。"
TM_PANEL_CHECK_FILLED_CHECKING = "已填入 {n} 段空译文，可撤销。" + TM_AUTO_CHECK_RUNNING
TM_PANEL_CHECK_FILLED_UNAVAILABLE = "已按可信复用填入 {n} 段空译文；本机缺少结构检查组件。可以撤销。"
TM_PANEL_CHECK_NOTHING = "没有可以填入的段落：只填译文为空的段落，且只填上下文一致且版本已核验的可信匹配。"
# After a segment is confirmed into translation memory, one clean word-level
# change in the person's edit is offered for the personal termbase here. The
# bar is non-blocking: it never takes focus, never writes anything by itself,
# and disappears on the next edit or segment change.
TM_PROMOTE_HINT = "这段确认译文里有一处词面改动：{source} → {target}。"
TM_PROMOTE_HINT_UPDATE = "这段确认译文里改动了已有词条的译法：{source} → {target}（将更新已有条目，其他同源条目不变）。"
TM_PROMOTE_ADD_BUTTON = "加入我的术语"
TM_PROMOTE_UPDATE_BUTTON = "更新我的术语"
TM_PROMOTE_DISMISS_BUTTON = "忽略"
TM_PROMOTE_DONE_ADD = "已加入我的术语：{source} → {target}。"
TM_PROMOTE_DONE_UPDATE = "已更新我的术语：{source} → {target}。"
TM_PROMOTE_FAILED = "没有保存到「我的术语」：{reason}"
MANUSCRIPT_TRANSLATE_TM_SUMMARY = "翻译完成，记忆复用 {reused}/{total} 段，其余 {translated} 段，模型调用 {actual} 次（词库 {revision}）。{l1_note}{tail_note}"
MANUSCRIPT_TRANSLATE_TM_L1_RUNNING = "正在运行结构检查。"
MANUSCRIPT_TRANSLATE_TM_L1_UNAVAILABLE = "本机缺少结构检查组件。"
MANUSCRIPT_TRANSLATE_TM_MISMATCH_NOTE = " 另有 {count} 段因两侧段落或句数不一致需手动切分。"
MANUSCRIPT_TRANSLATE_TM_PENDING_NOTE = " 另有 {count} 段待处理。"

# -- Knowledge lookup (knowledge-retrieval-v1) -----------------------------
# ADR 0025 three-way separation: lookup results are read-only background
# context, strictly separate from what entered the translation prompt and from
# whether the translation adopted it. Hits are never locked automatically.
KNOWLEDGE_PANEL_TITLE = "知识查证"
KNOWLEDGE_PANEL_SUBTITLE = (
    "只读背景参考（主动提交检索，最多 500 字符）；仅作参考、不自动锁词，"
    "也不代表翻译提示词包含这些条目。结果仅存于当前内存，不写入稿件或术语库。"
)
KNOWLEDGE_PANEL_COLLAPSE = "收起知识查证"
KNOWLEDGE_PANEL_EXPAND = "展开知识查证"
KNOWLEDGE_PANEL_TOGGLE_BUTTON = "知识查证"
KNOWLEDGE_QUERY_LABEL = "知识查询"
KNOWLEDGE_QUERY_PLACEHOLDER = "输入术语、角色或短语（最多 500 字符）…"
KNOWLEDGE_TOPK_LABEL = "条数"
KNOWLEDGE_CATEGORY_LABEL = "分类"
KNOWLEDGE_CATEGORY_ALL = "全部分类"
KNOWLEDGE_SUBMIT_BUTTON = "查证知识"
KNOWLEDGE_SUBMIT_LOADING = "检索中…"
KNOWLEDGE_CLEAR_BUTTON = "清空"
KNOWLEDGE_EMPTY_IDLE = "输入术语或短语并点击「查证知识」，结果仅作参考、不自动锁词。"
KNOWLEDGE_EMPTY_LOCAL_DICTIONARY = (
    "本地词库未就绪。请到「设置 → 本地词库与 Core」点击「更新本地词库」初始化或重试。"
)
KNOWLEDGE_EMPTY_UNCONFIGURED = "尚未配置服务器地址；请在「设置」中填写后再查证知识。"
KNOWLEDGE_CAPABILITY_UNAVAILABLE = (
    "当前服务未声明知识查询能力（knowledge-retrieval-v1），术语查词与翻译不受影响。"
)
KNOWLEDGE_LOADING = "正在检索知识库…"
KNOWLEDGE_SUMMARY_HITS = "找到 {n} 条相关知识（仅作参考、不自动锁词）"
KNOWLEDGE_ABSTAINED_TITLE = "无可靠知识依据（已自动拒答）"
KNOWLEDGE_NO_HITS_TITLE = "未找到相关知识条目"
KNOWLEDGE_DECISION_REASON = {
    "matched": "当前检索未返回可展示的知识条目（matched）。",
    "no_candidates": "知识库中未检索到候选条目（no_candidates）。",
    "below_evidence_threshold": "证据不足，已自动拒答以避免误导译文（below_evidence_threshold）。",
    "homograph_suppressed": "命中普通词/同形词且缺少游戏语境，已抑制（homograph_suppressed）。",
}
KNOWLEDGE_DECISION_REASON_UNKNOWN = "未返回可靠知识依据（{reason}）。"
KNOWLEDGE_LOCK_NOTE = "检索候选 · 不自动锁词"
KNOWLEDGE_MATCH_TEXT = "命中原文  {text}"
KNOWLEDGE_TRUST_TIER = {
    "official_authoritative": "官方权威",
    "official_derived": "官方衍生",
    "community_curated": "社区整理",
}
KNOWLEDGE_CHANNEL = {
    "lexical_alias": "词典别名",
    "short_ngram": "短片段匹配",
    "fts5_trigram": "三元组全文",
    "dense_semantic": "语义向量",
    "graph_neighbor": "图谱关联",
}
KNOWLEDGE_EVIDENCE_KIND = {
    "surface": "名称或表面词命中",
    "gloss": "释义或描述命中",
}
KNOWLEDGE_RELATION_DIRECTION = {
    "outgoing": "指向",
    "incoming": "来自",
}
KNOWLEDGE_META_LINE = "{entity_type} · {channel} · 相关度 {score}"
KNOWLEDGE_SURFACE_LINE = "匹配表面词：{surface}"
KNOWLEDGE_SOURCE_LINE = "来源：{location}"
KNOWLEDGE_GLOSS_HEADING = "上下文释义"
KNOWLEDGE_GLOSS_SHOW = "展开全文释义"
KNOWLEDGE_GLOSS_HIDE = "收起全文释义"
KNOWLEDGE_MATCH_REASON_HEADING = "命中原因"
KNOWLEDGE_MATCH_REASON_SUMMARY = "{evidence_kind} · 通道：{channels}"
KNOWLEDGE_MATCH_SPANS = "命中位置：{spans}"
KNOWLEDGE_MATCH_SPAN_ITEM = "{start}–{end}"
KNOWLEDGE_MATCH_GRAPH_YES = "图谱增强：是（锚点：{anchors}）"
KNOWLEDGE_MATCH_GRAPH_NO = "图谱增强：否"
KNOWLEDGE_CONTEXTS_SHOW = "查看双语证据（{n}）"
KNOWLEDGE_CONTEXTS_HIDE = "收起双语证据（{n}）"
KNOWLEDGE_CONTEXTS_TRUNCATED = "已截断"
KNOWLEDGE_CONTEXT_HEADER = "{kind} · {file} · {key}"
KNOWLEDGE_RELATIONS_SHOW = "查看实体关系（{n}）"
KNOWLEDGE_RELATIONS_HIDE = "收起实体关系（{n}）"
KNOWLEDGE_RELATION_HEADER = "{direction} · {rel_type}：{zh}{en_part} [{entity_id}]"
KNOWLEDGE_RELATION_EVIDENCE = "依据：{file} · {key}"
KNOWLEDGE_COPY_ZH = "复制中文"
KNOWLEDGE_COPY_EN = "复制英文"
KNOWLEDGE_COPY_PAIR = "复制词对"
KNOWLEDGE_PROVENANCE_HEADING = "来源版本"
KNOWLEDGE_PROVENANCE_KNOWLEDGE_REV = "知识库修订：{rev}"
KNOWLEDGE_PROVENANCE_DETAILS = "游戏版本：{game} · 提交：{commit} · 词库修订：{terms_rev}"
KNOWLEDGE_PROVENANCE_NOT_PROVIDED = "未提供"
KNOWLEDGE_QUERY_TOO_LONG = "知识查询内容不能超过 {max} 个字符。"
KNOWLEDGE_LOOKUP_FROM_TERM = "查证知识"
KNOWLEDGE_LOOKUP_FROM_TERM_TOOLTIP = "在知识查证面板中检索该术语（只读参考，不自动锁词）"

# -- Retrieval mode & prompt references (prompt-references-v1) -------------
RETRIEVAL_MODE_LABEL = "知识检索模式"
RETRIEVAL_MODE_OPTIONS = {
    "auto": "自动 (auto)",
    "lexical": "词法 (lexical)",
    "off": "关闭 (off)",
}
RETRIEVAL_MODE_NO_CONTEXT = (
    "当前服务未启用语境传输（translation-context-v1），无法设置知识检索模式。"
)
RETRIEVAL_MODE_LOCAL_ONLY_NOTE = (
    "本地翻译记忆直接复用时不触发服务端检索，检索模式仅在调用翻译模型时生效。"
)
PROMPT_REFS_INCLUDE_TOGGLE = "显示实际提示词引用"
PROMPT_REFS_INCLUDE_TOOLTIP = (
    "请求服务端返回本次翻译实际写入模型提示词的参考条目（仅保存在内存，不写入稿件）"
)
USER_MEMORY_SEND_TOGGLE = "发送个人参考"
USER_MEMORY_SEND_TOOLTIP = (
    "仅在你显式开启后，命中的「我的术语」条目（含备注）与已确认的翻译记忆句对才会随翻译请求发送到你配置的模型端点（直连）或 API 服务端（远程），"
    "作为只读翻译风格参考；服务端未声明 user-memory-context-v1 时不会发送。翻译稿件时，整篇原文和已有译文会发给所选的 Core，与这个开关无关。"
)
SETTINGS_USER_MEMORY_SEND_NOTE = (
    "默认关闭。开启后，翻译时命中的「我的术语」条目（含备注）与已确认翻译记忆句对会发送到你配置的模型端点或 API 服务端，作为只读参考；"
    "关闭时这类内容不离开本机。仅当服务端声明 user-memory-context-v1 时才会发送。"
)
PROMPT_REFS_PANEL_TITLE = "实际提示词引用"
PROMPT_REFS_COLLAPSE = "收起提示词引用"
PROMPT_REFS_EXPAND = "展开提示词引用"
PROMPT_REFS_CLEAR_BUTTON = "清除"
PROMPT_REFS_SCOPE_DOCUMENT = "全文"
PROMPT_REFS_SCOPE_SEGMENT = "第 {n} 段"
PROMPT_REFS_SUMMARY_COUNTS = "{calls} 次调用 · {items} 条参考"
PROMPT_REFS_SUMMARY_NO_MODEL = "0 次调用 · 未调用模型"
PROMPT_REFS_STALE_BADGE = "已过期 (stale)"
PROMPT_REFS_STALE_BANNER = (
    "已过期 (stale)：原文、译文或稿件修订号自上次翻译后已发生变化，"
    "以下内容对应旧一次翻译调用，不会自动重新生成。"
)
PROMPT_REFS_TRUNCATED_BANNER = "提示词引用记录已截断（truncated），当前仅展示部分条目。"
PROMPT_REFS_BOUNDARY_NOTE = (
    "此处列出的是本次翻译实际进入模型提示词的条目，与「知识查证」主动查询结果相互独立；"
    "系统未判断译文是否实际采用了这些内容，记录仅保存在当前内存。"
)
PROMPT_REFS_NO_MODEL_TITLE = "本次未调用翻译模型"
PROMPT_REFS_NO_MODEL_DICT = "本次译文直接来自词典命中（{kind}），未向模型发送提示词，因此没有提示词引用条目。"
PROMPT_REFS_NO_MODEL_TM = "本次译文直接复用已确认的本地翻译记忆，未调用服务端模型，因此没有提示词引用条目。"
PROMPT_REFS_NO_MODEL_DEFAULT = "本次未调用翻译模型，因此没有提示词引用条目。"
PROMPT_REFS_CALLS_HEADING = "模型调用记录（{n}）"
PROMPT_REFS_CALL_ITEM = "调用 #{index} · {attempt_kind} · {outcome} · 知识库修订：{rev}"
PROMPT_REFS_CALL_NO_REV = "无"
PROMPT_REFS_REVISIONS_LINE = "涉及的知识库修订：{revs}"
PROMPT_REFS_ATTEMPT_KIND = {
    "initial": "首次调用",
    "timeout_fallback": "超时回退",
    "paragraph_repair": "段落修补",
}
PROMPT_REFS_OUTCOME = {
    "response_received": "已收到响应",
    "failed": "调用失败",
}
PROMPT_REFS_GROUP_TITLE = {
    "locked_term": "已锁定术语 (locked_term)",
    "dictionary_reference": "词典参考 (dictionary_reference)",
    "domain_knowledge": "领域知识 (domain_knowledge)",
    "user_glossary": "我的术语 (user_glossary)",
    "memory_reference": "翻译记忆参考 (memory_reference)",
}
PROMPT_REFS_GROUP_EMPTY = "无此组条目。"
PROMPT_REFS_ITEM_META_CALLS = "调用 {calls}"
PROMPT_REFS_ITEM_CATEGORY = "分类：{category}"
PROMPT_REFS_ITEM_TYPE = "类型：{entity_type}"
PROMPT_REFS_ITEM_TRUST = "可信度：{trust_tier}"
PROMPT_REFS_ITEM_CHANNEL = "通道：{channel}"

# -- Direct mode (managed Core), hot switching, and local dictionary ------

MODE_DIRECT_LABEL = "本机"
MODE_REMOTE_LABEL = "远程服务"
ADVANCED_REMOTE = "远程服务（高级）"
MODE_DIRECT_SHORT = "本机直连"

WORKBENCH_MODE_DIRECT = "本机"
WORKBENCH_MODE_REMOTE = "远程"
WORKBENCH_MODE_TOOLTIP_DIRECT = "在本机查词与编辑。点击切换模式。"
WORKBENCH_MODE_TOOLTIP_REMOTE = "当前运行模式：远程服务器（连接自托管 Core HTTP API）。点击可切换模式。"
WORKBENCH_MODE_MENU_DIRECT = "使用本机词库"
WORKBENCH_MODE_MENU_REMOTE = "连接远程服务器"
WORKBENCH_MODE_MENU_SETUP = "打开配置向导…"

WORKBENCH_DIRECT_READY = "模型已配置"
WORKBENCH_DIRECT_NEEDS_SETUP = "下载并准备词库"
DIRECT_MODEL_APPLYING = "正在应用模型设置…"
WORKBENCH_DIRECT_TERMS_ONLY = "配置翻译模型"
WORKBENCH_DIRECT_BOOTSTRAPPING = "正在准备词库…"

ENDPOINT_DIRECT_READY = "运行模式：本机直连（{model} @ {base_url}）"
ENDPOINT_DIRECT_NO_LLM = "本机查词已就绪。需要机器翻译时再配置模型。"
ENDPOINT_DIRECT_NOT_READY = "点击下载官方词库。已有词库可在设置中导入。"

GLOBAL_BANNER_DIRECT_NOT_READY = "本机直连模式尚未准备本地词库，请先完成首次引导或在设置中初始化词库。"
MODE_SWITCHED_DIRECT_BANNER = "已切换到本机词库。"
MODE_SWITCHED_REMOTE_BANNER = "已切换到远程服务器。"

LLM_PROVIDER_DEEPSEEK = "DeepSeek"
LLM_PROVIDER_OPENAI = "OpenAI"
LLM_PROVIDER_CUSTOM = "自定义（OpenAI 兼容）"

FIRST_RUN_MODEL_OPTION = "配置翻译模型（可选） >"
FIRST_RUN_MODEL_HIDE = "收起模型设置 v"
FIRST_RUN_MODE_LABEL = "运行模式"
FIRST_RUN_DIRECT_HEADLINE = "准备本地词库"
FIRST_RUN_DIRECT_MESSAGE = "先下载或导入词库即可查词。翻译和 AI 检查需配置模型。"
FIRST_RUN_DIRECT_STORAGE_NOTE = "API Key 按服务地址保存在 Windows 凭据管理器中。"
FIRST_RUN_DIRECT_PROVIDER_LABEL = "模型厂商预设"
FIRST_RUN_DIRECT_BASE_URL_LABEL = "模型 API 地址"
FIRST_RUN_DIRECT_BASE_URL_PLACEHOLDER = "https://api.deepseek.com/v1"
FIRST_RUN_DIRECT_MODEL_LABEL = "模型名称"
FIRST_RUN_DIRECT_MODEL_PLACEHOLDER = "例如 deepseek-chat 或 gpt-4o-mini"
FIRST_RUN_DIRECT_API_KEY_LABEL = "模型 API Key"
FIRST_RUN_DIRECT_API_KEY_PLACEHOLDER = "在此粘贴模型 API Key"
FIRST_RUN_DIRECT_EXISTING_KEY_NOTE = "留空沿用已保存的密钥，输入新密钥可替换。"
FIRST_RUN_DIRECT_TEST_BUTTON = "测试连通并准备词库"
FIRST_RUN_DIRECT_TESTING_MESSAGE = "正在验证模型 API 连通性…"
FIRST_RUN_DIRECT_TEST_SUCCESS = "模型端点与指定模型均确认可用（{model}）。"
FIRST_RUN_DIRECT_TEST_MODEL_NOT_FOUND = (
    "模型端点可连通，但在返回的模型列表中未找到「{model}」，请检查模型名称。"
)
FIRST_RUN_DIRECT_TEST_ENDPOINT_REACHABLE = (
    "模型端点可连通（端点未返回标准模型列表，未单独确认该模型名称）。"
)
FIRST_RUN_DIRECT_TEST_AUTH_ERROR = "模型 API Key 被拒绝（HTTP {status}），请检查密钥与权限。"
FIRST_RUN_DIRECT_TEST_HTTP_ERROR = "模型端点返回异常状态（HTTP {status}），请检查接口地址与模型名称。"
FIRST_RUN_DIRECT_TEST_OFFLINE = "无法连接到模型端点，请检查网络或接口地址。"
FIRST_RUN_DIRECT_TEST_TIMEOUT = "连接模型端点超时，请检查网络后重试。"
FIRST_RUN_DIRECT_CONTINUE_BUTTON = "保存并开始使用"
FIRST_RUN_DIRECT_LOCAL_ONLY_BUTTON = "准备并使用词库"
FIRST_RUN_DIRECT_DICT_SECTION = "本地官方词库"
FIRST_RUN_DIRECT_DICT_IMPORT_BUTTON = "导入本地词库…"
FIRST_RUN_DIRECT_DICT_RETRY_BUTTON = "重试词库准备"
FIRST_RUN_DIRECT_DICT_CANCEL_BUTTON = "取消准备"
FIRST_RUN_DIRECT_MIRROR_TOGGLE_SHOW = "下载镜像 >"
FIRST_RUN_DIRECT_MIRROR_TOGGLE_HIDE = "下载镜像 v"
DICTIONARY_MIRROR_PREFIX_LABEL = "自定义数据镜像前缀（可选）"
DICTIONARY_MIRROR_PREFIX_PLACEHOLDER = "例如 https://mirror.example.com/Arikatsu/WutheringWaves_Data"
DICTIONARY_MIRROR_PREFIX_HINT = (
    "留空使用官方数据源。请填 https:// 地址，不含参数、片段、.. 或凭据。"
)
DICTIONARY_MIRROR_PREFIX_INVALID = (
    "数据镜像前缀无效。仅允许 https:// 前缀，且不能包含查询参数、片段、路径穿越（..）或内嵌凭据。"
)
DIRECT_LLM_MISSING_KEY_BANNER = "要翻译或运行 AI 检查，请在设置中填写模型 API Key。仍可离线查词和检查结构。"
DIRECT_LLM_MISSING_KEY_STATUS = "尚未配置翻译模型，请在「设置」中补充模型 API Key。"
DIRECT_LLM_MISSING_KEY_SEMANTIC_HINT = "要运行 AI 检查，请在设置中填写模型 API Key。仍可离线检查术语和结构。"
ACTION_OPEN_LLM_SETTINGS = "前往「设置」补充 API Key"
FIRST_RUN_DIRECT_INVALID_BASE_URL = (
    "该模型 API 地址不可用。纯 http:// 仅允许指向本机，其他地址必须使用 https://，"
    "且不能包含查询参数或内嵌凭据。"
)
FIRST_RUN_DIRECT_MODEL_REQUIRED = "请输入模型名称。"
FIRST_RUN_DIRECT_MODEL_INVALID = "模型名称格式无效或超过长度限制。"
FIRST_RUN_DIRECT_KEY_REQUIRED = "请输入模型 API Key。"
LLM_KEY_STORE_ERROR_MESSAGE = (
    "无法使用 Windows 凭据管理器，模型 API Key 没有保存。请在它可用之后重试。"
)
LLM_KEY_FORGET_ERROR_MESSAGE = (
    "无法使用 Windows 凭据管理器，模型 API Key 可能仍保存在本机。请在它可用之后重试。"
)

DICTIONARY_STATE_UNREADY = "尚未初始化本地词库"
DICTIONARY_STATE_DOWNLOADING = "正在下载官方游戏文本数据…"
DICTIONARY_STATE_BUILDING_TERMS = "正在构建本地官方词典…"
DICTIONARY_STATE_READY_TERMS_ONLY = "本地词典已可用（知识库尚未就绪或正在后台构建）"
DICTIONARY_STATE_BUILDING_KNOWLEDGE = "正在构建知识库…"
DICTIONARY_STATE_READY = "本地词典与知识库均已就绪"
DICTIONARY_IMPORT_RETRY = "本地 Core 无法导入该词库，请检查文件后重试。"
DICTIONARY_SOURCE_RETRY = "请重试。若仍失败，请检查磁盘空间和文件夹权限。"
DICTIONARY_PEER_PREPARING = "另一个 WuwaTerm 窗口正在准备词库，完成后切回来就能用。等太久可到词库设置重新更新。"
DICTIONARY_ADOPTING = "正在接入另一个窗口已准备好的词库…"
DICTIONARY_BUSY_RETRY = "另一个 WuwaTerm 窗口正在更新词库，完成后切回来就能用。"
DICTIONARY_DIRECT_REQUIRED = "请先切换到本机直连模式。"
DICTIONARY_CORE_DISCONNECTED = "本地 Core 已断开，请在词库设置中重新连接。"
DICTIONARY_DOWNLOAD_INTERRUPTED = "下载中断，请重试。"
DICTIONARY_NETWORK_RETRY = "请检查网络或代理设置后重试。"
DICTIONARY_HTTP_RETRY = "下载服务器返回 HTTP {status}，请检查网络或稍后重试。"
DICTIONARY_VALIDATION_RETRY = "下载的数据未通过校验，请重试。"
DICTIONARY_STATE_ERROR_KEEPING_ACTIVE = "词库更新失败，已保留当前词库。{error}"
DICTIONARY_STATE_ERROR = "词库准备失败。{error}"
DICTIONARY_STATE_CANCELLED = "已取消词库准备。"

STATUS_BAR_LOCAL_DICT_UNREADY = "本地词库：未初始化"
STATUS_BAR_LOCAL_DICT_DOWNLOADING = "本地词库：下载中…"
STATUS_BAR_LOCAL_DICT_BUILDING_TERMS = "本地词库：建词典中…"
STATUS_BAR_LOCAL_DICT_TERMS_ONLY = "本地词库（仅词典）"
STATUS_BAR_LOCAL_DICT_READY = "本地词库已就绪"
STATUS_BAR_LOCAL_DICT_ERROR = "本地词库：更新失败"
STATUS_BAR_LOCAL_DICT_TOOLTIP = (
    "游戏版本：{game_version}\n"
    "词典：{terms_status} · 知识库：{knowledge_status}"
)
STATUS_BAR_LOCAL_DICT_READY_WORD = "已就绪"
STATUS_BAR_LOCAL_DICT_UNREADY_WORD = "未就绪"

SETTINGS_MODE_SECTION_TITLE = "运行模式"
SETTINGS_MEMORY_TITLE = "个人资料授权"
SETTINGS_CUSTOM_ADDRESS_HINT = "填写服务商提供的 API 地址"
SETTINGS_EDIT_MODEL_ADDRESS = "更改 API 地址"
SETTINGS_HIDE_MODEL_ADDRESS = "收起 API 地址"
SETTINGS_DIRECT_SECTION_TITLE = "翻译模型"
SETTINGS_DIRECT_LLM_KEY_STATUS_STORED = "此地址已有密钥，输入新值会替换它。"
SETTINGS_DIRECT_LLM_KEY_STATUS_MISSING = "此地址还没有保存密钥。"
SETTINGS_DIRECT_LLM_KEY_STATUS_UNKNOWN = "无法读取凭据存储；模型 API Key 状态未知。"
SETTINGS_FORGET_LLM_KEY_BUTTON = "遗忘模型 API Key"
CONFIRM_FORGET_LLM_KEY_TITLE = "遗忘模型 API Key"
CONFIRM_FORGET_LLM_KEY_MESSAGE = "要从这台计算机上删除当前模型端点已保存的 API Key 吗？"

CORE_CATEGORY = "本地词库与 Core"
CORE_TITLE = "本地 Core"
CORE_RUNNING = "正在运行"
CORE_BUILTIN = "内置版本"
CORE_NEXT = "下次启动"
CORE_OFFLINE = "未连接"
CORE_ORIGINS = {"builtin": "内置", "selected": "独立安装", "external": "外部管理", "source": "源码"}
CORE_UNMANAGED = {
    "external": "Core 由外部指定，请在外部更新。",
    "source": "源码模式使用开发环境中的 Core。",
}
CORE_MISSING_BUILTIN = "无法识别内置 Core，请检查客户端安装。"
CORE_CHECK = "检查更新"
CORE_VERSIONS = "可选版本"
CORE_BUILTIN_SUFFIX = "（内置）"
CORE_INSTALLED_SUFFIX = "（已安装）"
CORE_INSTALL = "安装所选版本"
CORE_RESTORE = "恢复内置"
CORE_ROLLBACK = "回退到 {version}"
CORE_UNCHECKED = "尚未检查更新。版本选择会立即保存，下次启动客户端时生效。"
CORE_CHECKING = "正在检查 Windows 版 Core…"
CORE_LATEST = "最新 Windows 版 Core 为 {version}。安装时校验兼容性，下次启动客户端时生效。"
CORE_NO_RELEASES = "暂未找到可选的 Windows 版 Core。"
CORE_INSTALLING = "正在下载并校验 {version}，可关闭设置继续编辑稿件。"
CORE_SAVED = "已保存选择。下次启动客户端时生效，当前稿件不受影响。"
CORE_CHECK_FAILED = "未能获取版本列表，原因未知。请稍后重试。"
CORE_CHECK_HTTP = "版本服务返回 HTTP {status}，未能获取版本列表。请稍后重试。"
CORE_CHECK_CERTIFICATE_CODE = "证书验证代码为 {code}。"
CORE_CHECK_ERRORS = {
    "certificate": "版本服务的证书验证失败。请检查系统时间和受信任的证书。",
    "tls": "未能与版本服务建立安全连接（TLS）。请检查网络或代理设置。",
    "timeout": "获取版本列表超时。请检查网络后重试。",
    "connection": "无法连接到版本服务或连接已中断。请检查网络后重试。",
    "dns": "无法解析版本服务的域名。请检查网络或 DNS 设置。",
    "truncated": "版本列表未接收完整，请重新检查更新。",
    "invalid_json": "版本服务返回的内容不是有效的 JSON，请稍后重试。",
    "not_list": "版本服务返回了 JSON，但内容不是版本列表。请稍后重试。",
}
CORE_INSTALL_FAILED = "下载或校验失败，已保留原选择。请检查网络或尝试其他版本。"
CORE_SELECT_FAILED = "无法切换到该版本，已保留原选择。请检查本地安装。"
CORE_FALLBACK = "{version} 启动验证失败，已自动回退。"
CORE_FALLBACK_UNSAVED = "{version} 启动验证失败，已自动回退；本次选择记录未能保存。"
CORE_RECORD_UNSAVED = "Core 版本选择记录未能保存，下次启动会重新校验。"

SETTINGS_DICTIONARY_SECTION_TITLE = "本地词库"
SETTINGS_DICTIONARY_DESCRIPTION = "管理本机的官方词典和知识库。导入时保留源文件。"
SETTINGS_DICTIONARY_STATUS_LABEL = "当前状态"
SETTINGS_DICTIONARY_REVISION_LABEL = "数据版本"
SETTINGS_DICTIONARY_GAME_VERSION_LABEL = "游戏版本"
SETTINGS_DICTIONARY_TERM_COUNT_LABEL = "术语条数"
SETTINGS_DICTIONARY_KNOWLEDGE_LABEL = "知识库"
DICTIONARY_RECONNECTING = "正在重新连接本地 Core…"
SETTINGS_DICTIONARY_UPDATE_BUTTON = "更新本地词库"
SETTINGS_DICTIONARY_REBUILD_BUTTON = "强制重建词库"
SETTINGS_DICTIONARY_CANCEL_UPDATE_BUTTON = "取消更新"
SETTINGS_DICTIONARY_IMPORT_BUTTON = "导入外部 terms.db…"
SETTINGS_DICTIONARY_IMPORT_TITLE = "选择本地 terms.db 词库文件"
SETTINGS_DICTIONARY_IMPORT_FILTER = "SQLite 词库文件 (*.db);;所有文件 (*)"
SETTINGS_DICTIONARY_IMPORT_SUCCESS = "已导入本地词库（修订 {revision}），源文件未被修改。"
SETTINGS_DICTIONARY_IMPORT_SUCCESS_WITH_KB = "已导入本地词库与配套知识库（修订 {revision}），源文件未被修改。"
SETTINGS_DICTIONARY_IMPORT_FAILED = "无法导入词库：{error}"

MANUSCRIPT_PREPARE_DICTIONARY = "请先准备本地词库，再翻译或检查。"
EMPTY_DIRECT_DICTIONARY_SUBTITLE = "下载官方词库即可查词。已有词库可在设置中导入。"
TOOLTIP_NEEDS_LOCAL_DICTIONARY = "请先下载或导入词库。"
ACTION_OPEN_DICTIONARY_SETTINGS = "准备或导入本地词库"


