#!/usr/bin/env python3
"""Package the driver and back up or restore installed files."""

import argparse
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


class PackageError(ValueError):
    pass


def version_string(value):
    if not re.fullmatch(r"[0-9][A-Za-z0-9._+-]{0,63}", value):
        raise PackageError(
            "version must start with a digit and contain only letters, digits, . _ + -"
        )

    return value


def directory(path):
    path = Path(os.path.abspath(path))

    if not path.is_dir() or path.is_symlink():
        raise PackageError(f"directory missing or reached through symlink: {path}")

    return path.resolve()


def confined(root, name):
    relative = PurePosixPath(name)

    if (
        not name
        or relative.is_absolute()
        or relative.as_posix() != name
        or any(part in (".", "..") for part in relative.parts)
    ):
        raise PackageError(f"invalid relative path: {name}")

    target = root

    for part in relative.parts:
        target /= part

        if target.is_symlink():
            raise PackageError(f"symlink is not allowed: {target}")

    return target


def install_path(name):
    parts = PurePosixPath(name).parts

    if parts[:3] == ("usr", "lib", "modules"):
        parts = parts[1:]

    module = (
        len(parts) >= 4
        and parts[:2] == ("lib", "modules")
        and re.fullmatch(r"[A-Za-z0-9._+-]+", parts[2])
        and parts[-1] in ("rgb133.ko", "rgb133.ko.xz", "rgb133.ko.gz", "rgb133.ko.zst")
    )

    config = (
        len(parts) == 3
        and parts[:2] in (("etc", "modprobe.d"), ("etc", "modules-load.d"))
        and parts[-1].endswith(".conf")
    )

    if not (module or config):
        raise PackageError(f"only rgb133 modules and module configuration allowed: {name}")


def target_path(root, name):
    # Allow /lib -> usr/lib only within the selected root and allowed paths.
    relative = PurePosixPath(name)

    if relative.is_absolute() or relative.as_posix() != name or ".." in relative.parts:
        raise PackageError(f"invalid target path: {name}")

    path = root / name

    if path.is_symlink():
        raise PackageError(f"destination file is a symlink: {path}")

    resolved = path.resolve()

    if resolved != path and not (
        name.startswith("lib/modules/") and resolved == root / "usr" / name
    ):
        raise PackageError(f"unexpected destination redirection: {path}")

    install_path(resolved.relative_to(root).as_posix())
    return resolved


def target_paths(root, entries):
    targets = {e["path"]: target_path(root, e["path"]) for e in entries}

    if len(set(targets.values())) != len(targets):
        raise PackageError("manifest paths alias the same target")

    return targets


def regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise PackageError(f"regular file required: {path}")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(path):
    if not path.exists():
        return None

    regular(path)
    return {"sha256": digest(path.read_bytes()), "mode": stat.S_IMODE(path.stat().st_mode) & 0o777}


def tree_files(root):
    def fail(error):
        raise error

    for base, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        files = [name for name in files if name != ".git"]

        for name in dirs + sorted(files):
            path = Path(base) / name

            if path.is_symlink():
                raise PackageError(f"symlink is not allowed: {path}")

        for name in sorted(files):
            path = Path(base) / name
            regular(path)
            yield path.relative_to(root).as_posix(), path


def generated_source_file(name):
    path = PurePosixPath(name)

    if name == ".vision-build.json":
        return True

    if name in ("bin/rgb133.o", "bin/dgc133sys.o", "bin/rgb200.o", "bin/dgc200sys.o"):
        return False  # renamed vendor core objects, required by the Makefile

    if name.startswith("apps/Vision/bin/") and name != "apps/Vision/bin/.dummy":
        return True

    if name.startswith(("apps/utils/bin/", "apps/Overlay/bin/")):
        return True

    if any(part in ("__pycache__", ".moc", ".tmp_versions") for part in path.parts):
        return True

    if path.name.endswith(
        (".pyc", ".pyo", ".o", ".ko", ".ko.xz", ".ko.gz", ".ko.zst", ".mod", ".mod.c", ".cmd")
    ) or path.name in ("Module.symvers", "modules.order", ".qmake.stash"):
        return True

    if name in (
        "install.log", "config.log",
        "include/rgb133config.h",
        "apps/Vision/Makefile", "apps/Vision/Vision", "apps/Vision/VisionLC",
    ):
        return True

    return name.startswith("apps/Vision/") and path.name.startswith(("moc_", "qrc_", "ui_"))


