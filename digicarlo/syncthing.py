"""Asking Syncthing how the library is getting to the phone.

Syncthing answers on a small web service on this machine, and its key is in
its config file, which only the user it runs as can read -- the same user
DigiCarlo runs as. From that DigiCarlo finds the Syncthing folder the library
is in, which devices share it, whether each is connected, and how much of the
folder each still needs. After putting pictures in the library it asks
Syncthing to look at the folder straight away, so they go now rather than at
its next scheduled scan.

The phone may not share the folder with this machine at all, but with another
that passes it on. Then the `relay` setting names that machine as ssh knows
it, and it is asked too: this file is run there, so its Syncthing's key never
leaves it.

Nothing here changes Syncthing's settings.
"""

import datetime
import json
import os
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

# Where Syncthing keeps its config, most specific first: SyncThingy (a
# Flatpak), then Syncthing's own locations, old and new, and the snap.
CONFIGS = [
    "~/.var/app/com.github.zocker_160.SyncThingy/.local/state/syncthing/config.xml",
    "~/.local/state/syncthing/config.xml",
    "~/.config/syncthing/config.xml",
    "~/snap/syncthing/common/.config/syncthing/config.xml",
]
TIMEOUT = 5
RELAY_TIMEOUT = 25


class SyncthingError(RuntimeError):
    pass


class Config:
    def __init__(self, path):
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as exc:
            raise SyncthingError("cannot read %s: %s" % (path, exc))
        gui = root.find("gui")
        if gui is None or not gui.findtext("apikey"):
            raise SyncthingError("%s has no GUI address or API key" % path)
        self.path = path
        self.key = gui.findtext("apikey").strip()
        address = (gui.findtext("address") or "127.0.0.1:8384").strip()
        host, _, port = address.rpartition(":")
        if host in ("", "0.0.0.0", "[::]", "::"):
            host = "127.0.0.1"
        tls = (gui.get("tls") or "").lower() == "true"
        self.url = "%s://%s:%s" % ("https" if tls else "http", host, port)
        self.devices = {d.get("id"): d.get("name") or d.get("id")[:7]
                        for d in root.findall("device")}
        self.folders = []
        for f in root.findall("folder"):
            self.folders.append({
                "id": f.get("id"),
                "label": f.get("label") or f.get("id"),
                "path": os.path.abspath(os.path.expanduser(f.get("path") or "")),
                "devices": [d.get("id") for d in f.findall("device")],
            })

    def folder_for(self, path):
        """The shared folder holding `path`, the deepest if they nest."""
        path = os.path.abspath(os.path.expanduser(path))
        best = None
        for f in self.folders:
            if path == f["path"] or path.startswith(f["path"].rstrip(os.sep) + os.sep):
                if best is None or len(f["path"]) > len(best["path"]):
                    best = f
        return best


def find_config(candidates=None):
    for c in candidates or CONFIGS:
        path = os.path.expanduser(c)
        if os.path.isfile(path):
            return Config(path)
    return None


class Client:
    def __init__(self, config):
        self.config = config
        self._ctx = None
        if config.url.startswith("https:"):
            # Syncthing's GUI certificate is self-signed, and this only ever
            # talks to this machine.
            self._ctx = ssl.create_default_context()
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE

    def _call(self, method, path, params):
        url = self.config.url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method,
                                     headers={"X-API-Key": self.config.key})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT, context=self._ctx) as r:
                body = r.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            raise SyncthingError("Syncthing said %s to %s" % (exc.code, path))
        except (urllib.error.URLError, OSError) as exc:
            raise SyncthingError("Syncthing is not answering at %s (%s)"
                                 % (self.config.url, getattr(exc, "reason", exc)))
        return json.loads(body) if body.strip() else None

    def get(self, path, **params):
        return self._call("GET", path, params)

    def post(self, path, **params):
        return self._call("POST", path, params)


class Peer:
    def __init__(self, ident, name):
        self.id = ident
        self.name = name
        self.connected = False
        self.last_seen = None           # datetime, local time
        self.completion = None          # percent of the folder it has
        self.need_items = 0
        self.need_bytes = 0


class Status:
    def __init__(self):
        self.me = None                  # the device asked
        self.folder_id = None
        self.folder = None              # label
        self.path = None
        self.state = None               # idle, scanning, syncing...
        self.files = 0
        self.bytes = 0
        self.errors = 0
        self.peers = []


