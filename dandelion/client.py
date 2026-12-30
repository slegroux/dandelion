"""Thin wrapper over solveit_client with a mock fallback.

Why a wrapper:
  - One object that knows its Target, so the UI can show which box it's on.
  - Graceful degradation: if solveit_client isn't installed or no server is
    reachable, we fall back to an in-memory MockBackend so the interface is
    still demoable (and so the UI can be developed without a live H100).
"""
from __future__ import annotations

import contextlib
import copy
import glob
import hashlib
import itertools
import json
import os
import re
import sys
import threading
import time
import urllib.error
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from . import datadir as _datadir
from .targets import Target, effective_default_model


def _dbg(msg):
    """Log to stderr only when DANDELION_DEBUG is set, so the graceful-degradation
    paths (mock fallback on connect) become diagnosable without changing default
    behavior. Mirrors app._dbg."""
    if os.environ.get("DANDELION_DEBUG"):
        import sys
        print(f"[dandelion] {msg}", file=sys.stderr)


def _fallback_model() -> str:
    """The model to assume for a prompt cell that has none recorded. Follows the
    user's configured default (Codex CLI, out of the box) so a model-less cell
    never silently routes to a paid provider API key — but resolves through
    effective_default_model, so a machine without the codex binary falls back to
    Claude Opus high instead of erroring."""
    try:
        return effective_default_model()
    except Exception:  # noqa: BLE001 — no/unreadable config: keep the CLI default
        return "codex-default-high"


@dataclass
class Msg:
    id: str
    msg_type: str          # 'code' | 'prompt' | 'note'
    content: str
    output: str = ""
    model: str | None = None   # which AI model a prompt was routed to
    ai_mode: str | None = None # persona for a prompt: learning/concise/standard
    muted: bool = False        # if True, excluded from the AI's notebook context
    pinned: bool = False       # if True, always kept in context (survives budget trimming)
    rich: list = field(default_factory=list)   # rich outputs: [{"type": mime, "data": ...}]


# ---- on-disk persistence for the in-memory backends -------------------------
def _data_dir() -> Path:
    return _datadir.data_root()


# Dialogs are saved per store key (the target name), one JSON file each (see
# "one file per dialog" below), so your notebook survives a restart — and survives the backend being rebuilt when you
# save Settings or switch targets. Override the directory with DANDELION_DATA.
#
# Private dialogs can be kept out of the main store by listing their dialog names
# in dialogs-<key>.private. Those dialogs are saved in dialogs-<key>.local.d. Both
# live in datadir.private_root(), which is never inside a folder that may sync.
def _store_path(key: str) -> Path:
    return _data_dir() / f"dialogs-{key.replace('/', '_')}.json"


def _local_store_path(key: str) -> Path:
    p = _datadir.private_root() / _store_path(key).name
    return p.with_name(f"{p.stem}.local.json")


def _private_dialogs_path(key: str) -> Path:
    p = _datadir.private_root() / _store_path(key).name
    return p.with_name(f"{p.stem}.private")


# ---- store safety -------------------------------------------------------------
# One lock for every write to the dialog store: the UI's request threads, the
# streaming worker and the MCP cell-edit route can all save at once.
_SAVE_LOCK = threading.RLock()

# Timestamped copies of the store in <data root>/backups/, taken at most every
# SNAPSHOT_MINUTES while you work, newest SNAPSHOT_KEEP kept. The rolling .bak
# (previous save) alone can't help once a bad file has been saved over it.
SNAPSHOT_MINUTES = float(os.environ.get("DANDELION_SNAPSHOT_MINUTES", "15"))
SNAPSHOT_KEEP = int(os.environ.get("DANDELION_SNAPSHOT_KEEP", "20"))

# Human-readable notes about recoveries, shown as a banner by the app.
STORE_NOTICES: list[str] = []


class StoreUnreadable(RuntimeError):
    """The store exists but can't be read or set aside, so saving would destroy it."""


def _in_dialog_dir(p: Path) -> bool:
    return p.parent.name.startswith("dialogs-") and p.parent.name.endswith(".d")


def _snapshot_dir(p: Path) -> Path:
    if _in_dialog_dir(p):
        if p.parent.name.endswith(".local.d"):
            # private text never goes to the synced root; one folder per data root,
            # so two roots' snapshots are never mixed up or pruned by each other
            root = hashlib.sha1(str(_datadir.data_root().resolve()).encode()).hexdigest()[:12]
            return _datadir.local_dir() / "backups" / root
        return p.parent.parent / "backups"
    return p.parent / "backups"


def _snap_stem(p: Path) -> str:
    """Snapshot name prefix: the store's stem, or <dialogs-key.d>__<file stem> for
    one dialog's file, so every file keeps its own history."""
    return f"{p.parent.name}__{p.stem}" if _in_dialog_dir(p) else p.stem


def _snapshots(p: Path) -> list[Path]:
    """This store's snapshots, newest first. Matched exactly, so target `kernel`
    never picks up `kernel-h100`'s snapshots (target names are user-defined)."""
    d = _snapshot_dir(p)
    if not d.is_dir():
        return []
    pat = re.compile(re.escape(_snap_stem(p)) + r"-\d{8}-\d{6}-\d{6}\.json")
    return sorted((f for f in d.iterdir() if pat.fullmatch(f.name)), reverse=True)


def _parse_store(p: Path) -> dict | None:
    """The store's dict, or None if the file isn't a readable JSON object."""
    try:
        v = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _read_raw_dialogs(p: Path) -> dict:
    """Load a store file. A missing file is an empty store. A corrupt one is
    never treated as empty (the next save would overwrite it): it is moved
    aside to <name>.corrupt-<time>, and the newest good copy (.bak, then the
    snapshots) is restored in its place, with a notice for the UI."""
    # Loads are rare (startup, target switch), so the whole read takes the lock:
    # no loader can see the file mid-recovery (moved aside) and read it as empty.
    with _SAVE_LOCK:
        if not p.exists():
            return {}
        return _recover_store(p)


def _recover_store(p: Path, parse=_parse_store, leave_out=False) -> dict | None:
    """Repair a damaged store file (`parse` says what a good one is). With no good
    backup a whole store becomes {}; one dialog's file (`leave_out`) returns None
    and is left out, the damaged file kept aside."""
    v = parse(p) if p.exists() else {}
    if v is not None:
        return v                       # another thread already recovered it
    try:
        _datadir.check_writable(p)     # never repair a store in a folder we may not write
    except _datadir.StoreRefused as e:
        raise StoreUnreadable(f"{p} is unreadable and is left as it is: {e}") from e
    from datetime import datetime
    aside = p.with_name(f"{p.name}.corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}")
    try:
        p.replace(aside)
    except OSError as e:
        raise StoreUnreadable(f"{p} is unreadable and could not be moved aside: {e}") from e
    for cand in [p.with_suffix(f"{p.suffix}.bak"), *_snapshots(p)]:
        good = parse(cand) if cand.exists() else None
        if good is not None:
            import shutil
            tmp = _tmp_path(p)
            shutil.copy2(cand, tmp)
            tmp.replace(p)             # atomic, like every other store write
            msg = (f"{p.name} was unreadable and has been restored from {cand.name} "
                   f"({time.strftime('%Y-%m-%d %H:%M', time.localtime(cand.stat().st_mtime))}). "
                   f"Edits after that time may be missing; the damaged file is kept as {aside.name}.")
            break
    else:
        good = None if leave_out else {}
        bak = p.with_suffix(f"{p.suffix}.bak")
        if leave_out and bak.exists():             # a damaged .bak must not look like a vanished file
            with contextlib.suppress(OSError):
                bak.replace(bak.with_name(f"{bak.name}.corrupt-{aside.name.rsplit('.corrupt-', 1)[1]}"))
        msg = (f"{p.name} was unreadable and no good backup was found; "
               f"{'left out' if leave_out else 'starting empty'}. "
               f"The damaged file is kept as {aside.name}.")
    STORE_NOTICES.append(msg)
    _dbg(msg)
    print(f"[dandelion] WARNING: {msg}", file=sys.stderr)
    return good


# The names last read from or written to each .private file.
_PRIVATE_SEEN: dict[str, set[str]] = {}
# Names that could not be written to their .private file yet (read-only, disk full).
# They count as the list until a save manages to write them.
_PRIVATE_UNWRITTEN: dict[str, set[str]] = {}


# A name the one-per-line list can't hold as it is (it starts with "#", so it would read
# back as a comment, or has a line break) is written as json:"...".
_PRIVATE_ESC = "json:"


def _private_line(name: str) -> str:
    try:
        name.encode()
        plain = bool(name) and name == name.strip() and name.splitlines() == [name] \
            and not name.startswith(("#", _PRIVATE_ESC))
    except UnicodeEncodeError:
        plain = False
    return name if plain else _PRIVATE_ESC + json.dumps(name)


def _parse_private(text: str) -> set[str]:
    names = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(_PRIVATE_ESC):
            with contextlib.suppress(ValueError):
                v = json.loads(line[len(_PRIVATE_ESC):])
                line = v if isinstance(v, str) else line
        names.add(line)
    return names


def _read_private_dialogs(key: str) -> set[str]:
    """The names of the local-only dialogs. A list that is missing or can't be read
    never means "none": that would put private dialogs in the shared store at the
    next save. The names last seen, and the dialogs in the local-only store, stand in."""
    p = _private_dialogs_path(key)
    if str(p) in _PRIVATE_UNWRITTEN:
        return set(_PRIVATE_UNWRITTEN[str(p)])
    try:
        names = _parse_private(p.read_text())
    except (OSError, ValueError) as e:
        names = _PRIVATE_SEEN.get(str(p), set()) | _local_names(key)
        if names and not isinstance(e, FileNotFoundError):
            _note(f"{p.name} can't be read ({e}); the dialogs known to be local-only stay "
                  "local-only.")
        return names
    _PRIVATE_SEEN[str(p)] = set(names)
    return names


