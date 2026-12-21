# Stillroom user guide

[← Back to the README](../README.md)

This guide covers the shared image-editing workflow. For installation, launching and platform-specific settings, see the [Python quick start](../README.md#installation), [Docker / Unraid guide](../deploy/README.md), [macOS guide](../deploy/macos/README.md) or [Windows guide](../deploy/windows/README.md). The downloaded desktop packages have been tested on macOS Apple Silicon and Windows 10 x64, including sending images to a physical frame.

The Python commands below apply to a source installation; run them from the repository directory with your Python environment active. Desktop packages include Python and open the same editor in an application window.

## Contents

- [Local graphical interface](#local-graphical-interface)
- [Battery status](#battery-status)
- [Image backgrounds](#image-backgrounds)
- [Colours and conversion](#colours-and-conversion)
- [Queue, carousel and scheduled wake](#queue-carousel-and-scheduled-wake)
- [Queue API for scripts and AI agents](#queue-api-for-scripts-and-ai-agents)
- [Application name and independence](#application-name-and-independence)
- [Troubleshooting](#troubleshooting)

## Local graphical interface

For a source installation, activate your Python environment and launch:

```bash
python gui.py
```

This opens **Stillroom** in your default browser. The **Studio** tab keeps image editing on one page: configure and select a frame, drop a JPG/PNG/WebP/HEIC photo, rotate it, choose `crop` or `letterbox`, adjust the crop by dragging and zooming, convert, check the upright six-colour preview, then send it immediately or add it to the frame's queue. The **Queue** tab manages queued images and scheduled wakes.

No additional dependencies, web framework, build step, cloud service or account is required for this source-based workflow beyond the installed Python dependencies. The Python server listens only on `127.0.0.1`. When launched from a terminal, keep that terminal running while using the interface. HEIC uses the same optional `pillow-heif` dependency as the command-line converter.

### Set up a frame

Open **Manage frames**, then choose **Add a frame**. Enter a friendly name and the frame's hostname or IP address, choose its panel size and orientation, and select **Save frames**. The example below uses a demonstration address; replace it with your own frame's address.

![Manage frames with a Living room example, hostname, panel size, landscape orientation and battery status](images/guide-frames.jpg)

*Choose the panel model and orientation to match your physical frame.*

Frame settings are saved in `frames.json` beside the script and ignored by Git. Runtime battery readings are stored separately in `frame_status.json`, and queued binaries live under `queue/<frame_id>/` in the same folder. See [`frames.example.json`](../frames.example.json) for the configuration format. Changes made to `frames.json` by hand are loaded at the next application launch, and data for removed frames is cleaned up automatically on startup. A custom configuration path can be selected with `-c`.

## Battery status

The top frame bar shows each frame's last known battery level and how long ago it was checked (hover for the exact timestamp). Battery readings are updated automatically after every successful upload, during scheduled wakes, or on demand by clicking the refresh button (`↻`) next to the battery pill.

Stillroom never polls sleeping frames in the background. If a frame is asleep when you click refresh, Stillroom notifies you calmly and keeps the last known reading intact. Every saved frame's last known battery reading is also shown under its row in **Manage frames**.

### Crop and rotate

Select your frame and choose an image. In **Crop** mode, drag the photo inside the fixed-ratio frame and scroll or use the **Zoom** slider. Arrow keys also reposition the crop; Shift moves faster. Use the **90°** buttons to rotate the image and **Reset crop** to return to the initial crop position and zoom.

![Portrait crop of a dog, with rotation buttons, Reset crop and the Zoom slider](images/guide-crop.jpg)

*The portrait frame keeps the dog's ears and body visible, with room for the landscape.*

**Letterbox** keeps the whole image centred. The optional background controls fill empty space or transparent areas with a solid colour or a soft gradient; see [Image backgrounds](#image-backgrounds).

### Working files and launch options

Originals are untouched. Studio working images, previews and temporary BINs are saved under the system temporary directory and removed when you stop the application with Ctrl+C. Persistent files (`frames.json`, `frame_status.json` and `queue/`) stay in your configuration directory across restarts. If interrupted during conversion, shutdown waits for the worker to finish. Closing the browser tab alone does not stop the server. A page reload resets the editor, while saved frame configurations and queues remain intact. **Save a copy of the BIN** lets you keep an export before shutdown.

Optional launch flags (also listed by `python gui.py -h`):

```bash
python gui.py -c /path/to/frames.json  # use another configuration file
python gui.py -p 8765                 # choose a fixed local port
python gui.py -n                      # print the URL without opening the browser
```

The editor accepts one image at a time, up to 60 MB and 40 megapixels. Use the [command-line tools](CLI.md) for batches. The graphical interface uses the same palette, enhancements, dithering and binary packing as the CLI, with interactive crop positioning.

## Image backgrounds

Stillroom has one **Background (optional)** menu for both transparent pixels and letterbox space: **Solid colour** (white by default) or **Soft automatic gradient**. The gradient derives a muted tint from the visible subject and spans the entire frame. Its direction is adjustable. No extra dependencies are required.

Controls stay in place: colour and direction are greyed out when not applicable. For opaque images in Crop mode, no background is visible, so the background controls are disabled with an explanation. Zoom and Reset crop remain visible but disabled in Letterbox mode, which keeps the whole image in view.

To reproduce this example, select **Letterbox**, expand **Background (optional)**, and choose **Soft automatic gradient**. Adjust **Direction** to change its angle.

![Letterbox preview of the complete dog photo with a soft gradient filling the empty space and its background controls](images/guide-background.jpg)

*Letterbox preserves the whole photo; the automatic gradient fills the space above and below it.*

## Colours and conversion

Choose **Soft** for a gentler rendering, **Natural** to preserve the source colours, or **Vivid** for stronger contrast and colour. **Original** reproduces the former converter treatment. The six display colours cannot reproduce every source colour exactly; always check the converted preview. Physical results also depend on the panel and lighting.

Floyd–Steinberg is the fast default. Other methods offer different textures and can be slower. See the [colour profile reference](CLI.md#colour-profiles) and [dithering comparison](CLI.md#which-dithering-should-i-use) for details.

### Preview and send

Select **Convert & preview**. Floyd–Steinberg is the fast default; the menu also offers serpentine Floyd–Steinberg, Stucki, Sierra, classic Atkinson and optional epd-dither. The final preview is decoded from the actual BIN, not just the source photo. Changing any image or frame setting disables sending until you convert again.

![Converted six-colour landscape preview with Conversion ready status, Send to frame, Add to queue and Save a copy of the BIN](images/guide-preview.jpg)

*Check the actual converted image before sending it immediately, queueing it, or saving the BIN.*

Wake the frame and connect to the same network, then select **Send to frame** to display it right away, or **Add to queue** to append it to the frame's carousel (stored in `Keep` mode by default). Success on **Send to frame** means the device accepted the image; its physical display may still be rendering. Failure details appear on the page and you can retry without reconverting.

## Queue, carousel and scheduled wake

Select the **Queue** tab at the top of the page to manage the selected frame's upload queue and wake schedule.

![Queue and wake schedule view showing Wake schedule on the left and Up next items on the right](images/guide-queue.jpg)

*The top item (`Next`) is sent at the next wake. Toggle `Keep` / `Once` per image to mix rotating artwork with one-time updates.*

### How the queue works

- **One rotating queue per frame:** the image at the top (**Next**) is always the next one sent. Use the `↑` and `↓` buttons to change the order, or `✕` to remove an item.
- **Keep vs. Once per image:**
  - **↻ Keep** *(default when adding from Studio)*: after the image is sent, it rotates to the bottom of the queue so your collection loops automatically.
  - **1× Once**: after the image is sent, it is removed from the queue and its files are deleted — ideal for a daily calendar, weather board or temporary announcement.
- **Send next now ↗:** pushes the **Next** image immediately to an awake frame using the exact same rotation/removal rules as a scheduled wake.
- **Lightweight storage:** only the converted `.bin` and upright preview `.png` are stored under `queue/<frame_id>/` — Stillroom does not copy or archive your original photos.

### Scheduled wake

Fraimic frames with `/api/wake-schedule` firmware support can wake automatically on a schedule. Older firmware versions are detected automatically when syncing and flagged with an update notice.

- **Fixed time:** choose up to 4 daily wake times (in your local time) and which days of the week the frame should wake.
- **Every *x* hours:** wake at regular intervals (`1`, `1.5`, `2`, `3`, `4`, `6`, `8`, `12`, or `24` hours, aligned to the frame's clock from midnight) on the selected days.
- **Clock offset & daylight saving:** Stillroom reads the frame's internal clock automatically and translates your local wake times as needed. If your machine's or frame's daylight saving offset changes, Stillroom detects the drift and re-syncs the schedule at the next wake. Click the green **Synced · Next wake** pill to inspect the next five upcoming wake times in your local time.
- **First sync & offline frames:** if the frame is asleep when you click **Save & sync**, your settings are saved locally as *Pending sync*. For a frame that does not yet have a wake schedule enabled, tap it once to wake it and click **Sync now** so it learns its first wake time. Later edits sync automatically at the next wake or manual upload.
- **Keep Stillroom running & battery saving:** the frame wakes for ~2 minutes (`max_idle`) waiting for Stillroom to push the next image. After a successful scheduled upload, Stillroom sends `/api/sleep` so the frame finishes rendering and sleeps early to save battery (ignored while charging). If a scheduled delivery fails, a discrete notice appears above the queue until dismissed or superseded by a successful send. Always-on hosts such as Docker / Unraid are ideal for scheduled queues; a closed desktop app cannot push while asleep.
- **Active schedule with an empty queue:** if you remove all queued images while **Enable scheduled wake** is still on, Stillroom skips uploading so the display does not refresh needlessly. Disable **Enable scheduled wake** and click **Save & sync** if you want to save battery.

## Queue API for scripts and AI agents

You can push a standard image (`JPG`, `PNG`, `WebP`, `HEIC`) or a pre-built `.bin` directly into a frame's queue over HTTP — useful for cron jobs, Bash scripts, Home Assistant, or AI agents generating a daily calendar, news brief or weather board.

### Optional API token

For one-line script access without browser sessions, set `STILLROOM_API_TOKEN` in Stillroom's environment (leave it empty or unset if you don't need script access). Generate a random secret on macOS, Linux or Unraid with:

```bash
openssl rand -hex 32
```

Then pass it as `Authorization: Bearer <token>`:

```bash
# Push a daily PNG to the front of the queue as a one-time image:
curl -X POST "http://127.0.0.1:8080/api/frames/living-room/queue?keep=0&front=1" \
  -H "Authorization: Bearer $STILLROOM_API_TOKEN" \
  -H "X-Filename: daily_agenda.png" \
  --data-binary @daily_agenda.png
```

Without `STILLROOM_API_TOKEN`, local scripts can fetch the current session token first:

```bash
TOKEN=$(curl -s http://127.0.0.1:8080/api/state | jq -r .token)
curl -X POST "http://127.0.0.1:8080/api/frames/living-room/queue?keep=0&front=1" \
  -H "X-Studio-Token: $TOKEN" \
  -H "X-Filename: daily_agenda.png" \
  --data-binary @daily_agenda.png
```

### Query parameters

| Parameter | Values | Default | Purpose |
| --- | --- | --- | --- |
| `keep` | `1` / `true`, `0` / `false` | `1` | `1` stays in carousel (`Keep`); `0` deletes after sending (`Once`) |
| `front` | `1` / `true`, `0` / `false` | `0` | `1` inserts at the top of the queue (`Next`); `0` appends at the end |
| `fit` | `crop`, `letterbox` | `crop` | Framing mode (ignored for `.bin` uploads) |
| `profile` | `soft`, `natural`, `vivid`, `original` | `soft` | Colour look (ignored for `.bin` uploads) |
| `dither` | `fs`, `fs-serpentine`, `stucki`, `sierra`, `atkinson`, `epd` | `fs` | Dithering method (ignored for `.bin` uploads) |
| `background` | `solid`, `gradient` | `solid` | Background for letterbox / transparency |
| `background_color` | `#RRGGBB` | `#ffffff` | Solid background colour |
| `background_angle` | `0`–`360` | `90` | Gradient angle in degrees |
| `rotation` | `0`, `90`, `180`, `270` | `0` | Clockwise rotation before framing |

Replace `living-room` with your frame's **API ID** — shown with a one-click **Copy** button under each saved frame in **Manage frames** (new frames automatically get a readable slug from their name; IDs are also listed in `frames.json` and `GET /api/state`). `X-Filename` is optional: if omitted, Stillroom auto-detects whether the uploaded body is an image (`image.png`) or a panel-sized `.bin` (`image.bin`). When running behind Docker or a custom `FRAIMIC_PUBLIC_ORIGIN`, use that exact host and port in your `curl` URL.

## Application name and independence

The application is named **Stillroom**, with **LOCAL STUDIO** as its interface label. This is an independent open-source project for Fraimic-compatible frames, not affiliated with, sponsored by, or endorsed by Fraimic. Fraimic is referenced to identify compatible devices.

For a source installation, to choose a private display name, copy `branding.example.json` to `branding.local.json` beside `gui.py`, then edit `app_name`. For example:

```json
{"app_name": "Fraimic Studio"}
```

Restart the application to apply changes. This file is ignored by Git and excluded from the Docker build. Do not include it in public release archives or desktop packages. The public default is centralized in `branding.py`.

`STUDIO_APP_NAME` overrides the local file, for example:

```bash
STUDIO_APP_NAME="My Image Studio" python gui.py
```

For Docker/Unraid, set `STUDIO_APP_NAME="My Image Studio"` in `deploy/docker/.env`, then run `./deploy/manage.sh apply`. An empty value uses the public default in Docker; outside Docker it falls back to the local branding file if present, then the public default. The name appears in the page title, header and server startup/shutdown messages. The non-affiliation notice always stays visible, regardless of the display name. Frame settings, URLs, container names and storage locations remain stable. For desktop applications, use `branding.local.json` in the platform's settings folder. See the [macOS branding instructions](../deploy/macos/README.md#settings-and-use) and [Windows branding instructions](../deploy/windows/README.md#settings-and-personal-branding) for its location and the distinction between the interface title and the packaged application name.

### Appearance

Edit `web/style.css` to customize the palette, fonts and border radius in its opening `:root` block. HTML and behaviour are separate in `web/index.html` and `web/app.js`. The cream/peach background, serif headings and orange controls take inspiration from Fraimic's sign-in page; no remote assets are loaded.

## Troubleshooting

- **The page does not open (source installation):** keep the terminal running and open the URL it prints.
- **A desktop application does not open:** see the [macOS first-launch guide](../deploy/macos/README.md#first-launch-of-a-downloaded-app) or [Windows prerequisites and first launch](../deploy/windows/README.md#download-and-run). Use `python gui.py -n` to print the URL without launching a browser.
- **An image is rejected:** use JPG, PNG, WebP, HEIC or HEIF, within the 60 MB and 40-megapixel limits. HEIC/HEIF needs `pillow-heif`.
- **Send is disabled:** save a frame, load an image, and convert it. Changing image settings requires a new conversion before sending.
- **The frame cannot be reached:** wake it, check its address and verify that it is reachable over your local network. Conversion can still be previewed offline.
- **Conversion takes a long time:** use Floyd–Steinberg for a faster result.
- **A reload clears the photo:** this is expected; saved frame settings remain.

For Python installation and device-format issues, see [command-line troubleshooting](CLI.md#troubleshooting). For hosted access, see the [Docker / Unraid guide](../deploy/README.md).
