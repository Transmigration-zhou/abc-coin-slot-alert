"""农行纪念币预约余量监控的命令行入口。用法见 README.md。"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

import requests

from coin_alert import notifier
from coin_alert.alerter import Alert
from coin_alert.config import Config, ConfigError, load_config
from coin_alert.lock import LockHeld, ProcessLock
from coin_alert.log import setup_logging
from coin_alert.monitor import Monitor
from coin_alert.parser import HttpError, Ok, Rejected, Unrecognized, parse_children, parse_orgs, parse_quota
from coin_alert.session import AbcSession

logger = logging.getLogger("coin_alert.main")

EXIT_OK, EXIT_FAIL = 0, 1
ROOT_ORG = "999999"          # 总行：它的下级是各省分行
LIST_GAP = 0.2               # list 递归展开时相邻请求的间隔（秒）


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="农行纪念币预约余量监控")
    p.add_argument("-c", "--config", type=Path, default=Path(__file__).resolve().parent / "config.json",
                   help="配置文件路径（默认：main.py 同目录的 config.json）")
    p.add_argument("-v", "--verbose", action="store_true", help="输出 DEBUG 日志")
    sub = p.add_subparsers(dest="command")
    once = sub.add_parser("once", help="单次查询")
    once.add_argument("org", nargs="?", help="配置里的支行显示名，或任意区县支行代码；省略则查配置中的全部支行")
    lst = sub.add_parser("list", help="列出某个机构的下级机构及代码，用来找要监控的区县支行")
    lst.add_argument("org", nargs="?", default=ROOT_ORG, help=f"机构代码（默认 {ROOT_ORG}，即列出各省分行）")
    lst.add_argument("-d", "--depth", type=int, default=1, help="向下展开几级（默认 1）")
    return p


def prepare(config_path: Path, verbose: bool):
    """加载配置、初始化日志。返回 (config, redact)。"""
    config = load_config(config_path)
    try:
        redact = setup_logging(config.log_file, verbose)
    except OSError as e:
        raise ConfigError(f"无法写入日志文件 {config.log_file}：{e}") from None
    return config, redact


def require_orgs(config: Config) -> None:
    if not config.orgs:
        raise ConfigError("配置里没有 orgs（要监控的区县支行）。先用 `python main.py list` 逐级找到支行代码，再填进 config.json")


def resolve_org(config: Config, org: str) -> Tuple[str, str]:
    for name, code in config.orgs:
        if org in (name, code):
            return name, code
    if org.isdigit():
        return org, org
    raise ConfigError(f"「{org}」不是配置里的支行显示名，也不是机构代码")


def describe_failure(result) -> str:
    if isinstance(result, Rejected):
        return f"服务端返回：{result.message}"
    if isinstance(result, HttpError):
        return f"HTTP {result.status}"
    if isinstance(result, Unrecognized):
        return f"响应不是预期的格式（可能是拦截页或维护页）：{result.snippet[:200]}"
    return str(result)


def cmd_list(config: Config, redact, org: str, depth: int) -> int:
    session = AbcSession(config, on_token=redact.set_secrets)
    first = True

    def walk(code: str, level: int) -> int:
        nonlocal first
        if not first:
            time.sleep(LIST_GAP)
        first = False
        children = parse_children(*session.query(code))
        if not isinstance(children, tuple):
            print(f"{'  ' * level}（{code} 查询失败：{describe_failure(children)}）")
            return EXIT_FAIL
        if not children and level == 0:
            print(f"机构 {code} 没有下级机构（代码可能写错了，或「{config.label}」不在此地发行）")
            return EXIT_FAIL
        rc = EXIT_OK
        for child_code, name in children:
            print(f"{'  ' * level}{child_code}  {name}")
            if level + 1 < depth:
                rc = max(rc, walk(child_code, level + 1))
        return rc

    try:
        return walk(org, 0)
    except requests.RequestException as e:
        print(f"请求失败：{e}", file=sys.stderr)
        return EXIT_FAIL


def cmd_once(config: Config, redact, org: Optional[str]) -> int:
    if org:
        targets = [resolve_org(config, org)]
    else:
        require_orgs(config)
        targets = list(config.orgs)
    session = AbcSession(config, on_token=redact.set_secrets)
    code = EXIT_OK
    seen = set()            # 命中过的 banks 条目
    for name, org_code in targets:
        try:
            result = parse_orgs(*session.query(org_code))
        except requests.RequestException as e:
            print(f"「{name}」请求失败：{e}")
            code = EXIT_FAIL
            continue
        if not isinstance(result, Ok):
            print(f"「{name}」查询失败：{describe_failure(result)}")
            code = EXIT_FAIL
            continue
        if not result.banks and not result.parse_errors:
            print(f"「{name}」没有下级网点（代码可能写错了，或「{config.label}」不在此地发行）")
            code = EXIT_FAIL
            continue
        banks = result.banks
        scope = ""
        if config.banks:
            matched = [(b, config.match_bank(b.code, b.name)) for b in result.banks]
            seen.update(hit for _, hits in matched for hit in hits)
            banks = tuple(b for b, hits in matched if hits)
            scope = f"只看其中 {len(banks)} 个，"
        available = [b for b in banks if b.enabled and b.count > 0]
        print(f"「{name}」共 {len(result.banks)} 个网点，{scope}"
              + (f"{len(available)} 个显示有货：" if available else "均无货"))
        for b in available:
            try:
                quota = parse_quota(*session.org_products(b.code), config.product_id)
            except requests.RequestException:
                quota = None
            confirmed = "余量接口未确认" if quota is None else f"余量接口确认:{quota}"
            print(f"    {b.name}（{b.code}）  名称显示:{b.count}  {confirmed}")
        if result.parse_errors:
            print(f"    注意：{result.parse_errors} 个下级机构的名称里没有余量数字。如果这不是区县支行代码，"
                  f"请用 `python main.py list {org_code}` 继续下钻：{list(result.error_snippets[:3])}")
            code = EXIT_FAIL
    missing = [b for b in config.banks if b not in seen]
    if missing and not org and code == EXIT_OK:
        print(f"注意：banks 里的「{'」「'.join(missing)}」不在所配支行的网点里"
              "（名称要和 list 命令列出的一致，不含末尾的数字）")
        code = EXIT_FAIL
    return code


def install_signal_handlers(stop: threading.Event) -> None:
    """SIGINT / SIGTERM / SIGHUP 都改为"设置 stop、跑完清理再退出"。
    - 第二次 Ctrl+C 直接抛 KeyboardInterrupt，不用等当前请求结束；
    - 用 nohup 启动时 SIGHUP 已被忽略，保持忽略，关掉终端不会让监控退出。"""
    def handle(signum, _frame):
        if stop.is_set() and signum == signal.SIGINT:
            raise KeyboardInterrupt
        logger.info("收到退出信号（%s），正在退出…（再按一次 Ctrl+C 立即退出）", signal.Signals(signum).name)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if sig == signal.SIGHUP and signal.getsignal(sig) == signal.SIG_IGN:
            continue
        signal.signal(sig, handle)


def send(alert) -> bool:
    return notifier.notify(alert.title, alert.message, alert.sound)


def cmd_monitor(config: Config, redact) -> int:
    require_orgs(config)
    stop = threading.Event()
    install_signal_handlers(stop)
    if not notifier.available():
        logger.error("未找到 %s：有货和异常提醒都无法弹出系统通知，只会写日志！安装：brew install terminal-notifier",
                     notifier.TERMINAL_NOTIFIER)

    alarm = notifier.Alarm()
    with ProcessLock(config.lock_file):
        session = AbcSession(config, on_token=redact.set_secrets)
        monitor = Monitor(config, session, notify=send, alarm=alarm)
        try:
            monitor.run_forever(stop)
        except BaseException as e:
            if not isinstance(e, KeyboardInterrupt):
                logger.exception("监控意外退出")
                send(Alert(title="农行纪念币监控已停止", message=f"监控意外退出：{type(e).__name__}，请查看日志并重新启动",
                           sound="Basso"))
            raise
        finally:
            alarm.stop()
    logger.info("程序已退出")
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config, redact = prepare(args.config, args.verbose)
        if args.command == "list":
            return cmd_list(config, redact, args.org, args.depth)
        if args.command == "once":
            return cmd_once(config, redact, args.org)
        return cmd_monitor(config, redact)
    except (ConfigError, LockHeld) as e:
        print(str(e), file=sys.stderr)
        return EXIT_FAIL
    except KeyboardInterrupt:
        print("\n已强制退出", file=sys.stderr)
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
