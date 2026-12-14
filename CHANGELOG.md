# Changelog

All notable changes to aredn-timelapse-server are documented in this file.

## [2.3.5] - 2026-12-13

### Security
- Live view no longer needs go2rtc's API port (`1984`), which gives out every
  camera's password and lets anyone add streams. The public server on `8888`
  now passes through only go2rtc's player, its websocket (`/api/ws`, only for
  cameras the visitor may see, re-checked every 30 s) and its HLS files. Mesh
  browsers use the page's own origin. Stop publishing `1984` and `8554`.
- `/login?next=` could close the page's script block or send someone to
  another site after signing in. Both are blocked, and the session cookie is
  `Secure` when the site is reached over HTTPS.
- The public camera list didn't escape quotes in display names.
- Admin-role users could turn off or snapshot cameras not assigned to them,
  and change the site name or camera order (which dropped the cameras they
  can't see). Those two settings are now superadmin-only.

### Added
- `http_server.trusted_proxies`: behind Cloudflare Tunnel, the login lockout
  uses the visitor's address (`CF-Connecting-IP`) instead of locking a user
  out for everyone. Only believed on requests from a listed proxy.
- The launch editor's Plan ID is a dropdown of existing plans (with camera
  counts) plus **New plan…**, so cameras in a second plan no longer look
  unselected.

### Fixed
- The launch editor wrote `scheme: http` and `http_port: 80` for Reolinks,
  breaking cameras that redirect HTTP to HTTPS. Both now default to
  "Same as camera URL" and are only saved when set.
- The launch editor ticked "Keep HD stream if watched" for saved cameras that
  never had it set, which the backend treats as off.

### Performance
- The storage check re-read every photo's size every 5 minutes (about two
  minutes of disk reads per pass on 235k files). Folders whose files haven't
  changed for an hour are now remembered until they change.

## [2.3.4] - 2026-12-08

### Fixed
- A daily timelapse with only a few photos (for example the day a camera was
  renamed) failed with ffmpeg exit 222: the target-size bitrate cap came out
  above what libx264 accepts. The cap now tops out at 100 Mbit/s.

## [2.3.3] - 2026-12-08

### Fixed
- `https://` camera URLs failed the admin **Test** button and **Save** with a
  certificate error, because cameras (Reolink included) use self-signed
  certificates. The admin snapshot test, image-profile (day/night) requests
  and HTTP tour URLs now skip certificate checks like snapshot capture
  already did, unless the camera sets `verify_ssl: true`.

### Added
- A **Reolink API Snap (HTTPS)** snapshot template.

## [2.3.2] - 2026-12-04

### Fixed
- Sun Tracking's **Aim camera** test did nothing until that target had a
  tilt and zoom. It now turns to the bearing and keeps the camera's current
  tilt and zoom when no framing is set, so you can aim before framing.
- Turning tracking on without sunrise or sunset framing now says to set the
  framing first, or untick tracking to save the calibration on its own.

## [2.3.1] - 2026-12-04

### Security
- The public site served every file in `work_dir`, including `config.yaml`
  backups in `config_backups/` (camera passwords, admin password hashes, API
  keys) and `launch_workflow_state.json` (camera URLs with passwords). It now
  serves only the site's pages and assets, `cameras.json`, `photos/`,
  `launches/` and `lib/`; everything else is a 404, for HEAD requests too.
  If your public site is reachable from the internet, change your camera
  passwords.
- Passwords are removed from every log line and traceback, not only the
  ones that were sanitized by hand. Camera ffmpeg output written to camera
  logs is cleaned too, and Sunba-style `u=`/`p=` URL parameters are now
  recognised.

### Fixed
- In the camera dialog, typing a username or password didn't update the
  snapshot URL, and the RTSP URL stopped updating after the first
  character, so URLs were saved with the literal `USERNAME`/`PASSWORD`
  placeholders. Both now follow the credential fields, and the server fills
  any leftover placeholder from the credentials (or the saved password when
  the field is left blank), including for the Test button.

### Changed
- The ONVIF password in the camera dialog shows a fixed-length mask when one
  is saved, with a Show/Hide button. The saved password is only sent to the
  browser when Show is clicked.

