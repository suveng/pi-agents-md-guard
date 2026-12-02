#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AGENTS.md 编写规范检查器（规范正文见同目录上级 SKILL.md）。

为什么要有它：AGENTS.md 每次会话全文注入，是团队共享的「工作区法律」；
机器环境（绝对路径、工具链版本）写进来会让别的成员拿到错误事实，
体量失控会吃掉所有人的上下文。纸面规矩拦不住，下沉为机械检查。

规则（数据驱动，加规则往 RULES 里添一条即可）：
  R1 绝对机器路径（/Users/<人>/、/home/<人>/、C:\\Users\\）—— 工作区级错误
  R2 机器相关系统前缀（/usr/local/、/opt/homebrew/）—— 工作区级警告（brew 前缀因机而异）
  R3 疑似密钥（sk-… / ghp_… / AKIA… 等）—— 警告（私有仓库口径见根 AGENTS.md）
  R4 体量预算：工作区级 >25KB 警告、>40KB 错误（注入成本）
  R5 引用的 .pi/skills/<名>/ 不存在 —— 警告（悬空指针）
  R6 整目录新增且有 ≥3 个源码文件、却没有 AGENTS.md —— 警告（仅 --staged）

分级：用户级（~/.pi/agent/AGENTS.md）允许写机器环境，跳过 R1/R2/R4。

R6 的存在理由（2026-11-28 用户反馈「执行开发任务时没有写 AGENTS.md」）：
规则写在流程文档里会被「没踩到就跳过」合法绕过，新插件 / 新扩展 / 新模块目录一旦漏建，
后续会话读该目录文件时注入不到架构与偏好。先做**警告级**不拦提交，观察误报后再定是否升级。
豁免：某行末尾写 HTML 注释 <!-- agents-md-ok: R1 --> 可豁免该行指定规则。

用法：
  python3 check_agents_md.py <文件…>     显式路径
  python3 check_agents_md.py --staged    查暂存区的 AGENTS.md + 新目录缺 AGENTS.md（pre-commit 用）
  python3 check_agents_md.py --all       全仓已跟踪的 AGENTS.md（存量体检）