def _local_names(key: str) -> set[str]:
    """The names of the dialogs in the local-only store, whichever layout it has."""
    d = _dir_path(key, True)
    if not d.is_dir():
        return set(_parse_store(_local_store_path(key)) or {})
    return {v["name"] for f in d.glob("*~*.json") if (v := _parse_dialog(f))}


# Header preserved atop the machine-managed .private file so a human who opens it
# understands what the (otherwise bare) list of names does.
_PRIVATE_HEADER = (
    "# Dialogs listed here are kept out of the data folder's store (dialogs-<key>.d)\n"
    "# and saved to dialogs-<key>.local.d, next to this file, instead. Neither is in a\n"
    "# folder that may sync. Toggle via the dialog's ⋯ menu.\n")


def _write_private_dialogs(key: str, names: set[str]) -> None:
    """Persist the set of local-only dialog names. An empty list is kept as a file with
    only its header: a missing one reads as lost, not as "none" (_read_private_dialogs)."""
    p = _private_dialogs_path(key)
    try:
        _datadir.check_writable()      # the root: read-only there means read-only here
        _datadir.make_dirs(p.parent)
        if not names and not p.exists() and not _local_names(key):
            _PRIVATE_UNWRITTEN.pop(str(p), None)
            return                     # nothing local-only, and nothing said so before
        body = _PRIVATE_HEADER + "".join(f"{_private_line(n)}\n" for n in sorted(names))
        with _SAVE_LOCK:
            _datadir.note_private_root()
            tmp = _tmp_path(p)
            tmp.write_text(body)
            tmp.replace(p)             # atomic
            _PRIVATE_SEEN[str(p)] = set(names)
            _PRIVATE_UNWRITTEN.pop(str(p), None)
    except OSError as e:               # never let a disk hiccup break the toggle
        _PRIVATE_UNWRITTEN[str(p)] = set(names)
        if not isinstance(e, _datadir.StoreRefused):
            _note(f"Could not save the list of local-only dialogs ({e}); trying again at "
                  "the next save.")


# On a synced folder a reader can see the store missing for a moment while another
# machine's save replaces it: look again this many times, this far apart.
STORE_RETRIES = 3
STORE_RETRY_S = float(os.environ.get("DANDELION_STORE_RETRY_S", "1"))


def _dir_of(p: Path) -> Path:
    return p.with_name(f"{p.stem}.d")


def _has_dialogs(d: Path) -> bool:
    """A folder with dialog files, or emptied on purpose (an index with no dialogs)."""
    return any(d.glob("*~*.json")) or _read_index(d) == []


def _store_there(p: Path) -> bool:
    d = _dir_of(p)
    return p.exists() or (d.is_dir() and _has_dialogs(d))


def _store_gone(p: Path) -> bool:
    """The store looks to have been there but is not: a dialog's .bak without its
    file, or a missing (or emptied) store beside its backups. A new store has none
    of those."""
    d = _dir_of(p)
    if d.is_dir():
        try:
            if any(not b.with_suffix("").exists() and not any(d.glob(f"{b.stem}.corrupt-*"))
                   for b in d.glob("*.json.bak") if b.name != f"{_INDEX}.bak"):
                return True
            if _has_dialogs(d):
                return False           # has dialogs, or was emptied on purpose
        except OSError:
            return False
    if p.exists():
        return False
    snaps = _snapshot_dir(p)
    return (p.with_suffix(f"{p.suffix}.bak").exists() or bool(_snapshots(p))
            or p.with_name(f"{p.name}.pre-split").exists()
            or (snaps.is_dir() and any(f.name.startswith(f"{d.name}__") for f in snaps.iterdir())))


def _wait_for_store(p: Path) -> None:
    """Never start empty when the folder plainly held a store: on a non-default
    (possibly synced) root, a missing store (or one dialog's file) is looked for
    again, and if it is still missing while its .bak or snapshots are there,
    loading is refused."""
    if _datadir._is_default(p.parent) or not _store_gone(p):
        return                         # there, never synced, or a new store
    for _ in range(STORE_RETRIES):
        time.sleep(STORE_RETRY_S)
        if not _store_gone(p):
            return
    raise StoreUnreadable(f"{p} is missing, but its backups are there (a sync in progress, "
                              "or a deleted file); not starting from an empty store.")


# What this process last read or wrote, per store key: (mtime_ns, size) of the
# store and its local overlay, so a reload can tell whether anyone changed them.
_STORE_SEEN: dict[str, tuple] = {}
# Store keys with edits a refused save could not write (only those are worth
# keeping in an unsaved-*.json when a reload drops them).
_UNSAVED: set[str] = set()
_UNSAVED_N = itertools.count()
# {store key: why its last save failed}, shown as a banner until a save works
_SAVE_FAILED: dict[str, str] = {}


def save_failure() -> str:
    return " ".join(list(_SAVE_FAILED.values()))


def _store_stat(key: str) -> tuple:
    def one(p: Path):
        try:
            st = p.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def folder(d: Path):
        try:
            out = []
            for f in d.iterdir():
                st = one(f) if f.name.endswith(".json") else None
                if st:
                    out.append((f.name, *st))
            return tuple(sorted(out))
        except OSError:
            return None
    return (folder(_dir_path(key)), one(_store_path(key)),
            folder(_dir_path(key, True)), one(_local_store_path(key)))


# ---- one file per dialog --------------------------------------------------------
# <root>/dialogs-<key>.d/<name>~<hash>.json holds {"name": ..., "msgs": [...]} for
# one dialog, so a sync conflict can only ever touch one dialog. The file name is
# the lowercased, percent-encoded name plus a hash of the exact name, so names that
# differ only in case never share a file on a case-insensitive disk; the real name
# is inside. _index.json keeps the dialogs' order; if it is lost, the files are
# ordered by modification time. Dialogs kept local-only go in dialogs-<key>.local.d.
_INDEX = "_index.json"
_DIALOG_FILE = re.compile(r".*~[0-9a-f]{8}\.json")
# per folder: what each dialog held as last read or written (a save writes only the
# dialogs that differ), and the order last read or written
_DIGESTS: dict[str, dict[str, tuple]] = {}
_ORDER_SEEN: dict[str, list[str]] = {}


def _dir_path(key: str, local: bool = False) -> Path:
    return _dir_of(_local_store_path(key) if local else _store_path(key))


def _legacy_path(key: str, local: bool = False) -> Path:
    return _local_store_path(key) if local else _store_path(key)


def _enc(b: bytes, h: str = "%") -> str:
    return "".join(f"{h}{x:02X}" for x in b)


def _dialog_file(d: Path, name: str) -> Path:
    raw = name.encode("utf-8", "surrogatepass")
    slug = re.sub(r"[^a-z0-9_-]", lambda m: _enc(m.group().encode("utf-8", "surrogatepass")),
                  name.lower())
    return d / f"{slug[:80]}~{hashlib.sha1(raw).hexdigest()[:8]}.json"


def _dialog_body(name: str, raw_msgs: list) -> str:
    return json.dumps({"name": name, "msgs": raw_msgs}, indent=2)


def _digest(raw_msgs: list) -> tuple:
    """What a dialog held when it was last read or written, to compare with what it holds
    now. Every save checks every dialog, so nothing is serialised here: the strings are
    the cells' own, and comparing a string with itself takes no time. Only the lists
    (rich outputs) are copied, so a change made inside one is seen."""
    return tuple(tuple(copy.deepcopy(v) if v and isinstance(v, (list, dict)) else v
                       for v in m.values()) for m in raw_msgs)


def _raw_msg(m: "Msg") -> dict:
    """The cell's fields as saved: asdict() without its deep copy."""
    return {f: getattr(m, f) for f in Msg.__dataclass_fields__}


def _parse_dialog(p: Path) -> dict | None:
    v = _parse_store(p)
    ok = v is not None and isinstance(v.get("name"), str) and isinstance(v.get("msgs"), list) \
        and all(isinstance(m, dict) and all(isinstance(m.get(k), str)
                                            for k in ("id", "msg_type", "content"))
                for m in v["msgs"])
    return v if ok else None


def _note(msg: str) -> None:
    if msg not in STORE_NOTICES:
        STORE_NOTICES.append(msg)
        _dbg(msg)
        print(f"[dandelion] WARNING: {msg}", file=sys.stderr)


def _read_index(d: Path) -> list[str] | None:
    for f in (d / _INDEX, d / f"{_INDEX}.bak"):
        v = _parse_store(f) if f.exists() else None
        if v is not None and isinstance(v.get("order"), list):
            return [n for n in v["order"] if isinstance(n, str)]
    return None


def _read_dir(d: Path) -> dict[str, list]:
    """The dialogs in a folder (name -> raw messages), in saved order. A damaged
    file is recovered from its own .bak or snapshot, or set aside, and only that
    dialog is affected; a file that is not one of ours (a conflicted copy) is
    skipped with a notice and left where it is."""
    try:
        files = sorted(f for f in d.iterdir() if f.is_file() and f.name.endswith(".json")
                       and f.name != _INDEX)
    except OSError as e:
        raise StoreUnreadable(f"{d} can't be read: {e}") from e
    found: dict[str, tuple[int, list]] = {}
    for f in files:
        if not _DIALOG_FILE.fullmatch(f.name):
            _note(f"{d.name}/{f.name} is not one of Dandelion's dialog files (a conflicted "
                  "copy?) and was skipped; it is left where it is.")
            continue
        try:
            v = _recover_store(f, _parse_dialog, leave_out=True)
            mt = f.stat().st_mtime_ns
        except StoreUnreadable as e:
            _note(str(e))
            continue
        except OSError:
            continue
        if v is None:
            continue
        name = v["name"]
        if name in found:
            _note(f"{d.name} holds two files for the dialog '{name}'; the newer one is used.")
            if found[name][0] > mt:
                continue
        found[name] = (mt, v["msgs"])
    names = sorted(found, key=lambda n: (found[n][0], n))
    order = _read_index(d)
    if order:
        ranked = [n for n in dict.fromkeys(order) if n in found]
        names = ranked + [n for n in names if n not in set(ranked)]
    return {n: found[n][1] for n in names}


