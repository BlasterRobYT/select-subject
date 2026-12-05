# Changelog

All notable changes to **Select Subject** are documented here.
Format loosely follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.3.2] - 2026-12-04

### Fixed

- **The marching ants now appear immediately after a selection — no
  manual redraw needed.** `Gimp.displays_flush()` (which the plug-in
  already called) does **not** redraw the display canvas: it only
  repaints changed *pixel* regions and updates window titles / UI
  state, and a selection-only change produces no pixel region — so
  the ants stayed invisible until some unrelated event (mouse move,
  pan, zoom) happened to trigger a canvas draw. The plug-in now
  walks the GTK widget tree of every GIMP window and queues a real
  canvas redraw (`queue_draw`) on each display canvas — the same
  mechanism GIMP itself uses — at +200 ms and again at +1200 ms
  after the PDB call has fully returned. Verified against the
  GIMP 3.2.8 source (`app/pdb/display-cmds.c`, `app/core/gimpimage.c`,
  `app/display/gimpdisplay.c`, `gimpdisplayshell.c`,
  `gimpdisplayshell-callbacks.c`, `gimpcanvas.c`).

## [1.3.1] - 2026-12-04

### Fixed

- **The AMD Linux GPU path is no longer recommended, and the broken
  ROCm provider is never used.** Verified 2026-12-04 (RX 7900 XTX,
  ROCm 10.2, onnxruntime-rocm 1.22.2.post3, CPython 3.14):
  `ROCMExecutionProvider` engages the GPU but produces **wrong**
  RMBG-2.0 masks — on three test images it selected salient
  non-subjects (e.g. title text instead of the character; IoU
  0.06–0.17 vs CPU) and one image came back essentially empty, while
  CPU and Windows' DirectML selected the correct subject. The 1.3.0
  recommendation was based on GPU engagement and fast inference; the
  mask *content* was never verified.
- `select-subject-daemon.py` / `select-subject-worker.py`:
  `_pick_providers()` no longer offers `ROCMExecutionProvider` and
  never returns `None` — it always passes an explicit provider list to
  rembg, because rembg's own auto-detect *does* pick the ROCm provider
  whenever a ROCm build of onnxruntime is installed. Priority is now
  MIGraphX → DirectML (Windows) → CUDA → explicit CPU.
- `onnxruntime-migraphx` (MIGraphX) is **correct** (masks
  pixel-identical to CPU) but runs at CPU speed with 0–4% GPU
  utilization on this stack, so it brings no speed benefit yet. It
  remains first in the priority chain in case a future
  onnxruntime/ROCm release fixes GPU inference.

### Changed

- `setup-ml-venv.sh --rocm` prints a warning that the ROCm
  ExecutionProvider produces wrong masks and that the plug-in will run
  CPU inference anyway; the CPU install is now the documented default
  for AMD Linux.
- README: the AMD-Linux GPU section rewritten with the verified status
  of each onnxruntime build; `requirements.txt` comments updated.

**If you installed 1.3.0 with `--rocm`:** no action is strictly
required — the plug-in now uses the CPU provider and gives correct
results — but re-running `./setup-ml-venv.sh` (CPU) gives a clean
setup.

## [1.3.0] - 2026-10-28

### Changed

- **The AMD GPU path on Linux is now `onnxruntime-rocm`
  (ROCm ExecutionProvider)**, replacing the discontinued
  `onnxruntime-migraphx` recommendation. Verified working combination:
  RX 7900 XTX + ROCm 7.2 + CPython 3.14, onnxruntime 1.22.2.post3,
  providers active `ROCMExecutionProvider, CPUExecutionProvider`.
- `setup-ml-venv.sh --rocm` now picks CPython 3.14 → 3.11 (the wheel
  series of onnxruntime-rocm 1.22.x), swaps the CPU `onnxruntime` for
  the ROCm build, and bakes `LD_LIBRARY_PATH` (to `/opt/rocm/lib`,
  plus `migraphx`/`hip` sub-dirs when present) and
  `HSA_OVERRIDE_GFX_VERSION=11.0.0` into the venv's `python`/`python3`
  launchers — so the daemon spawned by GIMP finds the GPU stack with no
  extra shell setup.
- README: the AMD Linux GPU section now documents the system-ROCm
  install (including the Arch package list), matching the path that
  actually works today.

### Notes