退出码：0 = 无错误（警告不拦）；1 = 有错误；2 = 用法/环境错。
输出末行固定为机器可读摘要 `SUMMARY errors=N warns=M`（--quiet 也输出），
供 pi 扩展解析，不再靠 emoji 判断有无警告。
"""
import argparse
import os
import re
import subprocess
import sys

# 体量阈值（字节）：警告线 / 硬上限
SIZE_WARN = 25 * 1024
SIZE_HARD = 40 * 1024

# 规则表：id、级别、正则、说明。callable 规则另行处理（R4/R5）。
REGEX_RULES = [
    # lookbehind 不用 \w：Python 的 \w 含汉字，「细节见/Users/…」会因前一字是中文而漏报
    ("R1", "error", re.compile(r"(?<![A-Za-z0-9_~])(?:/Users/[A-Za-z0-9_.-]+/|/home/[A-Za-z0-9_.-]+/|[A-Za-z]:\\Users\\)"),
     "绝对机器路径：工作区是团队共享的，机器环境写用户级 ~/.pi/agent/AGENTS.md；此处改用 ~ 或 <工作区根> 占位"),
    ("R2", "warn", re.compile(r"/usr/local/|/opt/homebrew/"),
     "机器相关系统前缀（brew 前缀因机而异）：建议移到用户级 AGENTS.md"),
    # sk- 后允许 -/_：新版密钥 sk-ant-api03-… / sk-proj-… 含连字符，纯字母数字口径会漏报
    ("R3", "warn", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
     "疑似密钥：AGENTS.md 会注入每个会话，凭据放环境变量或 Keychain，不要写正文"),
]

# 技能名字符集含大写/下划线；尾斜杠不强制（行尾引用 .pi/skills/foo 也要查）
SKILL_REF = re.compile(r"\.pi/skills/([A-Za-z0-9_-]+)")
OK_MARK = re.compile(r"<!--\s*agents-md-ok:\s*([A-Z0-9,\s]+?)\s*-->")

# ---- R6：新目录缺 AGENTS.md（口径与 file-size 的生成物规则对齐）----
# 新目录里源码文件达到这个数量才要求建 AGENTS.md（避免一两个脚本的小目录误报）
NEW_DIR_MIN_SOURCES = 3
# 算「源码」的扩展名白名单：纯 markdown 新目录（需求目录 / docs）因此不会触发
SOURCE_EXTS = (
    ".rs", ".dart", ".vue", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py",
    ".go", ".java", ".kt", ".sql", ".proto", ".sh",
)
# 生成物 / 依赖目录名：与 .pi/skills/file-size/scripts/check_size.py 的 SKIP_DIRS 对齐
SKIP_DIR_NAMES = {
    ".git", ".codegraph", ".dart_tool", "build", "dist", "ephemeral", "generated",
    "node_modules", "Pods", "target", "__pycache__",
}
# 文件名片段命中即视为生成物（各端代码生成物 / 本地化产物）
SKIP_NAME_PARTS = (
    ".pb.dart", ".pbjson.dart", ".pbgrpc.dart", ".pbenum.dart",
    ".g.dart", ".freezed.dart", "app_localizations", ".min.js",
)
# 生成物头注释标记（小写比对），路径规则没覆盖的靠它兜底
GENERATED_MARKERS = (
    "code generated", "do not edit", "automatically generated", "@generated",
    "自动生成", "请勿手动修改", "不要手改",
)
GENERATED_HEAD_LINES = 10


def is_user_level(path):
    """用户级 = 家目录下 .pi/agent/ 里的 AGENTS.md（机器环境合法落点）。"""
    real = os.path.realpath(path)
    return real.startswith(os.path.join(os.path.realpath(os.path.expanduser("~")), ".pi", "agent") + os.sep)


# 目录 → 仓根缓存（None=非 git 仓）：--all 几十上百个文件时避免每文件 spawn 一次 git
_REPO_ROOT_CACHE = {}


def file_repo_root(path, fallback):
    """目标文件自身所在仓的根（R5 用它解析技能引用）。

    为什么不用 cwd 的仓根：npm 包形态下检查器可从任意 cwd 查别仓的 AGENTS.md，
    用 cwd 仓根会把目标仓真实存在的技能全判成悬空（2026-11-24 实测 6 个 R5 假警告）。
    缓存按目录键控，不同仓互不串；fallback 不缓存，每次按传入值应用。
    """
    d = os.path.dirname(os.path.abspath(path)) or "."
    if d not in _REPO_ROOT_CACHE:
        out = subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        _REPO_ROOT_CACHE[d] = out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None
    return _REPO_ROOT_CACHE[d] or fallback


def check_file(path, repo_root):
    """返回 [(级别, 规则id, 行号, 说明)]；文件读不了按错误报。"""
    findings = []
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        return [("error", "R0", 0, f"读不了文件：{e}")]
    user_level = is_user_level(path)
    lines = text.split("\n")
    for no, line in enumerate(lines, 1):
        ok = OK_MARK.search(line)
        allowed = {x.strip() for x in ok.group(1).split(",")} if ok else set()
        for rid, level, pat, msg in REGEX_RULES:
            if user_level and rid in ("R1", "R2"):
                continue
            if rid in allowed:
                continue
            m = pat.search(line)
            if m:
                findings.append((level, rid, no, f"{msg}（命中：{m.group(0)[:60]}）"))
    # R4 体量（仅工作区级）
    if not user_level:
        size = len(text.encode("utf-8"))
        if size > SIZE_HARD:
            findings.append(("error", "R4", 0, f"体量 {size} 字节 > 硬上限 {SIZE_HARD}：细节下沉 skill/docs，正文只留硬约束 + 指针"))
        elif size > SIZE_WARN:
            findings.append(("warn", "R4", 0, f"体量 {size} 字节 > 建议值 {SIZE_WARN}：每次会话全文注入，考虑瘦身"))
    # R5 悬空 skill 引用（相对目标文件自身所在仓的根解析，跨仓检查不误报）
    seen = set()
    ref_root = file_repo_root(path, repo_root)
    for name in SKILL_REF.findall(text):
        if name in seen:
            continue
        seen.add(name)
        if not os.path.isdir(os.path.join(ref_root, ".pi", "skills", name)):
            findings.append(("warn", "R5", 0, f"引用了不存在的技能目录 .pi/skills/{name}/（悬空指针）"))
    return findings


def _looks_generated(abspath):
    """按文件头注释识别生成物（读不到就当普通文件，不因 IO 问题误报）。"""
    try:
        with open(abspath, encoding="utf-8", errors="ignore") as fh:
            head = "".join(fh.readline() for _ in range(GENERATED_HEAD_LINES)).lower()
    except OSError:
        return False
    return any(marker in head for marker in GENERATED_MARKERS)


def _is_source(abspath, rel):
    """该暂存文件是否算「需要 AGENTS.md 的源码」（排除生成物与文档）。"""
    parts = rel.split("/")
    if os.path.basename(rel) == "AGENTS.md":
        return False
    if any(p in SKIP_DIR_NAMES for p in parts[:-1]):
        return False
    name = parts[-1]
    if any(part in name for part in SKIP_NAME_PARTS):
        return False
    if not name.endswith(SOURCE_EXTS):
        return False
    return not _looks_generated(abspath)


def _dir_in_head(repo_root, rel_dir, cache):
    """该目录在当前 HEAD 里是否存在（= 不是本次新增）。"""
    if rel_dir not in cache:
        out = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{rel_dir}"], cwd=repo_root, capture_output=True
        )
        cache[rel_dir] = out.returncode == 0
    return cache[rel_dir]


def check_new_dirs_staged(repo_root):
    """R6：暂存区里「整目录新增」且源码 ≥3 个、却没有 AGENTS.md 的目录。

    只认**最上层新增目录**（祖先已存在则不算）：往既有目录里加文件不该被要求建 AGENTS.md。
    返回 [(相对目录, 源码数)]，由 main 打印成警告。
    """
    added = git_files(["diff", "--cached", "--name-only", "--diff-filter=A"], repo_root)
    cache, heads = {}, {}
    for rel in added:
        d, top = os.path.dirname(rel), None
        while d and d != ".":
            if _dir_in_head(repo_root, d, cache):
                break
            top, d = d, os.path.dirname(d)
        if top:
            heads.setdefault(top, []).append(rel)
    findings = []
    for top, rels in heads.items():
        sources = [r for r in rels if _is_source(os.path.join(repo_root, r), r)]
        if len(sources) < NEW_DIR_MIN_SOURCES:
            continue
        if os.path.isfile(os.path.join(repo_root, top, "AGENTS.md")):
            continue
        findings.append((top, len(sources)))
    return sorted(findings)


def git_files(args, repo_root):
    # core.quotepath=false：中文路径（如 知识库/**/AGENTS.md）默认会被 git 转义成
    # "\347\237\245…" 带引号字串，直接拼路径会全部读不到文件（2026-11-24 --all 实测 81 个 R0）。
    out = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=repo_root, capture_output=True, text=True)
    if out.returncode != 0:
        print(f"git 调用失败：{out.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return [l for l in out.stdout.split("\n") if l.strip()]


def collect_targets(opts, repo_root):
    if opts.staged:
        names = git_files(["diff", "--cached", "--name-only", "--diff-filter=ACM"], repo_root)
        return [os.path.join(repo_root, n) for n in names if os.path.basename(n) == "AGENTS.md"]
    if opts.all:
        names = git_files(["ls-files", "*AGENTS.md"], repo_root)
        # glob 会命中 FOOAGENTS.md 之类后缀同名文件，与 --staged 口径对齐：只认精确 basename
        return [os.path.join(repo_root, n) for n in names if os.path.basename(n) == "AGENTS.md"]
    return opts.paths


def main():
    ap = argparse.ArgumentParser(description="AGENTS.md 编写规范检查")
    ap.add_argument("paths", nargs="*", help="要检查的文件")
    ap.add_argument("--staged", action="store_true", help="只查暂存区里的 AGENTS.md")
    ap.add_argument("--all", action="store_true", help="全仓已跟踪的 AGENTS.md")
    ap.add_argument("--quiet", action="store_true", help="通过时不输出")
    opts = ap.parse_args()
    if not opts.paths and not opts.staged and not opts.all:
        ap.print_usage()
        return 2
    repo_root = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip() or os.getcwd()
    targets = collect_targets(opts, repo_root)
    if not targets and not opts.staged:
        if not opts.quiet:
            print("没有要检查的 AGENTS.md")
        print("SUMMARY errors=0 warns=0")
        return 0
    errors = warns = 0
    for path in targets:
        findings = check_file(path, repo_root)
        rel = os.path.relpath(path, repo_root)
        for level, rid, no, msg in findings:
            mark = "❌" if level == "error" else "⚠️"
            loc = f"{rel}:{no}" if no else rel
            print(f"{mark} {rid} {loc} {msg}")
            errors += level == "error"
            warns += level == "warn"
    # R6：只查提交口径（--staged），显式路径与 --all 不查
    if opts.staged:
        for top, n in check_new_dirs_staged(repo_root):
            print(f"⚠️ R6 {top}/ 新目录含 {n} 个源码文件却没有 AGENTS.md：先建该目录 AGENTS.md"
                  "（架构设计 / 代码偏好 / 代码约束），否则该模块后续会话读文件时拿不到约定")
            warns += 1
    if errors == 0 and warns == 0:
        if not opts.quiet:
            print(f"✅ 检查 {len(targets)} 个 AGENTS.md，0 问题")
    else:
        print(f"共 {errors} 错误 / {warns} 警告（规范见 .pi/skills/agents-md/SKILL.md；行尾 <!-- agents-md-ok: R1 --> 可豁免单行）")
    print(f"SUMMARY errors={errors} warns={warns}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())