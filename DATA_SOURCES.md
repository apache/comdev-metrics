# ASF Data Sources — Reference

Where does the authoritative data live?

## The Hierarchy

```
                    ┌─────────────────────┐
                    │ LDAP (id.apache.org)│  ← THE source of truth for people,
                    │ + committee-info.txt│     groups, PMC membership
                    └──────────┬──────────┘
                               │
              ┌────────────────┼────────────────┐
              │                │                │
    ┌─────────▼──────┐   ┌─────▼──────┐  ┌──────▼──────┐
    │  Whimsy/Roster │   │ Incubator  │  │  Board      │
    │  (public JSON) │   │podlings.xml│  │  minutes    │
    └─────────┬──────┘   └─────┬──────┘  └──────┬──────┘
              │                │                │
              └────────────────┼────────────────┘
                               │
                    ┌──────────▼──────────┐
                    │ projects.apache.org │  ← SECONDARY: aggregates from above
                    │ (DOAP + cronjobs)   │     + project-maintained DOAP files
                    └─────────────────────┘

```

## Primary/Authoritative Sources

| Data | Authoritative Source | Access | Notes |
| --- | --- | --- | --- |
| **PMC membership** | `committee-info.txt` (private SVN) | Via Whimsy JSON | Updated by Secretary |
| **Committer list** | LDAP (`id.apache.org`) | Via Whimsy `public_ldap_projects.json` |  |
| **Committer creation dates** | LDAP `createTimestamp` (not accurate before 2009) | Via Whimsy `public_ldap_people.json`, which applies Whimsy's [override dates](https://github.com/apache/whimsy/blob/master/lib/whimsy/asf/person/override-dates.rb) | Used for new committer detection |
| **Podling status** | `incubator/.../podlings.xml` | Via Whimsy `public_podling_status.json` | Maintained by VP Incubator |
| **Project metadata** | DOAP files (maintained by each PMC) | Listed in `data/projects.xml` on SVN |  |
| **Retired projects** | `committee-info.yaml` + Attic | Via Whimsy `committee-retired.json` |  |
| **Board actions** | Board minutes | SVN: `private/committers/board/` |  |

## Whimsy Public JSON (our best bet for programmatic access)

Base URL: `https://whimsy.apache.org/public/`

| File | Contents | Useful for |
| --- | --- | --- |
| `committee-info.json` | PMC names, members, chairs | Community events (PMC additions) |
| `committee-retired.json` | Retired committees | Project lifecycle |
| `public_ldap_projects.json` | PMC/podling owners + members | Committer additions |
| `public_podling_status.json` | Podling incubation status | Project lifecycle |
| `public_ldap_people.json` | Person names, disabled status, **createTimestamp** (Whimsy-corrected for accounts created before May 2009) | New committer dates (12-month detection) |
| `icla-info.json` | ICLA signers with committer IDs |  |

These are regenerated hourly by Whimsy cron jobs **only when underlying data changes**.

## What projects.apache.org adds

- **Project metadata**: built nightly from the ASF release catalog (no longer from DOAP files)
- **Release data**: no longer used from here; we read the release catalog directly (see below)
- **Cronjob Python scripts**: Run daily, cache to JSON in SVN

Source: `https://svn.apache.org/repos/asf/comdev/projects.apache.org/trunk/`

### Foundation JSON files we fetch

| File | Contents | Used by |
| --- | --- | --- |
| `committees.json` | PMC roster, chairs, charters, established dates | Dashboard overview, per-project pages |
| `committees-retired.json` | Retired committees | Retirement detection |
| `people.json` | Committer → project membership mapping | New committer project affiliation |
| `podlings.json` | Current podlings + status | Active project list |
| `repositories.json` | Git/SVN repository listing | SVN auto-detection |
| `projects.json` | Project metadata (from the release catalog) | Reference |

## Our Strategy

### Phase 1 (MVP — DONE — use what's publicly available without auth)

- **Mailing lists**: Pony Mail API (`lists.apache.org/api/`) — no auth needed
  - Aggressive caching: past months immutable, only the current and previous month refreshed
  - 12-month participant and thread totals re-requested once per calendar month
  - New lists looked for once per calendar month
  - Summary file (`mailing_summary.json`) avoids 200+ individual fetches on dashboard load
