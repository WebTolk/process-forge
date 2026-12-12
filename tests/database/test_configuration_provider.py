"""Full application layering, byte presence, refresh and request isolation."""

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import pytest

from processforge_core.configuration import (
    ConfigService,
    ConfigurationProvider,
    ConfigurationResolver,
    DatabaseConfig,
    DeviceConfigurationSource,
    InvalidConfiguration,
    PFConfig,
    ProjectPFConfig,
)
from processforge_core.configuration.yaml_store import YamlConfigStore
from processforge_core.database import DatabaseFactory

from . import isolated_path
from .test_profiles import MemoryStore, section

tmp_path = isolated_path


@pytest.mark.parametrize(
    "command", ["init", "status", "tick", "rebuild-projections", "projection-doctor"]
)
@pytest.mark.parametrize("root_count", [0, 1, 2])
def test_cli_repeatable_roots_dispatch_with_isolated_configuration(
    tmp_path, monkeypatch, command, root_count
):
    """Resolve configuration independently for each Host command project root."""
    import pf_native_control
    from pf_cli.application import CliApplication
    from pf_cli.parsers.host import RuntimeHostCommandParser

    from processforge_core.project.configuration_inputs import (
        ProjectConfigurationReader,
        operation_configuration,
    )

    monkeypatch.setattr(pf_native_control, "current_entry", lambda: None)
    device = write(tmp_path / "device.yaml", {})
    workplace = tmp_path / "workplace"
    workplace.mkdir()
    write(workplace / "configuration.yaml", {"logging": {"raw_hooks": False}})
    projects = [tmp_path / f"project-{index}" for index in range(root_count)]
    for index, project in enumerate(projects):
        (project / ".pf").mkdir(parents=True)
        write(
            project / ".pf/configuration.yaml",
            {"logging": {"events": bool(index % 2)}},
        )
    roots = [str(project) for project in projects]
    selected_workplace = workplace if command in {"init", "status", "tick"} else None
    calls = []

    def dispatch(args):
        calls.append(args)
        assert args.project_root == roots
        reader = ProjectConfigurationReader()
        for index in reversed(range(root_count)):
            project = projects[index]
            assert operation_configuration(project, selected_workplace) is None
            provider = reader.configuration_provider(
                project, selected_workplace, device_config_path=device
            )
            assert provider.get("logging.events") is bool(index % 2)
            assert provider.get("logging.raw_hooks") is (selected_workplace is None)
        return 7

    def parser_factory():
        parser = argparse.ArgumentParser()
        parser.set_defaults(
            diagnostic_profile="off",
            diagnostic_threshold=None,
            diagnostic_components=None,
            diagnostic_sink="none",
            device_config_path=device,
        )
        commands = parser.add_subparsers(dest="command", required=True)
        RuntimeHostCommandParser(
            runtime_host_event=dispatch,
            runtime_host_init=dispatch,
            runtime_host_project_state=dispatch,
            runtime_host_projection_doctor=dispatch,
            runtime_host_rebuild_projections=dispatch,
            runtime_host_resolve=dispatch,
            runtime_host_status=dispatch,
            runtime_host_tick=dispatch,
            runtime_host_work_state=dispatch,
        ).register(commands.add_parser)
        return parser

    arguments = ["runtime-host", command]
    if selected_workplace is not None:
        arguments += ["--workplace", str(selected_workplace)]
    for root in roots:
        arguments += ["--project-root", root]
    application = CliApplication(
        parser_factory=parser_factory,
        project_id_resolver=lambda project: pytest.fail("unexpected scalar root"),
        entry_file=__file__,
    )
    if command == "projection-doctor" and not roots:
        with pytest.raises(SystemExit) as caught:
            application.run(arguments)
        assert caught.value.code == 2
        assert not calls
    else:
        assert application.run(arguments) == 7
        assert len(calls) == 1


