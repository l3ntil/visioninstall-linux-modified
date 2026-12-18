#!/usr/bin/env python3
"""Verify module signing, staging and rollback on the build guest."""

import argparse
import gzip
import hashlib
import importlib.util
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

MAGIC = b'~Module signature appended~\n'


def command(argv, cwd=None):
    print('$ ' + ' '.join(map(str, argv)), flush=True)
    subprocess.run(list(map(str, argv)), cwd=cwd, check=True)


def split_signature(data):
    # Linux include/uapi/linux/module_signature.h: fixed 12-byte trailer before magic.
    trailer_end = len(data) - len(MAGIC)

    if not data.endswith(MAGIC) or trailer_end <= 12:
        raise ValueError('Missing Linux module signature trailer')

    algo, hash_id, kind, signer_len, key_id_len, padding, size = struct.unpack(
        '>BBBBB3sI', data[trailer_end - 12 : trailer_end]
    )

    if kind != 2 or signer_len or key_id_len or size <= 0 or size >= trailer_end - 12:
        raise ValueError('Invalid or unsupported PKCS#7 module signature trailer')

    start = trailer_end - 12 - size
    return data[:start], data[start : trailer_end - 12]


def verify_signature(module, certificate, work):
    payload, signature = split_signature(module.read_bytes())
    content = work / 'signed-content.bin'
    detached = work / 'signature.der'
    content.write_bytes(payload)
    detached.write_bytes(signature)
    # Pin the supplied certificate with -nointern. The self-signed certificate
    # has no chain to verify, but CMS still checks the signature.
    command(
        [
            'openssl', 'cms', '-verify', '-binary', '-inform', 'DER',
            '-in', detached,
            '-content', content,
            '-certfile', certificate,
            '-nointern', '-noverify', '-out', os.devnull,
        ]
    )

    return hashlib.sha256(payload).hexdigest()


def uncompressed(path):
    if path.name.endswith('.xz'):
        return lzma.decompress(path.read_bytes())

    if path.name.endswith('.gz'):
        return gzip.decompress(path.read_bytes())

    if path.name.endswith('.zst'):
        return subprocess.check_output(['zstd', '-d', '-q', '-c', str(path)])

    if path.name.endswith('.ko'):
        return path.read_bytes()

    raise ValueError('Unexpected installed module compression')


def package_roundtrip(staged_module, relative, work, version):
    spec = importlib.util.spec_from_file_location(
        'vision_package', Path(__file__).resolve().parents[1] / 'scripts/package.py'
    )

    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    source, stage, root = work / 'package-input', work / 'package-stage', work / 'target-root'
    source.mkdir()
    root.mkdir()
    destination = source / relative
    destination.parent.mkdir(parents=True)
    shutil.copyfile(staged_module, destination)
    package.stage(source, stage, version)
    original = root / relative
    original.parent.mkdir(parents=True)
    previous = b'pre-existing module fixture\n'
    original.write_bytes(previous)
    original.chmod(0o640)
    package.backup(root, stage / 'manifest.json', work / 'standalone-backup')
    package.install(root, stage, work / 'install-backup')

    if original.read_bytes() != staged_module.read_bytes():
        raise RuntimeError('Package installation did not reproduce staged module bytes')

    package.restore(root, work / 'install-backup')

    if original.read_bytes() != previous or original.stat().st_mode & 0o777 != 0o640:
        raise RuntimeError('Package restore did not reproduce original bytes and mode')

    package.restore(root, work / 'install-backup')  # Idempotent restoration.
    return {
        'installed_sha256': hashlib.sha256(staged_module.read_bytes()).hexdigest(),
        'backup_install_restore': 'passed',
        'target_root': str(root),
        'original_mode_restored': True,
    }


