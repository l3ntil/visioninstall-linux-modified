#!/usr/bin/env python3
"""Prepare and verify driver sources and build in a disposable directory."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MARKER = '.vision-build.json'
_LOCKED_BASELINE = object()


class WorkflowError(Exception):
    pass


def run(args, **kwargs):
    try:
        return subprocess.run([str(x) for x in args], check=True, **kwargs)

    except (subprocess.CalledProcessError, OSError) as exc:
        raise WorkflowError(str(exc)) from exc


def git(src, *args, index=None, **kwargs):
    # Ignore Git paths inherited from the parent checkout.
    env = os.environ.copy()

    for name in (
        'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR',
        'GIT_INDEX_FILE',
        'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    ):
        env.pop(name, None)

    env['GIT_CEILING_DIRECTORIES'] = str(Path(src).resolve().parent)

    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)

    kwargs.setdefault('stdout', subprocess.PIPE)
    return run(['git', '--no-replace-objects', '-C', src, *args], env=env, **kwargs).stdout


def atomic_write(path, data):
    path = Path(path)

    if path.is_symlink():
        raise WorkflowError(f'Refusing to overwrite a symlink: {path}')

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)

    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

        os.chmod(temporary, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(temporary, path)

    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def ensure_new_destination(dst):
    dst = Path(dst)

    if dst.exists() or dst.is_symlink():
        raise WorkflowError(f'Destination exists, left unchanged: {dst}')


def checked_baseline_tree(tree):
    if (
        not isinstance(tree, str)
        or len(tree) not in (40, 64)
        or any(c not in '0123456789abcdef' for c in tree)
    ):
        raise WorkflowError('Driver lock requires a reviewed baseline_tree object ID')

    return tree


def locked_baseline_tree(lock_path):
    lock = json.loads(Path(lock_path).read_text())
    return checked_baseline_tree(lock.get('baseline_tree'))


def resolve_baseline(src, baseline_tree=_LOCKED_BASELINE):
    """Find the pinned vendor tree in the checkout history."""

    if (
        Path(os.fsdecode(git(src, 'rev-parse', '--show-toplevel').rstrip(b'\n'))).resolve()
        != Path(src).resolve()
    ):
        raise WorkflowError('Source must be the root of its own driver Git checkout')

    if baseline_tree is _LOCKED_BASELINE:
        baseline_tree = locked_baseline_tree(ROOT / 'driver.lock.json')

    if baseline_tree is None:
        roots = git(src, 'rev-list', '--max-parents=0', 'HEAD').decode().splitlines()

        if len(roots) != 1:
            raise WorkflowError('Expected one vendor baseline commit')

        return roots[0]

    checked_baseline_tree(baseline_tree)

    for entry in git(src, 'log', '--format=%H %T', 'HEAD').decode().splitlines():
        commit, tree = entry.split()

        if tree == baseline_tree:
            return commit

    raise WorkflowError(f'Pinned vendor tree {baseline_tree} is absent from source HEAD ancestry')


def source_patch(src, baseline_tree=_LOCKED_BASELINE):
    src = Path(src).resolve()
    baseline = resolve_baseline(src, baseline_tree)

    with tempfile.TemporaryDirectory(prefix='vision-index-') as tmp:
        index = Path(tmp) / 'index'
        git(src, 'read-tree', 'HEAD', index=index)
        git(src, 'add', '-A', '--', '.', index=index)
        git(src, 'update-index', '--force-remove', '.gitignore', index=index)
        protected = git(
            src,
            'diff',
            '--cached',
            '--name-only',
            '--no-renames',
            baseline,
            '--',
            'bin',
            'firmware',
            index=index,
        )

        if protected:
            raise WorkflowError(
                f'Vendor binaries and firmware must match the pin: {os.fsdecode(protected)}'
            )

        return git(
            src,
            'diff',
            '--cached',
            '--binary',
            '--no-ext-diff',
            '--no-textconv',
            '--src-prefix=a/',
            '--dst-prefix=b/',
            baseline,
            index=index,
        )


def export_patch(src, dst, baseline_tree=_LOCKED_BASELINE):
    if Path(dst).resolve().is_relative_to(Path(src).resolve()):
        raise WorkflowError('Patch destination must be outside the source checkout')

    data = source_patch(src, baseline_tree)

    if not data and Path(dst).exists() and Path(dst).stat().st_size:
        raise WorkflowError('Refusing to replace an existing patch with an empty diff')

    atomic_write(dst, data)
    return hashlib.sha256(data).hexdigest()


def source_files(src):
    raw = git(src, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
    return sorted(set(os.fsdecode(p) for p in raw.split(b'\0') if p and p != b'.gitignore'))


def copy_source(src, dst):
    ensure_new_destination(dst)
    src, dst = Path(src).resolve(), Path(dst).resolve()

    if dst.is_relative_to(src):
        raise WorkflowError('Build directory must be outside the source checkout')

    dst.mkdir(parents=True)
    digest = hashlib.sha256()
    count = 0

    try:
        for rel in source_files(src):
            original, target = src / rel, dst / rel

            if rel == MARKER or original.parent.resolve() != original.parent:
                raise WorkflowError(f'Unsafe or reserved source path: {rel}')

            if not original.exists() and not original.is_symlink():
                continue

            if not original.is_file() and not original.is_symlink():
                raise WorkflowError(f'Unsupported source entry: {rel}')

            target.parent.mkdir(parents=True, exist_ok=True)

            if original.is_symlink():
                if Path(os.readlink(original)).is_absolute():
                    raise WorkflowError(f'Absolute source symlink cannot be copied safely: {rel}')

                raise WorkflowError(f'Symlinks are unsupported in driver builds: {rel}')

            data = original.read_bytes()
            target.write_bytes(data)
            target.chmod(0o755 if original.stat().st_mode & 0o111 else 0o644)

            digest.update(
                rel.encode() + b'\0' + str(original.lstat().st_mode).encode() + b'\0' + data + b'\0'
            )

            count += 1

        manifest = {
            'schema': 2,
            'build_dir': str(dst),
            'source': str(src),
            'source_commit': git(src, 'rev-parse', 'HEAD').decode().strip(),
            'source_sha256': digest.hexdigest(),
            'file_count': count,
            'created_at': int(time.time()),
        }

        atomic_write(dst / MARKER, (json.dumps(manifest, indent=2) + '\n').encode())
        return manifest

    except Exception:
        shutil.rmtree(dst)
        raise


def extract_archive(archive, dst):
    dst = Path(dst).resolve()
    members = archive.getmembers()

    for item in members:
        parts = PurePosixPath(item.name).parts

        if (
            PurePosixPath(item.name).is_absolute()
            or '..' in parts
            or any(p.casefold() == '.git' for p in parts)
        ):
            raise WorkflowError(f'Unsafe archive member: {item.name}')

        if not (item.isfile() or item.isdir() or item.issym() or item.islnk()):
            raise WorkflowError(f'Unsupported archive member: {item.name}')

        target = dst / item.name

        if not target.resolve().is_relative_to(dst):
            raise WorkflowError(f'Archive path escapes destination: {item.name}')

        if item.issym() or item.islnk():
            linked = (target.parent if item.issym() else dst) / item.linkname

            if not linked.resolve().is_relative_to(dst) or any(
                p.casefold() == '.git' for p in PurePosixPath(item.linkname).parts
            ):
                raise WorkflowError(f'Unsafe archive link: {item.name}')

    if not hasattr(tarfile, 'data_filter'):
        raise WorkflowError('Python 3.12+ required for checked archive extraction')

    dst.mkdir(parents=True, exist_ok=True)
    archive.extractall(dst, members=members, filter='data')


def download(lock_path, cache):
    lock = json.loads(Path(lock_path).read_text())
    expected = lock['sha256']

    if len(expected) != 64 or any(c not in '0123456789abcdef' for c in expected):
        raise WorkflowError('Driver lock requires reviewed SHA-256')

    url = lock['url']

    if not url.startswith('https://'):
        raise WorkflowError('Vendor download requires HTTPS')

    cache = Path(cache).resolve()
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / (expected + '.tar.gz')

    if path.exists():
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() == expected:
                return path

    # Datapath returns 403 for urllib's default user agent.
    request = urllib.request.Request(
        url,
        headers={
            'User-Agent': 'visioninstall-linux-modified (+https://gitlab.com/l3ntil/visioninstall-linux-modified)'
        },
    )

    context = None

    if sys.platform == 'darwin' and not {'SSL_CERT_FILE', 'SSL_CERT_DIR'}.intersection(os.environ):
        # Some macOS Python builds ship without their own CA bundle.
        paths = ssl.get_default_verify_paths()

        if not paths.cafile and not paths.capath and Path('/etc/ssl/cert.pem').is_file():
            context = ssl.create_default_context(cafile='/etc/ssl/cert.pem')

    fd, tmp = tempfile.mkstemp(prefix='download-', dir=cache)

    try:
        with (
            os.fdopen(fd, 'wb') as output,
            urllib.request.urlopen(request, timeout=120, context=context) as response,
        ):
            if not response.geturl().startswith('https://'):
                raise WorkflowError('Download redirected away from HTTPS')

            shutil.copyfileobj(response, output)

        with open(tmp, 'rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()

        if actual != expected:
            raise WorkflowError(f'Driver checksum mismatch: expected {expected}, received {actual}')

        os.replace(tmp, path)

    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    return path


def initialize(dst, lock_path, cache, patch):
    ensure_new_destination(dst)
    dst = Path(dst).resolve()
    baseline_tree = locked_baseline_tree(lock_path)
    archive = download(lock_path, cache)
    dst.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='vision-prepare-', dir=dst.parent) as tmp:
        tree = Path(tmp) / 'driver'

        with tarfile.open(archive, 'r:gz') as tf:
            extract_archive(tf, tree)

        if not (tree / 'Makefile').is_file():
            raise WorkflowError('Unexpected vendor archive layout')

        git(tree, 'init', '--object-format=' + ('sha1' if len(baseline_tree) == 40 else 'sha256'))
        git(tree, 'config', 'core.hooksPath', '/dev/null')
        git(tree, 'config', 'core.autocrlf', 'false')
        git(tree, 'config', 'core.attributesFile', '/dev/null')
        git(tree, 'config', 'commit.gpgsign', 'false')
        git(tree, 'config', 'user.name', 'Vendor baseline')
        git(tree, 'config', 'user.email', 'baseline@localhost')
        git(
            tree,
            '-c',
            'core.autocrlf=false',
            '-c',
            'core.attributesFile=/dev/null',
            'add',
            '--force',
            '--',
            '.',
        )

        actual_tree = git(tree, 'write-tree').decode().strip()

        if actual_tree != baseline_tree:
            raise WorkflowError(
                f'Vendor baseline tree mismatch: expected {baseline_tree}, received {actual_tree}'
            )

        git(tree, 'commit', '-m', 'Vendor baseline: ' + archive.name)

        if patch:
            apply_patch(tree, patch)

        atomic_write(tree / '.gitignore', (ROOT / 'hack/driver.gitignore').read_bytes())
        os.rename(tree, dst)

    print(f'Prepared source: {dst}')


def apply_patch(src, patch):
    data = Path(patch).read_bytes()

    if not data:
        raise WorkflowError('Refusing to apply an empty driver patch')

    # Check the index without staging changes.
    with tempfile.TemporaryDirectory(prefix='vision-apply-') as tmp:
        index = Path(tmp) / 'index'
        git(src, 'read-tree', 'HEAD', index=index)
        git(
            src,
            '-c',
            'core.whitespace=cr-at-eol',
            'apply',
            '--cached',
            '-',
            input=data,
            index=index,
        )

        if git(
            src,
            'diff',
            '--cached',
            '--name-only',
            '--no-renames',
            'HEAD',
            '--',
            'bin',
            'firmware',
            index=index,
        ):
            raise WorkflowError('Patch modifies vendor binaries or firmware')

    git(src, '-c', 'core.whitespace=cr-at-eol', 'apply', '-', input=data)


def verify_patch(src, patch, baseline_tree=_LOCKED_BASELINE, prepared=None):
    src, patch = Path(src).resolve(), Path(patch).resolve()
    expected = source_patch(src, baseline_tree)
    data = patch.read_bytes()

    if prepared is None and data != expected:
        raise WorkflowError('Patch stale: run make generate-patch, then make verify-patch')

    if prepared is not None and (not data or not expected):
        raise WorkflowError(
            'Refusing an unpatched vendor build. Run make init or make apply-patch first.'
        )

    baseline = resolve_baseline(src, baseline_tree)

    with tempfile.TemporaryDirectory(prefix='vision-replay-') as tmp:
        archive = Path(tmp) / 'baseline.tar'

        with archive.open('wb') as stream:
            git(src, 'archive', baseline, stdout=stream)

        tree = Path(tmp) / 'tree'

        with tarfile.open(archive) as tf:
            extract_archive(tf, tree)

        if data:
            git(tree, '-c', 'core.whitespace=cr-at-eol', 'apply', '-', input=data)

        # Include additions and deletions in the working tree.
        origin = prepared if prepared is not None else src
        entries = {
            p.relative_to(tree).as_posix()
            for p in tree.rglob('*')
            if p.is_symlink() or not p.is_dir()
        }

        entries.update(source_files(src))

        if prepared is not None:
            entries.update(
                p.relative_to(origin).as_posix()
                for p in origin.rglob('*')
                if p != origin / MARKER and (p.is_symlink() or not p.is_dir())
            )

        for rel in sorted(entries):
            a, b = origin / rel, tree / rel

            if not a.exists() and not a.is_symlink():
                if b.exists() or b.is_symlink():
                    raise WorkflowError(f'Patch replay retained deleted file: {rel}')

                continue

            if a.is_symlink():
                if not b.is_symlink() or os.readlink(a) != os.readlink(b):
                    raise WorkflowError(f'Patch replay differs: {rel}')

            elif (
                b.is_symlink()
                or not b.is_file()
                or a.read_bytes() != b.read_bytes()
                or bool(a.stat().st_mode & 0o111) != bool(b.stat().st_mode & 0o111)
            ):
                raise WorkflowError(f'Patch replay differs: {rel}')

    print('Patch fresh; clean replay matches source')


def clean_managed(path):
    if Path(path).is_symlink():
        raise WorkflowError(f'Refusing to clean a build symlink: {path}')

    if not Path(path).exists():
        return

    path = Path(path).resolve()

    if (
        (path / MARKER).is_symlink()
        or not (path / MARKER).is_file()
        or os.path.lexists(path / '.git')
    ):
        raise WorkflowError(f'Refusing to remove unowned/source directory: {path}')

    try:
        marker = json.loads((path / MARKER).read_text())

        if (
            not isinstance(marker, dict)
            or marker.get('schema') != 2
            or marker.get('build_dir') != str(path)
            or not marker.get('source')
            or Path(marker['source']).resolve().is_relative_to(path)
            or ROOT.is_relative_to(path)
        ):
            raise WorkflowError(f'Build marker does not own {path}')

    except (ValueError, TypeError) as exc:
        raise WorkflowError(f'Invalid build marker in {path}') from exc

    shutil.rmtree(path)


def doctor(src, release):
    if not re.fullmatch(r'[0-9][A-Za-z0-9._+-]*', release):
        raise WorkflowError('Invalid kernel release')

    kernel_dir = Path(os.environ.get('KERNELDIR') or (Path('/lib/modules') / release))
    build = Path(os.environ.get('KERNEL_BUILD') or (kernel_dir / 'build'))
    checks = {
        'platform': platform.system(),
        'python': platform.python_version(),
        'source': str(src),
        'kernel': release,
        'kernel_build': str(build),
        'headers_ready': (build / 'Makefile').is_file(),
        'tools': {x: shutil.which(x) for x in ('make', 'git', 'cc', 'openssl', 'modinfo')},
    }

    print(json.dumps(checks, indent=2))

    if (
        platform.system() != 'Linux'
        or platform.machine() != 'x86_64'
        or not checks['headers_ready']
        or not all(checks['tools'][tool] for tool in ('git', 'make', 'modinfo'))
    ):
        raise WorkflowError('Linux x86_64, matching kernel headers, make, git and modinfo required')


def check_module(build_dir, release, version, *, live_install=False):
    module = build_dir.resolve() / 'rgb133.ko'

    if module.is_symlink() or not module.is_file() or not module.stat().st_size:
        raise WorkflowError(f'Build produced no usable module: {module}')

    for field, expected in [('name', 'rgb133'), ('version', version), ('vermagic', release)]:
        value = run(['modinfo', '-F', field, module], capture_output=True, text=True).stdout.strip()

        if field == 'vermagic':
            value = value.partition(' ')[0]

        if value != expected:
            raise WorkflowError(f'Unexpected module {field}: expected {expected}, received {value}')

    log = build_dir / 'install.log'

    if not log.is_file() or log.is_symlink():
        raise WorkflowError(f'Missing build log: {log}')

    if b'objtool:' in log.read_bytes():
        if live_install:
            raise WorkflowError(
                f'Host install refused because of objtool diagnostics in {log}. '
                'Use an isolated INSTALL_MOD_PATH for staging.'
            )

        print(
            f'WARNING: objtool diagnostics in {log}. Do not load this module.',
            file=sys.stderr,
        )

    return module


def staging_root(value):
    if not value:
        return None

    path = Path(value)

    if not path.is_absolute() or path.resolve() == Path('/') or any(c.isspace() for c in value):
        raise WorkflowError(
            'INSTALL_MOD_PATH must be an absolute, non-root path without whitespace'
        )

    path = path.resolve()
    modules = (path / 'lib/modules').resolve()

    if not modules.is_relative_to(path) or modules == Path('/lib/modules').resolve():
        raise WorkflowError('The staging module directory points outside INSTALL_MOD_PATH')

    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise WorkflowError(
            'Use a new or empty staging directory to avoid overwriting an existing installation'
        )

    return path


def prepare(args):
    baseline = locked_baseline_tree(args.lock)
    resolve_baseline(args.source, baseline)

    if args.command != 'prepare' and args.build_dir.exists():
        clean_managed(args.build_dir)

    manifest = copy_source(args.source, args.build_dir)

    # Verify the build copy in case the checkout changed during the copy.
    try:
        verify_patch(args.source, args.patch, baseline, args.build_dir)

        if any(args.build_dir.glob('*.ko')):
            raise WorkflowError('Unexpected prebuilt module in source tree')

    except Exception:
        clean_managed(args.build_dir)
        raise

    return manifest


def build_module(args):
    doctor(args.source, args.kernel)

    if args.jobs < 1:
        raise WorkflowError('jobs must be positive')

    stage = (
        staging_root(os.environ.get('INSTALL_MOD_PATH')) if args.command == 'install' else None
    )

    install_dir = os.environ.get('INSTALL_MOD_DIR', 'extra')

    if args.command == 'install' and not re.fullmatch(
        r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', install_dir
    ):
        raise WorkflowError('INSTALL_MOD_DIR must be a module subdirectory name')

    prepare(args)

    run(
        ['sh', 'scripts/install.kernel', '-sb'],
        cwd=args.build_dir,
        env=dict(os.environ, KERNELRELEASE=args.kernel, MAKEFLAGS=f'-j{args.jobs}'),
    )

    module = check_module(
        args.build_dir,
        args.kernel,
        json.loads(args.lock.read_text())['version'],
        live_install=args.command == 'install' and stage is None,
    )

    if args.command == 'install':
        run(
            [
                'make',
                'modules_install',
                f'KERNELRELEASE={args.kernel}',
                f'INSTALL_MOD_PATH={stage or ""}',
                f'INSTALL_MOD_DIR={install_dir}',
            ],
            cwd=args.build_dir,
        )

        if stage:
            target = stage / 'lib/modules' / args.kernel / install_dir
            files = list(target.glob('rgb133.ko*'))

            if (
                len(files) != 1
                or files[0].is_symlink()
                or not files[0].is_file()
                or not files[0].stat().st_size
            ):
                raise WorkflowError(f'Expected one staged module under {target}')

            print(f'Module staged under {stage}. No host installation requested.')

        else:
            print(
                'Module installed on disk. Check autoload policy and matching runtime firmware before reboot.'
            )

    else:
        print('Module built:', module)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        'command',
        choices=[
            'init', 'download', 'apply', 'export', 'verify',
            'prepare', 'build', 'install', 'doctor', 'clean',
        ],
    )

    parser.add_argument('--source', type=Path, default=ROOT / 'driver')
    parser.add_argument('--patch', type=Path, default=ROOT / 'driver.patch')
    parser.add_argument('--lock', type=Path, default=ROOT / 'driver.lock.json')
    parser.add_argument('--cache', type=Path, default=Path.home() / '.cache/visioninstall')
    parser.add_argument('--build-dir', type=Path, default=ROOT / '.build/driver')
    parser.add_argument('--kernel', default=platform.release())
    parser.add_argument('--jobs', type=int, default=min(os.cpu_count() or 1, 8))
    args = parser.parse_args()

    if args.command in ('init', 'download'):
        initialize(
            args.source, args.lock, args.cache, args.patch if args.command == 'init' else None
        )

    elif args.command == 'apply':
        resolve_baseline(args.source.resolve(), locked_baseline_tree(args.lock))
        apply_patch(args.source, args.patch)

    elif args.command == 'export':
        print(
            'Patch SHA-256:', export_patch(args.source, args.patch, locked_baseline_tree(args.lock))
        )

    elif args.command == 'verify':
        verify_patch(args.source, args.patch, locked_baseline_tree(args.lock))

    elif args.command == 'prepare':
        print(json.dumps(prepare(args), indent=2))

    elif args.command == 'clean':
        clean_managed(args.build_dir)

    elif args.command == 'doctor':
        doctor(args.source, args.kernel)

    elif args.command in ('build', 'install'):
        build_module(args)


if __name__ == '__main__':
    try:
        main()

    except (WorkflowError, ValueError, KeyError, tarfile.TarError, OSError) as exc:
        print(f'vision: {exc}', file=sys.stderr)
        sys.exit(1)
