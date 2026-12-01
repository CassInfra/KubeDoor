"""Isolated Kubernetes API clients and bounded, non-interactive executors."""

from __future__ import annotations

import asyncio
import copy
import difflib
import getopt
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import yaml

from .config import parse_kubeconfig, redact_export
from .data import DATA_OPERATIONS, check_data_query, run_data_query
from .policy import API_PATH, DIAGNOSTIC_PROGRAMS, TARGET_FLAGS, classify_operation, cli_verb


class ToolError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass
class _Run:
    task: asyncio.Task | None = None
    process: Any = None
    stream: Any = None
    response: Any = None
    cancelled: bool = False


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _basename(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name) or name in {".", ".."} or ".." in name:
        raise ToolError("INVALID_ARGUMENT", "Files must have plain basenames within the execution workspace")
    if name.startswith(".kubedoor-"):
        raise ToolError("INVALID_ARGUMENT", "Reserved workspace filename")
    return name


def _api_path(path: Any) -> str:
    if not isinstance(path, str):
        raise ToolError("INVALID_ARGUMENT", "Kubernetes API path is required")
    for _ in range(3):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    if not API_PATH.fullmatch(path) or any(p in {".", ".."} for p in path.split("/")) or any(c in path for c in "\\?#%\r\n\x00") or "//" in path:
        raise ToolError("INVALID_ARGUMENT", "Only absolute Kubernetes API paths on the selected server are allowed")
    return path


def _argv(arguments: dict) -> list[str]:
    argv = arguments.get("argv", [])
    if not isinstance(argv, list) or len(argv) > 512 or any(not isinstance(a, str) or "\x00" in a for a in argv):
        raise ToolError("INVALID_ARGUMENT", "argv must be an array of strings without NUL bytes")
    if sum(len(a) for a in argv) > 131072:
        raise ToolError("INVALID_ARGUMENT", "Command arguments are too large")
    return list(argv)


def _workspace_files(arguments: dict) -> dict[str, str]:
    files = arguments.get("files", {})
    if not isinstance(files, dict) or len(files) > 100:
        raise ToolError("INVALID_ARGUMENT", "files must be a map of basenames to text")
    for name, value in files.items():
        _basename(name)
        if not isinstance(value, str):
            raise ToolError("INVALID_ARGUMENT", "Workspace file contents must be text")
    if sum(len(v.encode()) for v in files.values()) > 10 * 1024 * 1024:
        raise ToolError("INVALID_ARGUMENT", "Workspace files exceed 10 MiB")
    stdin = arguments.get("stdin")
    if stdin is not None and (not isinstance(stdin, str) or len(stdin.encode()) > 10 * 1024 * 1024):
        raise ToolError("INVALID_ARGUMENT", "stdin must be text of at most 10 MiB")
    return dict(files)


# script 操作:在 KubeDoor 自己的容器里跑 Python / Bash,文件放在会话级工作区(不碰 K8s)
SCRIPT_LANGUAGES = frozenset({"python", "bash"})
SCRIPT_MAX_CODE = 65536
SCRIPT_DEFAULT_TIMEOUT = 120
SCRIPT_MAX_TIMEOUT = 600
SCRIPT_DEFAULT_OUTPUT = 256 * 1024
SCRIPT_MIN_OUTPUT = 1024
SCRIPT_MAX_OUTPUT = 4 * 1024 * 1024
SCRIPT_MAX_FILTER = 2048
SCRIPT_WORKSPACE_TTL = 24 * 3600
SCRIPT_WORKSPACE_ENV = "AI_WORKSPACE_DIR"
SCRIPT_WORKSPACE_ROOT = "/data/ai-workspace"
SCRIPT_WORKSPACE_FALLBACK = "kubedoor-workspace"


def _number(arguments: dict, key: str, default, low: float, high: float) -> float:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise ToolError("INVALID_ARGUMENT", f"{key} must be a number")
    value = float(value)
    if not low <= value <= high:
        raise ToolError("INVALID_ARGUMENT", f"{key} must be between {low:g} and {high:g}")
    return value


def _validate_output_options(arguments: dict) -> tuple[str | None, str | None]:
    """filter(jq 表达式)和 save_as(工作区文件名)是 diagnostic / script 共用的可选参数。"""
    script_filter = arguments.get("filter")
    if script_filter is not None and (not isinstance(script_filter, str) or not script_filter.strip()
                                      or len(script_filter) > SCRIPT_MAX_FILTER or "\x00" in script_filter
                                      or script_filter.startswith("-")):
        raise ToolError("INVALID_ARGUMENT", f"filter must be a jq expression of at most {SCRIPT_MAX_FILTER} characters")
    save_as = arguments.get("save_as")
    if save_as is not None:
        save_as = _basename(save_as)
    return script_filter, save_as


def validate_script(arguments: dict) -> dict:
    """Validate a script tool call and return its normalized execution spec.

    kubedoor-ai 在建立审批动作前用它提前校验参数；真正执行时 executor 还会再校验一次。
    """
    if not isinstance(arguments, dict):
        raise ToolError("INVALID_ARGUMENT", "arguments must be an object")
    language = arguments.get("language")
    if language not in SCRIPT_LANGUAGES:
        raise ToolError("INVALID_ARGUMENT", "language must be python or bash")
    code = arguments.get("code")
    if not isinstance(code, str) or not 1 <= len(code) <= SCRIPT_MAX_CODE or "\x00" in code:
        raise ToolError("INVALID_ARGUMENT", f"code must be 1..{SCRIPT_MAX_CODE} characters of text")
    files = _workspace_files(arguments)
    script_filter, save_as = _validate_output_options(arguments)
    return {"language": language, "code": code, "files": files, "stdin": arguments.get("stdin"),
            "timeout": _number(arguments, "timeout", SCRIPT_DEFAULT_TIMEOUT, 1, SCRIPT_MAX_TIMEOUT),
            "output_limit": int(_number(arguments, "output_limit", SCRIPT_DEFAULT_OUTPUT, SCRIPT_MIN_OUTPUT, SCRIPT_MAX_OUTPUT)),
            "filter": script_filter, "save_as": save_as}


def _script_timeout(arguments: dict) -> float:
    """execute() 放宽外层等待用：参数不合法时按默认值，真正执行时 validate_script 会报错"""
    value = arguments.get("timeout", SCRIPT_DEFAULT_TIMEOUT) if isinstance(arguments, dict) else SCRIPT_DEFAULT_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(SCRIPT_DEFAULT_TIMEOUT)
    return min(max(float(value), 1.0), float(SCRIPT_MAX_TIMEOUT))


def _usable_directory(path: Path, create: bool) -> bool:
    try:
        if create:
            path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            return False
        fd, probe = tempfile.mkstemp(prefix=".kubedoor-probe-", dir=path)
        os.close(fd)
        os.unlink(probe)
        return True
    except OSError:
        return False


def _workspace_root() -> Path:
    """会话工作区根目录：AI_WORKSPACE_DIR → /data/ai-workspace（要已存在）→ 临时目录/kubedoor-workspace"""
    configured = os.environ.get(SCRIPT_WORKSPACE_ENV, "").strip()
    if configured and _usable_directory(Path(configured), True):
        return Path(configured)
    if not configured and _usable_directory(Path(SCRIPT_WORKSPACE_ROOT), False):
        return Path(SCRIPT_WORKSPACE_ROOT)
    fallback = Path(tempfile.gettempdir()) / SCRIPT_WORKSPACE_FALLBACK
    if _usable_directory(fallback, True):
        return fallback
    raise ToolError("WORKSPACE_UNAVAILABLE", "会话工作区目录不可写（AI_WORKSPACE_DIR、/data/ai-workspace 和临时目录都不行）")


def _cleanup_workspaces(root: Path) -> None:
    """删除 24 小时没改过的会话目录；删不掉的下次再删"""
    cutoff = time.time() - SCRIPT_WORKSPACE_TTL
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _session_workspace(session_id: str) -> Path:
    """<root>/<session_id>/：目录 0700；只允许 basename，不能越出根目录。

    先清理再建目录：否则一个 25 小时没动静的会话刚建好目录，就会被同一次调用的清理按 mtime 删掉。
    """
    root = _workspace_root()
    _cleanup_workspaces(root)
    directory = root / _basename(str(session_id or ""))
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            directory.chmod(0o700)
        os.utime(directory, None)   # 标记本次使用，下次清理不会把它当成过期目录
    except OSError:
        raise ToolError("WORKSPACE_UNAVAILABLE", "会话工作区不可写") from None
    return directory


def _write_workspace_file(directory: Path, name: str, content: str | bytes, *, reserved: bool = False) -> int:
    target = directory / (name if reserved else _basename(name))
    data = content.encode("utf-8") if isinstance(content, str) else content
    try:
        target.write_bytes(data)
        if os.name != "nt":
            target.chmod(0o600)
    except OSError:
        raise ToolError("WORKSPACE_UNAVAILABLE", f"无法写入工作区文件 {name}") from None
    return len(data)


def _workspace_listing(directory: Path) -> list[str]:
    try:
        return sorted(item.name for item in directory.iterdir()
                      if item.is_file() and not item.name.startswith(".kubedoor-"))
    except OSError:
        return []