def test_retention_layers_and_last_valid_error(tmp_path):
    """Keep the last valid retention policy when a source becomes invalid."""
    key = "runtime.temporary_files.retain_unused"
    device = write(
        tmp_path / "device.yaml",
        {"runtime": {"temporary_files": {"retain_unused": True}}},
    )
    workplace = write(
        tmp_path / "work.yaml",
        {"runtime": {"temporary_files": {"retain_unused": False}}},
    )
    project = write(
        tmp_path / "project.yaml",
        {"runtime": {"temporary_files": {"retain_unused": None}}},
    )
    provider = ConfigurationProvider(
        device_path=device, workplace_path=workplace, project_path=project
    )
    assert provider.get(key) is False
    write(project, {"runtime": {"temporary_files": {"retain_unused": True}}})
    assert provider.get(key) is True
    write(project, {"runtime": {"temporary_files": {"retain_unused": "true"}}})
    snapshot = provider.snapshot()
    assert snapshot.config.get(key) is True
    assert "configuration_temporary_files_retention_invalid" in snapshot.errors


def write(path, value):
    """Write a UTF-8 configuration fixture and return its path."""
    staged = path.with_suffix(".staged")
    staged.write_text(json.dumps(value), encoding="utf-8")
    os.replace(staged, path)
    return path


def test_full_layers_presence_defaults_false_and_null(tmp_path):
    """Resolve layered configuration with explicit false, null, and default values."""
    device = write(
        tmp_path / "device.yaml",
        {
            "runtime": {
                "metrics": {"interval_seconds": 23},
                "garage_hooks": True,
                "temporary_files": {"mode": "off", "max_age_hours": 99},
            },
            "logging": {"raw_hooks": False, "events": False},
            "database": {"driver": "sqlite"},
        },
    )
    work = write(
        tmp_path / "work.yaml",
        {"runtime": {"garage_hooks": False}, "logging": {"events": True}},
    )
    project = write(
        tmp_path / "project.yaml",
        {
            "runtime": {"temporary_files": {"max_age_hours": 168}},
            "logging": {"raw_hooks": None},
        },
    )
    context = ProjectPFConfig.from_dict(
        {
            "logging": {"events": False},
            "runtime": {"temporary_files": {"mode": "notify"}},
        }
    )
    provider = ConfigurationProvider(
        device_path=device,
        workplace_path=work,
        project_path=project,
        context_overrides=context,
    )
    result = provider.snapshot()
    assert result.workplace is not None
    assert result.workplace.explicit_keys == frozenset(
        {"runtime.garage_hooks", "logging.events"}
    )
    assert isinstance(result.device.config, PFConfig)
    assert result.device.config.runtime.metrics.interval_seconds == 23
    assert result.config.runtime.metrics.interval_seconds == 23
    assert result.config.runtime.garage_hooks is False
    assert result.config.runtime.temporary_files.mode == "notify"
    assert result.config.runtime.temporary_files.max_age_hours == 168
    assert (
        result.config.logging.raw_hooks is False
        and result.config.logging.events is False
    )
    assert provider.get("database.driver") == "sqlite"
    assert result.context_overrides is context


def test_profile_presence_is_atomic_and_disjoint_merge(tmp_path):
    """Keep whole profile declarations while merging different scope defaults."""
    device = write(tmp_path / "device.yaml", {"database": section("workplace", "dev")})
    work = write(tmp_path / "work.yaml", {"database": section("project", "work")})
    project = write(tmp_path / "project.yaml", {"database": section("project", "proj")})
    provider = ConfigurationProvider(
        device_path=device, workplace_path=work, project_path=project
    )
    result = provider.snapshot()
    assert result.workplace is not None
    assert result.workplace.explicit_keys == frozenset(
        {"database.profiles.work", "database.defaults.project_main"}
    )
    database = result.config.database
    assert database is not None
    assert set(database.profiles) == {"dev", "work", "proj"}
    assert database.defaults == {
        "workplace_main": "dev",
        "project_main": "proj",
    }
    write(work, {"database": section("workplace", "dev")})
    with pytest.raises(InvalidConfiguration, match="database_profile_invalid"):
        provider.snapshot()


