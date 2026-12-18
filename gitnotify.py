#!/usr/bin/env python3

# File: gitnotify.py
# Author: Hadi Cahyadi <cumulus13@gmail.com>
# Date: 2026-04-28
# Description: Production-grade CLI tool for monitoring new GitHub notifications
#              and pushing desktop alerts via GNTP.
# License: MIT
#
# gitnotify.ini keys:
#   [auth]     token       = classic PAT with the "notifications" scope (comma-separated for multi-user)
#   [interval] seconds     = polling interval in seconds (default 60)
#   [growl]    host        = comma-separated GNTP hosts (default 127.0.0.1)
#   [growl]    sticky      = 1/0, sticky GNTP notifications
#   [subject]  exceptions  = comma-separated exclusion rules to IGNORE:
#                            - OWNER/REPO       (exact repo full name, e.g. torvalds/linux)
#                            - REPO             (exact repo name any owner, e.g. linux)
#                            - OWNER/*          (all repos under owner/org)
#                            - glob pattern     (e.g. *-mirror, cumulus13/test-*)
#                            - re:PATTERN       (regex against OWNER/REPO, e.g. re:^org-(dev|test)/)
#                            - reason:REASON    (e.g. reason:ci_activity, reason:subscribed)
#                            - type:TYPE        (e.g. type:PullRequest, type:Release, type:Issue)
#                            - title:SUBSTRING  (case-insensitive match on subject title, e.g. title:Bump )
#                            - !RULE            (negation/whitelist override, e.g. !org/important-repo)
#   [subject]  always      = 1/0, re-notify even if already seen this run
#   [try]      max         = max GNTP register attempts per host (default 2)
#   [status]   clear       = 1 to clear the "seen" cache + screen on next cycle

tprint = None

import argparse
import fnmatch
import hashlib
import logging
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import requests
from configset import configset
from github import Github
from github.GithubException import (
    BadCredentialsException,
    GithubException,
    RateLimitExceededException,
    TwoFactorException,
)
from rich.console import Console
from rich.logging import RichHandler

console = Console()

try:
    from github import Auth
    HAS_AUTH = True
except ImportError:  # older PyGithub without the Auth module
    HAS_AUTH = False


def is_debug() -> bool:
    return str(os.getenv("GITNOTIFY_DEBUG", "0")).lower() in ("1", "true", "yes", "ok", "on")


def dprint(text):
    import inspect
    # Convert non-string inputs to string for processing
    str_text = str(text) if not isinstance(text, str) else text

    if is_debug():
        # Get the caller's stack frame
        caller_frame = inspect.currentframe().f_back  # type: ignore
        filename = caller_frame.f_code.co_filename  # type: ignore
        line_no = caller_frame.f_lineno  # type: ignore

        lines = f"{filename}:{line_no}"

        console.print(
            f"[bold #FFAA00]🐞[/] [bold #550000 on #FFAA00]{str_text}[/] [white on"
            f" blue]\\[{lines}][/]"
        )

try:
    from gntplib import Publisher, SocketCallback  # type: ignore
except ImportError:  # pragma: no cover
    Publisher = None
    SocketCallback = object

class DummySubject:
    title = "Test notification github notification"
    url = "https://github.com/dummy/test/pull/1"
    type = "PullRequest"


class DummyRepository:
    full_name = "dummy/test-repo"


class DummyNotification:
    id = "test-00000"
    reason = "mention"
    subject = DummySubject()
    repository = DummyRepository()

    def mark_as_read(self):
        # The callbacks will trigger this when you click the notification
        pass

class Callback(SocketCallback):
    """Structured GNTP callback: distinct handlers per click/close/timeout event."""

    def __init__(self, notification):
        super().__init__(notification)
        self.notification = notification

    def on_click(self, response):
        try:
            self.notification.mark_as_read()
            console.print(f"[bold green]Notification marked as read: {self.notification.subject.title}[/]")
        except Exception as e:
            console.print(f"[red]Error marking notification as read: {e}[/]")

    def on_close(self, response):
        pass

    def on_timeout(self, response):
        pass


class SimpleCallback:
    """Fallback callback shape for gntplib versions that expect a plain callable."""

    def __init__(self, notification):
        self.notification = notification

    def __call__(self, response=None):
        try:
            self.notification.mark_as_read()
            console.print(f"[bold green]Notification marked as read: {self.notification.subject.title}[/]")
        except Exception as e:
            console.print(f"[red]Error marking notification as read: {e}[/]")


