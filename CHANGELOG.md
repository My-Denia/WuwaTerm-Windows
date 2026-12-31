# 更新记录 / Changelog

## [1.1.13](releases/1.1.13.md)

- 短句和长稿共用「翻译」页，移除重复的 `TranslateView`。新稿默认收起「资料」侧栏，打开已有审校结果或术语选择的稿件时自动展开「审校」。另两个标签为「参考」和「记忆」。窄栏下问题计数移到按钮下方，避免横向溢出。[#247](https://github.com/My-Denia/WuwaTerm-Windows/pull/247) · [#248](https://github.com/My-Denia/WuwaTerm-Windows/pull/248)
- 长稿编辑只刷新变化行，以常数时间平移后缀的 CRLF 偏移，并限制摘要缓存大小。3,200 段同机离屏测试中，30 次输入触发的 `modelReset` 从 30 次降至 0 次，刷新耗时中位数缩短约 40%。移除未使用的 `ScoreBar`。[#246](https://github.com/My-Denia/WuwaTerm-Windows/pull/246)
- 个人记忆改用 `wuwaterm-text-kernel::tm`，与 Web 1.1.16 共用 0.35 的默认选例阈值。内置 Core 1.0.22（含[知识召回修正](https://github.com/My-Denia/WuwaTerm/pull/1062)）、本地 Web 1.1.16 和原生内核 0.4.26。[#249](https://github.com/My-Denia/WuwaTerm-Windows/pull/249)

- Short passages and manuscripts share the Translation page, retiring `TranslateView`. The Review, Reference and Memory sidebar starts closed for new drafts and opens to Review for saved results or term choices. The issue count moves below the buttons to fit narrow sidebars.
- Long manuscripts update changed rows, shift CRLF suffix offsets in constant time and bound the digest cache. In the same-machine offscreen test with 3,200 paragraphs, `modelReset` fell from 30/30 keystrokes to 0/30 and median refresh time fell about 40%. The unused `ScoreBar` was removed.
- Personal memory uses `wuwaterm-text-kernel::tm` with the same default example threshold of 0.35 as Web. The bundle includes Core 1.0.22 with the phrase retrieval fix, local Web 1.1.16 and native kernel 0.4.26.

[早期版本 / Earlier releases](releases/)
