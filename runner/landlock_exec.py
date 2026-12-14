#!/usr/bin/env python3
from __future__ import annotations

import ctypes
import json
import os
import stat
import sys

LANDLOCK_CONFIG_ENV = "_TN_LANDLOCK_CONFIG"
LANDLOCK_EXIT_CODE = 125

PR_SET_NO_NEW_PRIVS = 38
SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_RULE_PATH_BENEATH = 1

ACCESS_FS_EXECUTE = 1 << 0
ACCESS_FS_WRITE_FILE = 1 << 1
ACCESS_FS_READ_FILE = 1 << 2
ACCESS_FS_READ_DIR = 1 << 3
ACCESS_FS_REMOVE_DIR = 1 << 4
ACCESS_FS_REMOVE_FILE = 1 << 5
ACCESS_FS_MAKE_CHAR = 1 << 6
ACCESS_FS_MAKE_DIR = 1 << 7
ACCESS_FS_MAKE_REG = 1 << 8
ACCESS_FS_MAKE_SOCK = 1 << 9
ACCESS_FS_MAKE_FIFO = 1 << 10
ACCESS_FS_MAKE_BLOCK = 1 << 11
ACCESS_FS_MAKE_SYM = 1 << 12

ACCESS_FS_ALL_V1 = 0x1FFF
ACCESS_FS_RO_DIR = ACCESS_FS_EXECUTE | ACCESS_FS_READ_FILE | ACCESS_FS_READ_DIR
ACCESS_FS_RO_FILE = ACCESS_FS_EXECUTE | ACCESS_FS_READ_FILE
ACCESS_FS_RW_DIR = ACCESS_FS_ALL_V1
ACCESS_FS_RW_FILE = ACCESS_FS_READ_FILE | ACCESS_FS_WRITE_FILE

O_PATH = getattr(os, "O_PATH", 0o10000000)
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0o2000000)


class LandlockRulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class LandlockPathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    ]


def _fail(message: str, code: int = LANDLOCK_EXIT_CODE) -> None:
    sys.stderr.write(f"Landlock 路径隔离失败：{message}\n")
    sys.stderr.flush()
    sys.exit(code)


def _load_libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    libc.syscall.restype = ctypes.c_long
    return libc


def _add_path_rule(libc, ruleset_fd: int, path: str, dir_access: int, file_access: int) -> None:
    try:
        path_fd = os.open(path, O_PATH | O_CLOEXEC)
    except FileNotFoundError:
        return
    except OSError as exc:
        _fail(f"无法打开路径 {path}：{exc.strerror or exc}")
    try:
        mode = os.fstat(path_fd).st_mode
        allowed_access = dir_access if stat.S_ISDIR(mode) else file_access
        path_attr = LandlockPathBeneathAttr(allowed_access=allowed_access, parent_fd=path_fd)
        ctypes.set_errno(0)
        result = libc.syscall(
            ctypes.c_long(SYS_LANDLOCK_ADD_RULE),
            ctypes.c_int(ruleset_fd),
            ctypes.c_uint32(LANDLOCK_RULE_PATH_BENEATH),
            ctypes.byref(path_attr),
            ctypes.c_uint32(0),
        )
        if result != 0:
            error_number = ctypes.get_errno()
            _fail(f"添加路径规则失败（{path}）：{os.strerror(error_number)}")
    finally:
        os.close(path_fd)


def _dedupe_paths(paths: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw_path in paths:
        if not isinstance(raw_path, str) or not raw_path:
            continue
        resolved = os.path.realpath(raw_path)
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(resolved)
    return result


def apply_landlock(policy: dict) -> None:
    if not sys.platform.startswith("linux"):
        _fail(f"当前系统不支持 Linux Landlock：{sys.platform}")
    libc = _load_libc()
    ruleset_attr = LandlockRulesetAttr(handled_access_fs=ACCESS_FS_ALL_V1)
    ctypes.set_errno(0)
    ruleset_fd = int(
        libc.syscall(
            ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
            ctypes.byref(ruleset_attr),
            ctypes.c_size_t(ctypes.sizeof(ruleset_attr)),
            ctypes.c_uint32(0),
        )
    )
    if ruleset_fd < 0:
        error_number = ctypes.get_errno()
        _fail(f"内核不支持或未启用 Landlock：{os.strerror(error_number)}")
    try:
        for directory in _dedupe_paths(policy.get("ro_dirs") or []):
            _add_path_rule(libc, ruleset_fd, directory, ACCESS_FS_RO_DIR, ACCESS_FS_RO_FILE)
        for directory in _dedupe_paths(policy.get("rw_dirs") or []):
            _add_path_rule(libc, ruleset_fd, directory, ACCESS_FS_RW_DIR, ACCESS_FS_RW_FILE)
        for file_path in _dedupe_paths(policy.get("rw_files") or []):
            _add_path_rule(libc, ruleset_fd, file_path, ACCESS_FS_RW_DIR, ACCESS_FS_RW_FILE)

        ctypes.set_errno(0)
        prctl_result = int(
            libc.prctl(
                ctypes.c_int(PR_SET_NO_NEW_PRIVS),
                ctypes.c_ulong(1),
                ctypes.c_ulong(0),
                ctypes.c_ulong(0),
                ctypes.c_ulong(0),
            )
        )
        if prctl_result != 0:
            error_number = ctypes.get_errno()
            _fail(f"设置 PR_SET_NO_NEW_PRIVS 失败：{os.strerror(error_number)}")

        ctypes.set_errno(0)
        restrict_result = int(
            libc.syscall(
                ctypes.c_long(SYS_LANDLOCK_RESTRICT_SELF),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(0),
            )
        )
        if restrict_result != 0:
            error_number = ctypes.get_errno()
            _fail(f"启用 Landlock 限制失败：{os.strerror(error_number)}")
    finally:
        os.close(ruleset_fd)


def main() -> None:
    raw_config = os.environ.pop(LANDLOCK_CONFIG_ENV, None)
    if len(sys.argv) < 3:
        _fail("缺少目标可执行文件或参数")
    if not raw_config:
        _fail("缺少 Landlock 隔离配置")
    try:
        policy = json.loads(raw_config)
    except ValueError:
        _fail("Landlock 隔离配置不是合法的 JSON")
    if not isinstance(policy, dict):
        _fail("Landlock 隔离配置格式不正确")

    apply_landlock(policy)

    if os.isatty(0):
        try:
            import fcntl
            import termios

            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        except OSError:
            pass

    target_executable = sys.argv[1]
    target_argv = sys.argv[2:]
    try:
        os.execve(target_executable, target_argv, dict(os.environ))
    except FileNotFoundError:
        sys.stderr.write(f"目标可执行文件不存在：{target_executable}\n")
        sys.stderr.flush()
        sys.exit(127)
    except OSError as exc:
        sys.stderr.write(f"执行目标进程失败：{exc.strerror or exc}\n")
        sys.stderr.flush()
        sys.exit(126)


if __name__ == "__main__":
    main()