def source_files(root):
    if (root / ".git").exists():
        # A tracked vendor binary can match an ignore rule.
        try:
            result = subprocess.run(
                [
                    "git", "-C", str(root), "ls-files",
                    "--cached", "--others", "--exclude-standard", "-t", "-z",
                ],
                check=True,
                capture_output=True,
            )

        except (OSError, subprocess.CalledProcessError) as error:
            raise PackageError(f"cannot enumerate Git source: {error}") from error

        names = set()

        for item in result.stdout.split(b"\0"):
            if item:
                name = os.fsdecode(item[2:])

                if item[:1] != b"?" or not generated_source_file(name):
                    names.add(name)

        for name in sorted(names):
            path = confined(root, name)

            if not path.exists():
                continue  # tracked deletion in the selected working tree

            regular(path)
            yield name, path

    else:
        for name, path in tree_files(root):
            if not generated_source_file(name):
                yield name, path


def new_output(path, source=None):
    path = Path(os.path.abspath(path))
    path = directory(path.parent) / path.name

    if path.exists() or path.is_symlink():
        raise PackageError(f"output already exists: {path}")

    if source is not None and path.is_relative_to(source):
        raise PackageError("output must be outside source tree")

    return path


def atomic_write(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".vision-", dir=path.parent)

    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)

        os.replace(temp, path)

    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def write_manifest(path, data):
    atomic_write(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


def source_archive(source, output, version, dkms=False, *, verified=False):
    source = directory(source)
    output = new_output(output, source)
    version = version_string(version)
    files = list(tree_files(source) if verified else source_files(source))

    if not files:
        raise PackageError("source tree is empty")

    prefix = "vision-" + version
    fd, temp = tempfile.mkstemp(prefix=".vision-", dir=output.parent)
    os.close(fd)

    try:
        with tarfile.open(temp, "w:gz", compresslevel=1) as archive:
            for name, path in files:
                if dkms and name == "dkms.conf":
                    continue

                info = archive.gettarinfo(str(path), arcname=f"{prefix}/{name}")
                # Keep the local builder's account names out of archives.
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode &= 0o755

                with path.open("rb") as content:
                    archive.addfile(info, content)

            if dkms:
                template = Path(__file__).resolve().parents[1] / "packaging/dkms.conf"
                data = template.read_text().replace("@VERSION@", version).encode()
                entry = tarfile.TarInfo(f"{prefix}/dkms.conf")
                entry.size = len(data)
                entry.mode = 0o644
                archive.addfile(entry, io.BytesIO(data))

        # Hard-link publication refuses an existing output atomically.
        os.link(temp, output)

    finally:
        os.unlink(temp)


def verified_source_archive(source, output, version, dkms, patch):
    # Archive the verified copy so later edits cannot change the package.
    if __package__:
        from . import vision

    else:
        import vision

    source = directory(source)
    version_string(version)

    if output.resolve().is_relative_to(source):
        raise PackageError("output must be outside source tree")

    output.parent.mkdir(parents=True, exist_ok=True)
    output = new_output(output, source)

    with tempfile.TemporaryDirectory(prefix="vision-package-") as tmp:
        prepared = Path(tmp) / "driver"

        try:
            vision.prepare(
                argparse.Namespace(
                    command="prepare",
                    source=source,
                    patch=patch,
                    build_dir=prepared,
                    lock=vision.ROOT / "driver.lock.json",
                )
            )

        except vision.WorkflowError as error:
            raise PackageError(str(error)) from error

        (prepared / vision.MARKER).unlink()
        source_archive(prepared, output, version, dkms, verified=True)


def stage(source, output, version):
    source = directory(source)
    output = new_output(output, source)
    version = version_string(version)
    files = list(tree_files(source))

    if not files:
        raise PackageError("staging source is empty")

    for name, _ in files:
        confined(source, name)
        install_path(name)

    with tempfile.TemporaryDirectory(prefix=".vision-stage-", dir=output.parent) as tmp:
        temporary = Path(tmp) / "stage"
        temporary.mkdir()
        entries = []

        for name, path in files:
            data = path.read_bytes()
            mode = stat.S_IMODE(path.stat().st_mode) & 0o777
            atomic_write(temporary / "files" / name, data, mode)
            entries.append({"path": name, "sha256": digest(data), "mode": mode})

        write_manifest(
            temporary / "manifest.json",
            {"schema": 1, "kind": "stage", "version": version, "files": entries},
        )

        if output.exists():
            raise PackageError(f"output already exists: {output}")

        temporary.rename(output)


def validate_state(value):
    if (
        not isinstance(value, dict)
        or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256", "")))
        or type(value.get("mode")) is not int
        or not 0 <= value["mode"] <= 0o777
    ):
        raise PackageError("invalid file checksum or mode in manifest")


def read_manifest(path, kind):
    regular(path)
    data = json.loads(path.read_text())

    if not isinstance(data, dict):
        raise PackageError("manifest must be an object")

    if (
        data.get("schema") != 1
        or data.get("kind") != kind
        or not isinstance(data.get("files"), list)
    ):
        raise PackageError(f"invalid {kind} manifest")

    version_string(data.get("version", ""))
    seen = set()

    for entry in data["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise PackageError("invalid manifest file entry")

        name = entry.get("path", "")
        confined(path.parent, name)
        install_path(name)

        if name in seen:
            raise PackageError(f"duplicate manifest path: {name}")

        seen.add(name)

        if kind == "stage":
            validate_state(entry)

        else:
            validate_state(entry["installed"])

            if entry["original"] is not None:
                validate_state(entry["original"])

    if not seen:
        raise PackageError("empty manifest")

    return data


def verified_files(base, entries, state_key=None):
    data = {}

    for entry in entries:
        state = entry[state_key] if state_key else entry

        if state is None:
            continue

        path = confined(base, "files/" + entry["path"])
        regular(path)
        content = path.read_bytes()

        if digest(content) != state["sha256"]:
            raise PackageError(f"checksum mismatch: {path}")

        data[entry["path"]] = content

    return data


def backup(root, manifest, output):
    root = directory(root)
    output = new_output(output)
    manifest = read_manifest(Path(manifest), "stage")
    targets = target_paths(root, manifest["files"])
    originals = []

    for entry in manifest["files"]:
        path = targets[entry["path"]]
        original = snapshot(path)
        content = path.read_bytes() if original else None

        if content is not None and digest(content) != original["sha256"]:
            raise PackageError(f"file changed while backing up: {path}")

        originals.append((entry, original, content))

    with tempfile.TemporaryDirectory(prefix=".vision-backup-", dir=output.parent) as tmp:
        temporary = Path(tmp) / "backup"
        temporary.mkdir(mode=0o700)
        entries = []

        for entry, original, content in originals:
            if original:
                atomic_write(temporary / "files" / entry["path"], content, original["mode"])

            entries.append(
                {
                    "path": entry["path"],
                    "original": original,
                    "installed": {"sha256": entry["sha256"], "mode": entry["mode"]},
                }

            )

        result = {
            "schema": 1,
            "kind": "backup",
            "version": manifest["version"],
            "root": str(root),
            "files": entries,
        }

        write_manifest(temporary / "manifest.json", result)

        if output.exists():
            raise PackageError(f"output already exists: {output}")

        temporary.rename(output)

    return result


def install(root, stage_path, backup_path=None, *, allow_config=False):
    root = directory(root)
    stage_path = directory(stage_path)
    manifest = read_manifest(stage_path / "manifest.json", "stage")
    contents = verified_files(stage_path, manifest["files"])
    targets = target_paths(root, manifest["files"])

    for entry in manifest["files"]:
        name = entry["path"]

        if entry["mode"] & 0o022:
            raise PackageError(f"refusing group- or world-writable install: {name}")

        if name.startswith("etc/"):
            if not re.fullmatch(r"rgb133(?:[._-][A-Za-z0-9._-]+)?\.conf", PurePosixPath(name).name):
                raise PackageError(f"configuration must be specific to rgb133: {name}")

            if not allow_config:
                raise PackageError(
                    "module configuration can change boot behavior; review and use --allow-config"
                )

    before = {name: snapshot(path) for name, path in targets.items()}

    if any(before.values()) and backup_path is None:
        raise PackageError("existing destination requires --backup NEW_DIRECTORY")

    if backup_path is not None:
        saved = backup(root, stage_path / "manifest.json", backup_path)

        if any(e["original"] != before[e["path"]] for e in saved["files"]):
            raise PackageError("target changed during backup; no files installed")

    # Validate all targets before the first write. Each replacement is atomic.
    for name, path in targets.items():
        if snapshot(target_path(root, name)) != before[name]:
            raise PackageError(f"target changed before install: {path}")

    for entry in manifest["files"]:
        atomic_write(targets[entry["path"]], contents[entry["path"]], entry["mode"])


def restore(root, backup_path):
    root = directory(root)
    backup_path = directory(backup_path)
    manifest = read_manifest(backup_path / "manifest.json", "backup")

    if manifest.get("root") != str(root):
        raise PackageError("backup belongs to a different target root")

    contents = verified_files(backup_path, manifest["files"], "original")
    targets = target_paths(root, manifest["files"])
    changes = []

    for entry in manifest["files"]:
        path = targets[entry["path"]]
        current = snapshot(path)

        if current == entry["original"]:
            continue

        if current != entry["installed"]:
            raise PackageError(f"target changed since install; refusing restore: {path}")

        changes.append((entry, path))

    for entry, path in changes:
        if entry["original"] is None:
            path.unlink()

        else:
            atomic_write(path, contents[entry["path"]], entry["original"]["mode"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    for name in ("source", "stage"):
        child = commands.add_parser(name)
        child.add_argument("--source", type=Path, required=True)
        child.add_argument("--output", type=Path, required=True)
        child.add_argument("--version", required=True)

        if name == "source":
            child.add_argument("--dkms", action="store_true")
            child.add_argument(
                "--patch", type=Path, default=Path(__file__).resolve().parents[1] / "driver.patch"
            )

    child = commands.add_parser("backup")
    child.add_argument("--root", type=Path, required=True)
    child.add_argument("--manifest", type=Path, required=True)
    child.add_argument("--output", type=Path, required=True)
    child = commands.add_parser("install")
    child.add_argument("--root", type=Path, required=True)
    child.add_argument("--stage", type=Path, required=True)
    child.add_argument("--backup", type=Path)
    child.add_argument(
        "--allow-config",
        action="store_true",
        help="also install reviewed rgb133 configuration, which can affect boot",
    )

    child = commands.add_parser("restore")
    child.add_argument("--root", type=Path, required=True)
    child.add_argument("--backup", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "source":
            verified_source_archive(args.source, args.output, args.version, args.dkms, args.patch)

        elif args.command == "stage":
            stage(args.source, args.output, args.version)

        elif args.command == "backup":
            backup(args.root, args.manifest, args.output)

        elif args.command == "install":
            install(args.root, args.stage, args.backup, allow_config=args.allow_config)

        else:
            restore(args.root, args.backup)

    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"package: {error}\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
