# flea-flux

Send the files and folders you select in [Flea](https://github.com/thisisgm/flea) to a paired
[Flux](https://github.com/bjarneo/flux) device. The plugin adds **Send with Flux** to Flea's file
menu, with one submenu row for each device paired to your Flux daemon.

It uses Flea's native `send-target` plugin kind, so Flea draws the menu itself: no extra window, no
new keybinding, and no shell script in the middle.

## Requirements

- Flea 0.4.3 or newer with plugin support.
- `omarchy-flux` installed and `fluxd` running (`flux-cli status --json` should answer).
- The system Python 3 at `/usr/bin/python3`, for the plugin executable. It uses only the standard
  library. The executable names that interpreter directly instead of using `/usr/bin/env python3`,
  because a version-manager shim such as mise's `python3` aborts under Flea's 512 MiB plugin memory
  limit.

Built and tested against Flea 0.4.3 and Flux 0.20.2.

## Install

```sh
flea plugin add https://github.com/salmun-nister/flea-flux.git
flea plugin enable salmun-nister.flea-flux
```

`add` installs the plugin under `~/.config/flea/plugins/salmun-nister.flea-flux/` and leaves it
disabled. `enable` switches it on and checks its startup handshake. Confirm with:

```sh
flea plugin list
```

The Flux row should read `enabled`. If the Flea window was already open, restart it so Settings >
Plugins and the file menu pick up the new plugin. To pull future updates:

```sh
flea plugin update salmun-nister.flea-flux
```

To install from a local checkout instead, run `flea plugin validate "$PWD"`, `flea plugin add "$PWD"`,
and `flea plugin enable salmun-nister.flea-flux`. Folder installations are copies, so remove, add,
and enable again after local edits.

## Use

1. Select one or more files or folders in Flea, or put the cursor on a file.
2. Open the selection menu and choose **Send with Flux**.
3. Choose your device, for example **Phone**.

Flea shows the result as a notice:

- `Flux queued 2 transfers for Phone.` — the files are queued and Flux delivers them in the
  background.
- `Phone is offline. Flux queued 1 transfer and will send it when Phone reconnects.` — a paired
  device can be offline; Flux's persistent desktop outbox keeps the files until it comes back.
- An error from Flux, for example that the device is no longer paired or the outbox is full, is
  shown as Flea's error notice.

Sending starts a transfer; it does not wait for the bytes to reach the device. Watch progress in
the Flux window's Files page or with `flux-cli transfers`.

Folders are accepted too. Flux archives each folder as a ZIP file, keeping its folder structure and
empty folders, and sends the archive. Files and folders are copied into Flux's outbox, so later
changes to the originals do not alter what was queued.

Only paired devices are listed. Unpaired computers and phones that merely appear on the network are
not send targets. A paired device is listed as ready even while offline because Flux can queue for
it.

### Menu icon

`manifest.json` points `mark` at `mark.svg`, Flux's monochrome Φ mark. Flea 0.4.3 draws that SVG on
the plugin's Settings row and rail rows, but its file-menu `send-target` rows only draw the named
`glyph` fallback (`cloud-upload`). Custom SVG marks in file menus were added upstream after 0.4.3
and ship in Flea 0.5.0. On Flea 0.5.0 or newer, the **Send with Flux** row in the right-click menu
uses `mark.svg` automatically, with no plugin change or setting.

## How it works

The plugin talks to `fluxd` directly over Flux's local Unix socket, using Flux's IPC protocol:

- `state` to list paired devices and their names.
- `share.files` to queue the selected paths for the chosen device ID.

It opens one short-lived socket connection per request. The socket path follows Flux's own rules:
`$FLUX_SOCKET` when set, otherwise `$XDG_RUNTIME_DIR/flux/fluxd.sock`, otherwise
`/run/user/<uid>/flux/fluxd.sock`.

It deliberately does **not** run `flux-cli`. Flea starts plugin processes with a 512 MiB
address-space limit, and Go binaries such as `flux-cli` reserve more virtual address space than that
at startup and fail before they can connect. The socket client avoids the problem, starts faster,
and uses the same daemon queue and error messages as the CLI. For the same reason the script starts
with `#!/usr/bin/python3` directly: resolving `python3` through a version-manager shim can launch a
larger runtime that aborts under the limit.

The plugin is a single executable, [`bin/flea-flux`](bin/flea-flux). It has no user settings. Its
manifest declares `selection` and `network` access: the plugin process reads the selected paths and
hands them over a local Unix socket to `fluxd` (with no child processes), and `fluxd` transmits the
files over the network to the paired device. The menu mark in `mark.svg` is Flux's own mark from
the Flux project, painted by Flea as a one-color mask.

## Limits

- A send is bounded by Flea's 30-second plugin request deadline. The plugin stops waiting after 24
  seconds and reports an error, so a large selection does not leave the plugin marked failed. Flux
  may still finish queueing that selection after the notice; run `flux-cli transfers` before
  retrying so you do not queue it twice.
- Flux's desktop outbox holds at most 100 files or folder archives. Flux reports a full outbox as
  an error, which Flea shows.
- The notice says a transfer was queued, not that the device received it. Use Flux's Files page or
  `flux-cli transfers` to confirm delivery.

## Troubleshooting

| What you see | What to check |
| --- | --- |
| No **Send with Flux** row in the file menu | `flea plugin list` should show `salmun-nister.flea-flux` enabled with no failure. Restart an already-open Flea window after installing. |
| The **Send with Flux** row is disabled | Flea fetched no paired device. Check `flux-cli status --json`: `fluxd` should be running and show a `"paired": true` device. |
| `Flux is not running. Start fluxd with: flux-cli on` | Start the daemon with `flux-cli on`. If you use a non-default `FLUX_SOCKET`, make sure the Flea session has the same value. |
| `Flux did not answer within 24 seconds...` | Check `flux-cli transfers` before sending again; a large folder archive may still be queueing. |
| An error naming a device or "outbox" | The selection was not queued. Refresh the menu to reload devices, then check the Flux window for a full outbox or a device that was unpaired. |

## Development

The tests run the real executable against a fake `fluxd` Unix socket. They cover the handshake,
device filtering and cleanup, path preservation, online and offline notices, operation errors,
malformed replies, socket-path precedence, timeouts, invalid requests, and recovery after errors.

```sh
python3 -m unittest discover -s tests -v
```

To try a development copy in Flea without touching your installed plugins, use an isolated set of
XDG folders as described in Flea's `PLUGINS.md`, then run `flea --backend` or `flea --gui` from that
environment.

## License and attribution

This plugin is [MIT licensed](LICENSE), Copyright (c) 2026 Salmun-Nister.

It integrates with two MIT-licensed projects, and neither project is affiliated with or endorses
this plugin:

- **Flea** — [thisisgm/flea](https://github.com/thisisgm/flea), Copyright (c) 2026 GM. This plugin
  implements Flea's documented `send-target` plugin protocol and manifest surface. Flea itself is
  not bundled here; its plugin runtime draws the menu and invokes this executable.
- **Flux** — [bjarneo/flux](https://github.com/bjarneo/flux), Copyright (c) 2026 Bjarne Oeverli. This
  plugin uses Flux's local daemon IPC (`state` and `share.files`), and `mark.svg` reproduces Flux's
  symbolic Φ mark for Flea's menu and Settings rows. Flux and its artwork are not otherwise bundled.

The full copyright notices and MIT permission terms for Flea and Flux are reproduced in
[LICENSE](LICENSE).
