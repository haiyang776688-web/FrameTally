# Clip Delivery System for Editing Teams (Open Source Edition)

[简体中文](README.md) | [English](README.en.md)

A small delivery, item-counting and statistics system for video editing teams, written in **Python + PySide6**. It runs on a single PC or a LAN shared drive — no server and no database required.
It connects the whole chain — **task claiming → clip delivery → owner confirmation → item-count statistics → Excel export** — so small editing teams can manage finished-clip delivery and billing counts in one place.

- License: **AGPL-3.0** (see `LICENSE`)
- Version: `1.9.0` (independent open-source implementation: standalone admin, configurable tiers and counting rules; statistics scoped by signed-in role; unified custom role labels; Chinese/English UI switch)
- Platform: Windows 10/11 (FFmpeg is used to read video duration and generate thumbnails; the UI is built with Qt)
- UI language: Simplified Chinese / English (switchable at any time — see "Chinese/English UI switch")
- No Claude: this project does not use Anthropic Claude to generate or assist in producing code or documentation (see `NOTICE`)

> Note: this is an independent open-source repository. It contains no internal accounts, intranet paths, enterprise WeChat/WeCom auto-sending, shared-drive hot updates or real customer lists; example names in the code are placeholders.

---

## Who It Is For

This system is built for **small and medium video teams that settle work by order or item count and need several people to collaborate on clip delivery**. It needs no server or public internet — all data stays on your own PC or LAN shared drive.

### Suitable for

| People / teams | Typical situation | Why it fits |
| --- | --- | --- |
| Video editing studios / small post-production teams | 2–50 people, several owners (clients or channel leads) working with multiple editors, settled by the number of finished items | Claim, deliver, confirm, count and report in one flow; configurable rules reduce manual reconciliation |
| MCNs / short-video agencies / content production companies | Serve many client groups at once, each with periods, package terms, repurchases and cumulative counts | Client groups are merged automatically; Table 2 tracks cumulative items, current-period items, expiry and notes |
| In-house video teams at e-commerce brands / companies | Internal requesters (owners) submit needs, editors deliver, managers review and request rework | Card wall for confirmation, return/rework with screenshots, tier change recalculation, version history |
| Freelance editors / one-person studios / small outsourcing teams | Take orders and edit alone, occasionally collaborating with outside editors | Runs on a local folder; the data folder can be moved to a shared drive whenever needed |
| Managers of crowdsourced / part-time editing teams | High editor turnover, per-item settlement, need for traceability | Admin maintains accounts; operation logs, automatic backups and recycle bins keep everything traceable |

### Not a good fit for

- Teams that need **public-internet access, cloud real-time multi-device collaboration, a mobile app, or online payment/settlement** (this is a LAN shared-drive + desktop app, not a SaaS).
- Large organizations that need **enterprise SSO, fine-grained field-level permissions, encrypted storage or compliance certification** (the admin password is only lightweight protection inside the shared drive — see "Security and Threat Model").
- Complex **scheduling, Gantt charts, timesheets or invoicing** project-management scenarios (this system focuses on finished-clip delivery and item counting).

---

## Pain Points and Needs

### Common pain points

1. **Dispatching tasks in chat groups**: tasks are scattered across messages and group files; once a message is buried, an order is missed; several people grab the same task or rename the same folder.
2. **Messy materials and naming**: client group names, dates, claimer names, tiers and package terms are all edited manually; one copy turns into `(2)` or `copy`, leaving multiple duplicates of the same task.
3. **Delivering through drive links / chat apps**: clips arrive late, nobody knows which file is the "final" version, return requests leave no record, and rework disputes are common.
4. **Manual Excel counting**: different tiers have different duration rules; people check durations, apply formulas and guess counts by hand — slow, inconsistent, and easy to dispute at month-end reconciliation.
5. **Scattered client-group and package data**: cumulative items per client group, current-period items, contract expiry and repurchases live in different spreadsheets and are hard to track.
6. **Confusing permissions and mixed data**: everyone sees everything; orders from different owners and deliveries from different editors get mixed together; when the admin is unavailable, nobody can add accounts or change rules.
7. **No IT budget / no SaaS**: teams do not want to maintain servers or databases, nor upload client footage and lists to third-party clouds; they want data to stay on their own shared drive or PC.
8. **Rule changes require code changes**: changing tier names, counting rules, role labels or statistics basis means asking a developer to edit code and rebuild the package.
9. **Multi-language teams / different role names**: teams call "owner / editor / admin" differently, or have English-speaking members.

