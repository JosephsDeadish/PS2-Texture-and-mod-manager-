<p align="center">
  <img src="assets/icon_256.png" width="128" alt="PS2 Mod Manager icon"/>
</p>

<h1 align="center">PS2 Mod Manager</h1>

<p align="center">
  A modern, feature-rich desktop application for managing PCSX2 mods, texture packs,
  save files, PNACH patches, cover art, and cheats — all in one place.
</p>

<p align="center">
  <a href="https://www.patreon.com/DeadOnTheInside">
    <img src="https://img.shields.io/badge/Support-Patreon-f96854?logo=patreon&logoColor=white" alt="Support on Patreon"/>
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20Linux%20%7C%20macOS-blue" alt="Platform"/>
  <img src="https://img.shields.io/badge/Python-3.11%2B-brightgreen" alt="Python 3.11+"/>
  <img src="https://img.shields.io/badge/UI-PyQt6-41cd52" alt="PyQt6"/>
</p>

---

## ✨ Features

### 🎨 Texture Pack Manager
- Import HD texture replacement packs (ZIP, 7z, folder)
- **Multi-part archive support** — packs split across `_Part1.zip`, `_Part2.zip` … (or 7-zip volumes) are extracted automatically; the import dialog detects sibling parts and warns about numbered gaps. Complete split ZIPs can use an installed 7-Zip executable; without it, reassemble the volumes manually. Missing named-part tails cannot be inferred from filenames alone.
- **Auto folder normalization** — packs that ship with a `replacement/` folder (common in Patreon releases) are automatically placed into the correct `textures/<SERIAL>/replacements/` layout when a Game ID is provided
- Failed normalization preserves externally changed published textures and retains recovery copies instead of deleting uncertain data. The error identifies the recovery folder; keep it and review changed files before retrying from the untouched original source. These checks do not provide cross-process locking.
- Normalization validates destinations before moving staged files and preserves supplementary content; failed moves abort the import instead of deleting a nonempty wrapper. Source folders and archives are not reorganized.
- **Import readiness** — inline source, Game ID, and source-URL guidance enables Import only when ready; scrollable fields keep the action buttons visible on smaller screens
- Enable/disable individual packs without deleting them
- Set priority order — higher-priority packs win conflicts
- Greyed-out **"Completely Shadowed"** badge when a pack is 100% overridden by a higher-priority one
- One-click **Deploy** to push enabled packs to PCSX2
- Existing PCSX2 textures, patches, cheats and covers are detected in place,
  without copying them into storage. They are protected from automatic
  deployment or disabling. Confirmed removal is available for individually
  detected files and safe replacement folders; legacy imports remain protected when ownership
  is uncertain. Deployments warn and skip unowned or externally changed files.
- **👤 See more by [author]** quick-filter button on every mod item
- **Cross-panel navigation** — "Find PNACH by this author" opens the PNACH panel pre-filtered
- **Remembered status filters** — show enabled/disabled mods, conflicts, completely shadowed texture packs, or code issues in enabled PNACH/cheat mods
- **Clearer mod rows** — status badges sit below the title, enabled state is written out, and conflict badges open review in one click
- Filtered lists show visible versus total counts and offer **Clear Filters** or **Import** directly in empty states

### 🔧 PNACH Patch Manager
- Manage `.pnach` game patches (widescreen, 60fps, gameplay tweaks)
- Enable/disable per-game patches independently
- **Automatic PNACH merging** — multiple enabled patches for the same game CRC are merged into one output file on deploy
- Address-level conflict detection between overlapping patch addresses

### 📋 Mod Profiles
- Save, search, duplicate, rename, and delete named enabled-mod setups from **Library → Profiles**
- Import or export individual profiles as versioned JSON files for backup or sharing; imports reject malformed files and duplicate names rather than replacing saved profiles
- When importing across installations, unmatched profile IDs can be mapped to local mods one at a time; each choice is explicit, skipped IDs remain unresolved, and importing never applies or enables the profile
- Preview installed/missing mods and the names of mods being enabled or disabled across the whole library before applying
- Applying batches deployment/undeployment once per affected mod type and reports warnings; reapplying retries file updates even when enabled flags already match, and priorities are unchanged
- Profiles never copy or remove live memory-card files; PNACH and cheats sharing a folder are merged together
- Existing profiles require overwrite confirmation, and failed saves leave saved profiles intact
- Profile saves flush and synchronize their temporary file before replacement; this is not a guarantee against power loss because the parent directory is not synchronized

