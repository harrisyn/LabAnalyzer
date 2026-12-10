# Integrations (plugins)

LabSync talks to any system through its generic destinations: REST/JSON, FHIR R4, HL7 over MLLP and folders for
lab results; DICOM nodes and DICOMweb servers for images. An **integration** adds what one particular platform
needs on top of that, for example:

- pairing with a one-time code, and a key kept in the operating system's credential store,
- its own destination types for results and images (no address or key to type in),
- a status heartbeat, and imaging devices registered on the platform's side that may send through this computer.

Integrations are **off by default** and nothing they add is shown until one is turned on under
**Settings > Integrations**. Sites that don't use the platform never see it.

## Writing one

A plugin is a subclass of `labsync.plugins.Plugin`, published by any Python package through the
`labsync.plugins` entry point group:

```toml
[project.entry-points."labsync.plugins"]
myplatform = "myplatform_labsync:MyPlatformPlugin"
```

```python
from labsync.plugins import Link, Plugin
from labsync.outbound.senders import HttpSender


class MyPlatformPlugin(Plugin):
    id = "myplatform"
    name = "My Platform"
    summary = "Send results and images to My Platform."
    lab_destination_types = {"myplatform": "My Platform"}      # optional
    imaging_destination_types = {"myplatform": "My Platform"}  # optional
    secret_fields = ("api_key",)                                # kept in the credential store

    def defaults(self):
        return {"url": "", "api_key": ""}

    def configured(self, settings):
        return bool(settings["url"] and settings["api_key"])

    def validate(self, settings):
        return [] if settings["url"] else ["My Platform: enter its address"]

    def make_sender(self, dest, settings):                      # lab results
        return HttpSender({**dest, "url": settings["url"] + "/results",
                           "auth": {"method": "api_key", "header": "X-Api-Key", "api_key": settings["api_key"]}})

    def make_imaging_destination(self, spec, settings, imaging_config):
        ...  # an object with id, name, configured and send(rows) -> [Outcome]; see labsync.imaging.destinations

    def make_link(self, settings):                              # optional heartbeat
        return MyLink(settings)

    def settings_panel(self, parent, settings):                 # optional Tk panel with collect() -> settings
        ...


class MyLink(Link):
    interval_seconds = 60

    def check(self, report):          # blocking; return the platform's answer or None
        ...

    def remote_nodes(self, answer):   # optional: [{"name", "ae_title", "allowed_ips"}]
        ...
```

Settings are stored under `config["plugins"][<id>]` with `enabled` plus the plugin's defaults. A destination of a
plugin type whose plugin is turned off is reported by validation and not sent to; its queue is kept.

## Bundled: Serenity

`labsync.plugins.serenity` pairs LabSync with a Serenity organisation.

1. In Serenity open **Devices**, register this computer and copy its setup code (`SRN1.…`, shown once; it carries
   the API address and the device key).
2. In LabSync open **Settings > Integrations**, turn on **Serenity**, paste the setup code and save. A Serenity
   destination for results (Delivery) and one for images (Imaging) are added for you; the sidebar shows the
   connection status.
3. If results already went to Serenity through a **REST endpoint** destination (a 1.x upgrade), the results
   destination is not added, so nothing arrives twice. Add a **Serenity** destination under Delivery yourself and
   turn the REST one off when you're ready to switch.

The integration is only the connection; the Serenity destination is what sends results over it. The Serenity
destination always sends the 1.x (legacy) JSON the gateway reads, so it has no payload format to choose. See
"Sending to Serenity: integration or REST destination?" in the README.

Every plugin with a lab destination type gets the same treatment: setting it up adds its destination, and LabSync
warns (when saving, and in the log at start) when the plugin is set up but no destination sends to it, or when a
REST/FHIR destination points at the same host as the plugin's own destination (`Plugin.reaches`).

Everything uses the header `X-Device-Key`:

| Call | Purpose |
|---|---|
| `POST {url}/device-gateway/heartbeat` | Every 60 s: status of instruments, the lab outbox and the imaging queue. The answer names the imaging devices allowed to send through this computer. |
| `POST {url}/device-gateway/dicom/instances` | Images, multipart/related, with an outcome per image (stored, hold until an order exists, retry, reject) |
| `POST {url}/device-gateway/lab-results` | Analyzer results in the LabSync 1.x JSON shape, with `Idempotency-Key` = the report id |

A refused key (401/403) never parks results or images: they stay queued and go once a new setup code is entered.

## Bundled: ERPNext Healthcare

`labsync.plugins.erpnext` writes analyzer results into **Lab Tests** of the Frappe `healthcare` app (Marley
Health) on ERPNext, through Frappe's REST API. It sends results only; orders still start in ERPNext.

1. In ERPNext pick (or create) the user LabSync acts as. It needs read and write on **Lab Test** and read on
   **Lab Test Template** (submit too, if LabSync should submit). Open that user, **Settings > API Access >
   Generate Keys**, and copy the API key and secret.
2. In LabSync open **Settings > Integrations**, turn on **ERPNext Healthcare**, enter the site address
   (`https://erp.example.org`), the key and the secret (both go to the credential store), and save.
3. Add a destination of type **ERPNext Healthcare** under **Delivery** and use **Test**: it shows the ERPNext
   user it is connected as.

How a result finds its place:

- **The Lab Test.** The sample barcode is looked up as a Lab Test name or in the Lab Test's barcode field
  (`sample`, the Sample Collection, by default; set a custom field's name if your labels carry another number).
  ERPNext puts every test of one patient's sample type in the same Sample Collection, so one barcode can fill
  several Lab Tests. With **No barcode match: use the patient's draft Lab Tests** on, the analyzer's patient ID
  is tried as the ERPNext Patient ID.
- **The row.** Each analyzer result goes into the `normal_test_items` row whose test or event name matches the
  analyzer's code or test name, or, for a one-row template, the template's **Lab Test Code**. Case, spaces and
  punctuation are ignored. Anything else needs a line in the **Code map**: `WBC = White Blood Cell Count`.
  Abnormal flags go in the row's comment (`Flag: H`) unless someone wrote their own comment there.
- **Saving.** Each draft is saved with its whole result table and the `modified` stamp it was read with, so a
  technician's edit in between is never overwritten (ERPNext refuses, and LabSync reads the Lab Test again).
  `result_date` is set to the result's local date (`YYYY-MM-DD`). **Submit the Lab Test once every result is
  in** is off by default, so results are reviewed and submitted in ERPNext.

| Situation | What LabSync does |
|---|---|
| Wrong key/secret, missing permission (401/403), wrong address (404), 5xx, 429, network/TLS | Keeps the result queued and retries with backoff |
| No Lab Test for the barcode yet | Retries that sample only (the rest of the queue still goes) for 24 hours, then parks it |
| Lab Test changed while saving (TimestampMismatchError) | Retries; the next try reads the Lab Test again |
| Same result sent again | Writes nothing; delivered |
| Lab Test already submitted with the same values | Delivered; with other values: parked ("cancel and amend it in ERPNext") |
| No result matches any row | Parked, naming the codes and the Lab Test's rows, so the code map can be completed |

Written against the healthcare app's `develop` branch (December 2026) and Frappe v15's `/api/resource`
API. Descriptive, sensitivity and organism tables, and the newer Observation / Diagnostic Report flow, are
not filled.
