#!/usr/bin/env python3
"""Build and check the KiCad Plugin and Content Manager (PCM) package.

    python3 pcm/build.py                         # check, then write dist/
    python3 pcm/build.py --download-url URL      # also fill in the URL for submission
    python3 pcm/build.py --check                 # check only

Inputs, all in pcm/:
  metadata.json  package metadata (https://go.kicad.org/pcm/schemas/v2); the first entry of
                 "versions" is the one being built
  icon.png       64x64 icon shown in the PCM dialog
  files.txt      what goes under plugins/ in the archive: one glob per line, relative to the
                 repository root; "!glob" excludes; "# version: path" names the file whose
                 __version__ must match the metadata

Outputs, in dist/:
  <identifier>-<version>-pcm.zip      the archive (metadata.json, plugins/, resources/icon.png)
  packages/<identifier>/              metadata.json (with download_sha256, download_size,
                                      install_size and download_url) and icon.png, ready to
                                      copy into https://gitlab.com/kicad/addons/metadata

The checks follow the official rules: https://dev-docs.kicad.org/en/addons/ and the PCM and
IPC plugin JSON schemas. Standard library only.
"""

import argparse
import copy
import hashlib
import json
import re
import struct
import sys
import zipfile
from pathlib import Path

PCM = Path(__file__).resolve().parent
ROOT = PCM.parent
DIST = ROOT / "dist"

SCHEMA_V2 = "https://go.kicad.org/pcm/schemas/v2"
ID_RE = re.compile(r"^[a-zA-Z][-a-zA-Z0-9.]{0,98}[a-zA-Z0-9]$")
KEY_RE = re.compile(r"^[a-zA-Z][-a-zA-Z0-9 ]{0,48}[a-zA-Z0-9]$")
CONTACT_KEY_RE = re.compile(r"^[a-z][-a-z0-9 ]{0,48}[a-z0-9]$")
SLUG_RE = re.compile(r"^[a-z][-a-z0-9]{0,48}[a-z0-9]$")
VERSION_RE = re.compile(r"^\d{1,4}(\.\d{1,4}(\.\d{1,6})?)?$")
KICAD_VERSION_RE = re.compile(r"^\d{1,2}(\.\d{1,2}(\.\d{1,2})?)?$")
URL_RE = re.compile(r"^https?://[^\s/$.?#].[^\s]*$")
STATUS = {"stable", "testing", "development", "deprecated"}
PLATFORMS = {"windows", "macos", "linux"}
RUNTIMES = {"swig", "ipc"}
# IPC plugin.json (https://go.kicad.org/api/schemas/v1)
IPC_ID_RE = re.compile(r"^[a-zA-Z][-_a-zA-Z0-9.]{0,98}[a-zA-Z0-9]$")
IPC_ACTION_ID_RE = re.compile(r"^[a-zA-Z][-_a-zA-Z0-9.]{0,48}[a-zA-Z0-9]$")
IPC_SCOPES = {"pcb", "schematic", "footprint", "symbol", "project_manager", "footprint_wizard"}
# no compiled or binary code in a package
FORBIDDEN = {".pyc", ".pyo", ".so", ".dll", ".dylib", ".exe", ".pyd", ".o", ".a"}
FIXED_TIME = (1980, 1, 1, 0, 0, 0)     # reproducible archives


class Problems(list):
    def check(self, ok, msg):
        if not ok:
            self.append(msg)


def png_size(path):
    data = path.read_bytes()[:24]
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def check_text(p, obj, key, limit, required=True):
    v = obj.get(key)
    if v is None:
        p.check(not required, f"{key}: required")
        return
    p.check(isinstance(v, str) and v.strip(), f"{key}: must be a non-empty string")
    p.check(len(v) <= limit, f"{key}: {len(v)} characters, at most {limit}")


def check_contact(p, c, where):
    if not isinstance(c, dict):
        p.append(f"{where}: must be an object")
        return
    check_text(p, c, "name", 500)
    contact = c.get("contact")
    p.check(isinstance(contact, dict), f"{where}.contact: required (an object, e.g. {{\"web\": URL}})")
    for k, v in (contact or {}).items():
        p.check(CONTACT_KEY_RE.match(k), f"{where}.contact: bad key {k!r}")
        p.check(isinstance(v, str) and len(v) <= 500, f"{where}.contact.{k}: string of at most 500")