### 🎮 Game Library Loading
- Disc-image checks and installed-content discovery run in the background; detected content is registered in place on the UI thread without copying or deleting files. Refreshes are coalesced, stale settings are ignored, and discovery does not delay app exit
- An indeterminate progress indicator and status text show active or queued scans without implying a known completion percentage
- Same-folder scans retain previous disc results and selection while refreshing tracked-mod counts; changing folders clears old cards and details
- Loading and error feedback stays visible in either Library view; **Scan Library** retries failures, and **All Mods** remains usable independently
- Rapid scans/settings changes keep only one running scan and the latest queued request; stale results never replace the current folder
- **By Game** searches titles, serials, filenames, paths, regions, formats, and known CRCs; all words must match (across fields), ignoring case and punctuation
- Filter games with/without installed mods, disc images, or tracked-only games; sort by title, mod count, disc size, or serial, with shown/total counts
- Search/filter/sort preferences are remembered separately from **All Mods**. Filtering reuses existing cards without rescanning; hidden selections return when shown again, and **Clear Filters** recovers no-match results
- Per-game details compare matching PCSX2 GameSettings INIs with `PCSX2.ini` read-only; CRC matches are distinguished from known-release or serial-only associations, settings are never edited, and emulator defaults/runtime behavior are not inferred
- **All Mods** combines installed texture packs, patches, cheats, cover art, and save records with saved game/profile filters; it can open a linked game in **By Game** without creating duplicate records
- All Mods marks declared game associations separately from unknown compatibility; this is metadata context, not CRC or emulator-runtime verification. Priority controls are available for texture packs, PNACH/cheat mods, and cover art; save records remain outside deployment priority controls
- PCSX2 game-cache, memory-card, setup, settings, and PNACH-builder paths reuse shared read-only discovery, including `inis` roots and executable-path selection
- Toggles in **By Game** and **All Mods** now reconcile deployed files as well as saved flags. **Enable Game Mods / Disable Game Mods** preview only that game's changed flags, across content types, with default-No confirmation
- Library action results remain copyable across filters and view changes. Warnings/failures offer **Retry Original Action** for the original IDs and requested states, including already-saved flags; removed mods are skipped and later imports never join
- Retries use current Settings and require confirmation; a different action asks before replacing an earlier retry snapshot. **Dismiss Result** forgets the session's retry without undoing changes
- Affected destinations rebuild using all enabled mods, including other games and hidden results, to preserve priorities/shared files. Save-file toggles change library flags only and never copy or remove live memory cards
- Existing PCSX2 content is detected in place and stays enabled; it is not copied, automatically redeployed, or removed. Legacy references inside configured live folders receive the same protection. Explicitly imported mods still deploy normally
- Before staging each managed deployment file, the app checks that the destination volume has room for a temporary copy. This is a best-effort estimate and cannot account for quotas or concurrent disk use; a failed individual write preserves its prior destination, but a multi-file deployment is not globally rolled back.
- Removing detected content requires confirmation and the configured destination, and is refused for unsafe paths, symlinks, or overlapping managed content. Unowned files in partially managed texture folders remain discoverable
- Detected-content removal saves the library change before deleting files; a deletion failure restores its entry. Failed directory deletion can leave partially removed files and reports that explicitly
- Background texture discovery rechecks one unmanaged file before registration without walking the folder again; if that file disappeared, a later scan can rediscover any remaining unmanaged files
- The manual installed-content scanner runs in the background using lightweight texture detection; texture sizes and file counts are shown as not calculated rather than scanning entire packs. Re-scan is unavailable until the current scan finishes, and inaccessible locations are reported as warnings.
- Manual scans report inaccessible, missing, or invalid configured directories and encountered file-walk errors as incomplete, while retaining results from accessible locations. Unconfigured paths are skipped; diagnostics are limited to a short sample.

### 🧩 Offline Texture Metadata and Collections
- **Browse Textures** imports independently contributed **Portable Manifest v1** files into an optional persistent offline library. A nonempty `source_catalog_id` identifies each source; importing the same ID refreshes it. **Refresh library** reloads saved sources and **Remove manifest** removes metadata only, never installed packs or saved provider choices.
- Matching requires the game serial and an explicit PCSX2 target identifier; the exported source `file_name` may differ from the emulator target name. Release CRC, region, and revision are retained and can be supplied as context; incomplete release identities and conflicting annotations remain visibly ambiguous rather than defining collections automatically.
- An optional release CRC context is supplied explicitly by the user; it is not detected from the serial or treated as runtime verification. Metadata searches and collection preparation run in bounded background batches; bulk deployment uses the existing guarded transaction off the UI thread.
- Search attributed names, descriptions, roles, categories, relationships, and arbitrary LOD families, including families exported as entity/role associations. Collection selectors use readable entity, category, and family labels. **All Mods → Textures** and **Managed Mod Conflicts → Compare Texture Providers** open the same browser.
- Collection choices save an explicit snapshot of applicable target/provider preferences through the existing profile-aware winner store. Existing different-provider per-texture choices are preserved as exceptions; individual choices can be changed or reset afterward. Metadata refresh does not silently add future textures to earlier snapshots.
- Deployment still selects one available winner per conflicting target, preserves uncontested files, and uses existing ownership checks and transactions. Original packs, distinct LOD filenames, other game paths, and unmanaged outputs are not merged or deleted. Metadata is attribution, not proven emulator compatibility, and no online service or companion encyclopedia is required.

### ✏️ Mod Metadata
- Edit names, authors, versions, Game IDs, descriptions, source links, and tags from a mod row or **Details → Edit Metadata**
- Scrollable fields, inline validation, unsaved-change feedback, and **Revert Changes** keep editing manageable on smaller screens
- Metadata and explicitly fetched thumbnails save together; failures keep the draft open for retry, and Save never waits for a network request
- GameTDB thumbnail fetching runs in the background and discards results after a Game ID change, Revert, or dialog close

### 📝 Personal Mod Notes
- Search saved titles, text, serials, and entry IDs across fields; sort by title or update date, with counts and **Clear Filters** recovery
- Debounced search/filter/sort reuse a local snapshot without rereading the notes file; **Reload Notes** explicitly refreshes it
- Filtering can hide a selected note without losing its editor or draft; switching notes, reloading, creating a note, and closing offer **Save / Discard / Cancel**
- Unsaved-change feedback and **Revert** help protect edits; failed saves or deletions keep the draft for retry
- **New Note** creates an independent personal note, even when its title matches another note; existing catalogue-linked notes are never overwritten by title
- Delete and Clear All require default-No confirmation; **Export CSV** includes all saved notes, not unsaved drafts or just filtered results
- Unreadable or malformed note stores are reported and never overwritten by save/delete/clear; reload failures preserve previous results

