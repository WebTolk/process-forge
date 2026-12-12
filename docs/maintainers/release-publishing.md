# Release Publishing

Publish the same SemVer 2.0.0 identifier in the release manifest and `VERSION`. Prefix the corresponding Git tag with `v`. [Release version rules](../concepts/update-sites.md#release-versions)

This is the maintainer contract for a public ProcessForge release.

The public `release-test` project gates `events-validate` and `doctor-project`
each onboard a fresh isolated consumer with its own Workplace and event/chat
records. They do not require or initialize project state in the distribution
root. Each can run independently with `--no-clean --only <gate>`; `--list`
only lists commands. Distribution checks still target the source/archive root.
For a Git source checkout, the `release-test` package check writes its ZIP and
sidecar to `.pf/tmp/release-test/`. Use `release-pack --output <path>` to
select the destination for a deliverable archive.

1. Finish product documentation and commit the release source candidate.
2. Run source schema, cleanliness, checksum and the full public release tests
   on the final candidate. Select the registered Python QA bundle with
   `PF_PYTHON_QA_ROOT`. Use a candidate interpreter with the project
   dependencies and the pinned pytest version so subprocess test probes
   can run `python -m pytest`.
3. Push the checked source commit.
4. Create `vX.Y.Z` on that exact source commit and push the tag.
5. Build the archive from a clean checkout of that exact tag/commit.
6. Generate the release sidecar next to the archive; never include the sidecar
   inside the ZIP whose bytes it hashes.
7. Repeat archive hash/parity and full extracted-archive tests.
8. Publish the ZIP and sidecar as immutable GitHub Release assets.
9. Commit the historical sidecar copy under `release/<version>/` and update the
   mutable `release/updates/processforge-stable.json` channel document.
10. Verify an installed previous release discovers the stable version and that
    installation still requires explicit confirmation.

For [1.4.0](../releases/1.4.0.md), link the
[upgrade guide](../releases/1.4.0-migration.md) in the release description.
Publish `processforge-1.4.0.zip` and `processforge-1.4.0.manifest.json`.
Verify the downloaded bytes at each public URL. Compare `archive.filename`,
`archive.size` and `archive.sha256` with the delivered ZIP. Check the tag
against `source.commit` and `source.tree`. Copy the external manifest unchanged
to `release/1.4.0/`. The channel must identify the same Core version and ZIP.
Keep the bundled `updates/processforge-update-index.yaml` in sync with
`VERSION` when preparing the source candidate. It supplies local assessments
and does not publish the stable channel.

The historical sidecar records the tagged source commit/tree. Release metadata
generated from that commit is committed afterward, avoiding a commit-hash
self-reference. If a rebuild changes ZIP bytes, the rebuilt SHA-256 is
authoritative and every public metadata reference must be updated before
publication. Do not preserve an obsolete candidate hash.

The full `release-test --public` plan in a Git source checkout runs
`source-python-qa` automatically. It requires Ruff lint, formatting and
docstring checks, mypy, pytest with branch coverage, Bandit and pip-audit of the
tested project interpreter, including inherited sites and the QA dependencies
visible to pytest. The report records
the commit, tree, environment, tool versions, exit codes, diagnostic counts and
test and branch-coverage results. Platform-inapplicable cases are recorded
separately. Unqualified skips or unaudited dependencies block source acceptance.
Review the actual findings and keep the report
with the release Work's code-quality and test evidence. A failed or unavailable
check blocks source acceptance. Use the full plan for release qualification.
Extracted-archive validation continues with its portable checks.

Bandit findings from frozen migration transforms qualify only when their
location, rule, severity and confidence match a reviewed false positive, and
the source bytes match the hash in both the review and the published transform
descriptor. The report retains the original Bandit totals, the individual
approvals and the number of remaining findings. A scan error or any remaining
finding blocks source acceptance. [Reviewed Bandit findings](../../tools/python-qa/frozen-transform-bandit.json)

Ruff docstring findings in published migration transforms qualify when the rule
and location match a reviewed entry and the file bytes match the SHA-256 in
both the review and the published descriptor. The report retains the original
Ruff totals and counts all unmatched findings against the release gate.
[Reviewed Ruff findings](../../tools/python-qa/frozen-transform-docstrings.json)

For a release mirrored across hosts, publish identical ZIP/sidecar bytes and
the same tagged source commit on each required host. Verify remote asset hashes
and update discovery after publication. Authorization to publish and successful
publication are separate facts: do not label a candidate as published before
the maintainer confirms the actual release.

Reusable command examples can use neutral archive names. Qualification evidence
must preserve the actual release version, tagged source commit and SHA-256 of
the bytes checked. Keep repository scratch in `.pf/tmp/`; retain durable
evidence before removing owned intermediates.

ProcessForge uses HTTPS, SHA-256, immutable assets, and Git provenance.
TUF-backed trust metadata is future hardening, not a current capability.