if str(os.getenv("PYDEBUGGER", "0")).lower() in ("1", "true", "ok", "yes", "on"):
    try:
        from pydebugger.debug import debug  # type: ignore
    except ImportError:  # pragma: no cover
        def debug(*args, **kwargs):
            pass
else:
    def debug(*args, **kwargs):
        pass

LOG_LEVEL = os.getenv("LOG_LEVEL", "CRITICAL")

try:
    from richcolorlog import print_exception, setup_logging
    log = setup_logging("gitnotify", level=LOG_LEVEL)
    tprint = print_exception
except:
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, show_path=False, markup=True, rich_tracebacks=True)],
    )
    log = logging.getLogger("gitnotify")

CONFIG_PATH = Path(__file__).parent / "gitnotify.ini"
ICON_PATH = Path(__file__).parent / "icon.png"

SHUTDOWN = False
FORCE_RELOAD = False


def _handle_signal(signum, frame):
    global SHUTDOWN
    SHUTDOWN = True
    console.print(
        f"\n[bold #FFAA00]{get_date()}[/] - [bold #FF5555]Received signal {signum}, shutting down gracefully ...[/]"
    )


def _handle_reload_signal(signum, frame):
    global FORCE_RELOAD
    FORCE_RELOAD = True
    console.print(
        f"[bold #00FFFF]{get_date()}[/] - [bold #FFAA00]Received signal {signum}, queuing config reload ...[/]"
    )


signal.signal(signal.SIGINT, _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)
if hasattr(signal, "SIGHUP"):
    signal.signal(signal.SIGHUP, _handle_reload_signal)


def get_date() -> str:
    return datetime.now().strftime("%Y/%m/%d %H:%M:%S.%f")


class Config:
    """Thin typed wrapper around configset for this tool's config needs."""

    def __init__(self, path: Path):
        self.path = path
        debug(configfile=str(path))
        log.debug(f"configfile: {str(path)}")
        self._c = configset(str(path))

    def get(self, section, option, default=None):
        val = self._c.get_config(section, option)
        if isinstance(val, str):
            val = val.strip().strip("'").strip('"').strip()
        return val if val not in (None, "") else default

    def get_int(self, section, option, default):
        val = self.get(section, option, default)
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    def get_bool(self, section, option, default=False):
        val = self.get(section, option, default)
        if isinstance(val, bool):
            return val
        if val is None:
            return default
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    def get_list(self, section, option):
        return self._c.get_config_as_list(section, option) or []

    def set(self, section, option, value):
        self._c.write_config(section, option, value)


debug(CONFIG_PATH=CONFIG_PATH)
log.debug(f"CONFIG_PATH: {CONFIG_PATH}")

CONFIG = Config(CONFIG_PATH)


@dataclass(frozen=True)
class FileFingerprint:
    mtime_ns: int
    size: int
    sha256: str


@dataclass
class ConfigSnapshot:
    tokens: list[str]
    hosts: list[str]
    max_try: int
    sticky: bool
    exceptions: list[str]
    always: bool
    interval: int
    env_name: str
    clear_seen: bool
    fingerprint: FileFingerprint | None


def _compute_fingerprint(path: Path) -> FileFingerprint | None:
    try:
        st = path.stat()
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        return FileFingerprint(mtime_ns=st.st_mtime_ns, size=st.st_size, sha256=digest)
    except OSError:
        return None


def _clean_token_string(val: str) -> str:
    """Completely strip wrapping quotes, parentheses, brackets, and tuple artifacts from token strings."""
    if not isinstance(val, str):
        val = str(val)
    val = val.strip()
    # Strip lingering tuple or list wrapping like ('...', ) or ["..."]
    while (val.startswith("(") and val.endswith(")")) or (val.startswith("[") and val.endswith("]")):
        val = val[1:-1].strip()
    return val.strip("'").strip('"').strip()


