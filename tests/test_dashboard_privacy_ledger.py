"""PR-E — Privacy first-class page + ledger + export zip."""
from __future__ import annotations

import io
import re
import shutil
import zipfile
from pathlib import Path

import pytest
import yaml

from src.history import History
from src.dashboard import privacy as priv


# The tracked factory default, not a working config.yaml: that one is
# gitignored, so it is absent in CI and personal everywhere else.
REPO_CFG = (Path(__file__).resolve().parent.parent
            / "packaging" / "default" / "config.yaml")
HOST = {"Host": "127.0.0.1:8766"}


class _App:
    def __init__(self, cfg, cfg_path, history):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.history = history


def _client(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    shutil.copy(REPO_CFG, cfg_path)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["dashboard"]["onboarded"] = True
    h = History(str(tmp_path / "h.db"))
    app_ref = _App(cfg, cfg_path, h)
    from src.dashboard.app import make_app
    return make_app(app_ref).test_client(), app_ref


# --- Pure helpers ----------------------------------------------------------

def test_bridge_state_disabled():
    out = priv.bridge_state({"mobile": {"enabled": False}})
    assert out["state"] == "disabled" and out["warn"] is False


def test_bridge_state_loopback():
    out = priv.bridge_state({"mobile": {"enabled": True, "bind_address": "127.0.0.1"}})
    assert out["state"] == "loopback" and out["warn"] is False


def test_bridge_state_lan_warns():
    out = priv.bridge_state({"mobile": {"enabled": True, "bind_address": "0.0.0.0"}})
    assert out["state"] == "lan" and out["warn"] is True


def test_humanize_state_local_by_default():
    assert priv.humanize_state({})["cloud"] is False
    # on but no cloud opt-in → still local, no egress flag
    st = priv.humanize_state({"experimental": {"humanize": "on"}})
    assert st["enabled"] is True and st["cloud"] is False and st["warn"] is False


def test_humanize_state_cloud_requires_both_flags():
    cfg = {"experimental": {"humanize": "on", "humanize_use_cloud": True},
           "cleanup": {"allow_cloud_cleanup": True}}
    st = priv.humanize_state(cfg)
    assert st["cloud"] is True and st["warn"] is True
    assert "Groq" in st["endpoint"]
    # missing allow_cloud_cleanup → no egress even with humanize_use_cloud
    cfg2 = {"experimental": {"humanize": "on", "humanize_use_cloud": True}}
    assert priv.humanize_state(cfg2)["cloud"] is False


def test_ledger_flags_humanize_cloud_egress(tmp_path):
    cfg = {"experimental": {"humanize": "on", "humanize_use_cloud": True},
           "cleanup": {"allow_cloud_cleanup": True}}
    out = priv.ledger(cfg, tmp_path / "m.db", tmp_path / "c.yaml", tmp_path)
    assert out["humanize"]["cloud"] is True
    assert "My Voice" in out["egress_provenance"]
    assert out["egress_30d"] == 0        # still zero measured; note explains opt-in


def test_cleanup_cloud_state_local_by_default():
    # No config at all, and a config that names no provider, both read as local:
    # Cleaner.__init__ defaults to ollama, so absence must not imply cloud.
    assert priv.cleanup_cloud_state({})["enabled"] is False
    assert priv.cleanup_cloud_state({"cleanup": {}})["enabled"] is False
    # A cloud provider WITHOUT the opt-in is still local.
    assert priv.cleanup_cloud_state({"cleanup": {"provider": "groq"}})["enabled"] is False
    # The opt-in WITHOUT a cloud provider is still local.
    st = priv.cleanup_cloud_state({"cleanup": {"provider": "ollama", "allow_cloud_cleanup": True}})
    assert st["enabled"] is False and st["endpoint"] is None


def test_cleanup_cloud_state_needs_provider_and_optin():
    for provider, host in (("groq", "api.groq.com"), ("anthropic", "api.anthropic.com")):
        st = priv.cleanup_cloud_state(
            {"cleanup": {"provider": provider, "allow_cloud_cleanup": True}})
        assert st["enabled"] is True and st["warn"] is True
        assert st["endpoint"] == host


def test_ledger_flags_cloud_cleanup_even_when_humanize_is_off(tmp_path):
    """Regression: this is the config the repo actually shipped.

    cleanup.provider=groq + allow_cloud_cleanup=true with humanize OFF used to
    produce an empty exception list, so the /privacy page told the user Echo
    Flow "only opens sockets to 127.0.0.1 ... No telemetry, no cloud sync" while
    the text of every dictation was going to Groq. The ledger is the app's own
    transparency tool; it understating egress is worse than not having one.
    """
    cfg = {"cleanup": {"provider": "groq", "allow_cloud_cleanup": True}}
    out = priv.ledger(cfg, tmp_path / "m.db", tmp_path / "c.yaml", tmp_path)
    assert out["cleanup_cloud"]["enabled"] is True
    assert out["humanize"]["cloud"] is False          # humanize is off; that is the point
    assert "EVERY dictation" in out["egress_provenance"]
    assert "api.groq.com" in out["egress_provenance"]
    assert "no cloud sync" not in out["egress_provenance"].lower()
    assert out["egress_30d"] == 0        # still zero MEASURED; the note carries the truth


def test_ledger_stays_quiet_when_cleanup_is_local(tmp_path):
    out = priv.ledger({"cleanup": {"provider": "ollama"}},
                      tmp_path / "m.db", tmp_path / "c.yaml", tmp_path)
    assert out["cleanup_cloud"]["enabled"] is False
    assert "EVERY dictation" not in out["egress_provenance"]
    assert "no cloud sync" in out["egress_provenance"].lower()


def test_ledger_no_longer_claims_a_graph_page_cdn(tmp_path):
    """D3 is vendored under static/vendor now, so the Graph page opens no
    socket off the machine and the ledger must not say it does."""
    local = priv.ledger({"cleanup": {"provider": "ollama"}},
                        tmp_path / "m.db", tmp_path / "c.yaml", tmp_path)
    cloud = priv.ledger({"cleanup": {"provider": "groq", "allow_cloud_cleanup": True}},
                        tmp_path / "m.db", tmp_path / "c.yaml", tmp_path)
    for out in (local, cloud):
        assert "d3js.org" not in out["egress_provenance"]


def test_humanize_bytes_thresholds():
    assert priv.humanize_bytes(0) == "0 B"
    assert priv.humanize_bytes(500) == "500 B"
    assert priv.humanize_bytes(2048) == "2.0 KB"
    assert priv.humanize_bytes(5 * 1024 * 1024) == "5.0 MB"


def test_egress_is_zero_by_construction(tmp_path):
    """The architectural truth: Echo Flow never leaves the box. The ledger
    reports egress_30d=0 as a fact, not a measurement — if this regresses
    something has been added to the daemon's outbound surface."""
    out = priv.ledger({}, tmp_path / "missing.db", tmp_path / "missing.yaml", tmp_path)
    assert out["egress_30d"] == 0


def test_ledger_reports_db_size(tmp_path):
    db = tmp_path / "h.db"
    db.write_bytes(b"x" * 1234)
    out = priv.ledger({}, db, tmp_path / "c.yaml", tmp_path)
    assert out["db_size_bytes"] == 1234


def test_build_export_zip_contains_config_and_db(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("dashboard: { theme: dark }\n", encoding="utf-8")
    db = tmp_path / "h.db"
    db.write_bytes(b"sqlite-bytes")
    data = priv.build_export_zip(cfg, db)
    zf = zipfile.ZipFile(io.BytesIO(data))
    names = zf.namelist()
    assert "config.yaml" in names
    assert "history.db" in names
    assert "README.txt" in names
    assert zf.read("history.db") == b"sqlite-bytes"


def test_build_export_zip_handles_missing_files(tmp_path):
    """Exporting when nothing exists should still produce a valid zip with
    just the README. No crash."""
    data = priv.build_export_zip(tmp_path / "no.yaml", tmp_path / "no.db")
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert "README.txt" in zf.namelist()


# --- The export must not carry the mobile bridge key ------------------------
# People attach export zips to bug reports. mobile.shared_key is a live LAN
# credential for the phone bridge, so it is blanked on the way into the zip.

KEY = "Zq3vX9mK2pL7nR4tW8yB1cD5fG6hJ0sAuE"


def _with_key(value: str) -> str:
    """The shipped default with the bridge key filled in, the way
    ensure_shared_key (or a hand edit) leaves it on disk."""
    text = REPO_CFG.read_text(encoding="utf-8")
    out, n = re.subn(r'^(\s*shared_key:\s*)""', lambda m: m.group(1) + value,
                     text, count=1, flags=re.MULTILINE)
    assert n == 1, "the shipped default lost its shared_key placeholder"
    return out


def _export(tmp_path, config: str | bytes) -> zipfile.ZipFile:
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(config.encode("utf-8") if isinstance(config, str) else config)
    return zipfile.ZipFile(io.BytesIO(priv.build_export_zip(cfg, tmp_path / "no.db")))


@pytest.mark.parametrize("value", [f'"{KEY}"', f"'{KEY}'", KEY],
                         ids=["double-quoted", "single-quoted", "bare"])
def test_export_zip_blanks_the_bridge_key(tmp_path, value):
    original = _with_key(value)
    exported = _export(tmp_path, original).read("config.yaml").decode("utf-8")
    assert KEY not in exported
    want = yaml.safe_load(original)
    want["mobile"]["shared_key"] = ""
    assert yaml.safe_load(exported) == want


def test_export_zip_only_changes_the_key_line(tmp_path):
    """The shipped config is mostly comments, which a yaml re-dump would
    strip. Every other line, comments included, must come through as is."""
    original = _with_key(f'"{KEY}"').splitlines()
    exported = (_export(tmp_path, "\n".join(original) + "\n")
                .read("config.yaml").decode("utf-8").splitlines())
    assert len(exported) == len(original)
    changed = [new for old, new in zip(original, exported) if old != new]
    assert len(changed) == 1
    assert re.match(r'\s*shared_key: ""\s+# auto-generated on first run', changed[0])


@pytest.mark.parametrize("original", [
    (_with_key(f'"{KEY}"').replace("\n", "\r\n")).encode("utf-8"),
    # Bare value, no comment: the spot where a `\r` can slip into the value.
    f"mobile:\r\n  shared_key: {KEY}\r\n  port: 8765\r\n".encode("utf-8"),
], ids=["shipped-default", "bare-no-comment"])
def test_export_zip_keeps_crlf_line_endings(tmp_path, original):
    exported = _export(tmp_path, original).read("config.yaml")
    assert KEY.encode() not in exported
    assert exported.count(b"\r\n") == original.count(b"\r\n")
    assert b"\n" not in exported.replace(b"\r\n", b"")


def test_export_zip_without_a_key_is_byte_identical(tmp_path):
    original = REPO_CFG.read_bytes()
    assert _export(tmp_path, original).read("config.yaml") == original


def test_export_zip_blanks_a_key_with_a_hash_inside_its_quotes(tmp_path):
    key = "abc#" + KEY
    exported = (_export(tmp_path, _with_key(f'"{key}"'))
                .read("config.yaml").decode("utf-8"))
    assert KEY not in exported
    assert yaml.safe_load(exported)["mobile"]["shared_key"] == ""
    # The line edit must handle it, not the comment-dropping fallback.
    assert "# auto-generated on first run" in exported


def test_export_zip_blanks_a_flow_style_key(tmp_path):
    """No `shared_key:` line to edit, so it falls back to a structural dump:
    comments go, the redaction never does."""
    original = f"mobile: {{enabled: true, port: 8765, shared_key: {KEY}}}\n"
    exported = _export(tmp_path, original).read("config.yaml").decode("utf-8")
    assert KEY not in exported
    assert yaml.safe_load(exported) == {
        "mobile": {"enabled": True, "port": 8765, "shared_key": ""}}


def test_export_zip_leaves_other_shared_key_fields_alone(tmp_path):
    original = f'other:\n  shared_key: keep-me\nmobile:\n  shared_key: "{KEY}"\n'
    exported = _export(tmp_path, original).read("config.yaml").decode("utf-8")
    assert KEY not in exported
    assert yaml.safe_load(exported) == {
        "other": {"shared_key": "keep-me"}, "mobile": {"shared_key": ""}}


@pytest.mark.parametrize("config", [
    f'mobile:\n  shared_key: "{KEY}"\n  port: [8765\n'.encode("utf-8"),
    b"mobile:\n  shared_key: \xff" + KEY.encode("utf-8") + b"\n",
], ids=["broken-yaml", "not-utf8"])
def test_export_zip_leaves_out_a_config_it_cannot_check(tmp_path, config):
    """If the file does not parse, the key cannot be proven gone, so the
    config stays out of the zip and the README says why."""
    zf = _export(tmp_path, config)
    assert "config.yaml" not in zf.namelist()
    readme = zf.read("README.txt").decode("utf-8")
    assert "config.yaml was left out" in readme
    assert KEY not in readme


def test_export_readme_explains_the_missing_key(tmp_path):
    readme = _export(tmp_path, _with_key(f'"{KEY}"')).read("README.txt")
    assert b"mobile.shared_key" in readme
    assert b"re-pair" in readme


# --- Routes -----------------------------------------------------------------

def test_privacy_page_renders(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/privacy", headers=HOST)
    assert r.status_code == 200
    assert b"Privacy" in r.data
    assert b"Network calls leaving this machine" in r.data
    assert b"Mobile bridge" in r.data
    assert b"Ollama endpoint" in r.data
    assert b"Wipe dictation history" in r.data


def test_privacy_page_shows_egress_zero(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/privacy", headers=HOST)
    # The "0" should appear right after the egress-30d label.
    assert b'>0<' in r.data


def test_privacy_page_warns_on_lan_bridge(tmp_path):
    client, app_ref = _client(tmp_path)
    app_ref.cfg["mobile"]["enabled"] = True
    app_ref.cfg["mobile"]["bind_address"] = "0.0.0.0"
    r = client.get("/privacy", headers=HOST)
    assert b"LAN" in r.data


def test_privacy_wipe_requires_confirm(tmp_path):
    client, app_ref = _client(tmp_path)
    app_ref.history.log(window_title="t", style="default", language="en",
                        duration_ms=1, raw_text="x", cleaned_text="x")
    r = client.post("/privacy/wipe", headers=HOST, data={"confirm": "nope"})
    assert r.status_code == 302
    assert "WIPE" in r.headers["Location"]
    n = app_ref.history.conn.execute("SELECT COUNT(*) FROM dictations").fetchone()[0]
    assert n == 1


def test_privacy_wipe_deletes_on_confirm(tmp_path):
    client, app_ref = _client(tmp_path)
    app_ref.history.log(window_title="t", style="default", language="en",
                        duration_ms=1, raw_text="x", cleaned_text="x")
    r = client.post("/privacy/wipe", headers=HOST, data={"confirm": "WIPE"})
    assert r.status_code == 302
    n = app_ref.history.conn.execute("SELECT COUNT(*) FROM dictations").fetchone()[0]
    assert n == 0


def test_privacy_export_returns_zip(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/privacy/export.zip", headers=HOST)
    assert r.status_code == 200
    assert r.mimetype == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    assert "README.txt" in zf.namelist()


def test_privacy_export_route_never_ships_the_bridge_key(tmp_path):
    client, app_ref = _client(tmp_path)
    app_ref.cfg_path.write_text(_with_key(f'"{KEY}"'), encoding="utf-8")
    r = client.get("/privacy/export.zip", headers=HOST)
    assert r.status_code == 200
    # Members are deflated, so check each one decompressed, not the raw zip.
    zf = zipfile.ZipFile(io.BytesIO(r.data))
    assert "config.yaml" in zf.namelist()
    for name in zf.namelist():
        assert KEY.encode() not in zf.read(name), name


def test_privacy_in_sidebar(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/privacy", headers=HOST)
    assert b'href="/privacy"' in r.data