def module_version(source, module):
    header = (source / 'include/rgb133.h').read_text()
    expected = re.findall(
        r'^\s*#\s*define\s+RGB133_CHAR_VERSION\s+"([0-9][A-Za-z0-9._+-]{0,63})"', header, re.M
    )

    actual = subprocess.check_output(['modinfo', '-F', 'version', str(module)], text=True).strip()

    if len(expected) != 1 or actual != expected[0]:
        raise RuntimeError('Module version does not match selected vendor source')

    return actual


def validate(args):
    if os.geteuid() == 0:
        raise RuntimeError('Signing/staging validation must run as an unprivileged user')

    source, work, build = args.source.resolve(), args.output.resolve(), args.kernel_build.resolve()

    if not source.is_relative_to('/builds') or not work.is_relative_to('/builds'):
        raise RuntimeError('Validation source and output must be beneath /builds')

    if work.is_relative_to(build):
        raise RuntimeError('Validation output must be outside kernel headers')

    work.mkdir(mode=0o700, exist_ok=False)
    report = {
        'status': 'running',
        'kernel_release': args.kernel_release,
        'host_install_performed': False,
        'module_loaded': False,
    }

    try:
        module = source / 'rgb133.ko'
        report['unsigned_sha256'] = hashlib.sha256(module.read_bytes()).hexdigest()
        report['module_version'] = module_version(source, module)

        with tempfile.TemporaryDirectory(prefix='signing-', dir=work) as tmp:
            private = Path(tmp)
            key, cert = private / 'key.pem', work / 'certificate.pem'
            command(
                [
                    'openssl', 'req', '-new', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', key,
                    '-out', cert,
                    '-days', '1', '-subj', '/CN=VisionInstall-CI',
                ]
            )

            key.chmod(0o600)
            command(
                [
                    'openssl', 'x509',
                    '-in', cert,
                    '-outform', 'DER', '-out', work / 'certificate.der',
                ]
            )

            common = [
                'KERNEL_BUILD=' + str(build),
                'KERNELDIR=' + str(build.parent),
                'KERNELRELEASE=' + args.kernel_release,
            ]

            command(
                [
                    'make',
                    'sign-module',
                    'SIGN_MODULES=1',
                    'SIGN_KEY=' + str(key),
                    'SIGN_CERT=' + str(work / 'certificate.der'),
                ]
                + common,
                cwd=source,
            )

            verified_payload = verify_signature(module, cert, private)

            if verified_payload != report['unsigned_sha256']:
                raise RuntimeError('Signing changed the module payload')

            signer = subprocess.check_output(
                ['modinfo', '-F', 'signer', str(module)], text=True
            ).strip()

            if signer != 'VisionInstall-CI':
                raise RuntimeError('Signed module signer metadata differs from test certificate')

            report.update(
                signature='verified',
                signer=signer,
                signed_sha256=hashlib.sha256(module.read_bytes()).hexdigest(),
            )

            staged = work / 'kernel-stage'
            command(
                [
                    'make', 'modules_install',
                    'INSTALL_MOD_PATH=' + str(staged),
                    'INSTALL_MOD_DIR=extra',
                    'DEPMOD=false', 'SIGN_MODULES=0',
                ]
                + common,
                cwd=source,
            )

            candidates = [p for p in staged.rglob('rgb133.ko*') if p.is_file()]

            if len(candidates) != 1:
                raise RuntimeError('Expected one freshly staged module')

            installed = candidates[0]

            if uncompressed(installed) != module.read_bytes():
                raise RuntimeError('Staged module differs from verified signed module')

            report['staged_path'] = str(installed.relative_to(staged))
            report.update(
                package_roundtrip(
                    installed, installed.relative_to(staged), work, report['module_version']
                )
            )

            shutil.copyfile(module, work / 'signed-rgb133.ko')
            report['status'] = 'passed'

    except Exception as exc:
        report.update(status='failed', error=str(exc))
        raise

    finally:
        (work / 'validation.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--kernel-build', type=Path, required=True)
    parser.add_argument('--kernel-release', required=True)
    args = parser.parse_args()
    # Keep the signing key in a private directory.
    os.umask(0o077)
    validate(args)


if __name__ == '__main__':
    main()