## [2.3.0] - 2026-12-03

### Added
- Sun and moon tracking for PTZ cameras: hold on sunrise and sunset, follow
  the sun through the day, pan back overnight, and optionally stop for
  moonrise. Runs inside Fenetre using `astral`; set up per camera in the new
  admin **Sun Tracking** panel (calibration points, framing, bearing limits,
  test aim). Schedule and calibration ported from astro-ptz by Dan Malone
  (MIT). Tracking pauses during launches, after manual control and while
  PTZ is locked, and replaces the camera's tour.

## [2.2.6] - 2026-12-01

### Fixed
- "Save to config.yaml" emptied every list in the advanced editor (for example
  `cors_allow_origins`, `camera_order`, a plan's `match.locations`). Since
  2.2.0's collapsible sections, list items sit inside a wrapper the save
  code didn't look into. Lists of plain values inside nested settings were
  also saved as objects.
- Saving the launch editor dropped per-camera settings it doesn't show, such
  as `record.rtsp_url` (sub streams), `record_method` and `reencode`. They're
  now kept.

## [2.2.5] - 2026-12-01

### Fixed
- A config save could wipe most of `config.yaml`. Saves rewrite the
  bind-mounted file in place, and a login check that read it mid-write saw a
  truncated file with no users section, added a default `admin` account, and
  saved the half-file back. In production this left only the first half of
  the cameras, and fenetre wouldn't start on the next restart. Config reads
  and writes now take a file lock (`fenetre/config_file.py`), and the
  default-admin check leaves a config with no `global` section alone instead
  of overwriting it.

## [2.2.4] - 2026-11-30

### Added
- Launch holds and scrubs: around a matched launch the schedule is checked
  every 5 minutes (`near_launch_refresh_s`). If the launch moves 15 minutes or
  more after recording started, or gets a new time after the recording ended,
  the recording is stopped, that launch's footage deleted, and the launch
  recorded again at the new time. Shorter holds just extend the recording.
  A launch that drops off the schedule mid-recording is stopped and its
  footage kept. Previously a scrub left recorders running until the new
  launch time, or indefinitely if the launch disappeared.
- "Map key" field in the admin Site section for a CARTO basemaps API key
  (`global.ui.carto_api_key`), which the camera map's dark theme now needs.

### Fixed
- The camera map in dark mode showed "API KEY REQUIRED" tiles, since CARTO now
  requires a key. Without a key, dark mode now uses the light OpenStreetMap
  tiles. Based on upstream 00bb1bc.

## [2.2.3] - 2026-11-30

### Added
- Day/night button on the Launch Dashboard and on the admin pages
  (configuration, launch dashboard, visual crop tool), matching the camera
  page: it shows the mode it switches to and remembers the choice. The
  admin pages get a night theme; it's generated from the light rules in
  `static/admin/style.css`, so edit those rules rather than the generated
  block at the end of the file.

### Fixed
- The camera list no longer depends on the map library. Leaflet now loads in
  the background from unpkg with a 10-second timeout. If it can't load
  (viewers on the mesh without internet, or a slow or down CDN), the list
  still shows and the map button is disabled. Based on upstream af6a276.
- Reolink SD downloads: searches are split at midnight, because the camera's
  Search returns nothing for a range that crosses midnight. A launch near
  midnight local time would have found no recording to download.

## [2.2.2] - 2026-11-29

### Fixed
- Low-res launch recordings could stop partway through in Chrome
  ("could not be played"): over a lossy link the camera's sub stream can
  carry truncated keyframes that Chrome's decoder rejects. Finished
  recordings at 720p or below are now re-encoded (`record.reencode`,
  default `auto`; `always`/`never` to override), which takes seconds at
  that size; larger streams are only remuxed.

### Changed
- Launch recording links carry `?v=<modified time>` and unversioned launch
  files are sent `no-cache`, so a CDN in front of the site (Cloudflare
  caches MP4s for hours by default) doesn't keep serving a copy from before
  the recording was merged or re-encoded.
- A launch recording that was restarted is joined back into one file per
  camera, and multi-file Reolink SD downloads into one `-sd.mp4` file.
- Past Launches: pick a launch from a dropdown; each launch shows its name
  and launch time (saved as `launch.json` next to the recordings) instead
  of the schedule ID; each camera lists short "Low-res recording" /
  "High-res recording" links.
- The day/night button shows the mode it switches to: a moon in day mode,
  a sun in night mode.

## [2.2.1] - 2026-11-29

### Fixed
- Launch recordings and timelapse MP4s stopped playing after a couple of
  minutes ("cannot be played"): the server ignored HTTP `Range` requests,
  which browsers use to stream and seek video. It now answers with
  `206 Partial Content` and advertises `Accept-Ranges: bytes`.
- Past Launches hid SD-card downloads (`-sd-01.mp4`, ...) and restarted
  recorder parts (`-part2.mp4`, ...): their filenames weren't mapped back
  to a camera, so the visibility check treated them as an unknown camera.

## [2.2.0] - 2026-11-29

### Fixed

- `local_rtsp` launch recordings were lost entirely if ffmpeg was killed
  or the container restarted mid-launch (a plain MP4 is unreadable until
  its index is written at the end), and a dropped RTSP session ended the
  recording for the rest of the window. Recordings are now written as
  fragmented MP4 (playable up to the last second written), converted to a
  regular MP4 after the window, ffmpeg gives up on a stalled stream after
  `record.rtsp_timeout_s` (default 20 s), and a recorder that ends early is
  restarted as `-part2.mp4`, `-part3.mp4`, ... for the rest of the window.
  A recorder whose file stops growing for 45 s is restarted too (on a
  congested mesh link the RTSP session can stay open with no video
  arriving), and restart parts that never got any video are removed.
- Reolink SD-card downloads are streamed to disk (they were held in memory,
  which a long continuous recording could push past the container limit),
  remuxed to faststart MP4, and stay due for 6 h after the launch window
  instead of 1 h so slow one-at-a-time pulls over the mesh don't expire.
  Reolink launch requests also follow the camera's `verify_ssl` (default
  off, like snapshot capture), so self-signed HTTPS cameras work.

