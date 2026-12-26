"""Cross-agent installer for the ransomware-monitor skill.

Copies this skill folder into the skills root of a chosen AI agent, or into
any custom directory (``--target``). Pure standard library, cross-platform
(Windows / macOS / Linux). Runtime artefacts never travel with the install:
``cache/``, ``data/``, ``state/``, ``temp/``, ``qa/``, ``__pycache__/`` and
``tests/tmp*`` are skipped.

Usage:
    python3 scripts/install.py --list-agents
    python3 scripts/install.py --agent claude --scope user
    python3 scripts/install.py --agent cursor --scope project
    python3 scripts/install.py --agent cherrystudio
    python3 scripts/install.py --target /path/to/skills-root
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SKILL_NAME = "ransomware-monitor"
RUNTIME_DIRS = {"cache", "data", "state", "temp", "qa", "__pycache__",
                ".pytest_cache"}


def _home() -> Path:
    return Path.home()


def _xdg_config() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(_home() / ".config")
    return Path(base).expanduser()


def cherrystudio_skills_root() -> Path:
    """Cherry Studio keeps skills under its data directory."""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(_home() / "AppData" / "Roaming")
        return Path(appdata) / "CherryStudio" / "Data" / "Skills"
    if sys.platform == "darwin":
        return (_home() / "Library" / "Application Support"
                / "CherryStudio" / "Data" / "Skills")
    return _xdg_config() / "CherryStudio" / "Data" / "Skills"


def agent_roots(cwd: Path | None = None) -> dict[str, dict]:
    """Known agent skill directories for the current OS.

    Each entry maps to {'label', 'user': [Path, ...], 'project': [Path, ...]}.
    The first path per scope is the primary install target; extra paths are
    compatibility aliases some agents also scan.

    Sources (checked 2026-12): Claude Code docs (code.claude.com/docs/en/skills),
    Cursor docs (cursor.com/docs/context/skills), Codex docs
    (developers.openai.com/codex/skills: $HOME/.agents/skills, repo
    .agents/skills), Gemini CLI docs (geminicli.com/docs/cli/skills),
    OpenCode docs (opencode.ai/docs/skills), Cherry Studio data directory.
    """
    home = _home()
    cwd = Path(cwd) if cwd else Path.cwd()
    agents_root_user = home / ".agents" / "skills"
    agents_root_proj = cwd / ".agents" / "skills"
    claude_user = home / ".claude" / "skills"
    claude_proj = cwd / ".claude" / "skills"
    return {
        "agents": {
            "label": "共享/互通目录（Codex CLI、Gemini CLI、OpenCode、Cursor 可共用）",
            "user": [agents_root_user],
            "project": [agents_root_proj],
        },
        "claude": {
            "label": "Claude Code",
            "user": [claude_user],
            "project": [claude_proj],
        },
        "cursor": {
            "label": "Cursor",
            "user": [home / ".cursor" / "skills"],
            "project": [cwd / ".cursor" / "skills"],
            # Cursor also discovers ~/.agents/skills and .agents/skills
        },
        "codex": {
            "label": "Codex CLI",
            "user": [agents_root_user],
            "project": [agents_root_proj],
        },
        "gemini": {
            "label": "Gemini CLI",
            "user": [home / ".gemini" / "skills", agents_root_user],
            "project": [cwd / ".gemini" / "skills", agents_root_proj],
        },
        "opencode": {
            "label": "OpenCode",
            "user": [_xdg_config() / "opencode" / "skills", claude_user,
                     agents_root_user],
            "project": [cwd / ".opencode" / "skills", claude_proj,
                        agents_root_proj],
        },
        "cherrystudio": {
            "label": "Cherry Studio",
            "user": [cherrystudio_skills_root()],
            "project": [],
        },
    }


def _ignore_factory(src: Path, with_tests: bool):
    def ignore(directory: str, names: list[str]) -> set[str]:
        d = Path(directory)
        out: set[str] = set()
        for n in names:
            p = d / n
            if n in ("__pycache__", ".pytest_cache") or n.endswith((".pyc", ".pyo")):
                out.add(n)
            elif p.is_dir() and n in RUNTIME_DIRS:
                out.add(n)
            elif not with_tests and d == src and n == "tests":
                out.add(n)
            elif d == src / "tests" and n.startswith("tmp"):
                out.add(n)
            elif (d == src / "reports" and n.endswith(".html")
                  and n != "demo-fixture.html"):
                out.add(n)
        return out
    return ignore


def install_to(dest_root: Path, *, name: str = SKILL_NAME, force: bool = False,
               dry_run: bool = False, src: Path | None = None,
               with_tests: bool = True) -> dict:
    """Copy the skill folder into ``dest_root/<name>``.

    Returns an info dict. Raises SystemExit when the source is not a skill
    folder or the destination exists and ``force`` is False.
    """
    src = Path(src) if src else SKILL_DIR
    dest_root = Path(dest_root).expanduser()
    dest = dest_root / name
    if not (src / "SKILL.md").is_file():
        raise SystemExit(f"source is not a skill folder (missing SKILL.md): {src}")
    info = {"src": str(src), "dest": str(dest), "name": name,
            "dry_run": dry_run, "replaced": dest.exists()}
    if dry_run:
        return info
    dest_root.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if not force:
            raise SystemExit(
                f"target already exists: {dest} (use --force to replace)")
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=_ignore_factory(src, with_tests))
    return info


def _print_agents(cwd: Path) -> None:
    roots = agent_roots(cwd)
    print("已知 AI Agent 的 skills 目录（2026-12 核对；以各 Agent 当前版本文档为准）：")
    for key, info in roots.items():
        print(f"\n[{key}] {info['label']}")
        for p in info["user"]:
            print(f"    用户级: {p}")
        for p in info["project"]:
            print(f"    项目级: {p}")
    print("\n示例：")
    print("  python3 scripts/install.py --agent claude --scope user")
    print("  python3 scripts/install.py --agent agents --scope project")
    print("  python3 scripts/install.py --agent cherrystudio")
    print("  python3 scripts/install.py --target /path/to/skills-root")
    print("  python3 scripts/install.py --agent claude --dry-run")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(
        description="Install the ransomware-monitor skill for an AI agent "
                    "(or any custom skills root).")
    ap.add_argument("--list-agents", action="store_true",
                    help="print known agent skill directories for this OS")
    ap.add_argument("--agent", default="",
                    help="agents|claude|cursor|codex|gemini|opencode|cherrystudio")
    ap.add_argument("--scope", choices=["user", "project"], default="user")
    ap.add_argument("--target", default="",
                    help="任意 skills 根目录（安装到 <target>/ransomware-monitor，"
                         "若 target 本身名为 ransomware-monitor 则装到其父目录）")
    ap.add_argument("--force", action="store_true", help="覆盖已有安装")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-tests", action="store_true", help="不复制 tests/")
    ap.add_argument("--cwd", default="",
                    help="project scope 使用的项目目录（默认当前目录）")
    args = ap.parse_args()

    cwd = Path(args.cwd).expanduser() if args.cwd else Path.cwd()
    if args.list_agents or (not args.agent and not args.target):
        _print_agents(cwd)
        if not args.list_agents:
            raise SystemExit(2)
        return

    if args.target:
        t = Path(args.target).expanduser()
        dest_root = t.parent if t.name.lower() == SKILL_NAME else t
    else:
        roots = agent_roots(cwd)
        key = args.agent.strip().lower()
        if key not in roots:
            print(f"未知 agent: {args.agent}（可选：{', '.join(roots)}）",
                  flush=True)
            raise SystemExit(2)
        candidates = roots[key][args.scope]
        if not candidates:
            print(f"{key} 没有 {args.scope} 级目录；请改用 --scope user 或 --target",
                  flush=True)
            raise SystemExit(2)
        dest_root = candidates[0]

    info = install_to(dest_root, force=args.force, dry_run=args.dry_run,
                      with_tests=not args.no_tests)
    print(f"源:   {info['src']}")
    print(f"目标: {info['dest']}"
          + ("（已存在，--force 覆盖）" if info["replaced"] else ""))
    if args.dry_run:
        print("dry-run：未写入任何文件。")
        return
    dest = info["dest"]
    print("已安装。验证：")
    print(f'  cd "{dest}"')
    print("  python3 -m unittest discover -s tests -v   # Windows 用 python 或 py -3")
    print("  python3 run.py --list-sources")
    print("运行时数据（缓存/状态/历史/报告）请用 --workdir 指向可写目录，"
          "或设置环境变量 RANSOMWARE_MONITOR_WORKDIR；"
          "技能目录只读时 run.py 会自动回退到用户数据目录。")


if __name__ == "__main__":
    main()