### 🔎 Installed-Mod Search
- Mod panels and **Library → View All Mods** share search across names, game titles/aliases, authors, descriptions, tags, files, paths, versions, and source links
- All words must match, even across different fields; use double quotes for a phrase, or `-demo` to exclude a term
- Narrow a field with `name:`, `author:`, `game:`, `serial:`, `tag:`, `file:`, `source:`, `path:`, `description:`, `version:`, `type:`, or `id:` — for example, `game:"GTA III" tag:hd -author:Demo`
- Searches ignore case and punctuation, compose with existing dropdown filters, and remain saved with the panel; **Clear Filters** recovers empty results
- Search changes only what is shown; **Enable All** and **Disable All** still affect every mod in their panel

### ✅ Scoped Batch Actions
- **Enable Shown / Disable Shown** change only matching results; **Enable All / Disable All** remain panel-wide, including hidden mods
- Button counts show how many enabled flags will change; confirmation previews the scope, destinations, and full mod list under **Show Details**
- Batches save flags once, clean disabled outputs, and reconcile each affected destination; PNACH/cheat types use their own configured folders or merge when they share one
- Warnings and failures retain **Retry Batch** for the original mod IDs, even when a status filter hides them after flags were saved; retries never include later imports
- Retry requires confirmation, skips removed/moved mods, and rechecks already-matching flags; a new confirmed batch replaces the previous retry snapshot
- Results are copyable; **Dismiss Result** forgets the session's retry snapshot without undoing changes. Save-file batches never copy or remove live memory cards

### 🖼️ Cover Art Manager
- Store and deploy cover art for PCSX2's game browser
- Cover art is automatically renamed to `{SERIAL}.png` (e.g. `SLUS-20062.png`) on deploy — the exact format PCSX2 expects
- **One cover art per game** — enabling a second cover for the same serial offers to auto-disable the other
- Download cover art from **GameTDB** (free, by game serial ID)
- Single and bulk cover downloads keep the dialog responsive, report per-game results, and offer **Stop After Current** / **Retry Remaining** without repeating successful bulk items
- Closing the cover dialog stops bulk scheduling after the current file; failed downloads leave existing covers intact. Library scans report missing/unreadable folders and can be retried

### ⚠️ Installed-Content Conflict Review
- **Resolve Conflicts** in Library or Browse scans configured PCSX2 folders in the background without freezing the dialog
- Search scan results by title, serial, CRC, description, or path; combine severity and auto-fixable filters, or **Clear Filters** to recover hidden results
- Selection survives filtering and re-scans; scrollable details, selected-file **Open Folder**, and **Copy Paths** speed up manual review
- Auto-Fix requires confirmation, affects only the selected result, and re-scans after success or failure; unavailable/error results cannot be fixed
- Duplicate-CRC PNACH merges recheck file identities and bytes before replacement, source removal, and rollback; detected external edits are preserved for review. These checks are not a cross-process lock: close PCSX2 and other editors first

### 🔀 Managed-Mod Conflict Review
- Content-panel conflict indicators open a searchable mod-pair comparison with shared-file/address filters and complete, copyable details
- A/B labels stay aligned with PNACH values; pair counts distinguish shared file references from address overlaps
- **Prioritize A/B** changes the whole mod's priority and re-deploys affected content; **Disable A/B** removes its deployed files and restores remaining enabled mods
- Higher priority wins copied-file collisions as well as merged PNACH addresses; priority choices affect other overlaps too, not just the selected pair
- Confirmations, deployment warnings, and retryable actions distinguish saved library state from installed files; live memory cards are never modified
- Use **Texture Picker** or **Code Picker** for individual-file/code choices and merged exports; overlap reviews are snapshots, not a persisted “allow both” policy
- Texture exports do not overwrite existing files; unsafe paths, ambiguous choices, and other skipped files are reported. Export into a separate folder and review any incomplete results before importing.