def _when(text):
    if not text or text.startswith("1970"):
        return None
    try:
        dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone().replace(tzinfo=None)


def library_status(library, config=None, client=None):
    """How the Syncthing folder holding `library` stands; None when
    Syncthing is not set up here, or does not share the library."""
    config = config or find_config()
    if config is None:
        return None
    folder = config.folder_for(library)
    if folder is None:
        return None
    return folder_status(folder, config, client or Client(config))


def folder_status(folder, config, client):
    st = Status()
    st.folder_id, st.folder, st.path = folder["id"], folder["label"], folder["path"]
    st.me = me = client.get("/rest/system/status").get("myID")
    fs = client.get("/rest/db/status", folder=folder["id"]) or {}
    st.state = fs.get("state")
    st.files = int(fs.get("localFiles") or 0)
    st.bytes = int(fs.get("localBytes") or 0)
    st.errors = int(fs.get("errors") or 0) + int(fs.get("pullErrors") or 0)
    conns = (client.get("/rest/system/connections") or {}).get("connections", {})
    seen = client.get("/rest/stats/device") or {}
    for dev in folder["devices"]:
        if dev == me:
            continue
        peer = Peer(dev, config.devices.get(dev, dev[:7]))
        peer.connected = bool((conns.get(dev) or {}).get("connected"))
        peer.last_seen = _when((seen.get(dev) or {}).get("lastSeen"))
        comp = client.get("/rest/db/completion", folder=folder["id"], device=dev) or {}
        if "completion" in comp:
            peer.completion = float(comp["completion"])
        peer.need_items = int(comp.get("needItems") or 0)
        peer.need_bytes = int(comp.get("needBytes") or 0)
        st.peers.append(peer)
    return st


# What the relay runs after this file's own text.
_ON_RELAY = """
import sys
def _report(folder_id):
    config = find_config()
    folder = next((f for f in config.folders if f["id"] == folder_id), None) if config else None
    if folder is None:
        return {"error": "it does not share the folder"}
    try:
        st = folder_status(folder, config, Client(config))
    except SyncthingError as exc:
        return {"error": str(exc)}
    return {"me": st.me, "peers": [
        {"id": p.id, "name": p.name, "connected": p.connected,
         "last_seen": p.last_seen.astimezone().isoformat() if p.last_seen else None,
         "completion": p.completion, "need_items": p.need_items,
         "need_bytes": p.need_bytes} for p in st.peers]}
print(json.dumps(_report(%s)))
"""


def relay_status(host, st, run=subprocess.run):
    """What the machine `host` (an ssh name) says of the folder in `st`:
    (its own Peer in `st` or None, [the Peers it passes the folder on to]).
    Raises SyncthingError when it cannot be asked."""
    if not host or host.startswith("-"):
        raise SyncthingError("not a machine's name: %r" % host)
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        program = fh.read() + _ON_RELAY % ascii(st.folder_id)
    try:
        res = run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                   host, "python3 -I -"], input=program, capture_output=True,
                  text=True, timeout=RELAY_TIMEOUT)
        if res.returncode:
            raise SyncthingError("%s cannot be asked (%s)" % (
                host, (res.stderr.strip().splitlines() or ["no answer"])[-1]))
        said = json.loads(res.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError) as exc:
        raise SyncthingError("%s cannot be asked (%s)" % (host, exc))
    if said.get("error"):
        raise SyncthingError("%s: %s" % (host, said["error"]))
    itself = next((p for p in st.peers if p.id == said["me"]), None)
    known = {st.me} | {p.id for p in st.peers}
    onward = []
    for d in said["peers"]:
        if d["id"] in known:
            continue
        peer = Peer(d["id"], d["name"])
        peer.connected = d["connected"]
        peer.last_seen = _when(d["last_seen"])
        peer.completion = d["completion"]
        peer.need_items, peer.need_bytes = d["need_items"], d["need_bytes"]
        onward.append(peer)
    return itself, onward


def rescan(library, config=None, client=None):
    """Ask Syncthing to look at the library's folder now. Says whether it
    was asked: False when Syncthing does not share the library."""
    config = config or find_config()
    if config is None:
        return False
    folder = config.folder_for(library)
    if folder is None:
        return False
    (client or Client(config)).post("/rest/db/scan", folder=folder["id"])
    return True