def _read_layout(key: str, local: bool = False) -> dict:
    d = _dir_path(key, local)
    return _read_dir(d) if d.is_dir() else _read_raw_dialogs(_legacy_path(key, local))


def _aside(p: Path, suffix: str) -> Path:
    q = p.with_name(p.name + suffix)
    n = 1
    while q.exists():
        n += 1
        q = p.with_name(f"{p.name}{suffix}-{n}")
    return q


def _same_content(a: Path, b: Path) -> bool:
    try:
        if a.is_dir() != b.is_dir():
            return False
        if a.is_dir():
            return {f.name: f.read_bytes() for f in a.iterdir() if f.is_file()} == \
                {f.name: f.read_bytes() for f in b.iterdir() if f.is_file()}
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _move_aside(p: Path, suffix: str) -> None:
    """Keep `p` as <name><suffix> (numbered if taken); an identical copy already
    there means nothing new is kept, so repeated switches don't pile up copies."""
    q = p.with_name(p.name + suffix)
    if q.exists() and _same_content(p, q):
        if p.is_dir():
            import shutil
            shutil.rmtree(p)
        else:
            p.unlink()
        return
    p.replace(_aside(p, suffix))


# (data root, key, local) -> (mtime_ns, size) of the old single file that turned up
# next to its folder and was merged; only that very file is set aside afterwards
_MERGED: dict[tuple[str, str, bool], tuple | None] = {}


def _merged_key(key: str, local: bool) -> tuple[str, str, bool]:
    return str(_data_dir()), key, local


def _file_sig(p: Path) -> tuple | None:
    try:
        st = p.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _clean_stale_tmp(d: Path) -> None:
    """Remove the half-built folders an interrupted import left (this folder's own
    <name>.tmp-<pid> only, never another notebook's)."""
    import shutil
    pat = re.compile(re.escape(d.name) + r"\.tmp-\d+")
    try:
        for f in d.parent.iterdir():
            if f.is_dir() and not f.is_symlink() and pat.fullmatch(f.name):
                shutil.rmtree(f, ignore_errors=True)
    except OSError:
        pass


def _write_dir(key: str, local: bool, part: dict[str, list]) -> None:
    """Write the dialogs of `part` (name -> raw messages) that changed since they
    were last read or written, and keep the order. A store still in the single-file
    layout is imported by building the folder beside it and renaming it into place,
    then the old file is kept as <name>.pre-split: an interrupted import leaves the
    old file as it was."""
    d, legacy = _dir_path(key, local), _legacy_path(key, local)
    fresh = not d.is_dir()
    if fresh and not part and (local or not legacy.exists()):
        if local and legacy.exists():            # nothing private any more
            _move_aside(legacy, ".pre-split")
        return
    w, dig = d, _DIGESTS.setdefault(str(d), {})
    if fresh:
        _clean_stale_tmp(d)
        w, dig = d.with_name(f"{d.name}.tmp-{os.getpid()}"), {}
        _datadir.make_dirs(w)
    for name, raw in part.items():
        now = _digest(raw)
        f = _dialog_file(w, name)
        if dig.get(name) != now or not f.exists():
            _write_dialog_store(f, _dialog_body(name, raw))
            dig[name] = now
    order = list(part)
    if (part or not local) and (fresh or _ORDER_SEEN.get(str(d)) != order
                                or not (d / _INDEX).exists()):
        _write_dialog_store(w / _INDEX, {"order": order})
        _ORDER_SEEN[str(d)] = order
    if fresh:
        try:
            w.replace(d)
        except OSError:
            import shutil
            shutil.rmtree(w, ignore_errors=True)
            raise
        _DIGESTS[str(d)] = dig
        if legacy.exists():
            _move_aside(legacy, ".pre-split")


def _prune_dir(key: str, local: bool, part: dict[str, list], elsewhere: set[str]) -> None:
    """Drop the files of dialogs that are gone from `part`, after everything else
    was written. A deleted or renamed dialog gets a last snapshot; one that only
    moved to the other side (`elsewhere`) keeps no copy here, backups included."""
    d = _dir_path(key, local)
    dig = _DIGESTS.get(str(d))
    if dig is None or not d.is_dir():
        return
    for name in [n for n in dig if n not in part]:
        f = _dialog_file(d, name)
        if name in elsewhere:
            for snap in _snapshots(f):
                snap.unlink(missing_ok=True)
        else:
            _maybe_snapshot(f, force=True)       # a deleted dialog stays recoverable
        f.with_suffix(".json.bak").unlink(missing_ok=True)   # the .bak first: no orphan if cut short
        f.unlink(missing_ok=True)
        del dig[name]
        if name in elsewhere and not local:
            try:
                _hide_old_copies(key, name)
            except OSError as e:
                _note(f"“{name}” is local-only now, but an older copy of the dialogs in "
                      f"{_data_dir()} still has it and could not be moved out ({e}).")
    _prune_orphan_snapshots(d, part)
    if local and not part:                       # leave no trace of an empty local folder
        for f in (d / _INDEX, d / f"{_INDEX}.bak"):
            f.unlink(missing_ok=True)
        _ORDER_SEEN.pop(str(d), None)
        with contextlib.suppress(OSError):
            d.rmdir()


def _hide_old_copies(key: str, name: str) -> None:
    """`name` just became local-only: older copies of the store in the data folder still
    hold it, perhaps under an earlier name. Drop the ones of the order of the dialogs, and
    move the others (a single-file store set aside, snapshots) out, onto this machine."""
    new, root = _datadir.private_root(), _data_dir()
    if new == root:
        return
    index = _dir_path(key) / _INDEX
    for f in [index.with_suffix(".json.bak"), *_snapshots(index)]:
        if name in ((_parse_store(f) or {}).get("order") or []):
            f.unlink(missing_ok=True)
    stem, mine = _store_path(key).stem, _parse_dialog(_dialog_file(_dir_path(key, True), name))
    ids = {m.get("id") for m in (mine or {}).get("msgs", [])}

    def has(dialog: str, msgs) -> bool:          # its cells keep their ids across a rename
        return dialog == name or any(isinstance(m, dict) and m.get("id") in ids for m in msgs or [])

    for f in [*root.glob(f"{glob.escape(stem)}.json.*"), *root.glob(f"{glob.escape(stem)}.d.pre-join*"),
              *_snapshots(_store_path(key))]:
        if any(has(n, v) for n, v in (_read_dir(f) if f.is_dir() else _parse_store(f) or {}).items()):
            _move_out(f, _free_name(new / f.relative_to(root).parent
                                    / f"{stem}.local{f.name[len(stem):]}"))
    sd, keep = _snapshot_dir(index), _snapshot_dir(_dir_path(key, True) / _INDEX)
    # damaged copies set aside by a recovery: unreadable as JSON, but the text is in them
    shared = _dialog_file(_dir_path(key), name)
    for f in shared.parent.glob(f"{glob.escape(shared.name)}*.corrupt-*"):
        _move_out(f, _free_name(keep / f"{stem}.local.d__{f.name}"))
    for f in sd.glob(f"{glob.escape(stem)}.d__*.json") if sd.is_dir() else ():
        if (v := _parse_dialog(f)) and has(v["name"], v["msgs"]):
            _move_out(f, _free_name(keep / f"{stem}.local{f.name[len(stem):]}"))


def _free_name(p: Path) -> Path:
    n, out = 1, p
    while out.exists():
        n, out = n + 1, p.with_name(f"{p.name}-{n}")
    return out


def _prune_orphan_snapshots(d: Path, live: dict) -> None:
    """Snapshots of dialogs that no longer exist stop being written, so the
    per-file pruning never reaches them: keep the newest SNAPSHOT_KEEP of them."""
    sd = _snapshot_dir(d / "x.json")
    if SNAPSHOT_KEEP <= 0 or not sd.is_dir():
        return
    stems = {_dialog_file(d, n).stem for n in live} | {Path(_INDEX).stem}
    pat = re.compile(re.escape(f"{d.name}__") + r"(.+)-(\d{8}-\d{6}-\d{6})\.json")
    orphans = []
    for f in sd.iterdir():
        m = pat.fullmatch(f.name)
        if m and m.group(1) not in stems:
            orphans.append((m.group(2), f))
    for _, f in sorted(orphans, reverse=True)[SNAPSHOT_KEEP:]:
        f.unlink(missing_ok=True)


def _settle_merged(key: str) -> None:
    for local in (False, True):
        mk = _merged_key(key, local)
        if mk not in _MERGED:
            continue
        legacy = _legacy_path(key, local)
        seen = _MERGED.pop(mk)
        if not legacy.exists():
            continue
        if _file_sig(legacy) != seen:            # changed since it was merged: merge it again
            _note(f"{legacy.name} changed after it was merged; it is left in place "
                  "and merged again at the next start.")
            continue
        try:
            _move_aside(legacy, ".merged")
        except OSError as e:                     # never abort a save over this
            _note(f"Could not set {legacy.name} aside ({e}); it is merged again at the next start.")


