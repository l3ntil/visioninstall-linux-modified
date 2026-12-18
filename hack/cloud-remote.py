#!/usr/bin/env python3
"""Build and sign the driver on the Arch Linux guest."""

import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

BUILDS = Path('/builds')
RESULTS = BUILDS / 'results'
SOURCE = BUILDS / 'driver'

USER_SOURCES = (
    'rgb133registry.c', 'rgb133draw.c',
    'rgb133userapi.c', 'rgb133usercapapi.c',
    'rgb133userdeviceapi.c', 'rgb133userirqapi.c',
)


def persist(manifest):
    path = RESULTS / 'manifest.tmp'
    path.write_text(json.dumps(manifest, indent=2) + '\n')
    path.replace(RESULTS / 'manifest.json')


def capture(command):
    return subprocess.check_output(command, text=True).strip()


def header_release(package):
    files = capture(['pacman', '-Ql', package])
    matches = set(re.findall(r'/usr/lib/modules/([^/]+)/build/Makefile(?:\s|$)', files))

    if len(matches) != 1:
        raise RuntimeError('Expected exactly one header tree for ' + package)

    release = matches.pop()
    build = Path('/usr/lib/modules') / release / 'build'
    actual = capture(['make', '-s', '-C', str(build), 'kernelrelease'])

    if actual != release or not (build / 'include/generated/autoconf.h').is_file():
        raise RuntimeError('Header release/configuration mismatch for ' + package)

    return release, build


def run_stage(manifest, name, commands, cwd):
    log_name = name + '.log'
    manifest['artifacts'].append(log_name)
    stage = {'name': name, 'status': 'running', 'log': log_name, 'commands': commands}
    manifest['stages'].append(stage)
    persist(manifest)

    with (RESULTS / log_name).open('w') as log:
        for command in commands:
            log.write('$ ' + ' '.join(map(str, command)) + '\n')
            log.flush()

            try:
                result = subprocess.run(
                    list(map(str, command)),
                    cwd=cwd,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=1800,
                )

            except subprocess.TimeoutExpired:
                stage.update(status='failed', error='stage timeout')
                break

            if result.returncode:
                stage.update(status='failed', returncode=result.returncode)
                break

        else:
            stage['status'] = 'passed'

    manifest['sha256'][log_name] = hashlib.sha256((RESULTS / log_name).read_bytes()).hexdigest()
    persist(manifest)
    return stage


def artifact(manifest, src, name):
    if not src.is_file() or src.stat().st_size == 0:
        raise RuntimeError('Missing or empty expected artifact: ' + str(src))

    shutil.copyfile(src, RESULTS / name)
    manifest['artifacts'].append(name)
    manifest['sha256'][name] = hashlib.sha256((RESULTS / name).read_bytes()).hexdigest()


def clean_generated(tree):
    """Remove old build outputs before checking for a new module."""

    patterns = (
        '*.ko', '*.o', '*.mod', '*.mod.c', '.*.cmd',
        'Module.symvers', 'modules.order',
        'config.log', 'install.log',
    )

    for directory in (tree, tree / 'src'):
        for pattern in patterns:
            for path in directory.glob(pattern):
                if path.is_file() or path.is_symlink():
                    path.unlink()


def prepare_vendor_objects(tree):
    for basename in ('rgb133', 'dgc133sys'):
        binary = tree / 'bin' / (basename + '.64.a')

        if not binary.is_file():
            raise RuntimeError('Missing vendor x86-64 binary: ' + str(binary))

        shutil.copyfile(binary, tree / 'bin' / (basename + '.o'))
        # Kbuild modpost reads command metadata even for prebuilt objects.
        (tree / 'bin' / ('.' + basename + '.o.cmd')).write_text('')


def readiness_input(manifest, name, source_metadata):
    """Record the inputs for offline module checks."""

    stage = next(s for s in manifest['stages'] if s['name'] == name)

    if stage['status'] != 'passed':
        return

    validation_path = RESULTS / (name + '-validation.json')
    validation = json.loads(validation_path.read_text()) if validation_path.exists() else {}
    signed = validation.get('status') == 'passed' and validation.get('signature') == 'verified'
    module = name + ('-signed-rgb133.ko' if signed else '-rgb133.ko')
    log = name + '.log'
    config = name + '-kernel-config.log'
    names = {'module': module, 'build_log': log, 'kernel_config': config}
    hashes = {
        key: hashlib.sha256((RESULTS / path).read_bytes()).hexdigest()
        for key, path in names.items()
    }

    hashes['source_archive'] = source_metadata['source_archive_sha256']
    value = {
        'schema': 1,
        'kernel_release': stage['kernel_release'],
        'source_commit': source_metadata['source_commit'],
        'build': {'stage': name, 'status': 'passed', 'complete': True},
        'signing': {'status': 'verified' if signed else 'unsigned'},
        'sha256': hashes,
        'files': names,
    }

    filename = name + '-readiness-input.json'
    path = RESULTS / filename
    path.write_text(json.dumps(value, indent=2) + '\n')
    manifest['artifacts'].append(filename)
    manifest['sha256'][filename] = hashlib.sha256(path.read_bytes()).hexdigest()


def build_apps(manifest):
    run_stage(manifest, 'utilities', [['make', '-B', '-j2']], SOURCE / 'apps/utils')
    current = '/usr/lib/modules/' + manifest['headers']['current']
    run_stage(
        manifest,
        'qt',
        [['qmake6', '-after', 'KERNEL_DIR=' + current], ['make', '-B', '-j2']],
        SOURCE / 'apps/Vision',
    )

    run_stage(manifest, 'overlay', [['make', '-B', '-j2']], SOURCE / 'apps/Overlay')