### 💾 Memory Card & Save File Manager
- Browse all `.ps2` / `.mcd` memory card images
- When opened from **My Library**, show PCSX2's configured shared and release-matched card assignments using the shared discovery service. These are configuration hints, not confirmed runtime mounts; ambiguous matches are labeled, and no card is selected or modified automatically
- **Edit PCSX2 assignments** can change shared settings or a per-game file only when exactly one entry matches the game's detected CRC. Review standard slots, six multitap slots, enable states and custom filenames; the exact proposed changes require a default-No confirmation. Close PCSX2 first. The editor limits changes to supported card and multitap keys, preserves unrelated INI text, and keeps a unique, verified adjacent backup before atomic replacement. Retain the displayed backup path for manual recovery; settings are not verified as active until PCSX2 reads them
- Save titles are offline, unverified hints only when a standard game serial is embedded in the save-directory ID; other saves remain unidentified unless the user supplies a display label
- Inspect PCSX2-compatible 8/16/32/64 MiB image-card geometries when their filesystem and ECC checks pass; PCSX2 notes 32/64 MiB compatibility caveats
- Export a selected save as its complete extracted directory, including icon files; a hidden sidecar preserves PS2 modes, attributes, and timestamps, and existing folders are never overwritten
- Inspect the selected save's directory ID and listed size; copy the ID without opening a dialog
- Export raw page dumps for the selected save, only the search results (**Export Shown**), or every save including hidden results (**Export All Saves**). Existing dumps are never overwritten; these are not complete save packages
- Exports are best-effort raw page dumps of up to 64 KiB, not complete save archives. Use **Backup Card** for a full card image or mymc for compatible save archives
- List and extract individual save directories
- **Import** a raw dump or **Copy** a save between cards using an exact-source/destination confirmation (defaults to No). These are best-effort raw page writes, not full save-archive operations; close PCSX2 first and use mymc when archive compatibility is needed
- Raw-page import is not a complete-save operation. Experimental single-save imports from validated extracted-save folders and supported PSU/MAX/CBS/XPS packages are available for PCSX2 folder cards on Linux and local NTFS. Imports never replace an existing save; they validate capacity, retain verified backups, stage and verify native metadata, and preserve supported destination root-index ordering.
- Raw 128 KiB PS1 cards can be inspected and complete saves exported as MCS without replacing files. This is experimental and read-only; remapped-sector and damaged cards are rejected. A synthetic fixture from an independent implementation was checked, but real-game and emulator interoperability remain unverified. Close PCSX2 first. PS1 import, writes, other card/save formats, MAX export, and PSV/PWS remain unsupported; extensions alone do not establish format compatibility.
- Experimental complete-save **Copy** and **Move** support folder-to-folder, image-to-folder, and folder-to-image transfers. Copies leave the source untouched. Moves independently verify the destination before deleting the source and retain transaction journals and recovery data. Save metadata, timestamps, game-directory IDs, and supported folder index ordering are preserved and checked. Folder-card conflicts are never replaced; image-card replacement requires explicit confirmation. Folder-card writes require Linux or local NTFS. Close PCSX2 first, retain every reported backup/recovery path, and verify results in PCSX2; independent emulator interoperability is not established.
- Right-click selected saves on a folder card to batch-copy them to an image card. This sequential, non-atomic migration keeps the folder source read-only, skips destination conflicts, rechecks card identities between saves, and retains a verified image-card backup for each attempted write. Capacity estimates are not reservations. Review per-save metadata warnings, close PCSX2, and inspect backups after an uncertain result; this does not convert or remove the original folder card.
- **Copy / Merge All Saves** works independently of search and row selection, copying every validated source save into an existing image-card destination; conflicts are skipped and each attempted save is backed up.
- **Convert / Resize Card** retains the staged 8/16/32/64 MiB image-card creation and merge workflow. It also offers image-to-folder save conversion into an **existing, already formatted PCSX2 folder card**. The folder-card structure is not synthesized: PCSX2 must format the destination first. The preview identifies saves, conflicts, metadata warnings and estimated capacity; conflicting IDs are explicitly skipped and never replaced. Each imported save uses the existing transactional folder-card importer, with a verified card backup, recovery journal, source revalidation and final save verification. The source image remains untouched. This is a sequential, potentially partial save reconstruction, not a byte-identical card clone or a newly created folder card. Keep all recovery data and close PCSX2 first. Linux or local NTFS is required for folder-card writes; Windows directory-entry durability is not guaranteed. Capacity is an estimate, not a reservation. Folder-card creation, PS1 import/write management, MAX export, PSV/PWS, additional documented formats and independent PCSX2 interoperability acceptance remain outstanding.
- Confirmed raw-page image writes create and byte-verify a full destination-card image in its adjacent `backups` folder before writing; backup failure cancels the write. Complete-save transfers use their image or folder transaction's verified destination/source backups and recovery journals. Success and failure messages identify recovery paths. External changes can still race the operation; close PCSX2 first.
- Imports that would extend past the end of the card fail rather than silently truncating the save
- Raw memory-card writes stage and sync a complete replacement image before atomically replacing the original card
- **Backup** any card with a timestamped copy. Repeated backups use unique names and never replace existing files, including when created within the same second
- **New Card** creates either an ECC-formatted 8/16/32/64 MiB image, or an experimental native PCSX2 folder card. Folder names use a lowercase `.ps2` suffix for PCSX2 discovery. Folder creation follows PCSX2's empty `_pcsx2_superblock` convention: it is **unformatted** and must be selected and formatted in the PS2 browser under PCSX2 before this manager can inspect it. No capacity, index, or guest metadata is configured by this operation. PCSX2's virtual capacity/filtering and available host storage still apply. Close PCSX2 during creation. Existing paths are never replaced; interrupted staging folders are retained for inspection. Windows creation requires local NTFS and directory durability is best-effort. PCSX2 runtime compatibility has not been tested. Populated new folder-card conversion remains unavailable: the manager has no independently sourced PCSX2-formatted fixture or verified guest-formatting operation to safely seed and validate a new card.
- **Back Up Folder Card** creates a verified, non-overwriting bundle of the complete opaque PCSX2 folder-card tree. **Restore Folder Card** re-verifies the bundle and restores only to a new destination; existing paths are never replaced. Linux preserves file modes and modification times but rejects extended attributes/ACLs and filesystem flags. Experimental Windows support requires local NTFS and verifies file contents, DACL permissions, alternate data streams, attributes, and modification times; unsafe/ambiguous names, hard links, and reparse points are refused. Bundles are backend-specific; cross-platform restore is not supported. Owner, auditing, and creation/access times are not preserved; directory-entry durability is best-effort, so keep the original bundle and inspect any uncertain-output warning. The manifest verifies integrity but is not authentication. No emulator compatibility claim is made.
- **Restore Full Card** replaces the selected card only after confirmation and a fresh destination backup. It compares the recovery and staged copies byte-for-byte before replacement, requiring extra read time and space for two card images. Matching image sizes and PS2 headers do not prove image integrity; close PCSX2 first and verify the restored card.
- Search save names and directory IDs, with saved sorting and selection preserved across filters
- Clear empty-state actions and selection-aware controls; browsed cards survive refresh and new image cards open automatically

### ⚡ Cheats Manager
- Manage widescreen and other `.pnach`-format cheat files

