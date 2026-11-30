"""Privacy ledger — Echo Flow's biggest non-feature: nothing leaves this box.

This module turns architectural facts about Echo Flow's local-only design
into queryable, auditable signals for the /privacy page. It does not enforce
anything; the daemon's outbound surface is already loopback-only by design.
What this module DOES is surface the truth so the user can verify it
themselves.

Key facts the ledger reports:
  - egress_30d: count of network calls leaving this machine in 30 days.
    Always 0 by construction — Echo Flow's only outbound socket targets
    127.0.0.1:11434 (Ollama). The mobile bridge is loopback unless the
    user explicitly sets mobile.bind_address to a non-loopback address,
    which we flag here as a warning.
  - bridge_state: disabled / loopback / lan (warning).
  - db_size_bytes, audio_size_bytes: real disk usage.
  - last_config_write: mtime(config.yaml).
"""
from __future__ import annotations

import copy
import io
import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any

import yaml


def bridge_state(cfg: dict) -> dict:
    """Describe the mobile bridge's current binding.

    Returns {"state": one of "disabled"|"loopback"|"lan",
             "bind_address": str, "warn": bool}.
    """
    m = (cfg or {}).get("mobile", {}) or {}
    enabled = bool(m.get("enabled", False))
    addr = str(m.get("bind_address", "127.0.0.1") or "127.0.0.1")
    if not enabled:
        return {"state": "disabled", "bind_address": addr, "warn": False}
    is_loopback = addr in ("127.0.0.1", "localhost", "::1")
    if is_loopback:
        return {"state": "loopback", "bind_address": addr, "warn": False}
    return {"state": "lan", "bind_address": addr, "warn": True}


def update_check_state(cfg: dict) -> dict:
    """Describe the opt-in self-update check's outbound behavior.

    The self-update check is Echo Flow's only self-referential network call.
    Off by default; when on, the daemon contacts api.github.com once at startup.
    Surfaced here so the privacy ledger never overstates "zero egress".

    Returns {"enabled": bool, "endpoint": str | None, "warn": bool}.
    """
    u = (cfg or {}).get("update", {}) or {}
    on = bool(u.get("check_on_startup", False))
    return {
        "enabled": on,
        "endpoint": "api.github.com (GitHub Releases)" if on else None,
        "warn": on,
    }


def humanize_state(cfg: dict) -> dict:
    """Describe the "My Voice" humanize pass's outbound behavior.

    Humanize runs on the local Ollama model by default. It only sends text
    off-machine when it is enabled (on/shadow) AND humanize_use_cloud is set AND
    cleanup.allow_cloud_cleanup is on — in which case the CLEANED text (never
    audio) may reach Groq/Anthropic. Surfaced so the ledger never understates
    egress.

    Returns {"enabled": bool, "cloud": bool, "endpoint": str | None, "warn": bool}.
    """
    exp = (cfg or {}).get("experimental", {}) or {}
    mode = exp.get("humanize", False)
    on = bool(mode) or mode == "shadow"
    cloud = (on and bool(exp.get("humanize_use_cloud"))
             and bool((cfg.get("cleanup", {}) or {}).get("allow_cloud_cleanup")))
    return {
        "enabled": on,
        "cloud": cloud,
        "endpoint": "Groq / Anthropic (cleaned text)" if cloud else None,
        "warn": cloud,
    }


def cleanup_cloud_state(cfg: dict) -> dict:
    """Describe whether ORDINARY dictation cleanup leaves the machine.

    This is the path that runs on EVERY dictation, which makes it the one the
    ledger most needs to be honest about. It was previously invisible here:
    humanize_state() checks allow_cloud_cleanup, but only in combination with
    the humanize feature, so a config with cloud cleanup on and humanize off
    produced an empty exception list and the page then claimed Echo Flow "only
    opens sockets to 127.0.0.1" while every dictation went to Groq.

    Live when a cloud provider is selected AND the cloud opt-in is set. The
    code's own default provider is local Ollama (see Cleaner.__init__), so an
    absent key reads as local.

    Returns {"enabled": bool, "provider": str, "endpoint": str | None, "warn": bool}.
    """
    cl = (cfg or {}).get("cleanup", {}) or {}
    provider = str(cl.get("provider") or "ollama").lower()
    hosts = {"groq": "api.groq.com", "anthropic": "api.anthropic.com"}
    cloud = provider in hosts and bool(cl.get("allow_cloud_cleanup"))
    return {
        "enabled": cloud,
        "provider": provider,
        "endpoint": hosts[provider] if cloud else None,
        "warn": cloud,
    }