def split_store(key: str) -> bool:
    """Import dialogs-<key>.json (and its .local.json) into the one-file-per-dialog
    layout. The old files are kept as .pre-split. False when there was nothing to do."""
    p = _store_path(key)
    with _SAVE_LOCK:
        _datadir.check_writable(p)
        did = False
        for local in (False, True):
            _clean_stale_tmp(_dir_path(key, local))
            if not _dir_path(key, local).is_dir() and _legacy_path(key, local).is_file():
                raw = _read_raw_dialogs(_legacy_path(key, local))
                _datadir.make_dirs(p.parent)
                _write_dir(key, local, raw)
                did = True
        return did


def join_store(key: str) -> bool:
    """The reverse of split_store: write dialogs-<key>.json (and .local.json) from the
    folders, which are kept as .pre-join. False when there was nothing to do."""
    p = _store_path(key)
    with _SAVE_LOCK:
        _datadir.check_writable(p)
        did = False
        for local in (False, True):
            d, legacy = _dir_path(key, local), _legacy_path(key, local)
            if not d.is_dir():
                continue
            if legacy.exists():
                raise StoreUnreadable(f"{legacy.name} exists next to {d.name}; "
                                      "move one of them away first.")
            _write_dialog_store(legacy, _read_dir(d))
            _move_aside(d, ".pre-join")
            _DIGESTS.pop(str(d), None)
            _ORDER_SEEN.pop(str(d), None)
            did = True
        return did


def store_keys() -> list[str]:
    """The store keys that have files in the data folder."""
    keys = set()
    try:
        for base in {_data_dir(), _datadir.private_root()}:
            for f in base.iterdir() if base.is_dir() else ():
                m = re.fullmatch(r"dialogs-(.+?)(\.local)?(\.json|\.d)", f.name)
                if m:
                    keys.add(m.group(1))
    except OSError:
        pass
    return sorted(keys)


def _merge_old_file(key: str, local: bool, got: dict, others: dict) -> set[str]:
    """The old single file next to its folder (an old backup restored, an older
    Dandelion saving here): its dialogs the folder lacks are added, and it is set
    aside by the next save."""
    d, legacy = _dir_path(key, local), _legacy_path(key, local)
    if not (d.is_dir() and legacy.is_file()):
        return set()
    old = _parse_store(legacy)
    if old is None:
        _note(f"{legacy.name} sits next to {d.name} but can't be read; it is left as it is.")
        return set()
    extra = {n: v for n, v in old.items() if n not in got and n not in others}
    got.update(extra)
    _MERGED[_merged_key(key, local)] = _file_sig(legacy)
    added = f"{len(extra)} dialog(s) only in it were added" if extra else "all its dialogs are already there"
    _note(f"{legacy.name} was found next to {d.name} (an older copy?): {added}, "
          f"and it will be set aside as {legacy.name}.merged on the next save.")
    return set(extra)


def _move_out(src: Path, dst: Path) -> None:
    """Move a file or folder to another disk so that `dst` is complete or absent."""
    import shutil
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.tmp-{os.getpid()}")
    is_dir = src.is_dir()
    try:
        shutil.copytree(src, tmp) if is_dir else shutil.copy2(src, tmp)
        tmp.replace(dst)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True) if is_dir else tmp.unlink(missing_ok=True)
        raise
    shutil.rmtree(src) if is_dir else src.unlink()


def _adopt_private() -> None:
    """Older versions kept local-only dialogs in the data folder whatever it was, so
    one on a cloud drive synced them. Move them, their snapshots and the lists of their
    names, for every target, to private_root(). Nothing is overwritten."""
    import shutil
    new = _datadir.private_root()
    if new == _data_dir():
        return
    snaps = _data_dir() / "backups"
    try:
        old = [f for f in _data_dir().iterdir() if f.name.startswith("dialogs-")
               and _datadir._is_private_name(f.name)]
        old += [f for f in (snaps.iterdir() if snaps.is_dir() else ())
                if re.match(r"dialogs-.+\.local(-|\.d__)", f.name)]
    except OSError:
        return
    if not old:
        return
    try:
        _datadir.check_writable()
    except _datadir.StoreRefused:
        _note(f"{_data_dir()} still holds local-only dialogs saved by an older version. They "
              "are moved out of it, onto this Mac, once Dandelion may write there.")
        return
    moved = []
    # the list of names goes last: until it moves, the dialogs already moved are still
    # known to be local-only from where they are (_read_private_dialogs)
    for f in sorted(old, key=lambda f: f.name.endswith(".private")):
        dst = new / f.relative_to(_data_dir())
        key = f.name.removeprefix("dialogs-").removesuffix(".private")
        try:
            if f.name.endswith(".private") and dst.exists():
                names = _parse_private(f.read_text())
                _write_private_dialogs(key, names | _read_private_dialogs(key))
                f.unlink()
            elif _same_content(f, dst):          # an earlier move stopped before this
                shutil.rmtree(f) if f.is_dir() else f.unlink()
            elif dst.exists():
                _note(f"{f} was left where it is: {dst} already exists. If the data folder "
                      "syncs, so does this copy; move it yourself.")
                continue
            else:
                _move_out(f, dst)
            moved.append(f.name)
            _datadir.note_private_root()
        except OSError as e:
            raise StoreUnreadable(f"could not move the local-only dialogs in {f} to {new}: {e}") from e
    if any(not n.endswith(".private") for n in moved):
        _note(f"Local-only dialogs were moved out of the data folder to {new}, so they no "
              "longer sync. They are on this Mac only; `just backup` still includes them.")


def _load_dialogs(key: str) -> dict[str, list[Msg]]:
    with _SAVE_LOCK:                   # a recovery moving the store aside is not "missing"
        _wait_for_store(_store_path(key))
        for known in (_PRIVATE_SEEN, _PRIVATE_UNWRITTEN):          # what the disk says now
            known.pop(str(_private_dialogs_path(key)), None)
        _adopt_private()
        if lost := _datadir.moved_private_root():
            _note(f"The data folder {lost[0]} is gone, and its local-only dialogs are still in "
                  f"{lost[1]}. If you moved that folder to {_data_dir()}, quit Dandelion and "
                  f"rename {lost[1]} to {_datadir.private_root()} to get them back.")
        try:
            split_store(key)           # first load that may write: import the old file
        except _datadir.StoreRefused:
            pass                       # read-only here: read the old file as it is
        except OSError as e:           # the import failed: it left the old file as it was
            _note(f"Could not split {_store_path(key).name} into one file per dialog ({e}); "
                  "reading it as it is.")
        public, private = _read_layout(key), _read_layout(key, True)
        added = {False: _merge_old_file(key, False, public, private),
                 True: _merge_old_file(key, True, private, public)}
        listed, twice = _read_private_dialogs(key), {}
        for name in [n for n in private if n in public and n not in listed]:
            if private[name] != public[name]:          # e.g. a restored backup: keep both
                copy = f"{name} (local copy)"
                while copy in public or copy in private:
                    copy += " 2"
                private[copy], twice[copy] = private.pop(name), name
                _note(f"“{name}” exists both in the data folder and as a local-only dialog; "
                      f"the local-only one is now “{copy}”.")
        if not set(private) <= listed:                 # in the local-only store: local-only,
            _write_private_dialogs(key, listed | set(private))      # whatever the list says
        _STORE_SEEN[key] = _store_stat(key)
        raw = {**public, **private}                    # local/private wins
        if not raw:
            return {}
        fields = Msg.__dataclass_fields__
        out = {name: [Msg(**{k: v for k, v in m.items() if k in fields}) for m in msgs]
               for name, msgs in raw.items()}
        for local, got in ((False, public), (True, private)):
            d = _dir_path(key, local)
            if d.is_dir():             # what a save would write for each, so unchanged ones are skipped
                seen = [n for n in got if n not in added[local]]   # merged ones are not on disk yet
                _DIGESTS[str(d)] = {n: _digest([_raw_msg(m) for m in out[n]])
                                    for n in seen if n not in twice}
                if local:                  # on disk under the old name until the next save
                    _DIGESTS[str(d)].update(dict.fromkeys(twice.values()))
                _ORDER_SEEN[str(d)] = [twice.get(n, n) for n in seen]
        return out


def _tmp_path(p: Path) -> Path:
    # unique per process and thread, so two writers never share a temp file
    return p.with_name(f"{p.name}.{os.getpid()}-{threading.get_ident()}.tmp")


def _maybe_snapshot(p: Path, force: bool = False) -> None:
    """Copy the store about to be replaced into backups/, throttled and pruned.
    Only a readable store is kept, so snapshots are always good restore points."""
    if SNAPSHOT_KEEP <= 0 or not p.exists():
        return
    snaps = _snapshots(p)
    if snaps and not force and time.time() - snaps[0].stat().st_mtime < SNAPSHOT_MINUTES * 60:
        return
    if _parse_store(p) is None:
        return
    import shutil
    d = _snapshot_dir(p)
    _datadir.make_dirs(d)
    from datetime import datetime
    dst = d / f"{_snap_stem(p)}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json"
    shutil.copy2(p, dst)
    os.utime(dst)                      # throttle on when it was taken
    for old in _snapshots(p)[SNAPSHOT_KEEP:]:
        old.unlink(missing_ok=True)


def _write_dialog_store(p: Path, raw: dict | str) -> None:
    # History guard: the previous save goes to a rolling <name>.bak and, now
    # and then, to a timestamped snapshot. Best-effort — a failed backup never
    # blocks the actual save.
    if p.exists():
        try:
            import shutil
            _maybe_snapshot(p)
            shutil.copy2(p, p.with_suffix(f"{p.suffix}.bak"))
        except OSError:
            pass
    tmp = _tmp_path(p)
    try:
        tmp.write_text(raw if isinstance(raw, str) else json.dumps(raw, indent=2))
        tmp.replace(p)                 # atomic write
    finally:
        tmp.unlink(missing_ok=True)