### 🌐 Browse & Download
- Curated catalogue of **109 entries** across texture packs, PNACH patches, cover art, cheats, and save files — every card is a specific downloadable file, not a category or search-results page
- **53 DeadOnTheInside Patreon entries** — every known HD texture pack and PNACH patch from the developer, covering 40+ popular PS2 titles (God of War, Kingdom Hearts, Final Fantasy X/XII, Shadow of the Colossus, Silent Hill 2/3, Devil May Cry, Resident Evil 4, Metal Gear Solid 2/3, Okami, and many more)
- **GBAtemp community packs with direct download** — e.g. DurinDragon's 3 Spyro: A New Beginning variants (6x+Extra Detail, 6x Only, 4x Anime), each with a one-click in-app MediaFire download
- **🔍 Scan GBAtemp/PS2-Home Post** button — paste any GBAtemp thread, GBAtemp Downloads page, or PS2-Home forum topic URL to auto-discover the author, game serial, and all download links; every link offers a one-click install
- **15 specific save file entries** — Sly 2 (PAL, GameSavedFiles), Bully (moataz / MediaFire RAR), ATV Off-Road Fury (jumper cable / PS2-Home), plus 12 popular PS2 games (Kingdom Hearts, FFX, God of War, GTA:SA, MGS3, RE4, SotC, Jak, R&C, DBZ BT3, Tekken 5, Persona 4) — all via GBAtemp Downloads with one-click scan support
- **RAR archive support** — `.rar` files are automatically extracted using the optional `rarfile` package + `unrar` tool; a clear installation guide is shown if the package is missing
- ZIP, 7z, and RAR imports reject link and special-file entries and stage extracted files before publishing. On platforms with descriptor-relative filesystem operations, publication also guards against parent-directory swaps. Allow temporary disk space for the extracted archive and destination copies; keep extraction destinations private while an import is running.
- **MediaFire auto-resolve** — MediaFire file-page links are automatically resolved to direct download URLs so they work with the built-in downloader
- **Browse** is the first panel after Dashboard for quick access
- Every catalogue card shows both **🌐 Visit Source** and **⬇ Download from URL** buttons
- **Source**, **author**, and **favorites-only** filter dropdowns
- **Content-type filter row:**
  - 💰 **Show Paid** — hidden by default; toggle to reveal subscription-only packs
  - 🔐 **Show Account-Required** — toggle to hide/show sources requiring a free or paid account
  - 🔧 **Show Incomplete/Partial** — toggle to show/hide WIP or partial-coverage packs
- Status badges on every card: **💰 Paid**, **🔐 Account**, **🔧 WIP/Partial** shown where applicable
- **Result count label** — "Showing X of Y entries" updates live as filters change
- **✖ Clear Filters** button — resets all filter controls in one click
- **Compact cards** — a remembered, denser view that keeps source/install actions and status badges visible; hover over a title for descriptions, context, and tags
- Empty results offer **Clear Filters** and **Reload catalogue** actions directly in the grid
- Search is debounced, tabs render on demand, and resizing reuses existing cards without restarting thumbnail downloads
- Async thumbnail loading per card — thumbnails loaded in background without blocking the UI
- ❤ **Favorite authors** toggle — mark authors you follow; favorites shown first
- Download cover art by game ID directly from GameTDB
- **Download from URL** — paste any HTTPS link (ZIP, 7z, PNACH, PNG); Google Drive share links auto-converted
- **🔧 Fetch PNACH from GitHub** — browse and install official PCSX2 widescreen patches
- Patch index/CRC checks run in the background and distinguish network/API failures from a confirmed missing CRC; checks never replace the full index
- CRC filtering is debounced, with **Clear Search**, shown/matching counts, and **Show More Patches** to reach results beyond the first 200
- Patch installs remain visible in Downloads after closing the browser, with library/history updates; existing PNACH files are never overwritten, and failed transfers leave them intact
- Patreon support banner links directly to the developer's creator page

### 🔍 Conflict Detection & Resolution
- Automatically detects file-level conflicts between enabled mods
- **Per-file resolution** — export selections with Texture Picker or Code Picker
- Prioritize or disable either whole mod; there is no persisted "Allow both" resolution
- Address-level PNACH conflict detection for overlapping patch addresses
- Visual conflict indicator per mod item
- PNACH address overlaps share cached detection results with inline indicators and the conflict review dialog; summary counts distinguish file-conflict pairs from address overlaps

### 👤 Author Quick Navigation
- **"See more by [author]"** button on every mod item — filters current panel to that author instantly
- **Cross-type navigation** from Mod Details dialog:
  - "Find PNACH by [author]" — navigates to PNACH panel pre-filtered
  - "Find textures by [author]" — navigates to Texture Packs panel pre-filtered
- Author filter dropdown in every mod panel

### 🔎 Game Serial Recognition
- Automatically detects PS2 game serials (SLUS/SCUS/SLES/SLPS/SLPM/SLCD/SCPS and more) from filenames and file contents
- 390+ built-in serial → game title lookups
- Used for cover art naming, thumbnail fetching, and display in mod items

### 🔔 Update Checking
- **"🔔 Updates" toolbar button** in every mod panel — checks mods with source URLs in that panel. GitHub latest releases with numeric dotted versions (such as `v1.2.3`) are compared; unsupported versions, sources, and failed checks are reported as unknown rather than up to date. Existing update badges are retained when a check is unknown.
- Background check on startup for mods with a GitHub Releases source URL
- Status-bar notification when updates are found

### ⚙️ Settings & Setup Wizard
- Guided setup wizard on first launch
- Setup pages scroll and the wizard sizes itself to the available display area; the sidebar switches to accessible icon navigation in narrow or short windows
- Setup changes become active only after a successful Finish; closing or skipping discards the wizard's path edits. Optional folder creation also waits until settings are saved
- Auto-detection of PCSX2 config sub-folders
- All paths configurable individually
- Setup completion lists unconfigured destinations and explains which features need Settings before use
- Settings show inline folder guidance, unsaved-change feedback, and Revert Changes; optional paths may stay blank
- Favourite-author changes from Discover are reconciled with any unsaved Settings edits
- Saving confirms inline without an extra dialog, and failed saves leave the active configuration unchanged
- Library scans run on request instead of on every path edit or settings reload

