# Update Sites

Update sites are the ProcessForge contract for discovering new versions of
installed subjects. They are intentionally file-first and can run without a
daemon, database, web UI, or real network in tests.

An update-able subject declares one or more `update_sites` entries:

```yaml
update_sites:
  - id: vendor-main
    enabled: true
    manifest_url: "file:///mirror/acme-processes.json"
    changelog_url: "file:///mirror/acme-processes-changelog.md"
    channel: stable
    priority: 10
    trust:
      require_https: false
      require_sha256: true
      allow_unsigned: true
      signature_required: false
    policy:
      check_interval_hours: 24
      auto_check: true
      auto_stage: false
      auto_apply: false
      notify_operator: true
      notify_director_inbox: true
```

`manifest_url` points to the update manifest. `changelog_url` points to the
human-readable change log. The manifest may be a local file, as in the example
above, or a remote HTTP(S) URL. ProcessForge chooses the read path from the URL
itself; operators do not need to declare a source type.

A fresh Workplace can discover Core through the distribution's Update URL.
The stable channel describes the subject as `processforge_core` with ID
`processforge`. An operator's source settings still apply. The local index
used by `self-update-check` and the remote channel answer
[different questions](processforge-self-update.md).

For an explicit archive, follow the [offline procedure](../getting-started/update-system.md#update-the-installed-core).
Deterministic fixtures can use `file:///` URLs. The public upgrade workflow
also exercises the official source.

Supported installed subject types include `processforge_distribution`, `workplace`, `process_package`, `knowledge_package`, `template_package`, `tool_package`, `tool_definition`, `platform_contract`, `mcp_definition`, `process_definition`, `reusable_template`, and `knowledge_resource`. `project_pf` is assessment-only and is excluded from normal downloadable update candidates.

## Evolve Package Releases

The common evolve learning loop does not bypass update sites. A knowledge hub
release writes a local update manifest for a reviewed package version.
Workplaces then use the normal `update candidates refresh`, `update stage`,
`update verify`, and `update apply` commands.

Unreviewed candidates and generated learning bundles are not public archive
content. Only reviewed package releases and update manifests are distributed.

## Release versions

Core and package releases use [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html). Write the complete `MAJOR.MINOR.PATCH` in version fields, optionally followed by prerelease and build identifiers, as in `1.4.0-rc.2+build.7`. A Git tag such as `v1.4.0` identifies the release whose manifest version is `1.4.0`.

Discovery skips invalid releases in a mixed channel and reports malformed metadata. If the installed version or an explicit pin is invalid, selection stops. With no installed version, discovery can select a valid first release. An exact `pin_version` matches the entire version string, including build metadata. `allow_major: false` also requires the installed and candidate major to match. Build metadata alone never makes a release newer.

For an existing source that published labels such as `release-b` or `1.4`, publish a release with a valid version and update its pin. If the installed version is invalid, restore or reinstall a release with a verified SemVer identity before resuming channel updates. Renaming a label alone cannot establish the installed build's identity.
