# Codex Token Dashboard

## 1.13.5 桌面端单实例唤醒与窗口恢复修复

- **修复关闭驻留后台后再次点击程序重复打开新窗口**。为桌面客户端加入单实例互斥锁与本地回环认证唤醒机制（Windows 使用内核互斥量，macOS/POSIX 使用文件锁，仅绑定 `127.0.0.1` 随机端口并校验每实例随机令牌）。当面板已关闭驻留系统托盘、最小化或被其他窗口遮挡时，再次点击桌面图标或启动程序会直接唤醒并前置已有面板，不再启动第二个实例；若 WebView2 已进入托盘休眠，唤醒时自动重建页面。
- **修复窗口前置与最大化状态保留**。Windows 唤醒已有实例时先通过 `AllowSetForegroundWindow` 移交前台焦点权限，并以 `SW_RESTORE` 恢复最小化窗口，保留原有最大化状态；开机自启（`--autostart`）二次触发保持后台静默，若窗口尚未展示前用户手动点击启动则取消初始隐藏。
- **支持 macOS 点击程序坞/应用图标恢复隐藏窗口**。接入 `applicationShouldHandleReopen:hasVisibleWindows:` 代理回调，在窗口隐藏到顶部状态栏后点击 Dock、访达或聚焦搜索图标可直接恢复主面板。

## 1.13.4 在线参考价同步修复与日志同步加速

- **修复在线参考价拉取预览失败**。修复 `web/analytics.js` 中 9 处引用未定义 `intFmt` 导致的 `ReferenceError`，统一替换为 `nf.format`，恢复 `models.dev` 与 `modelinfo.dev` 的预览、确认应用及状态展示；新增前端回归测试覆盖同步全流程。
- **大幅提升日志同步速度**。针对 Codex 会话中占绝大多数体积的非 `message` 类 `response_item` 大行（如 `custom_tool_call_output`、`reasoning`、工具调用与输出）增加字节级元数据快速提取，避免整行 UTF-8 解码与完整 JSON 解析；同时优化读取块大小（1 MB）、跨块缓冲、并发度（上限 6 线程）、无变更路径前缀判断（跳过重复 NTFS `resolve()`）与空事务/GC 节流。
  - 实测（77 个 jsonl / 925.66 MB，2,592 条记录与原解析器 100% 一致）：全量强制同步从约 `13.0s` 降至约 `4.2s`（本机打包版实测 `2.6s`），无变更增量同步从 `266ms` 降至 `16.6ms`。
- **优化自动同步调度**。检测到日志尾部仍在写入（`incomplete_files > 0`）时缩短重试间隔至最多 `3s` 以便及时补齐；连续失败 2 次及以上时指数退避（上限 `300s`），恢复后立即清零；新增非阻塞增量触发接口 `POST /api/scan/check`（`202 Accepted`，带 5s 冷却与并发合并），保留手动强制同步及前端轮询契约不变。

## 1.13.3 反重力吞吐估算与速度显示

本次正式版合并 1.13.2 和 1.13.3 的更新。

- **恢复 Antigravity 速度估算**。缺少直接计时时，按相邻两次模型响应之间的完整工具周期估算吞吐。该数值包含工具执行和等待时间。记录不完整或中途有用户输入时显示 —。
- **统一速度格式**。所有数据源的请求列表、详情和汇总直接显示数值与单位，例如 `52.1 tok/s`。悬停可查看计时说明。

## 1.13.2 Antigravity 吞吐估算

缺少直接计时时，以连续两次模型响应之间的完整工具周期估算吞吐，包含工具执行与等待时间。记录不完整时显示 —。

## 1.13.1 请求速度修正

Antigravity 仅使用明确的生成耗时或请求计时。请求均速标注 ≈，只有工具事件时显示 —，历史记录同步生效。

## 1.13.0 托盘实时用量面板与内存优化

- **从托盘查看用量**。在「数据管理 → 系统托盘、开机自启与内存」开启关闭窗口时最小化到系统托盘。单击托盘图标即可查看今日、近 7 天、近 30 天或全部记录，切换 Token、请求数和费用趋势，并查看来源和主要模型。Windows 上双击图标可直接打开主窗口。
- **Windows 托盘深度休眠**。隐藏到托盘约 1.5 秒后释放 WebView2 控件，后台继续统计用量。重新打开时自动重建页面。快速唤醒会取消待执行的休眠任务，退出时若临时目录被占用，程序会在关闭阶段重试清理。
- **按需加载明细**。切换页面时释放离屏图表和明细数据。后台扫描或筛选条件变化后，重新打开请求、会话和任务页会按当前条件刷新。
- **查看与释放内存**。在数据管理中查看后端进程的工作集和专用内存，点击「立即释放内存」清理空闲数据库连接及缓存。有效的在线定价同步预览会保留。

Windows 11 x64 单机测试使用约 13.3 MB 的用量数据库。与 1.12.0 相比，隐藏到托盘后整棵进程树的专用内存从约 526 MB 降至 79 MB，下降约 85%。此数据包含 WebView2 子进程，实际占用随运行环境和数据量变化。

## 1.12.0 在线模型定价同步、系统托盘与开机自启

### 在线拉取模型定价（models.dev / modelinfo.dev）

- **双公开数据源一键拉取与预览**：在「价格与数据 → 价格规则」的「在线参考价同步」区域中，可选择 `models.dev`（`https://models.dev/api.json`，含长上下文阶梯价与主流厂商去重）或 `modelinfo.dev`（`https://modelinfo.dev/v1/models`，优先采用 USD 百万 Token 单价）拉取最新公开参考价，应用前会展示可补齐的本机未计价模型、新增/变更数量与单价对照表。
- **自定义规则始终优先**：同步的在线参考价保存在本机数据库，绝不覆盖用户自定义价格规则，也不改动已冻结的历史费用；默认保留内置特例价（如 DeepSeek 峰谷与 Gemini 缓存写入生效日），也支持按需勾选同时更新内置参考价或随时「恢复内置默认」。同步完成后可配合「仅补算未计价」一键回填历史缺价记录。

### 系统托盘与开机自启

- **最小化到系统托盘**：在侧栏「数据管理 → 系统托盘与开机自启」中可开启「关闭窗口时最小化到系统托盘」（复用 Windows WinForms / macOS AppKit 原生托盘，无额外第三方依赖）。托盘悬停提示与托盘菜单实时显示「今日 Token / 今日预估费用 / 今日缓存命中率」，支持点击唤起主窗口、立即刷新数据与退出应用。
- **跨平台开机自启**：支持 Windows（当前用户注册表启动项）与 macOS（`~/Library/LaunchAgents`）一键开关开机自启；同时开启托盘时自动以 `--autostart` 静默驻留托盘。

## 1.11.1 排除 Antigravity 上下文压缩记录

- **不再统计 Antigravity 压缩上下文记录**：扫描 Antigravity 会话日志时，自动跳过上下文压缩产生的系统检查点记录（`type: "CHECKPOINT"` 及 `source: "SYSTEM"` 的 `# Resuming from a compaction` 记录，覆盖手动 `/compact` 与自动压缩），避免无模型名的压缩检查点以 `unknown` 模型计入总用量与未计价告警。
- **升级自动清理历史压缩记录**：递增 Antigravity 解析版本号，升级后自动重扫一次本机 Antigravity 日志，精准移除旧数据库中已入库并留存的历史压缩检查点记录，不影响正常模型请求与已删日志的历史留存。

## 1.11.0 技能库自定义保存位置、GitHub 账号绑定与请求优化

### 技能库自定义保存位置

在「数据设置 → 技能库保存位置」（或「技能管理 → 统一库 → 查看目录 → 更改技能库保存位置」）中，可将统一技能库、版本历史、备份和翻译缓存迁至自定义目录（支持与历史数据库共用同一目录，如 `F:\Token统计面板\数据`）。迁移时会校验 SQLite 完整性、更新目录标识并自动切换已验证的目录联接（Junction），任意步骤失败自动回滚；应用启动配置（`preferences.json` 等）仍保留在原处。

### GitHub 账号绑定（OAuth Device Flow）

点击技能管理右上角的「绑定 GitHub」，通过 GitHub 官方设备码授权绑定账号（仅申请公开只读身份，不获取任何仓库读写权限）。绑定后 GitHub API 配额由匿名 **60 次/小时**（按出口 IP 共享）提升至 **5,000 次/小时**（按账号独立计算），并支持在弹窗中查看实时剩余配额与重置时间。访问令牌在 Windows 上使用系统 DPAPI 加密保存于本机，且仅发送至 `api.github.com`，不会随重定向、备份或技能数据泄露。

