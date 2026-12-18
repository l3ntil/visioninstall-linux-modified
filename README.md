# visioninstall-linux-modified

Linux patches for [Datapath VisionInstall 7.35.0.65127](https://www.datapathsoftware.com/downloads/linux-visioninstall-v7-35-0/).
Development happens on [GitLab](https://gitlab.com/l3ntil/visioninstall-linux-modified).

**Keep live DMA disabled on affected VisionRGB-E2S cards.** Capture attempts
have coincided with hard resets. The default mode returns empty buffers
marked `V4L2_BUF_FLAG_ERROR`. For a read-only PCI inventory, run `make snapshot`
on Linux or [e2s_windows.ps1](scripts/e2s_windows.ps1) on Windows.

## Build

Use x86-64 Linux with a non-RT kernel, matching headers and compiler, Git,
make, Python 3.12+, kmod, OpenSSL, libelf development headers, bc and pahole.
Kbuild needs paths without spaces.

```sh
make init
make verify-patch
make doctor
make build
```

Skip `make init` if you already have the patched sources in `driver/`.
It downloads the vendor archive and checks it against [driver.lock.json](driver.lock.json).
Review the vendor licence before using the bundled binaries.

Set `KERNELRELEASE` to build for another kernel. To stage the module without
installing it on the host, use a fresh directory.

```sh
make install INSTALL_MOD_PATH="$PWD/.build/stage"
```

**Do not load a module with objtool warnings.** The precompiled vendor
objects still trigger these warnings. Check `.build/driver/install.log`.
Without `INSTALL_MOD_PATH`, `make install` targets the host and refuses
builds with objtool warnings. An installed module can load at boot.

The separate vendor installer also writes runtime firmware. Keep firmware
and driver versions together. Neither installer flashes the card.

## Update the patch

Edit `driver/`, then run both commands from the project root.
Check the diff for new files before committing.

```sh
make generate-patch
make verify-patch
```

## Cloud builds

`make cloud-build` uploads the patched vendor sources to a **billable Linode VM**.
Check redistribution permissions first. Set `LINODE_TOKEN` locally and keep
the downloaded artifacts private. Protected GitLab builds require `CLOUD_BUILD=1`.

If cleanup fails, retry with `make cloud-destroy STATE=artifacts/cloud/RUN/state.json`.
Schedule a protected hourly pipeline with `CLOUD_SWEEP=1` to remove expired VMs
after runner failures.