def _discard_file(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# Additional diagnostic programs only accept the options listed below, parsed
# with the same getopt rules as the real tool. A whitelist is used instead of
# denied_flags because combined short options (busybox "nc -ve sh"), inline
# values ("iperf3 -F/path") and single-dash long options ("nmap -script") slip
# past a blacklist. Operands must match the rule and may never start with "-",
# so permutation differences cannot turn an operand into an option. Process
# tools only see the executing Pod (kubedoor-agent or kubedoor-ai): neither
# runs with hostPID, so business processes need pod_exec.
# Intentionally not enabled (some are installed for interactive terminals):
#   strace          starts arbitrary commands; -p only reaches the executing Pod,
#                   needs SYS_PTRACE, can read that Pod's I/O and never exits by itself
#   watch, time, stdbuf, timeout  run arbitrary commands
#   awk, sed        run commands (system(), sed "e" and "w")
#   tar, zip, gzip  exec hooks (--to-command, --checkpoint-action=exec, zip -TT); workspace
#                   files are UTF-8 text, so archives cannot be supplied anyway
#   pkill           kills processes; htop needs a terminal
#   file            "-m" magic files print the contents of arbitrary host files
#   crictl          not installed: needs the node's container runtime socket (node root)
_HOST = r"[A-Za-z0-9:][A-Za-z0-9.:%_-]{0,252}"  # DNS name, IPv4/IPv6 address, port or port range
_PIDS = r"[0-9]{1,9}(?:,[0-9]{1,9}){0,63}"
_USERS = r"[A-Za-z0-9_][A-Za-z0-9._,-]{0,63}"
_SECONDS = r"[0-9]{1,4}(?:\.[0-9]{1,3})?"
_OFFSET = r"(?:0[xX][0-9a-fA-F]{1,16}|[0-9]{1,16})"


@dataclass(frozen=True)
class _Options:
    short: str = ""                             # getopt short options; "x:" takes a value
    long: tuple = ()                            # exact long names; "name=" takes a value
    values: dict = field(default_factory=dict)  # option -> regex its value must fully match
    operand: str | None = None                  # regex for every operand; None forbids operands
    max_operands: int = 64
    required: tuple = ()                        # at least one of these options must be given
    file_options: tuple = ()                    # options whose value is a supplied workspace file
    data: bool = False                          # reads stdin; operands are supplied workspace files


_DIAGNOSTIC_OPTIONS = {
    # Port probes only (-z sends no data); exec (-e/-c), listening (-l), proxies and stdin are rejected.
    "nc": _Options("zvnu46w:", values={"-w": "[0-9]{1,3}"}, operand=_HOST, max_operands=8, required=("-z",)),
    # TCP connect scans (--unprivileged is added); NSE scripts, output and target files,
    # spoofing, payloads and version/OS probes are rejected.
    "nmap": _Options("p:s:P:T:nvFr46", ("top-ports=", "open", "reason", "max-retries=", "host-timeout=", "min-rate=", "max-rate="),
                     {"-p": "[0-9][0-9,-]{0,199}|-", "-s": "[Tn]", "-P": "n", "-T": "[0-5]", "--top-ports": "[0-9]{1,5}",
                      "--max-retries": "[0-9]{1,2}", "--host-timeout": "[0-9]{1,5}(?:ms|s|m|h)?",
                      "--min-rate": "[0-9]{1,6}", "--max-rate": "[0-9]{1,6}"},
                     operand=r"[A-Za-z0-9:][A-Za-z0-9.:%/_-]{0,252}"),
    # A bounded packet count (-c, or -D to list interfaces); reading/writing pcap files (-r/-w),
    # filter files (-F) and post-rotate commands (-z) are rejected. Needs root with CAP_NET_RAW.
    "tcpdump": _Options("c:i:nveqtAXxs:lpDS", values={"-c": "[1-9][0-9]{0,3}|10000", "-s": "[0-9]{1,6}",
                                                      "-i": "[A-Za-z0-9][A-Za-z0-9._:@-]{0,31}"},
                        operand=r"[A-Za-z0-9_.:/\[\]&|!=<>()+*%^~, -]{1,200}", required=("-c", "-D")),
    # UDP/ICMP route tracing; TCP and port probes (-T/-p/-M/-P/-U) and source routing are rejected.
    "traceroute": _Options("nI46Fem:f:q:w:z:N:", values={"-m": "[0-9]{1,3}", "-f": "[0-9]{1,3}", "-q": "[0-9]{1,2}",
                                                         "-w": "[0-9.,]{1,20}", "-z": "[0-9.]{1,8}", "-N": "[0-9]{1,3}"},
                           operand=_HOST, max_operands=2),
    # Non-interactive reports (--report is added unless another format is chosen); TCP/UDP/SCTP
    # port probes, host-list files (-F) and the curses/GTK interfaces are rejected.
    "mtr": _Options("rwjCnb46em:f:i:c:s:G:Z:o:", ("report", "report-wide", "json", "csv", "no-dns", "show-ips", "report-cycles="),
                    {"-m": "[0-9]{1,3}", "-f": "[0-9]{1,3}", "-i": _SECONDS, "-c": "[1-9][0-9]?|100",
                     "--report-cycles": "[1-9][0-9]?|100", "-s": "[0-9]{1,5}", "-G": _SECONDS, "-Z": "[0-9]{1,3}",
                     "-o": "[A-Z ]{1,20}"},
                    operand=_HOST, max_operands=1),
    # Client tests of at most 60 s; server/daemon mode, payload files (-F), log/pid files and
    # authentication files are rejected.
    "iperf3": _Options("c:p:t:P:Rub:l:w:N46Ji:f:O:", ("bidir", "connect-timeout="),
                       {"-c": _HOST, "-p": "[0-9]{1,5}", "-t": "[1-9]|[1-5][0-9]|60", "-P": "[1-9]|1[0-6]",
                        "-b": r"[0-9]{1,6}(?:\.[0-9]{1,3})?[KMGkmg]?", "-l": "[0-9]{1,7}[KMkm]?", "-w": "[0-9]{1,7}[KMkm]?",
                        "-i": _SECONDS, "-f": "[kmgtKMGT]", "-O": "[0-9]{1,2}", "--connect-timeout": "[0-9]{1,6}"},
                       required=("-c",)),
    # Batch mode only (-b, and -n 1 unless given); the ENVIRON field is rejected.
    "top": _Options("bcd:Hin:o:p:Su:U:1E:e:s", values={"-d": _SECONDS, "-n": "[1-9][0-9]?", "-o": "[+-]?[%A-Za-z+]{1,10}",
                                                       "-p": _PIDS, "-u": _USERS, "-U": _USERS,
                                                       "-E": "[kmgtpeKMGTPE]", "-e": "[kmgtpeKMGTPE]"}),
    # Matching only (pkill is not enabled); pidfiles (-F/-L) and environment matching (--env) are rejected.
    "pgrep": _Options("acd:fg:G:ilnoO:P:r:s:t:u:U:vwxA",
                      values={"-d": "[ ,;:|]{1,4}", "-g": _PIDS, "-G": _USERS, "-O": "[0-9]{1,9}", "-P": _PIDS,
                              "-r": "[A-Za-z,]{1,16}", "-s": _PIDS, "-t": "[A-Za-z0-9/,]{1,32}", "-u": _USERS, "-U": _USERS},
                      operand=r"[^-\x00-\x1f][^\x00-\x1f]{0,255}", max_operands=1),
    # Reading or writing rc files (-c/-C/-n/-N) is rejected.
    "pmap": _Options("xXdqpA:", values={"-A": "[0-9a-fA-Fx,]{1,40}"}, operand="[0-9]{1,9}"),
    "pwdx": _Options(operand="[0-9]{1,9}"),
    # -s (repeat) also needs -c (count): the command must finish on its own.
    "free": _Options("bkmghltwvLs:c:", ("si",), {"-s": _SECONDS, "-c": "[1-9][0-9]{0,2}"}),
    # A delay also needs a count.
    "vmstat": _Options("afmnsdDtwyS:p:", values={"-S": "[kKmM]", "-p": "[A-Za-z][A-Za-z0-9._-]{0,31}"},
                       operand="[0-9]{1,5}", max_operands=2),
    "uptime": _Options("ps"),
    "w": _Options("hisfoup", operand="[A-Za-z0-9_][A-Za-z0-9._-]{0,31}", max_operands=1),
    # One snapshot (--once is added); /proc/slabinfo is readable by root only.
    "slabtop": _Options("os:", values={"-s": "[abcdlnopsu]"}),
    # At most one input operand, so no output file is written.
    "xxd": _Options("abeEiprudc:g:l:o:s:", values={"-c": "[0-9]{1,4}", "-g": "[0-9]{1,4}", "-l": _OFFSET,
                                                   "-o": _OFFSET, "-s": "[+-]{0,2}" + _OFFSET},
                    max_operands=1, data=True),
    "hexdump": _Options("bcCdovxe:f:n:s:", values={"-e": r"[^\x00]{1,256}", "-n": _OFFSET, "-s": _OFFSET + "[bkm]?"},
                        file_options=("-f",), data=True),
    "base64": _Options("diw:", ("decode", "ignore-garbage", "wrap="), {"-w": "[0-9]{1,5}", "--wrap": "[0-9]{1,5}"},
                       max_operands=1, data=True),
}
# sysstat parses its own arguments: combinable letters, options with a value
# and numbers (interval and count; an interval without a count never exits).
# pidstat -e (runs a program) and iostat -f/+f (alternate sysfs directory) are rejected.
_SYSSTAT_OPTIONS = {
    "iostat": ("cdhkmNstxyz", {"-o": "JSON", "-p": r"ALL|[A-Za-z][A-Za-z0-9,._-]{0,127}"}, r"[A-Za-z][A-Za-z0-9._-]{0,63}"),
    "mpstat": ("AnTuH", {"-o": "JSON", "-I": "(?:SUM|CPU|SCPU|ALL)(?:,(?:SUM|CPU|SCPU|ALL)){0,3}",
                         "-N": "ALL|[0-9][0-9,-]{0,63}", "-P": "ALL|[0-9][0-9,-]{0,63}"}, None),
    "pidstat": ("dHhIlRrstuvw", {"-C": "[A-Za-z0-9_][A-Za-z0-9._-]{0,63}", "-G": "[A-Za-z0-9_][A-Za-z0-9._-]{0,63}",
                                 "-p": "ALL|SELF|" + _PIDS, "-T": "TASK|CHILD|ALL"}, None),
}
# ps and lsof only read /proc and are checked separately below.
EXTRA_DIAGNOSTIC_PROGRAMS = frozenset(_DIAGNOSTIC_OPTIONS) | frozenset(_SYSSTAT_OPTIONS) | {"ps", "lsof", "tccli"}

# 腾讯云长期密钥（SecretId / SecretKey）。由 kubedoor-ai 的 TencentCloudManager 在启动和保存配置后注入，
# 只传给 tccli 子进程；kubedoor-agent 也 import 这个模块，但从不注入，所以在 agent 里调用 tccli 会报
# CREDENTIALS_MISSING。不要放进 os.environ：kubectl / istioctl 等其他子进程不需要、也不应该看到它。
TENCENTCLOUD_ENV: dict[str, str] = {}
# 只开放数据库相关服务（以及查安全组的 vpc、测试连接用的 sts），其他 tccli 服务一律拒绝。
_TCCLI_SERVICES = frozenset({
    "cdb", "postgres", "cynosdb", "tdcpg", "mongodb", "sqlserver", "dcdb", "mariadb", "tdmysql",
    "redis", "keewidb", "memcached", "ctsdb", "tcaplusdb", "vdb", "dbdc", "dts", "dbbrain", "dbs", "tdai",
    "vpc",
})
_TCCLI_SERVICE = re.compile(r"[a-z][a-z0-9]{0,31}")
_TCCLI_ACTION = re.compile(r"[A-Z][A-Za-z0-9]{1,63}")
_TCCLI_PARAM = re.compile(r"--[A-Za-z][A-Za-z0-9_.-]{0,63}")
# tccli 通用参数里会覆盖凭证、换接入点、读本地配置或文件的，一律不允许；凭证只走环境变量。
# tccli 的全局参数区分大小写（--endpoint 是全局接入点，--Endpoint 是 DTS / DBS 的业务参数），
# 所以先按原样比对，再按去掉 -/_ 并小写后的名字比对凭证类参数。
_TCCLI_DENIED_EXACT = frozenset({
    "secretId", "secretKey", "token", "role-arn", "role-session-name", "use-cvm-role", "endpoint",
    "profile", "version", "https-proxy", "cli-input-json", "generate-cli-skeleton", "waiter", "request-client",
})
_TCCLI_DENIED_NORMALIZED = frozenset({
    "secretid", "secretkey", "token", "rolearn", "rolesessionname", "usecvmrole", "profile", "version",
    "httpsproxy", "cliinputjson", "generatecliskeleton", "waiter", "requestclient",
})
_TCCLI_SENSITIVE = re.compile(r"(?i)(secret|token|credential|accesskey|privatekey)")
# Appended to a failed result so the assistant can explain missing privileges.
_PRIVILEGE_HINTS = {
    "tcpdump": "tcpdump needs root with CAP_NET_RAW. kubedoor-agent runs as root, but its container may lack NET_RAW "
               "(CRI-O default or a restricted Pod security policy): add securityContext.capabilities.add: [NET_RAW] to the "
               "kubedoor-agent container. kubedoor-ai runs as a non-root user and cannot capture packets.",
    "mtr": "mtr sends probes through mtr-packet, which needs CAP_NET_RAW in the container; use traceroute without -I "
           "(unprivileged UDP probes) instead.",
    "traceroute": "ICMP tracing (-I) needs raw sockets (CAP_NET_RAW); omit -I to use unprivileged UDP probes.",
    "slabtop": "/proc/slabinfo is readable by root only; kubedoor-ai runs as a non-root user.",
}


def _failure_message(operation: str, program: str, exit_code: int, stderr: str) -> str:
    message = f"{program} exited with status {exit_code}"
    hint = _PRIVILEGE_HINTS.get(program) if operation == "diagnostic" else None
    if hint and re.search(r"(?i)permission|not permitted", stderr):
        message = f"{message}. {hint}"
    return message


def _check_sysstat(program: str, argv: list[str]) -> None:
    letters, values, operand = _SYSSTAT_OPTIONS[program]
    numbers, index = 0, 0
    while index < len(argv):
        token = argv[index]
        index += 1
        if token in values:
            value = argv[index] if index < len(argv) else ""
            # iostat -p takes the following device list only when it is not a number or an option.
            if program == "iostat" and token == "-p" and (not value or value.isdigit() or value.startswith("-")):
                continue
            if not re.fullmatch(values[token], value):
                raise ToolError("INVALID_ARGUMENT", f"Invalid value for {program} {token}")
            index += 1
        elif re.fullmatch(rf"-[{letters}]+|--(?:human|compact|pretty)|--dec=[0-2]", token):
            continue
        elif re.fullmatch(r"[0-9]{1,6}", token):
            numbers += 1
        elif not (operand and re.fullmatch(operand, token)):
            raise ToolError("UNSUPPORTED_COMMAND", f"{program} option or operand is not enabled: {token[:40]}")
    if numbers not in {0, 2}:
        raise ToolError("INVALID_ARGUMENT", f"{program} needs an interval and a count together, for example: {program} 1 5")


def _tccli_argv(argv: list[str], arguments: dict) -> list[str]:
    """Validate `tccli <service> <Action> --param value...` and return the argv to run.

    tccli 的产品参数名随 Action 变化，不能套用固定 getopt 白名单；这里按结构校验：
    两个位置参数（服务缩写、Action） + 任意个 `--参数名 值` / `--参数名=值`。
    凭证、接入点、配置档、读本地文件等通用参数在 _TCCLI_DENIED_PARAMS 里明确拒绝。
    """
    if arguments.get("stdin") is not None or arguments.get("files"):
        raise ToolError("INVALID_ARGUMENT", "tccli does not read stdin or workspace files")
    if len(argv) < 2:
        raise ToolError("INVALID_ARGUMENT", "tccli requires a service and an Action, e.g. cdb DescribeDBInstances")
    service, action = argv[0], argv[1]
    if not _TCCLI_SERVICE.fullmatch(service) or service not in _TCCLI_SERVICES:
        raise ToolError("UNSUPPORTED_COMMAND", f"tccli service is not enabled: {service[:40]}")
    if not _TCCLI_ACTION.fullmatch(action):
        raise ToolError("INVALID_ARGUMENT", "tccli Action must start with an uppercase letter")
    if not (TENCENTCLOUD_ENV.get("TENCENTCLOUD_SECRET_ID") and TENCENTCLOUD_ENV.get("TENCENTCLOUD_SECRET_KEY")):
        raise ToolError("CREDENTIALS_MISSING", "腾讯云凭证未启用：请管理员在「系统管理 → AI助手 → 腾讯云凭证」中填写并开启")
    expecting_value = False
    for token in argv[2:]:
        if expecting_value:
            expecting_value = False
            if "\x00" in token or len(token) > 8192:
                raise ToolError("INVALID_ARGUMENT", "tccli parameter value is invalid")
            if token.startswith("-") and token != "-" and not re.fullmatch(r"-[0-9]+(?:\.[0-9]+)?", token):
                raise ToolError("INVALID_ARGUMENT", f"tccli parameter value looks like an option: {token[:40]}")
            continue
        if not token.startswith("--"):
            raise ToolError("INVALID_ARGUMENT", f"tccli parameters must be --name value pairs: {token[:40]}")
        name, equal, inline = token.partition("=")
        if not _TCCLI_PARAM.fullmatch(name):
            raise ToolError("INVALID_ARGUMENT", f"Invalid tccli parameter: {name[:40]}")
        normalized = name[2:].replace("-", "").replace("_", "").lower()
        if (name[2:] in _TCCLI_DENIED_EXACT or normalized in _TCCLI_DENIED_NORMALIZED
                or _TCCLI_SENSITIVE.search(normalized)):
            raise ToolError("UNSUPPORTED_COMMAND", f"tccli parameter is not enabled: {name[:40]}")
        if equal and ("\x00" in inline or len(inline) > 8192):
            raise ToolError("INVALID_ARGUMENT", "tccli parameter value is invalid")
        if not equal:
            expecting_value = True
    if expecting_value:
        raise ToolError("INVALID_ARGUMENT", "tccli parameter is missing its value")
    return list(argv)


def _extra_diagnostic_argv(program: str, argv: list[str], files: dict, arguments: dict) -> list[str]:
    """Validate an additional diagnostic program and return the argv to run."""
    if program == "tccli":
        return _tccli_argv(argv, arguments)
    if program == "ps":
        # procps falls back to BSD parsing when SYSV parsing fails, so any short
        # option group or value containing "e" could become BSD "e" (environment).
        if any("environ" in token.lower() or not token.startswith("--") and "e" in token for token in argv):
            raise ToolError("UNSUPPORTED_COMMAND", "ps only allows the letter e inside --name=value options because BSD-style "
                                                   "e prints process environments; use -A instead of -e and --format=, "
                                                   "--sort= or --user= for values")
        return argv
    if program == "lsof":
        if any(re.match(r"[+-]r", token) for token in argv):
            raise ToolError("UNSUPPORTED_COMMAND", "lsof repeat mode (-r/+r) never exits")
        return argv
    if program in _SYSSTAT_OPTIONS:
        _check_sysstat(program, argv)
        return argv
    spec = _DIAGNOSTIC_OPTIONS[program]
    if arguments.get("stdin") is not None and not spec.data:
        raise ToolError("INVALID_ARGUMENT", f"{program} does not read stdin")
    long_names = {name.rstrip("=") for name in spec.long}
    for token in argv:
        # getopt accepts abbreviations; require exact names so the tool cannot resolve them differently.
        if token.startswith("--") and token != "--" and token[2:].split("=", 1)[0] not in long_names:
            raise ToolError("UNSUPPORTED_COMMAND", f"{program} option is not enabled: {token.split('=', 1)[0][:40]}")
    try:
        options, operands = getopt.gnu_getopt(argv, spec.short, list(spec.long))
    except getopt.GetoptError as exc:
        raise ToolError("UNSUPPORTED_COMMAND", f"{program}: {exc.msg}; only a safe subset of options is enabled") from None
    names = {name for name, _ in options}
    for name, value in options:
        if name in spec.file_options:
            _basename(value)
            if value not in files:
                raise ToolError("INVALID_ARGUMENT", "Referenced files must be supplied in files")
        elif name in spec.values and not re.fullmatch(spec.values[name], value):
            raise ToolError("INVALID_ARGUMENT", f"Invalid value for {program} {name}")
    if spec.required and not names & set(spec.required):
        raise ToolError("INVALID_ARGUMENT", f"{program} requires {' or '.join(spec.required)}")
    if len(operands) > spec.max_operands:
        raise ToolError("INVALID_ARGUMENT", f"Too many {program} operands")
    for operand in operands:
        if spec.data and operand != "-":
            _basename(operand)
            if operand not in files:
                raise ToolError("INVALID_ARGUMENT", "Diagnostic files must be supplied in files")
        elif not spec.data and (spec.operand is None or operand.startswith("-") or not re.fullmatch(spec.operand, operand)):
            raise ToolError("INVALID_ARGUMENT", f"Invalid {program} operand: {operand[:40]}")
    if program == "free" and "-s" in names and "-c" not in names:
        raise ToolError("INVALID_ARGUMENT", "free -s also needs -c so the command finishes")
    if program == "vmstat" and len(operands) == 1:
        raise ToolError("INVALID_ARGUMENT", "vmstat needs a delay and a count together, for example: vmstat 1 5")
    if program == "top" and any("environ" in value.lower() for _, value in options):
        raise ToolError("UNSUPPORTED_COMMAND", "top ENVIRON field is not allowed")
    if program == "nmap":
        return ["--unprivileged", *argv]
    if program == "top":
        return ["-b", *argv, *([] if "-n" in names else ["-n", "1"])]
    if program == "mtr" and not names & {"-r", "-w", "-j", "-C", "--report", "--report-wide", "--json", "--csv"}:
        return ["--report", *argv]
    if program == "slabtop":
        return ["--once", *argv]
    return argv


def validate_diagnostic(arguments: dict) -> tuple[str, list[str]]:
    """Validate a diagnostic tool call and return (program, argv).

    kubedoor-ai 在建立审批动作前用它提前校验 tccli 参数；真正执行时 executor 还会再校验一次。
    """
    program, argv, _files = _validate_cli("diagnostic", arguments)
    _validate_output_options(arguments)
    return str(program), list(argv)


def _kubectl_output_format(argv: list[str]) -> str | None:
    """Value of -o/--output, including attached (-ojson) and equals (-o=json) forms."""
    for index, token in enumerate(argv):
        if token == "--":
            return None
        name, equal, inline = token.partition("=")
        if name in {"-o", "--output"}:
            return inline if equal else (argv[index + 1] if index + 1 < len(argv) else "")
        if token.startswith("-o") and not token.startswith("--") and len(token) > 2:
            return token[2:].lstrip("=")
    return None


def _kubectl_all_namespaces(argv: list[str]) -> bool:
    for token in argv:
        if token == "--":
            return False
        if token == "-A" or token == "--all-namespaces":
            return True
        name, equal, inline = token.partition("=")
        if equal and name in {"-A", "--all-namespaces"} and inline.strip().lower() not in {"false", "0"}:
            return True
    return False


def _validate_cli(operation: str, arguments: dict) -> tuple[str, list[str], dict]:
    program = operation if operation in {"kubectl", "istioctl"} else arguments.get("program")
    if operation == "diagnostic" and program not in DIAGNOSTIC_PROGRAMS:
        raise ToolError("UNSUPPORTED_PROGRAM", "Diagnostic program is not enabled")
    argv, files = _argv(arguments), _workspace_files(arguments)
    if program == "curl":
        normalized = []
        boolean_flags = set("qsSfkvIiLNOJVhaBglR#012346p")
        value_flags = set("EDTobcdHuXxAermwyYzCtPUKF")
        for token in argv:
            if token.startswith("-") and not token.startswith("--") and len(token) > 2:
                index = 1
                while index < len(token):
                    flag = token[index]
                    if flag in value_flags:
                        normalized.append("-" + token[index:])
                        break
                    if flag not in boolean_flags:
                        raise ToolError("INVALID_ARGUMENT", "Use separate or full curl option names")
                    normalized.append("-" + flag)
                    index += 1
            else:
                normalized.append(token)
        argv = normalized
    # Only remote kubectl/istioctl arguments after -- may address Pod paths.
    # Diagnostic operands remain local and must be validated after -- as well.
    before_separator = argv if operation == "diagnostic" else (argv[:argv.index("--")] if "--" in argv else argv)
    # Additional programs are whitelisted first so errors name the offending option;
    # their -f/-o/-T style flags are not files, but host path checks below still apply.
    extra = operation == "diagnostic" and program in EXTRA_DIAGNOSTIC_PROGRAMS
    run_argv = _extra_diagnostic_argv(program, argv, files, arguments) if extra else argv
    if program == "tccli":
        # tccli 的参数是腾讯云 API 参数，不是主机路径 / URL；_tccli_argv 已经完整校验，跳过下面的文件检查
        return str(program), run_argv, files
    if operation == "diagnostic":
        for token in argv:
            if not token.startswith("-") or token.startswith("--") or len(token) <= 2:
                continue
            if program == "jq" and not token.startswith("-f") and any(flag not in "crenRsSCMajb0" for flag in token[1:]):
                raise ToolError("INVALID_ARGUMENT", "Use separate jq options for file arguments")
            if program == "yq" and not token.startswith(("-I", "-p", "-o", "-f")):
                raise ToolError("INVALID_ARGUMENT", "Use separate or full yq option names")
            if program == "rg" and "f" in token[1:] and not token.startswith("-f"):
                raise ToolError("INVALID_ARGUMENT", "Use separate rg options for file arguments")
        denied_flags = {
            "jq": {"-L", "--library-path"},
            "yq": {"-s", "--split-exp", "--split-exp-file"},
            "curl": {"-K", "--config", "-n", "--netrc", "--netrc-optional", "--unix-socket", "--abstract-unix-socket", "--proto", "--proto-redir", "-F", "--form"},
            "rg": {"--pre", "--hostname-bin"},
            "openssl": {"-engine", "-provider", "-provider-path", "-config", "-extfile"},
        }.get(program, set())
        if any(a.split("=", 1)[0] in denied_flags or program == "jq" and a.startswith("-L")
               or program == "curl" and a.startswith(("-K", "-F"))
               or program == "yq" and a.startswith("--security-") for a in argv):
            raise ToolError("UNSUPPORTED_COMMAND", "Diagnostic configuration, plugins and external-command hooks are not allowed")
    if operation in {"kubectl", "istioctl"}:
        if any(a.split("=", 1)[0] in TARGET_FLAGS | {"-s"}
               or a.startswith("-s") and not a.startswith("--")
               or operation == "istioctl" and (a == "-c" or a.startswith("-c") and not a.startswith("--"))
               for a in before_separator):
            raise ToolError("TARGET_OVERRIDE", "Cluster target and credentials cannot be overridden")
        verb, _ = cli_verb(argv)
        if verb in {"config", "proxy", "port-forward", "plugin", "krew", "completion"}:
            raise ToolError("UNSUPPORTED_COMMAND", "This command can change credentials or create an unbounded process")
        if any(a in {"-t", "--tty", "--interactive"} or a.startswith("--tty=") for a in before_separator):
            raise ToolError("INVALID_ARGUMENT", "Interactive commands are not supported")
        if _kubectl_all_namespaces(before_separator):
            output = _kubectl_output_format(before_separator)
            if output is not None and output.strip().lower() in {"yaml", "json"}:
                raise ToolError("INVALID_ARGUMENT", "全集群 -o yaml/json 输出太大；请加 namespace/label 或改用 -o wide；需要详情请指定资源名")
    file_flags = {"-f", "--filename", "-k", "--kustomize", "--values", "--file", "--config", "-K", "--slurpfile", "--rawfile",
                  "-in", "-out", "-key", "-cert", "-CAfile", "-CApath", "-config", "-rand", "--output", "-o", "--patch-file",
                  "--template", "--from-file", "--from-env-file", "--netrc-file", "--cookie-jar", "--cert",
                  "--key", "--cacert", "--capath", "--upload-file", "-T", "--ignore-file", "--files-from", "--argfile"}
    if program == "curl":
        file_flags |= {"-c", "-b", "--cookie", "-E", "-D", "--dump-header"}
    for index, token in enumerate(before_separator):
        if token in {"--raw"} or token.startswith("--raw="):
            value = token.partition("=")[2] if "=" in token else (before_separator[index + 1] if index + 1 < len(before_separator) else "")
            _api_path(value)
            continue
        if index > 0 and before_separator[index - 1] == "--raw":
            continue
        flag, equal, inline = token.partition("=")
        if token.startswith(("-f", "-k", "-K", "-o")) and not token.startswith("--") and len(token) > 2:
            flag, equal, inline = token[:2], "=", token[2:]
        if program == "curl" and token.startswith(("-T", "-b", "-c", "-E", "-D")) and not token.startswith("--") and len(token) > 2:
            flag, equal, inline = token[:2], "=", token[2:]
        is_file = flag in file_flags and not extra
        if operation in {"kubectl", "istioctl"} and flag in {"-o", "--output"}:
            is_file = False  # Kubernetes -o selects an output format, not a host file.
            output = inline if equal else (before_separator[index + 1] if index + 1 < len(before_separator) else "")
            if output.startswith(("go-template-file=", "jsonpath-file=")):
                template_path = output.split("=", 1)[1]
                _basename(template_path)
                if template_path not in files:
                    raise ToolError("INVALID_ARGUMENT", "Output template files must be supplied in files")
        if operation == "diagnostic" and ((program == "rg" and flag == "-o") or (program == "yq" and flag in {"-o", "--output-format"})):
            is_file = False
        if operation == "diagnostic" and ((program == "curl" and flag in {"-f", "-k"}) or (program == "yq" and flag == "-f")):
            is_file = False
        if is_file:
            value = inline if equal else (before_separator[index + 1] if index + 1 < len(before_separator) else "")
            if program == "curl" and flag in {"-b", "--cookie"} and "=" in value:
                continue  # A cookie name=value is literal data, not a file.
            # jq --rawfile/--slurpfile take a variable name before the filename.
            if flag in {"--slurpfile", "--rawfile"}:
                value = before_separator[index + 2] if index + 2 < len(before_separator) else ""
            if flag == "--from-file" and "=" in value:
                value = value.split("=", 1)[1]
            if value == "-":
                continue
            _basename(value)
            output_flag = operation == "diagnostic" and flag in {"-out", "--output", "-o", "--cookie-jar", "-c", "-D", "--dump-header"}
            if not output_flag and value not in files:
                raise ToolError("INVALID_ARGUMENT", "Referenced files must be supplied in files")
        if re.match(r"(?i)^file://", token) or re.search(r"(?:^|[=@])(?:[A-Za-z]:[\\/]|/[^/])|(?:^|[=@/\\])\.\.[/\\]", token):
            # URLs used by curl are network inputs; filesystem URLs are never allowed.
            if not re.match(r"^https?://", token):
                raise ToolError("INVALID_ARGUMENT", "Host filesystem paths are not available to tools")
        if token.startswith("file:"):
            input_file = token.removeprefix("file:")
            _basename(input_file)
            if input_file not in files:
                raise ToolError("INVALID_ARGUMENT", "Diagnostic files must be supplied in files")
        if operation == "diagnostic" and program == "curl" and "@" in token and not re.match(r"^https?://", token):
            input_file = token.rsplit("@", 1)[1].split(";", 1)[0]
            _basename(input_file)
            if input_file not in files:
                raise ToolError("INVALID_ARGUMENT", "curl upload files must be supplied in files")
        if operation in {"kubectl", "istioctl"} and flag in {"-f", "--filename", "-k", "--kustomize"} and equal and "://" in inline:
            raise ToolError("INVALID_ARGUMENT", "Remote manifests are forbidden")
    return str(program), run_argv, files


def _relax_x509_strict(api_client) -> None:
    """Verify the API server like kubectl does: CA chain and hostname, without OpenSSL's X509 strict mode.

    On Python 3.13+ urllib3 (2.3+) sets VERIFY_X509_STRICT, as ssl.create_default_context() does.
    Older clusters (e.g. Huawei CCE created in 2020) have a CA without Subject Key Identifier, so
    the API server certificate has no Authority Key Identifier, renewed or not, and every call
    fails with "Missing Authority Key Identifier". The SDK has no switch, so the pool gets its own
    SSLContext. One per client: urllib3 loads ca_certs into the given context on every connection,
    a shared context would end up trusting every cluster's CA.
    """
    if not api_client.configuration.verify_ssl:
        return
    from urllib3.util.ssl_ import create_urllib3_context

    context = create_urllib3_context()
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    pool_kw = api_client.rest_client.pool_manager.connection_pool_kw
    if not any(pool_kw.get(key) for key in ("ca_certs", "ca_cert_dir", "ca_cert_data")):
        # urllib3 falls back to the system CAs only for its own default context.
        context.load_default_certs()
    pool_kw["ssl_context"] = context


class KubernetesExecutor:
    """Each instance owns one selected cluster and an independent ApiClient.

    Authorization is performed by the shared gateway before execute. This class
    validates binding, freezes supported write preconditions, and executes once.
    """

    def __init__(self, kubeconfig: dict | None = None, context: str | None = None):
        self.parsed = parse_kubeconfig(kubeconfig, context) if kubeconfig is not None else None
        if self.parsed and not self.parsed["context"]:
            raise ValueError("Select a kubeconfig context before creating an executor")
        self.context = self.parsed["context"] if self.parsed else context
        self._client = None
        self._configuration = None
        self._initialization_lock = asyncio.Lock()
        self._runs: dict[str, _Run] = {}
        self._closed = False
        self._cert_dir = tempfile.TemporaryDirectory(prefix="kubedoor-certs-")
        self._secret_values = []
        if self.parsed:
            user = self.parsed["config"]["users"][0]["user"]
            self._secret_values = [v for v in user.values() if isinstance(v, str) and v]

    def _export(self, value: Any) -> Any:
        value = redact_export(value)
        if isinstance(value, str):
            for secret in self._secret_values:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, dict):
            return {k: self._export(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._export(v) for v in value]
        return value

    def _result(self, success: bool, data: Any = None, *, error: dict | None = None, **extra) -> dict:
        result = {"success": success, "data": self._export(data), "source": "kubernetes",
                  "observed_at": _timestamp(), "truncated": False, **extra}
        if error:
            result["error"] = self._export(error)
        return result

    def _credential_token(self) -> str:
        # SDK releases use either BearerToken or authorization. The public getter
        # runs the in-cluster refresh hook before a projected token is exported
        # to kubectl/istioctl's short-lived kubeconfig.
        authorization = (self._configuration.get_api_key_with_prefix("BearerToken")
                         or self._configuration.get_api_key_with_prefix("authorization") or "")
        token = re.sub(r"(?i)^bearer\s+", "", authorization)
        for value in (authorization, token):
            if value and value not in self._secret_values:
                self._secret_values.append(value)
        return token

    async def _initialize(self):
        async with self._initialization_lock:
            if self._closed:
                raise ToolError("CLOSED", "Executor is closed")
            if self._client is not None:
                return
            from kubernetes import client, config
            from urllib3.util.retry import Retry

            configuration = client.Configuration()
            if self.parsed:
                config.load_kube_config_from_dict(self.parsed["config"], context=self.context,
                                                  client_configuration=configuration, persist_config=False,
                                                  temp_file_path=self._cert_dir.name)
            else:
                config.load_incluster_config(client_configuration=configuration)
            # Disable transport retries and redirects, particularly for writes.
            configuration.retries = Retry(total=0, redirect=0, raise_on_redirect=False)
            self._configuration = configuration
            self._client = client.ApiClient(configuration=configuration)
            _relax_x509_strict(self._client)
            self._credential_token()

    async def _api(self, arguments: dict, run: _Run, timeout: float) -> Any:
        await self._initialize()
        path = _api_path(arguments.get("path"))
        method = str(arguments.get("method", "GET")).upper()
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}:
            raise ToolError("INVALID_ARGUMENT", "Unsupported HTTP method")
        query = arguments.get("query", {})
        if not isinstance(query, dict) or any(not isinstance(k, str) for k in query):
            raise ToolError("INVALID_ARGUMENT", "query must be an object")
        content_type = arguments.get("content_type") or ("application/json-patch+json" if isinstance(arguments.get("body"), list)
                                                       else "application/merge-patch+json" if method == "PATCH" else "application/json")
        if content_type not in {"application/json", "application/json-patch+json", "application/merge-patch+json",
                                "application/strategic-merge-patch+json", "application/apply-patch+yaml"}:
            raise ToolError("INVALID_ARGUMENT", "Unsupported Kubernetes content type")

        def request():
            self._credential_token()
            # kubernetes>=37: param_serialize builds the URL, headers and auth; call_api returns the
            # unread urllib3 response for every HTTP status, so API errors are mapped below.
            serialized = self._client.param_serialize(
                method=method, resource_path=path, query_params=list(query.items()),
                header_params={"Accept": "application/json", "Content-Type": content_type},
                body=arguments.get("body"), auth_settings=["BearerToken"])
            response = self._client.call_api(*serialized, _request_timeout=(min(10, timeout), timeout)).response
            run.response = response
            try:
                if run.cancelled:
                    raise ToolError("CANCELLED", "Operation cancelled")
                # Preserve complete resource lists (the UI may list 10,000 objects).
                payload = response.read(64 * 1024 * 1024 + 1)
                if len(payload) > 64 * 1024 * 1024:
                    raise ToolError("OUTPUT_TOO_LARGE", "API response exceeds 64 MiB; use Kubernetes pagination")
                text = payload.decode("utf-8", errors="replace")
                try:
                    value = json.loads(text) if text else None
                except json.JSONDecodeError:
                    value = text
                if response.status >= 300:
                    message = value.get("message", "Kubernetes request failed") if isinstance(value, dict) else "Kubernetes request failed"
                    code = {401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND", 409: "CONFLICT", 429: "RATE_LIMITED"}.get(response.status, "API_ERROR")
                    raise ToolError(code, message, response.status)
                return value
            finally:
                response.close()
                response.release_conn()
                run.response = None

        return await asyncio.to_thread(request)

    async def _check_preconditions(self, arguments: dict, run: _Run, timeout: float):
        for expected in arguments.get("_preconditions", []):
            if expected.get("must_not_exist"):
                try:
                    await self._api({"path": expected["path"]}, run, timeout)
                except ToolError as exc:
                    if exc.code == "NOT_FOUND":
                        continue
                    raise
                raise ToolError("CONFLICT", "Resource was created after approval was prepared")
            current = await self._api({"path": expected["path"]}, run, timeout)
            metadata = current.get("metadata", {}) if isinstance(current, dict) else {}
            if metadata.get("resourceVersion") != expected.get("resourceVersion") or metadata.get("uid") != expected.get("uid"):
                raise ToolError("CONFLICT", "Resource changed after approval was prepared; prepare a new operation")

    async def execute(self, operation: str, arguments: dict, call_id: str = "", timeout: float = 120,
                      session_id: str = "") -> dict:
        if not isinstance(arguments, dict):
            return self._result(False, error={"code": "INVALID_ARGUMENT", "message": "arguments must be an object"})
        if self._closed:
            return self._result(False, error={"code": "CLOSED", "message": "Executor is closed"})
        if call_id and call_id in self._runs:
            return self._result(False, error={"code": "CALL_IN_PROGRESS", "message": "call_id is already running"})
        run = _Run()
        if call_id:
            self._runs[call_id] = run
        if operation == "script":
            # 脚本自己的 timeout 可以到 600 秒,外层等待按它放宽
            timeout = max(float(timeout), _script_timeout(arguments) + 10)

        async def perform():
            if operation in DATA_OPERATIONS:
                # 数据库 / Redis / ES 查询不碰 Kubernetes,不检查 K8s 前置条件
                return await self._data(operation, arguments, timeout)
            if operation == "script":
                # 脚本在本地执行,不碰 Kubernetes,也不检查 K8s 前置条件
                return await self._script(arguments, run, timeout, session_id)
            await self._check_preconditions(arguments, run, timeout)
            if run.cancelled:
                raise ToolError("CANCELLED", "Operation cancelled")
            if operation == "api":
                data = await self._api(arguments, run, timeout)
                # A full resource list can be tens of MiB: redact it off the event loop.
                return await asyncio.to_thread(self._result, True, data)
            if operation in {"kubectl", "istioctl", "diagnostic"}:
                return await self._cli(operation, arguments, run, timeout, session_id)
            if operation == "pod_exec":
                return await self._pod_exec(arguments, run, timeout)
            raise ToolError("UNSUPPORTED_OPERATION", "Unsupported operation")

        run.task = asyncio.create_task(perform())
        try:
            result = await asyncio.wait_for(run.task, timeout=max(0.01, float(timeout)))
            if run.cancelled:
                return self._result(False, error={"code": "CANCELLED", "message": "Operation cancelled; a submitted write may already have completed"})
            return result
        except asyncio.TimeoutError:
            run.cancelled = True
            await self._stop_run(run)
            return self._result(False, error={"code": "TIMEOUT", "message": "Operation timed out; a submitted write may already have completed"})
        except asyncio.CancelledError:
            run.cancelled = True
            await self._stop_run(run)
            return self._result(False, error={"code": "CANCELLED", "message": "Operation cancelled; a submitted write may already have completed"})
        except ToolError as exc:
            error = {"code": exc.code, "message": str(exc)}
            if exc.status is not None:
                error["status"] = exc.status
            return self._result(False, error=error)
        except Exception as exc:
            # SDK exception bodies can contain submitted credentials. Export only
            # the validated status/message, never an arbitrary exception dump.
            status = getattr(exc, "status", None)
            code = {401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND", 409: "CONFLICT"}.get(status, "EXECUTION_ERROR")
            error = {"code": code, "message": "Kubernetes operation failed; check connectivity, credentials and arguments"}
            if isinstance(status, int):
                error["status"] = status
            return self._result(False, error=error)
        finally:
            if call_id and self._runs.get(call_id) is run:
                self._runs.pop(call_id, None)

    async def _data(self, operation: str, arguments: dict, timeout: float) -> dict:
        """只读查询数据库 / Redis / ES(data.run_data_query 自己有整体超时,比这里早 1 秒到,错误信息更准确)。"""
        result = await run_data_query(operation, arguments, timeout=max(0.5, float(timeout) - 1))
        return self._result(result.get("success") is True, result.get("data"), error=result.get("error"),
                            source=operation, truncated=bool(result.get("truncated")))

    async def _cli(self, operation: str, arguments: dict, run: _Run, timeout: float, session_id: str = "") -> dict:
        program, argv, files = _validate_cli(operation, arguments)
        executable = shutil.which(program)
        if executable is None:
            raise ToolError("PROGRAM_UNAVAILABLE", f"{program} is not installed")
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "LANG", "LC_ALL") if key in os.environ}
        env.update({"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
        with tempfile.TemporaryDirectory(prefix="kubedoor-tool-") as directory:
            if operation == "diagnostic" and program == "tccli":
                # 只给 tccli 注入腾讯云密钥；HOME 指向临时目录，避免读到镜像里 ~/.tccli 的配置或凭证
                env.update(TENCENTCLOUD_ENV)
                env["HOME"] = directory
            for name, content in files.items():
                Path(directory, name).write_text(content, encoding="utf-8")
            if operation == "diagnostic":
                if program == "jq":
                    argv = ["-L", directory, *argv]
                elif program == "yq":
                    argv = ["--security-disable-file-ops", "--security-disable-env-ops", *argv]
                elif program == "curl":
                    argv = ["--disable", "--proto", "=http,https", "--proto-redir", "=http,https", *argv]
            if operation in {"kubectl", "istioctl"}:
                await self._initialize()
                config_path = Path(directory, ".kubedoor-kubeconfig.yaml")
                if self.parsed:
                    config_data = self.parsed["config"]
                    selected_context = self.context
                else:
                    configuration = self._configuration
                    user = {"token": self._credential_token()}
                    cluster = {"server": configuration.host, "insecure-skip-tls-verify": not configuration.verify_ssl}
                    if configuration.ssl_ca_cert:
                        import base64
                        cluster["certificate-authority-data"] = base64.b64encode(Path(configuration.ssl_ca_cert).read_bytes()).decode()
                    selected_context = "kubedoor-incluster"
                    config_data = {"apiVersion": "v1", "kind": "Config", "current-context": selected_context,
                                   "contexts": [{"name": selected_context, "context": {"cluster": "selected", "user": "selected"}}],
                                   "clusters": [{"name": "selected", "cluster": cluster}], "users": [{"name": "selected", "user": user}]}
                config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
                if os.name != "nt":
                    config_path.chmod(0o600)
                argv = ["--kubeconfig", str(config_path), "--context", selected_context, *argv]
                env["KUBECONFIG"] = str(config_path)
            options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
            run.process = await asyncio.create_subprocess_exec(executable, *argv, cwd=directory, env=env,
                                                              stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                              stderr=asyncio.subprocess.PIPE, **options)
            limit = min(max(int(arguments.get("output_limit", 512 * 1024)), 1024), 4 * 1024 * 1024)

            async def consume(reader):
                saved, size, truncated = [], 0, False
                while chunk := await reader.read(65536):
                    if size < limit:
                        saved.append(chunk[:limit - size])
                    size += len(chunk)
                    truncated |= size > limit
                return b"".join(saved), truncated

            async def feed():
                if arguments.get("stdin") is not None:
                    run.process.stdin.write(arguments["stdin"].encode())
                    await run.process.stdin.drain()
                run.process.stdin.close()

            try:
                stdout, stderr, _ = await asyncio.gather(consume(run.process.stdout), consume(run.process.stderr), feed())
                exit_code = await run.process.wait()
            except BaseException:
                await self._terminate_process(run.process)
                raise
            finally:
                run.process = None

            raw_stdout, out_truncated = stdout
            raw_stderr, err_truncated = stderr
            # 新增的可选参数:旧调用不传时整段跳过,行为不变。save_as 把原始 stdout 落盘(裁剪前),filter 用 jq 裁剪
            saved = saved_bytes = None
            workspace_dir = Path(directory)
            if operation == "diagnostic" and arguments.get("save_as"):
                if not session_id:
                    # agent 端没有会话工作区：写进临时目录会在调用结束后被删掉，等于"看起来存了其实没了"
                    raise ToolError("INVALID_ARGUMENT", "save_as 只能在 source=direct（kubedoor-ai 本地执行）时使用；agent 端没有会话工作区")
                saved = _basename(arguments["save_as"])
                workspace_dir = await asyncio.to_thread(_session_workspace, session_id)
                saved_bytes = await asyncio.to_thread(_write_workspace_file, workspace_dir, saved, raw_stdout)
            filtered, filter_error, filter_truncated = raw_stdout, None, False
            if operation == "diagnostic" and arguments.get("filter"):
                _validate_output_options(arguments)
                filtered, filter_error, filter_truncated = await self._jq_filter(arguments["filter"], raw_stdout, Path(directory), limit)
            stdout_text = filtered.decode("utf-8", errors="replace")
            stderr_text = raw_stderr.decode("utf-8", errors="replace")

            def export():
                data = {"stdout": self._cli_export(stdout_text), "stderr": self._cli_export(stderr_text)}
                if saved:
                    data.update(saved=saved, saved_bytes=saved_bytes, workspace=_workspace_listing(workspace_dir))
                if filter_error:
                    data["filter_error"] = self._export(filter_error[:500])
                # 诊断程序的退出码是结果的一部分:nc -z 连不上是 1、rg 没匹配是 1、jq 解析失败是 2。
                # 程序跑完就算这次探测完成,不按工具失败处理;真正的错误(找不到程序、参数不合法、超时)在别处抛出。
                completed = exit_code == 0 or operation == "diagnostic"
                extra = {}
                if operation == "diagnostic" and exit_code:
                    extra["note"] = f"{program} 退出码 {exit_code}:这是程序的结果,不是工具执行失败;结合 stdout / stderr 解读"
                return self._result(completed, data, source=program, exit_code=exit_code,
                                    truncated=out_truncated or err_truncated or filter_truncated,
                                    error={"code": "COMMAND_FAILED", "message": _failure_message(operation, program, exit_code, stderr_text)}
                                    if exit_code and not completed else None, **extra)

            # Parsing and redacting megabytes of output must not block the event loop.
            return await asyncio.to_thread(export)

    async def _script(self, arguments: dict, run: _Run, timeout: float, session_id: str) -> dict:
        """本地执行 Python / Bash：会话工作区、输出裁剪、原始 stdout 落盘；不碰 Kubernetes。"""
        spec = validate_script(arguments)
        if not session_id:
            raise ToolError("INVALID_ARGUMENT", "script requires a session")
        language, limit = spec["language"], int(spec["output_limit"])
        directory = await asyncio.to_thread(_session_workspace, session_id)
        if language == "python":
            executable = sys.executable or shutil.which("python3") or shutil.which("python")
            suffix = ".py"
        else:
            executable = shutil.which("bash")
            suffix = ".sh"
        if not executable:
            raise ToolError("PROGRAM_UNAVAILABLE", f"{language} is not installed")
        for name, content in spec["files"].items():
            await asyncio.to_thread(_write_workspace_file, directory, name, content)
        script_path = directory / f".kubedoor-script-{uuid.uuid4().hex}{suffix}"
        await asyncio.to_thread(_write_workspace_file, directory, script_path.name, spec["code"], reserved=True)
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "LANG", "LC_ALL") if key in os.environ}
        env.update({"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": str(directory), "PATH": env.get("PATH", os.defpath)})
        if os.environ.get("AI_SCRIPT_TCCLI", "1").strip() != "0":
            # 脚本继承 tccli 的凭证(等价于 shell,靠 ai.script 仅管理员 + 强制审批兜住);AI_SCRIPT_TCCLI=0 一键降级
            env.update(TENCENTCLOUD_ENV)
        argv = [executable, str(script_path)]
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        started = time.monotonic()
        run.process = await asyncio.create_subprocess_exec(*argv, cwd=directory, env=env,
                                                           stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                           stderr=asyncio.subprocess.PIPE, **options)

        async def consume(reader):
            saved, size, truncated = [], 0, False
            while chunk := await reader.read(65536):
                if size < limit:
                    saved.append(chunk[:limit - size])
                size += len(chunk)
                truncated |= size > limit
            return b"".join(saved), truncated

        async def feed():
            if spec["stdin"] is not None:
                run.process.stdin.write(spec["stdin"].encode())
                await run.process.stdin.drain()
            run.process.stdin.close()

        try:
            stdout, stderr, _ = await asyncio.wait_for(
                asyncio.gather(consume(run.process.stdout), consume(run.process.stderr), feed()), timeout=spec["timeout"])
            exit_code = await run.process.wait()
        except asyncio.TimeoutError:
            await self._terminate_process(run.process)
            raise ToolError("TIMEOUT", f"脚本执行超过 {spec['timeout']:g} 秒被终止") from None
        except BaseException:
            await self._terminate_process(run.process)
            raise
        finally:
            run.process = None
            await asyncio.to_thread(_discard_file, script_path)

        duration_ms = int((time.monotonic() - started) * 1000)
        raw_stdout, out_truncated = stdout
        raw_stderr, err_truncated = stderr
        saved = saved_bytes = None
        if spec["save_as"]:
            saved = spec["save_as"]
            saved_bytes = await asyncio.to_thread(_write_workspace_file, directory, saved, raw_stdout)
        filtered, filter_error, filter_truncated = raw_stdout, None, False
        if spec["filter"]:
            filtered, filter_error, filter_truncated = await self._jq_filter(spec["filter"], raw_stdout, directory, limit)
        truncated = out_truncated or err_truncated or filter_truncated
        stdout_text = filtered.decode("utf-8", errors="replace")
        stderr_text = raw_stderr.decode("utf-8", errors="replace")

        def export():
            data = {"stdout": self._cli_export(stdout_text), "stderr": self._cli_export(stderr_text),
                    "exit_code": exit_code, "duration_ms": duration_ms, "truncated": truncated,
                    "saved": saved, "saved_bytes": saved_bytes,
                    "workspace": _workspace_listing(directory),
                    "preview": self._cli_export(raw_stdout[:512].decode("utf-8", errors="replace"))}
            if filter_error:
                data["filter_error"] = self._export(filter_error[:500])
            extra = {}
            if exit_code:
                extra["note"] = f"脚本退出码 {exit_code}:这是脚本的结果,不是工具执行失败;结合 stdout / stderr 解读"
            return self._result(True, data, source=language, exit_code=exit_code, truncated=truncated, **extra)

        return await asyncio.to_thread(export)

    async def _jq_filter(self, expression: str, raw: bytes, directory: Path, limit: int) -> tuple[bytes, str | None, bool]:
        """对内存中的 stdout 跑 jq;jq 不可用或表达式失败时返回原文 + filter_error,不中断调用"""
        if not isinstance(expression, str) or expression.startswith("-"):
            return raw, "filter must be a jq expression, not a jq option", False
        executable = shutil.which("jq")
        if executable is None:
            return raw, "jq is not installed", False
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "WINDIR", "PATHEXT", "LANG", "LC_ALL") if key in os.environ}
        env.update({"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": str(directory)})
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        process = await asyncio.create_subprocess_exec(executable, expression, cwd=directory, env=env,
                                                       stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.PIPE, **options)

        async def consume(reader):
            saved, size, truncated = [], 0, False
            while chunk := await reader.read(65536):
                if size < limit:
                    saved.append(chunk[:limit - size])
                size += len(chunk)
                truncated |= size > limit
            return b"".join(saved), truncated

        async def feed():
            process.stdin.write(raw)
            await process.stdin.drain()
            process.stdin.close()

        try:
            out, err, _ = await asyncio.gather(consume(process.stdout), consume(process.stderr), feed())
            code = await process.wait()
        except BaseException:
            await self._terminate_process(process)
            raise
        if code != 0:
            message = err[0].decode("utf-8", errors="replace").strip()[:500]
            return raw, message or f"jq exited with status {code}", False
        return out[0], None, out[1]

    def _cli_export(self, text: str) -> str:
        """Recognize structured CLI resources before exporting their text."""
        try:
            value = json.loads(text)
            if isinstance(value, (dict, list)):
                return json.dumps(self._export(value), ensure_ascii=False)
        except (ValueError, RecursionError):
            pass
        if re.search(r"(?m)^kind:\s*Secret(?:List)?\s*$", text):
            try:
                documents = list(yaml.safe_load_all(text))
                return yaml.safe_dump_all(self._export(documents), sort_keys=False, allow_unicode=True)
            except (yaml.YAMLError, RecursionError):
                # An incomplete/truncated secret document cannot be exported.
                return "[REDACTED: incomplete Secret output]"
        return self._export(text)

    async def _pod_exec(self, arguments: dict, run: _Run, timeout: float) -> dict:
        await self._initialize()
        self._credential_token()
        argv = _argv(arguments)
        if not argv:
            raise ToolError("INVALID_ARGUMENT", "Pod command argv is required")
        for field in ("namespace", "pod"):
            if not isinstance(arguments.get(field), str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", arguments[field]):
                raise ToolError("INVALID_ARGUMENT", "A valid namespace and pod are required")
        container = arguments.get("container")
        if container is not None and (not isinstance(container, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", container)):
            raise ToolError("INVALID_ARGUMENT", "Invalid container")
        limit = min(max(int(arguments.get("output_limit", 512 * 1024)), 1024), 4 * 1024 * 1024)

        def run_stream():
            from kubernetes import client
            from kubernetes.stream import stream

            # stream temporarily replaces ApiClient.request: use a separate client
            # so concurrent REST calls retain their own HTTP implementation.
            websocket_client = client.ApiClient(configuration=copy.deepcopy(self._configuration))
            response = None
            try:
                response = stream(client.CoreV1Api(websocket_client).connect_get_namespaced_pod_exec,
                                  arguments["pod"], arguments["namespace"], command=argv, container=container,
                                  stdin=False, stdout=True, stderr=True, tty=False, _preload_content=False,
                                  _request_timeout=timeout)
                run.stream = response
                started, outputs, sizes, truncated = time.monotonic(), [[], []], [0, 0], False
                while response.is_open():
                    if run.cancelled:
                        raise ToolError("CANCELLED", "Pod execution cancelled")
                    if time.monotonic() - started > timeout:
                        raise ToolError("TIMEOUT", "Pod execution timed out")
                    response.update(timeout=min(1, timeout))
                    for index, (peek, read) in enumerate(((response.peek_stdout, response.read_stdout), (response.peek_stderr, response.read_stderr))):
                        while peek():
                            value = read()
                            if sizes[index] < limit:
                                outputs[index].append(value[:limit - sizes[index]])
                            sizes[index] += len(value)
                            truncated |= sizes[index] > limit
                exit_code = response.returncode
                if exit_code is None:
                    raise ToolError("UNKNOWN_EXIT_STATUS", "Pod stream closed without an exit status")
                return self._result(exit_code == 0, {"stdout": "".join(outputs[0]), "stderr": "".join(outputs[1])},
                                    source="pod_exec", exit_code=exit_code, truncated=truncated,
                                    error={"code": "COMMAND_FAILED", "message": f"Pod command exited with status {exit_code}"} if exit_code else None)
            finally:
                if response is not None:
                    response.close()
                run.stream = None
                websocket_client.close()

        return await asyncio.to_thread(run_stream)

    async def test_connection(self) -> dict:
        version = await self.execute("api", {"method": "GET", "path": "/version"}, timeout=15)
        if not version["success"]:
            return version
        identity_response = await self.execute("api", {
            "method": "POST", "path": "/apis/authentication.k8s.io/v1/selfsubjectreviews",
            "body": {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"}}, timeout=15)
        user_info = (identity_response.get("data") or {}).get("status", {}).get("userInfo", {}) if identity_response["success"] else {}
        username = user_info.get("username")
        if username == "system:anonymous":
            return self._result(False, error={"code": "ANONYMOUS_IDENTITY", "message": "The API server authenticated this connection as system:anonymous"})
        core = await self.execute("api", {"path": "/api"}, timeout=15)
        groups = await self.execute("api", {"path": "/apis"}, timeout=15)
        namespace = self.parsed["config"]["contexts"][0]["context"].get("namespace", "default") if self.parsed else "default"
        capabilities = [("list_namespaces", "", "namespaces", "list", None, None),
                        ("list_pods", "", "pods", "list", namespace, None),
                        ("read_pod_logs", "", "pods", "get", namespace, "log"),
                        ("patch_deployments", "apps", "deployments", "patch", namespace, None),
                        ("exec_pods", "", "pods", "create", namespace, "exec")]
        permissions = []
        for name, group, resource, verb, ns, subresource in capabilities:
            attributes = {"group": group, "resource": resource, "verb": verb}
            if ns:
                attributes["namespace"] = ns
            if subresource:
                attributes["subresource"] = subresource
            permission = await self.execute("api", {
                "method": "POST", "path": "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
                "body": {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview", "spec": {"resourceAttributes": attributes}}}, timeout=15)
            status = (permission.get("data") or {}).get("status", {}) if permission["success"] else {}
            permissions.append({"name": name, "attributes": attributes, "allowed": status.get("allowed"),
                                "reason": status.get("reason", ""), **({"error": permission["error"]} if not permission["success"] else {})})
        protected_probe = None
        if not username:
            # Discovery/version may be publicly accessible. Confirm a protected
            # request while explicitly retaining an unverified identity status.
            protected_probe = await self.execute("api", {"path": "/api/v1/namespaces", "query": {"limit": 1}}, timeout=15)
            if not protected_probe["success"]:
                protected_probe = await self.execute("api", {"path": f"/api/v1/namespaces/{namespace}/pods", "query": {"limit": 1}}, timeout=15)
            if not protected_probe["success"]:
                return self._result(False, {"version": version["data"], "identity_status": "identity_unverified", "permissions": permissions},
                                    error={"code": "IDENTITY_UNVERIFIED", "message": "Identity review and protected resource access could not be verified"})
        data = {"version": version["data"], "identity_status": "verified" if username else "identity_unverified",
                "identity": user_info, "discovery": {"core": core, "groups": groups}, "permissions": permissions}
        if not username:
            data["identity_review_error"] = identity_response.get("error")
            data["protected_access_verified"] = True
        return self._result(True, data)

    async def _terminate_process(self, process):
        if process is None or process.returncode is not None:
            return
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(process.pid), "/T", "/F",
                                                          stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await killer.wait()
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(process.wait(), 2)
        except asyncio.TimeoutError:
            if os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            await process.wait()

    async def _stop_run(self, run: _Run):
        run.cancelled = True
        for target in (run.stream, run.response):
            if target is not None:
                try:
                    target.close()
                except Exception:
                    pass
        await self._terminate_process(run.process)

    async def cancel(self, call_id: str):
        run = self._runs.get(call_id)
        if run is not None:
            await self._stop_run(run)
            if run.task is not None and not run.task.done():
                run.task.cancel()

    async def close(self):
        self._closed = True
        for call_id in list(self._runs):
            await self.cancel(call_id)
        if self._client is not None:
            await asyncio.to_thread(self._client.close)
        self._cert_dir.cleanup()

    async def prepare(self, operation: str, arguments: dict, timeout: float = 120, commands: dict = None) -> dict:
        if not isinstance(arguments, dict):
            return {"success": False, "arguments": {}, "preview": {}, "read_only": False,
                    "reason": "Invalid arguments", "error": {"code": "INVALID_ARGUMENT", "message": "arguments must be an object"}}
        frozen = copy.deepcopy(arguments)
        policy = classify_operation(operation, frozen, commands)
        preview = {"operation": operation, "arguments": self._export(frozen), "dry_run_supported": False}
        result = {"success": True, "arguments": frozen, "preview": preview, **policy}
        run = _Run()

        async def perform():
            if operation == "api":
                _api_path(frozen.get("path"))
                if not policy["read_only"]:
                    await self._prepare_api(frozen, preview, run)
            elif operation in {"kubectl", "istioctl", "diagnostic"}:
                program, argv, _ = _validate_cli(operation, frozen)
                preview["command"] = [program, *argv]
                if operation == "kubectl" and cli_verb(argv)[0] == "apply":
                    await self._prepare_apply(frozen, preview, run)
            elif operation == "pod_exec":
                _argv(frozen)
                preview["command"] = frozen.get("argv", [])
            elif operation in DATA_OPERATIONS:
                problem = check_data_query(operation, frozen)
                if problem:
                    raise ToolError("INVALID_ARGUMENT", problem)
            else:
                raise ToolError("UNSUPPORTED_OPERATION", "Unsupported operation")
            if frozen.get("_preconditions"):
                result["preconditions"] = copy.deepcopy(frozen["_preconditions"])
            preview["arguments"] = self._export(frozen)

        try:
            await asyncio.wait_for(perform(), timeout=max(0.01, float(timeout)))
        except asyncio.TimeoutError:
            await self._stop_run(run)
            result.update(success=False, error={"code": "TIMEOUT", "message": "Operation preparation timed out"})
        except asyncio.CancelledError:
            await self._stop_run(run)
            raise
        except ToolError as exc:
            error = {"code": exc.code, "message": self._export(str(exc))}
            if exc.status is not None:
                error["status"] = exc.status
            result.update(success=False, error=error)
        except Exception:
            result.update(success=False, error={"code": "PREPARATION_FAILED", "message": "Cannot validate the selected operation"})
        return result

    async def _prepare_api(self, frozen: dict, preview: dict, run: _Run):
        method = str(frozen.get("method", "GET")).upper()
        if method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return
        path, before = _api_path(frozen["path"]), None
        preconditions = []
        if method != "POST":
            before = await self._api({"path": path}, run, 30)
            metadata = before.get("metadata", {}) if isinstance(before, dict) else {}
            if metadata.get("resourceVersion"):
                preconditions.append({"path": path, "resourceVersion": metadata["resourceVersion"], "uid": metadata.get("uid")})
                body = frozen.get("body")
                if method == "DELETE":
                    body = copy.deepcopy(body) if isinstance(body, dict) else {"apiVersion": "v1", "kind": "DeleteOptions"}
                    body["preconditions"] = {"resourceVersion": metadata["resourceVersion"], "uid": metadata.get("uid")}
                elif isinstance(body, dict):
                    body.setdefault("metadata", {})["resourceVersion"] = metadata["resourceVersion"]
                elif isinstance(body, list):
                    body.insert(0, {"op": "test", "path": "/metadata/resourceVersion", "value": metadata["resourceVersion"]})
                frozen["body"] = body
        dry = copy.deepcopy(frozen)
        dry["query"] = {**dry.get("query", {}), "dryRun": "All"}
        try:
            after = await self._api(dry, run, 30)
        except ToolError as exc:
            if exc.status in {400, 405, 422} and re.search(r"dry.?run.*(?:not supported|unsupported|not allowed)", str(exc), re.I):
                preview["dry_run_unavailable_reason"] = "Server does not support dry-run for this operation"
                return
            raise
        if method == "POST" and isinstance(frozen.get("body"), dict) and frozen["body"].get("metadata", {}).get("name"):
            preconditions.append({"path": f"{path}/{frozen['body']['metadata']['name']}", "must_not_exist": True})
        frozen["_preconditions"] = preconditions
        preview.update(dry_run_supported=True, diff=self._diff(before, after), result=self._export(after))

    def _diff(self, before: Any, after: Any) -> str:
        a = json.dumps(self._export(before), indent=2, ensure_ascii=False, sort_keys=True).splitlines()
        b = json.dumps(self._export(after), indent=2, ensure_ascii=False, sort_keys=True).splitlines()
        return "\n".join(difflib.unified_diff(a, b, fromfile="current", tofile="proposed", lineterm=""))[:131072]

    async def _prepare_apply(self, frozen: dict, preview: dict, run: _Run):
        argv, files = _argv(frozen), _workspace_files(frozen)
        sources = []
        for index, token in enumerate(argv):
            if token in {"-f", "--filename"} and index + 1 < len(argv):
                sources.append(argv[index + 1])
            elif token.startswith("--filename="):
                sources.append(token.split("=", 1)[1])
            elif token.startswith("-f") and not token.startswith("--") and len(token) > 2:
                sources.append(token[2:])
        if not sources:
            preview["dry_run_unavailable_reason"] = "Manifest-based preparation requires -f with supplied files or stdin"
            return
        namespace = self.parsed["config"]["contexts"][0]["context"].get("namespace", "default") if self.parsed else "default"
        for index, token in enumerate(argv):
            if token in {"-n", "--namespace"} and index + 1 < len(argv):
                namespace = argv[index + 1]
            elif token.startswith("--namespace="):
                namespace = token.split("=", 1)[1]
        preconditions, changes, discoveries = [], [], {}

        def objects(document, depth=0):
            if document is None:
                return
            if not isinstance(document, dict) or not isinstance(document.get("apiVersion"), str) or not isinstance(document.get("kind"), str):
                raise ToolError("INVALID_ARGUMENT", "Each manifest must have apiVersion and kind")
            if document["kind"] == "List":
                if depth >= 16 or not isinstance(document.get("items"), list):
                    raise ToolError("INVALID_ARGUMENT", "Manifest List must contain an items array with at most 16 nested lists")
                for item in document["items"]:
                    yield from objects(item, depth + 1)
            else:
                yield document

        for source in sources:
            content = frozen.get("stdin", "") if source == "-" else files[source]
            try:
                documents = list(yaml.safe_load_all(content))
            except yaml.YAMLError as exc:
                raise ToolError("INVALID_ARGUMENT", "Manifest is not valid YAML/JSON") from exc
            for document in (item for root in documents for item in objects(root)):
                if len(changes) >= 1000:
                    raise ToolError("INVALID_ARGUMENT", "Manifest preparation supports at most 1000 resources")
                metadata = document.setdefault("metadata", {})
                if not isinstance(metadata, dict) or not isinstance(metadata.get("name"), str) or not metadata["name"]:
                    raise ToolError("INVALID_ARGUMENT", "Manifest apply requires an explicit resource name")
                version = document["apiVersion"]
                discovery_path = f"/apis/{version}" if "/" in version else f"/api/{version}"
                _api_path(discovery_path)
                if discovery_path not in discoveries:
                    discoveries[discovery_path] = await self._api({"path": discovery_path}, run, 30)
                discovery = discoveries[discovery_path]
                resource = next((r for r in discovery.get("resources", []) if r.get("kind") == document["kind"] and "/" not in r["name"]), None)
                if not resource:
                    raise ToolError("RESOURCE_UNAVAILABLE", "Manifest resource kind is not served by this cluster")
                prefix = f"{discovery_path}/namespaces/{metadata.get('namespace', namespace)}" if resource.get("namespaced") else discovery_path
                path = _api_path(f"{prefix}/{resource['name']}/{metadata['name']}")
                try:
                    before = await self._api({"path": path}, run, 30)
                    current_meta = before["metadata"]
                    metadata["resourceVersion"] = current_meta["resourceVersion"]
                    preconditions.append({"path": path, "resourceVersion": current_meta["resourceVersion"], "uid": current_meta.get("uid")})
                except ToolError as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                    before = None
                    preconditions.append({"path": path, "must_not_exist": True})
                changes.append({"resource": path, "diff": self._diff(before, document)})
            updated = yaml.safe_dump_all(documents, sort_keys=False)
            if source == "-":
                frozen["stdin"] = updated
            else:
                frozen.setdefault("files", {})[source] = updated
        frozen["_preconditions"] = preconditions
        # Remove caller output/dry-run settings before generating the exact preview.
        dry_argv, index = [], 0
        while index < len(argv):
            token = argv[index]
            if token in {"-o", "--output", "--dry-run"}:
                index += 2
                continue
            if token.startswith(("--output=", "--dry-run=")):
                index += 1
                continue
            dry_argv.append(token)
            index += 1
        dry = {**frozen, "argv": [*dry_argv, "--dry-run=server", "-o", "json"]}
        validated = await self._cli("kubectl", dry, run, 30)
        if not validated["success"]:
            raise ToolError("DRY_RUN_FAILED", "Server-side manifest dry-run failed; review tool arguments and cluster access")
        preview.update(dry_run_supported=True, changes=changes, validation=validated["data"])
