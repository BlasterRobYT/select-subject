#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#    select-subject.py
#
#    GIMP 3 "Select Subject" plug-in.
#    Segments the main subject (BRIA RMBG via rembg) and turns the mask
#    into a GIMP selection -- mirroring Photoshop's "Select Subject".
#
#    Architecture:
#      * This file runs INSIDE GIMP (GIMP's bundled Python, GObject API).
#      * It composites ALL visible layers (duplicate + flatten on a copy),
#        snapshots the result to a temp PNG, and gets a grayscale mask
#        back from the ML stack (white = subject), which it applies as
#        the image selection.
#      * The heavy ML stack (rembg / onnxruntime / numpy / PIL) lives in a
#        separate venv.  A resident daemon (select-subject-daemon.py) in
#        that venv keeps the model in RAM so repeat runs are ~5-10s; the
#        one-shot worker (select-subject-worker.py) is the fallback.
#
#    Requirements:
#      * ML venv with rembg+onnxruntime (default path below; override with
#        the SELECT_SUBJECT_PY / SELECT_SUBJECT_WORKER environment variables).
#        First run downloads the ~1 GB bria-rmbg model to rembg's cache.
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation; either version 3 of the License, or
#    (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU General Public License for more details.
#
#    You should have received a copy of the GNU General Public License
#    along with this program.  If not, see <https://www.gnu.org/licenses/>.

import gi
gi.require_version('Gimp', '3.0')
from gi.repository import Gimp
gi.require_version('Gegl', '0.4')
from gi.repository import Gegl
gi.require_version('Gio', '2.0')
from gi.repository import Gio
from gi.repository import GObject
from gi.repository import GLib

import os
import sys
import time
import json
import socket
import traceback
import tempfile
import subprocess


def N_(message):
    return message


def _(message):
    return GLib.dgettext(None, message)


def log(msg):
    """Write a short trace line to GIMP's stderr (harmless)."""
    try:
        sys.stderr.write("select-subject: %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def dbg(msg):
    log(msg)


# --- Debug: write ground-truth JSON when SELECT_SUBJECT_DEBUG is set --------
_DBG_PATH = os.environ.get("SELECT_SUBJECT_DEBUG", "")


def _dbg_write(status_name, image, error_text, tb):
    if not _DBG_PATH:
        return
    info = {"status": status_name, "error": error_text,
            "traceback": tb, "selection": None}
    try:
        if image is not None:
            res = Gimp.Selection.bounds(image)
            info["selection"] = list(res)
    except Exception:
        info["selection"] = "selection-query-error"
    try:
        with open(_DBG_PATH, "w", encoding="utf-8") as fh:
            json.dump(info, fh, indent=2)
    except Exception:
        pass


# --- ML runtime location (overridable via environment) -----------------------
# GIMP's own Python has no numpy/onnxruntime/rembg, so the model runs in a
# dedicated runtime (a CPython venv).  Cross-platform (Windows + Linux).
# Resolution order:
#   1. SELECT_SUBJECT_PY environment variable (explicit override).
#   2. $SELECT_SUBJECT_HOME/runtime/<venv-python>  (PORTABLE: the launcher
#      exports SELECT_SUBJECT_HOME = the portable root, so a plug-in copied
#      into GIMP's config dir finds the bundled runtime).
#   3. ~/GIMP/select-subject-env/<venv-python>  (STANDARD install location,
#      created by the installer on Windows; mirror it on Linux).
# <venv-python> is Scripts\python.exe on Windows, bin/python3 (or
# bin/python) on Linux.
def _portable_root():
    root = os.environ.get("SELECT_SUBJECT_HOME", "").strip()
    if root and os.path.isdir(root):
        return root
    return ""


def _venv_python_relpaths():
    """OS-appropriate interpreter paths, relative to the venv root.

    Windows: prefer pythonw.exe.  It is a GUI-subsystem binary, so neither
    it nor any child it spawns can ever be allocated a console.  This
    venv's python.exe is a launcher stub that re-execs itself as a child;
    when spawned from GIMP (a console-less GUI process), the re-exec child
    gets a brand-new console allocated -> the blank terminal window that
    used to pop up on every Select Subject run.
    """
    if os.name == "nt":
        return [os.path.join("Scripts", "pythonw.exe"),
                os.path.join("Scripts", "python.exe")]
    return [os.path.join("bin", "python3"),
            os.path.join("bin", "python")]


def _default_venv_python():
    roots = []
    root = _portable_root()
    if root:
        roots.append(os.path.join(root, "runtime"))
    roots.append(os.path.join(os.path.expanduser("~"), "GIMP",
                              "select-subject-env"))
    candidates = [os.path.join(r, p) for r in roots
                  for p in _venv_python_relpaths()]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return candidates[0]


_VENV_PYTHON = os.environ.get("SELECT_SUBJECT_PY",
                              _default_venv_python())
# The worker script ships alongside this plug-in (same folder).
_ML_WORKER = os.environ.get(
    "SELECT_SUBJECT_WORKER",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "select-subject-worker.py"))