### 检查更新与技能市场优化

- **ETag 条件请求（304 免配额）**：缓存 `api.github.com` 响应的 `ETag`，下次检查带上 `If-None-Match`；未变更时直接复用缓存，不扣减配额。
- **跳过重复下载压缩包**：检查统一库 GitHub 技能更新时，若远端分支 HEAD 提交 SHA 与已记录提交一致，跳过下载 ZIP 压缩包，仅核对本地文件是否被修改。
- **技能市场与错误提示**：市场默认切换为「总榜」，避免被 `skills.sh` 热门榜异常条目刷空；细化限流、网络超时和远端数据异常的中文提示。

### Antigravity 项目工作空间与图标切换栏

- **Antigravity 工作空间按项目拆解**：自动只读解析 Antigravity 的 `conversation_summaries.db` 与工具操作路径，按实际项目子目录归类工作空间（写操作优先、跳过通配符目录），子代理会话自动继承父会话项目；版本升级后会自动重扫一次 Antigravity 日志。
- **CC Switch 风格数据源图标切换栏**：全局筛选栏中的「数据源」改为点击图标直接切换（全部 / Codex / Hermes / Antigravity），窄屏自动折叠未选中项文字。

## 1.10.4 界面精简、模型用量布局与 Gemini 计价

本次正式版包含 1.10.2 至 1.10.4 的全部更新。

### Gemini 计价

