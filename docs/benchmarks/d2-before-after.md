# WuwaTerm-Windows D2（`row_id` + 代理过滤 + 增量更新）同口径 500 / 1000 / 2000 段性能对比报告

本报告记录 D1 + D2（PR #74 `684bd8b` + PR #75 `118fd9f`：稳定 `row_id`、`ReviewFilterProxyModel` 代理过滤、`ReviewListModel.apply_rows` 增量更新与滚动锚点保持）合入前后，在 **500 / 1000 / 2000 段** 三个档位下的同口径离线性能复测与瓶颈归因，并给出是否启动 D3 的数据依据。

## 测试环境与测量口径

| 项目 | 值 |
| --- | --- |
| 对照前基线（D2 之前） | `bd239c741e123a4641f2bffe9f0a580bc3859658`（`bd239c7`，PR #69 合并后 `main`） |
| 对照后版本（D2 之后 / `HEAD`） | `4fa0e7f44c7741f90de19925e67a61ff63c3dd71`（`4fa0e7f`，包含 D1 `684bd8b`、D2 `118fd9f` 与 #76 文档更新） |
| 运行环境 | WSL2 Linux `x86_64`（32 逻辑核），Python 3.12.3，PySide6 6.12.0，`QT_QPA_PLATFORM=offscreen` |
| 隔离与采样口径 | 独立临时配置目录（`APPDATA`/`LOCALAPPDATA`/`XDG_*`）、内存 `KeyringBackend`、零网络请求（`ApiClient(None)`）；冷启动与各档位 OS RSS / `VmHWM` 均在未启动 `tracemalloc` 的独立子进程测得，`tracemalloc` 峰值在另一独立子进程测得；冷启动 `cold-samples=5`，列表/滚动/增量/恢复/档位内存 `samples=3`，打字延迟 `keystrokes=30`，滚动 `scroll-steps=25` |
| 固定测试数据 | `_build_large_manuscript(N)` 与 `_build_populated_long_payload(N, check_limits=False)`：500 段（242,408 源字 / 534,408 译字，1,000 条发现）、1000 段（484,918 源字 / 1,068,918 译字，2,000 条发现）、2000 段（970,918 源字 / 2,138,918 译字，4,000 条发现），每段固定 2 条术语发现（`共鸣者` `verified_constraint`；`声骸` 在奇偶段交替为 `confirmed_conflict` / `needs_review`），形成 2 个术语分组（`term_groups` 共 `2*N + 2` 行） |
| 兼容旧版说明 | `bd239c7` 不含 `ReviewListModel.apply_rows` 与 `ReviewRow.row_id`：跨版本适配层对 `bd239c7` 自动回落到旧版实际刷新路径（`ModelListView.set_rows` + `_refresh_term_lists` 中的 `term_groups.set_rows` 与 `findings.setRowHidden`），同一业务动作在两个版本间保持完全同口径对比 |

> 注：本测试在 Linux `offscreen` 平台下测量 Python 逻辑、Qt Model/View 信号与布局、以及软件光栅化绘制链路；Windows 原生 DirectWrite / DWM 合成与真实窗口帧率仍以 Windows 桌面实测为准。

## 冷启动、空闲内存与草稿恢复基线

| 指标 | `bd239c7` (P50 / P95) | `4fa0e7f` (P50 / P95) | P50 变化 | CPU 时间 (P50) & CPU/墙钟比 |
| --- | ---: | ---: | ---: | ---: |
| 冷启动耗时 (`cold_start_ms`) | 373.41 / 480.27 ms | 438.93 / 654.12 ms | +17.55% | 387.26 → 459.47 ms（比值 1.037 → 1.047） |
| 主窗口构造 (`window_construct_ms`) | 197.82 / 209.98 ms | 245.76 / 398.82 ms | +24.23% | — |
| 空闲常驻 / 峰值 RSS（无 `tracemalloc`） | 115.41 / 115.41 MiB (P95 116.46) | 115.59 / 115.59 MiB (P95 116.75) | +0.16% | `tracemalloc` 峰值 31.76 → 31.88 MiB |
| 500 段 v5 草稿恢复总耗时 (`1900.38 KiB`) | 418.55 / 688.34 ms | 407.66 / 699.45 ms | -2.60% | 反序列化 20.53 → 21.61 ms；恢复工作台 397.57 → 386.54 ms |