def dir_size_bytes(path: Path) -> int:
    """Recursive size of a directory in bytes. Returns 0 if missing."""
    if not path.exists():
        return 0
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def ledger(cfg: dict, history_db: Path, cfg_path: Path, data_dir: Path) -> dict:
    """Compose the full ledger payload for the /privacy page."""
    db_size = 0
    if history_db.exists():
        try:
            db_size = os.path.getsize(history_db)
        except OSError:
            db_size = 0
    audio_dir = data_dir / "audio"
    audio_size = dir_size_bytes(audio_dir)
    keep_audio = bool((cfg.get("history", {}) or {}).get("keep_audio", False))
    last_cfg_write = None
    try:
        if cfg_path.exists():
            last_cfg_write = os.path.getmtime(cfg_path)
    except OSError:
        last_cfg_write = None
    upd = update_check_state(cfg)
    hz = humanize_state(cfg)
    cc = cleanup_cloud_state(cfg)
    exceptions = []
    if upd["enabled"]:
        exceptions.append(
            "the startup update check contacts api.github.com once per launch")
    if cc["enabled"]:
        exceptions.append(
            "cloud cleanup is ON: the text of EVERY dictation is sent to "
            f"{cc['endpoint']}")
    if hz["cloud"]:
        exceptions.append(
            "My Voice (humanize) sends the CLEANED text to Groq/Anthropic when it rewrites")
    if exceptions:
        egress_note = (
            "Opt-in exception(s) ACTIVE: " + "; ".join(exceptions) + ". No audio, "
            "telemetry, or identifiers are sent otherwise."
        )
    else:
        egress_note = (
            "Architectural fact: Echo Flow only opens sockets to "
            "127.0.0.1 (Ollama, mobile bridge, dashboard). No telemetry, "
            "no cloud sync. Verify with `netstat -an`."
        )
    return {
        "humanize": hz,
        "cleanup_cloud": cc,
        # The Big Truth — architectural, not measured. If you want to verify,
        # run Wireshark or `netstat -an | findstr ESTABLISHED` and confirm
        # Echo Flow's PID only talks to 127.0.0.1 (plus api.github.com once at
        # launch IF the opt-in update check is enabled).
        "egress_30d": 0,
        "egress_provenance": egress_note,
        "update_check": upd,
        "bridge": bridge_state(cfg),
        "ollama_url": ((cfg.get("cleanup", {}) or {}).get("ollama", {}) or {}).get(
            "base_url", "http://localhost:11434"
        ),
        "db_path": str(history_db),
        "db_size_bytes": db_size,
        "audio_size_bytes": audio_size,
        "keep_audio": keep_audio,
        "data_dir": str(data_dir),
        "last_config_write": last_cfg_write,
    }


def humanize_bytes(n: int) -> str:
    if n is None or n <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    val = float(n)
    while val >= 1024 and i < len(units) - 1:
        val /= 1024
        i += 1
    if i == 0:
        return f"{int(val)} {units[i]}"
    return f"{val:.1f} {units[i]}"


def human_age(ts: float | None) -> str:
    if not ts:
        return "never"
    delta = max(0.0, time.time() - float(ts))
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta / 60)}m ago"
    if delta < 86400:
        return f"{int(delta / 3600)}h ago"
    return f"{int(delta / 86400)}d ago"


# One `shared_key: <value>  # comment` line. The value may be double-quoted,
# single-quoted or bare; a `#` inside quotes is part of the value. `\r` stays
# out of every group so a CRLF file keeps its line endings.
_SHARED_KEY_LINE = re.compile(
    r'^([ \t]*shared_key[ \t]*:[ \t]*)'
    r'("(?:[^"\\\r\n]|\\.)*"|\'(?:[^\'\r\n]|\'\')*\'|[^#\r\n]*?)'
    r'([ \t]*(?:#[^\r\n]*)?)(?=\r?$)',
    re.MULTILINE,
)


def redact_config(text: str) -> str | None:
    """Return config.yaml text with mobile.shared_key blanked.

    The key is a live credential for the phone bridge, and export zips get
    attached to bug reports. Edits the one line in place so comments survive,
    then proves the edit by parsing: the result must equal the original with
    only the key emptied. Falls back to a structural dump (comments lost)
    when the line edit cannot be proven, and returns None when the file does
    not parse at all, because then nothing can show the key is gone.
    """
    try:
        original = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    mobile = original.get("mobile") if isinstance(original, dict) else None
    if not isinstance(mobile, dict) or not mobile.get("shared_key"):
        return text
    expected = copy.deepcopy(original)
    expected["mobile"]["shared_key"] = ""
    edited = _SHARED_KEY_LINE.sub(lambda m: f'{m.group(1)}""{m.group(3)}', text)
    try:
        if yaml.safe_load(edited) == expected:
            return edited
    except yaml.YAMLError:
        pass
    return yaml.safe_dump(expected, sort_keys=False, default_flow_style=False)


def build_export_zip(cfg_path: Path, history_db: Path) -> bytes:
    """Bundle the user's full local state into a zip in memory.

    Includes:
      - config.yaml (if present), with the mobile bridge key blanked
      - history.db (if present)
    Audio is intentionally excluded: it can be huge and the user can
    grab the data folder manually if needed.
    """
    cfg_note = ""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if cfg_path.exists():
            try:
                safe = redact_config(cfg_path.read_bytes().decode("utf-8"))
            except (OSError, UnicodeDecodeError):
                safe = None
            if safe is None:
                cfg_note = ("config.yaml was left out: it could not be read as "
                            "YAML, so the export could not prove the mobile\n"
                            "bridge key was removed. Copy it by hand if you "
                            "need it.\n")
            else:
                zf.writestr("config.yaml", safe.encode("utf-8"))
        if history_db.exists():
            zf.write(history_db, arcname="history.db")
        zf.writestr(
            "README.txt",
            "Echo Flow data export\n"
            "=====================\n"
            "This zip is everything Echo Flow stores locally:\n"
            "  - config.yaml: your settings, hotkeys, snippets\n"
            "  - history.db: SQLite log of every dictation\n"
            "Audio recordings (data/audio/) excluded. Re-include them manually.\n"
            "\n"
            "mobile.shared_key (the phone bridge password) is blanked so this\n"
            "zip is safe to share. If you restore this config, Echo Flow makes\n"
            "a new key on the next start and you re-pair your phone.\n"
            + (f"\n{cfg_note}" if cfg_note else ""),
        )
    return buf.getvalue()