### 🏠 Dashboard Workflows
- One-click discovery, texture import, URL download, downloads/history, and settings actions
- Scrollable overview with a two-row statistics grid, including both PNACH patches and cheats
- First-use guidance when no mods are installed

### 📥 Downloads & History
- Direct downloads now have explicit, persistent multipart groups; group parts manually when needed, track each part and aggregate progress, pause/resume/cancel the group, and retry an individual failed part without replacing completed parts
- Numbered split ZIP, RAR `.partNN.rar`, and 7z `.7z.NNN` volumes are not extracted until every grouped part has completed and passed transfer integrity checks; archive extraction then applies the existing traversal, collision, resource-budget, and format-integrity protections
- **Settings → Completed downloads** offers Download only (default), Download and review installation, or Download and automatically install when safe. Automatic installation requires a supported, verified archive, reliable PS2 serial, safe managed-storage destination, complete multipart group, and no ownership conflicts; uncertain cases remain available for review
- Queue installs reuse the reviewed installation preparation, are recorded against the download/group identity, remain disabled, and never deploy automatically. Downloaded parts are retained when installation fails so users can review or retry without downloading again
- Fixture-based Qt workflow screenshots: [multipart queue and auto-install](docs/multipart-auto-install.png) and [installation preference](docs/download-install-preference.png); these do not represent live-source or Windows verification
- Downloads use temporary files so a failed transfer leaves an existing destination intact; incomplete unencoded transfers are rejected
- Unexpected partial/range responses are rejected instead of being installed as complete files; completed temporary downloads are synchronized before publication. Retry is a fresh transfer, not HTTP resume
- Active transfers keep stable rows while polling, with byte totals and large-file-safe progress; unknown totals stay indeterminate
- Downloading and installing are separate phases: a finished transfer is not yet a finished installation
- Direct URL downloads resolve links in the background, freeze request details while running, and show retry guidance without losing your entries
- The scrollable download dialog can **Continue in Background**: resolution, transfer, installation, history, and library refresh continue while the app stays open; closing is not cancellation
- Files are prepared off the UI thread; library registration is serialized on the UI thread so concurrent downloads and library edits do not race database saves
- If registration fails, **Retry Library Save** reuses the prepared files without another transfer; metadata stays frozen until saved or **New Download** is chosen
- Closing after a save failure or choosing **New Download** keeps the prepared folder for manual Import; its path is shown in the failure and history note (when history can be saved)
- The scrollable active list leaves history usable; active counts and **Open Source / Copy URL** provide quick access to the original HTTP(S) source
- Search names, source URLs, and notes alongside status, type, and partial serial filters
- Saved search and sorting: newest, oldest, name, or size; Game Save includes legacy and current records
- Debounced local filtering avoids re-reading the log while typing; visible history reloads when the log changes
- Malformed or unreadable history remains viewable as an empty/error state but is never overwritten by append, delete, or clear operations; fix or back up the log before retrying
- Two-line entries, scrollable details, visible-result counts, and one-click recovery from empty filters
- **Review Download…** opens a new, editable download from a selected history entry's name, type, serial, and HTTP(S) source; nothing starts automatically and the original record is kept
- History sources may be web pages: replace the file URL when needed; downloading again is not a resume or repair and can create a duplicate mod

### 🚀 Animated Splash Screen
- PS2 controller icon with pulsing glow ring and rotating accent arc
- Loading progress bar

### 💾 Managed-Content Backups
- **Backup Manager** searches archive names, notes, dates, and paths locally; sort by date, name, or uncompressed size, with counts and **Clear Filters** recovery
- Background listing, creation, restore, and deletion keep the dialog responsive; reload failures retain previous results but disable destructive actions until a successful reload
- Selection survives search, sorting, and reloads; scrollable plain-text details and **Copy Archive Path / Copy Last Result** make recovery information easy to keep
- Creating backups never replaces existing archives, even for repeated same-second requests; empty or partially created backups are reported explicitly
- Restore/delete require default-No confirmation. New backups record destination categories so restores follow current settings after folder renames; legacy archives match folder names. Ambiguous, unmatched, and unsafe paths are skipped
- Restore validates every archive entry before changing destinations, including duplicate-name entries, then reports restored, failed, and skipped files. Each restored file is staged and synchronized before replacement so partial writes and writeback failures leave that destination intact; earlier successful files remain restored if a later file fails. Successful restores may overwrite files, with no automatic undo. Close PCSX2 first; mod library flags and memory cards are not restored
- Restore rejects archives when multiple entries map to the same destination; preview shows affected destinations. Choose another backup or inspect the archive before retrying.
- Restores started in Backup Manager first create a recovery directory under `backups` with verified copies of existing mapped files and a `manifest.json` listing original destinations and previously absent files. The app checks available space for the recovery snapshot and largest per-destination staged file before writing; allow space for all existing mapped files in `backups` and a temporary restore file beside the destination. These estimates are best-effort and cannot account for quotas or concurrent disk use. If a check, snapshot creation, or synchronization fails, restore does not start. On a write failure, the app stops and attempts to roll back files already replaced, without overwriting destinations changed by another process. Check the result and retain the recovery directory until the restore is verified; rollback failures require manual recovery from its manifest. Snapshot files are synchronized before restore; directory synchronization is attempted where supported. In-process rollback cannot guarantee recovery from a crash, power loss, storage failure, or concurrent changes. Programmatic `restore_backup` callers must request `recovery=True` explicitly.
- **After an interrupted restore:** close PCSX2 and the manager before inspecting files. In the application's `backups` folder, locate the relevant `restore-recovery-*` directory and keep it and the original ZIP. Review its `manifest.json`: `file` entries name the saved copy and original destination; `absent` means no file existed there when the snapshot was made. Compare the current files before taking action, preserve any newer or uncertain data separately, and manually copy back only the saved files you intend to recover. Do not automatically delete files listed as absent: they may have been created or changed after the interruption. A missing or unreadable manifest means the snapshot may be incomplete; keep it and seek help rather than guessing which files to replace. After confirming the game and restored content work and no further recovery is needed, you may manually delete that specific recovery directory. This does not delete the original ZIP; retain any other snapshots still needed.
- **Restore Recovery Center** in Backup Manager lists retained restore snapshots in the background, with bounded, copyable diagnostics, affected paths and preserved backup filenames. Inspection is advisory: snapshot presence alone does not establish an interruption or prove recovery eligibility. On supported Linux installations, choose the original backup archive explicitly and confirm **Guarded Rollback** (defaults to No); snapshots are never automatically deleted.
- Recovery-enabled restores on Linux also record a per-file journal for the `recover_restore_snapshot` API used by guarded rollback. It requires the original archive, matching configuration and verifiable file identities, and refuses uncertain or externally changed destinations. Other platforms and older snapshots still require manual recovery. Journaling adds an extra disk sync per file.
- Keep the app open until file operations finish; closing the dialog is blocked during create/restore/delete. Restore integrity validation reads all archived payloads and may take time for large backups

