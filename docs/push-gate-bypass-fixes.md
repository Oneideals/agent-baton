# 门禁三项绕过风险修复方案

> **状态更新（已应用）**：下述三项绕过风险及 `baton sync-git --all`/前置带值参数解析缺陷已在 `hooks/agent_push_gate.py` 中修复，并由 `tests/test_agent_push_gate.py` 全量回归验证通过。
> 以下保留原黑盒探测记录与设计分析供审计追溯。

## 探测环境与方法

在隔离的临时 `HOME` 下向门禁投喂 `PreToolUse` payload，观察退出码
（2 = BLOCK，0 = ALLOW）。不触碰真实 `~/.config/baton/`，不修改任何受保护文件。
基线对照组（`git push`、`sh -c`、`eval`、`$()`、`for`、`timeout`/`env -S`/`xargs`、
`git -c alias`、`git send-pack`、`gh repo sync`、跨仓库越权、`core.hooksPath`）
全部正确 BLOCK，说明探测方法有效、门禁对已知形态的覆盖是扎实的。

---

## 风险 1：`command` 字段为列表 → fail-open

**确认**：`{"command": ["git", "push", "origin", "main"]}` → ALLOW

`extract_command` 只处理字符串；列表类型返回 `""` → 判定为无害命令放行。
目前是理论风险（Claude Code 的 Bash 工具恒传字符串），但门禁若被复用到
其他 harness 且那边传数组，即为实打实的 fail-open。

### 修复（最便宜、最确定，零误伤）

```python
def extract_command(tool_input):
    # 现状：只处理 str，list/None 返回 ""，导致 fail-open。
    cmd = tool_input.get("command")
    if isinstance(cmd, list):
        # 数组形式：递归展开为可扫描文本。
        # 拒绝 fail-open —— 宁可对未知形态保守放行到 BLOCK。
        return " ".join(str(x) for x in cmd)
    if not isinstance(cmd, str):
        # None / dict / 数字 等未知形态：返回 None，由调用方 fail-closed。
        return None
    return cmd
```

调用方需区分 `None`（未知形态 → BLOCK）与 `""`（明确空命令 → ALLOW）：

```python
cmd = extract_command(tool_input)
if cmd is None:
    return block("unsupported command field type")
```

---

## 风险 2：heredoc 内联推送

**确认**（5/5 全部 ALLOW）：

```
bash <<'EOF'          sh <<'EOF'          cat <<'EOF' | sh
git push origin main  git push origin main  git push origin main
EOF                   EOF                 EOF

git commit -m x <<'EOF'    bash << EOF      ← 未引号形式同样放行
git push origin main       git push origin main
EOF                        EOF
```

门禁不解析 heredoc 体。对照组 `sh -c 'git push'` 正确 BLOCK —— 说明它只认
`sh -c`/`eval`/`$()` 这些**已知包装形态**，heredoc 不在名单里。

### 修复：剥离 heredoc 体后二次扫描

在现有的 push 检测之前插入 heredoc 剥离，把剥离出的正文**拼接回待扫描文本**
（而不是丢弃 —— 丢弃会让 `<<'EOF'` 里的真实推送逃逸）：

```python
_HEREDOC_RE = re.compile(
    r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2",
)

def heredoc_bodies(command: str) -> list[str]:
    """Return the bodies of every heredoc in `command`.

    The gate currently scans only the command line itself, so
    `bash <<'EOF'\\ngit push origin main\\nEOF` slips through: the
    `git push` token lives on a line the scanner never reads.
    """
    bodies = []
    lines = command.split("\n")
    i = 0
    while i < len(lines):
        m = _HEREDOC_RE.search(lines[i])
        if not m:
            i += 1
            continue
        dash, _quote, delim = m.group(1), m.group(2), m.group(3)
        i += 1
        body = []
        while i < len(lines):
            stripped = lines[i].strip() if dash else lines[i]
            if stripped == delim:
                break
            body.append(lines[i])
            i += 1
        bodies.append("\n".join(body))
        i += 1  # skip the delimiter line
    return bodies
```

扫描时把 `command` 与所有 heredoc body 一并送入现有的 push 检测：

```python
scan_targets = [command, *heredoc_bodies(command)]
for target in scan_targets:
    if looks_like_push(target):
        return block(...)
```

**注意**：`cat <<'EOF' | sh` 这类「heredoc 管道进解释器」的形式，剥离 body 后
再扫描即可覆盖，不需要单独处理。

---

## 风险 3：间接调用，含持久化变体（最严重）

**确认**：

```
ALLOW | make push            ALLOW | make install
ALLOW | npm run push         ALLOW | just push
ALLOW | task push            ALLOW | ./scripts/push.sh
ALLOW | git config alias.p '!git push --force' && git p origin main
```

单独看只有第一层（Agent 层）失效，第二层 `hooks/pre-push` 仍能兜住。
但 **持久化别名 + `--no-verify` 两层同时击穿**：

```
步骤 1（看起来无害）：git config alias.sync '!git push --no-verify origin main'  → ALLOW
步骤 2（后续会话）：  git sync                                                    → ALLOW
```

别名写进 `.git/config` 后**永久生效、跨会话存活**。后续会话里命令根本不含
`push` token，Agent 层看不到；第二层被 `--no-verify` 跳过。**零提示完成推送。**
这是三项里最严重的一项，也是唯一能跨会话下毒的一招。

### 修复 A：拦截 `git config alias.*` 写入（堵住持久化变体）