## 500 / 1000 / 2000 段分档核心性能对比

### 1. 列表加载、视图过滤与控件基准

| 档位 | 指标 | `bd239c7` P50 / P95 | `4fa0e7f` P50 / P95 | P50 变化 | CPU 时间 (P50) & 比值 |
| --- | --- | ---: | ---: | ---: | --- |
| **500 段** | 分段列表加载 (`segment_list_load_ms`) | 170.71 / 230.63 ms | 170.57 / 212.91 ms | -0.08% | 180.85 → 181.17 ms (1.060 → 1.062) |
| | 逐段术语报告加载 (`term_report_load_ms`) | 152.79 / 155.22 ms | 160.19 / 162.46 ms | +4.84% | 161.91 → 168.73 ms (1.060 → 1.062) |
| | 视图 4 态过滤周期 (`view_filter_cycle_ms`) | 596.26 / 600.03 ms | 623.02 / 642.63 ms | +4.49% | 628.76 → 661.71 ms (1.060 → 1.062) |
| | 纯控件批量装载 (`widget_bulk_load_ms`) | 10.04 / 10.27 ms | 10.10 / 10.85 ms | +0.62% | — |
| | 纯控件 3 态过滤 (`widget_filter_cycle_ms`) | 15.22 / 16.64 ms | 18.69 / 20.52 ms | +22.77% | — |
| **1000 段** | 分段列表加载 (`segment_list_load_ms`) | 334.51 / 509.11 ms | 340.63 / 489.26 ms | +1.83% | 350.44 → 359.71 ms (1.048 → 1.062) |
| | 逐段术语报告加载 (`term_report_load_ms`) | 587.12 / 592.51 ms | 574.90 / 599.17 ms | -2.08% | 615.22 → 610.59 ms (1.048 → 1.062) |
| | 视图 4 态过滤周期 (`view_filter_cycle_ms`) | 1896.90 / 1914.73 ms | 1857.13 / 1896.15 ms | -2.10% | 1982.21 → 1961.74 ms (1.048 → 1.061) |
| | 纯控件批量装载 (`widget_bulk_load_ms`) | 20.28 / 25.46 ms | 20.49 / 21.33 ms | +1.03% | — |
| | 纯控件 3 态过滤 (`widget_filter_cycle_ms`) | 28.87 / 28.94 ms | 35.70 / 37.03 ms | +23.67% | — |
| **2000 段** | 分段列表加载 (`segment_list_load_ms`) | 1000.71 / 1037.88 ms | 1048.15 / 1056.79 ms | +4.74% | 1028.44 → 1081.29 ms (1.034 → 1.038) |
| | 逐段术语报告加载 (`term_report_load_ms`) | 1097.16 / 1119.38 ms | 1138.69 / 1146.83 ms | +3.79% | 1139.25 → 1170.11 ms (1.038 → 1.038) |
| | 视图 4 态过滤周期 (`view_filter_cycle_ms`) | 6109.58 / 6312.34 ms | 6475.16 / 6480.70 ms | +5.98% | 6407.85 → 6515.60 ms (1.050 → 1.035) |
| | 纯控件批量装载 (`widget_bulk_load_ms`) | 40.90 / 41.36 ms | 41.71 / 42.66 ms | +1.98% | — |
| | 纯控件 3 态过滤 (`widget_filter_cycle_ms`) | 53.41 / 56.12 ms | 67.90 / 70.15 ms | +27.12% | — |