参考 [CC Switch 的模型归并规则](https://github.com/farion1231/cc-switch/blob/0b7e5cba55721ff6728a46364652ffada203565b/src-tauri/src/services/usage_stats.rs#L3288-L3312)，将 Antigravity 的 Gemini Helium、Gemini 4 Hydrogen 已知推理档位和 tiered 变体归入基础模型。原始型号和已有自定义规则保留。未识别的型号仍显示为未计价。

按 [Google 全球标准 API 参考价](https://cloud.google.com/model-garden/pricing) 估算。每百万 Token 普通输入 1.50 美元、缓存读取 0.075 美元、输出 7.50 美元，三项分别计费。仅对明确记录的缓存写入，自 2027 年 1 月 12 日 UTC 起按每百万 1.875 美元估算。历史缺价可在「价格与数据」中选择「仅补算未计价」。

### 1.10.3 模型用量布局

总览的「模型用量」随模块宽度自动切换为每行 1 至 3 个模型。宽屏下有 4 个模型时按两行两列排列。

### 1.10.2 界面文字精简

总览、趋势和用量明细减少重复说明，保留计价覆盖率、统计范围和缺失数据提示。技能矩阵直接用开关表示启停，已启用项标明链接或副本。统一库和各工具的完整路径可在“查看目录”中查看。计费、同步和历史数据处理逻辑不变。

## 1.10.1 跨工具技能管理、CC Switch 迁移与缺价补算

打开 **技能管理 → 统一库**。每行是一项技能，每一列对应一个工具。Codex、Hermes 和 Antigravity 原有工作区继续独立使用，统一库也能向 Claude Code、Gemini CLI 和 OpenCode 的本机全局技能目录分发。新增的三个目标只涉及技能文件。

1. 在 **查看目录** 核对路径。可从本机扫描结果、原有技能库、CC Switch、文件夹、压缩包、GitHub 或市场预览导入。若没有显示 CC Switch 入口，在 **导入技能 → 本地目录** 选择包含各技能的实际目录。确认导入只在看板中创建副本。
2. 点击矩阵开关直接启停，或勾选多行后使用 **批量管理**。自动启用在 Windows 优先创建目录联接（Junction），其他系统使用符号链接，无法链接时复制。Antigravity 始终使用真实副本。链接共享同一份文件，直接编辑会影响其他链接。
3. **外部** 表示已有同名安装，普通开关不能覆盖它。若只想保留外部安装，请使用普通导入。需要改由看板管理时，使用下面的迁移操作。
4. 点击 **检查更新** 核对文件差异。应用或回滚时同步各受管安装。操作中若检测到目标被替换或副本被修改，会停止并回退本批次。停用保留库内版本。删除前需先停用全部受管安装。
5. **备份** 支持本地快照和手动 Git 同步，分支为 skills-shared。快照不包含本机部署关系。CLI 使用 `--agent shared --op state` 读取状态，分发操作使用 `--op distribute --payload-stdin --apply`，传入每项的 id、最新 revision、目标工具与模式，并明确确认。

### 从 CC Switch 迁移

先退出 CC Switch，在 **统一库 → 迁移 CC Switch** 核对自动识别的 skills 目录，或手动填写路径。点击 **预览迁移**，核对每项技能的 GitHub 来源和工具列表。仅处理 CC Switch 标为启用且指向原库的链接或与原库一致的副本。缺失、内容有改动、归属冲突的技能会跳过。没有启用工具的技能仅入库。

点击 **备份并接管** 后，看板将技能文件和原安装清单保存到本机数据目录下的 skills-library/shared/migration-backups，随后重定向链接并接管已核实的副本。操作失败时回退本批变更。备份是文件及 manifest.json 清单，供手动恢复。CC Switch 的原库和数据库不变，迁移后请勿再用 CC Switch 同步这些技能。切换供应商可能触发重新分发，如需继续使用此功能，建议保留原安装。

### 绑定 GitHub 并更新

从 CC Switch 的 skills 目录导入时，看板会只读核对旁边 cc-switch.db 中的仓库、分支和 SKILL.md 链接。预览页可选择同时绑定来源。此时标为“本地基线”，表示仓库路径已记录，尚未确认本机副本与哪次提交一致。没有读取权限或映射不完整时仍可本地导入。

点击统一库中技能名称下方的 **关联 GitHub** 或仓库名，可粘贴公开仓库、目录、SKILL.md 链接。仓库中有多个技能时，请指向包含对应 SKILL.md 的目录。选择 **比较并预览**，核对具体提交以及增删改内容，确认后才应用。固定标签或提交不会随默认分支前进，持续跟踪请选择分支。

点击 **检查更新** 可检查列表，勾选后可仅检查所选项，每次最多 100 项。点击 **可更新** 查看单项差异，或使用 **预览批量更新**，每批最多 20 项。核对后逐项应用勾选的版本，失败项保留原版本。发现库内改动时先保留自己的修改。统一库的版本历史可恢复旧文件及当时的来源。

### 只补算未计价的请求

在 **价格与数据 → 扫描诊断** 查看全部历史缺价项。点击 **添加价格规则**，核对自动带入的供应商与模型，填写单价、倍率、来源和生效时间。要覆盖早期请求，生效时间须早于或等于相应请求时间。

回到 **价格规则**，选好日期、来源和其他筛选条件，点击 **仅补算未计价**。核对可补算数量、仍缺价数量及新增费用后确认。写入前自动校验并保存数据库备份。原有计价、免费以及仍无适用规则的记录保持原样。需要重新计算已有费用时，使用原来的 **预览历史重算**。

本次参考 [CC Switch 的技能分发](https://github.com/farion1231/cc-switch/blob/0b7e5cba55721ff6728a46364652ffada203565b/src-tauri/src/services/skill/sync.rs) 和 [缺价回填](https://github.com/farion1231/cc-switch/blob/0b7e5cba55721ff6728a46364652ffada203565b/src-tauri/src/services/model_pricing.rs)。看板沿用各数据源的缓存归一化、四类价格拆分、供应商倍率及历史快照。CC Switch 的 [Codex 速度与长上下文计价](https://github.com/farion1231/cc-switch/blob/0b7e5cba55721ff6728a46364652ffada203565b/src-tauri/src/proxy/usage/codex_pricing.rs) 需要结合实际服务档位和供应商规则判断。本版保留既有参考单价及固定费率选择，不推测额外加价。

## 1.9.0：新增 Antigravity（反重力）用量统计与技能管理

- **Antigravity 用量数据源**：只读扫描本机 `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`（支持 `ANTIGRAVITY_HOME` 与 `--antigravity-root` 覆盖），顶部“数据源”新增 `Antigravity` 筛选，支持增量扫描、历史留存、单次请求耗时/速度估算（`tool_calls` → 工具派发）、`invoke_subagent` 主/子代理任务关联与诊断视图。
- **缓存归一化与 Gemini 参考定价**：自动将 Antigravity 并列记录的未缓存输入与 `cache_read_tokens` 归一化为看板统一口径，精确计算未缓存输入、缓存命中率与缓存省费；内置 Gemini 4 Neon / Hydrogen / Carbon（含 `-low` / `-medium` / `-high` / `-xhigh` / `-extra` 思考等级后缀映射）、Gemini 3.1 Pro 与 Gemini 2.5 Flash-Lite 公开 PAYG 参考价，可在“价格规则”按供应商 `antigravity` 自定义覆盖。
- **Antigravity 全局技能管理**：左侧 **技能管理** 新增独立的 `Antigravity` 工作区，默认管理 `~/.gemini/config/skills`（支持 `ANTIGRAVITY_SKILLS_HOME` / `GEMINI_CONFIG_HOME` 覆盖），支持 CLI `--agent antigravity` 与独立 Git 同步分支 `skills-antigravity`。

## 1.8.9：性能与存储优化、稳定性与并发修复

- **扫描与查询提速**：Codex 日志改为分块流式解析并支持多文件并发扫描（大日志按总字节限流，显著降低峰值内存）；Hermes 数据源增加文件签名预检，无变更时跳过临时库拷贝；定价引擎新增规范名与费率缓存及精确整数缩放计算；看板、请求分页、任务、会话与重计价预览全面改为轻量元组查询与连接池复用，综合工作负载速度提升超过两倍。
- **数据存储与资源瘦身**：归一化历史线程与测速分组维度，精简冗余索引与可推导费用明细落盘（视图与接口保持完整兼容），新建及升级后 SQLite 主库体积缩小 30% 以上；清理历史前生成的备份改为经完整性校验的 `.zip` 压缩归档（体积缩小约 66%）；优化静态与 API 的 gzip 压缩传输和 ETag 304 缓存，并无损量化应用图标、精简打包依赖。
- **并发安全与升级保护**：读连接池实施物理句柄硬上限（8）与维护期排空等待，关闭数据库后永久拒绝新读连接且即使维护报错也会安全关闭写连接；写事务回滚时自动清空内存 ID 缓存；首次执行归一化升级前自动生成并校验唯一命名的 `.pre-compact*.bak` 回退备份，保留已有同名文件，备份失败则中止升级；修复 `ProviderCatalog` 并发重载乱序覆盖并保持 Codex/Hermes 32 字节指纹跨版本完全一致。

## 1.8.8：新增 GPT-6.3 Astra 定价，优化历史统计和存储

- GPT-6.3 Astra 每百万 Token 的普通输入、缓存读取、30 分钟缓存写入、输出分别按 8、0.40、10、40 美元估算。已有自定义规则优先。
- 启动时补算 Codex 中 GPT-6.1 Terra 和 GPT-6.3 Astra 因缺少内置价格而未计价的请求，保留已有费用快照。
- 看板各分组共用单次请求的统计结果，减少历史查询中的重复计算和数据读取。
- 缩小任务和会话索引，首次升级时自动整理数据库。重算历史价格前，程序校验 SQLite 副本并保存为 `usage-reprice-*.zip`。恢复时先解压出 `usage.sqlite3`，再按下文的数据恢复步骤操作。旧备份继续保留。

## 1.8.7：界面打磨与按页面显示的操作

- 页头和全局筛选栏在滚动时固定在顶部，滚动后标题自动收紧；窄于 700px 或较矮的窗口不固定，避免占用过多空间。
- 已选的供应商、工作空间和模型在筛选栏显示为标签，可逐个清除，两个以上时可一键全部清除。按 Esc 收起筛选面板。
- 页头只显示当前页面适用的操作：导出 CSV 仅在总览、趋势分析和用量明细出现，编辑布局时隐藏。主题切换、查看数据源、数据管理和检查更新移到侧栏底部，有新版本时高亮提示。
- 按 Ctrl/⌘+1–5 切换五个页面，切换后回到页面顶部。表格滚动时表头保持可见。
- 费用金额统一格式：1 美元以上固定两位小数（如 $9.00），精确为零仍显示 $0。

## 1.8.6：已安装技能的 GitHub 来源与用量诊断

- 已安装技能可直接查找 GitHub 来源。看板优先核对安装记录、Git 远端或文档中的地址，再按目录名、声明名和别名搜索公开仓库，显示候选仓库、技能子目录和匹配证据。
- 来源查找区分多个候选、无结果和请求失败。文本仅有 CRLF/LF 差异时视为内容相同。证据不足的同名来源和 Fork 可手动核对。
- 技能详情显示实际安装目录，已安装列表提示缺少 `SKILL.md` 的目录。更新前可以查看文件差异和来源提交，发现本地改动时保留现有文件。
- 用量诊断说明 Codex 的统计范围。本机 Codex 有可识别的用量事件时计入合计。ChatGPT 派发任务缺少这类事件时，用量仍显示为未知。

## 1.8.5：费用显示、首次启动与技能导入修复

- 费用卡、趋势与周期对比区分未计价、部分计价和实际零费用；价格覆盖不完整时不计算费用涨跌比例。桌面版重启后保留折扣前／后选择。
- 首次启动可检查 Codex 和 Hermes 的各自目录、状态及用量；缺少可选归档目录不再误报扫描异常。
- 桌面技能导入支持选文件或文件夹；预览确认后先加入技能库，不会自动部署到 Agent。
- Windows x64 和 Apple Silicon macOS 打包增加真实桌面窗口冒烟测试，通过后才生成并发布安装包。

## 1.8.4 自动查找技能的 GitHub 来源

- 在 Codex 或 Hermes 技能详情点击「关联 GitHub」，看板会优先检查安装记录，再按技能名搜索公开 GitHub 仓库和 skills.sh。
- 候选仓库的技能文件会与库内副本逐一核对。选择文件一致的来源并确认后，看板会记录仓库、目录和提交，供后续检查更新。
- 可手动指定分支、标签或目录。仅搜索公开来源。

## 1.8.3：技能简介翻译、GitHub 更新与安装包精简

Codex 和 Hermes 可在各自的 **技能管理 → 设置** 启用以下功能。

- **简介翻译**：将 DeepL API 密钥配置为本机用户环境变量 `DEEPL_AUTH_KEY`，重启看板并开启自动翻译。打开技能列表、详情或导入预览时，待翻译的简介会发给 DeepL，并以简体中文显示。译文按原文缓存，详情可展开简介原文。`SKILL.md` 保留原样。服务不可用或额度用完时显示原文。
- **GitHub 技能更新**：从 GitHub 或 skills.sh 导入的技能会记录公开仓库、分支和子目录。已有受管技能可从原始 Git 工作目录，以及带仓库路径的 `npx skills` 或 Hermes Hub 安装记录识别来源。关联前核对本地与上游版本的文件。也可打开技能详情，填写 GitHub 链接并手动关联。
- **自动应用**：开启时立即检查当天一次。之后按本机日期，在每天首次启动看板时检查，应用已关联技能的新版本并保留历史。检测到本地修改或外部安装时跳过。通过看板回滚后，该技能暂停自动更新，手动应用上游更新可恢复。
- **安装包精简**：命令行工具只打包连接本地看板所需的依赖。清理了无效的网页资源和未使用的代码。

## 1.8.2：修复 Codex 技能安装状态

- 从 Codex 的普通目录、`.system` 或其他已发现的子目录导入后，技能库会显示现有安装状态，详情会显示实际安装目录。
- 原有外部安装保持受保护。同名技能会提示冲突路径，安装操作会拦截重复部署。

## 1.8.1：Codex 与 Hermes 技能管理

从左侧 **技能管理** 进入，先选 **Codex** 或 **Hermes**。每个工作区有自己的技能文件、预设、部署目录和备份。同名技能可以有不同内容；切换工作区不会复制或启停技能。

1. **查看本机技能**：默认读取 `CODEX_HOME/skills` 和 `HERMES_HOME/skills`，未指定时分别使用 `~/.codex/skills` 和 `~/.hermes/skills`。在设置里可逐个更改目录。外部安装单独标记；更新或移除前会检查文件是否被修改。
2. **导入与部署**：从本地目录、`.zip`、`.skill`、公开 GitHub 仓库或 skills.sh 市场预览候选，勾选后导入。桌面版可直接选择本地文件夹或压缩包，浏览器版可填写服务主机路径。导入只加入技能库；点击「查看本次导入」可找到新项目，点击安装才会部署到该 Agent 的全局目录。默认复制，也可选链接。停用受管技能会保留库内副本。
3. **整理与更新**：按名称、来源、标签筛选；用预设启停一组技能。详情可阅读 `SKILL.md` 和 `README.md`、查看历史、导出技能。更新先预览文件差异，再确认应用。
4. **备份与恢复**：在当前工作区的备份页创建快照。可移植快照保存受管技能内容、标签和预设；不包含看板的用量数据库、另一工作区的技能、外部目录或本机路径设置。恢复前自动另存当前状态；影响已部署文件时需先停用对应技能。不要把凭据写入准备分享或同步的技能文件。
5. **本机 CLI**：保持桌面看板打开，运行 `CodexTokenSkills.exe --agent codex --op state`（Hermes 改为 `--agent hermes`）。源码环境可用 `python skills_service.py --agent codex --op state`。CLI 与图形界面使用同一服务；写操作需要 `--apply`，JSON 参数可用 `--payload-stdin` 传入。无需让 Agent 直接修改看板数据库。

**多设备使用**：先在备份页为当前 Agent 连接 Git 仓库。Codex 和 Hermes 分别使用 `skills-codex`、`skills-hermes` 分支。不同技能的变更可合并；同一技能冲突时可选择保留本机、使用远端或两份都留。合并依据共同的同步版本，处理冲突前会备份两侧内容。首次使用建议先手动推送或拉取，核对结果后再启用自动同步。GitHub 私有仓库可用本机已登录的 GitHub CLI（`gh`）或自行配置的 SSH 连接。新设备恢复的是技能库内容，不会自动部署到 Agent，也不会恢复原始来源；需要追踪上游更新时，请重新从对应仓库导入。

本功能参照 Skills Manager 1.45.0 的技能管理流程，在看板自己的 Python 后端和 WebView 界面中实现。范围是两个 Agent 的全局工作区；不管理项目级技能、其他 Agent 或其模型配置。

## 1.8.0：桌面看板界面更新

- 更新深浅主题和侧栏导航，集中显示扫描状态、实时连接与更新时间。
- 重排总览读数，突出费用、总 Token、今日用量与请求数。趋势图增加区间合计、单日峰值和记录天数，模型用量按统一列对照。
- 将日期预设和数据源留在主筛选栏，其他条件集中在可展开面板。优化较矮的横屏窗口布局，保留本机模块顺序与尺寸设置。

## 1.7.1：自动刷新、可视化与布局保护

- 优化 Token 统计卡片、缓存命中率、费用趋势和模型对比；缓存命中率仅按日志提供缓存字段的样本计算，为“缓存读取 Token ÷ Input Token”（Input 包含缓存读取），并展示样本覆盖情况。
- 新增会话汇总与请求上下文窗口可视化。仅当日志中存在可关联的上下文容量和输入 Token 快照时显示窗口占用；数据不足时保留未知状态，不假设模型容量。
- 修复新用量未自动出现在页面的问题：实时通知漏失时每 30 秒重新读取，读取失败后会重试；后台日志扫描仍按用户设置执行。
- 升级保留本机已调整的模块顺序和尺寸；本机布局尚未成功读取时不会以默认布局覆盖保存数据。
- 清理已停用的界面样式与重复刷新分支。

## 1.7.0：请求速度、及时刷新与自定义布局

- 单次请求列表、详情和请求 CSV 新增日志估算速度：输出 Token ÷ 请求估算耗时。该耗时包含首个输出等待；输出至少 200 Token、耗时至少 1 秒才显示 `≈ … token/s`。请求计时优先匹配响应的用量记录，旧日志回退到最后模型输出以排除工具执行耗时。缺少可靠边界时显示 `—` 并说明原因。该指标独立于轮次平均输出速度和首字延迟。
- 自动扫描默认启用、每 60 秒执行；升级首次应用此设置，之后保留用户在扫描设置中的选择。手动刷新立即同步日志并读取最新数据。请求明细独立加载，防止任务统计拖慢显示，也防止旧响应覆盖最新筛选和分页结果。
- 点击“编辑布局”后，可拖动四个页面的模块调整顺序，拖动缩放柄调整宽高，也可使用键盘操作。布局自动保存，可恢复默认。客户端通过本地设置保存布局，重启及本地服务端口变化后仍可恢复；浏览器模式按当前浏览器地址保存。用量明细、价格与数据的“全部模块”页签可同时查看调整后的模块排列。
- 升级保留既有用量和价格历史，对可用日志重新扫描补算请求速度；已删除原始日志且未保存请求边界的历史记录无法补算。

## 1.6.1：页面布局整理

将页面分成总览、趋势分析、用量明细、价格与数据四个页签。所有日期、供应商、工作空间、模型和费用显示筛选统一放在顶部；请求、任务、价格和诊断按用途分组，不再混排在同一长页面。每日汇总仍可点击进入对应请求明细，页签切换保留筛选和折扣模式。统计与计价口径不变。

## 1.6.0：费用、请求与扫描分析

1. **价格规则与费用展示**：页面可编辑内置模型价格、为其增加覆盖规则，也可新增尚未收录的模型；按供应商和模型设置输入、缓存读取、缓存写入、输出四项单价，以及倍率、生效时间、来源和备注。规则保存在 SQLite。所有费用视图可切换折扣前或按倍率计算后的费用。请求记录保存当时适用的价格，改规则不会自动重算历史；需要调整时，先预览范围再确认重算，重算前会生成备份。旧库升级备份见 [1.6.0 升级说明](UPGRADE-1.6.0.md)。
2. **首字延迟与轮次速度**：展示日志中可用 TTFT 样本的中位数、P90 和样本数。首字延迟衡量请求开始到首个 Token；轮次平均输出速度包含等待、推理和工具执行耗时，不是模型流式生成速度。
3. **缓存与输入拆分**：区分未缓存输入、缓存读取和缓存写入；日志未提供缓存字段时标为“未提供”，不会当成零。缓存占比以缓存读取量占 Input 的比例显示，固定保留一位小数，例如 `91.5%`；Input 已包含缓存读取 Token。
4. **单次请求明细**：支持分页，并按时间、Token 数或费用排序；请求详情展示 Token 拆分、费用拆分、适用模型、价格规则及计价状态。
5. **任务与代理消耗**：按可识别的任务及父子线程关系汇总主代理、子代理的请求、Token 和估算费用。并行代理的墙钟耗时不相加。
6. **日期与趋势**：支持自定义起止日期、本周、本月及与上一等长周期比较；趋势可切换 Token、请求数、费用和缓存量。
7. **扫描诊断与控制**：查看日志扫描来源和状态，可暂停自动扫描、调整扫描间隔或立即同步。

本地估算规则将 `codex-auto-review` 的输入、输出、缓存读取和缓存写入记为 0 USD；用量仍计入统计和计价覆盖率。这是软件配置，不代表供应商账单或订阅额度。

## 1.5.2：修复子代理速度样本遗漏

子代理日志可能先记录自身信息，再回放父线程历史。现在按当前线程设置匹配轮次计时，避免把子代理的开始、结束事件错误归入父线程。更新后自动重扫可用日志，补回完整轮次的速度样本，保留已有用量和历史。

## 1.5.1：总览布局调整

总览恢复八张指标卡片，桌面端保持两行四列。“计价覆盖率”并入预估费用卡片的说明区，未计价 Token 提示仍保留，悬浮可查看完整说明。轮次平均输出速度继续独立展示。

## 1.5.0：轮次平均输出速度

总览、模型卡片和每日明细新增 **token/s** 与有效轮次样本数，支持现有时间、供应商、工作空间和模型筛选，JSON / CSV 导出包含同口径指标。

- 计算方式：有完整计时的轮次输出 Token 总和 ÷ 这些轮次的总耗时（秒），包含等待、推理和工具执行耗时，**不是纯流式生成速度**。Input 不计入分子，Reasoning 已属于 Output，不重复相加。多个轮次先汇总输出和耗时，再计算速度。
- 按线程及 `turn_id` 匹配 `task_started` / `task_complete`，优先使用完成事件的 `duration_ms`；缺失时使用日志内有效的起止时间。相同 response / 轮次及复制日志不会重复计入。
- 尚未完成、缺少开始或结束标记、耗时无效、请求缺少稳定标识，以及轮次内模型/供应商/工作空间变化的记录不计入速度样本，原有 Token 用量仍保留。无有效样本显示 `—`，导出速度为空。
- 跨日轮次的速度按最后一条用量记录的日期归组；只统计可用日志中完整轮次，因此速度样本数可能小于请求数。缺少历史计时无法补算，已有速度随历史用量保存在本机。
- 首次打开旧数据库会先创建 `.pre-speed.bak` 备份，再增加计时字段并重扫可用日志，不需清空历史。数据库只保存数值和经过哈希的轮次标识，不保存对话或工具正文。

CSV 新增 `speed_output_tokens`、`speed_duration_ms`、`speed_sample_count`、`output_tokens_per_second`，便于复核计算。

构建脚本会实际运行打包后的程序进行无窗口自检：用独立临时数据库和合成日志检查回环 HTTP、加权 token/s、重复日志、未完成轮次、模型筛选、随包网页资源、CSV 与历史保留；结果写入 `build-manifest.json` 的 `self_test`。自检不读取个人日志或设置，不启动更新器，也不验证 WebView 图形窗口渲染。

手动自检：Windows 在终端运行 `CodexTokenDesktop.exe --self-test --self-test-report self-test-report.json`；Mac 使用 `.app/Contents/MacOS/CodexTokenDesktop` 加相同参数；源码使用 `python desktop.py --self-test`。通过时返回 0，失败时返回非 0。Windows 无控制台版本请查看指定的 JSON 报告。

发版还必须通过真实窗口冒烟测试（构建清单中的 `gui_smoke_test`）：打开打包后的原生 WebView，确认界面展示一条隔离测试请求的 173 Token，并实际切换总览与趋势。不会读取个人历史或检查更新。可用 `--gui-smoke-test --gui-smoke-report gui-smoke-report.json` 手动运行；测试结束会关闭窗口。

本地 Codex Token 用量看板：读取本机 rollout JSONL 日志，展示用量、请求分布和按内置参考价格或自定义规则估算的美元费用。支持 Windows x64、Apple Silicon Mac 桌面版，以及浏览器模式。

[下载桌面版](https://github.com/Marshallma289/token-dashboard-desktop/releases/latest) · [构建记录](https://github.com/Marshallma289/token-dashboard-desktop/actions/workflows/build-desktop.yml) · [问题反馈](https://github.com/Marshallma289/token-dashboard-desktop/issues)

首次打开没有用量时，点侧栏底部的「查看数据源」，分别核对 Codex 和 Hermes 的读取路径、已保存记录和提示。默认 `archived_sessions` 尚未创建是正常状态；手动指定的路径缺失或实际读取失败会单独标记。

> 看板统计的是本机日志，费用是参考估算，不等同于 OpenAI 或第三方供应商账单，也不代表订阅额度消耗。

## 终端一键安装（推荐）

复制一条命令到终端即可安装最新版。脚本自动下载、校验 SHA-256 和文件清单并完成安装，无需另装 Python、手动解压或管理员权限。只连接本仓库的 GitHub 发布，不上传本地日志或统计数据。

### Windows：PowerShell

```powershell
irm https://github.com/Marshallma289/token-dashboard-desktop/releases/latest/download/install.ps1 | iex
```

默认安装到 `%LOCALAPPDATA%\Programs\CodexTokenDesktop`，创建当前用户的桌面和开始菜单快捷方式，并启动软件。

指定 F 盘安装目录：

```powershell
& ([scriptblock]::Create((irm https://github.com/Marshallma289/token-dashboard-desktop/releases/latest/download/install.ps1))) -InstallDir 'F:\Token统计面板\CodexTokenDesktop'
```

脚本支持 `-NoLaunch`（安装后不启动）和 `-NoShortcut`（不创建快捷方式）。Windows 仍需 WebView2 Runtime；通常 Windows 10 / 11 已包含，缺少时按下文的 Microsoft 官方链接安装。

### Apple Silicon Mac：终端

```sh
curl -fsSL https://github.com/Marshallma289/token-dashboard-desktop/releases/latest/download/install.sh | /bin/bash
```

默认安装到 `~/Applications/CodexTokenDesktop.app` 并打开软件。自定义目录或安装后不启动：

```sh
curl -fsSL https://github.com/Marshallma289/token-dashboard-desktop/releases/latest/download/install.sh | /bin/bash -s -- --install-dir "$HOME/Applications/CodexTokenDesktop.app" --no-launch
```

只支持 Apple 芯片及 macOS 14 或更新版本。Mac 包仍采用临时签名、未经 Apple 公证；安装脚本不会关闭系统安全保护，首次打开仍遵循系统提示。

### 再次安装或升级

关闭正在运行的软件，再对同一安装目录运行命令即可安装最新版。脚本先校验新包，再替换已识别的程序；安装成功后自动清理旧程序备份和下载暂存文件，不会覆盖无关目录。历史数据库、主题和供应商配置保留。已安装的桌面版也可继续使用页面右上角的“检查更新”。

## 手动下载安装

桌面发行包已包含 Python 运行环境，无需另行安装 Python。

| 平台 | 下载文件名 | 系统要求 |
| --- | --- | --- |
| Windows x64 | `CodexTokenDashboard-Windows-Portable-x64-*.zip` | 64 位 Windows 10 / 11，WebView2 Runtime |
| Apple Silicon Mac | `CodexTokenDashboard-macOS-arm64-*.zip` | macOS 14 或更新版本；不提供 Intel Mac 包 |

### Windows

1. 从 [最新 Release](https://github.com/Marshallma289/token-dashboard-desktop/releases/latest) 下载 Windows ZIP，完整解压。
2. 双击 `CodexTokenDesktop.exe`，保留旁边的 `_internal` 文件夹。
3. 如果系统缺少 WebView2，请安装 [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)。

不要直接在压缩包内运行。Windows 11 和大多数仍在更新的 Windows 10 已包含 WebView2。

### Apple Silicon Mac

1. 下载 macOS arm64 ZIP 并解压。
2. 将 `CodexTokenDesktop.app` 放到固定、可写的目录，例如 `~/Applications`，再打开应用。

当前 Mac 包采用临时签名，未接入 Apple Developer 证书和公证。若系统阻止打开，请先确认下载来源，并按系统针对单个应用的提示处理；不要关闭系统安全保护。应用内更新需要可写目录，不能在只读 DMG 或应用临时转移目录中进行。

首次启动会扫描本机 Codex 日志；已有历史先显示，新数据在后台采集。默认每 2 秒检查日志变化，并通过 SSE 刷新页面。关闭桌面窗口即可退出。

## 主要功能

- **用量总览**：Token 总量、请求数、模型占比及 Input / Output / Cache read / Cache write / Reasoning 明细。
- **联动筛选**：供应商、工作空间、模型，最近 1 / 7 / 30 / 90 天或全部历史。
- **分布与趋势**：工作空间活跃度、日趋势、24 小时热力图、单次请求大小直方图和 P50 / P90 / P99。
- **明细与导出**：按日期、供应商、模型汇总，分页查看；页面导出当前筛选的全部明细为 CSV，命令行支持 JSON / CSV。
- **本地历史**：用量持久保存到 SQLite，已采集记录在删除原始日志后仍保留。
- **数据管理**：桌面版可自选历史保存目录，并预览、确认清理指定天数之前的数据。
- **桌面体验**：浅色 / 深色主题、原生 CSV 保存窗口、检查更新和下载进度。

Windows 与 Mac 共用 `backend.py`、`desktop.py`、`pricing.py` 和 `web/`，采用相同统计口径和界面；分别使用 WebView2 和系统 WKWebView。

## 数据、历史与隐私

### Hermes 数据源

桌面版和浏览器模式同时支持 Codex JSONL 与 Hermes SQLite 聚合用量，顶部“数据源”可选择全部、Codex 或 Hermes，保留现有四页签。

- 路径优先级：`--hermes-db` → `$HERMES_HOME/state.db` → Windows 的 `%LOCALAPPDATA%` 同级常见位置 `~/Hermes/state.db`，其他系统的 `~/.hermes/state.db`（安装位置不同时请用 `--hermes-db` 或 `HERMES_HOME` 指定）。主库同目录的 `profiles/*/state.db` 也会扫描。桌面入口同样支持 `--hermes-db`。
- 源库不交给 SQLite 建立共享内存：用普通只读文件句柄将 DB 与存在的 WAL 复制到临时目录，确认复制前后的大小与修改时间稳定后，再用 `sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)` 查询临时快照。临时快照关闭后删除；不会在 Hermes 源目录写入、checkpoint、VACUUM，或创建、更新 `-wal` / `-shm`。活跃 WAL 中已提交的数据会被读取，不使用忽略 WAL 的 `immutable` 模式。
- 每个库以 `MAX(last_seen)` 与行数保存 watermark，并额外比对 DB/WAL 的大小、mtime 签名；水位与签名均未变化时跳过行转换和重新计价。水位变化时以新累计快照替换旧值，不把累计用量再次相加。即使较旧会话的更新未超过全库最大时间，文件签名变化也会触发刷新，避免漏读。
- 一行是 session × model × provider × task 的累计记录，`api_call_count` 是请求数；不拆成伪请求。总览、趋势、分组、会话、计价计数和导出按调用数加权；明细分页按实际记录行数分页，同时显示累计调用数。多个 profile 的身份独立，Codex 旧库记录默认 `source_kind=codex`、`api_call_count=1`。
- 分日统计先检查 `first_seen` 与 `last_seen` 的本地日期。只有同日区间可归入该日；跨日累计显示“未分日”，不把会话整个历史移到最后活跃日。累计总量保留；按日期筛选仅纳入完整落在范围内的区间，未能完整归属时显示“未完整 / 已确认”提示。按日图表不含未分日历史，明细仍展示原始起止时间，CSV 明确标记未分日。累计库缺少逐次时间，不能据此精确恢复跨日消耗，不按天平均或按消息条数猜测。
- Hermes 的 input 是未缓存输入，缓存读取、缓存写入为独立用量：总 Token = input + cache_read + cache_write + output；reasoning 已包含在 output 内，不再相加。缓存命中率为 cache_read ÷ (input + cache_read + cache_write)。Codex 的 Input 已包含缓存，保持原有总量口径。workspace 优先 `sessions.cwd`，为空时使用 `sessions.source`，详情标明来源。
- 启动时自动修正旧版 Hermes 历史中漏加缓存的总量；即使源库暂不可用或未发生变化，也能修正已保存的统计。保留调用次数、逻辑记录标识和历史价格，不修改 Hermes 源库。
- 优先使用已有模型参考价／自定义价格规则估算，聚合行使用普通档参考价，并标注“无法判断是否触发长上下文阶梯价”。未命中参考价时，仅在 `cost_status` 为 estimated、actual、known、confirmed、reported、priced 且自报金额大于零时采用 Hermes 自报值，优先实际金额；否则仍为未计价。详情保留自报金额、`cost_status`、`cost_source` 和费用依据；0 不被当作已知免费账单。
- Hermes 没有单次请求速度、TTFT、上下文窗口、请求大小分布或父子代理关系。Hermes 视图显示“不适用／未提供”；“全部”视图的请求级图表仅使用 Codex 样本，并标注“仅含 Codex；Hermes 未提供”。Hermes 的任务字段仅作任务分类，不代表真实子代理关系。
- 源库缺失或暂时不可读时保留已采集历史并跳过该源；不创建空 Hermes 库。源读取和历史统计库写入严格分离。直接构造 `DashboardDB` 的库调用者以 `hermes_db=...` 显式启用 Hermes，方便使用独立测试数据。

#### Hermes 模型别名与费用口径

`deepseek-v4.1-flash` 和 `deepseek/deepseek-v4.1-flash` 均映射到 `deepseek-flash`，使用 [DeepSeek 官方参考价](https://api-docs.deepseek.com/quick_start/pricing/)。低谷时输入 cache miss、cache hit、输出分别为 0.15、0.003、0.60 USD / 百万 Token，高峰时为两倍；缓存写入沿用普通输入单价。高峰按记录的 `last_seen` 时间判断，累计记录无法还原每次调用所在时段；中国法定节假日例外仍需人工核对。

Hermes 的 `input_tokens`、`cache_read_tokens`、`cache_write_tokens` 是并列独立量。计价前将三者之和作为价格引擎的输入总量，再分别按普通输入、缓存读取、缓存写入单价计算；输出单独计价，推理 Token 不重复相加。保留源计数与 Codex 原有 input 包含缓存的口径。例如低谷时 input=1,000、cache_read=20,000、cache_write=50、output=100，费用为 `(1000×0.15 + 20000×0.003 + 50×0.15 + 100×0.60) / 1,000,000 = 0.0002775 USD`。

`billing_provider=custom` 或中转地址（例如 `https://example-relay.invalid/v1`）不代表使用官方渠道。未配置自定义规则时，这些模型按 DeepSeek 官方参考价估算；中转站实际扣费可能因折扣或倍率不同而有差异，软件不猜测折扣。要使用中转站实际价格，在“价格规则”中为供应商 `custom`、模型 `deepseek-v4.1-flash` 设置单价、倍率与生效时间；匹配的自定义规则优先于内置参考价，两个别名共享规则。

已有历史费用快照保留原值。升级后若已采集的 Hermes 记录仍显示“未计价”或需要修正旧输入口径，请在顶部筛选 Hermes 后使用“历史重新计价”，先预览再应用；不会修改 Hermes 源库。

示例（统计库可使用任意独立可写路径，`--root` 指定 Codex 来源）：

```powershell
python backend.py scan --db work/hermes-usage.sqlite3 --root work/empty-codex --hermes-db D:/path/to/Hermes\state.db
python backend.py summary --db work/hermes-usage.sqlite3 --root work/empty-codex --hermes-db D:/path/to/Hermes\state.db --source-kind hermes --days 0
python backend.py serve --db work/hermes-usage.sqlite3 --root work/empty-codex --hermes-db D:/path/to/Hermes\state.db --no-open
```

升级前的历史库会保存在 `.pre-hermes.bak`；升级不会清空历史。

### Antigravity（反重力）数据源

桌面版和浏览器模式同时支持 **Antigravity（反重力）** 的本地会话用量统计与全局技能管理，顶部“数据源”筛选与左侧 **技能管理** 均可直接选择 **Antigravity**。

- **日志目录优先级**：`--antigravity-root` → `$ANTIGRAVITY_HOME/brain` → `~/.gemini/antigravity/brain`。支持传入 `brain` 根目录、单个会话目录或单个 `transcript.jsonl` 文件。只读扫描 `<conversation-id>/.system_generated/logs/transcript.jsonl`，不修改或写入 Antigravity 原目录。
- **Token 口径与缓存归一化**：Antigravity 原始日志将 `input_tokens` 记为未缓存输入（与 `cache_read_tokens` 并列）；读取时会自动换算为看板统一的“Input 包含缓存”口径（`input_tokens = uncached + cache_read + cache_write`），确保总 Token、未缓存输入、缓存命中率及费用拆分均精确无误。
- **参考定价与自定义覆盖**：内置 Gemini 4 Neon（`$3 / $0.15 / $15` per 1M）、Gemini 4 Hydrogen（`$1.50 / $0.075 / $7.50`）、Gemini 4 Carbon（`$4 / $0.20 / $20`）以及 Gemini 3.1 Pro / 2.5 Flash-Lite 公开 PAYG 参考价（支持 `-low` / `-medium` / `-high` / `-xhigh` / `-extra` 思考等级后缀映射）；订阅制或自定义渠道可在“价格规则”按供应商 `antigravity` 与对应模型覆盖。
- **单次请求与子代理关联**：若日志中的模型响应紧跟工具执行步骤（`tool_calls` → `GENERIC`），会自动估算单次请求耗时与输出速度；若父会话通过 `invoke_subagent` 派发子会话，会自动关联主/子代理关系并在任务分组中展示。
- **Antigravity 全局技能目录**：技能管理新增独立工作区 `antigravity`，默认目录为 `~/.gemini/config/skills`（可通过环境变量 `ANTIGRAVITY_SKILLS_HOME` 或 `GEMINI_CONFIG_HOME` 覆盖），支持 CLI `--agent antigravity` 与独立 Git 备份分支 `skills-antigravity`。

命令行示例：

```powershell
python backend.py scan --db work/ag-usage.sqlite3 --root work/empty-codex --hermes-db work/missing-hermes.db --antigravity-root ~/.gemini/antigravity/brain
python backend.py summary --db work/ag-usage.sqlite3 --root work/empty-codex --hermes-db work/missing-hermes.db --source-kind antigravity --days 0
python skills_service.py --agent antigravity --op state
```

### Codex 日志来源

默认扫描：

```text
~/.codex/sessions/**/*.jsonl
~/.codex/archived_sessions/**/*.jsonl
```

如果设置了 `CODEX_HOME`，则读取其下的 `sessions` 和 `archived_sessions`。浏览器模式及命令行也可重复传入 `--root` 指定扫描目录。

看板只统计可识别的 Token 用量事件。ChatGPT 派发的任务即使在本机执行，如果没有在扫描目录写入这类事件，用量仍未知，也不会加入合计。要核对本机数据源，可在 **数据来源与扫描诊断** 刷新，确认显示的目录与运行 Codex 的 `CODEX_HOME` 一致。

直接使用本机 Codex CLI 时，保留会话的执行可生成供看板读取的会话文件。官方 `codex exec --json` 的标准输出是独立的事件流，当前看板扫描的是会话文件。 [Codex 非交互模式](https://developers.openai.com/codex/non-interactive-mode)

### 数据保存位置

桌面版和浏览器版默认使用相同的独立数据目录：

| 系统 | 数据目录 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\CodexTokenDashboard` |
| macOS | `~/Library/Application Support/CodexTokenDashboard` |
| Linux | `~/CodexTokenDashboard`（设置 `LOCALAPPDATA` 时使用其下的同名目录） |

历史保存在 `usage.sqlite3`；桌面主题和自定义历史路径保存在默认数据目录的 `preferences.json`。更新应用不会覆盖这些文件。页面底部显示历史库大小，悬浮可查看路径。

桌面版右上角的 **数据管理** 支持输入完整目录或选择文件夹，再点 **保存并迁移**。应用会在线复制并校验现有历史，成功后使用新位置；旧数据库保留作备份。目标目录已有 `usage.sqlite3` 时会拒绝覆盖。请使用应用安装目录以外的位置；若选择外置磁盘，启动时需连接该磁盘。浏览器版和命令行仍以 `--db` 指定位置。

### 手动清理历史

在 **数据管理** 中选择“删除多少天前的数据”，可输入自定义天数。先 **预览清理**，查看截止日期和请求数，再确认执行。只删除严格早于截止日期的本地统计；截止当天及之后的数据保留。例如 10 月 1 日选择 30 天，删除 9 月 1 日之前的数据。不会自动按天清理，也不会删除 Codex 原始日志。

清理前会在当前数据目录的 `backups` 子目录生成校验过的 ZIP 压缩备份（`usage-cleanup-*.zip`，内含校验通过的 `usage.sqlite3`），完成后显示其路径。清理截止日期会随数据库持久保存，旧日志重扫不会重新导入已清理日期。备份及迁移时保留的旧库仍占磁盘空间；如需恢复，先关闭应用，将当前 `usage.sqlite3` 及存在的同名 `-wal` / `-shm` 文件移到备份位置，若备份为 `.zip` 压缩包，请先解压并核对内部的 `usage.sqlite3`，再将解压后的 `usage.sqlite3`（或早期版本的裸 `.sqlite3` 备份文件）复制到当前保存位置。

软件运行期间自动采集用量并事务写入历史。重扫、日志归档、跨文件复制，以及已删除日志恢复时会去重；数据库会回收无引用快照和失效索引，但容量仍随真实请求数增长。

**历史保留有边界**：软件关闭期间未采集、且随后被删除的日志无法补回；数据库本身被删除或损坏后，已不存在的源日志也无法重新扫描恢复。

首次迁移旧版数据库时会保留 `usage.sqlite3.pre-history.bak`。1.4.0 采用新的历史结构，回退旧版前须停止软件并还原迁移备份。升级到 1.6.0 时，需迁移的旧库会额外保留 `usage.sqlite3.pre-analytics.bak`；请参阅 [1.6.0 升级说明](UPGRADE-1.6.0.md)。每次对未压缩旧库执行归一化存储升级前，都会自动在线生成并经 `quick_check` 校验一份新备份（默认 `usage.sqlite3.pre-compact.bak`；若同名文件已存在则保留原文件并生成带 UTC 时间戳的唯一 `.pre-compact-<时间>-<随机后缀>.bak`，实际路径记于数据库 `history_meta.pre_compact_backup`），如需回退至旧版本，请先退出应用并用该最新备份还原。数据库损坏时，会先将原文件及 WAL / SHM 副本改名为带 UTC 时间戳的 `.corrupt-*.bak`，再从可读日志重建。

### 隐私与网络

历史库保存时间、工作空间、供应商、模型、Token 数，以及用于去重的线程 / response 标识 SHA-256 摘要；扫描索引还记录源文件路径等元数据。不复制对话正文、原始日志或密钥，不保存工具参数、工具输出或加密 reasoning，也不读取 `auth.json`。

网页资源全部在本地，无 CDN、分析脚本或遥测。桌面内部服务仅监听随机回环端口，浏览器模式默认监听 `127.0.0.1:8765`。本地统计无需联网；桌面更新检查和下载会连接 GitHub，但不上传日志或统计数据库。

## 统计与费用口径

### Token 与请求数

- 新版日志累计 `token_usage_record.payload.usage` 的单次 API response 用量，不叠加 `turn_token_usage` 或 `thread_token_usage` 的累计值。
- 按 `(thread_id, response_id)` 去重；不同线程可以拥有相同 response ID。“请求数”指可计量的用量记录，并非用户发送消息数。
- 同一文件同时含新版 `token_usage_record` 和旧版 `token_count` 时，优先使用新版；旧日志按其可用快照解析。
- 重复记录选择完整快照，不逐列拼接最大值。Input 已包含缓存命中 Token；缓存读取、缓存写入是输入拆分指标，Reasoning 属于输出子集，不再重复加到 Total。Total 优先使用日志报告的总数，缺失时以 Input + Output 计算。
- 时间戳存为 UTC；日期和小时按展示时区归组。最近 N 天以该时区的今天为截止日期。

供应商以日志中的 `session_meta.model_provider` 或 `thread_settings_applied.model_provider_id` 为归因来源，同名模型的不同供应商仍分开统计。极老日志缺少稳定请求标识时只能保守去重，不能保证与账单完全一致。

### 费用估算

费用按每条请求适用的价格规则估算。`pricing.py` 提供内置参考价格和模型别名；在页面“价格规则”中可编辑内置模型价格、建立覆盖规则或新增未知模型，也可按供应商和模型设置输入、缓存读取、缓存写入、输出单价（USD / 百万 Token）、倍率、生效时间、来源和备注。规则保存在本地 SQLite 历史库中，**不会在线自动同步价格**，也无需编辑 `pricing.py`。自定义规则按供应商、模型及生效时间匹配；未命中自定义规则时使用内置参考价。页面与 CSV 标明计价状态，未配置价格的模型保留 Token 统计并显示“未计价”。

| 价格来源 | 当前实现 |
| --- | --- |
| OpenAI | 配置了长上下文档位的模型，在 Input 超过 272,000 Token 时切换价格 |
| DeepSeek | UTC 工作日 01:00–04:00、06:00–10:00 使用高峰价，其余时间使用低谷价 |
| Qwen | 使用 Alibaba Cloud Model Studio 国际站参考价 |
| Xiaomi MiMo | 使用价格表中的参考价；未单列缓存写入价格时按普通输入估算 |

GPT-6.1 Sol、GPT-6.2 Astra、GPT-6.2 Sol 和 GPT-6.3 Astra 在本看板中按普通档估算所有上下文长度，不包含 OpenAI 官方超过 272K 输入时的长上下文加价；实际 API 账单可能更高。

模型名按已配置别名归一化，例如 `deepseek/deepseek-flash` 并入 `deepseek-flash`；原始名称保留在 API 的 `source_models` 字段中。不会将任意带前缀的名称自动认作已知模型。

没有对应自定义规则时，内置参考价格按模型匹配，因此第三方供应商的同名模型也会使用该参考价。订阅额度、服务端重试、供应商折扣、合同价、区域价格和未写入本机日志的请求可能造成差异。DeepSeek 中国法定节假日的低谷价例外未自动识别，需人工核对。

当前本地规则将 `codex-auto-review` 的输入、输出、缓存读取和缓存写入按 0 USD 估算；其 Token 仍计入用量和计价覆盖率。这只说明本软件采用的估算规则，不表示服务免费或不消耗订阅额度。它触发的后端模型调用若出现在本机日志中，按对应模型单独计量。

参考来源：[OpenAI](https://developers.openai.com/api/docs/pricing)、[DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/)、[Alibaba Cloud Model Studio](https://www.alibabacloud.com/help/en/model-studio/model-pricing)、[Xiaomi MiMo](https://xiaomimimo.com)。内置模型、参考价格和参考日期见 [pricing.py](pricing.py)；自定义规则保存在本机数据库。

## 配置供应商显示名

复制 [providers.json.example](providers.json.example) 为 `providers.json`。键填写 Codex `config.toml` 中的 provider ID，值填写看板中的显示名称：

```json
{
  "providers": {
    "moonshot": "Moonshot",
    "deepseek": "DeepSeek",
    "siliconflow": "SiliconFlow"
  }
}
```

配置位置取决于运行方式：

| 运行方式 | 配置读取位置 |
| --- | --- |
| Windows 桌面版（含源码运行） | 优先程序 / 源码目录的 `providers.json`，其次用户数据目录 |
| macOS 桌面版 | 用户数据目录中的 `providers.json`；源码运行时若没有此文件，会回退源码目录 |
| 浏览器模式 / 命令行 | 默认源码目录；可用 `--providers` 指定文件 |

默认将 `openai` 显示为“OpenAI 官方”。缺少 provider 元数据时显示 `unknown` 或 `custom`，不猜测供应商。显示名配置仅改变标签，不修改日志归因或参考价格。

## 从源码运行

浏览器后端只需 Python 3.10+，不需要第三方 Python 包；桌面窗口额外需要 `requirements-desktop.txt` 中的 pywebview 依赖。

```sh
git clone https://github.com/Marshallma289/token-dashboard-desktop.git
cd token-dashboard-desktop
```

### 桌面模式

Windows：

```powershell
py -m pip install -r requirements-desktop.txt
.\start-dashboard.cmd
```

Mac：

```sh
python3 -m pip install -r requirements-desktop.txt
sh start-desktop.command
```

也可直接运行 `python desktop.py`（Mac 使用 `python3`）。Windows 的 `start-dashboard.cmd` 默认启动当前源码的桌面窗口；源码模式不支持应用内替换更新。

Windows 启动器会查找可用 Python，也可用 `CODEX_DASHBOARD_PYTHON` 指定可执行文件完整路径。检查启动环境：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-dashboard.ps1 -CheckOnly
```

### 浏览器模式与命令行

```sh
# Windows；使用 py 启动器时可将 python 换成 py -3
python backend.py serve

# macOS / Linux
python3 backend.py serve
```

默认打开浏览器并监听 `http://127.0.0.1:8765`，终端按 `Ctrl+C` 停止。以下示例中，macOS / Linux 使用 `python3`：

```sh
# 检查日志目录和数据库
python backend.py doctor

# 扫描一次后退出
python backend.py scan

# 输出最近 30 天汇总 JSON
python backend.py summary --days 30

# 指定展示时区、端口和轮询间隔（秒），不自动打开浏览器
python backend.py serve --timezone Asia/Shanghai --port 9000 --interval 1 --no-open

# 指定日志目录；--root 可重复使用
python backend.py serve --root /path/to/sessions --root /path/to/archived_sessions

# 指定供应商显示名配置
python backend.py serve --providers /path/to/providers.json

# 导出按日期、供应商、模型汇总的数据
python backend.py export --days 30 --format json --output usage.json
python backend.py export --days 30 --format csv --output usage.csv
```

`--days 0` 表示全部历史；`--db` 可指定数据库路径。若放到工作空间内，删除该目录也会删除对应历史。旧浏览器版项目目录中的数据库可通过 `--db /旧路径/codex-token-dashboard.sqlite3` 原地迁移，或在停用旧软件后复制到独立数据目录。

### 本地 API

| 路径 | 用途 |
| --- | --- |
| `GET /` | 看板页面 |
| `GET /api/health` | 扫描健康状态、记录数和历史库信息 |
| `GET /api/dashboard?days=30&provider=openai&workspace=...&model=...` | 按筛选条件返回聚合数据 |
| `GET /api/events` | SSE 实时更新流 |

服务默认只监听回环地址，不要在不可信网络上使用 `--host 0.0.0.0`。更多安全说明见 [SECURITY.md](SECURITY.md)。

## 应用更新

1.3.0 起的发行桌面版启动时会后台检查 GitHub Releases，也可点击窗口右上角“检查更新”。发现更新后由用户点击“立即更新”，下载并校验 SHA-256、文件清单和源码信息，再退出并重启；不会静默安装，无需 GitHub 登录。

- 更新保留统计数据库、主题设置及供应商配置；新版启动确认后自动删除旧程序回滚目录、更新包和安装暂存文件。之前成功更新留下的这些文件也会在新版启动时清理。
- 下载失败、校验不符或目录不可写时不关闭当前软件；新版启动未确认时尝试恢复旧程序。
- 同一版本号的新构建也能通过构建编号识别。
- 1.2.0 及更早版本需先手动安装 1.3.0 或更新版本，之后可在应用内更新。

## 开发与构建

### 项目结构

```text
backend.py              日志解析、持久历史、聚合统计、HTTP API 与 SSE
desktop.py              桌面窗口、主题偏好、数据管理与原生 CSV 保存
pricing.py              内置参考价格和模型别名；用户价格规则保存在 SQLite 历史库
updater.py              更新检查、下载与校验
update_helpers.py       程序替换、重启与失败恢复
web/                    共用前端
tests/                  单元与回归测试
build_desktop.py        干净暂存、验证与跨平台打包入口
publish_update.py       Release 发布与更新清单
install.ps1 / install.sh 终端一键安装与再次安装升级
VERSION                 共用版本号
```

### 验证

在仓库根目录运行：

```sh
python -m unittest discover -s tests -v
node --check web/app.js
```

测试涵盖新旧日志、供应商 / 模型切换、重复 response、重扫、归档、源文件删除后的历史保留、迁移与空间回收、时区、聚合、HTTP API 和 SSE。

### 本地构建

安装构建依赖及 Node.js。Windows 与 Mac 必须分别在各自系统构建；Mac 需要原生 arm64 Python。本项目 CI 使用 Python 3.14 和 Node.js 22。

Windows x64：

```powershell
python -m pip install -r requirements-build.txt
python build_desktop.py --output-dir release
```

Apple Silicon Mac：

```sh
python3 -m pip install -r requirements-build.txt
sh build-macos.sh
```

构建脚本将源码复制到干净暂存目录，排除个人配置、数据库和旧构建产物，在副本中验证并打包。输出包含 ZIP 和 `*.build-manifest.json`，清单记录源码摘要、版本、平台和文件校验信息。

### GitHub Actions

[构建工作流](.github/workflows/build-desktop.yml) 在推送到 `main`、Pull Request 或手动运行时，同时构建 Windows x64 和 macOS arm64。产物可在 **Actions → Build desktop packages → 对应运行 → Artifacts** 下载。

两端构建使用同一个提交，`source_digest` 应一致。工作流在各系统实际执行终端安装与再次安装检查；两端都成功后，`main` 分支发布完整 Release、`update.json` 和两个终端安装脚本。因此直接修改 `main` 的 README 也会触发构建及发布。

## 版本摘要

| 版本 | 主要变化 |
| --- | --- |
| 1.8.4 | 点击「关联 GitHub」可自动查找来源，并按文件内容核对候选仓库 |
| 1.8.3 | 增加技能简介翻译、GitHub 更新与安装包精简 |
| 1.8.2 | 修复 Codex 技能导入后的安装状态与路径识别，并拦截同名重复安装 |
| 1.8.1 | 新增独立的 Codex 与 Hermes 全局技能工作区，支持导入、部署、预设、备份恢复和 Git 同步 |
| 1.8.0 | 更新深浅主题、侧栏和全局筛选，优化总览、趋势、模型对比和桌面横屏布局 |
| 1.7.2 | 支持 Hermes 用量数据源与来源筛选、累计调用数加权；补全 DeepSeek 模型价格别名及 Hermes 独立缓存桶计价 |
| 1.7.1 | 自动刷新兜底与失败重试；更新后保留自定义布局；缓存命中率、会话与上下文窗口可视化；仪表盘视觉优化 |
| 1.7.0 | 单次请求速度、自动扫描与自定义模块布局 |
| 1.6.1 | 总览、趋势、用量明细及价格数据分栏整理 |
| 1.6.0 | 自定义价格与历史重算；首字延迟、缓存拆分、请求与代理分析；日期比较及扫描控制 |
| 1.4.2 | 成功更新及重复安装后自动清理旧程序备份、更新包和安装暂存文件 |
| 1.4.1 | 深色主题统一配色与层级；自定义历史保存位置；预览和确认清理指定天数前的数据 |
| 1.4.0 | 独立持久历史；日志删除后保留已采集用量；迁移备份与空间回收 |
| 1.3.0 | 应用内检查、下载并重启更新；失败恢复；版本号统一读取 `VERSION` |
| 1.2.0 | 统计完整性和扫描恢复改进；完整快照去重；CSV 公式防护 |
| 1.1.0 | 旧日志计量、跨文件去重、日期范围修正；明细分页与主题保存 |

## 来源与许可

界面和指标设计参考 `fuyi-git/token-dashboard` 的公开思路；该项目在审查时没有许可证，本项目未复制其代码。数据适配和实时架构参考了 MIT 许可的 `xiufengsun/TokenTracker` 与 `nateherkai/token-dashboard`。

具体说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。本项目采用 [MIT License](LICENSE)。