### Needs vs. features

| Team need | How the system solves it | Where to use it |
| --- | --- | --- |
| Central task publishing, no missed orders | Task Hall lists tasks by owner tabs; your own owner tab is pinned and selected by default; search, batch move/rename/release/delete, and urgent tasks pinned on top | Task Hall |
| Prevent claim conflicts and keep claim records | Clicking "Claim" renames the task folder to the claimer per naming rules and writes a claim record; multi-user visibility | Task Hall |
| Get materials quickly | Optionally copy materials to your local work folder right after claiming, or click "Copy to Local" manually; configurable local folder template; copy can be aborted with partial files cleaned | Task Hall / Settings |
| Standardized delivery and automatic counting | Drag a clip onto its tier drop zone; duration is read automatically, item count is computed by tier rules, the file is renamed and archived under the owner folder | Deliver Clips |
| Review, return and rework with records | Confirmation card wall: confirm & lock, return for revision, change tier and recalculate, rework feedback with screenshots, view version history | Confirm |
| Content risk self-check | Optional detection of QR codes / phone numbers / license plates (off by default, runs locally, nothing uploaded) | Admin Center → Global Settings |
| Month-end settlement with fewer disputes | Automatic Table 1 (monthly totals), Table 1-B (daily converted items), Table 2 (client-group cumulative); open in separate windows; export to Excel | Statistics |
| Track client groups, package terms and repurchases | Automatic recognition of client groups, periods, package terms and expiry; editable display names, notes, item targets; repurchases merge into the same client group | Statistics / Confirm |
| Data isolation by role | Owners only see their own and managed editors' data and their own client groups; editors only see orders they delivered and client groups they have delivered for | Statistics |
| Self-service accounts and rules | Admin signs in with a password to "Admin Center": add/remove accounts and reset passwords, configure tiers and counting rules (live preview), global settings, automatic backups and operation logs; admin does management only and never takes orders | Admin Center |
| Configurable rules, labels and basis | Tier names, order, enable state, colour and conversion weight; three rule types (segmented / 1 item per X seconds / fixed items); item precision; monthly basis; unified role labels | Admin Center → Global Settings |
| Data safety and recovery | Automatic ZIP backups (configurable copies and interval), manual backup, soft-delete recycle bins (task packages/delivery records can be restored), operation logs | Admin Center → Maintenance & About / Settings |
| Usable without buying servers | Runs on a local folder or LAN shared drive with JSON files + clip files; no server, database or internet needed | First-time setup wizard |
| Multi-language and team-specific role names | UI switches between Simplified Chinese and English; owner / editor / admin labels are configurable and apply to UI, reports and exports | Settings / Admin Center |
| Day-to-day convenience | Global show/hide hotkey, minimize to tray, edge auto-hide, new-clip notifications, delivery-record retention days, automatic old-clip cleanup | Settings |

### A typical workflow

1. The admin creates the admin account, signs in, adds owners and editors, and confirms or customizes tiers and counting rules.
2. Owners/operators place task materials in date folders on the shared drive; the system recognizes client group, task name, urgency and repurchase flags by naming rules.
3. Editors sign in and see their own owner tab pinned first → claim a task (renamed and copied automatically) → edit offline.
4. Editors drag clips to deliver; the system reads duration, computes the item count and archives the clip.
5. Owners confirm / return / change tier on the "Confirm" card wall; editors receive return notifications and resubmit reworked clips.
6. At month-end, review monthly totals and client-group cumulative items in "Statistics" and export Excel for settlement.
7. The admin checks operation logs and backs up data in Admin Center; accidental deletions can be restored from the recycle bins.