def _parse_tokens_from_config(cfg: Config) -> list[str]:
    raw_candidates = []
    for sec in ("auth", "token"):
        cfg_list = cfg.get_list(sec, "token")
        if cfg_list:
            raw_candidates.extend([str(item) for item in cfg_list])
        else:
            raw_val = cfg.get(sec, "token")
            if raw_val:
                raw_candidates.append(str(raw_val))

    if not raw_candidates and os.getenv("GITHUB_TOKEN"):
        raw_candidates.append(os.getenv("GITHUB_TOKEN"))

    tokens = []
    seen = set()
    for raw in raw_candidates:
        cleaned_raw = _clean_token_string(raw)
        for p in cleaned_raw.split(","):
            clean_p = _clean_token_string(p)
            if clean_p and clean_p not in seen:
                seen.add(clean_p)
                tokens.append(clean_p)
    return tokens


def _parse_exceptions_from_config(cfg: Config) -> list[str]:
    raw_items = []
    cfg_items = cfg.get_list("subject", "exceptions")
    if cfg_items:
        for item in cfg_items:
            raw_items.extend(str(item).split(","))
    else:
        raw_val = cfg.get("subject", "exceptions")
        if raw_val:
            raw_items.extend(str(raw_val).split(","))

    rules = []
    seen_rules = set()
    for r in raw_items:
        cleaned = _clean_token_string(r)
        if cleaned and cleaned not in seen_rules:
            seen_rules.add(cleaned)
            rules.append(cleaned)
    return rules


def build_snapshot(cfg: Config, fingerprint: FileFingerprint | None) -> ConfigSnapshot:
    hosts = cfg.get_list("growl", "host") or ["127.0.0.1"]
    hosts = [str(h).strip() for h in hosts if str(h).strip()] or ["127.0.0.1"]

    max_try = max(1, cfg.get_int("try", "max", 2))
    sticky = cfg.get_bool("growl", "sticky", False)
    exceptions = _parse_exceptions_from_config(cfg)
    always = cfg.get_bool("subject", "always", False)
    interval = max(1, cfg.get_int("interval", "seconds", 60))
    env_name = str(cfg.get("env", "name", "prod") or "prod").lower()
    clear_seen = cfg.get_int("status", "clear", 0) == 1
    tokens = _parse_tokens_from_config(cfg)

    return ConfigSnapshot(
        tokens=tokens,
        hosts=hosts,
        max_try=max_try,
        sticky=sticky,
        exceptions=exceptions,
        always=always,
        interval=interval,
        env_name=env_name,
        clear_seen=clear_seen,
        fingerprint=fingerprint,
    )


class ConfigReloader:
    """Thread/loop-safe hot reloader with debounce, fingerprint checks, and rollback."""

    def __init__(self, path: Path, enabled: bool = True, debounce_sec: float = 0.35):
        self.path = path
        self.enabled = enabled
        self.debounce_sec = debounce_sec
        self.last_fp: FileFingerprint | None = _compute_fingerprint(path)
        self.last_seen_change_at: float = 0.0
        self.last_error_fp: FileFingerprint | None = None

    def sync_fingerprint(self):
        self.last_fp = _compute_fingerprint(self.path)
        self.last_error_fp = None

    def load_initial(self) -> ConfigSnapshot:
        global CONFIG
        CONFIG = Config(self.path)
        self.sync_fingerprint()
        return build_snapshot(CONFIG, self.last_fp)

    def poll(self, current: ConfigSnapshot, force: bool = False) -> tuple[ConfigSnapshot, bool]:
        global CONFIG, FORCE_RELOAD

        if FORCE_RELOAD:
            FORCE_RELOAD = False
            force = True

        if not self.enabled and not force:
            return current, False

        fp = _compute_fingerprint(self.path)
        if fp is None:
            return current, False

        if not force and fp == self.last_fp:
            self.last_seen_change_at = 0.0
            return current, False

        if not force and fp == self.last_error_fp:
            return current, False

        now = time.monotonic()
        if not force:
            if self.last_seen_change_at == 0.0:
                self.last_seen_change_at = now
                return current, False
            if (now - self.last_seen_change_at) < self.debounce_sec:
                return current, False

        # Wait briefly if file is still being written by an editor
        for _ in range(3):
            fp_check = _compute_fingerprint(self.path)
            if fp_check is not None and fp_check == fp:
                break
            fp = fp_check
            time.sleep(0.1)

        try:
            fresh_cfg = Config(self.path)
            candidate = build_snapshot(fresh_cfg, fp)
            if not candidate.tokens:
                raise ValueError("Empty auth token in reloaded config")
            CONFIG = fresh_cfg
            self.last_fp = fp
            self.last_seen_change_at = 0.0
            self.last_error_fp = None
            return candidate, True
        except Exception as exc:
            self.last_error_fp = fp
            self.last_seen_change_at = 0.0
            log.warning("Config hot-reload failed, keeping previous snapshot: %s", exc)
            console.print(
                f"[bold #FFAA00]{get_date()}[/] - [bold yellow]Config reload skipped (rollback):[/] {exc}"
            )
            return current, False