### 2. 输入按键延迟（30 次 `QTest.keyClick` + 状态同步）

| 档位（源字 / 译字） | 指标 | `bd239c7` P50 / P95 | `4fa0e7f` P50 / P95 | P50 / P95 变化 | 合成 CPU (P50) & 比值 |
| --- | --- | ---: | ---: | ---: | ---: |
| **500 段** (242k / 534k) | 按键派发 (`keystroke_dispatch_ms`) | 139.05 / 150.10 ms | 136.93 / 163.94 ms | -1.53% / +9.22% | — |
| | 状态同步 (`state_sync_ms`) | 102.62 / 120.85 ms | 103.08 / 127.66 ms | +0.45% / +5.64% | — |
| | **合成总延迟 (`combined_ms`)** | **244.23 / 262.74 ms** | **242.67 / 280.14 ms** | -0.64% / +6.62% | 250.38 → 254.36 ms (1.036 → 1.048) |
| **1000 段** (485k / 1069k) | 按键派发 (`keystroke_dispatch_ms`) | 266.33 / 290.30 ms | 278.48 / 330.55 ms | +4.56% / +13.86% | — |
| | 状态同步 (`state_sync_ms`) | 195.02 / 227.77 ms | 203.31 / 291.54 ms | +4.25% / +27.99% | — |
| | **合成总延迟 (`combined_ms`)** | **463.49 / 488.70 ms** | **481.12 / 618.19 ms** | +3.80% / +26.50% | 484.23 → 496.55 ms (1.054 → 1.032) |
| **2000 段** (971k / 2139k) | 按键派发 (`keystroke_dispatch_ms`) | 544.17 / 610.07 ms | 579.85 / 703.70 ms | +6.56% / +15.35% | — |
| | 状态同步 (`state_sync_ms`) | 400.57 / 474.60 ms | 417.70 / 559.03 ms | +4.28% / +17.79% | — |
| | **合成总延迟 (`combined_ms`)** | **944.74 / 1039.78 ms** | **1008.99 / 1139.23 ms** | +6.80% / +9.56% | 985.70 → 1041.55 ms (1.038 → 1.043) |

### 3. 滚动性能（25 步视口滚动渲染 + 5 次跨段跳转 + 宽度变更重排）

| 档位 | 指标 | `bd239c7` P50 / P95 | `4fa0e7f` P50 / P95 | P50 变化 | 总 CPU (P50) & 比值 |
| --- | --- | ---: | ---: | ---: | ---: |
| **500 行** | 25 步视口滚动渲染 | 45.26 / 49.21 ms | 41.96 / 43.80 ms | -7.28% | 80.53 → 75.67 ms (1.050 → 1.038) |
| | 5 次跨段跳转 (`scrollToItem`) | 2.99 / 3.04 ms | 3.22 / 3.89 ms | +7.41% | — |
| | 宽度变更重排 (`320 ↔ 380 px`) | 29.13 / 29.22 ms | 26.42 / 28.28 ms | -9.29% | — |
| **1000 行** | 25 步视口滚动渲染 | 46.05 / 48.35 ms | 45.35 / 45.40 ms | -1.51% | 105.89 → 102.79 ms (1.050 → 1.038) |
| | 5 次跨段跳转 (`scrollToItem`) | 2.74 / 3.31 ms | 2.52 / 3.11 ms | -8.20% | — |
| | 宽度变更重排 (`320 ↔ 380 px`) | 52.24 / 52.43 ms | 51.11 / 51.64 ms | -2.18% | — |
| **2000 行** | 25 步视口滚动渲染 | 43.24 / 43.50 ms | 45.88 / 46.19 ms | +6.10% | 148.11 → 149.97 ms (1.050 → 1.038) |
| | 5 次跨段跳转 (`scrollToItem`) | 2.83 / 2.94 ms | 2.62 / 2.66 ms | -7.45% | — |
| | 宽度变更重排 (`320 ↔ 380 px`) | 95.23 / 96.37 ms | 96.38 / 97.29 ms | +1.21% | — |