def test_missing_cold_and_pinned_no_io(tmp_path, monkeypatch):
    """Use defaults for missing sources and serve pinned reads without filesystem access."""
    target = tmp_path / "absent" / "device.yaml"

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected I/O")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "lstat", forbidden)
        guard.setattr(Path, "open", forbidden)
        guard.setattr(Path, "mkdir", forbidden)
        guard.setattr(DatabaseFactory, "resolve_driver", forbidden)
        provider = ConfigurationProvider(device_path=target)
        assert provider.device_path == target
    first = provider.snapshot()
    assert first.config == PFConfig() and not first.errors
    assert not first.device.exists and not first.device.explicit_keys
    assert "database" not in first.config.to_dict()
    assert not target.parent.exists()
    pinned = ConfigurationProvider.pinned(first.config, errors=("diagnostic",))
    snapshot = pinned.snapshot()
    with monkeypatch.context() as guard:
        guard.setattr(Path, "lstat", forbidden)
        guard.setattr(Path, "open", forbidden)
        guard.setattr(DeviceConfigurationSource, "default_path", forbidden)
        assert pinned.snapshot(refresh=True) is snapshot
        assert pinned.current() is first.config
        assert pinned.get("database.driver") == "sqlite"
        assert snapshot.errors == ("diagnostic",)
    with pytest.raises(FrozenInstanceError):
        cast(Any, provider).project_path = tmp_path


def test_same_read_presence_and_cache_refresh(tmp_path, monkeypatch):
    """Read value and explicit presence together and refresh only on request."""
    device = write(tmp_path / "device.yaml", {"logging": {"events": False}})
    work = write(tmp_path / "work.yaml", {"logging": {"raw_hooks": False}})
    provider = ConfigurationProvider(device_path=device, workplace_path=work)
    original = YamlConfigStore._raw
    reads = []

    def tracked(store):
        reads.append(store.path)
        return original(store)

    monkeypatch.setattr(YamlConfigStore, "_raw", tracked)
    first = provider.snapshot()
    assert reads == [device, work]
    pinned = ConfigurationProvider.pinned(first.config)
    provider.snapshot()
    assert reads == [device, work]
    provider.snapshot(refresh=True)
    assert reads == [device, work, device, work]
    work.write_text("logging: {raw_hooks: invalid}", encoding="utf-8")
    invalid = provider.snapshot()
    assert invalid.errors == ("configuration_logging_invalid",)
    assert invalid.workplace == first.workplace
    assert invalid.config == first.config
    write(work, {"logging": {"events": True}})
    last = provider.snapshot()
    assert not last.errors
    assert last.config.logging.events is True and last.config.logging.raw_hooks is True
    assert pinned.current() is first.config
    assert pinned.current().logging.events is False


def test_first_invalid_and_merge_errors_propagate(tmp_path):
    """Surface initial source and merge failures without substituting defaults."""
    invalid = write(
        tmp_path / "invalid.yaml", {"runtime": {"metrics": {"interval_seconds": 0}}}
    )
    with pytest.raises(InvalidConfiguration, match="configuration_interval_invalid"):
        ConfigurationProvider(device_path=invalid).snapshot()
    with pytest.raises(InvalidConfiguration):
        ProjectPFConfig.from_dict({"runtime": {"metrics": {"interval_seconds": 20}}})
    with pytest.raises(
        InvalidConfiguration, match="configuration_project_model_required"
    ):
        ConfigurationProvider(
            device_path=invalid, context_overrides=cast(ProjectPFConfig, {})
        )
    with pytest.raises(InvalidConfiguration):
        ProjectPFConfig.from_dict({"database": section("workplace", "bad")})


def test_legacy_positional_resolver_builtin_and_standalone(tmp_path):
    """Keep the positional resolver behavior for combined and standalone sources."""
    base = write(
        tmp_path / "base.yaml", {"runtime": {"metrics": {"interval_seconds": 40}}}
    )
    project = write(tmp_path / "project.yaml", {"logging": {"events": False}})
    resolver = ConfigurationResolver()
    assert resolver.resolve(base, project).config.runtime.metrics.interval_seconds == 40
    assert resolver.resolve(None, project).config.runtime.metrics.interval_seconds == 10
    assert resolver.resolve(None, None).config == PFConfig()
    assert (
        ConfigurationProvider(device_path=base).get("runtime.metrics.interval_seconds")
        == 40
    )