- Daemon/worker Python needed no changes — both already auto-detect
  `ROCMExecutionProvider` (checked after DirectML, before CUDA).

## [1.2.0] - 2026-10-26

### Added
- **AMD Radeon GPU acceleration on Windows** (DirectML):
  - `setup-ml-venv.bat --amd` (alias `--dml`) — removes the CPU
    `onnxruntime` and installs `onnxruntime-directml` (1.24.4), then
    verifies `DmlExecutionProvider` is available before finishing.
  - `install.ps1 -Amd` — one-click install with the DirectML build
    (same steps as the CPU install, plus the provider check before
    GIMP registration).
  - Daemon and worker now auto-detect `DmlExecutionProvider`
    (priority: MIGraphX → DirectML → ROCm → CUDA, CPU fallback always),
    so a DirectML build is actually used instead of silently falling
    back to CPU (rembg's own provider detection does not look for DML
    providers).
  - README: new "GPU inference on AMD (Windows — DirectML)" section;
    speed/install/files/notes updated for the `-Amd` / `--amd` paths.

### Changed
- `requirements.txt` — documents the onnxruntime build swaps (DirectML
  for AMD/Windows, MIGraphX for AMD/Linux, NVIDIA) with the pinned
  DirectML version.

## [1.1.0] - 2026-10-15

### Added
- **Short-lived daemon with explicit lifecycle:** the daemon now exits
  immediately after each selection (the plug-in sends `shutdown` after a
  successful segment), releasing the model's RAM (~1.2 GB steady state,
  ~6.2 GB peak during the forward pass) back to the OS. Orphaned daemons
  backstop-exit after 5 min idle or 2 h total.
- **Rapid re-run policy:** a second "Select Subject" run probes the
  previous daemon — if it is alive and responsive (e.g. the previous
  segment failed), it is reused with no model reload. Otherwise: graceful
  shutdown → hard-kill (`taskkill /F /T /PID` on Windows, `SIGKILL` on
  POSIX) → stale state file removed → fresh daemon spawned. Rapid re-runs
  no longer fight a dying daemon or fall back silently to the slow
  one-shot worker.
- State file handling is now read-then-close-then-unlink (Windows cannot
  delete a file with an open handle), with a pid-match check so a
  replacement daemon's state file is never deleted.
- **Linux support (Windows + Linux):** the plug-in now documents and supports
  a standard Linux install (venv at `~/GIMP/select-subject-env`, plug-in
  files in `~/.config/GIMP/<ver>/plug-ins/select-subject/`). The daemon and
  process-spawn code paths were already portable (`os.name`-guarded
  `creationflags`); this closes the last Windows-only assumption.
