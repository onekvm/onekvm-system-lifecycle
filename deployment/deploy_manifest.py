"""Build and verify a deployment against one immutable NanoKVM image."""

import contextlib
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile


class Invalid(RuntimeError):
    pass


CORE = {"onekvm-core", "onekvm-cli"}
APPLICATIONS = CORE | {"onekvm-ui", "onekvm-machine-nanokvm", "onekvm-video-soph-mmf"}
METADATA = {"control", "preinst", "postinst", "prerm", "postrm", "md5sums", "conffiles"}
NAME = re.compile(r"[a-z0-9][a-z0-9+.-]*")
DIGEST = re.compile(r"[0-9a-f]{64}")
CHUNK = 128 * 1024


def encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    with path.open("rb") as stream:
        sha = hashlib.sha256()
        for block in iter(lambda: stream.read(CHUNK), b""):
            sha.update(block)
        return sha.hexdigest()


def object_at(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return {"link": os.readlink(path)}
    if stat.S_ISREG(info.st_mode):
        return {"sha256": file_digest(path), "mode": stat.S_IMODE(info.st_mode),
                "size": info.st_size}
    if stat.S_ISDIR(info.st_mode):
        return {"directory": True}
    return {"special": True}


def control(text):
    result = {}
    for line in text.splitlines():
        if line.startswith((" ", "\t")):
            continue
        key, separator, value = line.partition(":")
        if not separator or key in result:
            raise Invalid("invalid package control")
        result[key] = value.strip()
    return result


def database(path):
    result = {}
    for stanza in path.read_text().strip().split("\n\n"):
        if not stanza.strip():
            continue
        fields = control(stanza)
        name = fields.get("Package", "")
        if NAME.fullmatch(name) is None or name in result:
            raise Invalid(f"invalid package entry in {path}: {name}")
        result[name] = (fields, stanza)
    return result


def installed(fields):
    return fields.get("Status", "").split()[-1:] == ["installed"]


def image_database(root):
    return root / "usr/share/onekvm/opkg-baseline"


def identity(root):
    info = root / "usr/share/onekvm"
    releases = sorted(path.name for path in (root / "usr/lib/modules").iterdir() if path.is_dir())
    result = {"machine": (info / "machine").read_text().strip(),
              "build_id": (info / "build-id").read_text().strip(),
              "kernel_magic": (info / "kernel-magic").read_text().strip(),
              "kernel_release": releases[0] if len(releases) == 1 else "",
              "baseline_status_sha256": file_digest(image_database(root) / "status")}
    if (result["machine"] not in {"nanokvm", "onekvm-nanokvm"}
            or not result["build_id"] or not result["kernel_release"]
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", result["kernel_magic"])):
        raise Invalid("unsupported NanoKVM image identity")
    return result


def allowed_path(name):
    path = PurePosixPath(name)
    return (path.is_absolute() and path.root == "/" and str(path) == name
            and ".." not in path.parts and not any(c.isspace() for c in name))


def managed_path(name):
    return (name.startswith("/usr/") and not
            name.startswith(("/usr/local/", "/usr/lib/modules/", "/usr/share/onekvm/opkg-baseline/"))
            and name not in {"/usr/share/onekvm/build-id", "/usr/share/onekvm/kernel-magic",
                             "/usr/share/onekvm/machine", "/usr/bin/onekvm-deploy"}
            and not name.startswith("/usr/libexec/onekvm/deployment/"))


def package_paths(db, name):
    paths = (db / "info" / (name + ".list")).read_text().splitlines()
    result = set()
    for line in paths:
        if line.strip():
            path = line.split()[0].rstrip("/") or "/"
            if not allowed_path(path):
                raise Invalid(f"unsafe path in {name}.list: {path}")
            result.add(path)
    return result


def check_parents(root, relative):
    path = root
    for part in PurePosixPath(relative).parts[1:-1]:
        path = path / part
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise Invalid(f"non-directory parent: {path}")


def packages_for(base, languages):
    available = {name for name, (fields, _) in base.items() if installed(fields)}
    names = APPLICATIONS | set(languages if languages is not None else
                               [name for name in available if name.startswith("onekvm-l10n-")])
    if (not APPLICATIONS <= available or not names <= available
            or not all(name.startswith("onekvm-l10n-") for name in names - APPLICATIONS)):
        raise Invalid("application or installed language absent from the base image")
    return sorted(names)


@contextlib.contextmanager
def ar_members(path):
    """A stream kept within one ar member without loading the IPK into RAM."""
    with path.open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise Invalid(f"invalid IPK archive: {path.name}")
        members = {}
        size = path.stat().st_size
        while (header := stream.read(60)):
            if len(header) != 60 or header[58:60] != b"`\n":
                raise Invalid(f"truncated IPK archive: {path.name}")
            name = header[:16].decode("ascii").strip().rstrip("/")
            length = int(header[48:58])
            start = stream.tell()
            if name in members or length < 0 or start + length + length % 2 > size:
                raise Invalid(f"invalid IPK member: {name}")
            members[name] = (start, length)
            stream.seek(start + length + length % 2)
        yield stream, members


class MemberStream:
    def __init__(self, stream, start, length):
        self.stream, self.remaining = stream, length
        stream.seek(start)

    def read(self, amount):
        data = self.stream.read(min(amount, self.remaining))
        self.remaining -= len(data)
        return data


@contextlib.contextmanager
def tar_member(stream, members, prefix):
    names = [name for name in members if name.startswith(prefix + ".tar")]
    if len(names) != 1:
        raise Invalid(f"expected exactly one {prefix}.tar in IPK")
    with tarfile.open(fileobj=MemberStream(stream, *members[names[0]]), mode="r|*") as archive:
        yield archive


def read_ipk(path, objects=None, read_data=True):
    checksum = file_digest(path)
    with ar_members(path) as (stream, members):
        metadata = {}
        with tar_member(stream, members, "control") as archive:
            for item in archive:
                name = item.name.removeprefix("./")
                if name not in METADATA:
                    continue
                if not item.isfile() or item.size > 1024 * 1024 or name in metadata:
                    raise Invalid(f"invalid IPK metadata: {name}")
                metadata[name] = archive.extractfile(item).read().decode()
        fields = control(metadata.get("control", ""))
        for key in ("Package", "Version", "Architecture"):
            if not fields.get(key):
                raise Invalid(f"{path.name} is missing {key}")
        name = fields["Package"]
        if not NAME.fullmatch(name):
            raise Invalid(f"invalid package name: {name}")
        paths = {}
        if read_data:
            with tar_member(stream, members, "data") as archive:
                for item in archive:
                    relative = "/" + item.name.removeprefix("./").rstrip("/")
                    if not allowed_path(relative) or relative in paths:
                        raise Invalid(f"unsafe or duplicate IPK path: {relative}")
                    if item.isdir():
                        continue
                    if item.issym():
                        if not item.linkname or "\x00" in item.linkname:
                            raise Invalid(f"invalid link at {relative}")
                        paths[relative] = {"link": item.linkname}
                        continue
                    if not item.isfile() or item.mode & 0o7000 or item.uid or item.gid:
                        raise Invalid(f"unsupported IPK entry at {relative}")
                    source = archive.extractfile(item)
                    sha = hashlib.sha256()
                    temporary = objects / ".incoming" if objects else None
                    with temporary.open("wb") if temporary else contextlib.nullcontext() as target:
                        for block in iter(lambda: source.read(CHUNK), b""):
                            sha.update(block)
                            if target:
                                target.write(block)
                    key = sha.hexdigest()
                    paths[relative] = {"sha256": key, "mode": item.mode & 0o777, "size": item.size}
                    if temporary:
                        if (objects / key).exists():
                            temporary.unlink()
                        else:
                            temporary.rename(objects / key)
    return fields, metadata, paths, checksum


def record(fields, source, checksum, **extra):
    return {"version": fields["Version"], "architecture": fields["Architecture"],
            "source": source, "sha256": checksum, **extra}


def info_metadata(db, name):
    return {key: path.read_text() for key in METADATA
            if (path := db / "info" / f"{name}.{key}").is_file()}


def base_record(root, base, name, with_files):
    fields, stanza = base[name]
    db = image_database(root)
    metadata = info_metadata(db, name)
    paths = {}
    for relative in sorted(package_paths(db, name)):
        if with_files or managed_path(relative):
            check_parents(root, relative)
            descriptor = object_at(root / relative[1:])
            if descriptor and "directory" not in descriptor:
                if "special" in descriptor:
                    raise Invalid(f"unsupported image entry at {relative}")
                paths[relative] = descriptor
    checksum = digest(encoded([stanza, metadata, paths]))
    return record(fields, "image", checksum, files=paths,
                  metadata_sha256=digest(encoded(metadata))), metadata


RELATION = re.compile(r"([a-zA-Z0-9/][a-zA-Z0-9/_.+:-]*(?:\([A-Za-z0-9_]+\))?)"
                      r"(?:\s*\((<<|<=|=|>=|>>|<|>)\s*([^()\s]+)\))?")


def requirements(text):
    for group in text.split(",") if text else []:
        alternatives = []
        for term in group.split("|"):
            match = RELATION.fullmatch(term.strip())
            if not match:
                raise Invalid(f"unsupported dependency constraint: {term}")
            alternatives.append(match.groups())
        yield alternatives


@functools.lru_cache(maxsize=256)
def version_matches(version, operator, required):
    if operator is None:
        return True
    if not version:
        return False
    executable = shutil.which("opkg")
    if executable:
        command = [executable, "compare-versions", version, operator, required]
    else:
        command = ["dpkg", "--compare-versions", version,
                   {"<": "<<", ">": ">>"}.get(operator, operator), required]
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode not in (0, 1):
        raise Invalid("package version comparison failed")
    return result.returncode == 0


def dependency_closure(roots, available):
    providers = {}
    for name in sorted(available):
        providers[name] = [(name, available[name]["Version"])]
    for name, fields in sorted(available.items()):
        for group in requirements(fields.get("Provides", "")):
            for alias, operator, version in group:
                if operator not in (None, "="):
                    raise Invalid(f"unsupported Provides in {name}")
                providers.setdefault(alias, []).append((name, version))

    def choices(group):
        for alias, operator, version in group:
            for name, provided in providers.get(alias, []):
                if version_matches(provided, operator, version):
                    yield name

    result = set(roots)
    remaining = list(roots)
    while remaining:
        name = remaining.pop()
        fields = available[name]
        for relation in ("Depends", "Pre-Depends"):
            for group in requirements(fields.get(relation, "")):
                option = next(choices(group), None)
                if option is None:
                    raise Invalid(f"unsatisfied dependency of {name}: {group}")
                if option not in result:
                    result.add(option)
                    remaining.append(option)
        for relation in ("Conflicts", "Breaks", "Replaces"):
            for group in requirements(fields.get(relation, "")):
                if any(other != name for other in choices(group)):
                    raise Invalid(f"{name} {relation.lower()} an installed package: {group}")
    for name, fields in available.items():
        if name not in result:
            for relation in ("Conflicts", "Breaks", "Depends", "Pre-Depends"):
                for group in requirements(fields.get(relation, "")):
                    matches = set(choices(group))
                    if relation in ("Conflicts", "Breaks") and (matches & set(roots)) - {name}:
                        raise Invalid(f"{name} {relation.lower()} a candidate package: {group}")
                    if relation in ("Depends", "Pre-Depends") and not matches:
                        affected = {alias for alias, _, _ in group}
                        if affected & set(roots):
                            raise Invalid(f"candidate breaks a dependency of {name}: {group}")
    return result


def compose(root, ipks, languages=None, objects=None):
    base = database(image_database(root) / "status")
    names = packages_for(base, languages)
    available = {name: fields for name, (fields, _) in base.items() if installed(fields)}
    overrides = {}
    for ipk in ipks:
        fields, metadata, paths, checksum = read_ipk(ipk, objects)
        name = fields["Package"]
        if name not in names or name in overrides:
            raise Invalid(f"unexpected or duplicate deployment package: {name}")
        if fields["Architecture"] not in {base[name][0]["Architecture"], "all"}:
            raise Invalid(f"wrong package architecture for {name}")
        for path, descriptor in paths.items():
            if not managed_path(path):
                check_parents(root, path)
                if (not (path.startswith("/etc/") or path == "/usr/share/onekvm/machine")
                        or object_at(root / path[1:]) != descriptor):
                    raise Invalid(f"{name} changes a path outside the application deployment: {path}")
        overrides[name] = (record(fields, "ipk", checksum, files=paths, archive=ipk.name,
                                  metadata_sha256=digest(encoded(metadata))), metadata)
        available[name] = fields
    if available["onekvm-core"]["Version"] != available["onekvm-cli"]["Version"]:
        raise Invalid("Core and CLI must have the same package version")
    for name in names:
        if name.startswith("onekvm-l10n-") and available[name]["Version"] != available["onekvm-ui"]["Version"]:
            raise Invalid(f"{name} must match the UI package version")
    records = {}
    metadata = {}
    seen_paths = set()
    for name in sorted(dependency_closure(names, available)):
        if name in overrides:
            records[name], metadata[name] = overrides[name]
        else:
            records[name], metadata[name] = base_record(root, base, name, name in names)
        if name in names:
            paths = set(records[name]["files"])
            if paths & seen_paths:
                raise Invalid(f"duplicate file ownership: {min(paths & seen_paths)}")
            seen_paths.update(paths)
    for name, path in {"onekvm-core": "/usr/bin/onekvm-server", "onekvm-cli": "/usr/bin/onekvm-cli",
                       "onekvm-ui": "/usr/share/onekvm/web/index.html",
                       "onekvm-machine-nanokvm": "/usr/share/onekvm/machine.json"}.items():
        if "sha256" not in records[name]["files"].get(path, {}):
            raise Invalid(f"{name} is missing its required file {path}")
    return {"schema": 1, "image": identity(root), "applications": names, "packages": records}, metadata
