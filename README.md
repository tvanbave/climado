# Climado

Presence‑aware, rate‑aware climate control for Home Assistant — an Alarmo‑style
custom integration that mimics how Nest/ecobee handle Home/Away and temperature
setting, with everything configurable from the UI (no YAML).

> **v0.4.0b15 prerelease.** One thermostat per zone. Heating targets and
> provisional automatic fuel selection are separate opt-ins. Read the
> [upgrade and recovery guide](docs/releases/0.4.0b15.md) before installation.
> Enabled controls can act on the first evaluation after a restart.

The optional [electric heater zone](#electric-heater-zone-ontario-ulo)
starts with scheduling off. Existing zones retain their home comfort settings.

## What it does
- **Home/Away/Sleep/Vacation** state machine driven by your chosen presence and
  occupancy sensors, with an auto‑away delay and a night away‑latch (away is only
  allowed overnight if the house was already empty at the night boundary).
- **Configurable TOU/ULO rate engine** — pre‑cool before the expensive period and
  coast through it. Ships the **Ontario ULO** layout; the weekly schedule is
  shown read-only on the card by default, and on‑peak coast / pre‑cool are tunable.
- **Sleep** uses the thermostat's native Ecobee comfort setting and participating
  sensors by default. Heating can use a saved temperature hold instead. Set
  **Heating Sleep** before enabling **Use Climado Sleep target**.
- **Heading home** can heat or cool ahead of arrival. The service supports
  temperature thresholds. Control availability and safety checks still apply.
- **Native vacation** pauses scheduled comfort, fuel switching and window actions
  while Ecobee reports an active vacation. The Climado Vacation switch controls
  a separate setpoint and cannot cancel the Ecobee event.

- **Alarmo‑style entity pickers** — thermostat, sensors and phones are all chosen
  from filtered lists; no entity IDs are hardcoded.

## Requirements
- Home Assistant 2026.9 or later with Celsius units for HA and the thermostat.
- An Ecobee `climate` entity. For heating-source commands, use its enabled
  **Auxiliary heat only** switch from the same device and Ecobee account.
- Numeric setpoints require valid minimum, maximum and temperature-step
  attributes. Climado waits for the thermostat to report missing limits.
- For home comfort, set **ecobee Hold Duration** to **Until you change it**
  so HA holds persist.
- For home comfort, assign the ecobee **Sleep comfort setting** to your bedroom sensor (verify:
  during Sleep, the thermostat's displayed temperature should track the bedroom
  reading — if it shows the main‑floor value, remove + re‑add the sensor in the
  ecobee app's Sleep comfort).
- The Workday binary sensor is optional for home comfort and required for the electric heater profile.

## Install (HACS custom repository)
1. HACS → ⋮ → **Custom repositories** → add this repo, category **Integration**.
2. Install **Climado**, then restart Home Assistant.
3. Select **Settings → Devices & Services → Add Integration → Climado**,
   choose your zone type and pick its thermostat and sensors.

For manual installation, put the full `custom_components/climado/` folder in
the HA configuration directory, preserving its frontend and translations.
Restart Home Assistant once. Avoid nesting two `custom_components` folders.

## Configuration

### Electric heater zone (Ontario ULO)

Choose **Electric heater · Ontario ULO** for a separate heat-only Ecobee,
such as a garage. Select its own climate entity and a Workday binary sensor
configured for Monday through Friday with the
[Ontario electricity holidays](https://www.oeb.ca/consumer-information-and-protection/electricity-rates/holiday-schedule-time-use-and-ultra-low)
excluded. Check the Home Assistant time zone. The zone uses the fixed
[Ontario ULO hours](https://www.oeb.ca/consumer-information-and-protection/electricity-rates)
independently of the house schedule.

| Period in HA local time | Default heating target |
| --- | ---: |
| Every night, 11 pm to 7 am | 9 °C |
| Workdays, 4 pm to 9 pm | 7 °C |
| All other hours, including weekends and holidays from 7 am to 11 pm | 8 °C |

Add a Climado card and select the garage **Effective mode** sensor. This
example assumes the default device and entity names.

```yaml
type: custom:climado-card
entity: sensor.climado_garage_effective_mode
```

**Electric schedule** starts off. Compare the reported Ecobee target with the
plan preview before enabling it. Edit **Heating targets** on the card or the
three number entities. On-peak must be at or below daytime, which must be at
or below overnight. The device's limits and step also apply. The card shows
reported activity and flags heating during peak. A target can still call for
heat, and the room can fall below the target. There is no afternoon preheat.

- The electric profile issues temperature holds only in Heat mode. It leaves
  the HVAC mode, fan, fuel, vacation and native program settings alone.
  Holds set elsewhere and nonstandard presets take priority. Ecobee can
  report a same-temperature hold or a matching Home/Sleep preset identically
  to an existing setting, so these changes can be indistinguishable.
- The switch and targets persist across restarts. Turning the switch off
  requests a return to the native program only for a matching, confirmed
  Climado hold. Check that Ecobee has resumed before removing the zone.
  [Ecobee hold duration](https://www.home-assistant.io/integrations/ecobee/)
  applies. During a cloud or HA outage the last target may remain in effect
  until a hold expires, the user changes it or communication returns.
- Missing or ten-minute-old thermostat data blocks commands. Missing weekday
  data leaves the 4–9 pm target undecided on weekdays. Other periods still
  use the shared targets. An uncertain request, an interrupted confirmation
  or a quick unexpected cancellation pauses the schedule for inspection.
- The nine entities are the schedule switch, three targets and five sensors
  for mode, scheduled target, equipment activity, tier and energy price.
  The house comfort services below reject electric zones. Check any existing
  service calls for an explicit `entry_id` before adding a second zone.

### Home comfort zone

**Initial setup** (Add Integration) collects the thermostat, temp sensors,
presence (`device_tracker`/`person`), occupancy/motion (`binary_sensor`), workday
sensor, plus starting values for all setpoints/timeouts/rate knobs.

Use the device's **Configuration** entities for setpoints, timing, rate offsets
and the night window. Use **Configure** to change sensors, contacts and heating
options. A different thermostat needs its own entry.

Clearing an optional picker removes the previous assignment. Clearing the Aux
picker restores discovery of the matching Ecobee switch. With no presence or
occupancy sensors, the default is occupied and automatic Away stays off.
An explicit Away or Vacation selection is still available.

### Priority ladder (how the setpoint is chosen)
`vacation` › `manual away` › `pre‑arrival` › `away` (daytime, or overnight only if the house was already empty at the night boundary) ›
`manual hold` (a hand adjustment on the thermostat is respected — no writes — until the next night‑window transition) ›
`night → ecobee Sleep comfort` (in the night window, or forced via the mode select) › `home + rate offset` ›
home comfort. **Away wins over the rate overlay — coast never stacks on a setback.**

### Manual adjustments
If someone changes the thermostat by hand (dial, ecobee app, or HA thermostat
card), Climado detects it and **respects it until the next night‑window edge**
(like ecobee's "hold until next transition"), then resumes control. Picking a
mode in the select, pressing **Resume**, or vacation/away/pre‑arrival supersede
the hold. Detection only arms in `auto` mode. A manual **Home** selection lasts
until the next night start, while **Sleep** lasts until the next night end;
Away and Vacation remain persistent until changed.

### Reliability and status
Departure timing and the current overnight Away decision survive restarts.
Away delay starts when the last configured presence/occupancy source leaves;
Away and pre-arrival expiry use scheduled deadlines.

Climado verifies each saved request before sending it. Mode and fuel requests
expire after five minutes. An unconfirmed start is never retried automatically.
An explicit Off can supersede an outstanding start. If the earlier call returns
late, Climado checks for delayed activity for up to five minutes after it
returns. It can reassert Off once. A fresh Off confirmation ends that check.

Comfort commands have a separate budget of three attempts per target. A service
error allows a retry after a minute. A silent mismatch allows a retry after five
minutes. A newer external adjustment can end the pending request. If the budget
runs out, check the thermostat and use **Resume** to try again. Disabling control
releases only a still-matching, confirmed Climado hold with `resume_all: false`.
An uncertain release requires checking the Ecobee schedule.

The effective-mode sensor exposes `desired_target`, `target_limited`,
`applied_setpoint`, `thermostat_target`, `command_pending`, `command_attempts`,
`command_pending_since`, `command_error`, `hold_owned` and `release_pending`.
The resolved-target sensor shows the bounded request. Native Sleep waits for
preset confirmation before reporting its target. The card distinguishes a
saved temperature from one the thermostat has applied.

Daily schedules run once at the first occurrence of a repeated wall time.
A missing wall time moves to the first valid minute after the gap. Durations
such as equipment rest and pre-arrival use actual elapsed time.

## Entities created
- `select.*_mode` — override (`auto`/`home`/`away`/`sleep`/`vacation`). Home and
  Sleep return to Auto at their next day/night boundary.
- `switch.*_climado_control` — master enable. `switch.*_vacation` — vacation hold.
- `button.*_heading_home_pre_cool`, `button.*_resume_clear_overrides`.
- `sensor.*` — effective mode, control reason, resolved target, rate tier, presence.
- `number.*` / `time.*` (Configuration category) — tunables: setpoints, away delay, night window, on-peak coast, pre-cool, pre-arrival. Heating Sleep is used only with **Use Climado Sleep target** enabled; otherwise Sleep remains the Ecobee comfort setting.

## Services

Use `entry_id` from the effective-mode sensor's `system_control` attribute.
The first three services accept an omitted entry ID only for a single configured
zone. With multiple zones, missing or invalid targets fail before any change.

| Action | Parameters and behavior |
| --- | --- |
| `climado.start_pre_arrival` | Optional `lead_minutes`, `target`, `force` and a seasonal threshold. Use `only_if_above` for cooling or `only_if_below` for heating. |
| `climado.clear_pre_arrival` | Cancels pre-arrival for one zone. Supply `expected_until` to reject a stale cancellation. Other holds stay in place. |
| `climado.set_rate_plan` | Send `plan` with `weekday` and `weekend` arrays of `[start, end, tier]`. Whole hours must cover 0–24 without gaps or overlaps. ULO only. Send the original `expected_plan` to reject concurrent changes. |
| `climado.extend_pre_arrival` | Requires `entry_id` and `expected_until`, the exact `prearrival_until` attribute on the effective mode sensor. Adds 30 minutes to that active trip, up to six hours from its original start. |
| `climado.set_system_mode` | Requires `entry_id` and `hvac_mode`. Supply `heat_source` only for Heat. |
| `climado.set_fuel_automation` | Requires `entry_id` and `enabled`. Cancelling a handoff can leave Heat off. |
| `climado.recover_fuel_automation` | Requires `entry_id`. Checks fresh Heat, fuel, outdoor and configured local reports before restoring Automatic. This action sends no equipment or setpoint command. |

## Defaults
Home 23.5 · Away 28 · Away delay 45 min · Night 23:00–07:00 · On‑peak coast +2.0 ·
Pre‑cool lead 90 min / depth 2.0 → 21.5 pre‑cool / 25.5 on‑peak coast on the ULO layout.

## Lovelace card — `climado-card`
The card shows the current temperature and target side by side. Check the
activity indicator to see whether the system is running. The adjacent label
shows the selected heating source and whether selection is automatic. Local
heating feedback alone cannot identify which fuel is running.

Choose **Auto**, **Home**, **Away**, **Sleep** or **Vacation** directly. Expand
**System & equipment** for system mode, source selection, windows, Climado
control, presence and equipment details. Use **Heating targets** for Home,
Sleep, Away and Vacation. Warnings, failed commands and stale readings stay
visible when these sections are closed.

The integration registers the card and serves its bundled Lit module locally.
There is no external JavaScript download or manual Lovelace resource to add.
The card uses the selected device and `climado_key` metadata to find controls
after a rename. Ambiguous actions are unavailable. An example follows.

```yaml
type: custom:climado-card
entity: select.climado_main_floor_mode   # any Climado entity; siblings auto-discovered
climate: climate.main_floor              # optional, shows current room temp
```
(If "Custom element doesn't exist" shows right after updating, hard-refresh the browser.)

### Heading Home

While Away or on a Climado Vacation, check the seasonal target and duration
on **Heading home** before pressing it. Starting a trip clears the Climado
Away or Vacation override and returns control to Auto. If the home is already
occupied, or no presence sources are configured, Auto resumes immediately.
Equipment and thermostat safeguards still apply.

The timer uses the start and deadline reported by Home Assistant. The card
shows elapsed progress, time remaining and the end time in HA's time zone.
If continued absence would qualify for Away, the card also shows its target.
Arrival ends the trip early. At expiry, Climado evaluates the current schedule,
occupancy and overrides. A recent arrival, cancellation, interruption or expiry
remains visible for one hour or until another trip starts.

- **+30 min** extends this trip. It keeps the original target and adds to the
  deadline, up to six hours total. Two cards acting on the same deadline can
  extend it only once. Existing service calls can still start longer trips.
- **End preheat** or **End pre-cool** cancels the timer without clearing an
  independent manual hold. **Resume** also clears a respected manual hold.
- Expand **Heading Home settings** to change the heating target, cooling target
  or shared duration for future trips. A duration of zero disables the button.
  An active timer and its recent result are temporary and clear on restart.

### Rate schedule

The current electricity price, tier and next change are visible with the
schedule closed. Expand the rate row for the timeline and plan selector.
When tomorrow's holiday status is unknown, the card shows the next known
change time or the time when the schedule will be refreshed.

For advanced custom schedules, enable `rate_editor: true`. The editor opens only
on a confirmed ULO schedule. Tap an hour or focus it and press Enter or Space to
cycle through tiers, then choose **Save rate plan**.
If another editor changes the source plan, **Reset** loads the latest schedule.
Edits made during a save remain unsaved. The TOU preset is read-only.

## Electricity Plan And Price
The card's **ULO / TOU** selector saves Climado's electricity plan. It changes
the rate timeline and cooling rate schedule, not the utility account's billing
plan. TOU automatically uses summer/winter schedules and the configured workday
sensor for holidays. ULO preserves existing custom schedule overrides, if any;
TOU uses the Ontario preset and leaves those saved overrides untouched.

The current price is the published **energy-only CAD/kWh** rate, displayed in
cents/kWh. It excludes delivery, tax and rebates. Dated prices cover November
2025 through October 2027, with the new prices applied on November 1, 2026;
outside that range the price is unavailable until updated. The price remains
visible when HVAC or Climado control is off.

Selecting TOU disables the temporary ULO fuel policy and keeps the current
heating source. Returning to ULO does not automatically re-enable it. ULO
heat-cost estimates are suppressed on TOU; they are separate from the published
energy price shown on the card. Plan changes wait until any source handoff ends.

## Release history

See the [changelog](CHANGELOG.md) for release history and the
[heating plan](docs/releases/0.4.0-heating-plan.md) for the original acceptance
criteria. The current prerelease still requires supervised hardware validation.

## Verifying after deploy
### Windows open

Turn **Windows open** on in the card to pause heating and cooling while leaving
fan mode and minimum fan runtime unchanged. The pause survives Home Assistant
restarts and scheduled mode changes. Turn it off to restore the previous HVAC
mode and resume Climado's existing control behavior. A thermostat that was
already off stays off; Ecobee furnace-only selection is also preserved.

The manual toggle stays active until explicitly cleared. **Resume**, **Home**
and **Sleep** leave it in place. Restoration requires fresh, idle Off reports
from the cloud and any configured local thermostat. A saved Heat selection also
requires a verified source. A protective Off can be repeated if a late start
appears. A restoration start is sent at most once until reconciled.

If restoration cannot be confirmed, check the thermostat. Select **Off** to
discard the failed restore and wait for confirmation before choosing a mode.
If the previous version left an uncertain restore, Climado requires this same
manual check. An originally Off system stays Off.

#### Automatic ventilation pause (0.4.0b4)

In Climado options, select **Ventilation contacts** and enable **Automatically
pause for open windows / patio door**. Select only windows and the patio door,
not the front, side or garage doors. Monitoring is off by default.

- One selected contact must remain continuously open for five minutes before
  heating/cooling pauses. Brief openings and separate openings do not accumulate.
- All selected contacts must remain closed for two minutes before the automatic
  pause clears. Reopening or an unavailable contact cancels that countdown.
- **Windows open delay** (1-30 minutes) and **Windows closed delay** (1-15 minutes)
  are Configuration number entities on the Climado device.
- The card shows open-contact names and the pause/resume deadline. Its switch
  becomes **Manual windows pause** when automatic monitoring is enabled.
  That switch controls only the manual pause; the automatic pause remains until
  the contacts qualify as closed. An automatic closure never clears a manual hold.
- Monitoring, like the manual Windows pause, is independent of **Climado control**.
  Fan settings are unchanged. Restoration preserves an originally Off system,
  and restores the previous Heat/Cool mode and heating source otherwise.
- Pauses and the original mode survive restart. Open/closed countdowns restart
  from fresh observations, not from unobserved time while HA was down.
- A missing/unavailable contact is never treated as closed. During a pause it
  blocks automatic restoration; while unpaused it shows a warning without
  stopping HVAC solely because telemetry is missing.
- Disabling monitoring or clearing its contact list during an automatic pause
  transfers it to the manual toggle. Clear that toggle explicitly to resume.
  Cold-pause alerts remain in effect; they do not override an open-window pause.

See [automatic Windows validation](docs/releases/auto-windows-2026-10-20.md)
for the identified alarm-panel contacts and deployment checks.

During restoration, v0.4.0b5 labels the state **Restoring heating**
or **Restoring cooling**. A fresh local target matching the saved mode is shown
as **reported locally**, while the saved heating source is labeled **Restoring**
and awaiting Ecobee confirmation. These are display-only hints: the resolved
target stays unknown until confirmed, and HomeKit never identifies the fuel.
Stale, missing, wrong-mode or Off feedback does not supply a display target.

### Existing controls
With the integration loaded:
- Toggle a presence/occupancy sensor and watch `sensor.*_effective_mode` /
  `*_control_reason` and the thermostat setpoint react (away only after the delay).
- At the night start, confirm the reason becomes `night/ecobee-sleep` and the
  thermostat's displayed temperature tracks the **bedroom** sensor (if occupied
  at the boundary it must not go `away` overnight).
- Press **Heading home** and confirm `pre_arrival` engages and expires on arrival.

## Heating and equipment controls

Heating support is a prerelease feature. Test changes under supervision.

Existing installations remain cooling-only unless heating targets are
explicitly enabled in Configure. Review the separate device Configuration
numbers first: Heating Home (20 C), Away (17 C), Vacation (15 C), and pre-arrival
(20 C). These are editable starting values, not confirmed preferences for your
home. Night control uses Ecobee's own Sleep heating target and assigned sensors
unless **Use Climado Sleep target** is enabled. The optional Heating Sleep
number defaults to 20 C but does not affect an existing installation until
explicitly enabled. It creates a normal thermostat temperature hold, not an
edit to Ecobee's comfort program or sensor participation. The card labels it
**Sleep target**, not **Bedroom target**, because a hold does not establish
which sensors Ecobee uses. Turning the toggle off returns to native Sleep.

The card identifies the active heating profile and target separately from
saved temperatures. Home edits do not change a sleeping thermostat. An
explicit Sleep target edit during Sleep replaces an older manual temperature
hold; subsequent adjustments on Ecobee are still respected until the next
Climado day/night boundary. At the morning boundary, normal Home/Away logic
resumes. Windows pauses, disabled control, fuel handoffs and heating opt-out
continue to block heating commands.

Heating targets follow the selected `heat` mode. Automatic targets are suspended
in `heat_cool`. Rate offsets apply to cooling only. Turning off heating control
uses the same verified hold-release rules as the master switch.

The existing pre-arrival button ID is retained. In heating mode it uses the
heating target; the service accepts `only_if_below` instead of cooling's
`only_if_above`. Supplying a threshold for the wrong mode fails explicitly.
Conditional pre-arrival requires an available temperature; the button bypasses
that condition but not disabled control or unsupported thermostat modes.

Heating options now include an Auxiliary heat only switch picker. When omitted,
Climado discovers the enabled Ecobee Aux switch on the thermostat's device.
An unavailable switch reports Unknown; selected fuel and actual running
equipment are separate sensors. Heat/Aux changes clear stale target tracking.

The card now has separate **System mode** (Off / Cool / Heat) and **Heating
source** controls. These are distinct from the Auto/Home/Away/Sleep/Vacation
comfort profiles. With the system Off, **Next heating source** selects Heat
pump or Gas furnace locally without starting equipment; press Heat to start
that source. The draft defaults to Heat pump on a fresh card load and is not a
persisted backend preference. Turning off heating through this card retains
the observed source as its next local choice. The provisional ULO controller
below enables **Automatic** once Heat mode is confirmed.

Active systems must be switched Off before changing system mode or source.
Starts require supported modes, an available Aux switch for heating, and fresh
thermostat feedback (under 10 minutes) showing no active heating or cooling;
fan-only operation is allowed and fan settings are untouched. Controls are
blocked throughout a Windows open pause/restoration, except that the card can
prepare the next heating-source choice while both reported modes are Off and
no system request is pending. That choice sends no equipment command and does
not alter the mode/source saved for Windows restoration. Off remains available
to cancel a pending start, except during that Windows-owned pause.

Manual requests use `climado.set_system_mode` with `entry_id`, `hvac_mode`, and
`heat_source` (`heat_pump` or `gas`, required only for Heat). Gas uses Ecobee's
Aux ON command, which selects Aux-only and starts heating. Heat pump uses
explicit climate Heat, never Aux OFF because that can restore a previous
`heat_cool` mode. Reported state confirms commands; until confirmation, comfort
target writes are suspended. After five minutes an unconfirmed request reports
an error with no automatic retry. This is manual operation using Ecobee's own
equipment protections, not a validated automatic dual-fuel handoff controller.
Heating target automation remains separately opt-in; these manual mode controls
do not enable it. Older installed backends do not show unsupported controls.

Climado verifies a saved request and checks the equipment again immediately
before dispatch. It waits at most 15 seconds for a thermostat service call
to return. A timeout leaves delivery uncertain. Both cloud-only and local-assisted
Heat confirmation need a new matching Aux report after the request. A previous
reading, even if recent, cannot confirm the fuel. An expired or mismatched
request blocks comfort until a confirmed Off or an eligible explicit recovery.
See the [recovery guide](docs/releases/0.4.0b13.md).

### Optional local feedback (0.4.0b2)

After pairing the same Ecobee with HA's **HomeKit Device** integration, choose
its climate entity in Climado's **Configure > Local feedback thermostat** field.
Keep the existing Ecobee cloud climate entity as the primary thermostat and
retain its Auxiliary heat only switch. Leave the new field empty for cloud-only
operation. The two entities must represent the same physical thermostat.

The local entity is read-only. Climado continues sending every equipment,
target, and native Sleep command through the existing Ecobee integration.
Local reports must be available, under ten minutes old, and newer than the
request to acknowledge it. Fresh local Off/Cool reports can confirm those
mode requests; Heat also requires a new matching cloud Aux report. A generic
HomeKit `heating` action never identifies gas versus heat pump.

The card shows request progress and elapsed time, local mode confirmation
separately from fuel confirmation, observed activity, and the age/source of
feedback. Numeric targets can show **Target confirmed locally; syncing Ecobee**,
but native preset/hold confirmation remains cloud-owned. Losing local feedback
falls back to cloud data with a visible message. Contradictory mode readings
pause comfort writes; Off remains available. Starting another mode still requires
fresh cloud equipment-stopped feedback, plus stopped local feedback when available.
This improves visibility and some confirmations, not the Ecobee cloud's speed.

After a command, Climado requests a status read after about two seconds and
once more about three minutes later, within a five-minute window. Requests are
coalesced across commands and spaced at least three minutes apart. The public
`homeassistant.update_entity` service respects integration throttling, so it
does not guarantee a new cloud report. Refresh failures are separate from
command failures. A read failure alone never causes an HVAC retry. Unloading
cancels pending reads.

### Heating alerts

Monitoring and HA notifications default to enabled and can be independently
disabled in Configure. Thresholds are Configuration number entities:

- Windows open with the same fresh indoor sensor below 16 °C for 10 minutes.
- Thermostat command failure or a manual mode request unconfirmed after five minutes.
- Reported continuous heating for 60 minutes with less than 0.3 C rise, while
  still more than 0.5 C below target.

Checks run at least once a minute while heating or paused. Temperature checks
require Celsius readings reported within 15 minutes. Progress monitoring uses
the thermostat's control temperature; a source/target/preset/sensor change, stop,
restart or observation gap resets its baseline. These checks flag symptoms, not
a diagnosis of equipment failure. Short heating cycles do not accumulate toward
the continuous-run check. Missing readings are shown as monitoring unavailable.
Notifications are emitted once per active issue, dismissed on resolution, and
can be muted without hiding card alerts. They appear in HA, not as phone push.
Alerts never resume HVAC, switch fuel or cancel Windows open. They are not an
independent freeze-protection system and cannot run while HA is down.

### Cost observations

Choose **Configure heating cost estimates** in the options flow to enter dated
ULO electricity prices, marginal gas-price blocks, gas energy conversion,
furnace efficiency, blower electricity and a matched-system COP table. Table
rows have native numeric fields; no configuration.yaml edits are needed. The
last gas block has no upper limit, and COP rows must be ordered by increasing
outdoor temperature. Valid-until dates are exclusive. Incomplete setup can be
saved, and the card names the missing inputs. No prices or COP values are
silently selected for the installation.

Select an outdoor Celsius sensor in the main options. Its last reported time,
rather than its last value change, determines freshness. Changed readings and
exact rate boundaries update estimates; a one-minute freshness check handles
unchanged reports and stale-data recovery. Unknown billing-period gas usage
produces a cost range. The optional gas sensor must track total consumption for
the current billing period in m3, including other gas appliances, and reset at
the correct billing boundary. Stale/invalid usage widens the range rather than
choosing an unsupported price block.

The card shows selected fuel, observed equipment, estimated COP and delivered
heat costs in CAD cents/kWh. Recommendations use a configurable savings margin
and never change fuel. Costs remain available while Climado control is off or
Windows open is active. Expired tariffs, stale outdoor readings and temperatures
outside the supplied COP table clear cost estimates. Use consistent tax/rebate
bases, include variable charges, and exclude fixed monthly charges.

The recommendation sensor includes its reason, selected source and an
observation-only flag. HA Recorder can retain this history if the entity is not
excluded; INFO logs also record changes to recommendation/status/reason/source
without logging every unchanged sample. No estimated savings or fuel commands
are derived from missing inputs. See `docs/releases/0.4.0b1-checklist.md` for the
publication and supervised equipment checks that remain.

`fuel_policy.py` remains a pure simulation for future measured-cost selection.
The separate provisional ULO controller below does not consume advisory prices
or claim verified savings. Matched-coil performance and automatic comfort
fallback remain future work.

### Provisional ULO fuel control (0.4.0b6)

Configure an **Outdoor temperature sensor** in Climado options, enable heating
targets and Climado control, and confirm Heat mode. Then press **Automatic** in
the card's Heating source row. Press it again to disable this policy. The
`climado.set_fuel_automation` service accepts `entry_id` and `enabled`.

- During the configured ultra-low tier, choose gas at or below **2 C**, and
  choose the heat pump above **4 C**. Between those boundaries, keep the source.
- During all other tiers, including weekend daytime, choose gas.
- Start a handoff only after 30 minutes on the selected source and after the
  current heating cycle ends. This is a preference, not an immediate cutoff.
- Confirm Off and idle equipment, wait five continuous minutes with valid
  feedback, then send one start command. Recheck weather and tier before start.
  The same continuous rest applies to manual and window starts following the
  automatic stop. Activity, lost feedback or a restart renews the wait.
  Generic HomeKit Heat cannot confirm the heating source.
- At the end of ultra-low pricing, defer an automatic Home increase while the
  heat pump is running. Before a switch, missing telemetry gets one five-minute
  grace period. If reports remain missing, allow ordinary comfort when there
  is no fresh evidence of a running cycle. Existing control guards still apply.
- Fresh Celsius outdoor data (under 15 minutes) and mode/fuel data (under 10
  minutes) are required. Missing data holds the current source. If local
  feedback is configured, it must also be fresh and agree with cloud mode.
- Windows pause and disabled Climado heating control take precedence. An accepted
  manual mode change disables Automatic. A manual fuel/mode change observed
  outside a transition also disables it.
- Requests are persisted before sending, with no automatic command retry.
  Restart during a handoff or an interrupted/failed handoff disables Automatic
  and raises an alert; the system may remain Off and needs manual attention.
  Restart outside a handoff restores the choice with a new 30-minute dwell.

This temporary rule uses the agreed November-rate assumption, not a verified
installed-system COP curve. It does not automatically change with tariffs.
There is no automatic fallback for inadequate heat output yet; heating alerts
remain active. Fan settings and comfort profiles are unchanged. Supervised live
handoff validation is required after installation.

### Test commands

Use Python 3.14 for the current Home Assistant test runtime:

```sh
python -m pip install -r requirements-test.txt
python -m pytest -q
ruff check --select E9,F63,F7,F82 custom_components tests
node --input-type=module --check < custom_components/climado/frontend/climado-card.js
node --test tests/card.test.mjs
```

The automated tests run against HA with simulated equipment. To include browser
checks, install Playwright and Chrome, then pass the synthetic HA fixture from
the lifecycle test to the browser script. Use a fresh temporary directory
because pytest clears its base directory before running.

```sh
tmp_dir=$(mktemp -d)
python -m pytest -q tests/test_lifecycle.py -k test_card_fixture_from_real_ha --basetemp "$tmp_dir/run"
node tests/card.browser.cjs \
  "$(find "$tmp_dir/run" -name ha-card-fixture.json -type f -print -quit)" \
  "$(find "$tmp_dir/run" -name electric-card-fixture.json -type f -print -quit)"
```

Set `PLAYWRIGHT_MODULE` when Playwright is installed outside the checkout.
The browser script intercepts requests locally. To rebuild the bundled Lit module
from the pinned lockfile, run `npm ci --ignore-scripts` followed by `npm run build`
inside `tools/card`. Commit both generated files together.
