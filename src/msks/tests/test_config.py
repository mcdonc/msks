"""The msksd YAML config file: modes, precedence, reload (#46)."""

import io
import os
import re
import signal
import stat
from pathlib import Path

import msks.server.main as main_mod
import msks.settings as msks_settings
import pytest
import yaml
from msks.app import App, build_app
from msks.config import (
    CONFIG_ENV_VARS,
    DEFAULT_CONFIG_PATH,
    SETTING_ENV_VARS,
    LayeredEnv,
    default_config_path,
    file_env_overrides,
    generate_template,
    load_settings,
    parse_config_doc,
    render_template,
    resolve_config_path,
)
from msks.settings import MountSettings, ServerSettings, Settings


def write_config(tmp_path, doc: str) -> str:
    path = tmp_path / "msksd.yaml"
    path.write_text(doc)
    return str(path)


def dump_config(tmp_path, doc) -> str:
    return write_config(tmp_path, yaml.safe_dump(doc))


# --- the one key↔variable rule ---


def test_keys_derive_from_variables_by_one_rule() -> None:
    """Every key is its variable minus ``MSKSD_``, lowercased.

    The table is built by this rule, so the file spelling and the
    variable spelling cannot drift — either is recoverable from the
    other without a lookup (klangkd's convention, #46).
    """
    assert set(CONFIG_ENV_VARS) == {
        var.removeprefix("MSKSD_").lower() for var in SETTING_ENV_VARS
    }
    assert len(CONFIG_ENV_VARS) == len(SETTING_ENV_VARS)  # no collision


def test_setting_vars_match_the_settings_source() -> None:
    """SETTING_ENV_VARS is exactly the set of ``MSKSD_*`` variables
    settings.py reads — a variable added there without a tuple entry
    fails here (its config key would die as unknown). The #423
    refusal list names variables no setting reads; it is subtracted
    before the comparison."""
    text = Path(msks_settings.__file__).read_text()
    read_vars = set(re.findall(r'"(MSKSD_[A-Z0-9_]+)"', text))
    removed = set(getattr(msks_settings, "REMOVED_SECRET_STORE_KEYS", ()))
    removed |= set(getattr(msks_settings, "REMOVED_MOUNT_VARS", ()))
    assert read_vars - removed == set(SETTING_ENV_VARS)


def test_config_dir_var_is_not_a_config_key() -> None:
    """The bootstrap variable relocates the tree the file lives in,
    so it cannot come from the file itself."""
    assert "config_dir" not in CONFIG_ENV_VARS


# --- path resolution: the three --config modes ---


def test_default_path_is_the_one_documented_location() -> None:
    """#1227: a bare msksd reads /etc/msks/msksd.yaml, beside the
    client's /etc/msks/msks.yaml."""
    assert DEFAULT_CONFIG_PATH == "/etc/msks/msksd.yaml"


def test_default_path_honors_config_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_CONFIG_DIR", "/etc/msks")
    assert default_config_path() == "/etc/msks/msksd.yaml"


def test_default_path_ignores_home_and_xdg(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """#1227: no per-user or XDG lookup. The unit under the msksd
    account and a hand-run daemon on the same host read one file,
    whatever $HOME and $XDG_CONFIG_HOME say."""
    monkeypatch.delenv("MSKSD_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert default_config_path() == DEFAULT_CONFIG_PATH
    assert not (tmp_path / "xdg").exists()


def test_default_path_empty_config_dir_var_falls_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty MSKSD_CONFIG_DIR is the unset form, as before
    #1227: the daemon reads the documented path."""
    monkeypatch.setenv("MSKSD_CONFIG_DIR", "")
    assert default_config_path() == DEFAULT_CONFIG_PATH


def test_directory_at_the_default_path_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """#1227 review: a directory sitting at the default path draws
    the error an explicit --config directory draws, instead of
    reading as "no file" in silence."""
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(tmp_path))
    (tmp_path / "msksd.yaml").mkdir()
    with pytest.raises(ValueError, match="config path is a directory"):
        load_settings(None)


def test_bare_invocation_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """#1227: the daemon never generates the file. A missing
    default-path file resolves to its path and reads as env vars
    plus defaults; the directory holds nothing afterwards."""
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(cfg))
    assert resolve_config_path(None) == str(cfg / "msksd.yaml")
    monkeypatch.delenv("MSKSD_PORT", raising=False)
    assert load_settings(None) == Settings.from_env()
    assert not cfg.exists()


def test_present_default_file_is_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(tmp_path))
    path = write_config(tmp_path, "port: 9000\n")
    assert resolve_config_path(None) == path
    assert load_settings(None).server.port == 9000