def test_shared_resolver_two_workplaces_contexts_threads_and_pins(tmp_path):
    """Isolate source selections and pinned values across concurrent requests."""
    device = write(
        tmp_path / "device.yaml",
        {
            "runtime": {"metrics": {"interval_seconds": 34}},
            "logging": {"events": False},
        },
    )
    work1 = write(
        tmp_path / "w1.yaml", {"runtime": {"temporary_files": {"mode": "off"}}}
    )
    work2 = write(tmp_path / "w2.yaml", {"logging": {"events": True}})
    project = write(tmp_path / "project.yaml", {})
    resolver = ConfigurationResolver(max_entries=3)

    def task(index):
        context = ProjectPFConfig.from_dict(
            {"runtime": {"temporary_files": {"max_age_hours": index + 1}}}
        )
        provider = ConfigurationProvider(
            device_path=device,
            workplace_path=work1 if index % 2 else work2,
            project_path=project,
            context_overrides=context,
            resolver=resolver,
        )
        source = provider.snapshot()
        pinned = ConfigurationProvider.pinned(source.config, errors=source.errors)
        assert pinned.get("runtime.temporary_files.max_age_hours") == index + 1
        assert pinned.get("runtime.metrics.interval_seconds") == 34
        assert pinned.get("logging.events") is (not index % 2)
        assert pinned.get("runtime.temporary_files.mode") == (
            "off" if index % 2 else "notify"
        )
        return pinned

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(task, range(40)))
    write(device, {"runtime": {"metrics": {"interval_seconds": 60}}})
    assert all(p.get("runtime.metrics.interval_seconds") == 34 for p in results)
    assert (
        ConfigurationProvider(device_path=device).get(
            "runtime.metrics.interval_seconds"
        )
        == 60
    )


@pytest.mark.parametrize("model", [PFConfig, ProjectPFConfig])
def test_selector_update_reset_preserves_profiles_and_absence(model):
    """Reset the explicit driver while preserving profile and default declarations."""
    absent = model()
    assert absent.get("database.driver") == ("sqlite" if model is PFConfig else None)
    selected = absent.with_changes({"database.driver": "sqlite"})
    assert selected.database.driver == "sqlite"
    assert "database" not in selected.with_changes({"database.driver": None}).to_dict()
    config = model.from_dict({"database": section()})
    service = ConfigService(MemoryStore(config), defaults=model())
    service.update({"database.driver": "sqlite"})
    reset = service.reset("database.driver").config
    assert reset.database is not None and config.database is not None
    assert (
        reset.database.driver is None
        and reset.database.profiles == config.database.profiles
    )
    assert reset.database.defaults == config.database.defaults
    with pytest.raises(InvalidConfiguration):
        absent.with_changes({"database.driver": "postgres"})
    assert DatabaseConfig.from_dict({}).driver is None


def test_device_default_path_policy_without_discovery(tmp_path, monkeypatch):
    """Resolve the configured device path without opening configuration files."""
    key = "LOCALAPPDATA" if os.name == "nt" else "XDG_CONFIG_HOME"
    monkeypatch.setenv(key, str(tmp_path))
    suffix = "ProcessForge" if os.name == "nt" else "processforge"
    assert (
        DeviceConfigurationSource.default_path()
        == tmp_path / suffix / "configuration.yaml"
    )
    assert (
        ConfigurationProvider().device_path == DeviceConfigurationSource.default_path()
    )
    monkeypatch.setenv(key, "relative")
    with pytest.raises(Exception, match="configuration_absolute_path_required"):
        DeviceConfigurationSource.default_path()
    monkeypatch.delenv(key)
    assert DeviceConfigurationSource.default_path().is_absolute()


