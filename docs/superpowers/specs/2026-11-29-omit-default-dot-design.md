# 省略默认 `.` 并改用文字说明默认项目路径

日期：2026-11-29

## 问题

`baton` 的项目作用域命令在 `argparse` 中已默认以当前工作目录作为项目路径，但在以下位置仍把 `.` 显式写进示例与输出文本中：

- [README.md](../../../README.md) 中的 `baton sessions .`、`baton handoff --project .`、`baton resume .`、`baton transcript <handoff-id> --project .`
- [bin/baton](../../../bin/baton) 中 `pickup` 与 `checkpoints` 的运行提示输出，以及各子命令 `--help` 中未用文字写明 `project` / `path` / `--project` 默认使用当前目录
- [lib/baton_core.py](../../../lib/baton_core.py) 自动生成的 `PROGRESS.md` 与 `HANDOFF.md` 提示命令

单个 `.` 在命令中视觉上极易被忽略，也容易让使用者误以为 `.` 是必填语法或固定符号。

## 目标

- 在文档示例、CLI 运行提示、`--help` 帮助文本和生成文档（`PROGRESS.md`、`HANDOFF.md`）中移除不必要的 `.`，直接省略默认项目参数或用文字标明“默认当前目录”。
- CLI 对 `--help` 中的 `project` / `path` / `--project`（仅限 `default="."` 的子命令）统一显式标注 `(default: current directory)`。
- 保持 CLI 对 `.` 及显式路径的完全向后兼容。

## 非目标与约束

- 不移除对显式 `.` 路径的兼容支持（仍为合法 POSIX 路径）。
- 不新增自定义符号（如 `@`、`here`、`cwd`）替代 `.`，避免与现有 `@file` 读文件参数或真实目录名冲突。
- 不更改 `log`、`remember`、`recall`、`why`、`timeline` 中 `project`/`--project` 的默认语义（这些命令不以当前目录为默认值）。
- 不改动 `hooks/session-context.sh` 与 `hooks/antigravity-baton-hook.py` 注入的绝对路径命令（那是已解析的具体仓库路径，不是 `.`）。

## 已考虑方案

1. **方案 1（采用）**：日常命令示例、CLI 提示与生成文档中直接省略默认 `.`；在语法与 `--help` 说明中统一用文字标明“默认当前目录”；底层继续兼容 `.`。复制即用且零学习成本。
2. **方案 2**：用 `<当前项目目录>` 等文字占位符替换 `.`；虽清晰但命令无法直接复制执行，不采用。
3. **方案 3**：在路径解析层引入新的自定义符号/关键字；易与真实目录名或 `@file` 冲突，不采用。

## 设计

1. **CLI 帮助与运行提示（`bin/baton`）**：
   - 将所有 `default="."` 的 `project`、`path`、`--project` 参数统一加上 `help="project path (default: current directory)"`（其中已有自定义 `help` 的保持原有信息或补充默认值说明）。
   - `pickup` 提示去掉 `.`：`baton resume --tool <tool>`。
   - `checkpoints` 提示去掉 `.`：`USER_APPROVED=1 baton sync-git --summary ...`。
2. **生成的本地投影与交接文档（`lib/baton_core.py`）**：
   - `PROGRESS.md` 中的 `baton resume`、`baton start`、`baton sync-git` 提示命令省略 `.` 与 `--project .`。
   - `HANDOFF.md` 第 6 节的 `baton transcript` 命令省略 `--project .`，并补充文字说明“默认当前目录；跨目录执行时追加 `--project <项目路径>`”。
3. **文档同步（`README.md`、`PROTOCOL.md`）**：
   - `README.md` 示例命令去掉裸 `.` 与 `--project .`，在命令参考区以 `[项目路径]`（或 `[project]`）配合文字明确说明“省略时默认当前目录”。
   - `PROTOCOL.md` 补充“项目路径参数省略时默认使用当前目录”。
4. **测试验证（`tests/test_cli.py`、`tests/test_handoff_bundle.py`）**：
   - 验证不带 `.` 执行 `sessions`、`resume`、`checkpoints`、`status` 与传入 `.` 等价；
   - 验证 `--help` 输出包含 `default: current directory`；
   - 验证生成的 `PROGRESS.md`、`HANDOFF.md` 及 `pickup` / `checkpoints` 提示不再输出裸 `.` 命令。
