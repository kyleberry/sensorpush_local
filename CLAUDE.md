# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Full pre-push check (tests + all linters)
uv run pytest tests/ && uv run black --check --target-version py313 custom_components/ tests/ scripts/ && uv run isort --check-only custom_components/ tests/ scripts/ && uv run flake8 custom_components/ tests/ scripts/ && uv run pylint custom_components/ tests/ scripts/ && uv run mypy

# Install with test dependencies
uv sync --extra test

# Run all tests
uv run pytest tests/

# Run a single test file
uv run pytest tests/test_init.py

# Run a single test
uv run pytest tests/test_init.py::test_function_name

# Run with coverage (shows missing lines)
uv run pytest tests/ --cov=custom_components/sensorpush_local --cov-report=term-missing
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for full contributor workflow.

Tests run with `asyncio_mode = "auto"` — all async tests are automatically handled.

### Expected log noise in tests

The following ERROR lines appear in every test run and are benign — do not chase them:
- `habluetooth.scanner: Failed to force stop scanner: 'NoneType' object has no attribute 'send'` — BLE scanner teardown in the test harness
- `homeassistant.config_entries: An entry with the id mock_entry_id already exists` — fixture reuse across tests that share an entry ID

`tests/conftest.py`'s `expected_lingering_timers` fixture tolerates `BaseHaScanner`'s recurring expire-devices timer not always being cancelled by the harness's `enable_bluetooth` fixture across homeassistant/habluetooth version combinations — see the fixture's docstring for the upstream issue. Not observed as of `homeassistant==2026.11.1` with `pytest-homeassistant`; kept defensively.

## Architecture

This is a Home Assistant custom integration that provides 100% local Bluetooth monitoring for SensorPush environmental sensors via Bluetooth proxies.

### Core Components