---

## 🖥️ Screenshots

| Splash Screen | Dashboard | Memory Cards | Browse |
|---------------|-----------|--------------|--------|
| ![Splash](docs/screenshot_splash.png) | ![Dashboard](docs/screenshot_main.png) | ![Memory Cards](docs/screenshot_memcard.png) | ![Browse](docs/screenshot_browse.png) |

---

## 📋 Requirements

| Package | Version |
|---------|---------|
| Python | 3.11 + |
| PyQt6 | ≥ 6.6.0 |
| requests | ≥ 2.31.0 |
| Pillow | ≥ 13.0.0 |
| py7zr | ≥ 0.20.0 |
| rarfile | ≥ 4.0 |

The declared Python minimum is 3.11 because the required Pillow 13 release
requires Python 3.11 or newer; older Pillow releases have known security
advisories. CI targets Ubuntu with Python 3.11 and 3.12, plus Windows and macOS
with Python 3.11. Check the workflow results for actual platform status;
configuring a job does not establish compatibility. Packaged builds are
Windows-only.

Install all runtime dependencies:

```bash
pip install -r requirements.txt
```

---

## 🚀 Running from Source

```bash
git clone https://github.com/JosephsDeadish/PS2-Texture-and-mod-manager-.git
cd PS2-Texture-and-mod-manager-
pip install -r requirements.txt
python main.py
```

---

## 📦 Building a Windows Executable