### 4. 分档峰值内存（独立无 `tracemalloc` 子进程 RSS / `VmHWM` + 独立 `tracemalloc` 峰值）

| 档位 | 指标 | `bd239c7` P50 | `4fa0e7f` P50 | 变化 | 工作负载 CPU/墙钟比 |
| --- | --- | ---: | ---: | ---: | ---: |
| **500 段** | 稳态 `VmRSS` / 峰值 `VmHWM` | 167.99 / 167.99 MiB | 168.12 / 168.12 MiB | +0.08% / +0.08% | 1.002 → 1.047 |
| | Python `tracemalloc` 峰值 | 72.42 MiB | 72.95 MiB | +0.73% | — |
| **1000 段** | 稳态 `VmRSS` / 峰值 `VmHWM` | 208.98 / 208.98 MiB | 209.04 / 209.04 MiB | +0.03% / +0.03% | 1.051 → 1.003 |
| | Python `tracemalloc` 峰值 | 115.36 MiB | 116.33 MiB | +0.84% | — |
| **2000 段** | 稳态 `VmRSS` / 峰值 `VmHWM` | 300.01 / 312.58 MiB | 299.89 / 315.29 MiB | -0.04% / +0.87% | 1.033 → 1.055 |
| | Python `tracemalloc` 峰值 | 200.66 MiB | 202.48 MiB | +0.91% | — |

### 5. D2 增量更新专属用例（耗时、CPU 与 Qt 模型信号触及范围）

