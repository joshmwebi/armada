<p align="center">
  <a href="https://armadaos.dev/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset=".github/assets/armada-mark-white.svg">
      <img src=".github/assets/armada-mark-black.svg" alt="Armada" width="112">
    </picture>
  </a>
</p>

<h1 align="center">Armada</h1>

<p align="center"><strong>SteamOS-like Linux for ARM handhelds</strong></p>

<p align="center">
  Armada brings Steam, FEX, Proton, and a full Linux desktop to supported ARM64 gaming handhelds.
</p>

<p align="center">
  <a href="https://github.com/armada-os/armada/actions/workflows/build.yml"><img alt="Build status" src="https://github.com/armada-os/armada/actions/workflows/build.yml/badge.svg?branch=main"></a>
  <a href="https://armadaos.dev/"><img alt="Documentation" src="https://img.shields.io/badge/docs-armadaos.dev-18181a?style=flat"></a>
  <a href="LICENSE.md"><img alt="GPL-2.0-or-later license" src="https://img.shields.io/badge/license-GPL--2.0--or--later-18181a?style=flat"></a>
  <a href="https://discord.gg/HdmdSxTD5S"><img alt="Discord community" src="https://img.shields.io/badge/chat-Discord-5865F2?style=flat&amp;logo=discord&amp;logoColor=white"></a>
</p>

<p align="center">
  <a href="https://armadaos.dev/getting-started/flashing-to-an-sd-card/"><strong>Install Armada</strong></a>
  ·
  <a href="https://armadaos.dev/devices/supported-devices/">Supported devices</a>
  ·
  <a href="https://armadaos.dev/">Documentation</a>
  ·
  <a href="https://armadaos.dev/troubleshooting/known-issues/">Known issues</a>
</p>