- **`setup-ml-venv.sh` / `setup-ml-venv.bat`:** venv setup scripts for both
  platforms. The Linux script takes a **`--rocm` flag** that installs
  `onnxruntime-migraphx` (AMD's GPU build, from PyPI) instead of the CPU
  build; it requires CPython 3.11–3.13 (AMD wheel constraint) and refuses
  to fall back silently.
- **AMD GPU inference (ROCm / MIGraphX):** the daemon and worker now detect
  `MIGraphXExecutionProvider` explicitly (rembg's built-in auto-detect only
  looks for `ROCMExecutionProvider` and would silently fall back to CPU on
  AMD's current wheels), request it with a CPU fallback, and log
  `active providers: ...` at startup so you can verify GPU use. NVIDIA
  (`CUDAExecutionProvider`) is picked up by the same logic.
- **Model auto-detection:** the daemon/worker check rembg's cache
  (`BriaRmBgSession.resolve_existing`) before touching the network and log
  `model already downloaded: ... (skipping download)` vs
  `downloading bria-rmbg.onnx (one-time, ~1 GB)` — the ~1 GB fetch happens
  exactly once per machine, no manual skip flag needed.
- **GIMP 3 progress bar:** `Gimp.progress_init/set_text/update/end` drives
  a real progress bar in GIMP while the selection runs (no terminal output
  to watch).

### Changed
- **Model RAM is released between runs** (in 1.0.0 the daemon stayed
  alive with the model loaded, so follow-up runs were fast but ~6 GB of
  RAM stayed in use). Every run now pays ~15–25 s of model load; a warm
  load is faster than a cold start after a reboot.
- The daemon disables the ORT CPU memory arena
  (`enable_cpu_mem_arena=False` + `enable_mem_pattern=True`) so arena
  memory is actually returned to the OS on process exit. Note: in
  onnxruntime 1.31 the attribute is `enable_cpu_mem_arena` (the old
  `enable_mem_arena` raises `AttributeError`).
- **ML venv discovery is cross-platform:** `Scripts\python.exe` on Windows,
  `bin/python3` (falling back to `bin/python`) on Linux. Removed the
  hardcoded developer-only Windows path; the `~/GIMP/select-subject-env`
  standard location is now used identically on both platforms.
- The worker now builds its rembg session explicitly (same provider logic
  as the daemon) instead of letting `remove()` create one inline, so GPU
  provider selection is identical on both code paths.

### Fixed
- **Marching ants after the selection:** the selection was produced while
  the progress bar was still open, so GIMP suppressed the redraw; the
  plug-in now schedules `Gimp.displays_flush()` +
  `Gimp.default_display().present()` via `GLib.timeout_add(200, ...)`
  just before the PDB call returns.
- A wedged (crashed) daemon left a stale state file that could block or
  confuse the next run; such daemons are now detected (ping timeout) and
  hard-killed before a fresh daemon is spawned.
- **Crash on the mask-compositing step:** a reversed `Gegl.Buffer.copy`
  wrote tiles into the wrong drawable (removed temp layer), tripping
  `gimp_plug_in_handle_tile_put` and making GIMP kill the plug-in's child
  process. Source/destination are now in the correct order; verified with a
  full headless GIMP 3.2 repro on a 1080p image.

## [1.0.0] - 2026-10-14

### Added
- **GIMP 3 "Select Subject" plug-in** — AI subject selection in the spirit of
  Adobe Photoshop's *Select Subject*.
  - Composites the full visible layer stack (blended, like Photoshop) before
    segmenting — layers, opacity, and masks all respected.
  - Uses **BRIA RMBG-2.0** segmentation via a persistent local daemon, so the
    ~1 GB model is loaded once and reused for fast follow-up selections.
  - Non-destructive: result is a normal GIMP selection; original image
    untouched.
  - Menu: **Select → Select Subject** (top-level *Select* menu; registered
    with GIMP 3's `add_menu_path("<Image>/Select")` menu path).
- **Standalone installer** (`install.bat` → `install.ps1`):
  - Detects GIMP 3.x (registry + PATH), rejects GIMP 2.x.
  - Creates the ML venv with GIMP's bundled Python, installs pinned
    requirements, downloads the BRIA model, copies the plug-in into every
    GIMP 3.x config version dir, verifies the ML stack.
- **Portable build** (`portable.ps1`):
  - Self-contained bundle (`runtime/` venv + `models/` + launcher `.bat`)
    that runs with no system install — USB-drive friendly.
  - Verifies with a real 256×256 inference test.
- **One-click uninstaller** (`uninstall.bat` → `uninstall.ps1`):
  - Shows exactly what it will remove, asks for confirmation, then removes
    the plug-in folder, the ML venv, the model, and log/state files.
  - Safe: touches nothing else (no registry, no GIMP, no images);
    `-Force` skips the prompt.
- **Security notes** in the README: VirusTotal scanning link and guidance
  for verifying downloads before running anything.
- **Alpha matting** (on by default) — refines the raw mask into tighter,
  cleaner edges (measured: 0.47% → 0.34% soft-edge pixels on a 1080p test
  image, identical coverage). Disable with `SELECT_SUBJECT_MATTING=0`.
- `requirements.txt` with exact pins (rembg 2.0.85, onnxruntime 1.31.0
  CPU, numpy 2.5.4, pillow 12.3.0, scipy 1.18.1, scikit-image 0.26.0,
  pymatting 1.1.16, pooch 1.9.0).
- `README.md` with install/portable/PhotoGIMP/speed documentation.
- MIT `LICENSE`.

### Notes
- Works identically with **vanilla GIMP** and **PhotoGIMP** (both are GIMP
  3.0+; PhotoGIMP is a config-only patch — the installer handles its versioned
  config directory automatically).
- No visible console windows during operation (daemon/worker launched hidden).
- onnxruntime is CPU-only: expect ~25 s cold start (model load) and ~12 s per
  1080p image afterwards; matting adds negligible time on clean renders.

[1.1.0]: https://github.com/BlasterRobYT/select-subject/releases/tag/1.1.0
[1.0.0]: https://github.com/BlasterRobYT/select-subject/releases/tag/1.0.0