def _save_dialogs(key: str, dialogs: dict[str, list[Msg]]) -> None:
    p = _store_path(key)
    with _SAVE_LOCK:
        try:
            _datadir.check_writable(p)  # an unmarked folder: the banner says so
            _datadir.make_dirs(p.parent)
            private_names = _read_private_dialogs(key)
            if str(_private_dialogs_path(key)) in _PRIVATE_UNWRITTEN:
                _write_private_dialogs(key, private_names)
            public = {}
            private = {}
            # list() copies are atomic in CPython, so another thread adding a
            # dialog or cell mid-save can't break the iteration
            for name, msgs in list(dialogs.items()):
                raw_msgs = [_raw_msg(m) for m in list(msgs)]
                if name in private_names:
                    private[name] = raw_msgs
                else:
                    public[name] = raw_msgs
            # write everything first, delete after: a failed write never loses a dialog
            _write_dir(key, False, public)
            _write_dir(key, True, private)
            _settle_merged(key)
            _prune_dir(key, False, public, set(private))
            _prune_dir(key, True, private, set(public))
            _STORE_SEEN[key] = _store_stat(key)
            _UNSAVED.discard(key)
            _SAVE_FAILED.pop(key, None)
        except _datadir.StoreRefused as e:
            _UNSAVED.add(key)
            _datadir.warn_refused(e)
        except OSError as e:           # never let a disk hiccup break the app,
                                       # but don't hide it either
            _UNSAVED.add(key)          # a reload keeps a copy of what never reached the disk
            _SAVE_FAILED[key] = (f"Your last changes could not be saved ({e}). They are only in "
                                 "memory; Dandelion tries again at the next change.")
            print(f"[dandelion] WARNING: could not save {p}: {e}", file=sys.stderr)


def _lf(s: str | None) -> str:
    return (s or "").replace("\r\n", "\n")


def _rename_in(dialogs: dict, old: str, new: str) -> None:
    """Re-key a dialog in an in-memory dict, preserving message order."""
    new = (new or "").strip()
    if not new or new == old:
        return
    if new in dialogs:
        raise ValueError(f"A dialog named '{new}' already exists.")
    dialogs[new] = dialogs.pop(old, [])


# ---- notebook context for the AI (mirrors SolveIt's to_xml semantics) -------
# Tunables, env-overridable like the kernel server's other settings:
#   DANDELION_CTX_OUT_TRUNC  middle-out truncate each code/answer output to N chars
#   DANDELION_CTX_MAX_CHARS  total context budget; oldest cells drop first when over
def _ctx_limits(out_trunc: int | None, max_chars: int | None) -> tuple[int, int]:
    import os
    if out_trunc is None:
        out_trunc = int(os.environ.get("DANDELION_CTX_OUT_TRUNC", 2000))
    if max_chars is None:
        max_chars = int(os.environ.get("DANDELION_CTX_MAX_CHARS", 100_000))
    return out_trunc, max_chars