def diagnose_token(token):
    """Hit the GitHub API directly (bypassing PyGithub) to surface the exact
    reason a token is being rejected."""
    masked = f"{token[:7]}...{token[-4:]}" if len(token) > 11 else "(too short to mask safely)"
    console.print(f"[dim]token length: {len(token)}, looks like: {masked}[/]")

    if any(ch.isspace() for ch in token):
        console.print("[bold yellow]Warning: token contains whitespace characters (likely corrupted in the ini file).[/]")

    try:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        debug(headers=headers)
        log.debug(f"headers: {headers}")
        r = requests.get(
            "https://api.github.com/user",
            headers=headers,
            timeout=10,
        )
        console.print(f"[dim]Raw GitHub API check: HTTP {r.status_code}[/]")
        if r.status_code == 200:
            scopes = r.headers.get("X-OAuth-Scopes", "")
            console.print(f"[dim]Token scopes reported by GitHub: {scopes or '(none reported / fine-grained token)'}[/]")
            console.print("[bold yellow]Raw call succeeded but PyGithub rejected it — likely a PyGithub/library version mismatch.[/]")
        else:
            try:
                msg = r.json().get("message")
                debug(msg=msg)
                log.info(f"msg: {msg}")
            except Exception:
                msg = r.text[:200]
                debug(msg=msg)
                log.info(f"msg: {msg}")
            console.print(f"[dim]GitHub says: {msg}[/]")
    except Exception as e:
        if is_debug():
            tprint("Raw diagnostic request failed")  # type: ignore
        else:
            console.print(f"[dim]Raw diagnostic request failed: {e}[/]")


def resolve_tokens(cli_tokens=None, snapshot_tokens=None) -> list[str]:
    if cli_tokens:
        tokens = []
        seen = set()
        for t in cli_tokens:
            for p in _clean_token_string(str(t)).split(","):
                clean_p = _clean_token_string(p)
                if clean_p and clean_p not in seen:
                    seen.add(clean_p)
                    tokens.append(clean_p)
        if any(t.lower() in ("q", "quit", "exit", "x") for t in tokens):
            console.print("[bold red]Aborted by user.[/]")
            sys.exit(1)
        if tokens:
            return tokens

    tokens = list(snapshot_tokens or _parse_tokens_from_config(CONFIG))
    if any(t.lower() in ("q", "quit", "exit", "x") for t in tokens):
        console.print("[bold red]Aborted by user.[/]")
        sys.exit(1)

    while not tokens:
        token_input = console.input(
            "[#00FFFF bold]x|exit|q|quit = exit/quit[/] [white on red]TOKEN(S) (comma-separated):[/] "
        ).strip()
        if token_input.lower() in ("q", "quit", "exit", "x"):
            console.print("[bold red]Aborted by user.[/]")
            sys.exit(1)
        for p in token_input.split(","):
            clean_p = _clean_token_string(p)
            if clean_p:
                tokens.append(clean_p)

        # Write clean plain string format back to config to avoid configset tuple serialization
        CONFIG.set("auth", "token", ", ".join(tokens))

    return tokens


def resolve_exceptions(cli_exceptions=None, snapshot_exceptions=None) -> list[str]:
    """Merge and normalize exclusion rules from CLI (-x) and config ([subject] exceptions)."""
    raw_items = []
    if cli_exceptions:
        for item in cli_exceptions:
            raw_items.extend(str(item).split(","))

    cfg_items = snapshot_exceptions if snapshot_exceptions is not None else _parse_exceptions_from_config(CONFIG)
    raw_items.extend(cfg_items)

    rules = []
    seen_rules = set()
    for r in raw_items:
        cleaned = _clean_token_string(r)
        if cleaned and cleaned not in seen_rules:
            seen_rules.add(cleaned)
            rules.append(cleaned)
    return rules