def test_template_at_the_default_path_reads_as_no_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The setup tools land an all-comments template: a daemon
    reading it runs on env vars and defaults, the same as with no
    file (#1227)."""
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("MSKSD_PORT", raising=False)
    generate_template(str(tmp_path / "msksd.yaml"))
    assert load_settings(None) == Settings.from_env()


def test_explicit_path_missing_is_an_error(tmp_path) -> None:
    with pytest.raises(ValueError, match="config file not found"):
        resolve_config_path(str(tmp_path / "nope.yaml"))


def test_explicit_none_disables_the_file() -> None:
    assert resolve_config_path("none") == "none"


def test_explicit_directory_gets_its_own_error(tmp_path) -> None:
    with pytest.raises(ValueError, match="config path is a directory"):
        resolve_config_path(str(tmp_path))


def test_generated_template_is_owner_only(tmp_path) -> None:
    """The dev daemon's seed is a personal file under the repo
    root, 0600; the host setup tools write the same text 0644
    through their own seam."""
    path = tmp_path / "msksd.yaml"
    generate_template(str(path))
    assert path.stat().st_mode & 0o777 == 0o600


def test_generate_template_refuses_to_overwrite(tmp_path) -> None:
    path = str(tmp_path / "msksd.yaml")
    generate_template(path)
    with pytest.raises(FileExistsError):
        generate_template(path)


def test_template_mentions_docs_and_rule() -> None:
    body = render_template()
    assert "docs/config.md" in body
    assert "MSKSD_PORT -> port" in body
    assert "/etc/msks/msksd.yaml" in body
    for key in ("port:", "state_dir:", "egress_subnet:"):
        assert key in body
    # The template is valid YAML (every line commented -> empty doc),
    # so a daemon reading the setup tool's fresh file sees no key.
    assert parse_config_doc(body, DEFAULT_CONFIG_PATH) == {}
    # #1227: the sibling material files under msks too.
    assert "tls_cert: /etc/msks/tls.crt" in body
    assert "/etc/msksd" not in body


# --- parsing: key validation and scalar coercion ---


def test_file_overrides_translate_keys_to_env_vars(tmp_path) -> None:
    path = dump_config(tmp_path, {"port": 8660, "vmm_driver": "local"})
    assert file_env_overrides(path) == {
        "MSKSD_PORT": "8660",
        "MSKSD_VMM_DRIVER": "local",
    }


def test_native_scalars_keep_their_meaning(tmp_path) -> None:
    path = dump_config(
        tmp_path,
        {
            "port": 8661,
            "access_log": True,
            "event_poll_s": 0.5,
            "egress_enabled": False,
        },
    )
    layer = file_env_overrides(path)
    assert layer["MSKSD_PORT"] == "8661"
    assert layer["MSKSD_ACCESS_LOG"] == "true"
    assert layer["MSKSD_EVENT_POLL_S"] == "0.5"
    assert layer["MSKSD_EGRESS_ENABLED"] == "false"


def test_yaml11_bool_spellings_parse(tmp_path) -> None:
    """yes/on are booleans to PyYAML (YAML 1.1), so they keep their
    meaning; the single letters y/n are plain strings (documented)."""
    path = write_config(tmp_path, "access_log: yes\negress_enabled: off\n")
    layer = file_env_overrides(path)
    assert layer["MSKSD_ACCESS_LOG"] == "true"
    assert layer["MSKSD_EGRESS_ENABLED"] == "false"


def test_null_value_is_the_unset_form(tmp_path) -> None:
    path = write_config(tmp_path, "bootstrap_token:\n")
    assert file_env_overrides(path) == {}


def test_empty_file_is_env_only(tmp_path) -> None:
    assert file_env_overrides(write_config(tmp_path, "")) == {}


def test_unknown_key_rejected(tmp_path) -> None:
    path = write_config(tmp_path, "prot: 8660\n")
    with pytest.raises(ValueError, match="unknown config key 'prot'"):
        file_env_overrides(path)


def test_section_shaped_file_rejected(tmp_path) -> None:
    """The file is flat: a section-shaped file names an unknown key."""
    path = write_config(tmp_path, "server:\n  port: 8660\n")
    with pytest.raises(ValueError, match="unknown config key 'server'"):
        file_env_overrides(path)


def test_non_scalar_value_rejected(tmp_path) -> None:
    path = dump_config(tmp_path, {"host": ["a", "b"]})
    with pytest.raises(
        ValueError, match="must be a number, boolean, or string"
    ):
        file_env_overrides(path)


def test_non_string_key_rejected(tmp_path) -> None:
    path = dump_config(tmp_path, {1: "x"})
    with pytest.raises(ValueError, match="config keys must be strings, got 1"):
        file_env_overrides(path)


def test_complex_yaml_key_rejected_cleanly(tmp_path) -> None:
    """A list-typed mapping key is legal YAML but not a config key:
    it must be refused as a ValueError, never a TypeError escaping
    the guards (fresh-eyes review, second pass)."""
    path = write_config(tmp_path, "? [a, b]\n: 1\n")
    with pytest.raises(ValueError, match="config keys must be scalars"):
        file_env_overrides(path)


def test_duplicate_key_rejected(tmp_path) -> None:
    path = write_config(tmp_path, "port: 9001\nport: 9002\n")
    with pytest.raises(ValueError, match="duplicate config key 'port'"):
        file_env_overrides(path)


def test_kebab_spelling_is_the_same_key(tmp_path) -> None:
    """A hyphen and an underscore spell the same key (#332): the
    kebab spelling reaches the same setting the snake_case one
    does, both spellings on one file (distinct keys) and one at a
    time."""
    path = write_config(
        tmp_path, "egress-dns-upstream: 1.1.1.1\naccess_log: true\n"
    )
    layer = file_env_overrides(path)
    assert layer["MSKSD_EGRESS_DNS_UPSTREAM"] == "1.1.1.1"
    assert layer["MSKSD_ACCESS_LOG"] == "true"


def test_both_spellings_of_one_key_rejected(tmp_path) -> None:
    """Distinct YAML keys, one setting: the file fails at startup
    naming both spellings instead of one silently winning (#332)."""
    path = write_config(
        tmp_path,
        "egress_dns_upstream: 1.1.1.1\negress-dns-upstream: 8.8.8.8\n",
    )
    with pytest.raises(
        ValueError,
        match="already spelled 'egress_dns_upstream'",
    ):
        file_env_overrides(path)


def test_null_spelling_still_collides(tmp_path) -> None:
    """A null value is the unset form, but the spelling still
    counts: a null ``egress_subnet:`` plus a set ``egress-subnet:``
    is both spellings of one key, the same duplicate error (#332
    review)."""
    path = write_config(
        tmp_path, "egress_subnet:\negress-subnet: 10.9.0.0/16\n"
    )
    with pytest.raises(
        ValueError,
        match="already spelled 'egress_subnet'",
    ):
        file_env_overrides(path)


def test_unknown_kebab_key_rejected_with_snake_list(tmp_path) -> None:
    """An unknown key keeps its fail-fast error, and the valid-keys
    list stays snake_case — the canonical spelling (#332)."""
    path = write_config(tmp_path, "egress-dns-upstreem: 1.1.1.1\n")
    with pytest.raises(
        ValueError, match="unknown config key 'egress-dns-upstreem'"
    ):
        file_env_overrides(path)


def test_kebab_list_key_keeps_its_list(tmp_path) -> None:
    """The one list-valued key accepts its kebab spelling too — the
    entries arrive as the list, not stringified (#332)."""
    path = dump_config(tmp_path, {"llm-models": ["openai/gpt-4o"]})
    assert file_env_overrides(path) == {"MSKSD_LLM_MODELS": ["openai/gpt-4o"]}


def test_merge_keys_refused_with_their_own_message(tmp_path) -> None:
    """The file is flat and every key is spelled out, so ``<<:
    *anchor`` is refused by name (fresh-eyes review) — not by
    PyYAML's opaque tag error, and not as the anchor carrier's
    unknown-key error."""
    path = write_config(
        tmp_path, "base: &b\n  port: 9001\nhost: 0.0.0.0\n<<: *b\n"
    )
    with pytest.raises(ValueError, match=r"merge keys .<<. are not supported"):
        file_env_overrides(path)


def test_nonfinite_float_rejected_from_file(tmp_path) -> None:
    path = write_config(tmp_path, "event_poll_s: .nan\n")
    with pytest.raises(ValueError, match="MSKSD_EVENT_POLL_S"):
        load_settings(path)


def test_nonfinite_float_rejected_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_EGRESS_DNS_TIMEOUT_S", "inf")
    with pytest.raises(ValueError, match="MSKSD_EGRESS_DNS_TIMEOUT_S"):
        Settings.from_env()


def test_non_mapping_document_rejected(tmp_path) -> None:
    path = write_config(tmp_path, "- just\n- a list\n")
    with pytest.raises(ValueError, match="must be a mapping of keys"):
        file_env_overrides(path)


def test_invalid_yaml_rejected(tmp_path) -> None:
    path = write_config(tmp_path, "port: [unclosed\n")
    with pytest.raises(ValueError, match="invalid YAML"):
        file_env_overrides(path)


def test_missing_file_raises_oserror(tmp_path) -> None:
    with pytest.raises(OSError):
        file_env_overrides(str(tmp_path / "nope.yaml"))


# --- precedence: env > file > defaults ---


def test_file_overrides_defaults(tmp_path) -> None:
    path = dump_config(tmp_path, {"port": 9001})
    settings = load_settings(path)
    assert settings.server.port == 9001


def test_env_overrides_file(tmp_path) -> None:
    path = dump_config(tmp_path, {"port": 9001})
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MSKSD_PORT", "9002")
        settings = load_settings(path)
    assert settings.server.port == 9002


def test_empty_env_falls_through_to_file(tmp_path) -> None:
    path = dump_config(tmp_path, {"port": 9001})
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("MSKSD_PORT", "")
        settings = load_settings(path)
    assert settings.server.port == 9001


def test_unset_keys_keep_defaults(tmp_path) -> None:
    path = dump_config(tmp_path, {"port": 9001})
    settings = load_settings(path)
    assert settings.server.host == "127.0.0.1"
    assert settings.vmm.driver == "local"


def test_state_dir_feeds_the_server_db_path(tmp_path) -> None:
    path = dump_config(tmp_path, {"state_dir": "/var/lib/msksd"})
    settings = load_settings(path)
    assert str(settings.vmm.state_dir) == "/var/lib/msksd"
    assert str(settings.server.db_path) == "/var/lib/msksd/msks.db"


def test_none_reads_env_and_defaults_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_PORT", "9003")
    settings = load_settings("none")
    assert settings.server.port == 9003
    assert settings.server.host == "127.0.0.1"


def test_validation_errors_name_the_env_var(tmp_path) -> None:
    path = dump_config(tmp_path, {"vmm_driver": "firecracker"})
    with pytest.raises(ValueError, match="MSKSD_VMM_DRIVER"):
        load_settings(path)


def test_layered_env_lookup_order(monkeypatch: pytest.MonkeyPatch) -> None:
    layered = LayeredEnv({"MSKSD_PORT": "1", "MSKSD_HOST": "h"})
    monkeypatch.setenv("MSKSD_PORT", "2")
    assert layered["MSKSD_PORT"] == "2"  # env wins
    assert layered["MSKSD_HOST"] == "h"  # file applies
    assert layered.get("MSKSD_ABSENT") is None
    monkeypatch.setenv("MSKSD_PORT", "")
    assert layered["MSKSD_PORT"] == "1"  # empty env is the unset form


def test_layered_env_iterates_and_measures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    layered = LayeredEnv(
        {"MSKSD_PORT": "1", "MSKSD_HOST": "h", "MSKSD_BOOTSTRAP_TOKEN": ""}
    )
    monkeypatch.setenv("MSKSD_PORT", "2")
    monkeypatch.setenv("MSKSD_TLS_CERT", "/c.pem")
    monkeypatch.setenv("MSKSD_EVENT_POLL_S", "")  # empty: falls through
    # Iteration mirrors lookup: truthy env entries plus every file
    # key, with empty-string env entries never shadowing the file.
    expected = {name for name, value in os.environ.items() if value} | {
        "MSKSD_HOST",
        "MSKSD_PORT",
        "MSKSD_TLS_CERT",
        "MSKSD_BOOTSTRAP_TOKEN",
    }
    assert set(layered) == expected
    assert len(layered) == len(expected)
    assert layered["MSKSD_BOOTSTRAP_TOKEN"] == ""  # file's empty unset form


# (key, yaml value, attribute path, expected) — one row per config
# key, pinning the whole derived table end-to-end: the value written
# to the file must appear on the loaded settings field.
KEY_CASES = [
    ("vmm_driver", "local", "vmm.driver", "local"),
    ("cloud_hypervisor", "/ch", "vmm.cloud_hypervisor", "/ch"),
    ("nested", True, "vmm.nested", True),
    ("state_dir", "/st", "vmm.state_dir", "/st"),
    ("socket_wait_timeout_s", 11.0, "vmm.socket_wait_timeout_s", 11.0),
    ("request_timeout_s", 6.0, "vmm.request_timeout_s", 6.0),
    ("shutdown_timeout_s", 21.0, "vmm.shutdown_timeout_s", 21.0),
    ("console_wait_timeout_s", 16.0, "vmm.console_wait_timeout_s", 16.0),
    ("forward_wait_timeout_s", 5.5, "vmm.forward_wait_timeout_s", 5.5),
    ("console_stall_timeout_s", 31.0, "vmm.console_stall_timeout_s", 31.0),
    ("move_wait_timeout_s", 7.5, "vmm.move_wait_timeout_s", 7.5),
    ("default_image", "/img.tar", "vmm.default_image", "/img.tar"),
    (
        "seed_images",
        ["/a.tar", "/b.tar"],
        "vmm.seed_images",
        ("/a.tar", "/b.tar"),
    ),
    ("qemu_img", "/qi", "vmm.qemu_img", "/qi"),
    ("mkfs_ext4", "/mkfs", "vmm.mkfs_ext4", "/mkfs"),
    ("mkisofs", "/mkisofs", "vmm.mkisofs", "/mkisofs"),
    ("host_name", "host-a", "vmm.host_name", "host-a"),
    ("root_mib", 4096, "vmm.root_mib", 4096),
    ("home_mib", 512, "vmm.home_mib", 512),
    ("storage_warn_pct", 80, "vmm.storage_warn_pct", 80),
    ("storage_floor_mib", 256, "vmm.storage_floor_mib", 256),
    ("resize2fs", "/r2fs", "vmm.resize2fs", "/r2fs"),
    ("e2fsck", "/fsck", "vmm.e2fsck", "/fsck"),
    ("host", "0.0.0.0", "server.host", "0.0.0.0"),
    ("port", 9000, "server.port", 9000),
    ("socket", "/custom/msksd.sock", "server.socket", "/custom/msksd.sock"),
    ("socket_group", "msks", "server.socket_group", "msks"),
    ("tls_cert", "/c.pem", "server.tls_cert", "/c.pem"),
    ("tls_key", "/k.pem", "server.tls_key", "/k.pem"),
    ("event_poll_s", 2.5, "server.event_poll_s", 2.5),
    ("bootstrap_token", "tok", "server.bootstrap_token", "tok"),
    ("access_log", True, "server.access_log", True),
    ("llm_port", 8771, "llm.port", 8771),
    (
        "llm_models",
        "openai/gpt-4o:https://api.openai.com/v1:sk-x",
        "llm.models",
        ("openai/gpt-4o:https://api.openai.com/v1:sk-x",),
    ),
    ("llm_api_key", "sk-y", "llm.api_key", "sk-y"),
    (
        "virtiofsd",
        "/usr/local/bin/virtiofsd",
        "vmm.virtiofsd",
        "/usr/local/bin/virtiofsd",
    ),
    # #1088: the helper's name stays raw at load — the spawn
    # resolves it (PATH names, the wheel's bundled binary, the
    # install location) when a cross-owner share needs it.
    (
        "virtiofsd_as",
        "msks-virtiofsd-as",
        "vmm.virtiofsd_as",
        "msks-virtiofsd-as",
    ),
    (
        "mount_host_mode",
        "prefix",
        "mounts",
        MountSettings(host_mode="prefix"),
    ),
    (
        "mount_host_roots",
        ["/Users/p", "/Users/q"],
        "mounts",
        MountSettings(host_roots=("/Users/p", "/Users/q")),
    ),
    ("egress_enabled", True, "net.enabled", True),
    ("egress_subnet", "10.9.0.0/16", "net.pool", "10.9.0.0/16"),
    ("egress_uplink", "enp1s0", "net.uplink", "enp1s0"),
    ("egress_dns_upstream", "1.1.1.1", "net.dns_upstream", "1.1.1.1"),
    ("ip_tool", "/ipt", "net.ip_tool", "/ipt"),
    ("nft_tool", "/nftt", "net.nft_tool", "/nftt"),
    ("egress_lease_s", 120, "net.lease_s", 120),
    ("egress_dns_timeout_s", 4.5, "net.dns_timeout_s", 4.5),
    ("egress_mode", "interactive", "net.egress_mode", "interactive"),
    (
        "egress_consent_timeout_s",
        90.0,
        "net.consent_timeout_s",
        90.0,
    ),
    (
        "egress_consent_rate_limit",
        4,
        "net.consent_rate_limit",
        4,
    ),
    (
        "egress_consent_retention_days",
        7,
        "net.consent_retention_days",
        7,
    ),
    ("egress_consent_row_cap", 50, "net.consent_row_cap", 50),
    ("egress_queue_base", 2048, "net.queue_base", 2048),
    ("conntrack_tool", "/ct", "net.conntrack_tool", "/ct"),
    ("interceptor_port", 9443, "net.interceptor_port", 9443),
    ("probe_port", 9444, "net.probe_port", 9444),
    ("audit_hmac_key", "k1", "server.audit_hmac_key", "k1"),
    ("image_import_max_mib", 4096, "vmm.image_import_max_mib", 4096),
    (
        "image_import_timeout_s",
        60.0,
        "vmm.image_import_timeout_s",
        60.0,
    ),
    (
        "secret_store_unlock_timeout_s",
        60.0,
        "secret_store.unlock_timeout_s",
        60.0,
    ),
]


def test_config_table_fully_covered_by_cases() -> None:
    """Drift guard: every table key has a case, and no case is spare."""
    assert set(CONFIG_ENV_VARS) == {key for key, *_ in KEY_CASES}


def test_every_key_reaches_its_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Every config key lands on its settings field when set in a file."""
    for var in ("MSKSD_PORT", "MSKSD_STATE_DIR"):
        monkeypatch.delenv(var, raising=False)
    for key, value, attr, expected in KEY_CASES:
        path = dump_config(tmp_path, {key: value})
        settings = load_settings(path)
        got = settings
        for part in attr.split("."):
            got = getattr(got, part)
        # Stringified: the loaders coerce to typed values (int, bool,
        # Path, IPv4Network), and a parse failure raises before this.
        assert str(got) == str(expected), f"{key} did not reach {attr}"


def test_kebab_spelling_reaches_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The kebab spelling loads end-to-end: the file's
    ``socket-wait-timeout-s`` lands on the same field
    ``socket_wait_timeout_s`` does (#332)."""
    for var in ("MSKSD_SOCKET_WAIT_TIMEOUT_S",):
        monkeypatch.delenv(var, raising=False)
    settings = load_settings(
        dump_config(tmp_path, {"socket-wait-timeout-s": 13.0})
    )
    assert settings.vmm.socket_wait_timeout_s == 13.0


# --- SIGHUP reload ---


def app_with_file(tmp_path, doc) -> App:
    """The app over one config file, for the reload tests."""
    return build_app(load_settings(dump_config(tmp_path, doc)))


def test_reload_swaps_live_settings(tmp_path) -> None:
    app = app_with_file(tmp_path, {"port": 9001})
    write_config(tmp_path, "port: 9004\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.port == 9004


def test_reload_reads_kebab_spelling(tmp_path) -> None:
    """The reload path parses through the same key walk, so the
    kebab spelling applies on SIGHUP too (#332)."""
    app = app_with_file(tmp_path, {"port": 9001})
    write_config(tmp_path, "port: 9004\negress-mode: interactive\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.port == 9004
    assert app.state.settings.net.egress_mode == "interactive"


def test_reload_refuses_invalid_config(tmp_path, capsys) -> None:
    app = app_with_file(tmp_path, {"port": 9001})
    write_config(tmp_path, "prot: 9004\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.port == 9001
    assert "reload refused" in capsys.readouterr().err


def test_reload_reads_a_deleted_default_file_as_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys, caplog
) -> None:
    """#1227: the default-path file is optional, so a file deleted
    since startup reads as no file on SIGHUP: the reload applies
    environment variables and defaults, nothing regenerates the
    file, and a warning names the absent file (a reload that drops
    file-set values never passes in silence)."""
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(cfg))
    cfg.mkdir()
    (cfg / "msksd.yaml").write_text("port: 9021\n")
    monkeypatch.delenv("MSKSD_PORT", raising=False)
    app = app_with_file(tmp_path, {"port": 9001})
    main_mod.reload_settings(app, None)
    assert app.state.settings.server.port == 9021
    assert "is absent" not in caplog.text
    (cfg / "msksd.yaml").unlink()
    main_mod.reload_settings(app, None)
    assert app.state.settings.server.port == Settings().server.port
    assert not (cfg / "msksd.yaml").exists()
    assert capsys.readouterr().err == ""
    assert "is absent; settings come from MSKSD_* variables" in caplog.text
    assert str(cfg / "msksd.yaml") in caplog.text


def test_absent_config_notice_stays_silent_for_an_explicit_path(
    tmp_path, caplog
) -> None:
    """An explicit --config path never draws the absent-file
    notice: a missing one is the startup error, not a warning."""
    main_mod.absent_config_notice(str(tmp_path / "nope.yaml"))
    assert "is absent" not in caplog.text


def test_reload_reads_present_default_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """SIGHUP with the default-path file present re-reads it."""
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("MSKSD_CONFIG_DIR", str(cfg))
    cfg.mkdir()
    (cfg / "msksd.yaml").write_text("port: 9021\n")
    app = app_with_file(tmp_path, {"port": 9001})
    (cfg / "msksd.yaml").write_text("port: 9022\n")
    main_mod.reload_settings(app, None)
    assert app.state.settings.server.port == 9022


def test_reload_keeps_generated_tls(tmp_path) -> None:
    app = app_with_file(tmp_path, {"port": 9001})
    app.state.settings.server.tls_cert = "/generated/c.pem"
    app.state.settings.server.tls_key = "/generated/k.pem"
    write_config(tmp_path, "port: 9004\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.tls_cert == "/generated/c.pem"
    assert app.state.settings.server.tls_key == "/generated/k.pem"


def test_reload_latches_the_state_dir(tmp_path) -> None:
    """A reload that moves state_dir changes nothing: the engine is
    open on the old path and the local driver resolves workspace
    artifacts from it live — moving it mid-run would orphan running
    workspaces (fresh-eyes review, third pass)."""
    app = app_with_file(tmp_path, {"port": 9001})
    startup_dir = app.state.settings.vmm.state_dir
    write_config(tmp_path, "port: 9004\nstate_dir: /moved\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.port == 9004  # the live swap held
    assert app.state.settings.vmm.state_dir == startup_dir
    assert app.state.settings.server.db_path.parent == startup_dir


def test_reload_keeps_operator_tls(tmp_path) -> None:
    app = app_with_file(
        tmp_path,
        {"port": 9001, "tls_cert": "/op/c.pem", "tls_key": "/op/k.pem"},
    )
    write_config(tmp_path, "port: 9004\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.tls_cert == "/op/c.pem"


def test_reload_with_half_configured_tls_keeps_startup_values(
    tmp_path,
) -> None:
    """A reload that names only one side of the pair keeps the other
    startup value — the listener runs on the pair it booted with."""
    app = app_with_file(tmp_path, {"port": 9001})
    app.state.settings.server.tls_cert = "/generated/c.pem"
    app.state.settings.server.tls_key = "/generated/k.pem"
    write_config(tmp_path, "tls_cert: /other/c.pem\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.tls_cert == "/other/c.pem"
    assert app.state.settings.server.tls_key == "/generated/k.pem"

    app = app_with_file(tmp_path, {"port": 9001})
    app.state.settings.server.tls_cert = "/generated/c.pem"
    app.state.settings.server.tls_key = "/generated/k.pem"
    write_config(tmp_path, "tls_key: /other/k.pem\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.tls_cert == "/generated/c.pem"
    assert app.state.settings.server.tls_key == "/other/k.pem"


def test_reload_survives_a_complex_yaml_key(tmp_path, capsys) -> None:
    """The refusing path keeps its contract even on input the YAML
    loader itself chokes on structurally (no TypeError escape)."""
    app = app_with_file(tmp_path, {"port": 9001})
    write_config(tmp_path, "? [a, b]\n: 1\n")
    main_mod.reload_settings(app, str(tmp_path / "msksd.yaml"))
    assert app.state.settings.server.port == 9001
    assert "reload refused" in capsys.readouterr().err


def test_install_sighup_reload_wires_the_handler(tmp_path) -> None:
    previous = signal.getsignal(signal.SIGHUP)
    try:
        app = app_with_file(tmp_path, {"port": 9001})
        main_mod.install_sighup_reload(app, str(tmp_path / "msksd.yaml"))
        write_config(tmp_path, "port: 9005\n")
        signal.raise_signal(signal.SIGHUP)
        assert app.state.settings.server.port == 9005
    finally:
        signal.signal(signal.SIGHUP, previous)


# --- main() wiring ---


def test_main_reads_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MSKSD_STATE_DIR", str(tmp_path / "state"))
    previous = signal.getsignal(signal.SIGHUP)
    try:
        seen = {}
        monkeypatch.setattr(
            main_mod,
            "serve",
            lambda app, no_tls: seen.update(
                port=app.state.settings.server.port
            ),
        )
        config = dump_config(tmp_path, {"port": 9010})
        assert main_mod.main(["--config", config]) == 0
        assert seen == {"port": 9010}
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_main_half_configured_tls_fails_clean(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """A file naming only one side of the TLS pair exits 2 with the
    one-line pair error, not a traceback from inside serve."""
    served = []
    monkeypatch.setattr(
        main_mod, "serve", lambda app, no_tls: served.append(1)
    )
    config = dump_config(tmp_path, {"tls_cert": "/c.pem"})
    assert main_mod.main(["--config", config]) == 2
    assert served == []
    assert "must be set together" in capsys.readouterr().err


def test_main_tls_pre_flight_runs_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """main's arm_tls pre-flight + serve's resolution print the CA
    fingerprint at most once (idempotence pinned, fresh-eyes review)."""
    monkeypatch.setenv("MSKSD_STATE_DIR", str(tmp_path / "state"))
    previous = signal.getsignal(signal.SIGHUP)
    try:
        monkeypatch.setattr(main_mod, "run_forever", lambda app: None)
        config = dump_config(tmp_path, {"port": 9011})
        assert main_mod.main(["--config", config]) == 0
        err = capsys.readouterr().err
        assert err.count("CA fingerprint") == 1
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_main_missing_config_fails_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    served = []
    monkeypatch.setattr(
        main_mod, "serve", lambda app, no_tls: served.append(1)
    )
    assert main_mod.main(["--config", str(tmp_path / "nope.yaml")]) == 2
    assert served == []
    assert "config file not found" in capsys.readouterr().err


def test_main_invalid_config_fails_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    served = []
    monkeypatch.setattr(
        main_mod, "serve", lambda app, no_tls: served.append(1)
    )
    path = write_config(tmp_path, "vmm_driver: firecracker\n")
    assert main_mod.main(["--config", path]) == 2
    assert served == []
    assert "MSKSD_VMM_DRIVER" in capsys.readouterr().err


def test_settings_from_env_still_reads_plain_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_PORT", "9006")
    assert Settings.from_env().server.port == 9006


def test_a_config_still_naming_the_agefile_store_is_refused(
    tmp_path: Path,
) -> None:
    """The blob store retired the agefile family (#514): a config
    that still names the root or the identity fails validation at
    load — the file's unknown key names itself, and a reload
    never swaps half of a vault that no longer exists."""
    import pytest
    from msks.config import key_layer

    (tmp_path / "msksd.yaml").write_text(
        f"secret_store_root: {tmp_path}/old-root\n",
    )
    doc = {"secret_store_root": str(tmp_path / "old-root")}
    with pytest.raises(Exception) as raised:
        key_layer(doc, str(tmp_path / "msksd.yaml"))
    assert "secret_store_root" in str(raised.value)


def test_llm_models_is_a_list_valued_key(tmp_path: Path) -> None:
    """The file's list form (#259, klangk's shape): entries are
    strings or LiteLLM-native dicts, and the settings carry them
    through; every non-list-valued key keeps the scalar-only rule."""
    config = tmp_path / "msksd.yaml"
    config.write_text(
        "llm_models:\n"
        "  - openai/gpt-4o::sk-1\n"
        "  - model_name: claude\n"
        "    litellm_params:\n"
        "      model: anthropic/claude-sonnet-4\n"
        "      api_key: sk-2\n"
    )
    settings = load_settings(str(config))
    string, entry = settings.llm.models
    assert string == "openai/gpt-4o::sk-1"
    # The dict entry: the LiteLLm-native shape rides through whole.
    assert isinstance(entry, dict)
    assert entry["litellm_params"]["api_key"] == "sk-2"


def test_seed_images_is_a_list_valued_key(tmp_path: Path) -> None:
    """The #448 seed list in the file's shape: path strings carry
    through; a non-string entry is a named error at load, and the
    environment's comma-separated form overrides the file."""
    config = tmp_path / "msksd.yaml"
    config.write_text("seed_images:\n  - /a.tar\n  - /b.tar\n")
    settings = load_settings(str(config))
    assert settings.vmm.seed_images == ("/a.tar", "/b.tar")

    config.write_text("seed_images:\n  - path: /a.tar\n")
    with pytest.raises(ValueError, match="MSKSD_SEED_IMAGES"):
        load_settings(str(config))

    config.write_text("seed_images:\n  - /kept.tar\n")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("MSKSD_SEED_IMAGES", "/env.tar")
    try:
        settings = load_settings(str(config))
        assert settings.vmm.seed_images == ("/env.tar",)
    finally:
        monkeypatch.undo()


def test_a_list_for_any_other_key_is_a_named_error(tmp_path: Path) -> None:
    config = tmp_path / "msksd.yaml"
    config.write_text("port:\n  - 1\n")
    with pytest.raises(ValueError, match="'port' must be a number"):
        load_settings(str(config))


def test_a_bad_list_entry_is_a_named_error(tmp_path: Path) -> None:
    config = tmp_path / "msksd.yaml"
    config.write_text("llm_models:\n  - 17\n")
    with pytest.raises(ValueError, match="entries must be strings"):
        load_settings(str(config))


def test_the_environment_overrides_the_file_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "msksd.yaml"
    config.write_text("llm_models:\n  - model_name: kept\n")
    monkeypatch.setenv("MSKSD_LLM_MODELS", "openai/x::sk-env")
    settings = load_settings(str(config))
    assert settings.llm.models == ("openai/x::sk-env",)


def test_main_names_a_refused_listener_bind(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys
) -> None:
    """A bind the kernel refused is one operator-shaped line and
    exit 2 (#555 review) — the same shape config and TLS failures
    take."""
    import signal

    monkeypatch.setenv("MSKSD_STATE_DIR", str(tmp_path / "state"))
    previous = signal.getsignal(signal.SIGHUP)
    try:
        monkeypatch.setattr(main_mod, "run_forever", raises_bind_refused())
        config = dump_config(tmp_path, {"port": 9013})
        assert main_mod.main(["--config", config]) == 2
        assert "permission denied" in capsys.readouterr().err
    finally:
        signal.signal(signal.SIGHUP, previous)


def raises_bind_refused():
    def run_forever(app) -> None:
        raise OSError(13, "permission denied binding /run/msks/msksd.sock")

    return run_forever


def test_an_empty_socket_export_disables_through_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """MSKSD_SOCKET="" keeps its meaning through the file layer
    (#555 review): the layered env treats empty as the unset form
    everywhere else, and the disable spelling must survive a
    config file that carries other keys."""
    monkeypatch.setenv("MSKSD_SOCKET", "")
    path = dump_config(tmp_path, {"port": 9015})
    settings = load_settings(path)
    assert settings.server.socket == ""


def test_the_socket_group_reads_env_and_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """MSKSD_SOCKET_GROUP names the access group the bound socket
    is handed to at startup (#1080); the file key socket_group
    carries the same value through the one derivation rule, and
    an empty export is the unset form (the group has no
    empty-string spelling — the socket path's disable is its
    own)."""
    monkeypatch.setenv("MSKSD_SOCKET_GROUP", "msks")
    assert Settings.from_env().server.socket_group == "msks"
    monkeypatch.setenv("MSKSD_SOCKET_GROUP", "")
    assert Settings.from_env().server.socket_group is None
    monkeypatch.delenv("MSKSD_SOCKET_GROUP")
    path = dump_config(tmp_path, {"socket_group": "msks"})
    assert load_settings(path).server.socket_group == "msks"


# --- the atomic replace (#1214, #1224) -----------------------------------


def test_write_atomic_replaces_a_standing_file(tmp_path: Path) -> None:
    """The client's in-place writer: the new text lands whole over
    the old, the tree is created owner-only when missing, the file
    is written 0600 like the rest of the config tree, and no
    temporary file is left behind."""
    from msks.configio import write_atomic

    path = tmp_path / "new" / "msks.yaml"
    write_atomic(str(path), "dictate_model: small\n")
    write_atomic(str(path), "dictate_model: base\n")
    assert path.read_text() == "dictate_model: base\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["msks.yaml"]


def test_write_atomic_leaves_no_debris_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that raises mid-way takes its temporary file with
    it and leaves the standing file whole."""
    from msks import configio

    path = tmp_path / "msks.yaml"
    path.write_text("old\n")

    class Torn(io.StringIO):
        def write(self, text: str) -> int:
            raise OSError("disk full")

    monkeypatch.setattr(configio.os, "fdopen", lambda fd, *a, **kw: Torn())
    with pytest.raises(OSError, match="disk full"):
        configio.write_atomic(str(path), "new\n")
    assert path.read_text() == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["msks.yaml"]


# --- the in-place key edit (#1224) ---------------------------------------


def test_write_atomic_writes_through_a_symlink(tmp_path: Path) -> None:
    """A file home-manager links into a writable tree (#1224): the
    link stays a link, the link's own file changes, and no
    temporary file is left in either tree."""
    from msks.configio import write_atomic

    real = tmp_path / "real" / "msks.yaml"
    real.parent.mkdir()
    real.write_text("url: https://old\n")
    link = tmp_path / "link" / "msks.yaml"
    link.parent.mkdir()
    link.symlink_to(real)
    write_atomic(str(link), "url: https://new\n")
    assert link.is_symlink()
    assert os.path.realpath(link) == str(real)
    assert real.read_text() == "url: https://new\n"
    assert [p.name for p in real.parent.iterdir()] == ["msks.yaml"]
    assert [p.name for p in link.parent.iterdir()] == ["msks.yaml"]


def test_write_atomic_refuses_a_link_into_a_read_only_tree(
    tmp_path: Path,
) -> None:
    """A link into a tree the user cannot write (the store's
    shape): the temporary file cannot land beside the target, the
    error carries the path, and the link and its file stand as
    they were (#1224)."""
    from msks.configio import write_atomic

    store = tmp_path / "store"
    store.mkdir()
    target = store / "msks.yaml"
    target.write_text("url: https://store\n")
    link = tmp_path / "msks.yaml"
    link.symlink_to(target)
    store.chmod(0o500)
    if os.getuid() == 0:  # root writes anything
        store.chmod(0o700)
        pytest.skip("root writes into a mode-500 directory")
    try:
        with pytest.raises(OSError) as refused:
            write_atomic(str(link), "url: https://new\n")
    finally:
        store.chmod(0o700)
    assert str(target) in str(refused.value)
    assert link.is_symlink()
    assert target.read_text() == "url: https://store\n"
    assert [p.name for p in store.iterdir()] == ["msks.yaml"]


HANDWRITTEN = (
    "# msks client configuration — generated on first run.\n"
    "url: https://h:1  # host\n"
    "\n"
    "# the aliases\n"
    "daemons:\n"
    "  lab:\n"
    "    url: https://lab:8660\n"
    "    token_file: /t\n"
    "\n"
    "dictate-model: |\n"
    "  first\n"
    "\n"
    "  second\n"
    "# trailing comment\n"
    "token_file: /etc/msks/token\n"
)


def test_set_scalars_edits_the_keys_and_leaves_the_rest_byte_for_byte() -> (
    None
):
    """The merge (#1224): a hyphen-spelled key is rewritten in its
    own spelling, an absent key appends, a block scalar is
    replaced whole, a deleted key takes its block and leaves the
    separator blank, and every other byte — comments, the alias
    block, the order — stands as written. The result loads."""
    from msks.client.validate import parse_config_doc
    from msks.configio import set_scalars

    out = set_scalars(
        HANDWRITTEN,
        {
            "dictate_model": "msks: a #b",
            "dictate_prompt": "one\ntwo\n\nfour",
            "token_file": None,
        },
    )
    assert out == (
        "# msks client configuration — generated on first run.\n"
        "url: https://h:1  # host\n"
        "\n"
        "# the aliases\n"
        "daemons:\n"
        "  lab:\n"
        "    url: https://lab:8660\n"
        "    token_file: /t\n"
        "\n"
        "dictate-model: 'msks: a #b'\n"
        "# trailing comment\n"
        'dictate_prompt: "one\\ntwo\\n\\nfour"\n'
    )
    assert parse_config_doc(out, "msks.yaml") == {
        "url": "https://h:1",
        "daemons": {"lab": {"url": "https://lab:8660", "token_file": "/t"}},
        "dictate_model": "msks: a #b",
        "dictate_prompt": "one\ntwo\n\nfour",
    }


def test_set_scalars_appends_after_a_last_line_without_a_newline() -> None:
    from msks.configio import set_scalars

    assert set_scalars("url: x", {"dictate_model": "small"}) == (
        "url: x\ndictate_model: small\n"
    )
    assert (
        set_scalars("", {"dictate_model": "small"}) == "dictate_model: small\n"
    )
    assert set_scalars("# only a comment\n", {"dictate_model": "small"}) == (
        "# only a comment\ndictate_model: small\n"
    )


def test_set_scalars_deletes_a_key_and_its_block() -> None:
    from msks.configio import set_scalars

    assert set_scalars(
        "a: 1\ndictate_model: |\n  x\n\n  y\n\nb: 2\n", {"dictate_model": ""}
    ) == ("a: 1\n\nb: 2\n")
    # A key the file does not carry: a delete is a no-op.
    assert set_scalars("a: 1\n", {"dictate_model": None}) == "a: 1\n"
    # The last key: its block goes, the trailing newline stays.
    assert (
        set_scalars("a: 1\ndictate_model: small\n", {"dictate_model": None})
        == "a: 1\n"
    )


def test_set_scalars_bounds_a_block_at_the_files_end() -> None:
    """A block scalar that runs to the last line with no trailing
    newline is the key's block; a key before trailing blank lines
    ends at the first of them (#1224)."""
    from msks.configio import set_scalars

    assert set_scalars("dictate_prompt: |\n  x", {"dictate_prompt": "y"}) == (
        "dictate_prompt: y"
    )
    assert set_scalars(
        "a: 1\n\ndictate_model: x\n\n\n", {"dictate_model": None}
    ) == ("a: 1\n\n\n\n")


def test_set_scalars_refuses_a_non_string_and_keeps_non_ascii() -> None:
    """The merge edits string keys only (#1224): a list is refused by
    name, and a non-ASCII value is written as written, not as
    escapes — the prompt is where other languages land."""
    from msks.configio import set_scalars

    with pytest.raises(ValueError, match="'dictate_prompt' must be a string"):
        set_scalars("url: x\n", {"dictate_prompt": ["msks", "devenv"]})
    out = set_scalars("", {"dictate_prompt": "msks,añé, 日本語"})
    assert out == "dictate_prompt: msks,añé, 日本語\n"


def test_set_scalars_quotes_what_yaml_needs() -> None:
    """The plain form when the dump keeps one line, whatever quoting
    that needs; a blank and None both delete."""
    from msks.configio import set_scalars

    out = set_scalars("", {"dictate_prompt": "yes", "dictate_model": "small"})
    assert out == "dictate_prompt: 'yes'\ndictate_model: small\n"


# --- the in-place alias merge (#1226) ------------------------------------


def test_set_daemon_edits_one_alias_and_leaves_the_rest_byte_for_byte() -> (
    None
):
    """:func:`msks.configio.set_daemon` rewrites one alias's block in
    place — the comments above it and the next alias stay, the inner
    comment goes with the block it sat in — and the loader reads the
    result."""
    from msks.client.validate import parse_config_doc
    from msks.configio import set_daemon

    text = (
        "url: x\n"
        "\n"
        "daemons:\n"
        "  # the lab\n"
        "  lab:\n"
        "    url: old\n"
        "    # inner comment\n"
        "    token_file: t\n"
        "  # the farm\n"
        "  farm:\n"
        "    url: f\n"
    )
    out = set_daemon(text, "lab", {"url": "new", "cafile": "~/ca.pem"})
    assert out == (
        "url: x\n"
        "\n"
        "daemons:\n"
        "  # the lab\n"
        "  lab:\n"
        "    url: new\n"
        "    cafile: ~/ca.pem\n"
        "  # the farm\n"
        "  farm:\n"
        "    url: f\n"
    )
    assert parse_config_doc(out, "p")["daemons"]["lab"] == {
        "url": "new",
        "cafile": "~/ca.pem",
    }


def test_set_daemon_joins_a_block_and_opens_an_empty_one() -> None:
    """An alias the block lacks joins at the block's end, before the
    blank line that parts it from the next key; a ``daemons:`` line
    with an inline value is opened up; a file without the block
    gains one at its end, after the scalar keys."""
    from msks.configio import set_daemon, set_scalars

    entry = {"socket": "/run/s.sock"}
    assert set_daemon(
        "url: x\n\ndaemons:\n  lab:\n    url: u\n\nactive_daemon: lab\n",
        "dev",
        entry,
    ) == (
        "url: x\n"
        "\n"
        "daemons:\n"
        "  lab:\n"
        "    url: u\n"
        "  dev:\n"
        "    socket: /run/s.sock\n"
        "\n"
        "active_daemon: lab\n"
    )
    assert set_daemon("url: x\n\ndaemons: {}\n", "dev", entry) == (
        "url: x\n\ndaemons:\n  dev:\n    socket: /run/s.sock\n"
    )
    assert set_daemon("url: x\n\ndaemons:\n", "dev", entry) == (
        "url: x\n\ndaemons:\n  dev:\n    socket: /run/s.sock\n"
    )
    assert set_daemon(
        set_scalars("url: x\n", {"active_daemon": "dev"}), "dev", entry
    ) == (
        "url: x\nactive_daemon: dev\n"
        "daemons:\n  dev:\n    socket: /run/s.sock\n"
    )
    # A last line without its newline, a block at the file's end.
    assert set_daemon("daemons:\n  lab:\n    url: u", "dev", entry) == (
        "daemons:\n  lab:\n    url: u\n  dev:\n    socket: /run/s.sock"
    )


def test_set_daemon_removes_an_alias_and_leaves_the_comments() -> None:
    """``None`` deletes the alias's block — the comment at its own
    indent before the next alias stays with the file — and is a
    no-op when neither the alias nor the block stands."""
    from msks.configio import set_daemon

    text = (
        "daemons:\n  # the lab\n  lab:\n    url: u\n"
        "  # the farm\n  farm:\n    url: f\n"
    )
    assert set_daemon(text, "lab", None) == (
        "daemons:\n  # the lab\n  # the farm\n  farm:\n    url: f\n"
    )
    assert set_daemon(text, "gone", None) == text
    assert set_daemon("url: x\n", "lab", None) == "url: x\n"


def test_set_daemon_quotes_names_and_values_and_refuses_non_scalars() -> None:
    """An alias spelled with a colon gets quoted, a value that needs
    quoting gets it, an empty entry renders as the empty mapping
    (the loader's "needs a url or a socket" names it), and a
    non-string value is refused by name before any edit."""
    from msks.configio import set_daemon

    out = set_daemon(
        "", "a: b", {"url": "https://x:1", "expected_image": "yes"}
    )
    assert out == (
        "daemons:\n"
        "  'a: b':\n"
        "    url: https://x:1\n"
        "    expected_image: 'yes'\n"
    )
    assert set_daemon("", "blank", {}) == "daemons:\n  blank: {}\n"
    with pytest.raises(
        ValueError, match="daemon 'lab' key 'url' must be a string"
    ):
        set_daemon("", "lab", {"url": ["https://x"]})
    with pytest.raises(
        ValueError, match="key 'url' must be a string, got int"
    ):
        set_daemon("", "lab", {"url": 1})


def test_set_scalars_writes_an_int_bare() -> None:
    """A whole number (#1226) lands bare — the port's native form —
    where the digit string lands quoted; a bool is refused."""
    from msks.configio import set_scalars

    assert (
        set_scalars("", {"screenshot_port": 8662}) == "screenshot_port: 8662\n"
    )
    assert set_scalars("", {"screenshot_port": "8662"}) == (
        "screenshot_port: '8662'\n"
    )
    with pytest.raises(ValueError, match="must be a string, an int, or None"):
        set_scalars("", {"screenshot_port": True})


def test_set_daemon_reads_a_blank_line_and_a_quoted_alias() -> None:
    """The block's shapes the operator may write (#1226): a blank line
    right under ``daemons:`` before the first entry, and an alias
    spelled with quotes — both read, the quotes stripped, the entry
    replaced under the spelled name."""
    from msks.configio import set_daemon

    text = "daemons:\n\n  'a b':\n    url: old\n"
    assert set_daemon(text, "a b", {"socket": "/s"}) == (
        "daemons:\n\n  a b:\n    socket: /s\n"
    )
    # The last entry gone, the bare key goes with it (a null daemons
    # is a refusal); the blank line under it stays.
    assert set_daemon(text, "a b", None) == "\n"


def test_set_daemon_drops_the_key_with_its_last_entry_and_refuses_inline() -> (
    None
):
    """The block's end shapes (#1226): removing the last alias drops
    the ``daemons:`` line so the file loads (the comments under it
    stay), a line with an empty inline value opens up and loses its
    comment, a bare line with a comment keeps it, and a line
    carrying its entries inline is refused."""
    from msks.client.validate import parse_config_doc
    from msks.configio import set_daemon

    text = (
        "url: x\n\ndaemons:\n  # the lab\n  lab:\n    url: u\n"
        "\ncache_dir: /c\n"
    )
    out = set_daemon(text, "lab", None)
    assert out == "url: x\n\n  # the lab\n\ncache_dir: /c\n"
    assert parse_config_doc(out, "p") == {"url": "x", "cache_dir": "/c"}
    assert set_daemon(
        "daemons: {}  # none yet\n", "dev", {"socket": "/s"}
    ) == ("daemons:\n  dev:\n    socket: /s\n")
    assert set_daemon("daemons:  # my daemons\n", "dev", {"socket": "/s"}) == (
        "daemons:  # my daemons\n  dev:\n    socket: /s\n"
    )
    with pytest.raises(ValueError, match="carries its entries inline"):
        set_daemon(
            "daemons: {lab: {url: https://x}}\n", "dev", {"socket": "/s"}
        )


def test_set_daemon_leaves_an_untouched_block_alone_on_a_removal() -> None:
    """A removal the block does not carry (#1226 review) is a no-op:
    a ``daemons: {}`` line stays the valid empty mapping it was —
    never opened up bare, which the loader would refuse as null —
    and an inline block is left alone too (a set over it refuses)."""
    from msks.client.validate import parse_config_doc
    from msks.configio import set_daemon

    assert set_daemon("url: x\ndaemons: {}\n", "host", None) == (
        "url: x\ndaemons: {}\n"
    )
    assert parse_config_doc("url: x\ndaemons: {}\n", "p") == {
        "url": "x",
        "daemons": {},
    }
    inline = "daemons: {lab: {url: https://x}}\n"
    assert set_daemon(inline, "host", None) == inline
    assert set_daemon("daemons: {}\n", "dev", {"socket": "/s"}) == (
        "daemons:\n  dev:\n    socket: /s\n"
    )


# --- the listener off-switches (#799) -------------------------------------


def test_an_empty_host_in_the_file_turns_tcp_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """host: \"\" is a real value, not the unset form: the daemon
    reads TCP off, the mirror of socket: \"\"."""
    monkeypatch.delenv("MSKSD_HOST", raising=False)
    path = dump_config(tmp_path, {"host": ""})
    assert load_settings(path).server.host == ""


def test_an_empty_host_in_the_environment_wins_over_the_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Precedence holds for the raw-empty form too: an exported
    MSKSD_HOST=\"\" beats the file's address."""
    path = dump_config(tmp_path, {"host": "127.0.0.1"})
    monkeypatch.setenv("MSKSD_HOST", "")
    assert load_settings(path).server.host == ""


def test_a_configured_host_still_wins_over_an_empty_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The raw-empty export is a real value only for MSKSD_HOST
    itself: a file address with an empty (unset-form) export of
    another variable applies unchanged."""
    monkeypatch.setenv("MSKSD_PORT", "")
    path = dump_config(tmp_path, {"host": "10.0.0.9"})
    settings = load_settings(path)
    assert settings.server.host == "10.0.0.9"
    assert settings.server.port == ServerSettings.port


def test_arm_tls_resolves_nothing_when_tcp_is_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """An empty host resolves no TLS material: no CA is generated
    for a listener that does not exist, and no material was
    configured to null."""
    from types import SimpleNamespace

    from msks.server.main import arm_tls

    state = tmp_path / "state"
    monkeypatch.setenv("MSKSD_STATE_DIR", str(state))
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    host="",
                    tls_cert=None,
                    tls_key=None,
                    db_path=state / "msks.db",
                )
            )
        )
    )
    arm_tls(app, no_tls=False)
    assert app.state.settings.server.tls_cert is None
    assert app.state.settings.server.tls_key is None
    assert not (state / "msks-ca.pem").exists()


def test_arm_tls_refuses_material_it_cannot_serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """TLS material with an empty host is contradictory — no
    listener exists to serve it — and refuses like the
    half-configured pair, not silently nulled."""
    from types import SimpleNamespace

    from msks.server.main import arm_tls

    state = tmp_path / "state"
    monkeypatch.setenv("MSKSD_STATE_DIR", str(state))
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    host="",
                    tls_cert="/c.pem",
                    tls_key=None,
                    db_path=state / "msks.db",
                )
            )
        )
    )
    with pytest.raises(ValueError, match="host is empty"):
        arm_tls(app, no_tls=False)


def test_arm_tls_no_tls_wins_over_configured_material(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """--no-tls is the operator's explicit word: the flag nulls
    configured material instead of refusing it (the empty-host
    path refuses, because a file naming both is a mistake the
    operator has not seen)."""
    from types import SimpleNamespace

    from msks.server.main import arm_tls

    state = tmp_path / "state"
    monkeypatch.setenv("MSKSD_STATE_DIR", str(state))
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    host="",
                    tls_cert="/c.pem",
                    tls_key="/k.pem",
                    db_path=state / "msks.db",
                )
            )
        )
    )
    arm_tls(app, no_tls=True)
    assert app.state.settings.server.tls_cert is None
    assert app.state.settings.server.tls_key is None


def test_arm_tls_refuses_a_lone_key_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The refusal's `or` holds for either half alone: a key with
    no cert is the same contradiction under an empty host."""
    from types import SimpleNamespace

    from msks.server.main import arm_tls

    state = tmp_path / "state"
    monkeypatch.setenv("MSKSD_STATE_DIR", str(state))
    app = SimpleNamespace(
        state=SimpleNamespace(
            settings=SimpleNamespace(
                server=SimpleNamespace(
                    host="",
                    tls_cert=None,
                    tls_key="/k.pem",
                    db_path=state / "msks.db",
                )
            )
        )
    )
    with pytest.raises(ValueError, match="host is empty"):
        arm_tls(app, no_tls=False)
