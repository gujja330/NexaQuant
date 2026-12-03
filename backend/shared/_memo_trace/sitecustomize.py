"""Step recorder for backend.shared.step_memo (loaded only when the
AEGIS_MEMO_TRACE environment variable is set).

Python's audit hook reports every file open, folder listing, rename, delete,
network connect and subprocess launch. This records, for paths inside the run
folder: each file READ (with a hash of its bytes at the moment it was first
read), each file WRITTEN, renamed or deleted, and each folder listed. Anything
that makes a replay unsafe sets a flag. The trace is written at exit.
"""
import os
import sys

_TRACE = os.environ.get("AEGIS_MEMO_TRACE")
if _TRACE:
    import atexit
    import hashlib
    import json
    import tempfile
    import threading

    _ROOT = os.path.normcase(os.path.abspath(os.environ.get("AEGIS_MEMO_ROOT", ".")))
    _TMP = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    _reads, _writes, _deleted, _dirs, _flags = {}, set(), set(), {}, set()
    _guard = threading.local()
    _WFLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def _abs(p):
        try:
            return os.path.normcase(os.path.abspath(os.fsdecode(p)))
        except Exception:
            return None

    def _rel(a):
        if a and a.startswith(_ROOT + os.sep):
            return a[len(_ROOT) + 1:].replace(os.sep, "/")
        return None

    def _sha(a):
        try:
            h = hashlib.sha256()
            with open(a, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            return h.hexdigest()
        except FileNotFoundError:
            return None
        except Exception:
            _flags.add("unreadable_input")
            return "?"

    def _listing(a):
        try:
            return hashlib.sha256("\n".join(sorted(os.listdir(a))).encode()).hexdigest()
        except FileNotFoundError:
            return None
        except Exception:
            return "?"

    def _hook(event, args):
        if getattr(_guard, "on", False):
            return
        _guard.on = True
        try:
            if event == "open":
                path, mode, flags = (list(args) + [None, None, None])[:3]
                if isinstance(path, int):
                    return
                a = _abs(path)
                rel = _rel(a)
                writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or \
                          (isinstance(flags, int) and flags & _WFLAGS)
                if rel is None:
                    if writing and a and not a.startswith(_TMP + os.sep):
                        _flags.add("writes_outside_run")
                    return
                if writing:
                    _writes.add(rel)
                    _deleted.discard(rel)
                elif rel not in _writes and rel not in _reads:
                    _reads[rel] = _sha(a)
            elif event in ("os.listdir", "os.scandir"):
                a = _abs(args[0] if args and args[0] is not None else ".")
                rel = _rel(a) if a != _ROOT else ""
                if rel is not None and rel not in _dirs:
                    _dirs[rel] = _listing(a)
            elif event == "os.rename":
                src, dst = _rel(_abs(args[0])), _rel(_abs(args[1]))
                if src:
                    _writes.discard(src)
                    _deleted.add(src)
                if dst:
                    _writes.add(dst)
                    _deleted.discard(dst)
                elif args[1] is not None:
                    _flags.add("writes_outside_run")
            elif event == "os.remove":
                rel = _rel(_abs(args[0]))
                if rel:
                    _writes.discard(rel)
                    _deleted.add(rel)
            elif event == "shutil.rmtree":
                _flags.add("removes_folders")
            elif event == "socket.connect":
                _flags.add("network")
            elif event == "subprocess.Popen":
                exe = os.path.basename(os.fsdecode(args[0] or "")).lower() if args else ""
                argv = args[1] if len(args) > 1 else None
                first = os.path.basename(os.fsdecode(argv[0])).lower() if argv else ""
                if "python" not in exe and "python" not in first:
                    _flags.add("runs_non_python_program")
        except Exception:
            _flags.add("recorder_error")
        finally:
            _guard.on = False

    def _dump():
        _guard.on = True                   # writing the trace is not the step's work
        mods = sys.modules
        if any(m in mods for m in ("curl_cffi", "yfinance", "pycurl")):
            _flags.add("network")          # C-level HTTP clients bypass socket audit
        try:
            os.makedirs(_TRACE, exist_ok=True)
            out = os.path.join(_TRACE, f"trace_{os.getpid()}.json")
            with open(out + ".tmp", "w", encoding="utf-8") as fh:
                json.dump({"reads": _reads, "writes": sorted(_writes), "deleted": sorted(_deleted),
                           "dirs": _dirs, "flags": sorted(_flags)}, fh)
            os.replace(out + ".tmp", out)
        except Exception:
            pass

    sys.addaudithook(_hook)
    atexit.register(_dump)