> [!WARNING]
> Armada is prototype software under active development. Installation requires
> bootloader changes that can brick a device, corrupt partitions, or cause data
> loss. Check the current [supported-device list](https://armadaos.dev/devices/supported-devices/),
> back up your data, and read the complete [installation guide](https://armadaos.dev/getting-started/flashing-to-an-sd-card/)
> before proceeding.

> [!NOTE]
> **This is a personal fork, not the official Armada.** For the supported
> release, use [armada-os/armada](https://github.com/armada-os/armada). The
> rest of this README after the fork section is upstream's and applies to both.

## About this fork

### Goal

Get the most performance and smoothness out of the **AYN Odin 2**
(Snapdragon 8 Gen 2, Adreno 740 GPU) on Armada, and ship it as a signed image
that updates over the air like stock Armada.

Two rules shape every change:

- **Tune the chip, not individual games.** Every change is global and
  automatic, with no per-game settings to maintain. Games are only test loads:
  a GPU-heavy one, a CPU-heavy one, and menu and title screens for smoothness.
- **Measure before shipping.** A change goes in only if a repeatable test shows
  a gain and a broad check shows no regressions. Anything that did not help is
  dropped, even if it sounds like it should.

"Smooth" here means frames that arrive on time, measured as missed display
refreshes per minute, as well as higher average FPS.

### What it changes

| Area | Change | Why |
|---|---|---|
| Frame timing | `odin-game` service: shorter CPU time slices with a precise timer, display kernel workers at top priority, light CPU sleep only, while a game is open | Frames were late because of scheduler delays and slow wakeups from deep sleep |
| Core layout | Games stay on the fast cores (3-7); system services and Steam helpers move to the slow cores (0-2) while a game runs | Keeps background work from stealing time from the game |
| Menus | `odin-menu` user service: Gamescope and the Steam menu renderer run on fast cores | Steam menus stuttered when these threads landed on slow cores |
| Menus over a game | Opening a Steam menu moves Steam to the fast cores at once, and Steam draws on a high-priority GPU queue so it can cut in front of game frames | Steam shared a GPU queue with the game and sat on the slow cores: about 36 FPS with freezes up to 250 ms. Now about 59 FPS. The game loses about 9% FPS while a menu is being scrolled |
| Background load | Xalia stops once a game is drawing; `armada-powerd` no longer broadcasts fan and temperature | Xalia polls 1,800 times a second. Proton re-lists all ~130 partitions on every status broadcast, which cost 4-9% of a core |
| Streamlined mode | On by default (720p): Vulkan/D3D games still see 1080p in their own menus while Turnip quietly renders their screen-sized images at the size Steam picked (`TU_IMAGE_SHRINK`). Light games step up to 900p and then real 1080p on later launches, once ten minutes of play show they still hold 60 FPS there, and the display chip scales and sharpens the frame for free. Textures use the detail level meant for 1080p. 3D surfaces are shaded in 2x1 or 2x2 blocks only while a game can't reach 60 FPS without it (`TU_FORCE_VRS=auto`; interface, text, cut-out textures and post-processing always stay at full rate). OpenGL games that never load Turnip automatically stay on Steam's capped display size from their next launch. The switch is Steam's **Maximum Game Resolution**: pick Native in Settings > Display, or in one game's properties, to turn all of it off from the next launch | The GPU-heavy test game went from about 32 to 65 FPS on average while still showing 1920x1080 in its settings. The picture is softer than native 1080p, and fine texture detail can look softer in the heaviest games |
| HDMI | Kernel patch for the Odin 2 LT8912B HDMI bridge, plus an EDID service | Fixes 1080p60 output on external displays |
| External brightness | `odin-ext-brightness`: real backlight control over DDC/CI, or smooth dimming on displays without it | The brightness slider did nothing on an external monitor |
| Controllers | udev rule for the Steam Controller over Bluetooth | Not detected without it |
| Signing | The image trusts this fork's cosign key (`ghcr.io/joshmwebi/armada`) | Over-the-air updates require signed images |

On title screens, the timing changes cut missed refreshes from 93 to 8 per
minute in one test game and from 52 to 6 in another.

### Planned

Driver (Turnip) and compiler backports, a tuned FEX build for Windows games,
newer DXVK and VKD3D-Proton, GPU clock and memory tuning, and further work on
input and menu latency. Kernel arguments, device tree and base-image changes
are tested by hand on a device before they go into the image.

### Relationship to upstream

The fork follows `armada-os/armada` `main` and keeps its changes small and
Odin 2 specific, so they are easy to rebase and offer upstream. Fixes that are
useful beyond the Odin 2 are meant to go back to Armada as pull requests.

### Installing

Builds run on GitHub Actions and publish to `ghcr.io/joshmwebi/armada`. Once a
build has succeeded, an Odin 2 already running Armada can switch to the fork
and back:

```console
$ sudo bootc switch --enforce-container-sigpolicy ghcr.io/joshmwebi/armada:testing  # use the fork
$ sudo bootc switch --enforce-container-sigpolicy ghcr.io/armada-os/armada:testing  # back to stock
```

`--enforce-container-sigpolicy` makes the device refuse any image that is not
signed with the expected key. Without it, `bootc` records the image as
unverified and skips the signature check on every later update.

Reboot after either command. The previous image stays available as a rollback
(`sudo bootc rollback`). No support is offered for this fork. Report bugs here,
not to the Armada project.

## About Armada

Armada is a gaming-focused Linux distribution built on
[Fedora bootc](https://github.com/bootc-dev/bootc) with device support derived
from [ROCKNIX](https://github.com/ROCKNIX). It combines a console-first Steam
experience with a full KDE Plasma desktop while remaining an open, image-based
operating system.

Highlights include:

- ARM64 Steam with FEX translation and Proton compatibility
- Gaming Mode and a full KDE Plasma Desktop Mode
- Over-the-air operating system updates
- SD-card boot with optional internal-storage installation
- Handheld-focused power, fan, controller, and calibration controls
- Per-game compatibility settings through Armada Control

## Documentation

The [Armada documentation](https://armadaos.dev/) is the source of truth for
device support, installation, updates, current limitations, and recovery. Use
the guides there rather than instructions copied from older releases or posts.

| I want to… | Guide |
|---|---|
| Install Armada | [Flash to an SD card](https://armadaos.dev/getting-started/flashing-to-an-sd-card/) |
| Check my handheld | [Supported devices](https://armadaos.dev/devices/supported-devices/) |
| Learn the interface | [Using Armada](https://armadaos.dev/using-armada/) |
| Update an installation | [Updating](https://armadaos.dev/getting-started/updating/) |
| Find help | [FAQ](https://armadaos.dev/troubleshooting/frequently-asked-questions/) · [Known issues](https://armadaos.dev/troubleshooting/known-issues/) |
| Report a bug | [Github Issues](https://github.com/armada-os/armada/issues)

## Development

This repository assembles the Armada bootc image and its flashable disk images,
along with the upstream-derived packages it ships (see
[`packages/`](packages/README.md)). The development recipes require
[just](https://just.systems/) and [Podman](https://podman.io/):

```console
$ just check   # Run the test suite and check recipe formatting
$ just build   # Build the bootc image as localhost/armada:dev
$ just disk    # Make a flashable image, output/armada-<version>.img.gz
$ just --list  # Show every recipe
```

Each package builds as a stage in `packages/Containerfile` and is published
under a tag derived from its own sources, so an unchanged package is never
rebuilt. `just build` builds only the packages you changed and uses the
published images for the rest.

### Testing changes in a container

On an ARM64 Linux machine, userland changes can be tested without flashing a
device: the image boots as a rootless Podman container, with Steam or Plasma
in a window.

```console
$ just build        # Build the image from your checkout
$ just run steam    # Boot it and start the Steam session
$ just run desktop  # Or the Plasma desktop
$ just sync         # Copy system_files and Decky edits in, no rebuild
```

It needs Linux 6.7+ and a Wayland session. Kernel, boot and hardware changes
still need a device.

Issues and pull requests are welcome. For installation or device support, check
the [troubleshooting documentation](https://armadaos.dev/troubleshooting/frequently-asked-questions/)
or ask in the [Armada Discord community](https://discord.gg/HdmdSxTD5S).

## Credits

See the [project credits](https://armadaos.dev/project/credits/) for the upstream
projects and contributors that make Armada possible. The Armada logo was
created by [Rax](https://github.com/Raxcoms).

## License

Armada's own code is licensed under **GPL-2.0-or-later**. Bundled components
retain their upstream licenses. See [LICENSE.md](LICENSE.md).
