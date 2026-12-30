"""Direct APIs + explicit mounts. Reuses Cleaner graph, policy and journals.
No host commands, producer fencing, Docker introspection or database copies.
"""

import copy
import http.client
import http.cookiejar
import json
import math
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cleaner"))
import cleaner as engine
from configuration import Block, absolute, inside, secret


def _engine_abs(value):
    try:
        return absolute(value)
    except Block as error:
        raise engine.Block(str(error)) from None


def _engine_secret(filename):
    try:
        return secret(filename)
    except Block as error:
        raise engine.Block(str(error)) from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTP:
    def __init__(self):
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
            urllib.request.HTTPCookieProcessor(self.cookies),
        )
        self.last_status = None

    def request(self, url, headers=None, data=None):
        payload = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Connection": "close",
                **(
                    {"Content-Type": "application/x-www-form-urlencoded"}
                    if data is not None
                    else {}
                ),
                **(headers or {}),
            },
        )
        with self.opener.open(req, timeout=20) as response:
            self.last_status = response.status
            raw = response.read(64_000_001)
            engine.check(len(raw) <= 64_000_000, "API_RESPONSE_LIMIT")
            return raw


class Backend(engine.Tower):
    def __init__(self, config):
        self.config = config
        self.c = {**config["cleaner"], "native_roots": config["native_roots"]}
        self.home = Path(config["state"]) / "pim"
        self.state = Path(config["state"]) / "cleaner"
        self.pc = {
            **copy.deepcopy(config["pins"]),
            "downloadsHostRoot": config["pins"]["downloadsRoot"],
            "guardRoots": [str(self.home / app / "state/guards") for app in config["arr"]],
        }
        for store in self.pc["stores"]:
            store["hostRoot"] = store["root"]
        self.qname = "qbittorrent"
        self.deadline = None
        self.http = HTTP()
        self.logged_in = False
        self.requests = 0

    def docker(self, *args, **kwargs):
        raise engine.Block("HOST_OPERATIONS_FORBIDDEN")

    def login(self):
        conn = self.config["qbit"]
        password = _engine_secret(conn["secretFile"])
        try:
            result = self.http.request(
                conn["base"].rstrip("/") + "/api/v2/auth/login",
                headers={"Referer": conn["base"]},
                data={"username": conn["username"], "password": password},
            )
        except (OSError, ValueError, http.client.HTTPException, Block, engine.Block):
            raise engine.Block("QBIT_AUTH_FAILED") from None
        body = result.strip()
        status = self.http.last_status
        has_sid = any(
            re.fullmatch(r"SID|QBT_SID_\d+", cookie.name) and bool(cookie.value)
            for cookie in self.http.cookies
        )
        engine.check(
            has_sid and ((status == 200 and body == b"Ok.") or (status == 204 and body == b"")),
            "QBIT_AUTH_FAILED",
        )
        self.logged_in = True

    def q(self, endpoint, data=None, binary=False):
        name = endpoint.split("?")[0]
        engine.check(
            name
            in (
                "torrents/info",
                "torrents/files",
                "torrents/properties",
                "torrents/export",
                "torrents/stop",
                "torrents/start",
                "torrents/delete",
            ),
            "API_ENDPOINT",
        )
        if data is not None:
            engine.check(
                name in ("torrents/stop", "torrents/start", "torrents/delete")
                and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", data.get("hashes", "")),
                "API_MUTATION",
            )
            engine.check(
                set(data) == ({"hashes", "deleteFiles"} if name.endswith("delete") else {"hashes"}),
                "API_FIELDS",
            )
            if name.endswith("delete"):
                engine.check(data["deleteFiles"] == "false", "API_DELETE_FILES")
        else:
            engine.check(
                name not in ("torrents/stop", "torrents/start", "torrents/delete"), "API_METHOD"
            )
        if not self.logged_in:
            self.login()
        for attempt in range(3 if data is None else 1):
            self.timecheck()
            try:
                self.requests += 1
                raw = self.http.request(
                    self.config["qbit"]["base"].rstrip("/") + "/api/v2/" + endpoint,
                    {"Referer": self.config["qbit"]["base"]},
                    data,
                )
                return raw if binary else (None if data is not None else json.loads(raw))
            except (OSError, ValueError, http.client.HTTPException, Block, engine.Block) as error:
                if data is not None:
                    raise engine.Block("MUTATION_RESPONSE_UNCERTAIN") from None
                if isinstance(error, urllib.error.HTTPError) and error.code == 403:
                    self.logged_in = False
                    self.login()
                if attempt == 2:
                    raise engine.Block("API_READ_FAILED") from None
                time.sleep(0.2 * (attempt + 1))

    def arr(self, app, endpoint):
        conn = self.config["arr"][app]
        api_key = _engine_secret(conn["secretFile"])
        for attempt in range(3):
            self.timecheck()
            try:
                self.requests += 1
                return json.loads(
                    self.http.request(
                        conn["base"].rstrip("/") + "/api/v3/" + endpoint,
                        {"X-Api-Key": api_key},
                    )
                )
            except (OSError, ValueError, http.client.HTTPException, Block, engine.Block):
                if attempt == 2:
                    raise engine.Block("ARR_READ_FAILED") from None
                time.sleep(0.2 * (attempt + 1))

    def maps(self, name):
        return self.config["mappings"][name]

    def topology(self):
        pc = self.pc
        yield pc["downloadsRoot"], pc["downloadBackends"]
        for store in pc["stores"]:
            yield store["mediaRoot"], [b["mediaRoot"] for b in store["backends"]]
            yield store["root"], [b["pinRoot"] for b in store["backends"]]

    def native(self, p):
        _engine_abs(p)
        matches = [(root, physical) for root, physical in self.topology() if inside(p, root)]
        if matches:
            longest = max(len(r) for r, _ in matches)
            matches = [(r, ps) for r, ps in matches if len(r) == longest]
            engine.check(len(matches) == 1, "AMBIGUOUS_NATIVE_MAPPING")
            root, physical = matches[0]
            candidates = [
                r + p[len(root) :] for r in physical if os.path.lexists(r + p[len(root) :])
            ]
            engine.check(len(candidates) == 1, "NATIVE_LOCATION_MISSING_OR_DUPLICATED")
            return candidates[0]
        engine.check(any(inside(p, r) for r in self.config["native_roots"]), "OUTSIDE_NATIVE_ROOTS")
        return p

    def torrents(self):
        ts = super().torrents()
        for t in ts:
            engine.check(
                "category" in t
                and type(t["category"]) is str
                and "tags" in t
                and type(t["tags"]) is str,
                "TORRENT_METADATA_INVALID",
            )
            if "content_path" in t and t["content_path"] is not None:
                engine.check(type(t["content_path"]) is str, "TORRENT_METADATA_INVALID")
            for k in ("size", "total_size"):
                if k in t and t[k] is not None:
                    engine.check(type(t[k]) is int and t[k] >= 0, "TORRENT_METADATA_INVALID")
            for f in t["files"]:
                if "index" in f and f["index"] is not None:
                    engine.check(
                        type(f["index"]) is int and f["index"] >= 0, "TORRENT_METADATA_INVALID"
                    )
                if "priority" in f and f["priority"] is not None:
                    engine.check(type(f["priority"]) is int, "TORRENT_METADATA_INVALID")
                if "progress" in f and f["progress"] is not None:
                    engine.check(
                        type(f["progress"]) in (int, float) and math.isfinite(f["progress"]),
                        "TORRENT_METADATA_INVALID",
                    )
        return ts

    def immediate_target(self, link_path, raw, maps):
        if raw.startswith("/"):
            target = self.translate(raw, maps) if any(inside(raw, r) for r, _ in maps) else raw
        else:
            target = str(Path(link_path).parent / raw)
        _engine_abs(target)
        return self.native(target)

    def resolve(self, p, maps):
        # Resolve each component with the configured namespace mappings. Never let
        # the OS follow an unchecked intermediate symlink outside the roots.
        seen = set()
        for _ in range(40):
            p = self.native(p)
            engine.check(p not in seen, "SYMLINK_CYCLE")
            seen.add(p)
            cur = Path("/")
            parts = Path(p).parts
            for i, part in enumerate(parts[1:], 1):
                cur /= part
                if cur.is_symlink():
                    raw = os.readlink(cur)
                    if raw.startswith("/"):
                        target = (
                            self.translate(raw, maps)
                            if any(inside(raw, r) for r, _ in maps)
                            else raw
                        )
                    else:
                        target = str(cur.parent / raw)
                    _engine_abs(target)
                    p = str(Path(target).joinpath(*parts[i + 1 :]))
                    break
            else:
                engine.check(stat.S_ISREG(os.lstat(p).st_mode), "NOT_REGULAR")
                return p
        raise engine.Block("SYMLINK_DEPTH")

    def scan_roots(self):
        roots = []
        for logical, physical in self.topology():
            for root in physical:
                anchor = [n for n in self.config["native_roots"] if inside(root, n)]
                engine.check(len(anchor) == 1, "SCAN_BACKEND_OUTSIDE_NATIVE_ROOT")
                # Every advertised disk/pool must actually be mounted. An empty
                # share subdirectory may not exist yet; scan it when it appears.
                device_root = anchor[0]
                engine.check(
                    Path(device_root).is_dir()
                    and (not device_root.startswith("/storage/") or os.path.ismount(device_root)),
                    "NATIVE_DISK_NOT_MOUNTED",
                )
                if not os.path.lexists(root):
                    continue
                engine.check(
                    Path(root).is_dir() and str(Path(root).resolve()) == root,
                    "SCAN_ROOT_UNAVAILABLE_OR_ALIAS",
                )
                roots.append((root, logical))
        for root, _ in roots:
            engine.check(
                sum(inside(root, r) or inside(r, root) for r, _ in roots) == 1, "SCAN_ROOT_OVERLAP"
            )
        return roots

    def alias_role(self, logical_root, name):
        if logical_root == self.pc["downloadsRoot"]:
            return "download"
        if logical_root in {s["root"] for s in self.pc["stores"]} and re.fullmatch(
            r"\.pim-seed-[a-f0-9]{24}\.keep", name
        ):
            return "pin"
        return "media"

    def download_roots(self):
        return self.pc["downloadBackends"]

    def missing_target(self, raw):
        # Do not classify a missing pin/link as harmless unless its namespace
        # belongs to an explicitly configured logical or native root.
        if not isinstance(raw, str) or not raw.startswith("/"):
            return None
        try:
            absolute(raw)
        except Exception:
            return None
        if any(inside(raw, logical) for logical, _ in self.topology()) or any(
            inside(raw, root) for root in self.config["native_roots"]
        ):
            return raw
        return None

    def missing_native_candidates(self, target):
        # An absent logical path must be absent on *every* declared backend.
        target = self.missing_target(target)
        if target is None:
            return []
        matches = [
            (logical, roots) for logical, roots in self.topology() if inside(target, logical)
        ]
        if matches:
            longest = max(len(logical) for logical, _ in matches)
            selected = [(logical, roots) for logical, roots in matches if len(logical) == longest]
            engine.check(len(selected) == 1, "AMBIGUOUS_MISSING_TARGET")
            logical, roots = selected[0]
            candidates = [root + target[len(logical) :] for root in roots]
            engine.check(len(candidates) == len(set(candidates)), "DUPLICATE_MISSING_BACKEND")
            return candidates
        return [target]

    @staticmethod
    def records(rows):
        engine.check(isinstance(rows, list) and len(rows) <= 100000, "ARR_RESPONSE_LIMIT")
        ids = set()
        for row in rows:
            engine.check(
                isinstance(row, dict)
                and type(row.get("id")) is int
                and row["id"] > 0
                and row["id"] not in ids,
                "ARR_DUPLICATE_OR_INVALID_ID",
            )
            ids.add(row["id"])
        return rows

    def databases(self):
        # Same canonical observation as the old SQLite reader, now from Arr APIs.
        out = {"radarr": [], "sonarr": []}
        for m in self.records(self.arr("radarr", "movie")):
            if not m.get("hasFile"):
                continue
            f = m.get("movieFile")
            engine.check(isinstance(f, dict) and type(f.get("id")) is int, "ARR_FILE_MISSING")
            movie_path = f.get("path")
            if isinstance(movie_path, str) and movie_path:
                p = movie_path
            else:
                engine.check(
                    isinstance(m.get("path"), str)
                    and bool(m["path"])
                    and isinstance(f.get("relativePath"), str)
                    and bool(f["relativePath"]),
                    "ARR_FILE_PATH_MISSING",
                )
                p = str(Path(m["path"]) / f["relativePath"])
            out["radarr"].append(
                {
                    "entity": m["id"],
                    "file": f["id"],
                    "path": self.translate(p, self.maps("radarr")),
                    "size": f.get("size"),
                }
            )
        for s in self.records(self.arr("sonarr", "series")):
            files = {
                f["id"]: f
                for f in self.records(self.arr("sonarr", "episodefile?seriesId=" + str(s["id"])))
            }
            used = set()
            for e in self.records(self.arr("sonarr", "episode?seriesId=" + str(s["id"]))):
                fid = e.get("episodeFileId", 0)
                if not fid:
                    engine.check(not e.get("hasFile"), "ARR_EPISODE_FILE_MISSING")
                    continue
                engine.check(
                    fid in files and e.get("seriesId") == s["id"], "ARR_INCONSISTENT_EPISODE"
                )
                f = files[fid]
                used.add(fid)
                engine.check(f.get("seriesId") == s["id"], "ARR_FILE_SERIES_MISMATCH")
                engine.check(
                    isinstance(f.get("path"), str) and bool(f["path"]), "ARR_FILE_PATH_MISSING"
                )
                out["sonarr"].append(
                    {
                        "entity": e["id"],
                        "file": fid,
                        "path": self.translate(f["path"], self.maps("sonarr")),
                        "size": f.get("size"),
                    }
                )
            engine.check(used == set(files), "ARR_UNREFERENCED_FILE")
        for rows in out.values():
            engine.check(len({r["entity"] for r in rows}) == len(rows), "ARR_DUPLICATE_ENTITY")
            for r in rows:
                engine.check(type(r["size"]) is int and r["size"] > 0, "ARR_FILE_SIZE")
            rows.sort(key=lambda r: r["entity"])
        return out, {app: self.maps(app) for app in out}

    def scan(self):
        before, _ = self.databases()
        value = super().scan()
        after, _ = self.databases()
        engine.check(before == value["db"] == after, "ARR_OBSERVATION_RACE")
        return value
