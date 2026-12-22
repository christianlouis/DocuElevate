# Release Naming Guide

DocuElevate uses [python-semantic-release](https://github.com/python-semantic-release/python-semantic-release) for its version numbers. Since December 2026 the numbers carry meaning: the last number counts merges, the middle number counts finished milestones, and the first number counts finished new aspects of the product.

## How It Works

### Version levels

| Level | Example | Meaning | Who triggers it |
|---|---|---|---|
| Patch | 1.0.0 → 1.0.1 | A merge to `main` with `feat`, `fix` or `perf` | Automatic |
| Minor | 1.0.7 → 1.1.0 | A smaller milestone, or a part of an epic that users notice, is done and meets the Definition of Done | The thread that closes the last issue |
| Major | 1.4.2 → 2.0.0 | A whole new aspect is done: a large milestone or epic is closed and every issue in it meets the Definition of Done | A Claude thread, after checking the Definition of Done |

- `docs:`, `chore:`, `test:`, `refactor:` and similar commits make no release.
- `pyproject.toml` sets `minor_tags = []` and `patch_tags = ["feat", "fix", "perf"]`, so commits alone never raise the middle number.
- Commits never use `!` or `BREAKING CHANGE:`. A breaking change is described in the PR. If such a marker slips through, the release workflow stops instead of jumping to a new major version.
- Until 1.0 the versions continue as 0.271.1, 0.271.2 and so on.

### Cutting a minor or major release

Run the release workflow by hand after the last PR is merged and its automatic release run has finished:

```bash
gh api -X POST repos/christianlouis/DocuElevate/actions/workflows/release.yml/dispatches \
  -f ref=main -f 'inputs[bump]=minor'   # or major
```

The same choice is available under Actions → Semantic Release → Run workflow. Afterwards, rewrite the GitHub Release notes: what the release contains and what changes for users.

### Production rollouts

Version numbers never gate a rollout. CI builds an image for every merge to `main` with the tag `main-<sha>`, and Argo CD deploys that tag. The version is a label: footer, `/admin/status`, GitHub Release and an extra Docker tag.

### Runtime Release Codenames

Each major release carries a **codename**, added to `release_names.json` in the PR before the major is cut:

- Codenames are defined in [`release_names.json`](https://github.com/christianlouis/DocuElevate/blob/main/release_names.json) at the project root
- A key can be an exact version (`0.5.0`), a minor prefix (`0.5`) or a major prefix (`1`); a major prefix names every release of that major line
- Codenames appear in the status dashboard, build metadata, and footer
- They do **not** change version numbering

### Current Release Names

| Version Range | Codename       | Aspect                                                   |
|---------------|----------------|----------------------------------------------------------|
| 0.5.x         | **Foundation** | Core platform with multi-provider storage, AI, and UI (released) |
| 1.x           | **Familienpost** | First major: core job and splitting are done: stacks are split, incomplete scans are found, every document reaches the right person |

The older names Summit, Bridge, Horizon, Sentinel and Constellation belonged to a roadmap that was replaced in November 2026 and are no longer used.

## Adding a New Release Name

1. **Edit `release_names.json`** at the project root:

```json
{
  "releases": {
    "0.8": {
      "codename": "YourCodename",
      "description": "Short description of what this release series focuses on",
      "milestone": "v0.8.0 - Your Milestone Name"
    }
  }
}
```

2. **Update `ROADMAP.md`** only when the codename also represents a roadmap anchor.

3. **Update this documentation** to add the new entry to the table above.

The codename will automatically appear in:
- The application footer (all pages)
- The status dashboard (`/admin/status`)
- Build metadata (`RUNTIME_INFO` file)

## How the Lookup Works

The application resolves codenames using a cascading lookup against the current version:

1. **Exact match**: Checks if the full version (e.g., `0.5.3`) has an entry
2. **Minor prefix**: Checks the minor version prefix (e.g., `0.5`)
3. **Major prefix**: Checks the major version prefix (e.g., `0`)

This means all patch releases within a named minor version series inherit the same codename. If no exact, minor, or major entry exists, the application leaves the release name empty rather than inventing one.

## Codename Naming Conventions

When choosing codenames, follow these guidelines:

- **Use single, evocative words** that relate to the release's theme
- **Keep names professional** — they appear in user-facing UI
- **Pick names that hint at the milestone's focus** (e.g., "Foundation" for core platform, "Conductor" for workflow automation)
- **Avoid names that could become dated** or reference external products
- **Ensure uniqueness** — no two releases should share a codename

## Integration with Milestones

When a runtime codename also has a GitHub milestone, the `milestone` field in
`release_names.json` must exactly match the milestone title:

```
1.x  →  codename: "Familienpost" (release target in ROADMAP.md)
```

Planning-only track names do not belong in `release_names.json` until an actual,
not-yet-released semantic version is deliberately assigned to them.

## Best Practices: Blending Automated and Named Releases

### Do

- ✅ Let semantic-release handle patch numbers automatically; cut minor and major releases by hand as described above
- ✅ Use codenames for release targets (major versions), not for every minor or patch release
- ✅ Reference codenames in release notes and changelogs for major versions
- ✅ Keep `release_names.json` in sync with `ROADMAP.md`
- ✅ Announce codenames in GitHub Release descriptions for milestone versions

### Don't

- ❌ Manually edit the `VERSION` file — it's managed by semantic-release
- ❌ Create codenames for every patch release (0.5.1, 0.5.2, etc.)
- ❌ Use codenames that conflict with version numbers
- ❌ Skip updating `release_names.json` when adding a new milestone to the roadmap

## Where Codenames Appear

| Location                | Format                                  |
|-------------------------|-----------------------------------------|
| Status dashboard        | `App Version: 0.5.3 "Foundation"`       |
| Page footer             | `Version 0.5.3 "Foundation"`            |
| RUNTIME_INFO metadata   | `Release Name: Foundation`              |
| ROADMAP.md              | Section headers include codenames       |

Unnamed automated releases omit the codename portion in runtime surfaces.

## File Reference

| File                      | Purpose                                    |
|---------------------------|--------------------------------------------|
| `release_names.json`      | Source of truth for version-to-codename map|
| `app/config.py`           | `release_name` property reads the JSON     |
| `scripts/generate_build_metadata.sh` | Includes codename in RUNTIME_INFO |
| `app/views/base.py`       | Injects `release_name` into all templates  |
| `ROADMAP.md`              | Displays codenames alongside milestones    |
