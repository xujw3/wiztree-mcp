# wizTree MCP

<p align="center">
  <strong>简体中文</strong> | <a href="README.en.md">English</a>
</p>

<p align="center">
<img width="50%" alt="Immagine Codex 22 ago 2026, 11_20_52" src="https://github.com/user-attachments/assets/41ac94ed-4db3-4fff-a39b-894fe73800bd" />
</p>

## 工作原理

wizTreeMCP 是一个基于 Python 的 **MCP** 服务，让大模型直接驱动 [WizTree](https://antibody-software.com/wiztree) 进行磁盘空间分析。
接入 Claude Code、Cursor 或 DeepSeek Harness 后，你可以直接用自然语言提问：
*“C 盘是什么占了空间？”*、*“找出 Downloads 里大于 1 GB 的文件”*、
*“这个目录里视频占了多少？”*、*“有哪些可以清理的 Python / npm / Docker 缓存？”*

**非常适合用于清理 WSL、Python、Docker、npm 等闲置缓存；配合本地模型使用隐私性更佳。**

项目采用模块化架构，核心实现位于 [`wiztree_core/`](wiztree_core/)，[`wiztree_mcp.py`](wiztree_mcp.py) 作为兼容门面与启动入口。由于 WizTree 仅支持 Windows，本服务仅在 **Windows** 上运行。

<img width="100%" alt="Immagine Codex 22 ago 2026, 12_10_34" src="https://github.com/user-attachments/assets/bbd35d4e-aae7-4d5d-a6b5-95a94874e674" />

WizTree 没有编程 API，但它提供了命令行导出 CSV 的能力。本服务正基于此工作：

```
LLM (MCP 客户端) --stdio--> wiztree_mcp.py --CLI--> WizTree64.exe
                                   |                      |
                                   |<-- CSV + 文件类型表 --+
                                   |
                  快路径流式解析 CSV  <--+
                  + 后台 SQLite (.db) --+ (默认 >= 25,000 行自动异步建索引)
```

一次扫描只运行**一遍**，结果保存为本地 CSV *快照*（同时通过 `/exportfiletypes` 附带导出原生文件类型汇总表）。对于大快照（默认 `>= 25,000` 行），扫描或导入完成后会立即在**后台守护线程**中异步构建 SQLite 索引（`.db`）：`wiztree_scan` 无需等待建索引即可立刻返回，索引构建期间的查询自动走快路径流式解析，就绪后查询耗时降至毫秒级。

服务端会自动发现 `WizTree64.exe`：依次检查 `WIZTREE_EXE` / `WIZTREE_DIR`、便携版目录、标准 `Program Files` 路径、Windows 注册表（`Uninstall`、`WizTreeMFT` 文件关联、`App Paths`）、`PATH`、Scoop/Chocolatey/WinGet，以及当前已打开的 WizTree GUI 进程。

快照会自动复用：如果已经扫描了 `C:\`，随后再询问 `C:\Users\me\Downloads`，服务端会直接复用已有快照，无需重复扫盘。

---

## 安装

需要 Python 3.10+。

```bash
cd wiztree-mcp
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

只要本机已安装 WizTree（无论是否在 C 盘）或位于便携目录中，服务都会自动发现 `WizTree64.exe`；若未检测到，可通过 `WIZTREE_EXE` 或 `WIZTREE_DIR` 环境变量手动指定。

---

## 接入 Claude Code

一条命令即可完成合并注册，无需手动改 JSON：

```bash
claude mcp add wiztree --scope user -- "C:\path\to\wiztree-mcp\.venv\Scripts\python.exe" "C:\path\to\wiztree-mcp\wiztree_mcp.py"
```

`--scope` 决定配置保存位置：

| Scope | 生效范围 | 适用场景 |
| --- | --- | --- |
| `user` | 所有目录 | 绝大多数情况推荐 |
| `project` | 在当前目录写入 `.mcp.json` | 团队共享配置 |
| `local`（默认） | 仅自己、仅当前目录 | 临时测试 |

验证：

```bash
claude mcp list
```

完成后**退出并重启 `claude`**：MCP 服务仅在会话启动时连接，不支持热加载。
会话内工具名类似 `mcp__wiztree__wiztree_scan`，无需手动输入工具名，直接问 *“D 盘是什么占了空间？”* 即可。

如果不想用 CLI 而是想手写项目级 `.mcp.json`，结构与下方 Cursor 示例完全一致；首次打开会话时 Claude Code 会要求确认信任该配置。

---

## 接入 Cursor

<p align="center">
<img width="70%" alt="Gemini_Generated_Image_pzvhkrpzvhkrpzvh" src="https://github.com/user-attachments/assets/5b121bf7-047e-4dcd-a667-e50dd209ed08" />
</p>

打开 Cursor MCP 设置（`Settings → MCP → Add new MCP server`），或手动编辑 `%USERPROFILE%\.cursor\mcp.json`（全局）/ 项目内的 `.cursor\mcp.json`：

```json
{
  "mcpServers": {
    "wiztree": {
      "command": "C:\\path\\to\\wiztree-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\wiztree-mcp\\wiztree_mcp.py"],
      "env": {
        "WIZTREE_EXE": "C:\\path\\to\\WizTree64.exe"
      }
    }
  }
}
```

请务必指向 `.venv\Scripts\python.exe` 而非系统 `python`，这样无需激活虚拟环境也能找到全部依赖。

[`cursor-mcp.json`](cursor-mcp.json) 提供了可参考的模板片段（复制后请替换为你的实际路径）。

也可以直接运行安装脚本——它会自动探测 WizTree 路径、保留已有其他 MCP 服务并自动备份：

```bash
.venv\Scripts\python.exe install_mcp.py
```

重启 Cursor 后，在 MCP 列表中应能看到包含 18 个工具的 `wiztree`。注意必须使用 **Agent** 模式，Ask 模式不会调用 MCP 工具。

---

## 接入 DeepSeek Harness

DeepSeek Harness（`dsh`）不使用 `mcpServers` JSON 结构，而是在 YAML（`cordis.patch.yml`）中以 `@deepseek-ai/dsh-mcp-client` **插件实例**的方式挂载每个 MCP 服务。

| | Claude Code / Cursor | DeepSeek Harness |
| --- | --- | --- |
| 格式 | JSON | YAML |
| 文件 | `mcp.json` / `.mcp.json` | `cordis.patch.yml` |
| 结构 | `mcpServers` 对象 | 顶层插件**列表** |
| 单个服务 | 对象中的一个键 | `name: '@deepseek-ai/dsh-mcp-client'` 条目 |
| 传输协议 | 隐式 | 显式声明 `transport: stdio` |

要添加到列表中的配置如下：

```yaml
- id: mcp-wiztree
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: wiztree
    transport: stdio
    command: C:\path\to\wiztree-mcp\.venv\Scripts\python.exe
    args:
      - C:\path\to\wiztree-mcp\wiztree_mcp.py
    env:
      WIZTREE_EXE: C:\path\to\WizTree64.exe
      WIZTREE_MCP_CACHE: D:\Cache\wiztree-mcp
      PYTHONUTF8: '1'
    toolCallTimeoutMs: 900000
```

[`dsh-cordis-patch.yml`](dsh-cordis-patch.yml) 提供了配置模板（复制后请替换为实际路径）。你也可以直接在 DeepSeek Harness 图形界面表单里填写命令、参数和环境变量 JSON（如果 C 盘较紧，强烈建议把 `WIZTREE_MCP_CACHE` 指向 D 盘并加上 `PYTHONUTF8: "1"`）。

配置文件放置于 profile 的 `cordis.patch.yml` 或主目录（`$DSH_HOME`，默认 `~/.dsh`），可用 `dsh --dump-config` 检查最终生效配置。

三个关键注意事项：

- **`toolCallTimeoutMs: 900000`。** 默认超时仅 60000 ms（1 分钟），非提权扫全盘或大文件全量查重容易被中途掐断。
- **YAML 中的 Windows 路径不要用双引号。** 双引号会解释转义字符（如 `\U` 报错）；不加引号或使用单引号可保持反斜杠字面量。
- **工具名格式**为 `mcp__wiztree__wiztree_scan` 等，与 Claude Code 一致。

DeepSeek Harness 仍处于开发者预览阶段，如格式有变动请参考 [官方 MCP 文档](https://deepseekdocs.com/en/docs/features/mcp)。

---

## 工具列表（共 18 个）

| 工具 | 说明 |
| --- | --- |
| `wiztree_info` | 查看正在使用的 WizTree 路径、版本、提权状态、兼容层标记、SQLite 阈值、后台索引任务数及缓存目录。排障时优先调用。 |
| `wiztree_list_drives` | 列出 Windows 逻辑驱动器容量、已用与可用空间（已防空光驱弹窗和离线网络盘卡死）。 |
| `wiztree_scan` | 扫描驱动器、文件夹或 `.mft`/`.csv` 文件并缓存快照（同次扫描附带导出原生 `/exportfiletypes` 汇总表）。支持单遍摘要及 `all_dates`、`all_sizes`、`mft_rec_no`、`filter_full_path`、`max_depth`。 |
| `wiztree_top_files` | 列出最大或最老的文件（支持 `older_than_days` 与 `sort_by`: `size` / `allocated` / `modified` / `accessed` / `created`）。 |
| `wiztree_top_folders` | 列出最大、文件最多或空目录（支持 `sort_by`: `size` / `allocated` / `own_size` / `files` / `folders`、`empty_only`）。 |
| `wiztree_folder_breakdown` | 按层级查看单个目录的直接子项（子目录和文件混排），准确按逻辑/分配大小排序并计算占比。 |
| `wiztree_file_types` | 按扩展名统计占用（全快照直接读取原生 `/exportfiletypes` 汇总表，含 Windows 文件类型描述，毫秒级返回）。 |
| `wiztree_search` | 按通配符（`*.iso`）、裸词（名称或完整路径子串匹配）或正则表达式搜索。 |
| `wiztree_duplicates` | 并发重复文件检测，自动按 `(st_dev, st_ino)` 剔除 NTFS 硬链接别名。`<= 128 KB` 文件全量哈希，更大文件采样头/中/尾各 64 KB（`verify="full"` 时全文件校验）。 |
| `wiztree_treemap` | 渲染 WizTree PNG 树状图，显式传递 CLI 开关；未过滤的匹配快照可直接免 UAC 复用绘制。 |
| `wiztree_export_csv` | 原始 CSV 导出，完整开放 WizTree 4.35 CLI 参数（含 `/exportfiletypes`、`/sortbyfiletypes`、`/exportdrivecapacity`）。 |
| `wiztree_dump_mft` | 提权调用 `/dumpmftfile` 将 NTFS 卷的原始 MFT 转储为 `.mft` 文件，后续可通过 `wiztree_scan` / `wiztree_treemap` / `wiztree_export_csv` 永久免 UAC 离线分析。 |
| `wiztree_diff` | 对比两次快照，列出增长/缩小的目录及新增/删除的文件。 |
| `wiztree_gui_state` | 读取当前打开的 WizTree 窗口状态：已加载目标、盘符下拉框、标签页与状态栏。 |
| `wiztree_open_gui` | 打开 WizTree 图形界面（分离 stdio 管道，支持可选 `admin=true`）并立即返回。 |
| `wiztree_import_csv` | 将 GUI 导出的 CSV 注册为可查询快照（不会修改或删除原文件）。 |
| `wiztree_list_scans` | 查看已缓存快照，含提权标记、索引状态（`yes`/`building...`/`no`）、文件类型表及过滤状态。 |
| `wiztree_clear_cache` | 清理快照、安全取消进行中的后台索引、删除侧车 `.db`/`.filetypes.csv` 及缓存的 Treemap PNG（永不删除用户导入的 CSV）。 |

所有查询类工具都接受 `path`、`refresh`、`max_age_minutes`、`admin`、`filter`、`filter_exclude`、`timeout_seconds`，没有可用快照时会自动触发扫描，无需每次先调 `wiztree_scan`。

---

## 与 WizTree GUI 协同使用

你可以一边开着 WizTree 窗口浏览，一边在对话里向 AI 提问。

WizTree 使用 `TVirtualDrawTree` 自绘控件展示文件列表：从进程外部看只是像素而非文本，因此**无法直接读取屏幕上的结果行**。但窗口通过常规 Win32 消息暴露了**当前指向的目标路径**：

```
1. WizTree window (pid 58140)
   Title           : [C:\Users\...\wiztree mcp test]  - WizTree
   Loaded target   : C:\Users\...\wiztree mcp test
   Drive selector  : <选择文件夹...>
   Available       : [C:] 系统 , [D:] 存储 , <选择文件夹...>, ...
   Tabs            : 文件查看, 树查看
```

使用流程：在 GUI 中点选 `[D:]` → 在对话里问 *“这里是什么占了空间？”* → `wiztree_gui_state` 读取当前窗口目标 `D:` → 后续工具直接分析 `D:`，无需手输路径。

两种与 GUI 共享数据的方式：
- **自动重新扫描（零操作）**：服务端自动对 GUI 当前目标执行扫描。
- **CSV 交接（瞬间完成）**：在 GUI 中执行 `文件 > 导出`，再调用 `wiztree_import_csv`，无需重扫且可继承管理员 MFT 扫描结果。

注意：`WizTree64.exe path.csv` 仅在无头模式（带 `/export` 或 `/treemapimagefile`）下加载 CSV；不带参数直接打开不会在 GUI 中加载该 CSV，需在界面下拉框选择 `<CSV 文件>`。

---

## 快速扫描：`admin` 与离线 `.mft`

在 NTFS 卷上，WizTree 可直接读取 **MFT**，因此全盘扫描只需数秒，但需要管理员权限：

- **非提权进程**：回退为递归目录遍历。全盘扫描 `C:\` 可能需要几分钟，单个目录通常依然很快（约 50 万文件 5 秒内）。
- **`admin: true`**：服务端以管理员权限启动 WizTree 并等待真实进程结束；若 MCP 客户端本身未提权，会触发 **Windows UAC 确认框**（取消会返回可读错误）。
- **离线 `.mft` 工作流**：执行一次 `wiztree_dump_mft(path="C:")` 保存 `.mft` 文件，之后即可将其传给 `wiztree_scan`、`wiztree_treemap` 或 `wiztree_export_csv` 反复离线分析，不再弹 UAC。

如果经常扫描全盘，可以直接以管理员身份启动 MCP 客户端，服务端会继承提权，所有全盘扫描均可无弹窗秒级完成。调用 `wiztree_info` 可确认当前是否已提权。

---

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WIZTREE_EXE` | 自动发现 | `WizTree64.exe` 完整路径。 |
| `WIZTREE_DIR` | — | 包含可执行文件的目录，`WIZTREE_EXE` 的替代项。 |
| `WIZTREE_MCP_CACHE` | `%LOCALAPPDATA%\wiztree-mcp` | CSV 快照、SQLite 索引和 Treemap PNG 存放目录（C 盘紧张时建议改到其他盘）。 |
| `WIZTREE_MCP_MAX_SCANS` | `12` | 最多保留的快照数量，超出后自动淘汰最旧的。 |
| `WIZTREE_MCP_MAX_TREEMAPS` | `20` | 最多保留的缓存 `treemap-*.png` 数量。 |
| `WIZTREE_MCP_SQLITE_THRESHOLD` | `25000` | 触发后台守护线程异步构建 SQLite 索引的行数阈值。 |

---

## 测试

启动回归与离线单元测试（无 UAC 弹窗、无需真实扫盘）：

```bash
.venv\Scripts\python.exe -m unittest test_launch.py test_unit.py -v
```

端到端 stdio 冒烟测试：

```bash
.venv\Scripts\python.exe test_smoke.py
```

会像 MCP 客户端一样通过 stdio 拉起服务、自动发现 WizTree、生成含空格与逗号的测试目录，并逐一验证全部 18 个工具。

使用真实目录测试：

```bash
.venv\Scripts\python.exe test_manual.py "C:\Users\me\AppData\Local"
```

---

## 实现细节与实战踩坑

适配 WizTree 4.32–4.35 CLI 过程中验证出的关键细节：

- **CSV 表头会本地化。** 中文下第一列为 `文件名称`，意大利语为 `Nome file`。前 7 列顺序固定，扩展列（`DRIVECAPACITY`、`CREATEDDATE`、`MFTRECNO` 等）保持稳定的大写 ASCII 列名。解析器对前 7 列按位置、扩展列按名称取值。
- **参数值内不能自带引号。** 通过 `subprocess` 传入 `/export="C:\out.csv"` 会导致 WizTree 弹出不可见的模态错误框并永久挂起；必须传裸值 `/export=C:\out.csv`，交由 Python 为 `CreateProcess` 处理引号。
- **无扩展名文件的尾部圆点。** WizTree 4.32 会把 `payload` 导出为 `payload.`，而 WizTree 4.35 不再附加尾部圆点；解析器已同时兼容两种版本。
- **WizTree 可直接重读自身导出的 CSV 与 MFT。** 将 `.csv` 或 `.mft` 作为目标传入即可直接渲染 Treemap 或离线再次导出，无需重扫磁盘或再次提权。
- **路径不存在时退出码仍为 0 且无输出文件。** 不能只看退出码，必须校验超时、退出码及输出文件是否存在。
- **全局互斥锁（`WizTreeMutex`）。** CLI 调用通过锁串行化执行。
- **重复文件查找仅存在于 GUI。** 没有 CLI 开关可调用 WizTree 内置查重，因此 `wiztree_duplicates` 基于快照按大小分组，通过 `os.stat` `(st_dev, st_ino)` 跳过硬链接，并多线程并发哈希同大小候选文件。
- **`/exportlimit=N`** 仅按遍历顺序截断前 N 行而非全局 Top-N，因此排序由本服务端通过有界堆或 SQLite 索引完成。
- **`/sortby` 取值：** `0` 文件名、`1` 大小降序、`2` 分配大小降序、`3` 修改时间降序。
- **AppCompat `RUNASADMIN` 兼容层。** 若 Windows 在 `AppCompatFlags\Layers` 中给 `WizTree64.exe` 标记了 `RUNASADMIN`，非提权启动会报 `WinError 740`。服务会自动携带 `__COMPAT_LAYER=RunAsInvoker` 重试非提权调用。
- **非提权模式下的 `MFTRECNO` 是合成序号。** 因此硬链接去重严格依赖 `os.stat` `(st_dev, st_ino)`。
- **`/filter` 高级语法。** 支持通配符、`|`（或）、空格（与）以及大小过滤（如 `>100m` 或按分配大小 `a>100m`）。

---

## 致谢与许可证

MIT 许可证。原项目由 [AlessandroBonomo28/wiztree-mcp](https://github.com/AlessandroBonomo28/wiztree-mcp) 创建。WizTree 是 [Antibody Software](https://antibody-software.com/wiztree) 的软件，遵循其自有许可协议；本项目仅调用其命令行接口。