def test_real_yaml_crud_presence_and_pinned_operation(tmp_path):
    """Track source presence and keep a pinned read stable during YAML edits."""
    path = write(tmp_path / "device.yaml", {"logging": {"events": False}})
    store = YamlConfigStore(path)
    provider = ConfigurationProvider(device_path=path)
    initial = provider.snapshot()
    pinned = ConfigurationProvider.pinned(initial.config)
    service = ConfigService(store)
    updated = service.update({"database.driver": "sqlite"})
    assert "database.driver" in updated.explicit_keys
    assert store.read().explicit_keys == updated.explicit_keys
    database = provider.current().database
    assert database is not None and database.driver == "sqlite"
    reset = service.reset("database.driver")
    assert "database" not in reset.config.to_dict()
    assert "database.driver" not in reset.explicit_keys
    assert pinned.current() is initial.config
    assert pinned.current().database is None
    assert provider.current().database is None
    service.delete()
    assert not path.exists()
    assert provider.current() == PFConfig()


def test_config_schema_selectors_and_source_validation(tmp_path):
    """Validate device and project database selectors and reject malformed sources."""
    for model in (PFConfig, ProjectPFConfig):
        for selector in (None, "sqlite"):
            value = model.from_dict({"database": {"driver": selector}})
            assert value.database is not None
            assert value.database.driver == selector
        invalid_selectors: tuple[object, ...] = (True, False, 1, "", "SQLite", [], {})
        for invalid in invalid_selectors:
            with pytest.raises(InvalidConfiguration, match="database_profile_invalid"):
                model.from_dict({"database": {"driver": invalid}})
    path = tmp_path / "config.yaml"
    for invalid_source in (
        "logging: {events: true, events: false}",
        "logging: &alias {events: false}",
        "schema_version: 2",
        "runtime: {metrics: {interval_seconds: .nan}}",
        "database: {driver: server}",
    ):
        path.write_text(invalid_source, encoding="utf-8")
        with pytest.raises(InvalidConfiguration):
            ConfigurationProvider(device_path=path).snapshot()


def test_errors_and_revisions_stay_with_exact_source_tuple(tmp_path):
    """Isolate cached revisions and source errors to their exact source choices."""
    device = write(tmp_path / "device.yaml", {})
    work1 = write(tmp_path / "work1.yaml", {"logging": {"events": False}})
    work2 = write(tmp_path / "work2.yaml", {"logging": {"events": True}})
    resolver = ConfigurationResolver()
    one = ConfigurationProvider(
        device_path=device, workplace_path=work1, resolver=resolver
    )
    two = ConfigurationProvider(
        device_path=device, workplace_path=work2, resolver=resolver
    )
    old = one.snapshot()
    good = two.snapshot()
    work1.write_text("logging: {events: invalid}", encoding="utf-8")
    bad = one.snapshot()
    assert bad.errors == ("configuration_logging_invalid",)
    assert bad.workplace is not None and old.workplace is not None
    assert bad.workplace.revision == old.workplace.revision
    current = two.snapshot()
    assert current.errors == ()
    assert current.workplace is not None and good.workplace is not None
    assert current.workplace.revision == good.workplace.revision
    assert two.get("logging.events") is True


def test_pinned_roundtrip_for_native_worker_snapshot():
    """Rehydrate a native worker's immutable configuration snapshot."""
    config = PFConfig.from_dict(
        {
            "runtime": {"metrics": {"interval_seconds": 49}},
            "logging": {"events": False},
            "database": {"driver": "sqlite"},
        }
    )
    # Identity/hash/path enforcement belongs to the host transport; the provider
    # receives only its strict validated configuration payload.
    payload = json.loads(json.dumps(config.to_dict()))
    pinned = ConfigurationProvider.pinned(PFConfig.from_dict(payload))
    assert pinned.current() == config
    assert pinned.get("runtime.metrics.interval_seconds") == 49
    assert pinned.snapshot(refresh=True) is pinned.snapshot()
    assert pinned != ConfigurationProvider.pinned(PFConfig())