def main():
    source_metadata = json.loads(Path('/root/source-metadata.json').read_text())
    modes = ['normal'] if source_metadata['normal_only'] else ['normal', 'user']
    # Open inputs first so the build user cannot redirect privileged file copies.
    payload = Path('/root/source.tar.gz').open('rb')
    BUILDS.mkdir(exist_ok=False)
    subprocess.run(['useradd', '--create-home', 'builder'], check=True)
    account = pwd.getpwnam('builder')
    os.chown(BUILDS, account.pw_uid, account.pw_gid)
    os.initgroups(account.pw_name, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    os.environ.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name)
    os.chdir(BUILDS)
    RESULTS.mkdir(exist_ok=False)
    manifest = {
        'schema': 1,
        'status': 'running',
        'started_at': int(time.time()),
        'stages': [],
        'artifacts': [],
        'sha256': {},
        'hardware_tested': False,
        'requested_modes': modes,
        'coverage_complete': False,
    }

    persist(manifest)

    try:
        with payload:
            if (
                hashlib.file_digest(payload, 'sha256').hexdigest()
                != source_metadata['source_archive_sha256']
            ):
                raise RuntimeError('Transferred source archive failed verification')

            payload.seek(0)

            with tarfile.open(fileobj=payload) as archive:
                archive.extractall(BUILDS, filter='data')

        if (
            hashlib.sha256((BUILDS / 'driver.patch').read_bytes()).hexdigest()
            != source_metadata['patch_sha256']
        ):
            raise RuntimeError('Bundled patch differs from source metadata')

        manifest['packages'] = capture(['pacman', '-Q']).splitlines()
        manifest['running_kernel'] = capture(['uname', '-r'])
        manifest['compiler'] = capture(['gcc', '--version'])
        manifest['clang'] = capture(['clang', '--version'])
        manifest['headers'] = {}

        for flavor, package in [('current', 'linux-headers'), ('lts', 'linux-lts-headers')]:
            release, build = header_release(package)
            manifest['headers'][flavor] = release

            for mode in modes:
                name = f'{flavor}-{mode}'

                if mode == 'user':
                    missing = [f for f in USER_SOURCES if not (SOURCE / 'src' / f).is_file()]

                    if missing:
                        manifest['stages'].append(
                            {
                                'name': name,
                                'status': 'unsupported',
                                'reason': 'Vendor archive does not contain USER_MODE sources',
                                'missing_sources': missing,
                                'kernel_release': release,
                            }

                        )

                        persist(manifest)
                        continue

                tree = BUILDS / name
                shutil.copytree(SOURCE, tree)
                clean_generated(tree)

                if mode == 'normal':
                    prepare_vendor_objects(tree)

                stage = run_stage(
                    manifest,
                    name,
                    [
                        [
                            'make', '-k', '-j2', 'modules',
                            'KERNELDIR=' + str(build.parent),
                            'KERNEL_BUILD=' + str(build),
                            'KERNELRELEASE=' + release,
                            'RGB133_USER_MODE=' + ('YES' if mode == 'user' else 'NO'),
                        ]
                    ],
                    tree,
                )

                stage['kernel_release'] = release
                artifact(manifest, build / '.config', name + '-kernel-config.log')

                if (tree / 'config.log').is_file():
                    artifact(manifest, tree / 'config.log', name + '-config.log')

                if stage['status'] == 'passed':
                    module = tree / 'rgb133.ko'

                    if not module.is_file():
                        stage.update(status='failed', error='make succeeded but module is absent')

                    else:
                        vermagic = capture(['modinfo', '-F', 'vermagic', str(module)])
                        stage['vermagic'] = vermagic

                        if vermagic.split()[0] != release:
                            stage.update(
                                status='failed',
                                error='module vermagic does not match selected headers',
                            )

                        else:
                            artifact(manifest, module, name + '-rgb133.ko')

                            if mode == 'normal':
                                validation = BUILDS / (name + '-validation')
                                run_stage(
                                    manifest,
                                    name + '-sign-stage',
                                    [
                                        [
                                            'python', '/builds/hack/cloud-package-check.py',
                                            '--source', str(tree),
                                            '--output', str(validation),
                                            '--kernel-build', str(build),
                                            '--kernel-release', release,
                                        ]
                                    ],
                                    tree,
                                )

                                for filename, suffix in (
                                    ('validation.json', '-validation.json'),
                                    ('certificate.der', '-signer.der'),
                                    ('signed-rgb133.ko', '-signed-rgb133.ko'),
                                ):
                                    if (validation / filename).is_file():
                                        artifact(manifest, validation / filename, name + suffix)

                            readiness_input(manifest, name, source_metadata)

                persist(manifest)

            benchmark = SOURCE / 'scripts/rgb133-benchmark-probe-cache.py'

            if benchmark.is_file():
                run_stage(
                    manifest,
                    flavor + '-probe-cache',
                    [
                        [
                            'python', str(benchmark),
                            '--kernel-build', str(build),
                            '--kernel-source', str(build),
                            '--compiler', 'gcc', '--probes', '12',
                        ]
                    ],
                    SOURCE,
                )

        build_apps(manifest)
        failed = any(stage['status'] == 'failed' for stage in manifest['stages'])
        unsupported = any(stage['status'] == 'unsupported' for stage in manifest['stages'])
        manifest['coverage_complete'] = 'user' in modes and not unsupported and not failed
        manifest['status'] = 'failed' if failed else ('incomplete' if unsupported else 'passed')

    except Exception as exc:
        manifest['status'] = 'failed'
        manifest['error'] = str(exc)

    finally:
        manifest['finished_at'] = int(time.time())
        persist(manifest)

    print(json.dumps(manifest, indent=2))
    return 0 if manifest['status'] == 'passed' else 2


if __name__ == '__main__':
    sys.exit(main())
