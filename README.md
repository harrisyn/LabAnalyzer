# LabSync

LabSync connects laboratory analyzers to the systems that need their results.
It listens to instruments over TCP/IP or RS-232, speaks their protocols
(ASTM, HL7, POCT1-A and a few vendor formats), stores every transmission
locally, and delivers results to your LIS, EMR or API with retries until the
receiver confirms them.

It runs as a desktop app on Windows and macOS (and headless on any OS).

Built by **Technote Consult**. Author: **Harrison Hammond**.
Free for noncommercial use; see [License](#license).

![LabSync, light mode](docs/screenshot.png)

## What it does

- **Instruments**: one connection per analyzer, as a TCP server (analyzer connects in), a TCP client
  (LabSync dials the analyzer) or a serial port. Each connection gets its own protocol session. The
  Instruments page shows them as a grid of cards (the port each one listens on, the devices connected
  to it right now, its state and counts, with Edit, Pause, Reconnect and Results on each card) or as a
  list; the imaging node gets a card too when it is on.
- **Protocols**
  - ASTM E1381 / LIS01-A2 link layer with checksums, ETB continuation frames, frame-number checks,
    NAK/retransmit, timeouts and line contention, plus E1394 / LIS2-A2 records (H, P, O, R, C, Q, M, L).
  - HL7 v2.x over MLLP: ORU^R01, OUL^R22, ACKs, encapsulated images (histograms, scattergrams), and
    host queries (Mindray QRY^Q02 -> QCK^Q02 + DSR^Q03).
  - POCT1-A2 XML device conversations (HEL, DST, OBS, EOT, ACK, REQ, END) for point-of-care managers.
  - Beckman Coulter AU online format and Siemens Dimension host interface (experimental).
  - Generic text capture with regular-expression extraction for anything else.
- **Host queries / worklists**: when an analyzer asks for a sample's orders, LabSync looks them up from your
  order service and answers in the analyzer's protocol.
- **Delivery** to any number of destinations, each with its own schedule (real time, every N minutes, or cron)
  and filters (which instruments, QC included or not):
  - HTTP/REST with JSON (LabSync schema, or the 1.x payload for existing integrations), API key, bearer,
    basic or OAuth2 client-credentials authentication.
  - FHIR R4 (transaction Bundle of Patient, Specimen, Observation and DiagnosticReport).
  - HL7 ORU^R01 to an LIS over MLLP.
  - A folder (JSON, CSV, HL7 or FHIR files) for systems that poll a share.
- **Reliable by design**: every message is written to a local SQLite database before it is acknowledged;
  if that write fails the instrument is not told "received" (HL7 gets `AE`) and the message is kept in
  `data/unsaved/`. A transactional outbox retries with exponential backoff, survives restarts and network outages,
  and parks permanently rejected items for review and one-click resend.
- **Secure defaults**: TLS is verified against the operating system's trust store (hospital CAs work),
  credentials live in the OS credential store (Windows Credential Manager / macOS Keychain), the config file
  is private to the user, XML is parsed with entity expansion disabled, and analyzers can be restricted to
  an IP allow-list.
- **Operations**: live instrument status, results browser with search, delivery queue with retry, raw message
  viewer (text and hex), rolling logs, single-instance guard (launching LabSync again brings the running window forward, or offers to end a copy that has stopped responding), tray icon on Windows, auto-start, and a
  checksum-verified updater. Tray alerts (also logged as `ALERT:`) when results are parked as failed, when a
  destination has refused or been unreachable for 15 minutes, and when an instrument has sent nothing for
  the time set in its extra options, e.g. `{"silence_alert_minutes": 120}`.
- **Imaging (DICOM)**: an optional DICOM storage node for CT, MRI, X-ray and ultrasound devices. Every image is
  written to disk before the device is told "Success", then sent to each destination you choose (a PACS or any
  DICOM node, a cloud PACS communicator, a DICOMweb server), retrying until it arrives.
  See [docs/IMAGING.md](docs/IMAGING.md).
- **Integrations (plugins)**: optional extras for a particular platform, such as pairing with a code, a status
  heartbeat and imaging devices managed on the platform's side. They stay hidden until turned on under
  **Settings > Integrations**. Serenity and ERPNext Healthcare plugins are included; others can be added as Python packages.
  See [docs/PLUGINS.md](docs/PLUGINS.md).
- **Modern desktop app**: sidebar navigation, status cards, light and dark mode (or follow the system), and on
  Windows 11 a title bar that matches the theme.

See [docs/DEVICES.md](docs/DEVICES.md) for the instrument catalog (about 50 profiles across Sysmex, Mindray,
Roche, Abbott, Siemens, Beckman Coulter, QuidelOrtho, HORIBA, Snibe, Bio-Rad, Tosoh, Stago, Werfen,
Radiometer, Nova, Cepheid, HUMAN, DiaSys and Erba) and how to commission a new one.

## Install

Download the latest release from the [Releases page](https://github.com/harrisyn/LabAnalyzer/releases):

- **Windows 10/11**: `LabSync-Setup-<version>.exe`. The installer can add a firewall rule for analyzers on
  the local network and start LabSync at sign-in. It upgrades 1.x installs in place.
- **macOS 11+ (Apple silicon)**: `LabSync-<version>.dmg`, drag LabSync to Applications.

Each release carries a `SHA256SUMS` file; the built-in updater refuses downloads that do not match it.

**Windows SmartScreen**: the installer is not code-signed yet, so Windows may show "Windows protected your PC".
Click **More info**, then **Run anyway**. This goes away once signing is set up.

**Upgrading**: close LabSync first, including the copy in the tray (right-click the tray icon, **Quit**), then run
the new installer. Settings, results and the delivery queue are kept.

### From source

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
labsync                    # GUI
labsync-cli --headless     # service mode, logs to the data folder
```

Python 3.11+ with Tk is required for the GUI.

## Using it

1. **Instruments > Add instrument**: pick the analyzer model, choose how it connects, and note the port.
2. Configure the analyzer's LIS/host interface to send to this PC's IP and that port.
3. **Delivery > Add destination**: choose REST, FHIR, HL7 or folder, enter the URL and credentials, press **Test**.
4. Results appear on the **Results** page as they arrive; **Delivery** shows what is queued, sent or failed.
   After fixing a destination, select it and press **Retry failed** to send its failed items again, or pick rows
   under **Failed deliveries** and press **Retry selected**.

### When something goes wrong

- **Nothing was delivered, but nothing failed**: a wrong key or URL (401, 403, 404...) or a server error (5xx)
  holds the queue and keeps retrying, so once the destination is fixed everything queued goes out on its own.
  If it has been refused or unreachable for 15 minutes, LabSync raises a tray alert.
- **Items under Failed deliveries**: the receiver rejected those results (for example 400 or 422), and they are not
  retried on their own. The **Code** and **Error** columns show the reply; fix the cause, then **Retry failed** on
  the destination or **Retry selected**.
- **An instrument went quiet**: set `{"silence_alert_minutes": 120}` in the instrument's extra options to get an
  alert when it sends nothing for that long.
- **The database refused a message**: the analyzer is not told "received", and the raw message is saved in
  `data/unsaved/` in the data folder so nothing is lost.
- **"LabSync is already running" but no window**: launching LabSync again brings a copy hidden in the tray to the
  front. If that copy has stopped responding, LabSync offers to end it and start fresh.

### Imaging

Open **Imaging**, **Imaging settings…**, tick **Receive images**, add where images should go under
**Where images go** (a DICOM node or a DICOMweb server), and point each imaging device at this computer
(AE title `LABSYNC`, port `11113`, both changeable).

### Integrations

Platform-specific extras live in plugins and are off by default. To use the bundled Serenity plugin, open
**Settings > Integrations**, turn on **Serenity** and paste the setup code from Serenity's Devices screen. Saving
adds a **Serenity** destination for results (Delivery) and one for images (Imaging), and the sidebar shows the
connection status.

#### Sending to Serenity: integration or REST destination?

The two settings do different jobs. **Settings > Integrations > Serenity** is the *connection*: the address and
this computer's device key (both from the setup code), a status check-in every minute, and the imaging devices
Serenity allows. A **destination** under Delivery is *where results go*. The integration on its own sends nothing;
the **Serenity** destination it adds is what sends results, using that connection.

| | Serenity integration + **Serenity** destination | **REST endpoint** destination pointed at Serenity |
|---|---|---|
| Use it when | Normal setup for any site on Serenity | Only for a server that can't issue a setup code, or a 1.x setup carried over by the upgrade |
| What you enter | The setup code, once | URL, API key or login, and the payload format |
| Server endpoint | `POST /device-gateway/lab-results` with `X-Device-Key` | Whatever URL you enter (1.x: `/emr/lab-analyzer-results`) |
| Format | Fixed: the 1.x (legacy) JSON the gateway reads; nothing to choose | Your choice: `labsync`, `legacy` or `fhir` |
| Repeats | Dropped by the server (`Idempotency-Key`) | No repeat check: a retry after a lost answer is stored again |
| Images, status, allowed imaging devices | Yes | No |

Use one or the other for the same instruments, not both: with both turned on, every result is stored in Serenity
twice. LabSync warns when it sees this (a REST or FHIR destination with the same host as the paired address), and
it doesn't add a Serenity results destination when pairing if a REST destination already sends there. To move
from the 1.x REST destination to pairing, pair, add the Serenity destination, then turn the REST one off.
To fill in Lab Tests in ERPNext Healthcare, turn on **ERPNext Healthcare** there, enter the site address and an
API key and secret, then add an **ERPNext Healthcare** destination.
Details: [docs/PLUGINS.md](docs/PLUGINS.md).

### Appearance

Use the sun / moon button at the bottom of the sidebar, or **Settings > Appearance**, to switch between light,
dark and following the system.

### Simulation mode

To test sending to Serenity (or any destination) without real patients, turn on **Settings > General >
Simulation mode** (or **⋯ > Simulation mode…**). You have to type `SIMULATE` to confirm, and LabSync restarts.

While it is on:

- an orange **SIMULATION** banner stays across the top of the window; the window title, the tray icon and
  every page say so too;
- LabSync uses its own copy of the settings, database, images, logs and exports in `<data folder>/simulation`
  (a copy of the real settings is taken the first time), and its own credential-store entries
  (`LabSync-Simulation`), so a test setup code never replaces the real device key;
- **no analyzer port, serial port or DICOM port is opened**, so a real instrument's results can never be filed
  as simulated. Instruments keep their results until normal mode is back, as when the computer is off;
- **Make test data…** (on the banner) builds results for any of your instruments or any supported model, in
  its own protocol (ASTM, HL7 or POCT1-A) through LabSync's real parser, or a CT / MRI / X-ray / ultrasound /
  mammography study, and sends them through the normal delivery path. Sample, patient and accession numbers
  start with `SIM-` unless you type the barcode of a test order;
- everything sent is marked: header `X-LabSync-Simulation: true`, `"simulated": true` in the JSON payloads
  (also inside `patient` in the 1.x format), the FHIR `HTEST` security label, HL7 processing ID `T`, and
  `SIMULATION` in DICOM patient names and descriptions.

Turning it off restarts LabSync with the real data. Simulated results stay in the simulation folder and are
never sent again: the simulation database is stamped as such, and normal mode refuses to open it.

### Data folder

| OS | Location |
|---|---|
| Windows | `%LOCALAPPDATA%\LabSync` |
| macOS | `~/Library/Application Support/LabSync` |
| Linux | `~/.local/share/labsync` |

Override with `--home <folder>` or `LABSYNC_HOME`. It holds `config.json`, `data/labsync.db`, `logs/` and
`exports/`, and with imaging on, `data/imaging/` (`imaging.db`, `images/`, `state.json`).

### Command line

```text
labsync-cli --headless                       run without the GUI (for a service / server)
labsync-cli profiles [--markdown]            list instrument profiles
labsync-cli parse capture.bin --profile sysmex_xn_l [--options '{"checksum":"lenient"}']
                                             parse a byte capture offline and print JSON
labsync-cli check-config                     validate the configuration
labsync-cli simulation status|on|off [--yes] show or switch simulation mode (takes effect at next start)
labsync-sim astm|hl7|poct1a --port 5000      simulate an analyzer (for demos and commissioning)
labsync-sim astm --query S123                send a host query and print the reply
labsync-sim replay capture.bin --port 5000   replay real analyzer bytes
```

## Integrating with LabSync

### Result payload (`payload_format: "labsync"`)

Each report is POSTed as one JSON document. `Idempotency-Key` and `X-LabSync-Report-Id` carry the report `id`,
which stays the same on every retry and resend, so the receiver can de-duplicate.

```json
{
  "schema": "labsync.result.v1",
  "id": "5f0c1d2e3a4b4c5d9e8f7a6b5c4d3e2f",
  "instance_id": "LABSYNC-LAB1",
  "source": {
    "app": "LabSync",
    "version": "2.0.0"
  },
  "device": {
    "id": "dev-1a2b3c4d",
    "name": "Main hematology",
    "profile": "sysmex_xn_l",
    "vendor": "Sysmex",
    "model": "XN-L (XN-330/350/450/550)",
    "protocol": "astm"
  },
  "received_at": "2024-03-01T10:15:02+00:00",
  "is_qc": false,
  "patient": {
    "id": "P10234",
    "name": {
      "family": "DOE",
      "given": "JANE"
    },
    "full_name": "JANE DOE",
    "birth_date": "1980-01-31",
    "sex": "F"
  },
  "specimen": {
    "id": "123456",
    "instrument_specimen_id": "123456",
    "requested_tests": [
      "WBC",
      "HGB"
    ]
  },
  "results": [
    {
      "sequence": 1,
      "code": "WBC",
      "value": "11.2",
      "numeric_value": 11.2,
      "units": "10*3/uL",
      "flags": [
        "H"
      ],
      "abnormal": true,
      "observed_at": "2024-03-01T10:15:00"
    },
    {
      "sequence": 2,
      "code": "HGB",
      "value": "13.4",
      "numeric_value": 13.4,
      "units": "g/dL",
      "flags": [
        "N"
      ],
      "abnormal": false,
      "observed_at": "2024-03-01T10:15:00"
    }
  ],
  "comments": []
}
```

Optional members: `patient.alternate_ids`, `patient.physician`, `patient.location`, `specimen.type`,
`specimen.collected_at`, `specimen.priority`, `specimen.rack`, `specimen.position`, `results[].name`,
`results[].reference_range`, `results[].status`, `results[].comments`, `qc` (for QC runs), and `attachments`
(base64 images, when enabled on the destination).

The receiver should answer 2xx once the result is stored. 5xx and the statuses that describe the destination
rather than the result (401, 403, 404, 405, 407, 408, 409, 423, 425, 429) are retried with backoff, and the
rest of the queue waits instead of failing item by item, so fixing a key or URL lets everything queued go out.
Other 4xx responses (400, 413, 422...) park the item as failed for review. Numbers that are not finite and
ambiguous values such as `1,234` are sent as text only, never as `numeric_value`.

### Existing 1.x integrations (`payload_format: "legacy"`)

Upgrading keeps the old `config.json` behaviour: the 1.x server settings become an HTTP destination using the
exact 1.x JSON shape (`instance_id`, `analyzer_type`, `patient{...}`, `results[...]`). The original file is kept
as `config.v1.backup.json`, and secrets move into the OS credential store.

The 1.x receiver (core-api-v2 `POST /lab-analyzer-results`) stores the top-level `timestamp` in a Postgres
`timestamp without time zone` column and keeps `patient` and `results` as JSON. So in this format every time is
local wall-clock time with **no** offset (an offset gets HTTP 400 "can't subtract offset-naive and offset-aware
datetimes"), the top-level `timestamp` is when LabSync received the result (the server shows the newest row per
sample by it), `dob` is a date or `null`, and a result without a sample ID is parked instead of sent, because the
server requires `patient.sample_id`. `patient.is_qc` is `true` for QC runs, so the server can keep them off
patients' orders (older servers ignore it).

In the LabSync and FHIR formats the opposite holds: every date-time carries a UTC offset, and a time the analyzer
sent without one is read as this computer's local time.

### Order lookup (host queries)

Set **Settings -> Order source** to an HTTP URL. When an analyzer asks for a specimen's work, LabSync calls

```text
GET <url>?specimen_id=S123&device_id=dev-1a2b3c4d
```

and expects `404`, `[]`, or:

```json
{"orders": [{"specimen_id": "S123", "tests": ["WBC", "HGB"], "priority": "R", "specimen_type": "serum",
             "patient": {"id": "P1", "family": "DOE", "given": "JANE", "birth_date": "1980-01-31", "sex": "F"}}]}
```

## Development

```bash
pip install -e ".[dev]"
pytest -q            # protocol, storage, delivery and end-to-end tests
ruff check src tests
pyinstaller packaging/labsync.spec --noconfirm     # frozen app in dist/
```

Code map:

| Path | Purpose |
|---|---|
| `src/labsync/protocols/` | Sans-I/O protocol handlers (ASTM, HL7, POCT1-A, vendor) producing a common `LabMessage` |
| `src/labsync/devices/catalog.py` | Instrument profiles and their defaults |
| `src/labsync/transport/` | TCP server/client and serial links; one handler per connection |
| `src/labsync/storage/` | SQLite store and outbox |
| `src/labsync/outbound/` | Payload formats, senders, delivery workers, order lookup |
| `src/labsync/engine.py` | Wires it together on a background asyncio loop; alerts |
| `src/labsync/imaging/` | DICOM storage node, image store and forwarding |
| `src/labsync/plugins/` | Platform integrations (Serenity) and the plugin loader |
| `src/labsync/instance.py` | Single-instance lock and "bring the running copy forward" |
| `src/labsync/gui/` | Tkinter interface |
| `packaging/`, `.github/workflows/` | PyInstaller spec, Windows installer, macOS DMG, CI and release |

Releases are automatic: every merge to `main` that touches the app publishes the next version, one step up
in the fourth number (3.0.0.7, 3.0.0.8, ...), worked out from the highest `v*` tag. The release workflow tests, builds both installers,
and publishes them with `SHA256SUMS`. Docs-only merges and merges with `[skip ci]` in the message do not release.
For a bigger step, set `src/labsync/_version.py` to e.g. `3.1.0.0` in a PR. macOS signing and notarisation run when the `MACOS_*` / `APPLE_*` secrets are set.

The 2.0 review and rewrite notes are in [docs/REVIEW.md](docs/REVIEW.md).

## License

Copyright (c) 2025-2026 Technote Consult. Author: Harrison Hammond.

LabSync is **source-available** under the [PolyForm Noncommercial License 1.0.0](LICENSE.md).
It is not an OSI "open source" license, because it does not allow commercial use without permission.
In plain terms:

- **You may** use, study, change and share LabSync for any noncommercial purpose: personal use,
  research, teaching, and use by charities, schools, public research, public health or safety
  organisations and government bodies.
- **You must credit us**: anyone who passes on a copy of any part of LabSync, changed or not, must
  include the license terms and the `Required Notice:` lines in [NOTICE](NOTICE).
- **You may not**, without written consent from Technote Consult, use LabSync for a commercial
  purpose, which includes embedding it or any part of it in another product or service that is sold,
  licensed or run for profit.

For commercial use, or if you are unsure whether your use counts as commercial, write to
**hello@technoteconsult.com**.

This summary is for convenience only; [LICENSE.md](LICENSE.md) is the binding text.

### Contributing

Contributions are welcome: open an issue or a pull request. By submitting a contribution you agree that
it is licensed under the same terms as LabSync (PolyForm Noncommercial 1.0.0), and that Technote Consult
may also license it, as part of LabSync, to commercial users who have its consent.