- **Git metrics**: GitHub API (`api.github.com/orgs/apache`) — public, rate-limited (use token from `.secrets`)
  - Also supports SVN via `svn log --xml` for projects configured with `vcs: svn` or auto-detected from `repositories.json`
  - Per-project VCS override in `config.yml` → `project_overrides:`
  - Per-repo monthly breakdown with aggressive caching (same-day = skip, next-day = incremental)
  - Rate-limit tracking with automatic pause-and-wait at 50 remaining calls
- **New committers**: Whimsy `public_ldap_people.json` `createTimestamp` (Whimsy-corrected for accounts created before May 2009), cross-referenced with `people.json` group membership
  - 12-month window, grouped by project, output to `new_committers.json`
- **Project roster changes**: Whimsy/projects.apache.org JSON (diff `committee-info.json` between runs)
- **Project list**: projects.apache.org `committees.json` + `podlings.json` (TLPs + active podlings)
- **Repo inventory**: GitHub org listing → `_project_map.json` (auto-run on first use)
- **Dashboard**: 12-month rolling window with linear regression trend lines
  - Current month extrapolated to full-month estimate for trend accuracy
- **Activity trend classification**: Deterministic QoQ trend analysis (Sharp Decline / Declining / Dormant)
  - Fixed thresholds, only human discussion lists, current partial month excluded

### Phase 2 (richer data, may need ASF Infra coordination)

- **Podling lifecycle**: Whimsy `public_podling_status.json`
- **Retired projects**: Whimsy `committee-retired.json`
- **Board report status**: Would need access to board minutes (private SVN)

### Phase 3 (if we get service account access)

- **LDAP direct queries**: Real-time committer/PMC additions (requires Infra ticket)
- **Next Committer integration**: PMC-only access via LDAP auth

## Key Insight

**projects.apache.org is convenient but not authoritative.** It aggregates from:

1. DOAP files (maintained by PMCs, varying quality/currency)
2. Whimsy/LDAP (the real source of truth for people/committee data)
3. Its own cronjob caches (may lag)

For community activity metrics, **Whimsy public JSON + Pony Mail + GitHub API** gives us everything we need for Phase 1 without any special access. We only need to involve ASF Infra if we want LDAP direct access (for Next Committer) or private SVN (for board data).

## URLs Quick Reference

```
# Whimsy public data
https://whimsy.apache.org/public/committee-info.json
https://whimsy.apache.org/public/public_ldap_projects.json
https://whimsy.apache.org/public/public_ldap_people.json
https://whimsy.apache.org/public/public_podling_status.json
https://whimsy.apache.org/public/committee-retired.json

# Pony Mail
https://lists.apache.org/api/preferences.json   (list discovery, POST)
https://lists.apache.org/api/stats.json         (per-list stats, POST + JSON body)

# GitHub
https://api.github.com/orgs/apache/repos        (repo listing)

# projects.apache.org data (secondary)
https://projects.apache.org/json/foundation/committees.json
https://projects.apache.org/json/foundation/people.json
https://projects.apache.org/json/foundation/podlings.json
https://projects.apache.org/json/foundation/releases.json
https://projects.apache.org/json/foundation/repositories.json
https://projects.apache.org/json/foundation/projects.json
https://projects.apache.org/json/foundation/committees-retired.json
```

## Releases: the ASF release catalog

Release data comes straight from the ASF release catalog, which Tooling has
designated the authoritative source:

    https://release-catalog.apache.org/project_releases.json

`collectors/projects_apache_org.py` (`collect_releases`) fetches it each run,
groups releases by committee id (podlings by their bare podling name, as in
`podlings.json`), and writes `site/data/_cache/releases.json` in the shape the
pages expect: `{ project_id: { "<name> <version>": "YYYY-MM-DD" } }`. If the
fetch fails the previous cached file is kept.

Podling releases are in a separate file,
`https://release-catalog.apache.org/podling_releases.json`, keyed by bare
podling id; they are merged in under that id.
