"""Settings loading: defaults, env overrides, validation."""

from pathlib import Path

import pytest
from msks.settings import (
    VIRTIOFSD_LOCATIONS,
    Settings,
    VmmSettings,
    resolve_virtiofsd,
)

from msks import settings as settings_module


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MSKSD_VMM_DRIVER",
        "MSKSD_SHUTDOWN_TIMEOUT_S",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert settings.vmm.driver == "local"


def test_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_VMM_DRIVER", "local")
    monkeypatch.setenv("MSKSD_SHUTDOWN_TIMEOUT_S", "3.5")
    monkeypatch.setenv("MSKSD_CONSOLE_STALL_TIMEOUT_S", "0")
    settings = Settings.from_env()
    assert settings.vmm.driver == "local"
    assert settings.vmm.shutdown_timeout_s == 3.5
    # Zero is the documented off switch for the stall close (#103).
    assert settings.vmm.console_stall_timeout_s == 0


def test_negative_forward_wait_timeout_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A negative dial deadline is a configuration error, not a
    fail-fast zero (#109)."""
    monkeypatch.setenv("MSKSD_FORWARD_WAIT_TIMEOUT_S", "-1")
    with pytest.raises(ValueError, match="MSKSD_FORWARD_WAIT_TIMEOUT_S"):
        Settings.from_env()


def test_negative_move_wait_timeout_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A negative move-wait bound is a configuration error (#80)."""
    monkeypatch.setenv("MSKSD_MOVE_WAIT_TIMEOUT_S", "-1")
    with pytest.raises(ValueError, match="MSKSD_MOVE_WAIT_TIMEOUT_S"):
        Settings.from_env()


def test_negative_stall_timeout_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A negative stall window would close healthy sessions (#103)."""
    monkeypatch.setenv("MSKSD_CONSOLE_STALL_TIMEOUT_S", "-1")
    with pytest.raises(ValueError, match="MSKSD_CONSOLE_STALL_TIMEOUT_S"):
        Settings.from_env()


def test_bootstrap_token_outside_the_grammar_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bootstrap token rides the ``Authorization`` header on
    the REST surface and the websocket handshake (#216): a
    plaintext with spaces or separators would seed a token that
    fails every websocket authentication, so loading refuses it
    with one line naming the variable."""
    monkeypatch.setenv("MSKSD_BOOTSTRAP_TOKEN", "has space")
    with pytest.raises(ValueError, match="MSKSD_BOOTSTRAP_TOKEN"):
        Settings.from_env()


def test_bootstrap_token_inside_the_grammar_loads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_BOOTSTRAP_TOKEN", "urlsafe-TOKEN_42")
    settings = Settings.from_env()
    assert settings.server.bootstrap_token == "urlsafe-TOKEN_42"


def test_invalid_driver_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_VMM_DRIVER", "firecracker")
    with pytest.raises(ValueError, match="MSKSD_VMM_DRIVER"):
        Settings.from_env()


def test_non_numeric_float_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_REQUEST_TIMEOUT_S", "soon")
    with pytest.raises(ValueError, match="MSKSD_REQUEST_TIMEOUT_S"):
        Settings.from_env()


def test_bad_port_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_PORT", "https")
    with pytest.raises(ValueError, match="MSKSD_PORT"):
        Settings.from_env()


def test_nonpositive_poll_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_EVENT_POLL_S", "0")
    with pytest.raises(ValueError, match="MSKSD_EVENT_POLL_S"):
        Settings.from_env()


def test_nonpositive_artifact_sizes_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Artifact sizes are positive integers (#14)."""
    monkeypatch.setenv("MSKSD_ROOT_MIB", "0")
    with pytest.raises(ValueError, match="MSKSD_ROOT_MIB"):
        Settings.from_env()
    monkeypatch.delenv("MSKSD_ROOT_MIB")
    monkeypatch.setenv("MSKSD_HOME_MIB", "-5")
    with pytest.raises(ValueError, match="MSKSD_HOME_MIB"):
        Settings.from_env()
    monkeypatch.delenv("MSKSD_HOME_MIB")


def test_access_log_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_ACCESS_LOG", "true")
    assert Settings.from_env().server.access_log is True


def test_net_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "MSKSD_EGRESS_ENABLED",
        "MSKSD_EGRESS_SUBNET",
        "MSKSD_EGRESS_UPLINK",
        "MSKSD_EGRESS_DNS_UPSTREAM",
        "MSKSD_EGRESS_LEASE_S",
        "MSKSD_EGRESS_DNS_TIMEOUT_S",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert settings.net.enabled is False
    assert str(settings.net.pool) == "172.31.0.0/16"
    assert settings.net.uplink == "eth0"
    assert settings.net.dns_upstream is None
    assert settings.net.lease_s == 3600
    assert settings.net.dns_timeout_s == 3.0


def test_net_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_EGRESS_ENABLED", "true")
    monkeypatch.setenv("MSKSD_EGRESS_SUBNET", "10.200.0.0/24")
    monkeypatch.setenv("MSKSD_EGRESS_UPLINK", "enp3s0")
    monkeypatch.setenv("MSKSD_EGRESS_DNS_UPSTREAM", "192.168.4.1")
    monkeypatch.setenv("MSKSD_EGRESS_LEASE_S", "600")
    monkeypatch.setenv("MSKSD_EGRESS_DNS_TIMEOUT_S", "1.5")
    settings = Settings.from_env()
    assert settings.net.enabled is True
    assert str(settings.net.pool) == "10.200.0.0/24"
    assert settings.net.uplink == "enp3s0"
    assert settings.net.dns_upstream == "192.168.4.1"
    assert settings.net.lease_s == 600
    assert settings.net.dns_timeout_s == 1.5


def test_net_subnet_must_be_an_ipv4_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_EGRESS_SUBNET", "banana")
    with pytest.raises(ValueError, match="MSKSD_EGRESS_SUBNET"):
        Settings.from_env()


def test_net_subnet_must_hold_a_slice(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_EGRESS_SUBNET", "10.0.0.0/31")
    with pytest.raises(ValueError, match="MSKSD_EGRESS_SUBNET"):
        Settings.from_env()


def test_net_lease_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_EGRESS_LEASE_S", "0")
    with pytest.raises(ValueError, match="MSKSD_EGRESS_LEASE_S"):
        Settings.from_env()


def test_net_dns_timeout_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_EGRESS_DNS_TIMEOUT_S", "0")
    with pytest.raises(ValueError, match="MSKSD_EGRESS_DNS_TIMEOUT_S"):
        Settings.from_env()


def test_mkisofs_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_MKISOFS", "/opt/tools/mkisofs")
    settings = Settings.from_env()
    assert settings.vmm.mkisofs == "/opt/tools/mkisofs"


def test_storage_threshold_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_STORAGE_WARN_PCT", "80")
    monkeypatch.setenv("MSKSD_STORAGE_FLOOR_MIB", "1024")
    settings = Settings.from_env()
    assert settings.vmm.storage_warn_pct == 80
    assert settings.vmm.storage_floor_mib == 1024


def test_storage_warn_pct_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_STORAGE_WARN_PCT", "100")
    with pytest.raises(ValueError, match="MSKSD_STORAGE_WARN_PCT"):
        Settings.from_env()


def test_storage_floor_mib_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MSKSD_STORAGE_FLOOR_MIB", "0")
    with pytest.raises(ValueError, match="MSKSD_STORAGE_FLOOR_MIB"):
        Settings.from_env()


def test_resize_tool_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_RESIZE2FS", "/opt/resize2fs")
    monkeypatch.setenv("MSKSD_E2FSCK", "/opt/e2fsck")
    settings = Settings.from_env()
    assert settings.vmm.resize2fs == "/opt/resize2fs"
    assert settings.vmm.e2fsck == "/opt/e2fsck"


# --- egress consent settings (#69) ------------------------------------


def test_consent_settings_defaults_and_env() -> None:
    from msks.settings import NetSettings

    default = NetSettings()
    assert default.egress_mode == "allow"
    assert default.consent_timeout_s == 120.0
    assert default.consent_rate_limit == 8
    assert default.consent_retention_days == 30
    assert default.consent_row_cap == 1000
    assert default.queue_base == 1024
    assert default.conntrack_tool == "conntrack"

    from msks.settings import Settings

    tuned = Settings.from_env(
        {
            "MSKSD_EGRESS_MODE": "interactive",
            "MSKSD_EGRESS_CONSENT_TIMEOUT_S": "45",
            "MSKSD_EGRESS_CONSENT_RATE_LIMIT": "0",
            "MSKSD_EGRESS_CONSENT_RETENTION_DAYS": "7",
            "MSKSD_EGRESS_CONSENT_ROW_CAP": "50",
            "MSKSD_EGRESS_QUEUE_BASE": "2048",
            "MSKSD_CONNTRACK_TOOL": "/usr/sbin/conntrack",
            "MSKSD_INTERCEPTOR_PORT": "9443",
            "MSKSD_PROBE_PORT": "9444",
            "MSKSD_AUDIT_HMAC_KEY": "k1",
        }
    )
    assert tuned.net.egress_mode == "interactive"
    assert tuned.net.consent_timeout_s == 45.0
    assert tuned.net.consent_rate_limit == 0  # the cap's off switch
    assert tuned.net.consent_retention_days == 7
    assert tuned.net.consent_row_cap == 50
    assert tuned.net.queue_base == 2048
    assert tuned.net.conntrack_tool == "/usr/sbin/conntrack"
    assert default.interceptor_port == 8643
    assert default.probe_port == 8644
    assert tuned.net.interceptor_port == 9443
    assert tuned.net.probe_port == 9444
    assert tuned.server.audit_hmac_key == "k1"


def test_consent_settings_name_bad_values() -> None:
    import pytest
    from msks.settings import Settings

    with pytest.raises(ValueError, match="MSKSD_EGRESS_MODE"):
        Settings.from_env({"MSKSD_EGRESS_MODE": "sloppy"})
    with pytest.raises(ValueError, match="MSKSD_EGRESS_CONSENT_TIMEOUT_S"):
        Settings.from_env({"MSKSD_EGRESS_CONSENT_TIMEOUT_S": "0"})


def test_image_import_settings_default_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The URL-import ceiling and deadline (#258): defaults hold,
    env overrides land, and non-positive values are named errors."""
    defaults = Settings.from_env()
    assert defaults.vmm.image_import_max_mib == 8192
    assert defaults.vmm.image_import_timeout_s == 600.0
    monkeypatch.setenv("MSKSD_IMAGE_IMPORT_MAX_MIB", "2048")
    monkeypatch.setenv("MSKSD_IMAGE_IMPORT_TIMEOUT_S", "30")
    settings = Settings.from_env()
    assert settings.vmm.image_import_max_mib == 2048
    assert settings.vmm.image_import_timeout_s == 30.0
    monkeypatch.setenv("MSKSD_IMAGE_IMPORT_MAX_MIB", "0")
    with pytest.raises(ValueError, match="MSKSD_IMAGE_IMPORT_MAX_MIB"):
        Settings.from_env()
    monkeypatch.setenv("MSKSD_IMAGE_IMPORT_MAX_MIB", "2048")
    monkeypatch.setenv("MSKSD_IMAGE_IMPORT_TIMEOUT_S", "-1")
    with pytest.raises(ValueError, match="MSKSD_IMAGE_IMPORT_TIMEOUT_S"):
        Settings.from_env()


def test_interceptor_port_must_be_a_tcp_port() -> None:
    import pytest
    from msks.settings import Settings

    with pytest.raises(ValueError, match="MSKSD_INTERCEPTOR_PORT"):
        Settings.from_env({"MSKSD_INTERCEPTOR_PORT": "0"})
    with pytest.raises(ValueError, match="MSKSD_INTERCEPTOR_PORT"):
        Settings.from_env({"MSKSD_INTERCEPTOR_PORT": "70000"})


def test_llm_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """The #259 group: the port, the comma-separated model list
    (blanks drop), and the optional default key."""
    monkeypatch.setenv("MSKSD_LLM_PORT", "9001")
    monkeypatch.setenv("MSKSD_LLM_MODELS", " a:b:c ,, d ")
    monkeypatch.setenv("MSKSD_LLM_API_KEY", "sk-def")
    settings = Settings.from_env()
    assert settings.llm.port == 9001
    assert settings.llm.models == ("a:b:c", "d")
    assert settings.llm.api_key == "sk-def"


def test_llm_port_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSKSD_LLM_PORT", "70000")
    with pytest.raises(ValueError, match="MSKSD_LLM_PORT"):
        Settings.from_env()
    monkeypatch.setenv("MSKSD_LLM_PORT", "0")
    with pytest.raises(ValueError, match="MSKSD_LLM_PORT"):
        Settings.from_env()


def test_llm_port_may_not_collide_with_the_interceptor_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One per-tap address, two services: equal ports are a named
    load-time refusal (#259 review), not an attach-time bind
    failure naming neither setting."""
    monkeypatch.setenv("MSKSD_LLM_MODELS", "*:http://up.stream/v1:k")
    monkeypatch.setenv("MSKSD_LLM_PORT", "8643")
    monkeypatch.setenv("MSKSD_INTERCEPTOR_PORT", "8643")
    with pytest.raises(ValueError, match="MSKSD_LLM_PORT"):
        Settings.from_env()
    # Unconfigured daemons may share the number: no LLM listener
    # ever binds it.
    monkeypatch.delenv("MSKSD_LLM_MODELS")
    assert Settings.from_env().llm.port == 8643


def test_probe_port_is_a_setting_with_a_named_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe service's own per-tap port (#532): defaults land,
    env overrides land, and a value outside the port range is a
    named error."""
    defaults = Settings.from_env()
    assert defaults.net.probe_port == 8644
    monkeypatch.setenv("MSKSD_PROBE_PORT", "9443")
    assert Settings.from_env().net.probe_port == 9443
    monkeypatch.setenv("MSKSD_PROBE_PORT", "0")
    with pytest.raises(ValueError, match="MSKSD_PROBE_PORT"):
        Settings.from_env()
    monkeypatch.setenv("MSKSD_PROBE_PORT", "70000")
    with pytest.raises(ValueError, match="MSKSD_PROBE_PORT"):
        Settings.from_env()


def test_probe_port_may_not_collide_with_a_per_tap_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe's per-tap port names the interceptor's or the
    configured LLM proxy's number: a named load-time refusal
    (#532), not an attach-time bind failure naming neither
    setting."""
    monkeypatch.setenv("MSKSD_PROBE_PORT", "8643")
    monkeypatch.setenv("MSKSD_INTERCEPTOR_PORT", "8643")
    with pytest.raises(ValueError, match="MSKSD_PROBE_PORT"):
        Settings.from_env()
    monkeypatch.setenv("MSKSD_INTERCEPTOR_PORT", "8644")
    monkeypatch.setenv("MSKSD_PROBE_PORT", "8644")
    with pytest.raises(ValueError, match="MSKSD_PROBE_PORT"):
        Settings.from_env()
    monkeypatch.setenv("MSKSD_PROBE_PORT", "8643")
    monkeypatch.setenv("MSKSD_LLM_MODELS", "*:http://up.stream/v1:k")
    monkeypatch.setenv("MSKSD_LLM_PORT", "8643")
    with pytest.raises(ValueError, match="MSKSD_LLM_PORT"):
        Settings.from_env()


def test_non_string_values_at_string_keys_fail_named() -> None:
    """The fail-named rule reaches the scalar keys: a list where a
    string belongs is a named error at load, never a leak into a
    string-typed field (the config grammar itself cannot spell
    it, so the guard is the defense)."""
    for name in ("MSKSD_PORT", "MSKSD_SOCKET", "MSKSD_HOST"):
        with pytest.raises(ValueError, match=f"{name} must be a string"):
            Settings.from_env({name: ["not-a-string"]})


def test_llm_models_accepts_the_file_list_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The config layer's list reaches the tuple as-is (klangk's
    dict entries); a bad entry type is a named error wherever it
    came from."""
    settings = Settings.from_env(
        {
            "MSKSD_LLM_MODELS": [
                "openai/x::sk-1",
                {"model_name": "y", "litellm_params": {}},
            ]
        }
    )
    assert settings.llm.models == (
        "openai/x::sk-1",
        {"model_name": "y", "litellm_params": {}},
    )
    with pytest.raises(ValueError, match="strings or mappings"):
        Settings.from_env({"MSKSD_LLM_MODELS": [17]})


def test_seed_images_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """The #448 seed list: comma-separated archive paths, blanks
    dropped, whitespace stripped."""
    monkeypatch.setenv("MSKSD_SEED_IMAGES", " /a.tar ,, /b.tar ")
    assert Settings.from_env().vmm.seed_images == ("/a.tar", "/b.tar")
    monkeypatch.delenv("MSKSD_SEED_IMAGES")
    assert Settings.from_env().vmm.seed_images == ()


def test_seed_images_accepts_the_file_list_form() -> None:
    """The config layer's list of path strings reaches the tuple;
    a non-string entry is a named error wherever it came from."""
    settings = Settings.from_env({"MSKSD_SEED_IMAGES": ["/a.tar", "/b.tar"]})
    assert settings.vmm.seed_images == ("/a.tar", "/b.tar")
    for bad in ([17], [{"path": "/a.tar"}]):
        with pytest.raises(ValueError, match="MSKSD_SEED_IMAGES"):
            Settings.from_env({"MSKSD_SEED_IMAGES": bad})


def test_dict_entry_shapes_fail_named_at_load() -> None:
    """The fail-at-load rule reaches inside dict entries (#259
    review): non-string keys, a null or scalar params block, and a
    missing model_name are named errors where the file is read —
    never unnamed exceptions at the first request."""
    bad_entries = [
        {17: "x"},
        {"model_name": "m", "litellm_params": None},
        {"model_name": "m", "params": "openai/s"},
        {"litellm_params": {"model": "openai/m"}},
        {"model_name": "m", "litellm_params": {7: "y"}},
    ]
    for entry in bad_entries:
        with pytest.raises(ValueError, match="MSKSD_LLM_MODELS"):
            Settings.from_env({"MSKSD_LLM_MODELS": [entry]})


def test_resolve_virtiofsd_passes_named_paths_through() -> None:
    """A value with a slash is the operator's own path (#643): it
    is used exactly as named, whatever PATH and the archive
    locations carry."""
    assert (
        resolve_virtiofsd(
            "/opt/virtiofsd", lambda n: "/usr/bin/x", lambda p: True
        )
        == "/opt/virtiofsd"
    )


def test_resolve_virtiofsd_prefers_path_then_locations() -> None:
    """A bare name resolves on PATH first, then the archive
    locations the package installs the binary at, in order
    (#643)."""
    assert (
        resolve_virtiofsd(
            "virtiofsd", lambda n: "/usr/bin/virtiofsd", lambda p: True
        )
        == "/usr/bin/virtiofsd"
    )
    assert (
        resolve_virtiofsd(
            "virtiofsd", lambda n: None, lambda p: p == VIRTIOFSD_LOCATIONS[0]
        )
        == VIRTIOFSD_LOCATIONS[0]
    )
    assert (
        resolve_virtiofsd(
            "virtiofsd", lambda n: None, lambda p: p == VIRTIOFSD_LOCATIONS[1]
        )
        == VIRTIOFSD_LOCATIONS[1]
    )


def test_resolve_virtiofsd_keeps_an_unfound_bare_name() -> None:
    """A bare name nothing carries comes back unchanged: the
    later exec error names what was configured (#643)."""
    assert (
        resolve_virtiofsd("virtiofsd", lambda n: None, lambda p: False)
        == "virtiofsd"
    )


def test_resolve_virtiofsd_location_requires_the_executable_bit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The locations arm matches the PATH arm's X_OK semantics
    (#643 review): a non-executable regular file at an install
    location does not resolve — the bare name comes back, so the
    exec error names what was configured instead of spawning a
    guaranteed PermissionError."""
    location = tmp_path / "virtiofsd"
    location.write_text("#!/bin/sh\n")
    location.chmod(0o644)
    monkeypatch.setattr(
        settings_module, "VIRTIOFSD_LOCATIONS", (str(location),)
    )
    assert resolve_virtiofsd("virtiofsd", lambda n: None) == "virtiofsd"
    location.chmod(0o755)
    assert resolve_virtiofsd("virtiofsd", lambda n: None) == str(location)


def test_vmm_from_env_routes_virtiofsd_through_the_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every settings load path crosses from_env (#46), so the
    resolver there is the one resolution point: the configured
    value is what it receives, its answer is what lands (#643)."""
    seen: list[str] = []

    def record(name: str) -> str:
        seen.append(name)
        return "/resolved/virtiofsd"

    monkeypatch.setattr(settings_module, "resolve_virtiofsd", record)
    built = VmmSettings.from_env({"MSKSD_VIRTIOFSD": "virtiofsd"})
    assert seen == ["virtiofsd"]
    assert built.virtiofsd == "/resolved/virtiofsd"
    explicit = VmmSettings.from_env({"MSKSD_VIRTIOFSD": "/opt/mine"})
    assert explicit.virtiofsd == "/resolved/virtiofsd"
    assert seen == ["virtiofsd", "/opt/mine"]


def test_nested_flag_reads_the_env() -> None:
    """#1140: ``MSKSD_NESTED`` is a boolean flag. ``true`` (any
    case) turns it on; every other spelling, and unset, keep the
    default off."""
    assert VmmSettings.from_env({}).nested is False
    assert VmmSettings.from_env({"MSKSD_NESTED": "true"}).nested is True
    assert VmmSettings.from_env({"MSKSD_NESTED": "TRUE"}).nested is True
    assert VmmSettings.from_env({"MSKSD_NESTED": "false"}).nested is False
    assert VmmSettings.from_env({"MSKSD_NESTED": ""}).nested is False


def test_disk_grow_hint_follows_the_host_mode() -> None:
    """#721: the prefix mode (the Lima/macOS host) carries the
    Mac's grow command for the low-disk messages; the bare-Linux
    identity mode carries the empty hint — its state disk grows
    by the host's own means."""
    from msks.settings import MountSettings
    from msks.spec.mounts import HOST_MODE_PREFIX

    hinted = MountSettings(host_mode=HOST_MODE_PREFIX).disk_grow_hint
    assert "msks-setup-macos-host --disk" in hinted
    assert MountSettings().disk_grow_hint == ""
