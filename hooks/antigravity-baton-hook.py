#!/usr/bin/env python3
"""Antigravity PreInvocation Hook for Agent Baton.

Reads Antigravity hook input from stdin and outputs injected context steps
containing baton lease status and active long-term memories.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

BATON = os.path.expanduser("~/.local/bin/baton")


def main() -> None:
    # Always exit cleanly without failing the agent
    raw_input = sys.stdin.read()
    payload = {}
    if raw_input.strip():
        try:
            payload = json.loads(raw_input)
        except Exception:
            pass

    # On subsequent turns, inject a lightweight reminder to prevent attention drift across multi-turn sessions
    invocation_num = payload.get("invocationNum", 1)
    if invocation_num > 1:
        reminder = (
            "## 🎽 Agent Baton 交付纪律 (持续常驻)\n\n"
            "📌 本轮若涉及任何代码/文件修改，必须执行 `baton checkpoint` 打本地快照，"
            "并在回复末尾**强制附带【版本快照与回滚卡片】**（含快照 SHA、修改摘要与快捷回退指令）！严禁擅自 `--push`。"
        )
        print(json.dumps({"injectSteps": [{"ephemeralMessage": reminder}]}, ensure_ascii=False))
        return

    workspaces = payload.get("workspacePaths", [])
    cwd = workspaces[0] if workspaces else os.getcwd()

    if not os.path.exists(BATON) or not os.access(BATON, os.X_OK):
        print(json.dumps({"injectSteps": []}))
        return

    # Find git root
    root = ""
    try:
        res = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0:
            root = res.stdout.strip()
    except Exception:
        pass

    body_parts = []
    if root:
        body_parts.append(f"项目根目录: {root}\n")
        # baton status
        try:
            status_res = subprocess.run(
                [BATON, "status", root],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if status_res.stdout.strip():
                body_parts.append("[租约与状态]")
                body_parts.append(status_res.stdout.strip() + "\n")
        except Exception:
            pass

        # baton recall
        try:
            recall_res = subprocess.run(
                [BATON, "recall", "--project", root, "--limit", "8"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if recall_res.stdout.strip():
                body_parts.append("[活跃记忆: 全局 + 本项目]")
                body_parts.append(recall_res.stdout.strip() + "\n")
        except Exception:
            pass

        rule = (
            "【Baton 协作与交付硬性约定】\n"
            "1. 动手改代码前登记租约: `baton start --project <root> --tool antigravity --session <session-id> --summary '<任务>' --file <path1> <path2>`\n"
            "2. 每轮代码修改完成时: 执行 `baton checkpoint --project <root> --tool antigravity --summary '<需求简述>'` 打本地快照，并释放租约 `baton finish --project <root> ...`（严禁擅自 --push）\n"
            "3. 📌 每轮回复末尾必须附上【版本快照与回滚卡片】: 标明本轮快照 SHA、修改摘要与快捷回退指令（如 `baton rollback` 或指定 SHA），方便用户随时撤销！\n"
            "4. 用户若指示回退: 执行 `baton rollback [steps]` 或 `baton rollback --commit <sha>` 精准恢复\n"
            "5. 用户确认验证通过 / 明确指示提交时: 方可执行 5 段式正式发版推送(租约已在第 2 条释放,发版走 sync-git,再跑 finish 必报 no active lease): `USER_APPROVED=1 baton sync-git <root> --tool antigravity --summary '<type>(<scope>): <总结> [DONE]' --root-cause @<file> --release-note '<发布日志>' --file-note '<path>=<说明>' --verification '<验证证据>' --risk '<风险>' --rollback '<回滚方式>' [--squash]；五段正文强制检查，wip/checkpoint/chore(baton) 豁免]`（默认自动压缩本地 WIP，如需保留独立历史加 `--no-squash`）\n"
            "6. 沉淀关键认知/避坑经验: `baton remember --tool antigravity --key <stable-key> --category <lesson|decision|plan|preference> --text '<事实>' --project <root>`\n"
            "7. 严禁使用单行 `git commit -m` 绕过 5 段式发版标准。"
        )
    else:
        body_parts.append(f"当前不在 Git 项目内 (cwd: {cwd})\n")
        try:
            recall_res = subprocess.run(
                [BATON, "recall", "--limit", "8"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if recall_res.stdout.strip():
                body_parts.append("[活跃全局记忆]")
                body_parts.append(recall_res.stdout.strip() + "\n")
        except Exception:
            pass

        rule = "当前不在 Git 项目内，改动非项目文件时记录: `baton workbench --tool antigravity --file <绝对路径> --summary '<说明>'`。"

    content_body = "\n".join(body_parts)
    if len(content_body) > 4000:
        content_body = content_body[:4000] + "\n...(已截断; 需要更多请运行 baton recall)"

    message = (
        "## 🎽 Agent Baton 上下文 (PreInvocation 自动注入)\n\n"
        f"{content_body}\n\n"
        f"{rule}\n\n"
        "注意：以上为当前系统的项目租约与记忆数据，请严格遵照上述 Baton 与 5 段式提交规范执行。"
    )

    output = {
        "injectSteps": [
            {
                "ephemeralMessage": message
            }
        ]
    }
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
