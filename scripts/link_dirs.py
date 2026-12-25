#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 JSON 配置把多个分散目录软链接到同一目的目录。

用法:
    python link_dirs.py <配置文件> [--dry-run]

退出码:
    0  成功（预演无冲突，或链接已全部创建/跳过）
    1  配置缺失、JSON 无效或校验失败；未修改文件系统
    2  创建链接时出错；可能已部分创建
    3  用法错误（缺少配置文件参数或未知选项）

配置字段:
    destination  目的目录；相对路径相对配置文件所在目录解析
    source_base  可选；sources 相对路径的基准：
                 destination（默认，相对目的目录）或 config（相对配置文件所在目录）
    sources      源目录列表；元素为路径字符串，或 {"path": ..., "name": ...}
                 name 缺省取配置源路径的最后一段（不跟随符号链接）
"""

import argparse
import json
import locale
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

EXAMPLE_CONFIG = (
    Path(__file__).resolve().parent.parent / "assets" / "example-config.json"
)
ALLOWED_TOP_KEYS = ("destination", "sources", "source_base")
ALLOWED_ENTRY_KEYS = ("path", "name")
INVALID_NAME_CHARS = '<>:"/\\|?*'
WINDOWS_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"}
WINDOWS_RESERVED_NAMES.update("COM%d" % i for i in range(1, 10))
WINDOWS_RESERVED_NAMES.update("LPT%d" % i for i in range(1, 10))
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


@dataclass
class Entry:
    index: int
    source_raw: str
    source: Path
    name: str
    link_path: Path
    status: str = "create"  # create / skip / conflict


@dataclass
class Plan:
    config_path: Path
    destination: Path
    entries: list
    source_base: str = "destination"


class UsageParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print("用法错误: %s" % message, file=sys.stderr)
        raise SystemExit(3)


def example_hint():
    if EXAMPLE_CONFIG.is_file():
        return "示例配置: %s" % EXAMPLE_CONFIG
    return None


def normalized(path):
    return os.path.normcase(os.path.realpath(str(path)))


def is_within(child, parent):
    """child 是否等于 parent 或位于 parent 之内（不区分大小写比较）。"""
    child_n = normalized(child)
    parent_n = normalized(parent)
    try:
        return os.path.commonpath([child_n, parent_n]) == parent_n
    except ValueError:
        return False


def same_target(link_path, source):
    """既有路径是否已解析到与 source 相同的目录。"""
    try:
        if not os.path.lexists(str(link_path)):
            return False
        return normalized(link_path) == normalized(source)
    except OSError:
        return False


def existing_link_type(path):
    """既有目录链接的实际类型（符号链接或 Windows 目录联接）。"""
    try:
        if os.path.islink(str(path)):
            return "符号链接"
    except OSError:
        pass
    if platform.system() == "Windows":
        try:
            attrs = getattr(os.lstat(str(path)), "st_file_attributes", 0)
        except OSError:
            attrs = 0
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return "目录联接 junction"
    return "未知类型"


def validate_name(name):
    problems = []
    if not name or name in (".", ".."):
        problems.append("name 不能为空、. 或 ..")
    if any(ch in INVALID_NAME_CHARS for ch in name):
        problems.append('name 不得包含 <>:"/\\|?* 中的字符')
    if any(ord(ch) < 32 for ch in name):
        problems.append("name 不得包含控制字符")
    if name.endswith(" ") or name.endswith("."):
        problems.append("name 不得以空格或句点结尾")
    stem = name.split(".")[0].strip().upper()
    if stem in WINDOWS_RESERVED_NAMES:
        problems.append("name 是 Windows 保留设备名：%s" % name)
    return problems


def load_config(config_path):
    errors = []
    if not config_path.exists():
        errors.append("配置文件不存在：%s；请确认路径后重试" % config_path)
        return None, errors
    if not config_path.is_file():
        errors.append("配置路径不是文件：%s；请传入 JSON 配置文件路径" % config_path)
        return None, errors
    try:
        raw = config_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        errors.append("配置文件不是有效的 UTF-8 文本；请以 UTF-8（可带 BOM）保存")
        return None, errors
    except OSError as exc:
        errors.append("无法读取配置文件：%s；请检查文件权限" % exc)
        return None, errors
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        errors.append(
            "JSON 解析失败：第 %d 行第 %d 列：%s；请修正 JSON 语法"
            % (exc.lineno, exc.colno, exc.msg)
        )
        return None, errors
    if not isinstance(data, dict):
        errors.append("配置顶层必须是 JSON 对象（{...}）")
        return None, errors
    unknown = sorted(set(data) - set(ALLOWED_TOP_KEYS))
    if unknown:
        errors.append(
            "顶层含未知字段：%s；请删除未知字段，只保留 destination、sources、source_base"
            % "、".join(unknown)
        )
    return data, errors


def build_plan(config_path):
    data, errors = load_config(config_path)
    if data is None:
        return None, errors

    raw_dest = data.get("destination")
    if not isinstance(raw_dest, str) or not raw_dest.strip():
        errors.append("destination 缺失或为空，应为非空字符串")
        return None, errors

    try:
        destination = Path(os.path.expanduser(raw_dest.strip()))
        if not destination.is_absolute():
            destination = config_path.parent / destination
        destination = destination.resolve()
    except OSError as exc:
        errors.append("destination 路径无法解析：%s；请检查路径写法" % exc)
        return None, errors
    if destination.exists() and not destination.is_dir():
        errors.append(
            "destination 已存在但不是目录：%s；请改指目录或移走同名文件"
            % destination
        )

    source_base = data.get("source_base", "destination")
    if source_base not in ("destination", "config"):
        errors.append(
            'source_base 只能是 "destination" 或 "config"；请修正或删除该字段'
        )
        source_base = "destination"
    base_label = "配置文件所在目录" if source_base == "config" else "目的目录"

    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        errors.append("sources 缺失、为空或不是数组；请提供至少 1 个源目录")
        return None, errors

    entries = []
    name_records = []
    for index, item in enumerate(raw_sources):
        location = "sources[%d]" % index
        entry_errors = []
        raw_path = None
        raw_name = None
        raw_name_provided = False
        raw_name_invalid = False

        if isinstance(item, str):
            raw_path = item
            if not raw_path.strip():
                entry_errors.append(
                    "%s.path 不能为空字符串，请填写源目录路径" % location
                )
                raw_path = None
        elif isinstance(item, dict):
            unknown = sorted(set(item) - set(ALLOWED_ENTRY_KEYS))
            if unknown:
                entry_errors.append(
                    "%s 含未知字段：%s；请删除未知字段，只保留 path、name"
                    % (location, "、".join(unknown))
                )
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                entry_errors.append(
                    "%s.path 缺失或为空，应为非空字符串" % location
                )
                raw_path = None
            raw_name = item.get("name")
            if raw_name is not None:
                if isinstance(raw_name, str) and raw_name.strip():
                    raw_name = raw_name.strip()
                    raw_name_provided = True
                else:
                    entry_errors.append("%s.name 必须是非空字符串" % location)
                    raw_name = None
                    raw_name_invalid = True
        else:
            entry_errors.append(
                "%s 必须是路径字符串或含 path、name 的对象" % location
            )
            errors.extend(entry_errors)
            continue

        default_name = None
        source = None
        path_ok = False
        if raw_path is not None:
            raw_path = raw_path.strip()
            try:
                source_arg = Path(os.path.expanduser(raw_path))
                default_name = source_arg.name
                if default_name in ("", ".", ".."):
                    default_name = None
                source = source_arg
                if not source.is_absolute():
                    if source_base == "config":
                        source = config_path.parent / source
                    else:
                        source = destination / source
                source = source.resolve()
                path_ok = True
            except OSError as exc:
                entry_errors.append(
                    "%s.path 无法解析：%s；请检查路径写法" % (location, exc)
                )

        if raw_name_invalid:
            name = None
        elif raw_name_provided:
            name = raw_name
        elif path_ok:
            name = default_name or source.name
        else:
            name = default_name

        name_problems = validate_name(name) if name is not None else []
        if name_problems:
            entry_errors.extend(
                "%s.name：%s" % (location, problem)
                for problem in name_problems
            )
        name_ok = (
            name is not None and not name_problems and not raw_name_invalid
        )
        if name_ok:
            name_records.append((index, name))

        source_ok = False
        if path_ok:
            if not source.exists():
                entry_errors.append(
                    "%s.path 源目录不存在：%s（配置值 %s 按%s解析）；"
                    "请检查路径是否存在，或调整相对路径写法与 source_base"
                    % (location, source, raw_path, base_label)
                )
            elif not source.is_dir():
                entry_errors.append(
                    "%s.path 不是目录：%s；请将 path 指向目录"
                    % (location, source)
                )
            elif normalized(destination) == normalized(source):
                entry_errors.append(
                    "%s.path 源目录不能与目的目录相同：%s；"
                    "请更换源目录或目的目录" % (location, source)
                )
            elif is_within(destination, source):
                entry_errors.append(
                    "%s.path 源目录包含目的目录，创建链接会产生递归："
                    "源 %s / 目的 %s；请把目的目录移出源目录"
                    % (location, source, destination)
                )
            elif is_within(source, destination):
                entry_errors.append(
                    "%s.path 源目录位于目的目录内部：%s；"
                    "请把源目录放到目的目录之外" % (location, source)
                )
            else:
                source_ok = True

        if source_ok and name_ok:
            link_path = destination / name
            status = "create"
            if os.path.lexists(str(link_path)):
                if same_target(link_path, source):
                    status = "skip"
                else:
                    status = "conflict"
                    entry_errors.append(
                        "%s 目标已存在且不指向该源，拒绝覆盖：%s"
                        "（应指向 %s）；请人工移走或改名该既有路径后重试"
                        % (location, link_path, source)
                    )
            if not entry_errors:
                entries.append(
                    Entry(
                        index=index,
                        source_raw=raw_path,
                        source=source,
                        name=name,
                        link_path=link_path,
                        status=status,
                    )
                )

        errors.extend(entry_errors)

    seen = {}
    for index, name in name_records:
        key = name.casefold()
        if key in seen:
            errors.append(
                "sources[%d].name 与 sources[%d].name 重名（不区分大小写）：%s；"
                "请为其中一个改用不同的 name"
                % (seen[key], index, name)
            )
        else:
            seen[key] = index

    return Plan(config_path, destination, entries, source_base), errors


def print_plan(plan, dry_run):
    counts = {"create": 0, "skip": 0, "conflict": 0}
    for entry in plan.entries:
        counts[entry.status] = counts.get(entry.status, 0) + 1
    print("平台: %s %s" % (platform.system(), platform.release()))
    print("配置: %s" % plan.config_path)
    print("目的目录: %s" % plan.destination)
    print(
        "源路径基准: %s"
        % ("配置文件所在目录" if plan.source_base == "config" else "目的目录")
    )
    print("模式: %s" % ("预演（不修改文件系统）" if dry_run else "执行"))
    print(
        "链接: %d 个（创建 %d / 跳过 %d / 冲突 %d）"
        % (
            len(plan.entries),
            counts.get("create", 0),
            counts.get("skip", 0),
            counts.get("conflict", 0),
        )
    )
    labels = {"create": "创建", "skip": "跳过", "conflict": "冲突"}
    for entry in plan.entries:
        suffix = ""
        if entry.status == "skip":
            suffix = "（已指向同一源，%s）" % existing_link_type(entry.link_path)
        elif entry.status == "conflict":
            suffix = "（目标已存在且指向别处）"
        print(
            "  [%s] %s <- %s%s"
            % (labels.get(entry.status, entry.status), entry.name, entry.source, suffix)
        )


def print_errors(errors):
    print("配置校验失败（%d 处）：" % len(errors), file=sys.stderr)
    for index, error in enumerate(errors, 1):
        print("  %d. %s" % (index, error), file=sys.stderr)
    print(
        "修改方法: 按上述位置修正配置后重试；相对路径规则："
        "destination 相对配置文件所在目录；sources 默认相对目的目录，"
        "source_base 为 config 时相对配置文件所在目录。",
        file=sys.stderr,
    )
    hint = example_hint()
    if hint:
        print(hint, file=sys.stderr)


def create_windows_junction(link_path, source):
    command = ["cmd", "/c", "mklink", "/J", str(link_path), str(source)]
    process = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output = process.stdout.decode(
        locale.getpreferredencoding(False) or "mbcs", errors="replace"
    ).strip()
    if process.returncode != 0:
        raise OSError(
            "mklink /J 返回 %d：%s" % (process.returncode, output or "无输出")
        )


def create_directory_link(link_path, source):
    if platform.system() == "Windows":
        try:
            os.symlink(str(source), str(link_path), target_is_directory=True)
            return "符号链接"
        except OSError as symlink_error:
            try:
                create_windows_junction(link_path, source)
                return "目录联接 junction（符号链接权限不可用，已回退）"
            except OSError as junction_error:
                raise OSError(
                    "符号链接失败：%s；junction 回退也失败：%s"
                    % (symlink_error, junction_error)
                )
    os.symlink(str(source), str(link_path))
    return "符号链接"


def execute(plan):
    try:
        plan.destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            "[失败] 无法创建目的目录 %s：%s" % (plan.destination, exc),
            file=sys.stderr,
        )
        return 2

    created = skipped = failed = 0
    for entry in plan.entries:
        if entry.status == "skip":
            skipped += 1
            print(
                "[跳过] %s <- %s（已指向同一源，%s）"
                % (entry.name, entry.source, existing_link_type(entry.link_path))
            )
            continue
        try:
            method = create_directory_link(entry.link_path, entry.source)
        except OSError as exc:
            failed += 1
            print(
                "[失败] %s <- %s：%s" % (entry.name, entry.source, exc),
                file=sys.stderr,
            )
            continue
        if not same_target(entry.link_path, entry.source):
            failed += 1
            print(
                "[失败] %s 创建后校验未通过，链接未指向 %s"
                % (entry.name, entry.source),
                file=sys.stderr,
            )
            continue
        created += 1
        print("[已创建] %s <- %s（%s）" % (entry.name, entry.source, method))

    print("结果: 创建 %d / 跳过 %d / 失败 %d" % (created, skipped, failed))
    return 0 if failed == 0 else 2


def main(argv=None):
    parser = UsageParser(
        description="按 JSON 配置把多个分散目录软链接到同一目的目录。"
    )
    parser.add_argument("config", nargs="?", help="配置文件路径（必填）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只校验配置并输出链接计划，不创建任何链接",
    )
    args = parser.parse_args(argv)

    if not args.config:
        print("未指定配置文件路径。", file=sys.stderr)
        print(
            "用法: python link_dirs.py <配置文件> [--dry-run]",
            file=sys.stderr,
        )
        hint = example_hint()
        if hint:
            print(hint, file=sys.stderr)
        return 3

    try:
        config_path = Path(os.path.expanduser(args.config)).resolve()
    except OSError as exc:
        print("配置文件路径无法解析：%s" % exc, file=sys.stderr)
        return 1

    plan, errors = build_plan(config_path)
    if errors:
        print_errors(errors)
        print("未做任何修改。", file=sys.stderr)
        return 1
    if plan is None:
        print("配置无法生成链接计划。", file=sys.stderr)
        return 1

    if args.dry_run:
        print_plan(plan, dry_run=True)
        print(
            "预演完成: 将创建 %d 个链接，跳过 %d 个；未做任何修改"
            % (
                sum(1 for entry in plan.entries if entry.status == "create"),
                sum(1 for entry in plan.entries if entry.status == "skip"),
            )
        )
        return 0

    print_plan(plan, dry_run=False)
    return execute(plan)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())