def check_metadata(meta):
    p = Problems()
    p.check(meta.get("$schema") == SCHEMA_V2, f"$schema: should be {SCHEMA_V2}")
    for key in ("name", "description", "description_full", "identifier", "type", "author",
                "license", "resources", "versions"):
        p.check(key in meta, f"{key}: required")
    check_text(p, meta, "name", 200)
    # the schema allows 500, the addons page 150: keep to the stricter one
    check_text(p, meta, "description", 150)
    check_text(p, meta, "description_full", 5000)
    ident = meta.get("identifier", "")
    p.check(ID_RE.match(ident), f"identifier: {ident!r} does not match {ID_RE.pattern}")
    p.check(ident.startswith(("com.github.", "com.gitlab.", "org.", "com.", "io.", "net.")),
            "identifier: must be reverse-DNS, e.g. com.github.user.package")
    p.check(meta.get("type") == "plugin", "type: this script builds plugin packages")
    check_contact(p, meta.get("author"), "author")
    if "maintainer" in meta:
        check_contact(p, meta["maintainer"], "maintainer")
    check_text(p, meta, "license", 1000)
    res = meta.get("resources", {})
    p.check(isinstance(res, dict), "resources: must be an object")
    for k, v in (res or {}).items():
        p.check(KEY_RE.match(k), f"resources: bad key {k!r}")
        p.check(isinstance(v, str) and len(v) <= 500, f"resources.{k}: string of at most 500")
    if "category" in meta:
        p.check(SLUG_RE.match(meta["category"]), f"category: does not match {SLUG_RE.pattern}")
    tags = meta.get("tags", [])
    p.check(len(set(tags)) == len(tags), "tags: must be unique")
    for t in tags:
        p.check(SLUG_RE.match(t), f"tags: {t!r} does not match {SLUG_RE.pattern}")
    versions = meta.get("versions") or []
    p.check(versions, "versions: at least one entry")
    seen = set()
    for i, v in enumerate(versions):
        w = f"versions[{i}]"
        p.check(VERSION_RE.match(v.get("version", "")), f"{w}.version: {v.get('version')!r} is not N[.N[.N]]")
        p.check(v.get("version") not in seen, f"{w}.version: duplicate")
        seen.add(v.get("version"))
        p.check(v.get("status") in STATUS, f"{w}.status: one of {sorted(STATUS)}")
        p.check(KICAD_VERSION_RE.match(v.get("kicad_version", "")), f"{w}.kicad_version: required, e.g. 9.0")
        if "kicad_version_max" in v:
            p.check(KICAD_VERSION_RE.match(v["kicad_version_max"]), f"{w}.kicad_version_max: e.g. 10.0")
        for plat in v.get("platforms", []):
            p.check(plat in PLATFORMS, f"{w}.platforms: {plat!r} not one of {sorted(PLATFORMS)}")
        if "runtime" in v:
            p.check(v["runtime"] in RUNTIMES, f"{w}.runtime: one of {sorted(RUNTIMES)}")
        if "download_url" in v:
            p.check(URL_RE.match(v["download_url"]), f"{w}.download_url: must be a public http(s) URL")
    return p


def check_plugin_json(path):
    p = Problems()
    try:
        pj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return Problems([f"plugin.json: {e}"])
    for key in ("identifier", "name", "description", "runtime", "actions"):
        p.check(key in pj, f"plugin.json: {key} required")
    p.check(IPC_ID_RE.match(pj.get("identifier", "")), "plugin.json: bad identifier")
    p.check(len(pj.get("name", "")) <= 200, "plugin.json: name longer than 200")
    p.check(len(pj.get("description", "")) <= 500, "plugin.json: description longer than 500")
    p.check(pj.get("runtime", {}).get("type") in ("python", "exec"), "plugin.json: runtime.type python|exec")
    ids = set()
    for i, a in enumerate(pj.get("actions", [])):
        w = f"plugin.json actions[{i}]"
        for key in ("identifier", "name", "description", "entrypoint"):
            p.check(key in a, f"{w}: {key} required")
        p.check(IPC_ACTION_ID_RE.match(a.get("identifier", "")), f"{w}: bad identifier")
        p.check(a.get("identifier") not in ids, f"{w}: identifier not unique")
        ids.add(a.get("identifier"))
        for s in a.get("scopes", []):
            p.check(s in IPC_SCOPES, f"{w}: scope {s!r} not one of {sorted(IPC_SCOPES)}")
        p.check((path.parent / a.get("entrypoint", "")).is_file(), f"{w}: entrypoint not found")
        for key in ("icons-light", "icons-dark"):
            for icon in a.get(key, []):
                p.check(icon.endswith(".png") and (path.parent / icon).is_file(),
                        f"{w}: {key} {icon} missing")
    return p