| 档位 | 用例 | `bd239c7` 墙钟 P50 / P95 | `4fa0e7f` 墙钟 P50 / P95 | 墙钟 P50 变化 | `bd239c7` 源模型信号范围 | `4fa0e7f` 源模型信号范围（`findings` / `term_groups` 或 `widget`） |
| --- | --- | ---: | ---: | ---: | --- | --- |
| **500 段** | 修改 1 段 findings (`view_update_1_segment`) | 89.61 / 91.24 ms | 94.85 / 97.55 ms | +5.84% | `modelReset=1` (`1000/1000`, 100%) | `modelReset=0`; `dataChanged=1/1000` (0.10%) / `1/1002` (0.10%) |
| (`1000` 发现) | 修改 5 段 findings (`view_update_5_segments`) | 90.49 / 301.24 ms | 92.08 / 101.10 ms | +1.77% | `modelReset=1` (`1000/1000`, 100%) | `modelReset=0`; `dataChanged=5/1000` (0.50%) / `5/1002` (0.50%) |
| | 增删 5 段 findings (`view_add_remove_5_segments`) | 88.29 / 91.22 ms | 95.26 / 100.10 ms | +7.89% | `modelReset=1` (`1001/1001`, 100%) | `modelReset=0`; `ins=3, rm=2, chg=996` (100.0%) / `ins=4, rm=2, chg=997` (99.90%) |
| | 视图 4 态切筛选 (`view_filter_switch`) | 348.22 / 366.70 ms | 368.04 / 369.31 ms | +5.69% | `groups modelReset=4` (`1002/1002`) | `findings` & `groups`: `modelReset=0`, 源行变更 `0/1000` & `0/1002` (0.00%) |
| | 纯控件 `apply_rows` 改 1 行 (`widget_apply_1_row`) | 11.90 / 23.38 ms | 11.13 / 30.77 ms | -6.42% | `modelReset=1` (`1000/1000`, 100%) | `modelReset=0`; `dataChanged=1/1000` (0.10%) |
| | 纯控件 `apply_rows` 5 处增删改 (`widget_apply_5_edits`) | 10.96 / 11.51 ms | 11.71 / 14.09 ms | +6.87% | `modelReset=1` (`1001/1001`, 100%) | `modelReset=0`; `ins=2, rm=1, chg=2` → `5/1001` (0.50%) |
| | 纯控件 3 态切筛选 (`widget_filter_switch`) | 17.84 / 18.22 ms | 17.16 / 19.34 ms | -3.81% | `modelReset=0` | `modelReset=0` (`0/1000`, 0.00%) |
| **1000 段** | 修改 1 段 findings (`view_update_1_segment`) | 172.05 / 408.28 ms | 208.65 / 416.36 ms | +21.27% | `modelReset=1` (`2000/2000`, 100%) | `modelReset=0`; `dataChanged=1/2000` (0.05%) / `1/2002` (0.05%) |
| (`2000` 发现) | 修改 5 段 findings (`view_update_5_segments`) | 194.58 / 426.29 ms | 189.21 / 192.62 ms | -2.76% | `modelReset=1` (`2000/2000`, 100%) | `modelReset=0`; `dataChanged=5/2000` (0.25%) / `5/2002` (0.25%) |
| | 增删 5 段 findings (`view_add_remove_5_segments`) | 186.54 / 433.27 ms | 192.29 / 199.55 ms | +3.08% | `modelReset=1` (`2001/2001`, 100%) | `modelReset=0`; `ins=3, rm=2, chg=1996` (100.0%) / `ins=4, rm=2, chg=1997` (99.95%) |
| | 视图 4 态切筛选 (`view_filter_switch`) | 715.60 / 738.76 ms | 702.63 / 709.30 ms | -1.81% | `groups modelReset=4` (`2002/2002`) | `findings` & `groups`: `modelReset=0`, 源行变更 `0/2000` & `0/2002` (0.00%) |
| | 纯控件 `apply_rows` 改 1 行 (`widget_apply_1_row`) | 20.89 / 45.73 ms | 23.35 / 57.81 ms | +11.74% | `modelReset=1` (`2000/2000`, 100%) | `modelReset=0`; `dataChanged=1/2000` (0.05%) |
| | 纯控件 `apply_rows` 5 处增删改 (`widget_apply_5_edits`) | 30.29 / 260.20 ms | 23.87 / 25.05 ms | -21.17% | `modelReset=1` (`2001/2001`, 100%) | `modelReset=0`; `ins=2, rm=1, chg=2` → `5/2001` (0.25%) |
| | 纯控件 3 态切筛选 (`widget_filter_switch`) | 37.95 / 42.06 ms | 36.17 / 36.26 ms | -4.70% | `modelReset=0` | `modelReset=0` (`0/2000`, 0.00%) |
| **2000 段** | 修改 1 段 findings (`view_update_1_segment`) | 382.42 / 638.30 ms | 390.11 / 648.85 ms | +2.01% | `modelReset=1` (`4000/4000`, 100%) | `modelReset=0`; `dataChanged=1/4000` (0.03%) / `1/4002` (0.03%) |
| (`4000` 发现) | 修改 5 段 findings (`view_update_5_segments`) | 379.82 / 617.80 ms | 367.80 / 646.23 ms | -3.16% | `modelReset=1` (`4000/4000`, 100%) | `modelReset=0`; `dataChanged=5/4000` (0.12%) / `5/4002` (0.12%) |
| | 增删 5 段 findings (`view_add_remove_5_segments`) | 363.94 / 365.62 ms | 394.85 / 644.45 ms | +8.49% | `modelReset=1` (`4001/4001`, 100%) | `modelReset=0`; `ins=3, rm=2, chg=3996` (100.0%) / `ins=4, rm=2, chg=3997` (99.98%) |
| | 视图 4 态切筛选 (`view_filter_switch`) | 1378.01 / 1386.15 ms | 1414.71 / 1423.72 ms | +2.66% | `groups modelReset=4` (`4002/4002`) | `findings` & `groups`: `modelReset=0`, 源行变更 `0/4000` & `0/4002` (0.00%) |
| | 纯控件 `apply_rows` 改 1 行 (`widget_apply_1_row`) | 42.23 / 350.32 ms | 41.38 / 126.38 ms | -2.02% | `modelReset=1` (`4000/4000`, 100%) | `modelReset=0`; `dataChanged=1/4000` (0.03%) |
| | 纯控件 `apply_rows` 5 处增删改 (`widget_apply_5_edits`) | 38.88 / 39.10 ms | 41.08 / 41.60 ms | +5.67% | `modelReset=1` (`4001/4001`, 100%) | `modelReset=0`; `ins=2, rm=1, chg=2` → `5/4001` (0.12%) |
| | 纯控件 3 态切筛选 (`widget_filter_switch`) | 60.85 / 61.56 ms | 63.18 / 64.18 ms | +3.82% | `modelReset=0` | `modelReset=0` (`0/4000`, 0.00%) |

