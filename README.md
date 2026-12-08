# LibreELEC and CoreELEC TV-box images

Thin adapter around pinned upstream Kodi TV-box releases for Amlogic boxes:
LibreELEC 12.2.1 (AMLGX, mainline kernel) and CoreELEC 21.3 (Amlogic-ng and
Amlogic-ne, vendor kernel). Upstream owns the kernel, drivers, device trees,
Kodi and the image layout. This repository changes only:

- **the device tree**: LibreELEC's `uEnv.ini` names it, CoreELEC copies it to `dtb.img`;
- **the writable STORAGE partition**: owner files from `config/storage/` (they
  appear under `/storage`, e.g. `.kodi/userdata/advancedsettings.xml`) and the
  requested Kodi add-ons with their required dependencies, resolved from the
  release's own add-on repositories (the distribution's binary repository for
  the box architecture, then the official Kodi Omega repository).

The platform writes `config/tvbox.json` (release, flavor, architecture, device
tree, pinned image and twin checksums, add-on repositories and add-on ids) from
its generated target registry.

## First boot

Two one-shot units run from `/storage/.config/system.d`, a systemd unit path on
both distributions:

- `openfactory-grow-storage.service` grows STORAGE to the end of the card while
  mounted. LibreELEC's own first-boot resize (`.please_resize_me`) creates an empty
  filesystem, which would erase the shipped files, so it is not used.
- `openfactory-kodi-addons.service` enables the installed add-ons through Kodi's
  local JSON-RPC (Kodi registers add-ons it finds on disk as disabled) and checks
  each one. It retries on the next boot until it succeeds.

## The twin

Each bundle also carries `twin/`: LibreELEC 12.2.1 for x86-64 with the same
STORAGE files (binary add-ons from the x86-64 repository), booting straight into
Kodi. Booted in a VM with a virtio-gpu 3D display, it shows that the Kodi
configuration and add-ons work. It does not show that the box image boots on a
given box: video output, Wi-Fi and the remote depend on the board revision and
its device tree, and OpenFactory does not test on hardware.

## Building

Run `./build.sh`. `install-dependencies.sh` provisions mtools, e2fsprogs,
util-linux, squashfs-tools and qemu-img on Fedora or Debian when run as root.
`KODI_TVBOX_CACHE_DIR` may point to a private download cache. Images are
checked against their pinned SHA-256; repository indexes against the checksum
each repository publishes; add-on zips from the official Kodi repository against
their published SHA-256. The LibreELEC and CoreELEC add-on repositories publish no
per-file checksum (Kodi does not check them either), so the bundle records the
SHA-256 of each zip as downloaded. Nothing is flashed and the box is never touched.

`output/kodi-tvbox-firmware.zip` contains `images/*.img.gz` (write it to an SD
card or USB stick), `twin/*.qcow2`, `metadata/addons.json`, the owner's
`sources/`, `INSTALL.txt` and a `manifest.json` covering every file's checksum.

The adapter is MIT-licensed. LibreELEC, CoreELEC, Kodi and the add-ons keep their
own licences; their sources are available from the upstream projects named in
the manifest. Not affiliated with LibreELEC, CoreELEC or Team Kodi.