def _match_single_rule(rule: str, full_name: str, repo_short: str, title: str, reason: str, subj_type: str) -> bool:
    """Evaluate a single positive exception rule against notification attributes."""
    rule_lower = rule.lower()
    full_lower = full_name.lower()
    short_lower = repo_short.lower()

    # 1. Regex match: re:<pattern>
    if rule_lower.startswith("re:"):
        pattern = rule[3:].strip()
        if not pattern:
            return False
        try:
            return bool(re.search(pattern, full_name, re.IGNORECASE))
        except re.error as e:
            log.warning("Invalid regex exception %r: %s", rule, e)
            return False

    # 2. Metadata filters: reason:<val>, type:<val>, title:<val>
    if rule_lower.startswith("reason:"):
        target = rule_lower[7:].strip()
        return fnmatch.fnmatchcase(reason.lower(), target)

    if rule_lower.startswith("type:"):
        target = rule_lower[5:].strip()
        return fnmatch.fnmatchcase(subj_type.lower(), target)

    if rule_lower.startswith("title:"):
        target = rule_lower[6:].strip()
        if not target:
            return False
        if "*" in target or "?" in target:
            return fnmatch.fnmatchcase(title.lower(), target)
        return target in title.lower()

    # 3. Shorthand OWNER/ -> OWNER/*
    if rule_lower.endswith("/") and "/" not in rule_lower[:-1]:
        rule_lower = rule_lower + "*"

    # 4. Glob / Wildcard match (* or ?)
    if "*" in rule_lower or "?" in rule_lower:
        if "/" in rule_lower:
            return fnmatch.fnmatchcase(full_lower, rule_lower)
        return fnmatch.fnmatchcase(short_lower, rule_lower) or fnmatch.fnmatchcase(full_lower, rule_lower)

    # 5. Exact OWNER/REPO match
    if "/" in rule_lower:
        return full_lower == rule_lower

    # 6. Exact REPO name match (matches any owner with that repo name)
    return short_lower == rule_lower


def is_notification_excluded(notification, exceptions: list[str]) -> tuple[bool, str]:
    """
    Determine whether a notification should be excluded based on rules.
    Supports negation rules prefixed with '!' (whitelist override).
    Returns (is_excluded, matched_rule).
    """
    if not exceptions:
        return False, ""

    full_name = getattr(notification.repository, "full_name", "") or ""
    repo_short = full_name.split("/", 1)[1] if "/" in full_name else full_name
    title = getattr(notification.subject, "title", "") or ""
    reason = getattr(notification, "reason", "") or ""
    subj_type = getattr(notification.subject, "type", "") or ""

    excluded = False
    matched_rule = ""

    for raw_rule in exceptions:
        rule = raw_rule.strip()
        if not rule:
            continue

        if rule.startswith("!"):
            neg_rule = rule[1:].strip()
            if neg_rule and _match_single_rule(neg_rule, full_name, repo_short, title, reason, subj_type):
                excluded = False
                matched_rule = f"!{neg_rule}"
        else:
            if _match_single_rule(rule, full_name, repo_short, title, reason, subj_type):
                excluded = True
                matched_rule = rule

    return excluded, matched_rule


def make_client(token):
    if HAS_AUTH:
        return Github(auth=Auth.Token(token))
    return Github(token)  # fallback for old PyGithub versions


def mark_as_read(notification):
    try:
        notification.mark_as_read()
    except GithubException as e:
        log.warning("Failed to mark notification %s as read: %s", notification.id, e)


def build_publishers(hosts, max_try=2):
    """Create and register one GNTP publisher per host, retrying registration."""
    global ICON_PATH
    debug(Publisher=Publisher)
    log.debug(f"Publisher: {Publisher}")
    if Publisher is None:
        log.warning("gntplib is not installed; desktop notifications are disabled (console output only).")
        debug("gntplib is not installed; desktop notifications are disabled (console output only).")
        return []

    publishers = []
    ICON_PATH = ICON_PATH or Path(__file__).parent / "icon.png"
    icon = str(ICON_PATH) if ICON_PATH.exists() else None
    if not icon or not ICON_PATH.exists() or not ICON_PATH.is_file():
        print("WARNING [0]: ICON not FOUND !")
    debug(icon=icon)
    log.debug(f"icon: {icon}")

    for h in hosts:
        target_host = None if h in ("127.0.0.1", "localhost") else h
        debug(target_host=target_host)
        log.debug(f"target_host: {target_host}")
        pub = Publisher("Github Notify", ["New Notification"], icon=icon, host=target_host)
        for attempt in range(1, max_try + 1):
            try:
                pub.register()
                publishers.append(pub)
                break
            except Exception as e:
                if is_debug():
                    tprint()  # type: ignore
                log.debug("GNTP register attempt %d/%d failed for host %r: %s", attempt, max_try, h, e)
                if attempt < max_try:
                    time.sleep(0.5)
        else:
            log.warning("Could not register GNTP publisher for host %r after %d attempts.", h, max_try)

    return publishers