def _model_env():
    """Environment for the ML subprocesses.

    PORTABLE: when SELECT_SUBJECT_HOME is set and its "models" folder
    exists, point REMBG_HOME at it so the bundled .onnx is used and nothing
    is downloaded.  STANDARD: leave REMBG_HOME alone so rembg uses its
    default LOCALAPPDATA/rembg cache (populated by the installer, or
    auto-downloaded on first run).  An explicitly-set REMBG_HOME always wins.
    """
    env = dict(os.environ)
    if "REMBG_HOME" not in env:
        root = _portable_root()
        if root:
            bundled = os.path.join(root, "models")
            if os.path.isdir(bundled):
                env["REMBG_HOME"] = bundled
    # Alpha matting (default ON: gives the tightest Photoshop-like edges on
    # clean renders; costs a little CPU).  Override with SELECT_SUBJECT_MATTING=0.
    env.setdefault("SELECT_SUBJECT_MATTING", "1")
    # AMD ROCm user-space overlay (Linux): on systems where the ROCm
    # runtime packages live outside the system loader's search path (a
    # user-space overlay such as ~/GIMP/rocm-libs, as staged by
    # setup-ml-venv.sh --rocm on a partial /opt/rocm), onnxruntime's ROCM
    # provider fails to load libMIOpen / libhipfft (and MIOpen's own
    # libyaml-cpp) and every GPU allocation fails with "Failed to allocate
    # memory ... bfc_arena".  Prepend the overlay's lib dirs so the daemon
    # resolves them at load time.  SELECT_SUBJECT_ROCM_LIBS overrides the
    # location; on Windows (nt) this block is skipped entirely.
    if os.name != "nt":
        root = os.environ.get("SELECT_SUBJECT_ROCM_LIBS", "").strip() or \
            os.path.join(os.path.expanduser("~"), "GIMP", "rocm-libs")
        existing = env.get("LD_LIBRARY_PATH", "").split(os.pathsep)
        for d in (os.path.join(root, "opt", "rocm", "lib"),
                  os.path.join(root, "usr", "lib")):
            if os.path.isdir(d) and d not in existing:
                existing.insert(0, d)
        env["LD_LIBRARY_PATH"] = os.pathsep.join(existing)
    return env


# ---------------------------------------------------------------------------
# Persistent ML daemon
# ---------------------------------------------------------------------------
# Re-launching the ONNX model every click costs ~30 s.  A small daemon
# (select-subject-daemon.py) runs in the SAME venv, keeps the model resident
# in RAM, and answers line-delimited JSON requests over a loopback TCP
# socket.  The plug-in spawns it lazily on first use; the daemon writes a
# state file and exits right after the plug-in sends it a 'shutdown'
# (sent after each successful segment), with 5 min idle / 2 h total as
# backstops -- so the multi-GB model RAM is released as soon as masking
# is done.
#
# Old-daemon policy: if a new run finds a stale daemon (crashed, wedged,
# or dying from the previous run's shutdown), it is killed and replaced --
# a rapid second click never fights over a half-dead daemon.  Only a live,
# responsive leftover (previous segment failed, no shutdown sent) is
# reused, keeping failed-run retries fast.
# ---------------------------------------------------------------------------
DAEMON_STATE = os.path.join(tempfile.gettempdir(),
                            "select_subject_daemon.json")