- Launch actions could fire up to `refresh_interval_s` late (15 min on
  the production config), so a recording meant to start 60 s before
  launch could miss it. Due actions are now checked every 15 s; the
  schedule is still downloaded at most once per `refresh_interval_s`,
  cached on disk (`launch_schedule_cache.json`), shared with the
  dashboard preview, and reused when a download fails or times out
  instead of aborting the whole run.
- Setup actions (aim, pause tour, start recording) are skipped once the
  launch window is over, wrap-up actions after an hour, and a failing
  action is retried at most 3 times instead of forever.
- Startup took about 3 minutes on a large archive before the archive,
  timelapse and launch threads started, because the stale-file cleanup
  globbed every day folder twice (a full listing of every photo). It now
  lists each folder once, the "has photos" check stops at the first JPEG,
  the scan runs in the background, and the launch workflow thread starts
  right away.
- Launch automation silently stopped working when its state file was left
  empty (e.g. the process was killed mid-save): every run failed to parse
  it, so no launch was scheduled or recorded and Past Launches stayed
  empty. An unreadable state file is now set aside with a warning, and
  the file is written atomically.
- The admin Storage panel took 30+ s on large archives (it walked every
  file twice). It now walks once in the background, caches the result for
  10 minutes, shows the last count immediately, and Refresh recounts.
- The timelapse player loaded hls.js `@latest` from a CDN on every view;
  it's now pinned and only loaded for HLS playlists that need it.
- The Previous Timelapses dropdown was slow to appear. Every open page
  asked for all cameras' archive lists on load and again every minute, and
  each request listed whole day folders (thousands of JPEGs) on disk. The
  page now fetches a camera's list only when its card is opened and keeps
  it for 15 minutes without resetting an open dropdown; the server checks
  only the possible `<date>.<ext>` file names and caches each camera's list
  for 5 minutes (refreshed at once when a new day folder appears).
- Saving a camera from the guided Edit Camera dialog no longer clears its
  `disabled` flag (the dialog has no Disabled control, so it was dropped).