---

## Feature Overview

- **Three roles**
  - **Admin**: password login; only sees "Admin Center"; manages accounts, tiers and counting rules, global settings, backups and maintenance. **Never takes or delivers orders.**
  - **Owner**: self-editing delivery, confirm/return/change tier, manage client groups and periods, view statistics.
  - **Editor**: claim tasks in Task Hall, deliver clips, view own statistics.
- **Task Hall**: scans task folders on the shared drive; claim (rename), copy materials to a local work folder, batch operations, recycle bin. On startup, your own owner tab is pinned and selected by default (owner = yourself; editor = the first valid bound owner, or if unbound, falls back to the owner of the most recently claimed task). Manual switches during the same session are not pulled back on refresh.
- **Deliver Clips**: drag a clip onto the matching tier drop zone; duration is read automatically, item count is calculated by tier rules, and the file is renamed and archived to the owner folder.
- **Confirm (owner)**: card wall for confirm / return / change tier / rework feedback; version history; optional content detection (off by default).
- **Statistics**: Table 1 monthly totals (dynamic columns per tier), Table 1-B daily converted items, Table 2 client-group cumulative; separate windows and Excel export.
  - Data scope is isolated by signed-in role: **owners** only see orders of themselves and their managed editors plus their own client groups; **editors** only see orders they delivered and client groups they have delivered for. Other owners' data never gets mixed in.
- **Admin Center (admin)**
  - Accounts: add/remove admins, owners and editors; reset passwords; admins are locked for 5 minutes after 5 consecutive failed attempts.
  - Tiers & counting rules: custom tier name, order, enable state, colour, conversion weight, and rules (segmented accumulation / 1 item per X seconds / fixed items) with live preview.
  - Global settings: role labels, item precision (1 / 0.5 / 0.25 / 0.1), monthly statistics basis, days per package month, local folder template, automatic backup policy, content-detection switches and parameters.
  - Unified role labels: after renaming owner / editor / admin labels, UI labels, buttons, hints, stats headers and exported Excel all use the new labels.
  - Maintenance & About: open data folder, back up now, operation log, UI language, third-party notices.
- **Chinese/English UI switch**: in Settings (for admins: Admin Center → Maintenance & About) choose Simplified Chinese or English. Saved per machine and applied immediately. The main window, Task Hall / Deliver / Confirm / Statistics / Settings, login and first-time setup wizard, common dialogs, and Excel export titles/headers have English text (long help texts not yet translated remain in Chinese in English mode).
- **Other**: local folder template, automatic ZIP backups, soft-delete recycle bins, optional content detection (QR code / phone number / license plate, off by default).

---

## Quick Start

### 1. Prepare the environment

- Windows 10/11 (64-bit)
- Python 3.10+ (3.11–3.13 recommended)
- Dependencies:

```bat
pip install PySide6 openpyxl
```

- **FFmpeg**: put `ffmpeg.exe` in any of these locations (searched in order):
  1. `bin\ffmpeg.exe` under the program folder (the repository root `bin\ffmpeg.exe` when running from source)
  2. `ffmpeg.exe` next to the program
  3. anywhere on the system `PATH`

> This repository does not bundle FFmpeg binaries. Obtain it from a legitimate source and follow the license of the build you download (see `THIRD_PARTY_NOTICES.md`).

- Optional: content-detection dependencies (off by default, no need to install): `opencv-python numpy zxing-cpp rapidocr-onnxruntime onnxruntime`; Windows shortcuts etc. require `pywin32`.

### 2. Run

- From source: double-click `run.bat`, or run:

```bat
python app\main.py
```