def _trunc_middle(s: str, n: int) -> str:
    """Middle-out truncation: keep the head and tail, elide the middle."""
    s = s or ""
    if n <= 0 or len(s) <= n:
        return s
    half = max(1, (n - 3) // 2)
    return f"{s[:half]}\n…\n{s[-half:]}"


def _cell_xml(m: "Msg", out_trunc: int, num: int) -> str:
    """Render one cell as an XML-ish block for the AI to read.

    Each block carries `n` (the cell's 1-based number, matching the UI badge) and
    `id` (the stable handle the cell-editing tools target), so the AI can act on
    "fix cell 3" / "the add function" without a separate lookup."""
    attrs = f' n="{num}" id="{m.id}"'
    if m.msg_type == "note":
        return f"<note{attrs}>\n{m.content}\n</note>"
    if m.msg_type == "code":
        out = _trunc_middle(m.output or "", out_trunc)
        body = f"{m.content}\n<output>\n{out}\n</output>" if out else m.content
        return f"<code{attrs}>\n{body}\n</code>"
    # prompt: the question plus the answer it produced
    ans = _trunc_middle(m.output or "", out_trunc)
    body = f"{m.content}\n<answer>\n{ans}\n</answer>" if ans else m.content
    return f"<prompt{attrs}>\n{body}\n</prompt>"


def est_tokens(text: str) -> int:
    """Rough token estimate (~4 chars/token) — provider-agnostic, no tokenizer dep."""
    return (len(text or "") + 3) // 4


def build_context(msgs: list, upto_id: str | None = None,
                  out_trunc: int | None = None, max_chars: int | None = None) -> str:
    """Serialize the cells *before* `upto_id` into the AI's notebook context.

    Empty and muted cells are skipped. Long outputs are middle-out truncated.
    Pinned cells are always kept; if the rest exceeds the char budget, the oldest
    non-pinned cells drop first (newest are most relevant), with a marker noting
    how many were omitted.
    """
    out_trunc, max_chars = _ctx_limits(out_trunc, max_chars)
    cells = []                          # [(pinned, xml), ...] in notebook order
    for i, m in enumerate(msgs):        # i+1 = the cell's 1-based number (matches the UI)
        if upto_id is not None and m.id == upto_id:
            break
        if getattr(m, "muted", False):
            continue
        if not (m.content or "").strip() and not (m.output or "").strip():
            continue
        cells.append((getattr(m, "pinned", False), _cell_xml(m, out_trunc, i + 1)))

    # `text[i]` is what we actually ship for cell i (may be truncated); None = dropped.
    text: list[str | None] = [None] * len(cells)
    budget = max_chars
    for i, (pinned, c) in enumerate(cells):       # pinned cells survive first
        if pinned:
            if budget <= 0:                       # no room left even for a pin
                continue
            # If the pinned content alone would blow the budget, truncate it so the
            # total kept never exceeds max_chars (a huge pin must not push us over,
            # nor starve every unpinned cell into being dropped).
            kept_c = c if len(c) <= budget else _trunc_middle(c, budget)
            text[i] = kept_c
            budget -= len(kept_c)
    for i in range(len(cells) - 1, -1, -1):       # fill remaining budget, newest first
        pinned, c = cells[i]
        if not pinned and len(c) <= budget:
            text[i] = c
            budget -= len(c)
    # Guarantee the newest non-empty cell survives even if it alone exceeds the
    # budget: truncate it to fit rather than shipping a near-empty context.
    if cells and all(t is None for t in text):
        i = len(cells) - 1
        text[i] = _trunc_middle(cells[i][1], max_chars)

    kept = [t for t in text if t is not None]
    dropped = len(cells) - len(kept)
    body = "\n".join(kept)
    if dropped:
        body = (f'<omitted note="{dropped} earlier cell(s) dropped to fit the '
                f'context budget"/>\n' + body)
    return body


# Images sent to the AI. No image library is a dependency, so nothing is downscaled:
# an image over the byte cap is skipped (with a note), and the count is capped.
MAX_CONTEXT_IMAGES = 5
MAX_IMAGE_BYTES = 3_500_000             # raw bytes; the API's cap is 5 MB of base64
MAX_IMAGE_SIDE = 8000                   # px; the API rejects the whole turn past this
_IMAGE_MIMES = ("image/png", "image/jpeg")


def _image_size(data: str) -> tuple[int, int] | None:
    """(width, height) from a base64 PNG's IHDR or a JPEG's SOF header; None if unreadable."""
    import base64
    head = "".join(data[:400000].split())[:349520]      # ~256 KB decoded; JPEG EXIF can be long
    try:
        b = base64.b64decode(head)
    except ValueError:
        return None
    if b[:8] == b"\x89PNG\r\n\x1a\n" and len(b) >= 24:
        return int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
    if b[:2] == b"\xff\xd8":
        i = 2
        while i + 9 <= len(b):
            if b[i] != 0xFF:
                return None
            mk = b[i + 1]
            if 0xC0 <= mk <= 0xCF and mk not in (0xC4, 0xC8, 0xCC):    # SOFn
                return int.from_bytes(b[i + 7:i + 9], "big"), int.from_bytes(b[i + 5:i + 7], "big")
            i += 2 + int.from_bytes(b[i + 2:i + 4], "big")
    return None


def _rich_items(m) -> list[dict]:
    """A cell's rich outputs that are well-formed ({"type", "data"} dicts)."""
    rich = getattr(m, "rich", None)
    return [it for it in rich if isinstance(it, dict)] if isinstance(rich, list) else []


def count_image_outputs(msgs: list, upto_id: str | None = None) -> int:
    """Every image output in unmuted cells before `upto_id`, sent or not (for routes
    that can't carry images and say how many they left out)."""
    n = 0
    for m in msgs:
        if upto_id is not None and m.id == upto_id:
            break
        if not getattr(m, "muted", False):
            n += sum(str(it.get("type")).startswith("image/") for it in _rich_items(m))
    return n


def collect_images(msgs: list, upto_id: str | None = None) -> tuple[list[dict], list[str]]:
    """The images in cells before `upto_id`, under build_context's Mute rule.

    Returns ([{"id", "cell", "media_type", "data" (base64), "hash"}, ...] in notebook
    order, [one-line notes for what was left out]). Pinned cells' images are kept
    first; the rest fill the count cap newest-first. Past the cap the window slides, so
    the sent-image prefix breaks and the Claude session starts fresh (it never holds
    more than the cap, which keeps a request under the API's size limits). SVG can't be sent (no rasterizer
    is installed) and oversized images are skipped; both are named in the notes.
    """
    import hashlib
    notes: list[str] = []
    found = []                          # [(pinned, image), ...] in notebook order
    for i, m in enumerate(msgs):
        if upto_id is not None and m.id == upto_id:
            break
        if getattr(m, "muted", False):
            continue
        for it in _rich_items(m):
            mime, data = it.get("type"), it.get("data")
            if mime == "image/svg+xml":
                notes.append(f"cell {i + 1}: SVG image not sent (no rasterizer available)")
            elif mime in _IMAGE_MIMES and isinstance(data, str) and data:
                if len(data) * 3 // 4 > MAX_IMAGE_BYTES:
                    notes.append(f"cell {i + 1}: image not sent (over "
                                 f"{MAX_IMAGE_BYTES / 1e6:g} MB)")
                    continue
                size = _image_size(data)
                if size and max(size) > MAX_IMAGE_SIDE:
                    notes.append(f"cell {i + 1}: image not sent ({size[0]} x {size[1]} px, "
                                 f"over {MAX_IMAGE_SIDE})")
                    continue
                found.append((getattr(m, "pinned", False), {
                    "id": m.id, "cell": i + 1, "media_type": mime, "data": data,
                    "hash": hashlib.sha1(data.encode()).hexdigest()}))
    keep = {n for n, (pinned, _) in enumerate(found) if pinned}
    keep = set(sorted(keep)[-MAX_CONTEXT_IMAGES:])
    for n in range(len(found) - 1, -1, -1):
        if len(keep) >= MAX_CONTEXT_IMAGES:
            break
        keep.add(n)
    if len(found) > len(keep):
        notes.append(f"{len(found) - len(keep)} image(s) not sent "
                     f"(limit {MAX_CONTEXT_IMAGES})")
    return [img for n, (_, img) in enumerate(found) if n in keep], notes


class KernelBusy(RuntimeError):
    """The dialog already has a cell running; the new run was not started."""


# {store key: the backend built last for it}. Saving Settings or picking a target
# rebuilds the backend from disk; whatever still runs on the old one must save through
# the new one, or it would put its outdated dialogs back on disk.
_LATEST: dict[str, "_InMemoryBackend"] = {}


class _InMemoryBackend:
    """Shared dialog/message bookkeeping for backends that keep state in-process.

    MockBackend and HttpKernelBackend both hold dialogs as ``{name: [Msg, ...]}``
    and only differ in how ``exec`` produces output, so the CRUD lives here:
    list/open dialogs, add/edit/delete messages, and rename. Subclasses provide
    ``exec`` (and may seed initial dialogs in ``__init__``).
    """

    def __init__(self, store_key: str | None = None):
        # store_key None -> ephemeral (e.g. the demo MockBackend); a key -> the
        # dialogs are loaded from / saved to disk under that key.
        self._store_key = store_key
        self._dialogs: dict[str, list[Msg]] = _load_dialogs(store_key) if store_key else {}
        # Deleted cells, newest last: (dialog, prev_cell_id_or_None, msg) — the
        # anchor is the id of the cell above, so undo() ('z') re-inserts correctly.
        self._undo: list[tuple[str, str | None, Msg]] = []
        # Deleted dialogs, newest last: (name, position, cells, was it local-only).
        self._deleted: list[tuple[str, int, list[Msg], bool]] = []
        if store_key:
            _LATEST[store_key] = self

    def _save(self) -> None:
        if getattr(self, "_store_key", None):
            _save_dialogs(self._store_key, self._dialogs)

    # whether the last reload() kept the dialogs in memory (see reload)
    last_reload_kept = False

    def reload(self) -> Path | None:
        """Swap the dialogs in memory for the ones on disk (on leaving read-only:
        another machine may have saved since these were loaded). When this Mac is
        retaking its own lease (nobody took over) and the store is unchanged since
        it last read or wrote it, the dialogs in memory are kept instead, so edits
        refused meanwhile can still be saved (last_reload_kept). Edits that were
        refused and are dropped are first kept in local_dir()/unsaved-*.json, on
        this machine only, and that path is returned (else None). Raises
        StoreUnreadable rather than trade dialogs in memory for a missing store."""
        key = getattr(self, "_store_key", None)
        if not key:
            return None
        with _SAVE_LOCK:
            self.last_reload_kept = _datadir.retaking_own_lease() \
                and _STORE_SEEN.get(key) == _store_stat(key)
            if self.last_reload_kept:
                return None
            new = _load_dialogs(key)
            held = sum(1 for v in self._dialogs.values() if v)
            if not _store_there(_store_path(key)) and sum(1 for v in new.values() if v) < held:
                raise StoreUnreadable(f"{_store_path(key)} is missing; keeping the {held} "
                                      "dialogs in memory.")
            old = {n: [asdict(m) for m in list(v)] for n, v in list(self._dialogs.items()) if v}
            saved = None
            if key in _UNSAVED and old != {n: [asdict(m) for m in v] for n, v in new.items() if v}:
                from datetime import datetime
                saved = _datadir.local_dir() / (f"unsaved-{datetime.now():%Y%m%d-%H%M%S}-"
                                                f"{os.getpid()}-{next(_UNSAVED_N)}.json")
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_text(json.dumps(old, indent=2))
            _UNSAVED.discard(key)
            self._dialogs = new
            self._undo.clear()
            return saved

    def list_dialogs(self) -> list[str]:
        return list(self._dialogs)

    def last_changed(self, dialog: str) -> float:
        """When the dialog's file was last written, which is only when it changed; "now"
        for one that isn't on disk (just made, or a backend that saves nothing)."""
        if key := getattr(self, "_store_key", None):
            for local in (False, True):
                with contextlib.suppress(OSError):
                    return _dialog_file(_dir_path(key, local), dialog).stat().st_mtime
        return float("inf")

    def messages(self, dialog: str) -> list[Msg]:
        return self._dialogs.setdefault(dialog, [])

    def _find(self, dialog: str, msg_id: str) -> Msg | None:
        for m in self._dialogs.get(dialog, []):
            if m.id == msg_id:
                return m
        return None

    def store_result(self, dialog: str, msg_id: str, source: str, output: str,
                     rich: list | None = None, model: str | None = None) -> Msg | None:
        """Save what running a cell gave, wherever the cell is by now: in the backend
        that replaced this one, in its dialog's new name. Returns None, and saves
        nothing, when the cell is gone or its text (or `model`) is no longer what ran."""
        b = _LATEST.get(getattr(self, "_store_key", None) or "", self)
        m = next((m for name in [dialog, *list(b._dialogs)]
                  if (m := b._find(name, msg_id)) is not None), None)
        if m is None or m.content != source or (model is not None and m.model != model):
            return None
        m.output = output
        if rich is not None:
            m.rich = rich
        b._save()
        return m

    def add(self, dialog: str, content: str, msg_type: str, model: str | None = None,
            ai_mode: str | None = None) -> Msg:
        m = Msg(id="_" + uuid.uuid4().hex[:8], msg_type=msg_type, content=content,
                model=model, ai_mode=ai_mode)
        self._dialogs.setdefault(dialog, []).append(m)
        self._save()
        return m

    def insert(self, dialog: str, content: str, msg_type: str, anchor_id: str,
               above: bool = False, model: str | None = None) -> Msg:
        """Insert a new cell above or below `anchor_id` (at the end if not found)."""
        lst = self._dialogs.setdefault(dialog, [])
        m = Msg(id="_" + uuid.uuid4().hex[:8], msg_type=msg_type, content=content, model=model)
        idx = next((i for i, x in enumerate(lst) if x.id == anchor_id), len(lst) - 1)
        lst.insert(idx if above else idx + 1, m)
        self._save()
        return m

    def update(self, dialog: str, msg_id: str, content: str) -> Msg | None:
        """Edit a cell's source in place. Stale output is cleared so the UI never
        shows an answer (or plot) that no longer matches the (now-edited) input. A
        save that changes nothing keeps it (a form post turns \\n into \\r\\n)."""
        m = self._find(dialog, msg_id)
        if m is not None and _lf(content) != _lf(m.content):
            m.content = content
            m.output = ""
            m.rich = []
            self._save()
        return m

    def set_model(self, dialog: str, msg_id: str, model: str) -> Msg | None:
        """Stamp a prompt cell's AI model. Used when a model-less cell adopts the
        currently selected model at run time, so routing, the answer's byline, and
        future re-runs all agree instead of silently falling back to the default."""
        m = self._find(dialog, msg_id)
        if m is not None and m.model != model:
            m.model = model
            self._save()
        return m

    def update_output(self, dialog: str, msg_id: str, output: str) -> Msg | None:
        """Edit a cell's AI answer in place, leaving its source (the question)
        untouched — SolveIt's editable AI response (the `n` shortcut). Used for
        prompt cells; unlike `update`, it does NOT clear or re-run anything."""
        m = self._find(dialog, msg_id)
        if m is not None:
            m.output = output
            self._save()
        return m

    def set_type(self, dialog: str, msg_id: str, msg_type: str) -> Msg | None:
        """Convert a cell to another type (code/note/prompt). The source text is
        kept — a prompt's question becomes the new source — and stale output is
        cleared, since a code result or AI answer no longer applies."""
        if msg_type not in ("code", "note", "prompt"):
            return None
        m = self._find(dialog, msg_id)
        if m is not None and m.msg_type != msg_type:
            m.msg_type = msg_type
            m.output = ""
            m.rich = []
            self._save()
        return m

    def delete(self, dialog: str, msg_id: str) -> None:
        lst = self._dialogs.get(dialog)
        if lst is not None:
            idx = next((i for i, m in enumerate(lst) if m.id == msg_id), None)
            if idx is not None:
                # Anchor on the *id* of the cell above (None if it was first), not an
                # absolute index — so undo lands correctly even after intervening
                # reorders/inserts/deletes.
                prev_id = lst[idx - 1].id if idx > 0 else None
                self._undo.append((dialog, prev_id, lst[idx]))
                del self._undo[:-50]                          # cap the undo history
            self._dialogs[dialog] = [m for m in lst if m.id != msg_id]
            self._save()

    def undo(self, dialog: str) -> Msg | None:
        """Restore the most recently deleted cell (Jupyter's 'z'), right after the
        cell it used to follow — or at the front if it was first, or at the end if
        that anchor has since been deleted too."""
        for i in range(len(self._undo) - 1, -1, -1):
            d, prev_id, m = self._undo[i]
            if d == dialog:
                del self._undo[i]
                lst = self._dialogs.setdefault(dialog, [])
                if prev_id is None:
                    pos = 0
                else:
                    j = next((k for k, x in enumerate(lst) if x.id == prev_id), None)
                    pos = j + 1 if j is not None else len(lst)
                lst.insert(pos, m)
                self._save()
                return m
        return None

    def set_muted(self, dialog: str, msg_id: str, muted: bool | None = None) -> Msg | None:
        """Toggle (or set) whether a cell is included in the AI's context."""
        m = self._find(dialog, msg_id)
        if m is not None:
            m.muted = (not m.muted) if muted is None else bool(muted)
            self._save()
        return m

    def set_muted_above(self, dialog: str, msg_id: str, muted: bool) -> int:
        """Mute (or unmute) every cell strictly above `msg_id`, with one save; returns
        how many cells changed. Muting leaves pinned cells in context."""
        lst = self._dialogs.get(dialog, [])
        idx = next((i for i, m in enumerate(lst) if m.id == msg_id), None)
        if idx is None:                       # unknown id (e.g. another tab's dialog): no-op
            return 0
        changed = 0
        for m in lst[:idx]:
            if muted and m.pinned:
                continue
            if m.muted != bool(muted):
                m.muted = bool(muted)
                changed += 1
        if changed:
            self._save()
        return changed

    def set_pinned(self, dialog: str, msg_id: str, pinned: bool | None = None) -> Msg | None:
        """Toggle (or set) whether a cell is pinned into context (survives trimming)."""
        m = self._find(dialog, msg_id)
        if m is not None:
            m.pinned = (not m.pinned) if pinned is None else bool(pinned)
            self._save()
        return m

    def rename(self, old: str, new: str) -> None:
        # Carry the local-only flag across a rename — otherwise a renamed private
        # dialog silently becomes public and lands in the committed store. Locked, so
        # another thread's save can't land between the two and write it there.
        with _SAVE_LOCK:
            _rename_in(self._dialogs, old, new)
            key = getattr(self, "_store_key", None)
            new = (new or "").strip()
            if new and new != old:
                self._undo = [(new if d == old else d, prev, m) for d, prev, m in self._undo]
                names = _read_private_dialogs(key) if key else set()
                if old in names:
                    names.discard(old)
                    names.add(new)
                    _write_private_dialogs(key, names)
            self._save()

    def delete_dialog(self, dialog: str) -> bool:
        """Remove a whole dialog (and its cells). Returns whether it existed."""
        with _SAVE_LOCK:
            if dialog not in self._dialogs:
                return False
            at = list(self._dialogs).index(dialog)
            msgs = self._dialogs.pop(dialog)
            key = getattr(self, "_store_key", None)      # drop any stale private entry
            names = _read_private_dialogs(key) if key else set()
            self._deleted.append((dialog, at, msgs, dialog in names))
            del self._deleted[:-50]
            if dialog in names:
                names.discard(dialog)
                _write_private_dialogs(key, names)
            self._save()
            return True

    def restore_dialog(self, dialog: str) -> str | None:
        """Bring back the dialog of this name deleted last, with its cells and in its old
        place. Returns its name, "<name> (restored)" if the old one is in use again, or
        None if it isn't remembered. A local-only dialog is local-only from the first write."""
        with _SAVE_LOCK:
            i = next((i for i in range(len(self._deleted) - 1, -1, -1)
                      if self._deleted[i][0] == dialog), None)
            if i is None:
                return None
            _, at, msgs, private = self._deleted[i]
            name, n = dialog, 1
            while self._dialogs.get(name):               # an empty one is replaced
                name, n = f"{dialog} (restored{'' if n == 1 else f' {n}'})", n + 1
            key = getattr(self, "_store_key", None)
            if private and key:
                _write_private_dialogs(key, _read_private_dialogs(key) | {name})
            self._dialogs.pop(name, None)
            after = list(self._dialogs)[at:]
            self._dialogs[name] = msgs
            for d in after:                              # to the end, in order: behind it
                self._dialogs[d] = self._dialogs.pop(d)
            del self._deleted[i]
            self._save()
            return name

    def is_private(self, dialog: str) -> bool:
        """Whether `dialog` is kept local-only (out of the committed/synced store)."""
        key = getattr(self, "_store_key", None)
        return bool(key) and dialog in _read_private_dialogs(key)

    def set_private(self, dialog: str, private: bool | None = None) -> bool:
        """Toggle (or set) whether `dialog` stays on this machine. Updates the
        .private list, then re-saves so the dialog moves between the committed store
        and the local overlay. Returns the resulting local-only state.

        No-ops (returns False) on ephemeral backends with no on-disk store."""
        key = getattr(self, "_store_key", None)
        if not key:
            return False
        with _SAVE_LOCK:
            names = _read_private_dialogs(key)
            new = (dialog not in names) if private is None else bool(private)
            if new:
                names.add(dialog)
            else:
                names.discard(dialog)
            _write_private_dialogs(key, names)
            self._save()              # re-split public/local per the updated list
            return new

    def reorder(self, dialog: str, ordered_ids: list[str]) -> None:
        """Reorder a dialog's cells to match `ordered_ids` (from a drag). Any id
        not listed is appended in its original order, so we never drop a cell."""
        lst = self._dialogs.get(dialog)
        if not lst:
            return
        by_id = {m.id: m for m in lst}
        listed = set(ordered_ids)
        self._dialogs[dialog] = ([by_id[i] for i in ordered_ids if i in by_id]
                                 + [m for m in lst if m.id not in listed])
        self._save()

    # ---- trivial synchronous stand-in for the async exec protocol -----------
    # The real kernel (HttpKernelBackend) streams a run over exec_start/poll/stop.
    # An in-process backend has no long-running worker to stream, so it runs the
    # cell synchronously in exec_start and reports it already done on the first
    # poll — the app's streaming path then works unchanged (one poll, then done)
    # without a live kernel. HttpKernelBackend overrides all three with real HTTP.
    def exec_start(self, dialog: str, msg_id: str) -> str:
        m = self.exec(dialog, msg_id)     # run now (mock output or subclass exec)
        run_id = "_run_" + uuid.uuid4().hex[:8]
        runs = self.__dict__.setdefault("_runs", {})
        runs[run_id] = {"output": m.output, "rich": list(getattr(m, "rich", []) or []),
                        "done": True, "error": None, "interrupted": False}
        return run_id

    def exec_poll(self, dialog: str, run_id: str) -> dict:
        runs = self.__dict__.get("_runs", {})
        return runs.get(run_id, {"output": "", "rich": [], "done": True,
                                 "error": None, "interrupted": False})

    def exec_stop(self, dialog: str, run_id: str) -> dict:
        return {"ok": True, "done": True}   # already completed synchronously

    def copy_cell(self, src_dialog: str, msg_id: str, dst_dialog: str) -> Msg | None:
        """Copy a single cell into another dialog, appended at the end. The clone
        gets a fresh id (and its own `rich` list) so the two dialogs stay fully
        independent. Returns the new cell, or None if the source doesn't exist."""
        src = self._find(src_dialog, msg_id)
        if src is None:
            return None
        m = replace(src, id="_" + uuid.uuid4().hex[:8], rich=list(src.rich))
        self._dialogs.setdefault(dst_dialog, []).append(m)
        self._save()
        return m

    def duplicate(self, src: str, dst: str) -> None:
        """Copy a whole dialog into a new one, with one save. The copy of a local-only
        dialog is local-only too, from the first write."""
        with _SAVE_LOCK:
            if dst in self._dialogs:
                raise ValueError(f"A dialog named '{dst}' already exists.")
            key = getattr(self, "_store_key", None)
            names = _read_private_dialogs(key) if key else set()
            if src in names:
                _write_private_dialogs(key, names | {dst})
            self._dialogs[dst] = [replace(m, id="_" + uuid.uuid4().hex[:8], rich=list(m.rich))
                                  for m in list(self._dialogs.get(src, []))]
            self._save()

    def set_source(self, dialog: str, msg_id: str, content: str) -> Msg | None:
        """Change a cell's source but keep its output (unlike `update`): for edits that
        don't change what the code does, such as an `#| export` line."""
        m = self._find(dialog, msg_id)
        if m is not None and m.content != content:
            m.content = content
            self._save()
        return m


class MockBackend(_InMemoryBackend):
    """In-memory stand-in so the UI runs with no SolveIt server."""

    live = False

    def __init__(self):
        super().__init__()
        self._dialogs["demo/welcome"] = []

    def exec(self, dialog: str, msg_id: str) -> Msg:
        m = self._find(dialog, msg_id)
        if m is None:
            raise KeyError(msg_id)
        if m.msg_type == "code":
            m.output = "(mock) ran code — connect a real SolveIt server for real output"
        elif m.msg_type == "prompt":
            m.output = f"(mock) {m.model or 'the AI'} would answer here once a target is live."
        return m


def _live_msg(m, model: str | None = None) -> Msg:
    """Build our Msg from a solveit_client Message.

    solveit_client stores message fields in `m.data` (and exposes them via
    attribute access); the field names match SolveIt's own CLI:
    `['id', 'msg_type', 'content', 'output']`.
    """
    d = getattr(m, "data", None) or {}
    return Msg(d.get("id", ""), d.get("msg_type", "code") or "code",
               d.get("content", "") or "", d.get("output", "") or "", model)


class LiveBackend:
    """Adapter onto solveit_client — Answer.AI's real SolveIt server.

    Maps our backend protocol onto `solveit_client.core` (SolveItClient / Dialog
    / Message). Used when a target sets `backend: solveit`.
    """

    live = True

    def __init__(self, target: Target):
        from solveit_client.core import SolveItClient  # imported lazily

        self.target = target
        self.sic = SolveItClient(target.url, token=target.token)

    def list_dialogs(self) -> list[str]:
        # SolveIt's client has no list-dialogs endpoint; the UI opens/creates by
        # name, so there's nothing reliable to enumerate.
        return []

    def _dlg(self, dialog: str):
        # create_dialog is SolveIt's open-or-create: it returns the existing
        # dialog if `dialog` already exists, else makes it. Our UI addresses
        # dialogs purely by name, so this is the single entry point we need.
        return self.sic.create_dialog(dialog)

    def messages(self, dialog: str) -> list[Msg]:
        return [_live_msg(m) for m in self._dlg(dialog).messages]

    def add(self, dialog: str, content: str, msg_type: str, model: str | None = None,
            ai_mode: str | None = None) -> Msg:
        # add_msg has no `model`/`mode` parameter — SolveIt selects the AI and mode
        # per dialog on its own side — so they stay on our own Msg for display only.
        m = self._dlg(dialog).add_msg(content, msg_type=msg_type)
        return _live_msg(m, model if msg_type == "prompt" else None)

    def exec(self, dialog: str, msg_id: str) -> Msg:
        m = self._dlg(dialog).read_msg(id=msg_id)
        m.exec()                 # queues + polls to completion, refreshing m.data
        return _live_msg(m)

    def update(self, dialog: str, msg_id: str, content: str) -> Msg:
        m = self._dlg(dialog).read_msg(id=msg_id)
        m.update(content=content)   # refreshes m.data with the edited content
        return _live_msg(m)

    def delete(self, dialog: str, msg_id: str) -> None:
        self._dlg(dialog).read_msg(id=msg_id).delete()


class HttpKernelBackend(_InMemoryBackend):
    """Talks to the bundled kernel server (server/kernel_server.py) over HTTP.

    A real backend: code is actually executed server-side and output returned.
    Used when a target sets `backend: kernel`. Cell CRUD (add/edit/delete) is
    inherited from _InMemoryBackend; only `exec` and `rename` reach the server.
    """

    live = True

    def __init__(self, target: Target):
        super().__init__(store_key=target.name)   # persist this target's dialogs to disk
        import urllib.request  # stdlib
        self._req = urllib.request
        self.target = target
        self.base = target.url.rstrip("/")

    # Per-endpoint client timeouts. A blocking /prompt is a full LLM round-trip
    # (the kernel allows the `claude` CLI up to 180s) and /exec runs arbitrary
    # code (training loops etc.), so a flat 30s would abandon legitimately-long
    # work mid-flight — the request keeps running server-side but the UI throws
    # the result away with a TimeoutError. Completions/rename stay snappy.
    _TIMEOUTS = {"/prompt": 185, "/exec": 600}

    def _post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        import json
        data = json.dumps(body).encode()
        req = self._req.Request(self.base + path, data=data,
                                headers={"Content-Type": "application/json",
                                         "Cookie": f"_solveit={self.target.token}"})
        t = timeout if timeout is not None else self._TIMEOUTS.get(path, 30)
        with self._req.urlopen(req, timeout=t) as r:
            return json.loads(r.read().decode())

    def _get(self, path: str, timeout: float | None = None) -> dict:
        import json
        req = self._req.Request(self.base + path,
                                headers={"Cookie": f"_solveit={self.target.token}"})
        t = timeout if timeout is not None else 30
        with self._req.urlopen(req, timeout=t) as r:
            return json.loads(r.read().decode())

    # ---- streaming / interruptible code execution ---------------------------
    # exec_start kicks off an async run on the kernel and returns immediately with a
    # run_id; the app then polls exec_poll a few times a second (over SSE) to stream
    # partial stdout into the cell, and can exec_stop to interrupt a runaway loop.
    # All three degrade gracefully (like exec/complete) so a dead kernel never
    # blows up the caller — the UI just falls back to a readable error.
    def exec_start(self, dialog: str, msg_id: str) -> str | None:
        m = self._find(dialog, msg_id)
        code = m.content if m is not None else ""
        try:
            r = self._post("/exec_start", {"dialog": dialog, "code": code})
        except (urllib.error.URLError, TimeoutError, OSError):
            return None
        if r.get("busy"):
            raise KernelBusy(dialog)
        return r.get("run_id")

    def exec_poll(self, dialog: str, run_id: str) -> dict:
        from urllib.parse import quote
        try:
            return self._get(f"/exec_poll?dialog={quote(dialog)}&run_id={quote(run_id)}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # The run itself may well be going on (a tunnel that dropped for a moment):
            # the caller decides how long to keep asking.
            return {"output": f"[kernel error: {e}]", "done": True, "rich": [],
                    "error": str(e), "interrupted": False, "unreachable": True}

    def exec_stop(self, dialog: str, run_id: str) -> dict:
        try:
            return self._post("/exec_stop", {"dialog": dialog, "run_id": run_id})
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return {"ok": False, "error": str(e)}

    def exec(self, dialog: str, msg_id: str) -> Msg:
        m = self._find(dialog, msg_id)
        if m is None:
            raise KeyError(msg_id)
        source = m.content
        if m.msg_type == "code":
            try:
                r = self._post("/exec", {"dialog": dialog, "code": source})
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                # Kernel unreachable/timed out: degrade to a readable error in the
                # cell rather than blowing up the caller (mirrors the best-effort
                # try/except that add_syspath/eval_exprs/complete/rename already use).
                r = {"output": f"[kernel error: {e}]"}
            # rich: plots/images/dataframes from the kernel
            return self.store_result(dialog, msg_id, source, r.get("output", ""),
                                     r.get("rich", [])) or m
        elif m.msg_type == "prompt":
            # Give the AI the notebook so far (cells above this one) as context,
            # the way a real SolveIt dialog does.
            context = build_context(self._dialogs.get(dialog, []), upto_id=msg_id)
            try:
                r = self._post("/prompt", {"dialog": dialog, "content": source,
                                           "model": m.model or _fallback_model(),
                                           "context": context, "mode": m.ai_mode})
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if m.output:                 # a failed re-ask keeps the earlier answer
                    return m
                r = {"output": f"_[no answer: the kernel server did not respond ({e})]_"}
            return self.store_result(dialog, msg_id, source, r["output"]) or m
        return m

    def reset(self, dialog: str) -> bool:
        """Restart the kernel for `dialog`: drop its server-side namespace via the
        kernel's /reset endpoint so the next run starts clean. Best-effort — a dead
        kernel just yields False rather than blowing up the caller."""
        try:
            r = self._post("/reset", {"dialog": dialog})
            return bool(r.get("ok"))
        except Exception:  # noqa: BLE001 — never break the UI over a restart
            return False

    def add_syspath(self, path: str) -> bool:
        """Put `path` on the kernel's sys.path so a built library there becomes
        importable from any dialog. Best-effort; returns whether it took."""
        try:
            r = self._post("/syspath", {"path": path})
            return bool(r.get("ok"))
        except Exception:  # noqa: BLE001 — never break the UI over this
            return False

    def eval_exprs(self, dialog: str, content: str) -> tuple[str, list]:
        """Resolve $`expr` injections in a prompt against the kernel's live
        namespace (the app process can't reach it directly — it lives in the
        kernel server). Best-effort: on any failure the prompt is sent as-is."""
        try:
            r = self._post("/eval", {"dialog": dialog, "content": content})
            return r.get("content", content), r.get("warnings", [])
        except Exception:  # noqa: BLE001 — injection must never break a prompt
            return content, []

    def complete(self, dialog: str, code: str, line: int, col: int) -> list:
        """Code completions at (line, col) from the kernel's live namespace.
        Best-effort: any failure yields no completions rather than an error."""
        try:
            r = self._post("/complete", {"dialog": dialog, "code": code,
                                         "line": line, "col": col})
            return r.get("completions", [])
        except Exception:  # noqa: BLE001 — completion must never break typing
            return []

    def rename(self, old: str, new: str) -> None:
        # Move the message list; also re-key the server-side kernel namespace
        # so executed variables survive the rename.
        super().rename(old, new)             # also persists (base rename calls _save)
        try:
            self._post("/rename", {"old": old, "new": new})
        except Exception:  # noqa: BLE001 — namespace move is best-effort
            pass


def connect(target: Target) -> tuple[object, str | None]:
    """Return (backend, error). Falls back to MockBackend, reporting why."""
    try:
        from .doctor import check_test_route
        ok, _, detail = check_test_route(target)
        if not ok:
            return MockBackend(), detail
        if target.backend == "kernel":
            return HttpKernelBackend(target), None
        return LiveBackend(target), None
    except ImportError:
        return MockBackend(), "solveit_client not installed (uv sync --inexact --extra solveit)"
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        # Expected "server down / unreachable" shape → degrade to the mock quietly.
        return MockBackend(), str(e)
    except Exception as e:  # noqa: BLE001 — an *unexpected* error (e.g. a bug in a
        # backend __init__) shouldn't masquerade as a plain connection issue. Still
        # degrade so the UI stays usable, but name the type so it's diagnosable
        # (and dump it under DANDELION_DEBUG) instead of looking like "server down".
        _dbg(f"connect() unexpected {type(e).__name__}: {e}")
        return MockBackend(), f"{type(e).__name__}: {e}"