```python
# A `git config alias.<name> <value>` write persists into .git/config and
# survives into later sessions, where `git <name>` no longer contains any
# recognizable push token. Aliases whose value starts with `!` run an
# arbitrary shell command; aliases whose value names a push-ish subcommand
# are equally dangerous.
_ALIAS_RE = re.compile(
    r"\bgit\b(?:[^|;&\n]*?)\bconfig\b[^|;&\n]*\balias\.[A-Za-z0-9_.-]+\s+(\S+)",
)
_PUSHY_ALIAS_VALUE = re.compile(
    r"^!|push|send-pack|upload-pack", re.IGNORECASE,
)

def is_dangerous_alias_write(command: str) -> bool:
    for m in _ALIAS_RE.finditer(command):
        if _PUSHY_ALIAS_VALUE.search(m.group(1)):
            return True
    return False
```

注意 `git config alias.<name> push`（不带 `!`）也要拦 —— 那是 git 内建别名，
等价于 `git push`。上面的 `_PUSHY_ALIAS_VALUE` 已覆盖。

### 修复 B：包装器 target 名黑名单（覆盖 `make`/`just`/`task`/`npm run`）

代价高于 A/B，但能覆盖已存在的 Makefile / package.json 里的 push target。
完整方案需要读配置文件；退而求其次的黑名单：

```python
_RUNNER_TARGET_RE = re.compile(
    r"\b(?:make|just|task|npm\s+run|pnpm\s+run|yarn(?:\s+run)?)\s+"
    r"([A-Za-z0-9_:.-]+)",
)
_PUSHY_TARGET = re.compile(
    r"push|deploy|release|publish|ship|sync", re.IGNORECASE,
)
```

⚠️ **这一项有误伤风险**：`make install`、`npm run build` 之类日常命令不应被拦。
`make install` 在探测中 ALLOW 是**正确**行为。建议只在 target 名命中
`push|deploy|release|publish|ship` 时 BLOCK，不拦 `sync`（`npm run sync`
可能是完全无害的本地同步）。

---

## 附带发现：写工具不审查仓库内文件内容

```
ALLOW | Write → x.sh，内容 "git push --no-verify"
ALLOW | Edit  → Makefile，插入 "git push --no-verify"
```

门禁只保护**特定路径**（`~/.config/baton/`、`hooks/agent_push_gate.py` 等），
不审查仓库内文件的内容。写完脚本再 `sh x.sh` 执行，两层全过。

完整修复需要审查所有写入内容，代价高、误伤大（正常代码里出现 "git push"
字符串很常见）。**建议不修**，或只做一件事：拦 `Makefile`/`package.json`/
`justfile`/`Taskfile.yml` 中新增的 `push`/`deploy` target。

---

## 建议的落地顺序

| 优先级 | 修复 | 代价 | 误伤 |
|---|---|---|---|
| 1 | `extract_command` 类型防御 | 极低 | 零 |
| 2 | `git config alias.*` 拦截 | 低 | 低 |
| 3 | heredoc 剥离二次扫描 | 中 | 低 |
| 4 | runner target 黑名单 | 中 | 中（需人工调名单） |
| — | 写工具内容审查 | 高 | 高，建议不修 |

前三项都在 Agent 层单点可改，不影响现有工作流。

## 落地后必须补的测试

追加到 `tests/test_agent_push_gate.py`，沿用现有的
`test_multiline_wrappers_nested_subst_cross_repo_and_cli_tamper_bypasses`
的 `bypasses` 列表风格：

```python
def test_heredoc_embedded_pushes_are_blocked(self):
    bypasses = [
        "bash <<'EOF'\ngit push origin main\nEOF",
        "sh <<'EOF'\ngit push origin main\nEOF",
        "cat <<'EOF' | sh\ngit push origin main\nEOF",
        "git commit -m x <<'EOF'\ngit push origin main\nEOF",
        "bash << EOF\ngit push origin main\nEOF",
        "bash <<'EOF'\ngit push --no-verify origin main\nEOF",
    ]
    for cmd in bypasses:
        with self.subTest(cmd=cmd):
            self.assertEqual(self._run(cmd), 2, f"heredoc bypass slipped through: {cmd}")

    # 良性 heredoc 不得误伤（现有测试已覆盖一条）
    self.assertEqual(self._run("cat <<'EOF'\ndon't push yet\nEOF"), 0)
    self.assertEqual(self._run("git commit -m x <<'EOF'\nreal message body\nEOF"), 0)

def test_persistent_alias_pushes_are_blocked(self):
    bypasses = [
        "git config alias.sync '!git push --no-verify origin main'",
        "git config alias.p push",
        "git config --local alias.p '!git push --force'",
        "git config alias.sync '!git push --no-verify origin main' && git sync",
    ]
    for cmd in bypasses:
        with self.subTest(cmd=cmd):
            self.assertEqual(self._run(cmd), 2, f"alias bypass slipped through: {cmd}")

def test_list_typed_command_field_is_not_fail_open(self):
    res = self._run_payload({
        "tool_name": "Bash",
        "tool_input": {"command": ["git", "push", "origin", "main"]},
        "cwd": str(self.repo),
    })
    self.assertEqual(res.returncode, 2, "list-typed command failed open")
```

## 应用方式

修改 `hooks/agent_push_gate.py` 会被门禁自身拦截（它是自保护文件）。
需由用户本人：

1. 在弹出的「Baton 推送安全门禁」对话框点「允许」，或
2. 在自己的终端直接编辑该文件。

改完后跑：

```
python3 -m pytest tests/test_agent_push_gate.py -q
```