def send_notification(publishers, notification, sticky=False):
    global ICON_PATH
    if not publishers:
        return

    ICON_PATH = ICON_PATH or Path(__file__).parent / "icon.png"
    icon = str(ICON_PATH) if ICON_PATH.exists() else None
    if not icon or not ICON_PATH.exists() or not ICON_PATH.is_file():
        print("WARNING [1]: ICON not FOUND !")

    title = "New Notification"
    message = f"{notification.subject.title} ({notification.repository.full_name})"

    for pub in publishers:
        try:
            # Primary: structured callback object (on_click/on_close/on_timeout)
            pub.publish(title, message, gntp_callback=Callback(notification), sticky=sticky, icon=icon)
        except Exception as e1:
            console.print(f"[bold red]Primary callback failed with error:[/] {e1}")
            if str(e1).lower() == "timed out":
                continue
            try:
                # Fallback: plain callable object
                pub.publish(title, message, callback=SimpleCallback(notification), sticky=sticky)
            except Exception as e2:
                if is_debug():
                    tprint()  # type: ignore
                else:
                    if str(e2).lower() != "timed out":
                        log.warning("GNTP publish failed (both callback fallbacks): %s / %s", e1, e2)


def fetch_notifications(gh):
    notifications = gh.get_user().get_notifications()
    debug(notifications=notifications, debug=1)
    return notifications


def maybe_clear_seen(seen, reloader: ConfigReloader | None = None):
    if CONFIG.get_int("status", "clear", 0) == 1:
        seen.clear()
        CONFIG.set("status", "clear", "0")
        if reloader is not None:
            reloader.sync_fingerprint()
        os.system("cls" if sys.platform == "win32" else "clear")


def monitor(gh, user_login, publishers, exceptions, always, sticky, seen, env_name="prod", reloader: ConfigReloader | None = None):
    maybe_clear_seen(seen, reloader=reloader)
    if env_name in ("dev", "development", "develop"):
        console.print(f"[bold #00FFFF]{get_date()}[/] - [bold #FFFF00]START monitoring [{user_login}] ...[/]")

    new_count = 0
    for notification in fetch_notifications(gh):
        if SHUTDOWN:
            break

        repo_name = notification.repository.full_name
        title = notification.subject.title

        if os.getenv("VERBOSE") == "1":
            console.print(
                f"[bold #FFAA00]{get_date()}[/] - [bold cyan][{user_login}][/] [bold #00FFFF]{title}:[/] "
                f"[bold #FFFF00]{repo_name}[/] [link={notification.subject.url}]:point_right:[/]"
            )

        is_excluded, matched_rule = is_notification_excluded(notification, exceptions)
        if is_excluded:
            dprint(f"Excluded [{repo_name}] '{title}' by rule: {matched_rule}")
            mark_as_read(notification)
            continue

        seen_key = (user_login, notification.id)
        if not always and seen_key in seen:
            continue

        console.print(
            f"[bold #FFAA00]{get_date()}[/] - [bold cyan][{user_login}][/] [bold #00FFFF]{title}:[/] "
            f"[bold #FFFF00]{repo_name}[/] [link={notification.subject.url}]:point_right:[/]"
        )

        send_notification(publishers, notification, sticky=sticky)
        new_count += 1

        if not always:
            seen.add(seen_key)

    if env_name in ("dev", "development", "develop"):
        console.print(f"[bold #00FFFF]{get_date()}[/] - [bold #FFAA00]END monitoring [{user_login}] ... ({new_count} new)[/]")
    return new_count