- Public camera page rendering blank. The page loaded Leaflet and
  Leaflet.markercluster from unpkg without a version, and
  Leaflet.markercluster 2.0.0 (published 2026-11-25) is an ES module that
  fails as a classic `<script>`, so `list.js` stopped before drawing any
  cameras. Both libraries are now pinned (`leaflet@1.9.4`,
  `leaflet.markercluster@1.5.3`), and the page falls back to unclustered
  map markers if the clustering plugin is ever unavailable.
- The archiver no longer re-encodes short days' daily timelapses forever.
  It used to count a timelapse as present only if it was over 1 MiB, so a
  day with few photos (a camera that was offline most of the day) produced
  a valid but small video, looked "missing", and was re-queued and
  re-encoded on every archive pass (~every 13 minutes), keeping CPU and
  disk busy and never archiving the day. Any non-empty file now counts.

### Added

- `record.record_method: schedule` for Reolink cameras without
  `SetManualRec` (e.g. RLC-811A): the launch turns on the continuous row of
  the camera's SD-card schedule at the start of the window and off at the
  end, leaving motion/AI recording untouched, then downloads the window.
- Launch recordings (`local_rtsp`) now include the camera's audio,
  converted to AAC; `record.audio: false` turns it off.
- Timelapses and launch recordings open in the player page, which has a
  Back button (to the camera list or launch dashboard you came from) and
  a Download link, instead of a bare video URL with no way back.
- The admin page's System, Storage, Cameras and Launch Automation panels
  can be collapsed from their headings; the choice is remembered in the
  browser, and the System panel stops polling while collapsed.
- System panel at the top of the admin page, refreshed every 5 s while
  the tab is visible: container CPU and memory (against the Docker limit,
  with 5-minute trend lines and out-of-memory kill count), host free RAM
  and load, cameras capturing, image-job slots in use, running encodes,
  timelapse queue length, and the top processes in the container. Backed
  by `GET /api/system/stats` (cgroup v2 and /proc; no new dependencies).
- Camera maintenance mode. **Down for maintenance** (with an optional note)
  in the admin camera editor, or `maintenance: true` / `maintenance_note`
  in `config.yaml`, pauses a camera's captures and timelapses while keeping
  it on the main page with its last snapshot and a "Down for maintenance"
  badge. Its past timelapses stay browsable; its go2rtc live view is
  dropped. The admin camera list tags maintenance and disabled cameras.
- `timelapse.daily_timelapse.target_size_MB` (default `20`) caps each daily
  timelapse's peak bitrate from the day's frame count so the file lands at
  or under that size, keeping archive clips watchable over the mesh.
  `0` disables it.

- Memory blow-ups with many high-resolution cameras. Every camera thread
  decoded, post-processed and saved its full-resolution frame at the same
  time (a 4K frame peaks at ~130 MB through that pipeline), and each thread
  then held that frame through its sleep only to compute SSIM on a 50x50
  crop. With ~27 cameras that pushed the process past 2 GB within seconds
  of startup. Now:
  - `global.max_concurrent_image_jobs` (default `4`) bounds how many cameras
    work on a decoded frame at once. Network fetches stay outside the limit,
    so slow mesh downloads still run in parallel.
  - Camera threads keep only the small SSIM reference between captures and
    drop the full frame once it is saved.

### Changed

- The admin page's raw config editor is now collapsed behind a Show button,
  starts with every section collapsed, and no longer repeats the cameras
  and users sections, which have their own guided editors. Saving from it
  keeps cameras and users exactly as loaded.
- Camera order in the admin page is set by dragging a handle on the right
  of each row (mouse or touch; arrow keys on a focused handle) instead of
  Up/Down buttons.
- Each camera row in the admin page has an On/Off switch that sets or clears
  `disabled: true` and saves immediately (new `PUT
  /api/camera/<name>/enabled`).
- The Docker image sets `MALLOC_ARENA_MAX=2` to limit glibc malloc arena
  fragmentation across the per-camera capture threads. Measured with 12
  concurrent 4K captures: 1121 MB peak before, 445 MB with this plus the
  default image-job limit.

## [2.1.2] - 2026-09-03

### Changed