A pre-built Windows `.exe` is attached to each published
[GitHub Release](https://github.com/JosephsDeadish/PS2-Texture-and-mod-manager-/releases).
Download and extract `PS2ModManager-Windows.zip`, then run
`PS2ModManager.exe` from the extracted `PS2ModManager` folder.

To build locally:

```bash
python -m pip install -r requirements.txt -r requirements-build.txt  # adds pyinstaller
python assets/generate_icons.py         # regenerate icon files
pyinstaller PS2ModManager.spec --noconfirm
# Output: dist/PS2ModManager/PS2ModManager.exe
```

The Windows build workflow runs for pull requests targeting `main`, pushes to
`main`, version tags, and manual runs. Download the ZIP from the workflow run's
**Artifacts** section; artifacts expire after 30 days. Version tags also create
a GitHub Release. Approving the separate **CI — Tests** workflow runs tests, not
the Windows build. Tag builds publish a durable release ZIP; non-tag workflow
artifacts are temporary and expire after 30 days.
The build workflow is configured to launch the extracted executable with
disposable data before upload and include a SHA-256 checksum alongside the ZIP.
Check the specific run to confirm the smoke test and artifact succeeded.

### Unreleased readiness notes

- Memory-card backups are synchronized and verified before save writes; raw
  individual-save transfers remain experimental and may damage card data.
- Linux recovery-enabled backup restores record an interruption journal for
  explicitly confirmed guarded rollback; other platforms remain inspection/manual-recovery only.
- The texture hash index reads legacy version 1 and saves version 2. Unreadable
  textures are not verified duplicates. Keep a copy of the index before using
  an older application version; the index can be rebuilt from unchanged texture
  files. Unreadable or unsupported-version indexes are never overwritten.
- The test matrix and Windows packaged-app smoke test require successful
  Actions runs before cross-platform or release readiness can be claimed.
- Mod-database saves synchronize staged JSON before replacing enabled flags
  and ownership records. This improves file durability, not global deployment
  rollback or cross-process exclusion; directory-entry durability is not guaranteed.
- A Linux/Python 3.12.3 warm-cache scan benchmark with 100,000 temporary
  4 KiB files across 1,000 game folders measured median lightweight scans
  of 6.58 → 2.54 seconds and full scans of 7.72 → 2.87 seconds (five runs).
  This measures scanning only, not a 1,000-mod database or Windows performance.
  Reproduce with `python -m tests.test_texture_scanner_performance --benchmark --compare --repeats 5 --profile`
  before committing scanner changes; the comparison uses the current `HEAD`.
- A separate Linux/Python 3.12.3 run on the same-size disposable fixture, with
  84,800 managed files and no mod database records, measured warm-cache median
  lightweight and full scans of 1.79 and 2.01 seconds respectively (two runs).
  No scanner optimization was measured in that run; timings are not directly
  comparable across machines or runs.

---

## 🧪 Running Tests

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
python -m pip check
export QT_QPA_PLATFORM=offscreen  # PowerShell: $env:QT_QPA_PLATFORM = "offscreen"
python -m unittest discover -q
```

On minimal Ubuntu/Debian installations, install the same Qt runtime libraries as
CI before starting Qt (offscreen still needs EGL):

```bash
sudo apt-get update
sudo apt-get install -y libdbus-1-3 libegl1 libgl1 libxkbcommon-x11-0 \
  libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-randr0 \
  libxcb-render-util0 libxcb-shape0 libxcb-xinerama0 libxcb-xkb1 libxcb-xfixes0
python -c "from PIL import Image; from PyQt6.QtWidgets import QApplication; app = QApplication([]); assert app.platformName() == 'offscreen'; print('Qt:', app.platformName(), 'Pillow:', Image.__version__)"
```

For focused real-widget checks, run these in **separate processes**; other
tests install Qt stubs and can contaminate a shared interpreter:

```bash
python -m unittest -v tests.test_setup_progress_ui.SetupProgressUiTests
python -m unittest -v tests.test_installed_scanner_lightweight.InstalledScannerLightweightTests
python -m unittest -v tests.test_navigation_focus_ui.NavigationFocusUiTests
```

CI checks that these suites run without skips. `tests/test_00_config_isolation.py`
is deliberately first in unittest discovery: it imports the shared test setup
even with `python -m unittest discover -s tests`, which otherwise imports test
modules as top-level modules. Keep it first so test configuration does not
point at the application's `config.json`. When using a custom `-p` pattern
with `-s tests`, include this bootstrap module or use package-qualified test
names instead.

For discovery diagnostics without executing the suite:

```bash
python -c "import unittest; loader = unittest.TestLoader(); suite = loader.discover('tests', top_level_dir='.'); print('discovered:', suite.countTestCases(), 'import errors:', len(loader.errors)); print('\n'.join(loader.errors))"
```

An import failure is represented by one failed test instead of the tests in
that module; class setup failures can also affect the number actually run.
For example, one Linux/Python 3.12 comparison found 4,826 discovered with Qt
working versus 4,751 with a deliberately broken EGL library, including 12
failed-import placeholders. This explains why counts can change when Qt is
unavailable, but does not establish an exact reconciliation of earlier 4,814
and 4,740 test runs made under different conditions and revisions.

CI targets Python 3.11 and 3.12 with Qt's offscreen platform.
Unit tests covering core logic, catalogue integrity, multi-part archive detection,
texture structure normalization, PNACH merging, memory card operations, and more.

If configuration or the mod database cannot be read, the original is preserved
as `config.json.corrupt` or `mods.json.recovery` before a later save replaces the
unreadable content. Numbered suffixes are used when a recovery copy already exists.

---

## 🗂️ Project Structure

```
PS2-Texture-and-mod-manager-/
├── main.py                    # Entry point (splash + app init)
├── requirements.txt           # Runtime dependencies
├── requirements-build.txt     # + pyinstaller for EXE builds
├── PS2ModManager.spec         # PyInstaller spec
├── assets/
│   ├── icon.svg               # PS2 controller SVG icon (source)
│   ├── icon.ico               # Windows multi-resolution icon
│   ├── icon_{16,32,48,256}.png
│   └── generate_icons.py      # Renders SVG → PNG + ICO
├── src/
│   ├── core/
│   │   ├── assets.py          # Asset path helpers (dev + frozen)
│   │   ├── config_manager.py  # Config load/save, PCSX2 path detection
│   │   ├── mod_manager.py     # Mod database + management logic
│   │   ├── game_registry.py   # PS2 serial detection + title lookup
│   │   ├── memory_card.py     # PS2 memory card read/write
│   │   ├── archive.py         # ZIP/7z extraction
│   │   ├── pnach.py           # PNACH parse, merge, conflict detection
│   │   ├── downloader.py      # HTTPS download + GameTDB cover art
│   │   └── updater.py         # Background mod update checker
│   ├── models/
│   │   └── mod.py             # Data models (ModInfo, AppConfig…)
│   └── ui/
│       ├── splash.py          # Animated startup splash screen
│       ├── theme.py           # Dark theme stylesheet
│       ├── widgets.py         # Reusable UI widgets
│       ├── main_window.py     # Main application window
│       ├── setup_wizard.py    # First-run setup wizard
│       ├── dashboard.py       # Dashboard panel
│       ├── mod_panel.py       # Generic mod management panel
│       ├── import_dialog.py   # Import/edit mod dialogs
│       ├── memcard_panel.py   # Memory card panel
│       ├── browse_panel.py    # Browse & download panel
│       └── settings_panel.py  # Settings panel
├── docs/
│   └── screenshot_main.png
└── tests/                     # Core and offscreen UI regression tests
```

---

## ⚖️ Legal Notice

PS2 Mod Manager does not host, distribute, or include any copyrighted game content,
BIOS files, or game ISOs. All mod resources are links to publicly available community
content. Cover art is downloaded from [GameTDB](https://www.gametdb.com) which provides
free cover images. Users are responsible for ensuring they have the right to use any
mods, patches, or saves they manage with this tool.

---

## ❤️ Support

If you enjoy PS2 Mod Manager, please consider supporting the developer:

[![Support on Patreon](https://img.shields.io/badge/Support-Patreon-f96854?logo=patreon&logoColor=white&style=for-the-badge)](https://www.patreon.com/DeadOnTheInside)