- Packaged build: `python -m PyInstaller "剪辑团队交付系统_开源版.spec"` — output goes to `dist\剪辑团队交付系统_开源版\` (put `ffmpeg.exe` in `bin\` or next to the exe).

### 3. First-time setup wizard

A wizard opens on first launch:

1. **Data root folder**: the root of a LAN shared drive (multi-user collaboration) or any local folder (single-user). The program creates hidden folders such as `_系统/` and `_交付记录/` there.
2. **Create the first admin**: enter an admin name and password (only a salted hash is stored, never plaintext).

After entering the system:
- The admin adds owners / editors in "Admin Center → Accounts" and confirms or customizes tiers in "Tiers & Counting Rules".
- Owners / editors choose their role at login and enter **the name the admin created for them** (no password).
- "Switch Role" in the top-right corner switches users at any time; the admin identity is valid only for the current run and requires the password again after restart.

### 4. Forgotten admin password

When no other admin can reset it, run offline on any PC that can access the data folder:

```bat
python tools\reset_admin.py <data_root> <admin_name> <new_password>
```

Example: `python tools\reset_admin.py Z:\edit_data admin NewPass2026` (resets the password if the admin exists, otherwise creates it).

---

## Counting Rules

Each tier is bound to one rule that computes an item count from clip duration (seconds), then rounds to the nearest step according to the global "item precision" (1 / 0.5 / 0.25 / 0.1):

| Rule type | Description |
| --- | --- |
| Segmented accumulation (`segmented`) | Multiple time segments; each segment is either "fixed items" or "add `step` items every N seconds"; intervals are left-open, right-closed, split at each segment's end second |
| 1 item per X seconds (`per_seconds`) | `ceil(duration / X)` |
| Fixed items (`fixed`) | Ignores duration; a fixed number of items per order |

Built-in default tiers (any of them can be edited/removed/added in Admin Center):

| Tier | Default rule | Default conversion weight |
| --- | --- | --- |
| High-cut (高剪) | Within 3 minutes: 1 item per 90 seconds; beyond 3 minutes: +0.5 item per 90 seconds | 3 |
| Mid-cut (中剪) | Within 2 minutes: 1 item; then +1 item per full 60 seconds up to 3 minutes; beyond 3 minutes: +0.5 item per 60 seconds | 2 |
| Standard-cut (普剪) | Same as Mid-cut | 1 |

- Rule changes affect only newly submitted / resubmitted / tier-changed orders; locked orders keep their original counts.
- Disabling or deleting a tier never rewrites history; statistics keep columns for historical tiers.
- Table 1-B "converted items" = sum of each tier's items × conversion weight; the base tier is the last enabled tier.

---

## Data Folder Structure

```
<data_root>/
├─ _系统/                      (hidden)
│  ├─ accounts.json            admins (PBKDF2 hashes), owners, editors
│  ├─ settings.json            tiers, counting rules, role labels, global settings
│  ├─ groups.json              client groups, period contracts, notes, item adjustments
│  ├─ ops.jsonl                operation log (admin actions, backups, logins, etc.)
│  ├─ 备份/                    backup_YYYYmmdd-HHMMSS.zip
│  └─ bug反馈/                 (optional) user-submitted feedback
├─ _交付记录/<orderId>/        per-order v001.json, events.jsonl, review_vNNN/ detection results
├─ _领取记录/                  claim records
└─ <owner_folder>/成片交付/YYYYMM/  clips renamed and archived by rules
```

Per-machine settings are stored in `data/config.json` under the program folder (shared-drive path, local work folder, hotkey, window geometry, UI language, etc.) and are not synced with the shared drive.

---

## Security and Threat Model (read first)

- This system uses a **LAN shared drive + local desktop app** architecture with no server-side authentication. **The shared drive's read/write permissions are the trust boundary**: anyone who can modify shared-drive files can directly edit `accounts.json` / `settings.json` / order JSON. Restrict write access with Windows share permissions/ACLs and never expose the shared drive to untrusted networks.
- Admin passwords are stored in `accounts.json` as `PBKDF2-HMAC-SHA256` (random 16-byte salt, 260,000 iterations), never plaintext; 5 consecutive failures lock the account for 5 minutes (recorded on the shared drive, so it applies across PCs).
- Owners / editors sign in by name with no password; this is only for role separation and UI context, **not secure authentication**. Admin login only protects the management entry points and does not encrypt business data on the shared drive.
- Back up `_系统/` regularly (Admin Center → Maintenance & About → Back Up Now, or enable automatic backups); keep an additional off-site copy for important data.
- If content detection is enabled, detection runs locally (FFmpeg frame extraction + local recognition libraries); clips are never uploaded to external services.

---

## Development and Testing

Project structure (`app/`):

| File | Purpose |
| --- | --- |
| `main.py` | Entry point, global style, `--selftest` self-check |
| `main_window.py` | Main window, feature pages, login / first-time wizard, Admin Center |
| `store.py` | Shared-drive storage: accounts, settings, delivery order event streams, backups, recycle bins |
| `billing.py` / `rules.py` | Item calculation and configurable rule engine |
| `gsettings.py` | Global settings defaults, normalization and application |
| `security.py` | Admin password hashing, strength checks, lockout constants |
| `report.py` | Statistics tables and Excel export |
| `library.py` / `naming.py` / `media.py` / `thumbs.py` / `detect.py` | Task scanning, naming parsing, video probing, thumbnails, optional detection |
| `config.py` | Per-machine config (including UI `language`) |
| `i18n.py` / `qt_i18n.py` | Chinese/English text dictionary, role-label substitution and automatic Qt translation hooks |

Common commands:

```bat
python tools\test_rules.py     :: rule engine vs. legacy formula across all durations
python tools\smoke_core.py     :: core flow smoke test (admin/settings/tiers/delivery/stats/backup; no ffmpeg needed)
python tools\test_i18n.py      :: Chinese/English switch, role-label substitution and Excel export translation tests
python app\main.py --selftest  :: packaged self-check (dependencies and ffmpeg; writes data\selftest.log)
```

---

## Contributing

Issues and pull requests are welcome:

1. Fork the repository and create a feature branch.
2. Run at least `tools\test_rules.py` and `tools\smoke_core.py` after changes.
3. Before submitting, make sure no personal data, internal paths, account passwords, real customer group names or other sensitive information is included in code or screenshots.
4. Submitted code is licensed under AGPL-3.0 by default.
5. This is a No Claude project: submitting a contribution means it was not generated or assisted by Claude.

---

## No Claude

This is a **No Claude** project: the repository's source code, documentation, commit history, issues and pull requests are not generated or assisted by Anthropic Claude; contributors must not use Claude to produce code, documentation, issues or pull requests for this repository. See `NOTICE` in the repository root.

---

## Changelog

### 1.9.0
- Desensitization: cleaned real-style customer group names and internal wording from code comments, examples and test data, replacing them with neutral placeholders.
- Unified role labels: UI, reports, Excel exports and dialog hints all use the global role-label settings; admin changes take effect immediately.
- Added Chinese/English UI switch (Simplified Chinese / English, saved per machine), covering the main window, all feature pages, login and first-time setup, common dialogs and export titles/headers; long help texts not yet translated remain in Chinese in English mode.
- Task Hall pins and selects your own owner tab first: owners see themselves; editors see the first valid bound owner, falling back to the owner of their most recently claimed task if unbound; manual switches in the same session are not pulled back on refresh.
- Added `NOTICE` (No Claude statement) and `i18n.py` / `qt_i18n.py` tests.
- Docs: added target audience and teams, pain points and needs, needs-to-features mapping and a typical workflow to the README, plus a new English README `README.en.md`.

### 1.8.9
- Statistics are isolated by role: owners only see orders of themselves and their managed editors plus their own client groups; editors only see orders they delivered and client groups they have delivered for.
- Excel export titles note the statistics scope; the Statistics page no longer aggregates or shows other owners' data.
- Added scope unit tests (`tools/smoke_core.py`: multiple owners / cross-owner editors / owner self-editing).

---

## License

This project is released under the **GNU Affero General Public License v3.0**; see `LICENSE`.
If you modify the program and provide network services to others (or distribute modified versions), AGPL-3.0 Section 13 and related clauses require you to offer the corresponding source code to users.
See `THIRD_PARTY_NOTICES.md` for third-party component licenses.