def _daemon_alive(state):
    """True if the daemon named by the state file answers a TCP ping.

    (NOT os.kill -- on Windows that is GenerateConsoleCtrlEvent and fails
    for detached/no-console processes, so it is useless as a liveness
    probe.  A round-trip ping to the daemon's port is the real question.)
    """
    try:
        port = int(state["port"])
    except Exception:
        return False
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=3)
        s.sendall((json.dumps({"cmd": "ping"}) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            c = s.recv(65536)
            if not c:
                break
            buf += c
        s.close()
        return bool(json.loads(buf.decode("utf-8")).get("ok"))
    except Exception:
        return False


def _read_state():
    """Return the daemon state dict from the state file, or None."""
    try:
        with open(DAEMON_STATE, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st, dict) and st.get("port"):
            return st
    except Exception:
        pass
    return None


def _remove_state():
    try:
        os.remove(DAEMON_STATE)
    except Exception:
        pass


def _ensure_daemon(venv_python):
    """Return True if a daemon is available to serve a segment.

    Daemon policy (per user requirement): an OLD daemon is never fought
    over -- a rapid second run kills the old one and spawns a fresh
    daemon.  The only exception is a live, responsive leftover from a
    run whose segment FAILED (no 'shutdown' was ever sent to it): that
    daemon is healthy with the model already in RAM, so reusing it keeps
    the retry fast (~5-10 s instead of the ~15-25 s model load).
    A leftover that is dying (rapid re-run: it already got 'shutdown'
    and exits on its own in <1 s) never answers a ping -- it processed
    the shutdown first -- so it is treated as unresponsive and retired.
    """
    st = _read_state()
    if st is not None:
        if _daemon_alive(st):
            # It answered.  A daemon that already received 'shutdown'
            # exits within ~1 s, so a second probe after a short pause
            # separates "healthy leftover" (still alive -> reuse) from
            # "dying leftover" (gone -> spawn).
            time.sleep(1.2)
            if _daemon_alive(st):
                log("reusing live daemon pid=%s port=%s"
                    % (st.get("pid"), st.get("port")))
                return True
            log("old daemon finished exiting; spawning fresh one")
        else:
            # Unresponsive: crashed, wedged mid-segment, or mid-exit.
            # Kill the old one, then spawn a fresh daemon.
            _daemon_hardkill(st)
        _remove_state()
    # Otherwise spawn a fresh one.
    daemon_py = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "select-subject-daemon.py")
    if not os.path.exists(daemon_py):
        return False
    log("spawning daemon: %s" % daemon_py)
    # Log the daemon's stderr so a crash during model-load is diagnosable.
    try:
        log_dir = tempfile.gettempdir()
        log_path = os.path.join(log_dir, "select_subject_daemon.log")
        log_fh = open(log_path, "ab", buffering=0)
    except Exception:
        log_fh = subprocess.DEVNULL
    try:
        flags = 0
        if os.name == "nt":
            # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP: fully detached,
            # survives the calling (GIMP batch) session terminating.
            flags = 0x00000008 | 0x00000200
        subprocess.Popen(
            [venv_python, daemon_py],
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
            env=_model_env(),
        )
        try:
            log_fh.close()
        except Exception:
            pass
    except Exception as e:
        dbg("daemon spawn failed: %r" % e)
        return False
    # Wait up to ~75 s for the model to load and the state file to appear.
    deadline = time.time() + 75
    while time.time() < deadline:
        st = _read_state()
        if st is not None and _daemon_alive(st):
            log("daemon ready pid=%s port=%s"
                % (st.get("pid"), st.get("port")))
            return True
        time.sleep(0.5)
    return False


def _daemon_segment(in_png, out_png, timeout_s=300):
    """Send a segment request to the daemon; return (ok, error)."""
    st = _read_state()
    if st is None:
        return False, "no daemon state file"
    try:
        port = int(st["port"])
    except Exception as e:
        return False, "bad daemon state: %r" % e
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
    except Exception as e:
        return False, "cannot reach daemon port %s: %r" % (port, e)
    s.settimeout(timeout_s)
    try:
        s.sendall((json.dumps({"cmd": "segment",
                               "in": in_png, "out": out_png}) + "\n")
                  .encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        resp = json.loads(buf.decode("utf-8"))
        if resp.get("ok"):
            log("daemon segment ok in %.1fs" % resp.get("seconds", -1))
            return True, None
        return False, resp.get("error", "unknown")
    except Exception as e:
        return False, "daemon error: %r" % e
    finally:
        try:
            s.close()
        except Exception:
            pass


def _daemon_shutdown(state):
    """Ask a specific daemon (per its state dict) to exit (best effort).

    The daemon holds the segmentation model in RAM (onnxruntime keeps a
    multi-GB memory arena alive until process exit).  Per user
    requirement the daemon must NOT linger after masking is done, so we
    tell it to exit right away; the next Select Subject run spawns a
    fresh daemon (the ~15-20 s model load is the price).  The daemon's
    own 5-minute idle timeout is the backstop if this request never gets
    through.
    """
    try:
        port = int(state["port"])
    except Exception:
        return
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=10)
        try:
            s.sendall((json.dumps({"cmd": "shutdown"}) + "\n")
                      .encode("utf-8"))
            s.settimeout(15)
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            log("daemon shutdown sent")
        finally:
            s.close()
    except Exception as e:
        dbg("daemon shutdown not sent (%r); idle timeout backstops" % e)


def _daemon_hardkill(state):
    """Force-kill the daemon named by the state file (best effort).

    Used when a daemon is unresponsive -- wedged mid-segment, crashed,
    or stuck mid-exit.  Per user requirement a rapid second Select
    Subject run kills the old daemon and spawns a fresh one.
    taskkill /F /T on Windows (kills the daemon and any child, no
    parent relationship required); SIGKILL on POSIX.
    """
    try:
        pid = int(state.get("pid", -1))
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
        else:
            os.kill(pid, 9)
        log("daemon %d hard-killed" % pid)
        return True
    except Exception as e:
        dbg("daemon hard-kill of pid %s failed: %r" % (pid, e))
        return False


def _queue_display_canvas_draws():
    """Queue a redraw of every GIMP display canvas widget.

    Gimp.displays_flush() does NOT repaint the selection.  It walks the
    images (displays_flush_invoker, app/pdb/display-cmds.c); each
    image's "flush" signal only repaints accumulated *pixel* update
    regions (gimpdisplay.c: gimp_display_flush ->
    gimp_display_flush_update_region) plus titles / layer boundaries /
    UI managers (gimpdisplayshell.c: gimp_display_shell_flush).  A
    selection change creates no pixel update region, so the canvas is
    never redrawn and the marching ants stay invisible until some
    unrelated event (mouse move, pan, zoom) happens to trigger a canvas
    draw.

    The canvas draw handler (gimp_display_shell_canvas_draw_image,
    gimpdisplayshell-callbacks.c) redraws the selection unconditionally
    at the end of every canvas draw, and GIMP itself repaints canvases
    with gtk_widget_queue_draw() (gimpcanvas.c).  So we walk the GTK
    widget tree of every application window and queue a draw on each
    GimpCanvas ourselves.  Returns the number of canvases redrawn.
    """
    try:
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk
    except Exception:
        return 0
    count = 0

    def _walk(widget):
        nonlocal count
        try:
            if widget.get_type().name() == "GimpCanvas":
                widget.queue_draw()
                count += 1
        except Exception:
            pass
        child = None
        try:
            child = widget.get_first_child()
        except Exception:
            child = None
        while child is not None:
            _walk(child)
            try:
                child = widget.get_next_child(child)
            except Exception:
                break

    app = None
    try:
        app = Gtk.Application.get_default()
    except Exception:
        pass
    if app is not None:
        for window in list(app.windows()):
            _walk(window)
    return count


def _flush_selection_display():
    """Repaint the selection AFTER this PDB call has fully returned.

    GIMP does not repaint a display when only the selection changes
    (see _queue_display_canvas_draws), so schedule one-shot GLib
    timeouts that fire on the main loop after the operation has
    returned, then queue a real canvas redraw in every display.  The
    second timeout is insurance against a frame that gets skipped
    (e.g. the shell is still centering the image when the first fires).
    """
    def _do_flush():
        try:
            Gimp.displays_flush()
        except Exception:
            pass
        try:
            _queue_display_canvas_draws()
        except Exception:
            pass
        try:
            disp = Gimp.default_display()
            if disp is not None:
                disp.present()
        except Exception:
            pass
        return False
    try:
        GLib.timeout_add(200, _do_flush)
        GLib.timeout_add(1200, _do_flush)
    except Exception:
        pass


class SelectSubject(Gimp.PlugIn):
    """GIMP 3 plug-in: ML "Select Subject" for the active layer."""

    ## GimpPlugIn virtual methods ##

    def do_query_procedures(self):
        return ['select-subject']

    def do_create_procedure(self, name):
        Gegl.init(None)

        procedure = Gimp.ImageProcedure.new(self, name,
                                            Gimp.PDBProcType.PLUGIN,
                                            self.run, None)

        procedure.set_image_types("RGB*, GRAY*")
        procedure.set_sensitivity_mask(
            Gimp.ProcedureSensitivityMask.DRAWABLE)

        procedure.set_documentation(
            _("Select the main subject using an ML segmentation model."),
            _("Runs a U-2-Net subject segmentation on the active layer and "
              "replaces the current selection with the detected subject."),
            name)
        procedure.set_menu_label(_("_Select Subject..."))
        procedure.set_attribution("BlasterRob", "blasterrob@users.noreply.github.com", "2026")
        # GIMP 3 menu paths: <Prefix>/<label>/<label>...  The <Prefix>
        # selects the menu manager (one of <Image>, <Layers>, <Channels>,
        # <Paths>, <Colormap>, <Brushes>, <Dynamics>, <MyPaintBrushes>,
        # <Gradients>, <Palettes>, <Patterns>, <ToolPresets>, <Fonts>,
        # <Buffers>).  Path elements after the prefix are matched by
        # SUBMENU LABEL (mnemonic stripped), walking the menu tree from that
        # manager's root (see bundled foggify: "<Image>/Filters/Decor").
        # "<Image>/Select" targets the top-level "Select" menu of the image
        # menubar (image-menu.ui), so the item lands inside Select ->
        # "Select Subject...".  This proc acts on the active layer.
        procedure.add_menu_path("<Image>/Select")

        return procedure

    # ------------------------------------------------------------------ run
    def run(self, procedure, run_mode, image, drawables, config, data):
        if len(drawables) != 1:
            return procedure.new_return_values(
                Gimp.PDBStatusType.CALLING_ERROR,
                GLib.Error.new_literal(Gimp.PlugIn.error_quark(),
                                       _("Select Subject needs one active "
                                         "drawable."), 0))

        drawable = drawables[0]

        # -- Photoshop parity: segment the COMPOSITE of all visible layers,
        #    not just the active one.  duplicate() + flatten() do this on a
        #    throwaway copy; the original image is never touched.  Falls back
        #    to the active drawable if compositing fails for any reason.
        work = None
        mask_img = None
        try:
            work = image.duplicate()
            composite = work.flatten()
            if composite is not None:
                drawable = composite
                log("composited visible layers -> %s %dx%d"
                    % (composite.__class__.__name__,
                       composite.get_width(), composite.get_height()))
        except Exception as e:
            dbg("duplicate/flatten failed (%r); using active drawable" % e)
            work = None

        # -- sanity: ML venv present? --------------------------------------
        if not os.path.isfile(_VENV_PYTHON) or not os.path.isfile(_ML_WORKER):
            _dbg_write("CALLING_ERROR:venv-missing", image,
                       "venv/worker not found", None)
            return procedure.new_return_values(
                Gimp.PDBStatusType.CALLING_ERROR,
                GLib.Error.new_literal(
                    Gimp.PlugIn.error_quark(),
                    _("Could not find the ML environment:\n%s\n%s\n\n"
                      "Set the SELECT_SUBJECT_PY and SELECT_SUBJECT_WORKER "
                      "environment variables to fix this.")
                    % (_VENV_PYTHON, _ML_WORKER), 0))

        # -- temp files -----------------------------------------------------
        stamp = time.strftime('%Y%m%d%H%M%S')
        base = "select_subject_%s_%d" % (stamp, os.getpid())
        temp_in = os.path.join(tempfile.gettempdir(), base + "_in.png")
        temp_out = os.path.join(tempfile.gettempdir(), base + "_out.png")

        try:
            # -- geometry ---------------------------------------------------
            layer_w = drawable.get_width()
            layer_h = drawable.get_height()
            off_ok, off_x, off_y = drawable.get_offsets()
            if not off_ok:
                off_x = off_y = 0
            image_w = image.get_width()
            image_h = image.get_height()

            # -- 1. snapshot the active layer to a real PNG -----------------
            # NOTE: Gegl.Buffer.save(path, roi) does NOT write a PNG — it
            # serializes the buffer in GIMP's internal GEGL cache format
            # (file starts with the 'GEGL' magic), which PIL cannot read.
            # The validated export path (see rt_probe.py) is: copy the
            # drawable's pixels into a temp single-layer image, then use
            # Gimp.file_save(), which dispatches to GIMP's real PNG exporter.
            layer_buf = drawable.get_buffer()
            layer_buf.flush()
            snap = Gimp.Image.new(layer_w, layer_h,
                                  Gimp.ImageType.RGBA_IMAGE)
            snap_layer = Gimp.Layer.new(snap, "select-subject-snap",
                                        layer_w, layer_h,
                                        Gimp.ImageType.RGBA_IMAGE,
                                        100.0, Gimp.LayerMode.NORMAL)
            snap.insert_layer(snap_layer, None, 0)
            src_roi = Gegl.Rectangle.new(0, 0, layer_w, layer_h)
            # NOTE: Gegl.Buffer.copy() -- self is the SOURCE.  Copy the
            # composite's pixels INTO the empty snapshot layer, then
            # file_save() exports the snapshot below.
            layer_buf.copy(src_roi, Gegl.AbyssPolicy.NONE,
                           snap_layer.get_buffer(), src_roi)
            snap_ok = Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, snap,
                                     Gio.File.new_for_path(temp_in), None)
            if not snap_ok or not os.path.isfile(temp_in):
                raise RuntimeError("Gimp.file_save could not write "
                                   "the layer snapshot to %s" % temp_in)

            # Diagnostic: what did save() actually write?
            in_size = os.path.getsize(temp_in) if os.path.isfile(temp_in) else -1
            in_magic = b""
            if in_size > 0:
                with open(temp_in, "rb") as fh:
                    in_magic = fh.read(16)

            # -- 2. run the model.  PREFER the resident daemon (model already
            #    in RAM, ~5-10s); if no daemon is available, fall back to the
            #    one-shot worker (reloads the model, ~30s). -----------------
            # GIMP progress bar: feedback for the long segment phase
            # (no console window is spawned anywhere in this flow).
            try:
                Gimp.progress_init("Running Select Subject…")
                Gimp.progress_set_text("Segmenting subject…")
                Gimp.progress_update(0.05)
            except Exception:
                pass
            used_daemon = False
            if _ensure_daemon(_VENV_PYTHON):
                d_ok, d_err = _daemon_segment(temp_in, temp_out)
                used_daemon = d_ok
                if not d_ok:
                    dbg("daemon segment failed (%r); trying one-shot" % d_err)
                else:
                    # Release the multi-GB model RAM now instead of letting
                    # the daemon idle for minutes; the next run spawns a
                    # fresh daemon (or kills a stale one).  Best effort --
                    # the daemon's own idle timeout is the backstop.
                    st = _read_state()
                    if st is not None:
                        _daemon_shutdown(st)

            if not used_daemon:
                cmd = [_VENV_PYTHON, _ML_WORKER, temp_in, temp_out]
                # No console flash on the one-shot fallback either.
                if os.name == "nt":
                    _kw = {"creationflags": 0x00000008}  # CREATE_NO_WINDOW
                else:
                    _kw = {}
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      env=_model_env(), **_kw)
                if proc.returncode != 0 or not os.path.isfile(temp_out):
                    detail = (proc.stderr or proc.stdout or "").strip()
                    if len(detail) > 500:
                        detail = detail[-500:]
                    _dbg_write(
                        "WORKER_ERROR:in_size=%d:in_magic=%r" % (in_size, in_magic),
                        image, detail, None)
                    return procedure.new_return_values(
                        Gimp.PDBStatusType.EXECUTION_ERROR,
                        GLib.Error.new_literal(
                            Gimp.PlugIn.error_quark(),
                            _("Subject segmentation failed (exit %d).\n%s")
                            % (proc.returncode, detail), 0))

            try:
                Gimp.progress_set_text("Applying selection…")
                Gimp.progress_update(0.9)
            except Exception:
                pass

            # -- 3. load the mask (grayscale: white = subject) --------------
            # Use Gimp.file_load (validated in rt_probe.py) rather than
            # Gegl.Buffer.load, then copy the mask's pixels into the channel.
            log("step3: file_load mask")
            mask_img = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE,
                                      Gio.File.new_for_path(temp_out))
            mask_layers = mask_img.get_layers()
            if isinstance(mask_layers, tuple):
                mask_layers = mask_layers[0]
            mask_layer = mask_layers[0]
            mask_buf = mask_layer.get_buffer()
            mask_buf.flush()

            # -- 4. build a full-image-sized channel and copy the mask into
            #        it at the layer's offset -------------------------------
            channel = Gimp.Channel.new(image, "Select Subject mask",
                                       image_w, image_h,
                                       100.0, Gegl.Color.new("white"))
            # position is a REQUIRED arg in GIMP 3 (no default).
            ins = image.insert_channel(channel, None, 0)
            log("step4: channel created + inserted (insert_channel -> %r)" % (ins,))

            ch_buf = channel.get_buffer()
            src_rect = Gegl.Rectangle.new(0, 0, layer_w, layer_h)
            dst_rect = Gegl.Rectangle.new(off_x, off_y, layer_w, layer_h)
            # copy() auto-converts between pixel formats (gray -> gray).
            mask_buf.copy(src_rect, Gegl.AbyssPolicy.NONE, ch_buf, dst_rect)
            ch_buf.flush()
            log("step5: mask copied into channel buffer; channel.update next")
            channel.update(0, 0, image_w, image_h)
            log("step5: channel.update ok")

            # -- 5. apply the channel as the selection (white = selected) ---
            Gimp.context_push()
            image.undo_group_start()
            log("step6: select_item next")
            image.select_item(Gimp.ChannelOps.REPLACE, channel)
            image.undo_group_end()
            Gimp.context_pop()
            log("step6: selection applied")

            # -- 6. tidy up: drop the helper channel + temp files -----------
            image.remove_channel(channel)
            Gimp.displays_flush()

            _dbg_write("SUCCESS", image, None, None)
            # The selection IS on the image (it survives save/reload), but
            # the display shell deferred its repaint while the PDB op was
            # running, so the ants above may never have been painted.
            # Force one more flush on the main loop AFTER this call has
            # returned and the progress bar is gone.
            _flush_selection_display()
            return procedure.new_return_values(
                Gimp.PDBStatusType.SUCCESS, GLib.Error())

        except Exception as e:  # noqa: BLE001 - report any failure to GIMP
            _dbg_write("EXECUTION_ERROR", image, str(e), traceback.format_exc())
            return procedure.new_return_values(
                Gimp.PDBStatusType.EXECUTION_ERROR,
                GLib.Error.new_literal(Gimp.PlugIn.error_quark(),
                                       _("Select Subject error: %s") % e, 0))
        finally:
            try:
                Gimp.progress_end()
            except Exception:
                pass
            # Drop the throwaway images (composite + loaded mask).
            for tmp_img in (work, mask_img):
                if tmp_img is not None:
                    try:
                        tmp_img.delete()
                    except Exception:
                        pass
            for p in (temp_in, temp_out):
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    pass


Gimp.main(SelectSubject.__gtype__, sys.argv)
