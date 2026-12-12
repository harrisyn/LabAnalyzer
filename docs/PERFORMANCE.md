# Window performance review (December 2026)

Reported: the installed app felt laggy, used a lot of memory, and took a while to redraw after being
minimised and restored.

## How it was measured

A data folder with 8 analyzers, 90 days of results (30,000 reports, 150,000 observations, 30,000 deliveries,
200 failed) and an imaging queue of 3,000 studies (300,000 images), with a feeder sending a result every
half second throughout. The same scripts ran against the LabSync 2.0 base and this change, under X on Linux
(numbers on Windows differ, the ratios should hold).

| | Before | After |
|---|---:|---:|
| CPU while hidden in the tray, results flowing | 17.2 % | 4.1 % |
| CPU on Results / Imaging / Instruments page | 11.5 / 21.5 / 11.3 % | 5.9 / 5.1 / 4.7 % |
| Longest the window froze (Results / Imaging / Instruments) | 133 / 349 / 66 ms | 30 / 48 / 6 ms |
| Redraw after a maximise-sized resize (Results / Delivery) | 132 / 139 ms | 53 / 68 ms |
| Redraw after restoring the window (Results / Delivery) | 37 / 34 ms | 22 / 23 ms |
| One refresh: imaging list / delivery / messages / results | 238 / 123 / 26 / 42 ms | 49 / 6 / 11 / 26 ms |
| Counters at the top (every 2 s) | 37 ms | 6 ms |
| Memory after start-up / after visiting every page | 101 / 108 MB | 105 / 114 MB |

Memory: no leak in either version (5 minutes of traffic: Python heap flat, process growth tapering off as the
SQLite caches fill). About 50 MB is the libraries themselves (aiohttp, pydicom and pynetdicom when imaging is
on, Pillow, Tk). The few MB more after this change are the new device cards and the window's own read
connection to the database.

## What was slow, and the fix

1. **Everything kept running while the window was hidden.** Every 2 s the counters queried the database
   (including two full scans of the imaging queue), the sidebar integration chips were destroyed and recreated,
   and the Imaging page rebuilt its list. Now nothing is refreshed while the window is minimised or in the tray;
   on restore it catches up once. Log lines that arrive meanwhile are kept (newest 4,000) and added in one call.
2. **Lists were rebuilt from scratch on every refresh** (up to 2,000 rows on Results, 1,000 on Messages).
   They now update in place: new rows are inserted, changed rows edited, removed rows deleted. Selection and
   scroll position stay, and a column sort now survives refreshes (it used to reset).
3. **The imaging study list grouped the whole queue and then ran one query per study** (201 queries, ~200 ms
   on a busy queue) every 2 s. It now walks the newest images by the received-time index until it has enough
   studies and aggregates just those (3 queries). The status counters use partial indexes (open deliveries,
   files still on disk). The Imaging page refreshes when something changes, or every 10 s for retries and holds.
4. **The window waited for the engine's writes.** Both shared one SQLite connection behind one lock, so a
   large incoming message froze the UI until it was stored. The window now reads on its own read-only
   connection (WAL lets readers and the writer work at the same time). Indexes were added for the failed
   deliveries list and for per-instrument results.
5. **Redraws tiled tiny images thousands of times.** Tk draws an image element's edges and middle by tiling,
   never stretching. The list heading image was 8 px wide, so each column heading was drawn ~300 times per
   redraw, and the card, pill and sidebar images had small middles too. On restore or maximise every one of
   them was redrawn. The images are now drawn small (as before) and widened once in memory, so each redraw
   copies a handful of tiles. They are also opaque, so Tk copies instead of blending.
6. Smaller things: the sidebar chips, the Start/Stop receiving button and the counters are only touched when
   their text changes; device status updates carry their own copy of the connected-peer list.

## Instruments grid

The Instruments page now shows a card per instrument (the multi-listeners design, in the current style):
state, the port it listens on (or the serial port, or the host it dials), allowed addresses, the devices
connected right now, last message and counts, any error, and Edit, Pause/Resume, Reconnect and Results on the
card (Results opens the Results page filtered to that instrument). Clicking a card selects it for the buttons
at the top; double-click edits. When imaging is on, the DICOM node gets a card with its port, AE title, who is
sending right now (the receiver now tracks open associations) and images in the last 24 h. The list view is
still there (**List view** / **Grid view**, remembered in the settings file as `instruments_view`).