def read_files_txt():
    patterns, excludes, version_file = [], [], None
    for line in (PCM / "files.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("# version:"):
            version_file = line.split(":", 1)[1].strip()
        elif not line or line.startswith("#"):
            continue
        elif line.startswith("!"):
            excludes.append(line[1:])
        else:
            patterns.append(line)
    return patterns, excludes, version_file


def collect(patterns, excludes):
    files = set()
    for pat in patterns:
        hits = [ROOT / pat] if (ROOT / pat).is_file() else list(ROOT.glob(pat))
        if not hits:
            raise SystemExit(f"files.txt: {pat!r} matches nothing")
        for h in hits:
            for f in ([h] if h.is_file() else h.rglob("*")):
                if f.is_file():
                    files.add(f.relative_to(ROOT))
    def skip(f):
        return "__pycache__" in f.parts or any(
            f.match(x) or f.as_posix().startswith(x.rstrip("/") + "/") for x in excludes)
    return sorted(f for f in files if not skip(f))


def code_version(rel):
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', (ROOT / rel).read_text(encoding="utf-8"), re.M)
    return m[1] if m else None


def write_zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name, data in entries:
            info = zipfile.ZipInfo(name, FIXED_TIME)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--download-url", help="public URL the archive will be downloaded from")
    ap.add_argument("--check", action="store_true", help="check only, write nothing")
    args = ap.parse_args()

    meta = json.loads((PCM / "metadata.json").read_text(encoding="utf-8"))
    problems = check_metadata(meta)
    current = meta["versions"][0]
    runtime = current.get("runtime", "swig")

    icon = PCM / "icon.png"
    problems.check(icon.is_file() and png_size(icon) == (64, 64), "pcm/icon.png: must be a 64x64 PNG")

    patterns, excludes, version_file = read_files_txt()
    files = collect(patterns, excludes)
    names = {f.as_posix() for f in files}
    if version_file:
        cv = code_version(version_file)
        problems.check(cv == current["version"],
                       f"version: metadata says {current['version']}, {version_file} says {cv}")
    if runtime == "ipc":
        problems.check("plugin.json" in names, "runtime ipc: plugin.json must be at the top of plugins/")
        if "plugin.json" in names:
            problems.extend(check_plugin_json(ROOT / "plugin.json"))
            pj = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
            problems.check(pj.get("identifier") == meta["identifier"],
                           "plugin.json identifier should equal the package identifier")
        # an __init__.py next to plugin.json would also be loaded as a SWIG action plugin
        problems.check("__init__.py" not in names, "runtime ipc: no __init__.py at the top of plugins/")
    else:
        problems.check("__init__.py" in names, "runtime swig: plugins/__init__.py is required")
    for f in files:
        problems.check(f.suffix.lower() not in FORBIDDEN, f"{f}: compiled/binary files are not allowed")
        if f.name.lower() in ("icon.png",) and f.parent == Path("."):
            size = png_size(ROOT / f)
            problems.check(size == (24, 24), f"{f}: toolbar icon should be 24x24, is {size}")
    problems.check(any(n.upper().startswith(("LICENSE", "COPYING")) for n in names),
                   "a LICENSE file must be in the package")

    if problems:
        print("PCM package check failed:", *(f"  - {m}" for m in problems), sep="\n", file=sys.stderr)
        return 1
    print(f"ok: {meta['identifier']} {current['version']} ({runtime}), {len(files)} files")
    if args.check:
        return 0

    # the archive's own metadata: this version only, no download_* fields (it cannot hold its own hash)
    inner = copy.deepcopy(meta)
    inner["versions"] = [{k: v for k, v in current.items() if not k.startswith("download_")}]
    entries = [("metadata.json", (json.dumps(inner, indent=4, ensure_ascii=False) + "\n").encode()),
               ("resources/icon.png", icon.read_bytes())]
    entries += [(f"plugins/{f.as_posix()}", (ROOT / f).read_bytes()) for f in files]
    DIST.mkdir(exist_ok=True)
    archive = DIST / f"{meta['identifier']}-{current['version']}-pcm.zip"
    write_zip(archive, entries)

    data = archive.read_bytes()
    current.update({"download_sha256": hashlib.sha256(data).hexdigest(), "download_size": len(data),
                    "install_size": sum(len(d) for _, d in entries)})
    if args.download_url:
        current["download_url"] = args.download_url
    sub = DIST / "packages" / meta["identifier"]
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "metadata.json").write_text(json.dumps(meta, indent=4, ensure_ascii=False) + "\n",
                                       encoding="utf-8")
    (sub / "icon.png").write_bytes(icon.read_bytes())
    print(f"wrote {archive.relative_to(ROOT)} ({len(data)} bytes, sha256 {current['download_sha256']})")
    print(f"wrote {sub.relative_to(ROOT)}/ for https://gitlab.com/kicad/addons/metadata")
    if not args.download_url:
        print("note: no --download-url given; the submission needs a public download_url", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