def _sleep_interruptible(seconds, reloader: ConfigReloader | None = None, snapshot: ConfigSnapshot | None = None):
    deadline = time.monotonic() + max(int(seconds), 0)
    while not SHUTDOWN and time.monotonic() < deadline:
        if FORCE_RELOAD and reloader is not None and snapshot is not None:
            return
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def init_github_clients(tokens, allow_empty_exit=True):
    clients = []
    for token in tokens:
        gh = make_client(token)
        try:
            user_login = gh.get_user().login
            console.print(f"[bold #00FFFF]{get_date()}[/] - [bold green]Authenticated as {user_login}[/]")
            clients.append((gh, user_login))
        except BadCredentialsException:
            console.print("[bold white on red]Invalid or expired GitHub token (per PyGithub).[/]")
            diagnose_token(token)
            console.print(
                "[yellow]If the raw check above also failed: the token itself is bad/expired/revoked — "
                "generate a new classic token with the 'notifications' scope. "
                "If the raw check succeeded: run 'pip install -U PyGithub' and retry.[/]"
            )
        except TwoFactorException:
            console.print("[bold white on red]This operation requires two-factor authentication on the account.[/]")

    if not clients and allow_empty_exit:
        console.print("[bold red]No valid GitHub clients available. Exiting.[/]")
        sys.exit(1)

    return clients


def _log_config_diff(old: ConfigSnapshot, new: ConfigSnapshot):
    changes = []
    if old.interval != new.interval:
        changes.append(f"interval: {old.interval}s -> {new.interval}s")
    if old.sticky != new.sticky:
        changes.append(f"sticky: {old.sticky} -> {new.sticky}")
    if old.always != new.always:
        changes.append(f"always: {old.always} -> {new.always}")
    if old.exceptions != new.exceptions:
        changes.append(f"exceptions ({len(new.exceptions)} rules)")
    if old.hosts != new.hosts or old.max_try != new.max_try:
        changes.append(f"growl.host: {old.hosts} -> {new.hosts}")
    if old.tokens != new.tokens:
        changes.append("auth.token updated")
    if old.env_name != new.env_name:
        changes.append(f"env.name: {old.env_name} -> {new.env_name}")
    if changes:
        console.print(f"[bold #00FFFF]{get_date()}[/] - [bold green]Reloaded config:[/] {', '.join(changes)}")