**`custom_components/sensorpush_local/coordinator.py`** holds `SensorPushCoordinator` (extends `DataUpdateCoordinator`) and the typed `SensorPushConfigEntry` (`ConfigEntry[SensorPushCoordinator]`). **`__init__.py`** sets the integration up: `async_setup` registers the action, `async_setup_entry` creates the coordinator and stores it in `entry.runtime_data` (not `hass.data`), and `async_unload_entry` only unloads the platforms. Together they:
- Discovers SensorPush devices dynamically: every device owned by a config entry of the core `sensorpush` integration (`devices.async_get_source_devices`), not by manufacturer name
- On setup, calls `devices.async_remove_duplicate_devices` before forwarding the sensor platform — see **Device ownership** below
- Performs GATT audits on a fixed daily schedule at a configurable hour (default 3:00am local time), registered via `async_track_time_change` (`update_interval` is `None`). The hour is read from `entry.options.get(CONF_DAILY_AUDIT_HOUR, DEFAULT_DAILY_AUDIT_HOUR)`. The `_handle_daily_audit` callback is decorated with `@callback` — this is required for task scheduling to stay on the event loop; omitting it causes HA's thread-safety checker to raise a `RuntimeError` and silently drop the task. The unsub callback goes to `entry.async_on_unload`, so it runs only after the platforms unload successfully.
- Schedules the initial audit as a background task on setup (not blocking — `async_config_entry_first_refresh` is intentionally not used; GATT connections take 10–45s per device and would exceed HA's stage 2 bootstrap timeout). The task is `coordinator.async_startup_audit` (SENS-46): it waits until a connectable scanner has heard every sensor, up to `_STARTUP_WAIT_SECS` (5 min), and entities keep their saved readings meanwhile. ESPHome proxies connect after startup, and an audit that ran before them failed every sensor at once and left them all unavailable until 3am. Sensors still unheard at the limit are audited anyway, so they go unavailable. The 3am recurring schedule is separate from this and fires independently each day.
- Exposes a `sensorpush_local.run_audit` action to trigger manual audits. It's admin-only (`async_register_admin_service`, SENS-29): an audit opens a GATT connection to every sensor, and hacs/default reviewers ask for admin services on actions like that. Calls with no user, such as from automations, still pass; a script run by a non-admin carries that user and is refused. It's registered in `async_setup`, once per integration rather than per entry (Quality Scale `action-setup`, SENS-22), so it stays registered while the entry is unloaded and raises `ServiceValidationError` then. `CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)` comes with `async_setup`; hassfest requires it. Initial, daily and manual refresh tasks all use `entry.async_create_background_task`, so Home Assistant cancels and waits for them when the entry unloads. The manual service awaits its task, preserving blocking-call behavior. Unload cancellation becomes a `HomeAssistantError` for the service caller; cancellation of the caller itself still propagates as `CancelledError`. Unsubscribing the daily timer prevents future callbacks; entry task ownership also stops an audit already in progress (SENS-18).

**`audit_device()`** reads two GATT characteristics (Model and Battery UUIDs in `const.py`) and applies hardware-generation-specific voltage math:
- **HT1 (legacy)**: `((raw & 0x7FFF) + 2140) / 1000` V — detected by a 4-byte model characteristic response. Bit 15 is a flag, not part of the reading (SENS-24): HT1s set it once the battery runs low (seen at about 2.85–2.9 V), and the reading stops changing while it's set. Unmasked, it read as ~35.5 V. It's exposed as the `battery_flag` attribute, and `raw_value` keeps the unmasked value. `_decode_battery` does this math. The `+2140` offset isn't documented by SensorPush, but it matches a multimeter (2026-11-29): two HT1 cells read 2.93 V and 2.95 V out of the sensor, against 2.85 V and 2.87 V from this formula. Those 0.08 V lower readings are expected, because the sensor measures under load. wxfield/ha-sensorpush-ht1's `raw * 3.6 / 1024` would give about 2.5 V for the same raws, so don't switch to it.
- **HT.w / HTP.xw (modern)**: `raw_mv / 1000` V

**HT1 clock (SENS-35):** `_sync_clock` also reads `CHAR_CLOCK` (`ef090008`, uint32 LE Unix seconds) in the same connection, HT1s only. After a power loss the clock reads 0, and the HT1 keeps advertising its service UUID without manufacturer data, so core `sensorpush` entities keep their last values ("frozen"). When the clock is more than `_CLOCK_TOLERANCE_SECS` (300) off, it writes the current time. A reset (0) logs a warning, and readings resume within seconds. Plain drift logs at info: the first 1.1.0b1 audit found HT1 clocks 1-2.5 h fast after about 7 months with no gateway, and those sensors were still sending readings. Result keys: `clock_offset`, and `clock_set_at` when it wrote, which `_async_update_data` carries forward. Clock failures are caught and don't fail the battery audit. SensorPush gateways and the app used to set the clock. Inside HA, the empty adverts can't be seen: habluetooth merges them with the previous manufacturer data and skips callbacks for unchanged adverts.

**Stale watcher (`stale.py`, SENS-35):** `coordinator.stale_watcher` (`StaleWatcher`) is checked once at setup and then every 5 minutes (`async_track_time_interval` in `async_setup_entry`). It watches only HT1s, meaning MACs whose `coordinator.data` says `is_legacy`. It compares `async_last_service_info(..., connectable=False).manufacturer_data` with what it saw last time: an HT1 encodes its readings in the manufacturer ID, so a working one adds an entry every 60 s. That merged dict is per scanner, and it changes whenever another proxy takes the device over, so the watcher keeps one history per scanner source and counts only an entry that wasn't in that source's data at the previous check (SENS-39: a handoff an hour into 8E93's freeze restarted the 2 h clock). It compares every scanner that hears the sensor (`async_scanner_devices_by_address`), not just the owner, and drops sources that no longer hear it. If it compared only the owner, a proxy taking the sensor back could still hold readings from before the freeze that the watcher never saw from it (SENS-41: that cleared 8E93's flag five minutes after it was set). A counted reading logs its sources at debug, and the "sending readings again" info line names the sources, the new entries (manufacturer IDs in hex), the time since the last change and since the last clock check, so a false recovery can be told from a real one. If that data is unchanged for `STALE_AFTER` (2 h; healthy HT1s repeated readings for up to 84 min in six months of data, and 56 times for over 30 min) while the device is still in Bluetooth's history, the MAC goes into `stale_watcher.stale` and the watcher returns it for a fix. `coordinator.async_fix_stale` runs `audit_device` under `_audit_lock`, which sets the clock, and is skipped while an audit pass runs. Each sensor gets at most one fix connection every `FIX_COOLDOWN` (6 h), since connections cost weak cells. A sensor Bluetooth no longer hears is dropped, not marked stale. `_apply_result` is shared by the audit pass and the fix. **`binary_sensor.py`** adds a "Readings stale" `PROBLEM` entity per HT1. It's added when coordinator data first identifies the sensor as an HT1 (a coordinator listener), and is unavailable until the watcher has seen its advertisements.

RSSI is obtained from `bluetooth.async_last_service_info(hass, mac)` before connecting — `BLEDevice.rssi` was removed in newer bleak/habluetooth. After a successful read, the raw `source` identifier from `service_info` is resolved to a friendly name via `bluetooth.async_scanner_by_source(hass, source)` — this covers both local adapters (`hci0`) and ESPHome Bluetooth proxies (identified by MAC). Falls back to the raw identifier if the scanner is not found.

**Repairs:** each audit calls `_async_update_issues`, which raises the `sensorpush_not_set_up` repair when there's no core `sensorpush` config entry and clears it once there is; `async_remove_entry` also deletes it, since no audit runs after the entry is gone. There's deliberately no repair for a missing connectable scanner: ESPHome proxies connect after startup, so the startup audit would raise it on a working system. `run_audit` errors use translated exceptions (`not_loaded`, `audit_cancelled`); tests check `translation_key`, not the message.

**`custom_components/sensorpush_local/sensor.py`** — `SensorPushVoltageSensor` pulls from coordinator cache keyed by MAC address. The entity's name comes from `strings.json` through `_attr_translation_key = "battery_voltage"` ("Battery voltage"; keep `strings.json` and `translations/en.json` identical, since custom integrations load only the latter). It's `EntityCategory.DIAGNOSTIC` and defaults to 2 decimal places via `_attr_suggested_display_precision`. Extra state attributes include `rssi_at_read`, `proxy_source`, `raw_value`, `temp_at_read` (raw `uint16` from device — units are device-dependent, not calibrated °C), `last_audit`, and `model_type`.

`async_setup_entry` registers an `EVENT_DEVICE_REGISTRY_UPDATED` listener with `devices.async_track_source_devices` (shared with `binary_sensor.py`) and passes its unsubscribe to `entry.async_on_unload`. On `create` of a device owned by a `sensorpush` entry, it adds an entity without requiring an integration reload; deduplication is handled by checking HA's entity registry (`async_get_entity_id`) rather than an in-memory set. On `remove`, it deletes our entity once no core SensorPush device with that MAC remains — deferred with `hass.loop.call_soon`, because HA is still dispatching the entity registry update that detaches our entity, and removing it mid-dispatch makes that update raise.

**`custom_components/sensorpush_local/devices.py`** — Device discovery (`async_get_source_devices`, `mac_from_identifiers`), the device add/remove listener both platforms use (`async_track_source_devices`), and duplicate clean-up (`async_remove_duplicate_devices`).

### Device ownership (HA 2026.8+)

Since HA 2026.8 a device belongs to exactly one config entry; identifiers are only unique per config entry. The SensorPush devices are owned by the core `sensorpush` integration. This integration **must not own devices**:
- `SensorPushVoltageSensor` links to the core device by setting `self.device_entry` in `__init__`. Do not set `_attr_device_info` — any `DeviceInfo` creates a separate device owned by this config entry, which shows up as a duplicate of the sensor.
- HA's 2026.8 registry migration split every previously shared device into one copy per config entry, leaving each sensor duplicated. `async_remove_duplicate_devices` runs HA's `helper_integration.async_remove_helper_devices` once per core device to relink our entities and delete our copy, then removes any remaining device this entry owns (orphans whose core device is gone — their entities go with them).

**`custom_components/sensorpush_local/config_flow.py`** — Single-instance only; no user input beyond clicking through. Exposes an `OptionsFlowHandler` with two configurable fields: `daily_audit_hour` (0–23, default 3) and `max_retries` (0–5, default 2), rendered as integer number boxes. Changing options triggers an entry reload via `entry.add_update_listener` → `_async_reload_entry`.

**`custom_components/sensorpush_local/diagnostics.py`** — Implements the HA diagnostics platform (`async_get_config_entry_diagnostics`). Returns current option values, coordinator state (device count, connection lock state, whether an audit is running, last update success), and per-device audit data (voltage, RSSI, proxy source, model type, last audit timestamp).

### Data Flow

```
HA startup / 3am daily schedule / manual service call
  → SensorPushCoordinator._async_update_data()
    → early exit if an audit is already running (preserves existing data)
    → holds _audit_lock for the whole pass
    → devices owned by core sensorpush config entries (dynamic discovery)
    → for each device: audit_device() acquires lock, performs GATT read, releases lock
      → RSSI and source from bluetooth.async_last_service_info (pre-connection)
      → source resolved to friendly name via bluetooth.async_scanner_by_source
    → coordinator.data dict updated (keyed by MAC)
    → INFO log emitted: "audit complete — X/Y device(s) updated"
  → SensorPushVoltageSensor reads coordinator.data
```

**Two locks:** `coordinator.lock` is held per GATT connection (inside `audit_device`) and is released between sensors and during the retry wait. `coordinator._audit_lock` is held for the whole `_async_update_data` pass, so a manual `run_audit` or scheduled refresh that arrives mid-audit is skipped instead of starting a second, overlapping pass. Don't make `audit_device` check `_audit_lock` — it runs inside it.

**Important:** `_async_update_data` seeds `new_data` from the existing `self.data` dict before the audit loop, so a device whose audit fails keeps its last good reading in `coordinator.data` (and in diagnostics). Only successful audits overwrite an entry. Do not change this to `new_data = {}`. Availability is tracked separately (SENS-23, Quality Scale `entity-unavailable`): a failed audit adds the MAC to `coordinator.unavailable` and the entity goes unavailable; the next successful audit removes it. Each transition logs once at info (`log-when-unavailable`); per-attempt timeout and BLE errors log at debug. `unavailable` isn't persisted, so after a restart the startup audit decides. `sensor.py` sets `PARALLEL_UPDATES = 0` because the coordinator does all the I/O.

### Dependencies note

`aiousbwatcher` and `pyserial` in `pyproject.toml` are not used by this integration directly. They are hard-imported by `homeassistant.components.usb` (loaded transitively via the bluetooth stack) but are absent from HA's wheel `install_requires`. Without them declared explicitly, dependency installation in a clean environment (e.g. CI) fails with `ModuleNotFoundError`. Do not remove them.

### Dependency management (uv)

Dependencies are managed with [uv](https://docs.astral.sh/uv/), pinned to exact versions in `pyproject.toml` and locked in `uv.lock` (committed — do not gitignore it). The exceptions are the Home Assistant followers described below, plus `pytest-asyncio` and `pytest-cov`, listed unpinned in `[test]`: the test harness pins `pytest-asyncio` exactly, so an exact pin here broke `uv lock` whenever Renovate bumped one ahead of it (PR #50). They're out of Renovate's home assistant group for the same reason; they move when the harness does. The harness is `pytest-homeassistant`, Home Assistant's own package (with the `bluetooth` extra for `enable_bluetooth`); its version always equals the `homeassistant` release it was built from, so the two pins must match. It replaced `pytest-homeassistant-custom-component`, discontinued upstream in 2026-11 with no release for HA 2026.11 (SENS-8). `[tool.uv] environments` limits the lock to Linux and Apple Silicon macOS: on Intel macOS, `aioesphomeapi` caps `cryptography` below what `homeassistant` pins, so the lock can't resolve there. `requires-python` is capped `<3.15` so uv doesn't pick a 3.15 pre-release (pyyaml fails to build under it). Renovate leaves `requires-python` alone (a `pep621`/`requires-python` rule disables it): raising the floor to each new 3.14.x patch makes `uv lock` need that exact Python, which older uv builds, including the one in the Renovate runner image, can't download. Another rule holds the `python` package (the CI and devcontainer Docker images) below 3.15 until Home Assistant moves. `pre-commit` is in the `dev` dependency group (SENS-30), which uv installs by default, so the git hook (`uv run pre-commit install`) works in every worktree: it runs the main checkout's `.venv` Python by absolute path. If commits fail with "`pre-commit` not found", that `.venv` is missing or broken; rerun `uv sync --extra test` in the main checkout. The actionlint hook gets ShellCheck through `scripts/pinned-shellcheck` (SENS-31, SENS-42), which runs the shellcheck-py hook's rev from `.pre-commit-config.yaml` with `uvx`, so a Renovate bump needs no reinstall. actionlint silently skips inline shell checks when it can't find ShellCheck, so the wrapper fails loudly instead. CI runs `uv sync --extra test --locked`, which fails the build if `uv.lock` is out of sync with `pyproject.toml` instead of silently regenerating it — always run `uv lock` after hand-editing a dependency version and commit the result.

`uv.lock` embeds this project's own version number in a self-referencing entry, so `.forgejo/workflows/release.yml`'s release job runs `uv lock` again after bumping the version and includes it in the release commit — don't remove that step if you touch the release workflow.

Only `homeassistant`, `pytest-homeassistant` and the `python` Docker image version are in `renovate.json`'s "home assistant ecosystem" `packageRule` (with `automerge: false`). Home Assistant's packages decide the rest (SENS-19): `bleak-retry-connector`, `habluetooth`, `aiousbwatcher`, `pyserial`, `serialx` and `aioesphomeapi` are declared unpinned in `pyproject.toml`, and `uv.lock` records the versions. Don't pin them again. These libraries often release ahead of Home Assistant, and an exact pin that Renovate bumps then conflicts with HA's or the harness's own exact pins (PR #100 hit this with `aioesphomeapi`/`zeroconf` and `habluetooth`). When HA or the harness requires a new version, `uv lock --upgrade-package` moves it with them. Packages they don't pin exactly, such as `aioesphomeapi`, move through lock file maintenance, which picks the newest version that still resolves.

### Test Files

| File | What it covers |
|------|---------------|
| `tests/test_unload.py` | Config-entry lifecycle: audit cancellation and lock release, manual caller errors/cancellation, successful and failed platform cleanup |
| `tests/test_init.py` | Coordinator logic: service registration, unload, lock behaviour, background task scheduling, `_async_update_data`, `audit_device` error paths |
| `tests/test_sensor_entities.py` | `SensorPushVoltageSensor` entity: state, attributes, availability, `async_setup_entry` entity creation |
| `tests/test_devices.py` | Device ownership against the real registries: entity linked to the core device, duplicate/orphan clean-up on setup, entity removed with its core device |
| `tests/test_config_flow.py` | Config flow: form display, entry creation, single-instance abort, options flow defaults and save |
| `tests/test_diagnostics.py` | Diagnostics: default options output, custom options + live device data |
| `tests/test_stale.py` | Stale watcher (stale after `STALE_AFTER`, recovery, cooldown, out of range), `async_fix_stale`, readings-stale binary sensor |
| `tests/test_sensor.py` | `audit_device` happy paths: model detection, voltage math, RSSI/source from service_info, scanner name resolution, timeout/lock/malformed-payload error paths |

### Test Fixtures

`tests/conftest.py` provides:
- `mock_coordinator` — coordinator instance with mocked Bluetooth and a no-op `async_refresh`
- `auto_enable_bluetooth` — enables BLE for all tests (auto-used)
- `sp_entry` — a core `sensorpush` config entry; register test SensorPush devices under it, not under the `sensorpush_local` entry
- `no_adapter_history` — empties the mocked BlueZ adapter history before `enable_bluetooth` runs. The manifest lists `bluetooth` in `dependencies`, so the bluetooth component must set up, and reading the real history needs `dbus_fast`, which only installs on Linux. Without it every setup test fails on macOS while CI passes.

## Linting and formatting

```bash
uv run black custom_components/ tests/ scripts/       # format
uv run isort custom_components/ tests/ scripts/       # sort imports
uv run flake8 custom_components/ tests/ scripts/      # style + unused imports
uv run pylint custom_components/ tests/ scripts/      # static analysis (threshold: 9.5/10)
uv run mypy                                           # strict type check of the integration
```

Config: `[tool.black]`, `[tool.isort]` and `[tool.mypy]` in `pyproject.toml`; `[flake8]` and `[pylint.messages_control]` in `setup.cfg`. All five run in CI after tests.

**Typing (SENS-27, Quality Scale strict-typing):** `mypy --strict` covers `custom_components/sensorpush_local` (not tests). The coordinator is `DataUpdateCoordinator[CoordinatorData]` (`CoordinatorData = dict[str, AuditData]`, keyed by MAC); entities are `CoordinatorEntity[SensorPushCoordinator]`. Forms use `probatio`, which Home Assistant requires in place of voluptuous since before this integration's 2026.10 minimum; `async_show_form` is typed for a `probatio.Schema`. The device-registry listener narrows on `event.data["action"]`, since HA types that event as a tagged union.

## Version bumping

Releases are automated via the `.forgejo/workflows/release.yml` workflow, split across two triggers because `main` is a protected branch and Forgejo Actions cannot push to a protected branch directly (open upstream bug: [forgejo#11159](https://codeberg.org/forgejo/forgejo/issues/11159) — the pre-receive hook crashes trying to resolve the synthetic Actions user). Trigger it manually (`workflow_dispatch`) with a `version` input (e.g. `1.0.3`, no `v` prefix). Pre-releases accept `X.Y.ZaN`, `X.Y.ZbN`, or `X.Y.ZrcN` (SENS-13). All three hosts mark them as pre-releases; GitHub does not mark them latest. Stable release notes compare against the previous stable tag, while pre-release notes compare against the previous tag of either kind:

1. **`prepare-release`** runs the full test/lint suite, bumps the version in `manifest.json`, `pyproject.toml`, and the README badge, refreshes `uv.lock`'s self-version entry, commits to a new `release/vX.Y.Z` branch (not `main` — unaffected by the bug), opens a PR, and schedules auto-merge.
2. **`finalize-release`** triggers on that PR's merge (`pull_request: types: [closed]`, filtered to merged PRs on a `release/*` branch), tags `vX.Y.Z` (tag pushes aren't covered by branch protection, so unaffected by the bug), creates a release on this Forgejo instance, waits for the push mirrors to sync the tag to GitHub and then Codeberg, and creates a release on each. All three releases get the notes from `scripts/release_notes.py` (see below).

**Secrets come from 1Password** (SENS-11), the same pattern as homelab's workflows. Apart from the two OpenRouter keys, the only Forgejo repo secret the workflows use is `OP_SERVICE_ACCOUNT_TOKEN`, a 1Password service account that can read just the `Sensorpush-Local` vault. The OpenRouter keys are Forgejo secrets that homelab's `terraform/openrouter.tf` creates and writes (HOME-433); rotate one by raising its `rotation` there. Each job loads its secrets with `1password/load-secrets-action` (`export-env: true`). To rotate a secret, update its 1Password item; the workflows don't change. Env var names avoid the `FORGEJO_`, `GITHUB_` and `GITEA_` prefixes: the runner sets its own variables there (`FORGEJO_TOKEN` is the automatic Actions token, mirrored as `GITHUB_TOKEN`), and Forgejo rejects secret and variable names that use them. That rule is why the old Forgejo secrets were named `FORGEJORELEASE_TOKEN` and `GH_RELEASE_TOKEN`. 1Password item titles have no such limit.

| Env var | 1Password item (`Sensorpush-Local` vault) | Used by |
| --- | --- | --- |
| `RELEASE_BOT_FORGEJO_TOKEN` | `FORGEJO_RELEASE_TOKEN` / `password` | `prepare-release`: release branch push, PR, auto-merge |
| `RELEASE_BOT_GPG_KEY` | `Release Bot GPG Key` / file `release-bot-private.key` | signing the release commit and tag |
| `OPENROUTER_API_KEY` | none: Forgejo secret `OPENROUTER_API_KEY`, from homelab Terraform | advisory AI PR reviews, Renovate major summaries and HA ecosystem research |
| `RELEASE_BOT_OPENROUTER_KEY` | none: Forgejo secret `RELEASE_BOT_OPENROUTER_KEY`, from homelab Terraform | `scripts/release_notes.py` |
| `GH_RELEASE_TOKEN` | `GITHUB_RELEASE_TOKEN` / `password` | GitHub tag poll and release |
| `CODEBERG_RELEASE_TOKEN` | `CODEBERG_RELEASE_TOKEN` / `password` | Codeberg tag poll and release |
| `GH_VALIDATE_TOKEN` | `GITHUB_VALIDATE_TOKEN` / `password` | `validate.yml`'s HACS job: a read-only GitHub token (fine-grained, public repositories read-only), kept apart from `GH_RELEASE_TOKEN` because the HACS image is unpinned third-party code |

`prepare-release` also resolves `finalize-release`'s secrets, without exporting them, so a missing or renamed item fails the run before the release branch exists. Otherwise it would fail after `finalize-release` had already pushed the tag. Renovate's secrets (`RENOVATE_TOKEN`, `RENOVATE_GIT_PRIVATE_KEY`, `GITHUBCOM_TOKEN` in `renovate.yml`) aren't repo secrets and aren't in this vault.

`prepare-release`'s branch push and PR/auto-merge API calls use `RELEASE_BOT_FORGEJO_TOKEN`: a Personal Access Token from the release-bot Forgejo account (repository read and write), not the default Actions token. This is required for a reason beyond the branch-protection bug: Forgejo never triggers new workflow runs from a push or PR made with the default token (anti-recursion), so `ci.yml`'s required status check would never run on the release branch and auto-merge would wait forever.

GitHub and Codeberg are public push mirrors of this repo (repo Settings > Repository > Mirror settings, sync on commit), so tags reach them on their own. Their releases are created through each host's API: `GH_RELEASE_TOKEN` for GitHub (a fine-grained PAT with Contents read/write on this repo only), and `CODEBERG_RELEASE_TOKEN` (SENS-7) for Codeberg (repository read/write on this repo only). Codeberg runs Forgejo, so its release call is the same API as the Forgejo one. It runs last, so a Codeberg problem can't hold up the GitHub release.

The release branch's commit and the `vX.Y.Z` tag are GPG-signed as `Release Bot <release-bot@berry.house>`, the account behind `RELEASE_BOT_FORGEJO_TOKEN`. The commit that lands on main is Forgejo's squash commit (see below), signed by the server key, so the tag carries Release Bot's signature. `RELEASE_BOT_GPG_KEY` is that key's armored private key (no passphrase), the `release-bot-private.key` file on the vault's `Release Bot GPG Key` item; the public half is verified on the release-bot account. Forgejo verifies a signature against the committer email, so keep the workflow's git identity matching the key's UID and the account email. The fingerprint is `RELEASE_BOT_GPG_FINGERPRINT` at the top of `release.yml`; change it there when rotating the key. Renovate's commits are signed with the renovate-bot key through `RENOVATE_GIT_PRIVATE_KEY` in `renovate.yml`.

**Release notes** (SENS-9): `scripts/release_notes.py` sends the commits since the previous tag (subjects and bodies, co-author lines removed), plus version facts it works out itself (the HA version tested against, the minimum HA version from `hacs.json`, pin changes in `pyproject.toml`), to OpenRouter (`openai/gpt-6.1-sol`, the model homelab's AI review uses). The model returns JSON: a short summary and bullets for four sections (New & improved, Fixes, Home Assistant compatibility, Maintenance). The script renders the Markdown itself, drops empty sections, and always appends the full commit list (in a `<details>` block) and a compare link, which points at Forgejo, GitHub or Codeberg depending on the release. Any model failure, including a missing key or an unusable reply, logs a warning and falls back to the plain commit list, so the notes never block a release. The key is `RELEASE_BOT_OPENROUTER_KEY`, Release Bot's own OpenRouter key with a $10/month limit. Calls identify themselves to OpenRouter as `sensorpush_local Release Bot` (hidden from public rankings). To check the output for an existing tag without releasing, run the **Release notes preview** workflow (`release-notes.yml`). `python3 scripts/release_notes.py vX.Y.Z --out-dir /tmp/rn --print-prompt` prints the model input locally, and `tests/test_release_notes.py` covers rendering and the fallback.

**If `finalize-release` fails partway** (SENS-33; v1.0.11's Codeberg release got an HTTP 500 after the tag and the Forgejo and GitHub releases were done), run the Release workflow by hand with the same `version` and `mode: finalize`. Don't rerun the failed job: a rerun uses the workflow file stored with the original run, so it can't pick up fixes. Every finalize step skips what's already done. An existing `vX.Y.Z` tag is kept, and `scripts/ensure_release.sh` looks each host's release up by tag before creating it. It retries a 5xx or a connection failure (4 attempts, 15 s apart) and fails on anything else. finalize only finishes the version `main` is at; it fails if `pyproject.toml` says otherwise.

Do not bump these files or create tags manually — the workflow is the only supported release path. If auto-merge doesn't fire (e.g. the required status check config changes), merge the `release/vX.Y.Z` PR manually — `finalize-release` still triggers on any merge of a matching branch, however it happened. Auto-merge is scheduled as `squash` (SENS-44). It used to be `fast-forward-only`, but main often moves while the release PR's CI runs (Renovate automerges), and Forgejo tries a scheduled merge once and doesn't retry: v1.1.3's release PR sat unmerged after a mypy bump landed first. A squash merge works on a moved main. Forgejo signs the squash commit with its server key, which satisfies main's signed-commit rule, and makes the PR poster (Release Bot) its author. The old `merge` style isn't allowed here, so Forgejo accepted the schedule but couldn't complete it. To merge by hand, squash. Never use "Update branch by rebase": it rewrites the commits without their signatures, and main requires signed commits.

## Marketplace validation

`.forgejo/workflows/validate.yml` runs Home Assistant's two checks for Marketplace integrations (SENS-21, [reference](https://contributors.home-assistant.io/marketplace/reference/validation/)), both as Docker images on the host daemon, unpinned like the reference's `@master`/`@main`, plus a nightly run to catch new upstream rules:
- **hassfest** (`ghcr.io/home-assistant/hassfest`) on PRs, pushes to main, nightly and on demand. The integration is piped in as a tar. To run it locally: `COPYFILE_DISABLE=1 tar -cf - custom_components | docker run --rm -i --platform linux/amd64 --entrypoint /bin/sh ghcr.io/home-assistant/hassfest -c 'mkdir -p /github/workspace && cd /github/workspace && tar -xf - && exec /usr/src/homeassistant/script/hassfest/docker/entrypoint.sh'` (`COPYFILE_DISABLE` keeps macOS `._*` files out, which crash it).
- **HACS action** (`ghcr.io/hacs/action:main`) on pushes to main (after waiting for the push mirror), nightly and on demand, never on PRs: it reads the GitHub repo through the API (default branch, description, topics, issues), not the checkout. GitHub Actions are on for the mirror (SENS-28), limited to GitHub-owned actions, `hacs/action` and `home-assistant/actions/hassfest`: `.github/workflows/validate.yaml` runs the reference's two jobs there on every push, nightly and on demand, for the public run links the hacs/default catalog PR needed. The repo has been in the catalog since 2026-12-28 (hacs/default#15302), so the README's install steps start with searching the Marketplace. Don't delete the GitHub repo while it's listed, which bans future submissions: to leave the catalog, archive it or file a removal request in hacs/integration first. Forgejo ignores `.github/workflows` while `.forgejo/workflows` exists. Push mirror syncs overwrite GitHub, so change that workflow here, never on GitHub.

`hacs.json` takes only the keys in the [reference](https://contributors.home-assistant.io/marketplace/reference/hacs-json/) (`name`, `homeassistant`, ...); the HACS action fails on any other. The manifest lists `bluetooth` in `dependencies` (hassfest requires it for the `homeassistant.components.bluetooth` import), sets `single_config_entry`, and has no `requirements`: `bleak-retry-connector` comes with HA's bluetooth integration. `brand/` holds only the icon; a square logo is just the icon, and HA falls back to it.

`custom_components/sensorpush_local/quality_scale.yaml` records the [Integration Quality Scale](https://contributors.home-assistant.io/core/quality-scale/) self-assessment in core's format. Hassfest ignores it for custom integrations, so nothing checks it: update it when a change fixes or breaks a rule.

## CI image

`.devcontainer/Dockerfile` builds one image for both the devcontainer and CI (SENS-10): Python 3.14 (the integration's version), the test suite's system packages, gnupg for Release Bot's signing, and Node.js for the runner's JavaScript actions. `.forgejo/workflows/ci-image.yml` builds it, runs `.devcontainer/smoke-test.sh` and the full test suite inside it, and publishes it as `registry.berry.house/sensorpush-local/ci` with two tags: the Dockerfile's hash and `:latest`. It runs on every push to `main` but only builds when `:latest` isn't already the current Dockerfile's image, so a failed publish is redone by the next merge. PRs that touch the image build and check it under a throwaway local tag and never push. Change the Python version or system packages only in the Dockerfile.

Pushing uses the Zot user `sensorpush-local`, which can push only under `sensorpush-local/` (homelab HOME-359; the shared `ci` user can't push there). Its credentials are the `Zot Registry sensorpush-local Push` item, which exists in both the Sensorpush-Local vault (for this workflow) and homelab's Homelab vault (for the zot Ansible role). A 1Password service account's vault access can't be changed after it's created, so each side has its own copy: rotate both together, then rerun homelab's zot play.

## Devcontainer / ~/.claude mounts

Mount only cross-platform-safe subdirectories — not `~/.claude` wholesale. Plugins are platform-specific binaries; mounting them from macOS into Linux breaks them. Safe to share: `settings.json`, `skills/`, `projects/`.

Because `~/.claude/plugins` isn't mounted, `.devcontainer/post-create.sh` installs the `kyle-dev` and `berry-mcp` plugins (kyleberry/claude-plugins) inside the container. kyle-dev's guard hook blocks commits on main and needs `jq`, which the Dockerfile installs (the same Dockerfile builds the CI image, see above). If forge.berry.house is unreachable at create time, the script warns and carries on; rerun it later.

berry-mcp needs `MCP_BEARER_TOKEN`, passed in via `containerEnv` from the environment of whatever starts the container. Open VS Code from a terminal in this repo (`code .`), so direnv has loaded it from `~/git/.envrc`. `runArgs` points the container's DNS at AdGuard (192.168.86.2) so `mcp.berry.house` resolves to Caddy on the LAN, as on the host.
