# DocuElevate Milestones

**Last Updated:** 2026-12-19

This document outlines the release milestones, versioning strategy, and detailed feature breakdown for DocuElevate.

## Versioning Strategy

DocuElevate follows [Semantic Versioning 2.0.0](https://semver.org/):
- **MAJOR.MINOR.PATCH** (e.g., 1.2.3)
- **MAJOR:** Breaking changes or major architectural shifts
- **MINOR:** New features, backward-compatible
- **PATCH:** Bug fixes, security patches, backward-compatible

### Release Cadence
- **Patch releases:** As needed for critical bugs/security
- **Minor releases:** Every 6-8 weeks
- **Major releases:** Every 12-18 months

---

## Current State (Continuous Releases)

DocuElevate ships continuously via automated semantic versioning. Use **GitHub Releases** for the latest build artifacts and **GitHub Milestones** (below) for roadmap tracking.

**Current stable release at this review:** `v0.191.1` (2026-11-01). The release
number is not a claim that the future named milestone outcomes are complete.

The production deployment has its own manually approved release boundary and can
remain pinned to an older Evergreen image while newer builds are exercised in
Preprod and disposable Canary environments.

### Last Completed Named Milestone Anchor: v0.5.0 (Released February 8, 2026)
- Database-backed settings management with encryption
- Setup wizard for first-time configuration
- Admin UI for runtime configuration
- Release automation via semantic-release

The current build number is managed by semantic-release and may be ahead of the planning anchors below. Check `VERSION` and GitHub Releases for the exact current release stream.

Clarity, Conductor, and Signal are **planning tracks**, not predictions of the
next semantic-release tag. Their old `0.6.x`–`0.8.x` labels were retired because
those versions already exist in release history. Future `1.0+` entries remain
version anchors. Scope and due dates are tracked in GitHub. Delivery follows the
dependency order in [ROADMAP.md](ROADMAP.md).

### Important Note on Versioning
As of February 2026, DocuElevate uses **automated semantic versioning**:
- Version management handled by `python-semantic-release`
- Releases automated via GitHub Actions on merge to main
- Version bumps determined by conventional commit messages
- `VERSION` and generated release notes are automatically updated; `CHANGELOG.md` is release automation output and is not edited manually
- GitHub Releases created automatically with release notes

---

## Previous Releases

### v0.3.3 (February 2026)
- Drag-and-drop file upload on Files page
- Enhanced upload UI and functionality

### v0.3.2 (February 2026)
- Security hardening (Authlib/Starlette updates)
- Testing infrastructure implementation
- CI/CD improvements

---

## Completed Milestones

### v0.5.0 - Settings Management & Configuration (February 2026)
**Release Date:** February 8, 2026
**Status:** ✅ Released
**Theme:** Configuration Management, Security, User Experience

#### Goals
- [x] **Implement database-backed settings management**
- [x] **Add encryption for sensitive configuration**
- [x] **Create setup wizard for first-time installation**
- [x] Complete settings UI with admin access
- [x] Integrate with existing authentication system

#### Deliverables
- [x] **Settings management UI at /settings**
- [x] **Setup wizard at /setup**
- [x] **Fernet encryption for sensitive settings**
- [x] **Source indicators (DB/ENV/DEFAULT)**
- [x] **Complete settings documentation**
- [x] **Framework analysis (FRAMEWORK_ANALYSIS.md)**
- [x] REST API for settings management
- [x] Admin authentication and authorization
- [x] Comprehensive test coverage

#### New Features
- **Settings Management System**: Web-based admin UI for viewing and editing 102 application settings across 10 categories
- **Encryption**: Fernet symmetric encryption for sensitive values (passwords, API keys, tokens) with key derived from SESSION_SECRET
- **Setup Wizard**: 3-step wizard for first-time configuration (Infrastructure → Security → AI Services)
- **Precedence System**: Settings resolved in order: Database > Environment Variables > Defaults
- **Source Indicators**: Visual badges showing where each setting value originates (🟢 DB, 🔵 ENV, ⚪ DEFAULT)
- **Admin Access Control**: OAuth admin group support and proper decorator pattern for authorization

---

### v0.3.3 - Drag-and-Drop Upload (February 2026)
**Release Date:** February 8, 2026
**Status:** ✅ Released
**Theme:** User Experience Enhancement

#### Goals
- [x] Add drag-and-drop file upload to Files view
- [x] Refactor upload logic for maintainability
- [x] Improve visual feedback during file interactions

#### Deliverables
- [x] Drag-and-drop upload functionality in Files view
- [x] Reusable `upload.js` module for code DRYness
- [x] Visual drop overlay and progress modal
- [x] Enhanced upload error handling

---

### v0.3.2 - Security & Testing Hardening (February 2026)
**Release Date:** February 6, 2026
**Status:** ✅ Released
**Theme:** Security, Quality, Testing

#### Goals
- [x] Fix critical security vulnerabilities (authlib, starlette)
- [x] Implement comprehensive test suite
- [x] Add security scanning (CodeQL, Bandit)
- [x] Improve CI/CD pipeline

#### Deliverables
- [x] SECURITY_AUDIT.md documentation
- [x] pytest configuration and fixtures
- [x] API integration tests
- [x] Configuration validation tests
- [x] Updated CI/CD workflows
- [x] Pre-commit hooks configuration

---

## Current Milestones

Reprioritized on 2026-11-29, extended on 2026-12-19. Scope lives in the GitHub
milestones of the same name; the order and rationale are in
[ROADMAP.md](ROADMAP.md).

| Order | GitHub milestone | Outcome | Status |
|---|---|---|---|
| 1 | `Kernjob` | Ingest, OCR/AI metadata and delivery are reliable; every document ends in a clear state | Mostly done; dated work and restore drill open |
| 2 | `Trennung` | Stack scans are split, incomplete scans are found, documents are assigned to people; a copy-only carve-out per person is possible | Active |
| 3 | `Mobile` | The app shows what needs the user and lets them fix it; crash reporting | Active |
| 4 | `Arbeitslisten` | Start page tiles lead to work lists where things can be done | Built; model choice per AI level open |
| 5 | `Oberfläche` | Slim UI, account area, admin area, themes | Mostly built |
| 6 | `SaaS` | Hosted offer in the Tribe model: plans per Tribe, trial, isolation, billing, legal | Next phase |
| 7 | `Später` | Search and chat, knowledge follow-ups, comfort features | Parked, no date |

The milestones Clarity, Conductor, Signal, v1.0.0 Enterprise Edition and v3.0.0
Constellation are closed. Their open issues were moved into the milestones
above; nothing was deleted.

---|---|---|---|
| 1 | `Kernjob` | Ingest, OCR/AI metadata and delivery are reliable; every document ends in a clear state | Active |
| 2 | `Trennung` | Documents are assigned to people; a copy-only carve-out per person is possible | Next |
| 3 | `SaaS` | Hosted service: service contract, organizations, RBAC, SSO, audit, billing | Later phase |
| 4 | `Später` | Search and chat, knowledge follow-ups, comfort features | Parked, no date |

The milestones Clarity, Conductor, Signal, v1.0.0 Enterprise Edition and v3.0.0
Constellation are closed. Their open issues were moved into the four milestones
above; nothing was deleted.

---

## Release Process

### Automated Semantic Versioning (v0.6.0+)
Starting with v0.6.0, releases are fully automated using `python-semantic-release`:

1. **Commit with Conventional Format**: Use conventional commit messages (feat, fix, etc.)
2. **Merge to Main**: PR merges trigger semantic-release workflow
3. **Automated Analysis**: semantic-release determines version from commits
4. **Automatic Updates**:
   - Updates `VERSION` file
   - Generates release notes and updates generated changelog state where configured
   - Creates Git tag (e.g., `v0.173.1`)
   - Creates GitHub Release with notes
   - Triggers Docker image builds
5. **No Manual Steps**: VERSION and generated changelog state are never edited manually

### Version Bump Rules
- `feat:` commits → Minor version (e.g., 0.173.1 → 0.174.0)
- `fix:`, `perf:` → Patch version (e.g., 0.173.1 → 0.173.2)
- `feat!:`, `BREAKING CHANGE:` → Major version (e.g., 0.173.1 → 1.0.0)
- Other types (docs, chore, etc.) → No version bump

### Pre-release Checklist (Automated)
- [ ] All tests passing
- [ ] Security scan passed
- [ ] Code review completed
- [ ] Documentation updated
- [ ] Release notes generated
- [ ] Migration guide (if breaking changes)
- [ ] Docker images built and tested

### Release Artifacts
- Source code (GitHub)
- Docker images (Docker Hub)
- PyPI package (future)
- Helm charts (future)
- Documentation site update

---

## Version History and Planning Anchors

| Anchor | Release Date | Theme | Status |
|---------|-------------|-------|--------|
| v0.1.0 | 2024-Q1 | Initial Release | Released |
| v0.2.0 | 2024-Q3 | Multi-provider Support | Released |
| v0.3.0 | 2025-Q4 | UI & Authentication | Released |
| v0.3.1 | 2026-01-15 | OAuth2 Integration | Released |
| v0.3.2 | 2026-02-06 | Security Updates | Released |
| v0.3.3 | 2026-02-08 | Drag-and-Drop Upload | Released |
| v0.5.0 | 2026-02-08 | **Settings & Encryption** | **Released** |
| Kernjob | no fixed date | Core job reliability | Active |
| Trennung | no fixed date | Per-person assignment and carve-out | Next |
| SaaS | no fixed date | Hosted service | Later phase |
| Später | no fixed date | Parked work | Parked |

---

## Support & EOL Policy

### Active Support
- Current stable release: Full support (bug fixes, security patches, features)
- Previous minor release: Security patches only
- Older versions: Community support only

### End of Life (EOL)
- Minor versions: EOL when 2 newer minor versions released
- Major versions: EOL 18 months after next major version

### Security Patches
- Critical vulnerabilities: Patched within 48 hours
- High severity: Patched within 1 week
- Medium/Low: Included in next regular release

---

*This milestone document is updated regularly. For real-time status, check our [GitHub Projects](https://github.com/christianlouis/DocuElevate/projects) board.*