- The "Previous Timelapses" dropdown once again opens the selected date
  with a single tap/selection, on every device -- no separate "Open
  timelapse" link to tap afterward. It now navigates in the same tab
  (`window.location.assign()`) instead of a new one: iOS (Safari, and
  every other iOS browser, since Apple requires them all to use WebKit)
  does not treat a `<select>` change event as a strong enough user
  gesture to authorize `window.open()`, so a new-tab request from there
  is silently blocked no matter what triggers it. Same-tab navigation
  from that event has no such restriction and is the classic
  cross-browser "jump menu" pattern, so a single tap now works
  reliably everywhere, iOS included. (The 2.1.1 changelog entry below
  blamed this on `location.assign()` itself being ignored on iOS; that
  was actually a stale-cache artifact -- see 2.1.1's third fix -- not a
  real restriction, hence this revert to the simpler one-tap flow.)

## [2.1.1] - 2026-09-03

### Fixed

- iOS Safari/Firefox: the timelapse player's native-HLS branch now sets the
  video source to the original `.m3u8` playlist URL instead of an in-memory
  `blob:` snapshot, which iOS's native HLS player silently refused to play
  (showed a crossed-out play icon with no error). The blob-snapshot approach
  is kept for the hls.js (desktop) branch. The player's status text now
  reads "Loading…" until playback actually starts (`canplay`/`loadedmetadata`)
  instead of claiming "Playing…" prematurely. (#3)
- iOS Safari/Firefox: selecting a date from a camera's "Previous Timelapses"
  dropdown now reveals a real "Open timelapse" link (`<a target="_blank">`)
  instead of navigating via script. iOS ignores both `window.open()` and
  `window.location.assign()` when triggered from a `<select>` change event,
  so navigation now happens on the link's own tap, which iOS recognizes as
  user-initiated. (#4)

## [2.1.0] - 2026-08-24

### Added

- Per-camera map privacy control in the guided admin camera editor: a
  "Show approximate location only (privacy circle)" toggle and radius
  field, so this no longer requires hand-editing `config.yaml`.
- README credit to [matfra/fenetre.cam](https://github.com/matfra/fenetre.cam),
  the project this one was originally forked from.

### Changed

- The default map privacy radius is now 1200m (was 1000m).
- The public map's cluster/marker behavior was reworked twice this
  release based on testing: cameras with a privacy circle first lost
  their pin entirely (to stop it from looking like an exact-location
  marker), then got a pin back -- pins are genuinely useful for
  spotting multiple cameras at a glance, especially on mobile -- but
  now placed at a per-camera-stable, pseudo-random point inside the
  circle instead of at its exact (already server-jittered) center.
- The public map no longer does a full rebuild of every marker/circle
  on every ~60s auto-refresh when camera positions haven't changed,
  which was likely responsible for it feeling laggy at times.
- Fenetre's own `cameras.json`/`api/cameras` responses can now be
  fetched cross-origin (CORS) from configured allowed origins, needed
  for a deployment to be linked from another site's camera map (e.g.
  fenetre.cam's `linked_deployments`).

### Fixed

- The GHCR container build workflow never actually triggered on
  `Main` due to a branch-name case mismatch (`main` vs `Main`); the
  `latest` image tag was not being built from it.

## [2.0.0] - 2026-08-23

This is the first release since 1.0.0 and folds in everything developed on
the WIP branch: admin dashboard authentication and roles, PTZ/ONVIF control,
go2rtc live view, rocket launch recording automation, and a round of
security and reliability fixes. Bumped to a new major version rather than
1.1.0 because of two breaking changes below, not just the volume of change.

**Breaking changes:**

- **The container now runs as a non-root user.** An existing deployment
  upgrading from a pre-2.0 (root-only) image will hit permission errors on
  its bind-mounted media/config directories until they're re-owned by the
  new non-root user. See "Upgrading From An Older, Root-Only Image" in
  README.md before upgrading a running deployment.
- **The admin dashboard now requires authentication.** Previously open,
  it's now gated behind HTTP Basic Auth, with an `admin`/`admin` superadmin
  account bootstrapped on first startup if no `users:` block exists in
  config. Change that password immediately after upgrading.

### Added

- Admin dashboard with HTTP basic auth, persistent config-backed users, and
  four roles (`superadmin`, `admin`, `operator`, `viewer`) with per-user PTZ
  camera assignment.
- Guided camera add/edit UI, vendor URL templates (Reolink, Sunba, generic
  RTSP), and a raw configuration editor for advanced changes.
- PTZ camera control over ONVIF: presets, nudges, tours, live aiming preview,
  and per-user PTZ locking.
- go2rtc integration for low-latency live view (WebRTC/HLS), with per-camera
  transport and playback controls and Cloudflare/multi-host stream URL
  support.
- Rocket launch workflow: scheduled launch tracking, per-camera launch
  plans, a public launch dashboard, Reolink/local RTSP launch recording, and
  a manual test-recording tool for cameras whose vendor API doesn't support
  triggering a real test recording.
- Configurable media storage location with admin-triggered migration, and
  optional automatic storage pruning with per-camera and global size caps.
- Self-service password changes, and public/private site visibility
  controls with per-camera visibility.
- Optional TLS support for the MQTT integration.
- Config change protection: saves are rejected with a clear error if the
  config file changed on the server since the page was loaded, instead of
  silently overwriting that other change.

### Changed

- The container now runs as a non-root user.
- Config backups (written on every admin save) now live under
  `work_dir/config_backups/` instead of beside `config.yaml`, so they
  actually survive a container redeploy under the standard single-file
  bind-mount setup -- previously they were silently lost on every restart.
- Browsing a camera's photos for a specific day (`/photos/<camera>/<date>/`)
  works again; a blanket directory-listing block introduced for camera-name
  privacy had also caught this one legitimate case.
- Launch recording dashboards no longer show camera recording paths, and
  in-progress recordings are excluded from launch history until complete.
- `global.storage_management.camera_max_size_GB` no longer defaults to a
  value when unset -- a deployment that already had storage management
  enabled would otherwise start pruning cameras against a limit it never
  configured.

### Fixed

- Admin-role accounts are now scoped to the cameras assigned to them (via
  their PTZ camera list) across every camera-control endpoint -- PTZ preset
  loading, camera add/edit/rename, Reolink and local-RTSP launch-recording
  test actions, and the manual test-recording tool -- closing several gaps
  where an admin-role account could act on cameras that were never assigned
  to them.
- `GET /config` no longer returns every camera's credentials and the full
  user list (including password hashes) to non-superadmin accounts; the
  whole-config editor (raw config tab, launch workflow tab) is now
  superadmin-only.
- A camera that goes permanently unavailable now triggers its configured
  `unavailable_command` again -- an earlier reliability change (retrying
  captures indefinitely instead of restarting the capture thread) had
  silently broken that alerting path.
- Fixed a race where a PTZ preset move could be reported "settled" before
  the camera had actually started moving, by waiting briefly before the
  first status poll.
- Fixed an RTSP URL corruption bug in the go2rtc source builder when a
  camera's password contains a literal `#`.
- Added missing credential parameter names (`api_key`, `apikey`, `secret`,
  `access_token`) to the log/URL sanitizer's redaction list.
- Fixed brute-force lockout, CSRF protection, and a `javascript:` URL XSS in
  the go2rtc live-view iframe on the admin dashboard.
- Numerous PTZ, go2rtc, camera-editor, and timelapse scheduling fixes; see
  commit history for detail.
- Logging out of the admin dashboard now actually logs you out. HTTP Basic
  Auth credentials are cached by the browser itself, not by the server, so
  the previous `/logout` (which only cleared cookies/storage) left the
  browser silently re-sending the old credentials on the next request.
- The public site's login is now a modal dialog (with a close button,
  click-outside, and Escape to dismiss) instead of an inline field bar, to
  match the admin dashboard's login experience and make it clearer that
  you're being asked to log in.

### Security

- Restricted camera command-execution fields (`local_command`,
  `unavailable_command`, which run unsandboxed on the server) to
  superadmin accounts.
- Added camera-visibility and PTZ-lock authorization checks that were
  missing on several endpoints.
- Verified the go2rtc binary's checksum at image build time and pinned
  minimum-safe dependency versions.
- The public site's `/api/auth/login` now has the same per-username+IP
  brute-force lockout (10 failed attempts / 15 minutes) the admin dashboard
  login already had; previously it had no rate limiting at all.