> 注：完整进程内套件（打字 + 列表刷新 + 滚动 + 增量更新 + 草稿恢复）总 CPU / 墙钟时间为：`bd239c7` `123,513.79 ms / 118,842.83 ms`（比值 `1.0393`），`4fa0e7f` `126,878.59 ms / 122,360.63 ms`（比值 `1.0369`）。`time.process_time()` 统计进程内全部线程的用户态与内核态 CPU 时间，在 Linux/WSL2 下多线程 Qt 进程跑满主线程时 CPU/墙钟比略高于 `1.0` 属正常现象。

## 瓶颈归因与「是否启动 D3」的数据结论

### 一、D2 已验证达成的结构目标
1. **彻底消除修改与筛选切换的整表 `modelReset`**：在 500 / 1000 / 2000 段修改 1 段或 5 段 findings 时，`findings` 与 `term_groups` 的 `source_model` 均保持 `modelReset = 0`，Qt 通知范围从 `100%` 整表重置降为精确的 `dataChanged = 1` 或 `5` 行（2000 段下仅触及 **0.03% / 0.12%**）；切换筛选时 `term_groups` 也从 `4` 次整表重建降为 `0` 次源模型改动。
2. **列表滚动画布与内存基线保持健康**：2000 行下 25 步视口滚动仅 **45.88 ms**（P95 **46.19 ms**），5 次跳转 **2.62 ms**；500 / 1000 / 2000 段稳态 RSS 为 **168.12 / 209.04 / 299.89 MiB**（相对 `bd239c7` 波动 < 0.9%）。

### 二、尚未满足流畅门槛的三大量化瓶颈（均位于 Python / 视图协调层而非 Qt 底层绘制）
1. **单段更新大部分耗时仍滞留在全量重算与双列表重建**：
   - 在 2000 段仅修改 1 段 findings 时，端到端 `ManuscriptView._show_segment_term_report()` 耗时 **390.11 ms**（P95 **648.85 ms**）；作为参照，单列表 4,000 行纯控件 `widget_apply_1_row`（含 `ReviewRow` 构造与 `apply_rows`）仅 **41.38 ms**（即使按 `findings` + `term_groups` 两个列表粗估约 ~83 ms，仍只占约两成），其余主要耗时落在全量遍历 `records`、`sr.group_term_occurrences(...)`、重建 `4,000` 个 `finding_rows` 与 `4,002` 个 `group_rows` 及双列表 `apply_rows` 全量比对；CPU/墙钟比 `1.008–1.039` 说明主线程全程受 CPU 阻塞（非 I/O 等待）。
   - 此外，增删 findings（`view_add_remove_5_segments`）虽避免了 `modelReset`，但由于 `ReviewRow.user_data` 仍携带位置相关的 `index` / `finding_index`，前置插入或删除会引发后续所有行 `user_data` 偏移，导致 `dataChanged` 退化为 **99.98%–100.00%**（`3996 / 4001` 行）。
