# Changelog

## Unreleased

The development marker in VERSION tracks this source snapshot only.

- Adds bounded activity attribution, shared envelope handling, execution logging and side-by-side event schema rehearsal.
- Changes activity identity defaults and minimizes scanner snapshots. Existing identified snapshots require independent retention review. Unique-user counts may be blank until pseudonyms are enabled.
- Adds offline alert evaluation, KQL checks, mock infrastructure plans, fleet manifests, dependency inventory and report investigation pages.

Use a major version for breaking table or model changes, minor for additive signals and pages, patch for compatible fixes. Keep deprecated columns for at least two minor releases and verify dependencies before removal. See [upgrade gates](VALIDATED.md).