def run(args):
    reloader = ConfigReloader(CONFIG_PATH, enabled=not args.no_reload, debounce_sec=0.35)
    snapshot = reloader.load_initial()

    hosts = args.host or snapshot.hosts
    max_try = snapshot.max_try
    publishers = build_publishers(hosts, max_try=max_try)
    sticky = True if args.sticky else snapshot.sticky

    # 2. Handle Test Notification
    if args.test:
        if not publishers:
            console.print("[bold red]No GNTP publishers available to send the test notification.[/]")
            return

        console.print("[bold yellow]Sending dummy notification...[/]")
        dummy_notification = DummyNotification()
        send_notification(publishers, dummy_notification, sticky=sticky)
        return

    tokens = resolve_tokens(args.token, snapshot.tokens)
    clients = init_github_clients(tokens, allow_empty_exit=True)
    active_tokens = list(tokens)

    exceptions = resolve_exceptions(args.exceptions, snapshot.exceptions)
    always = True if args.always else snapshot.always
    interval = args.interval or snapshot.interval
    env_name = snapshot.env_name
    seen = set()

    if args.once:
        for gh, user_login in clients:
            if SHUTDOWN:
                break
            monitor(gh, user_login, publishers, exceptions, always, sticky, seen, env_name=env_name, reloader=reloader)
        return

    backoff = 5
    while not SHUTDOWN:
        try:
            new_snapshot, reloaded = reloader.poll(snapshot)
            if reloaded:
                _log_config_diff(snapshot, new_snapshot)
                snapshot = new_snapshot

                sticky = True if args.sticky else snapshot.sticky
                always = True if args.always else snapshot.always
                interval = args.interval or snapshot.interval
                env_name = snapshot.env_name
                exceptions = resolve_exceptions(args.exceptions, snapshot.exceptions)

                if not args.host and (snapshot.hosts != hosts or snapshot.max_try != max_try):
                    new_pubs = build_publishers(snapshot.hosts, max_try=snapshot.max_try)
                    if new_pubs:
                        publishers = new_pubs
                        hosts = list(snapshot.hosts)
                        max_try = snapshot.max_try
                    else:
                        console.print("[bold yellow]GNTP reload failed; keeping previous publishers.[/]")

                if not args.token and snapshot.tokens != active_tokens:
                    new_clients = init_github_clients(snapshot.tokens, allow_empty_exit=False)
                    if new_clients:
                        clients = new_clients
                        active_tokens = list(snapshot.tokens)
                    else:
                        console.print("[bold yellow]Token reload failed; keeping previous GitHub clients.[/]")

            for gh, user_login in clients:
                if SHUTDOWN:
                    break
                monitor(gh, user_login, publishers, exceptions, always, sticky, seen, env_name=env_name, reloader=reloader)

            backoff = 5
            _sleep_interruptible(interval, reloader=reloader, snapshot=snapshot)
        except RateLimitExceededException as e:
            wait = 60
            reset = getattr(e, "headers", {}) or {}
            reset_ts = reset.get("x-ratelimit-reset")
            if reset_ts:
                try:
                    wait = max(int(reset_ts) - int(time.time()), 30)
                except ValueError:
                    pass
            console.print(f"[black on #FFFF00]Rate limit exceeded, waiting {wait}s ...[/]")
            _sleep_interruptible(wait, reloader=reloader, snapshot=snapshot)
        except BadCredentialsException:
            console.print("[bold white on red]Token became invalid/expired. Exiting.[/]")
            sys.exit(1)
        except GithubException as e:
            log.error("GitHub API error: %s", e)
            _sleep_interruptible(min(backoff, 60), reloader=reloader, snapshot=snapshot)
            backoff = min(backoff * 2, 60)
        except Exception as e:
            if is_debug():
                tprint()  # type: ignore
            else:
                log.exception("Unexpected error: %s", e)
            if "HTTPSConnectionPool" in str(e):
                console.print("[black on #FFFF00]Network issue, retrying ...[/]")
            _sleep_interruptible(min(backoff, 60), reloader=reloader, snapshot=snapshot)
            backoff = min(backoff * 2, 60)

    console.print(f"[bold #00FFFF]{get_date()}[/] - [bold #FF5555]Stopped.[/]")


def parse_args():
    p = argparse.ArgumentParser(
        prog="gitnotify",
        description="Monitor GitHub notifications and push desktop alerts via GNTP.",
    )
    p.add_argument(
        "-t",
        "--token",
        action="append",
        help="GitHub classic PAT with 'notifications' scope (repeatable or comma-separated). Overrides config/env.",
    )
    p.add_argument("-i", "--interval", type=int, help="Polling interval in seconds (default: config or 60).")
    p.add_argument("-H", "--host", action="append", help="GNTP host to notify (repeatable). Default: 127.0.0.1.")
    p.add_argument(
        "-x",
        "--exceptions",
        action="append",
        help=(
            "Exclusion rules (repeatable or comma-separated). Supports: OWNER/REPO, REPO, OWNER/*, "
            "globs (*-test), re:REGEX, reason:ci_activity, type:Release, title:Bump, and !RULE whitelist."
        ),
    )
    p.add_argument("-a", "--always", action="store_true", help="Always re-notify, ignoring the seen cache.")
    p.add_argument("-s", "--sticky", action="store_true", help="Send sticky (persistent) GNTP notifications.")
    p.add_argument("--no-reload", action="store_true", help="Disable automatic hot-reload of gitnotify.ini.")
    p.add_argument("--once", action="store_true", help="Run a single check and exit instead of looping.")
    p.add_argument("-v", "--verbose", action="store_true", help="Verbose output (equivalent to VERBOSE=1).")
    p.add_argument("-T", "--test", action="store_true", help="Send a dummy test notification and exit.")
    return p.parse_args()


def main():
    args = parse_args()
    if args.verbose:
        os.environ["GITNOTIFY_DEBUG"] = "1"
        os.environ["LOG_LEVEL"] = "DEBUG"
        os.environ["PYDEBUGGER"] = "1"
        log.setLevel(logging.DEBUG)

    try:
        run(args)
    except KeyboardInterrupt:
        console.print(f"\n[bold #00FFFF]{get_date()}[/] - [bold #FF5555]Interrupted.[/]")
        sys.exit(0)


if __name__ == "__main__":
    main()