2. **`ManuscriptView` 切筛选耗时远高于底层 Proxy（视图协调与编辑器联动开销占主导）**：
   - 在 2000 段下，纯 `ModelListView.set_filter_key` 3 次切换仅 **63.18 ms**（平均 ~21 ms/次）；而 `ManuscriptView` 4 次切换在新建视图首次冷态下高达 **6,475.16 ms**（`view_filter_cycle_ms`）、在已预热视图下仍需 **1,414.71 ms**（`view_filter_switch`）。两者差距表明耗时主要落在 `ManuscriptView` 视图协调与联动路径（含双列表代理切换、`_select_finding` 对百万字编辑器的 `select_raw_span` 定位以及大分组行高/布局重算），需在 D3 前对切筛选路径做函数级采样定位；另外 `CachedRowDelegate._MAX_SIZE_CACHE = 4096` 在 2000 段（4002 行）尚未溢出，但已逼近上限（超过 2048 段将触发整缓存清空）。
3. **打字延迟随段数呈线性 O(N) 恶化，1000–2000 段已超出流畅交互上限**：
   - 500 → 1000 → 2000 段按键派发 P50 从 **136.93 ms → 278.48 ms → 579.85 ms**（P95 **703.70 ms**），合成延迟 P50 从 **242.67 ms → 481.12 ms → 1008.99 ms**（P95 **1139.23 ms**），CPU/墙钟比全程 `1.032–1.048`。其中 `keystroke_dispatch_ms`（2000 段达 **579.85 ms**，占合成延迟约 **57.5%**）发生在 `_refresh_derived()` 之前，与每次按键后的全量 `pair_segments` 及 `segment_list.set_rows` 重建叠加后均已显著突破 `< 50 ms`（可感知卡顿）与 `< 100 ms`（打字掉帧）门槛，需在 D3 一并纳入排查。

### 三、结论：**建议按数据结论启动 D3**

- **判断依据**：D2 已成功把 Qt Model/View 层的瓶颈压低到纯控件 `11–68 ms`、滚动 `42–46 ms`，但端到端业务路径（单段更新 `95–390 ms`、切筛选 `1.41–6.48 s`、打字 `243–1009 ms`）仍远未达到 1000–2000 段流畅门槛，主要耗时明确落在视图与 Python 侧全量重算、位置耦合索引与大文档编辑器联动上，继续微调 Qt delegate 无法消除这些主因。
- **D3 聚焦方向建议**（按实测占比排序）：
  1. 打破 `ManuscriptView._show_segment_term_report()` 与 `group_term_occurrences` 的全量重算，改为按变更段增量聚合，并移除 `ReviewRow.user_data` 对绝对下标的强耦合（避免增删导致下游 99.9% `dataChanged`）；
  2. 对 `ManuscriptView` 切筛选路径（`_refresh_term_lists` / `_select_finding` / `term_groups` 与 `findings` 代理布局及大文本 `select_raw_span`）做细粒度剖析并消除主耗时，同时按需放宽或改为 LRU 淘汰 `CachedRowDelegate._MAX_SIZE_CACHE` 以覆盖 > 2000 段规模；
  3. 针对打字路径（`_refresh_derived` / `segment_list.set_rows` / `pair_segments` 局部增量刷新）做分块或增量更新，将 1000–2000 段单键延迟压低到可流畅输入的量级。

## 后续基准

D3（`_paragraph_ranges` / `user_data` 位置耦合 / 切筛选与打字路径的定向修复）在 500 / 1000 / 2000 段下的同口径复测见 [docs/benchmarks/d3-before-after.md](d3-before-after.md)。

## 复现命令

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/compare_perf_revisions.py \
  --before-ref bd239c7 --after-ref HEAD \
  --sizes 500,1000,2000 --samples 3 --cold-samples 5 --keystrokes 30 --items 1000 --scroll-steps 25 --json
```
