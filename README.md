# img-viewer

A small, single-file PNG viewer for Windows, macOS, and Linux, built with
[Tkinter](https://docs.python.org/3/library/tkinter.html) and
[Pillow](https://python-pillow.org/). Point it at a `.png` file, a list of
PNG files, or a folder of PNGs and browse them with the arrow keys.

A separate `web_viewer.py` offers the same folder browsing in a web browser,
including on a phone on the same Wi-Fi. It requires a PIN and is started
separately from the desktop viewer.

## Features

- Open a PNG file directly to show only that file, pass several PNG files to
  browse them in the given order, or open a folder and start at its first PNG.
- When a folder or multiple files are open, step through the listed PNGs with
  `Left` / `Right` (wraps at the ends).
- Sort the current list from the **Sort** menu by name, date created/changed,
  date modified, or file size, and optionally reverse the order. Creation time
  is used where the filesystem exposes it through Python; elsewhere (notably
  Linux), the created/changed sort uses the file's metadata-change time. Name
  order is the tie-breaker for every sort mode. Your sort menu choices are
  remembered in `config.yaml` the next time the viewer starts.
- Play a slideshow in the current sort order (including reversed order) from
  the **Slideshow** menu or with `Space`. Each image is shown for the selected
  speed (1, 2, 3, 5, 10, 20, 30, or 60 seconds) before advancing, and the
  slideshow wraps from the last image back to the first. Turn on
  **Slideshow > Shuffle** (or set `slideshow.shuffle: true` in `config.yaml`)
  to play all images in a fresh random order each pass instead of the sort
  order. Use `Left` / `Right` while playing to jump to another image; the
  slideshow continues from there.
  The chosen speed and shuffle setting are remembered in `config.yaml`. Pass
  `-s` / `--slideshow` on the command line to start playing as soon as the
  viewer opens.
- Toggle a metadata panel from the **View** menu or with `M`. When visible,
  it fills the left third of the window and the image is scaled and centered
  in the right two thirds; when hidden, the image uses the full window. The
  panel shows the current file name, pixel dimensions, image mode, file size,
  and modification date, plus embedded metadata when present: PNG text chunks
  (`tEXt`, `zTXt`, `iTXt`), EXIF tags, DPI, gamma, sRGB intent, and ICC
  profile size. Long metadata is trimmed with a `+N more embedded fields` note
  so the panel stays on screen. The toggle choice is remembered in
  `config.yaml`.
- Switch to full-screen mode with `F11` or **View > Full screen** (the menu
  bar is hidden while full screen). In full screen, the mouse cursor hides after
  two seconds without movement and reappears when the mouse moves. `Esc` leaves
  full screen and returns to the window at its previous size and position; `F11`
  toggles it as well. When not in full screen, `Esc` closes the viewer as before.
- Images are scaled to fit the window and re-rendered as you resize it.
- Handles transparent PNGs, 16-bit grayscale PNGs, and EXIF orientation.
- A corrupt or unreadable PNG shows an error message in the window instead of
  closing the viewer.

## Requirements

- Python 3.9 or newer
- Pillow
- PyYAML

Tkinter ships with most Python installers. On some Linux distributions you may
need to install it separately (for example, `sudo apt install python3-tk`).

## Setup

```sh
pip install pillow pyyaml
```

## Tests

```sh
python -m unittest discover -s tests -v
```

## Usage

```sh
python viewer.py "C:\path\to\image.png"
python viewer.py "C:\path\to\one.png" "C:\path\to\two.png"
python viewer.py "C:\path\to\folder"
python viewer.py --slideshow "C:\path\to\folder"
```

Options:

- `-s`, `--slideshow` — start with the slideshow already playing, using the
  saved speed from `config.yaml`. `Space` still pauses and resumes it.

`path` may be:

- A PNG file — opens only that file; other PNGs in its folder are not shown.
- Several PNG files — opens them in the given order and lets you browse the
  list. Every path must be a PNG file. The **Sort** menu starts with no order
  selected until you choose a sort option or **Reverse order**.
- A folder (only when given as the single `path`) — opens its first PNG in the
  configured sort order (ascending name order by default) and lets you browse
  every PNG in that folder.

If no `path` is given, the viewer opens the folder configured as
`default_folder` in `config.yaml`. That value must be an absolute path.

Only files directly inside the folder are listed; subfolders are ignored, and
the list only includes files with a `.png` extension (case-insensitive).

## Web viewer

Start the web viewer separately from the desktop viewer:

```sh
python web_viewer.py "C:\path\to\folder"
python web_viewer.py "C:\path\to\one.png" "C:\path\to\two.png"
python web_viewer.py
```

It accepts the same path arguments as `viewer.py` (including `default_folder`
when omitted) and uses the saved sort order from `config.yaml`. The order can
be changed from the page (see below). The port is
chosen randomly on the first launch, saved in `web_viewer.json` next to the
script, and reused on later launches when it is still free. If another program
has taken the saved port, a new free port is chosen and saved.

The viewer listens on all IPv4 interfaces and prints a local URL plus LAN
URL(s). On first launch, Windows may ask for firewall permission; allow Python
on private networks so a phone on the same Wi-Fi can connect. Pass
`--no-browser` to skip opening the local URL automatically.

### PIN

The web viewer asks for a PIN before showing the page, its image list, or any
image. Set a 4-12 digit PIN in `config.yaml`; quote it so leading zeros are
kept:

```yaml
web:
  pin: "012345"
```

If `web.pin` is empty or missing, `web_viewer.py` generates a 6-digit PIN and
saves it to `config.yaml`. The PIN is checked on the server and is never put
in a URL. Five wrong attempts from the same device within a minute temporarily
block further attempts. A successful login sets a session cookie that lasts
until the browser closes or the server restarts, and expires after 24 hours
without activity. If an open viewer page loses its session, for example after
a server restart, it reloads to the PIN screen. The server only accepts
requests whose `Host` header is a local hostname (including `.local` mDNS
names) or an IP address, and rejects cross-origin login requests.

The connection is plain HTTP, not HTTPS, so use it only on a network you trust.
Anyone on that network who knows the PIN can view the listed images while the
server is running. Some browsers try to upgrade typed or reloaded LAN addresses
to `https://` automatically; open the printed `http://` URL instead or turn off
the browser's HTTPS-only/HTTPS-First setting for this address. The server
rejects such HTTPS attempts and logs them at most once per minute per device.

### Web controls

- Use the on-screen left/right arrows, swipe left/right on the image, or press
  `Left` / `Right` to move between images. Navigation wraps at the ends.
- Open the **Sort** button in the top-right corner to change the order while
  browsing: choose **Name**, **Date created/changed**, **Date modified**, or
  **Size** under **Sort by**, and tick **Reverse order** to flip the order.
  The same options as the desktop viewer are used, and the choice is saved to
  `config.yaml` so the desktop viewer opens in the same order next time. When
  several PNG files were passed on the command line, **Given order** is also
  offered to return to the argument order.
- **Shuffle** reorders the list randomly for the running web viewer session
  only. It is not saved to `config.yaml` and does not affect the desktop
  viewer; while shuffled, the **Sort by** list shows **Shuffled**, and
  choosing any sort option (or restarting the web viewer) restores the sorted
  order. The image on screen stays put when the order changes.
- Tap or click the number in the top-center `x of N` control, type an image
  number, and press `Enter` (or leave the field) to jump there. `Escape` cancels
  the edit. Out-of-range numbers are clamped to the first or last image.
- The browser displays the original PNG files directly. The previous and next
  images are preloaded, and a missing or unreadable file shows an error message
  without breaking navigation.
- On phones and other narrow or touch screens, the image is scaled to fill the
  screen width and scrolls vertically when it is taller than the screen; the
  arrows float over the image instead of reserving side gutters.
- Double-tap the image on those screens to smoothly zoom to 2.25x around the
  tapped point and drag to pan around it; double-tap again to return to the
  full-width view.
  The arrows and the position box keep working while zoomed, and moving to
  another image resets the zoom.
- On larger screens with a mouse, hovering over the image zooms it to 200%
  around the cursor; moving the cursor pans the zoomed image with it. Moving
  off the image returns to the normal view.
- When a PNG has a `character` text chunk (the generated portraits do), its
  value is shown as a small label in the top-left corner of the image. Images
  without that chunk, or with an unusable value, show no label.

### Filters

The web viewer can offer filter categories based on the PNG text chunks
embedded in the images. Define them in `filters.yaml` (or `filters.json`) next
to `web_viewer.py`; the viewer picks up the first of `filters.yaml`,
`filters.yml`, or `filters.json` that exists. The committed
`filters.example.yaml` has no categories and documents the format:

```yaml
filters:
  color:                # category id (used to remember selections)
    label: Color        # name shown in the Filter panel (defaults to the id)
    chunk: color        # PNG text chunk read from each image
  finish:
    label: Finish
    chunk: comment
    values:             # label: text that must appear in the chunk
      matte: matte finish
      glossy: glossy finish
  batch:
    label: Batch
    chunk: batch
    values: [batch-1, batch-2]   # exact values only
```

Each category needs a `chunk`. Leave `values` out to offer every value found in
the images for that chunk, list strings to offer exact values, or map display
labels to text that must appear in the chunk value (case-insensitive). A
malformed category is skipped with a warning on stderr; a missing or unreadable
file just means no filters.

When at least one category is defined, the page shows a **Filter** button next
to **Sort**. Tick any number of values: values inside one category are combined
with OR, categories with AND, and images missing the chunk never match. The
position control and image list show only the matching images; sorting and
shuffling apply to the whole list and the filter stays on. **Clear filters**
returns to all images. The filter selection is kept for the running web viewer
session only and is not written to `config.yaml`. `filters.yaml`, `filters.yml`,
and `filters.json` are ignored by git, so local categories stay local; copy
`filters.example.yaml` to start.

## Controls

| Input              | Action                                                     |
| ------------------ | ---------------------------------------------------------- |
| `Left`             | Previous PNG (wraps around)                                |
| `Right`            | Next PNG (wraps around)                                    |
| `Space`            | Start or pause the slideshow                               |
| `M`                | Show or hide the metadata panel                            |
| **File** menu      | Quit the viewer                                            |
| **Sort** menu      | Change sort order or reverse the list                      |
| `F11`              | Toggle full-screen mode (also under **View > Full screen**) |
| **View** menu      | Turn the metadata panel or full-screen mode on or off      |
| **Slideshow** menu | Start/pause the slideshow, toggle **Shuffle**, and pick a speed under **Speed** |
| `Esc`              | Leave full-screen mode, or close the viewer if windowed    |
| `Q`                | Quit the viewer                                            |

The window title shows the current file name and its position in the folder.

## Configuration

Settings live in `config.yaml` next to `viewer.py`. Changing an option in the
viewer (such as the sort order, **Reverse order**, **Show metadata**, the
slideshow **Speed**, or **Shuffle**) updates that file, and the saved choices
are used on the next start. If the file is missing, the defaults are used. If
it exists but cannot be read or parsed, the viewer runs with defaults and
leaves the file untouched instead of overwriting it.

`config.yaml` is ignored by git. To start from an example, copy the committed
template:

```sh
cp config.example.yaml config.yaml   # macOS / Linux
copy config.example.yaml config.yaml # Windows
```

The example documents the available keys:

```yaml
default_folder: ""  # absolute folder path used when no path argument is given

sort:
  by: name      # name, created, modified, or size
  reverse: false

view:
  metadata: false  # true shows the metadata panel on startup

slideshow:
  interval: 3  # positive seconds (maximum 86400); menu presets: 1, 2, 3, 5, 10, 20, 30, 60
  shuffle: false  # true plays the slideshow in random order

web:
  pin: ""  # 4-12 digits for web_viewer.py; empty generates and saves a 6-digit PIN
```

Unknown keys are preserved when the viewer saves its menu options, so future
settings can be added to the same file.

## Files

- `viewer.py` — the desktop application (argument parsing, folder listing,
  sorting, image loading, configuration, and the Tkinter interface).
- `web_viewer.py` — the separate browser/phone viewer, PIN login, HTTP server,
  and embedded page assets. It reuses the desktop viewer's path, sorting, and
  configuration helpers.
- `config.example.yaml` — example configuration template to copy to
  `config.yaml`.
- `config.yaml` — your local settings (created when you change a menu option
  or when the web viewer generates a PIN; not committed).
- `filters.example.yaml` — example web viewer filter template to copy to
  `filters.yaml` or `filters.json` (the example defines no categories).
- `filters.yaml` / `filters.json` — your local web viewer filter categories
  (not committed).
- `web_viewer.json` — the saved port for the web viewer (created on first run;
  not committed).
- `tests/` — headless unit and regression tests for configuration, file
  collection, sorting, image loading, metadata, viewer state, web login,
  HTTP endpoints, web filters, and saved-port behavior.
- `LICENSE` — the MIT License.

## License

This project is licensed under the [MIT License](LICENSE).

## Limitations

- PNG files only; other image formats are rejected.
- One folder at a time, with no recursive browsing.
- In the desktop viewer, images are scaled down or up to fit the window; there
  is no pan/zoom. (The web viewer supports double-tap zoom and panning on
  phones, and hover zoom on larger screens.)
- The folder listing is captured at startup, so adding, removing, or renaming
  files requires restarting the viewer. Edits to an already listed PNG are
  loaded the next time it is shown.
- The web viewer uses plain HTTP without TLS and has no logout button; restart
  it to invalidate existing sessions and require the PIN again.
