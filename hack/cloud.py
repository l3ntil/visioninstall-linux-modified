#!/usr/bin/env python3
"""Build on a temporary Linode instance and remove it on exit."""

import argparse
import base64
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

API_BASE = 'https://api.linode.com/v4/'
MANAGED_TAG = 'visioninstall-build'
ROOT = Path(__file__).resolve().parents[1]


class APIError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f'Linode API returned HTTP {status}')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect could expose the token or instance metadata.
        return None


class API:
    def __init__(self):
        self.token = os.environ.get('LINODE_TOKEN') or os.environ.get('LINODE_API_TOKEN')

        if not self.token or any(ch.isspace() for ch in self.token):
            raise RuntimeError('Set LINODE_TOKEN or LINODE_API_TOKEN')

        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method, path, body=None):
        # Retrying a lost POST response could create a second VM.
        req = urllib.request.Request(
            API_BASE + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'},
            method=method,
        )

        try:
            with self.opener.open(req, timeout=60) as response:
                data = response.read()
                return json.loads(data) if data else {}

        except urllib.error.HTTPError as exc:
            # The response can echo private instance data.
            exc.close()
            raise APIError(exc.code) from None

    def instances(self):
        page = 1

        while True:
            data = self.request('GET', f'linode/instances?page={page}&page_size=100')
            yield from data['data']

            if page >= data['pages']:
                break

            page += 1


def save(path, value):
    path = Path(path)
    tmp = tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False)

    try:
        with tmp:
            json.dump(value, tmp, indent=2)
            tmp.write('\n')

        os.replace(tmp.name, path)

    finally:
        Path(tmp.name).unlink(missing_ok=True)


def tags_for(state):
    return [MANAGED_TAG, 'run-' + state['run_id'], 'expires-' + str(state['expires_at'])]


def owns(instance, state):
    tags = instance.get('tags', [])
    return (
        instance['id'] == state['instance_id']
        and instance['label'] == state['label']
        and set(tags_for(state)).issubset(tags)
        and sum(t.startswith('run-') for t in tags) == 1
        and sum(t.startswith('expires-') for t in tags) == 1
    )


def recover(api, state, path):
    """Resolve an uncertain create response without adopting a pre-existing VM."""

    matches = [
        i
        for i in api.instances()
        if i['label'] == state['label'] and set(tags_for(state)).issubset(i.get('tags', []))
    ]

    if len(matches) > 1:
        raise RuntimeError('Multiple matching owned instances; refusing ambiguous cleanup')

    if matches:
        state['instance_id'] = matches[0]['id']

        # Cleanup can still use the instance ID in memory if the disk is full.
        try:
            save(path, state)

        except OSError as exc:
            print(f'Cannot save recovered identity: {exc}', file=sys.stderr)


def destroy(api, state, path):
    run_id = state.get('run_id')

    if (
        not isinstance(run_id, str)
        or not re.fullmatch('[0-9a-f]{32}', run_id)
        or state.get('label') != 'visionbuild-' + run_id
        or type(state.get('expires_at')) is not int
        or not re.fullmatch('[0-9]{10}', str(state['expires_at']))
        or (
            state.get('instance_id') is not None
            and (type(state['instance_id']) is not int or state['instance_id'] < 1)
        )
    ):
        raise RuntimeError('Invalid builder identity; refusing cleanup')

    if not state.get('instance_id') and state.get('create_attempted'):
        recover(api, state, path)

        if not state.get('instance_id') and state.get('creation_uncertain'):
            raise RuntimeError('Creation outcome uncertain; retry cleanup and run TTL sweep')

    if not state.get('instance_id'):
        state['cleanup'] = 'not-created'
        save(path, state)
        return

    endpoint = f"linode/instances/{int(state['instance_id'])}"

    try:
        instance = api.request('GET', endpoint)

    except APIError as exc:
        if exc.status != 404:
            raise

    else:
        if not owns(instance, state):
            raise RuntimeError('Instance ownership mismatch; refusing deletion')

        api.request('DELETE', endpoint)
        # Linode can accept a deletion before the VM disappears.
        deadline = time.monotonic() + 180

        while True:
            try:
                api.request('GET', endpoint)

            except APIError as exc:
                if exc.status == 404:
                    break

                raise

            if time.monotonic() >= deadline:
                raise RuntimeError('Deletion not confirmed before timeout')

            time.sleep(3)

    state['cleanup'] = 'deleted'
    save(path, state)


def bootstrap(private, public, run_id):
    return {
        'ssh_deletekeys': True,
        'ssh_pwauth': False,
        'disable_root': False,
        'ssh_keys': {'ed25519_private': private, 'ed25519_public': public},
        'write_files': [
            {'path': '/root/vision-build-owner', 'permissions': '0600', 'content': run_id + '\n'},
            {
                'path': '/etc/pacman.d/mirrorlist',
                'permissions': '0644',
                'content': 'Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n'
                'Server = https://mirrors.kernel.org/archlinux/$repo/os/$arch\n',
            },
        ],
        'runcmd': [['systemctl', 'restart', 'sshd']],
    }


def install_packages(ssh, log):
    command = (
        'pacman -Sy --disable-download-timeout --noconfirm archlinux-keyring && '
        'pacman -Syu --disable-download-timeout --noconfirm --needed base-devel linux '
        'linux-headers linux-lts linux-lts-headers python rsync pahole kmod clang llvm '
        'lld qt6-base cairo alsa-lib git openssl zstd'
    )

    for attempt in range(1, 4):
        log.write(f'Package upgrade attempt {attempt}/3\n'.encode())
        log.flush()
        # Retry only a normal pacman failure. A lost SSH session may leave it running.
        result = subprocess.run(ssh + [command], stdout=log, stderr=subprocess.STDOUT, timeout=600)

        if result.returncode == 0:
            return

        if result.returncode != 1:
            raise RuntimeError(f'Package upgrade/SSH exited {result.returncode}')

        if attempt < 3:
            time.sleep(5 * attempt)

    raise RuntimeError('Package upgrade failed after 3 attempts; see packages.log')


def ssh_command(keys, address):
    ipaddress.IPv4Address(address)
    return [
        'ssh', '-F', '/dev/null', '-i', str(keys / 'client'),
        '-o', 'IdentitiesOnly=yes',
        '-o', 'BatchMode=yes',
        '-o', 'StrictHostKeyChecking=yes',
        '-o', 'HostKeyAlgorithms=ssh-ed25519',
        '-o', 'GlobalKnownHostsFile=/dev/null',
        '-o', 'UserKnownHostsFile=' + str(keys / 'known_hosts'),
        '-o', 'ConnectTimeout=10',
        '-o', 'ServerAliveInterval=15',
        '-o', 'ServerAliveCountMax=3',
        'root@' + address,
    ]


def snapshot(source, destination, patch):
    """Upload a fixed source snapshot, excluding Git and generated output."""

    patch = patch.resolve()
    spec = importlib.util.spec_from_file_location('vision', ROOT / 'scripts/vision.py')
    vision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vision)

    def keep(info):
        if info.name == 'driver/' + vision.MARKER:
            return None

        if not (info.isfile() or info.isdir()):
            raise RuntimeError('Unexpected link or special file: ' + info.name)

        info.uid = info.gid = 0
        info.uname = info.gname = ''
        return info

    with tempfile.TemporaryDirectory(prefix='vision-cloud-source-') as tmp:
        prepared = Path(tmp) / 'driver'
        vision.copy_source(source, prepared)
        vision.verify_patch(source, patch, prepared=prepared)

        with tarfile.open(destination, 'w:gz', compresslevel=1) as archive:
            archive.add(prepared, arcname='driver', filter=keep)

            # Only the files below may leave the checkout.
            for name in (
                'scripts/package.py',
                'hack/cloud-package-check.py',
                'driver.lock.json',
                'driver.patch',
            ):
                path = patch if name == 'driver.patch' else ROOT / name

                if not path.is_file() or path.resolve() != path:
                    raise RuntimeError('Missing or linked helper: ' + name)

                archive.add(path, arcname=name, recursive=False, filter=keep)

    with destination.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def assess_modules(output, manifest):
    """Check each built module against its kernel configuration."""

    spec = importlib.util.spec_from_file_location(
        'module_readiness', ROOT / 'scripts/module_readiness.py'
    )

    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    assessments = {}

    for stage in manifest.get('stages', []):
        name = stage['name']

        if name not in ('current-normal', 'lts-normal') or stage['status'] != 'passed':
            continue

        evidence = output / (name + '-readiness-input.json')

        try:
            record = json.loads(evidence.read_text())

            if record['build']['stage'] != name:
                raise ValueError('Readiness evidence belongs to another build stage')

            files = {'source_archive': output / 'source.tar.gz'}

            for key in ('module', 'build_log', 'kernel_config'):
                filename = record['files'][key]

                if (
                    not isinstance(filename, str)
                    or not re.fullmatch(r'[A-Za-z0-9_.-]+', filename)
                    or filename not in manifest['artifacts']
                ):
                    raise ValueError('Invalid readiness artifact path')

                files[key] = output / filename

            result = checker.check(evidence, files, stage['kernel_release'])

        except (OSError, ValueError, KeyError, TypeError) as exc:
            result = {
                'schema': 1,
                'ready': False,
                'deployability': 'blocked',
                'issues': [
                    {
                        'category': 'provenance',
                        'message': str(exc),
                        'action': 'Preserve complete matching readiness artifacts from this build.',
                    }

                ],
            }

        filename = name + '-readiness.json'
        save(output / filename, result)
        assessments[name] = {
            'deployability': result['deployability'],
            'report': filename,
            'sha256': hashlib.sha256((output / filename).read_bytes()).hexdigest(),
        }

    manifest['readiness'] = assessments


def build(args):
    source = args.source.resolve()
    patch = args.patch.resolve()

    if not (source / 'Makefile').is_file():
        raise RuntimeError('Prepared driver source missing; run make init first')

    if args.build_timeout <= 0 or args.build_timeout >= args.ttl_hours * 3600:
        raise RuntimeError('Build timeout must be positive and shorter than the builder lifetime')

    for executable in ('ssh', 'ssh-keygen', 'git'):
        if not shutil.which(executable):
            raise RuntimeError('Required executable missing: ' + executable)

    api = API()
    image = api.request('GET', 'images/linode/arch')

    if 'cloud-init' not in image.get('capabilities', []):
        raise RuntimeError('Arch image lacks cloud-init; cannot establish trusted SSH')

    run_id = uuid.uuid4().hex
    output = args.output.resolve() / run_id
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    state_path = output / 'state.json'
    state = {
        'schema': 1,
        'run_id': run_id,
        'label': 'visionbuild-' + run_id,
        'expires_at': int(time.time()) + args.ttl_hours * 3600,
        'instance_id': None,
        'cleanup': 'pending',
        'status': 'starting',
        'normal_only': args.normal_only,
        'image': image,
        'region': args.region,
        'type': args.type,
        'started_at': int(time.time()),
    }

    save(state_path, state)
    print('Cloud run state: ' + str(state_path), flush=True)
    failed = None

    try:
        with tempfile.TemporaryDirectory(prefix='vision-cloud-') as tmp:
            keys = Path(tmp)

            for name in ('client', 'host'):
                subprocess.run(
                    ['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(keys / name)],
                    check=True,
                )

            public = (keys / 'host.pub').read_text().strip()
            config = bootstrap((keys / 'host').read_text(), public, run_id)
            archive = keys / 'source.tar.gz'
            state['source_archive_sha256'] = snapshot(source, archive, patch)
            shutil.copyfile(archive, output / 'source.tar.gz')
            state['source_commit'] = subprocess.check_output(
                ['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True
            ).strip()
            state['patch_sha256'] = hashlib.sha256(patch.read_bytes()).hexdigest()

            if (ROOT / 'driver.lock.json').is_file():
                state['source_lock'] = json.loads((ROOT / 'driver.lock.json').read_text())

            revision = subprocess.run(
                ['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], capture_output=True, text=True
            )

            state['revision'] = revision.stdout.strip() if revision.returncode == 0 else None
            state['controller_python'] = sys.version
            state['controller_ssh'] = subprocess.run(
                ['ssh', '-V'], capture_output=True, text=True
            ).stderr.strip()
            runner = (ROOT / 'hack/cloud-remote.py').read_bytes()
            state['remote_runner_sha256'] = hashlib.sha256(runner).hexdigest()
            save(state_path, state)
            state.update(create_attempted=True, creation_uncertain=True)
            save(state_path, state)
            vm = api.request(
                'POST',
                'linode/instances',
                {
                    'label': state['label'],
                    'type': args.type,
                    'region': args.region,
                    'image': 'linode/arch',
                    'booted': True,
                    'tags': tags_for(state),
                    'authorized_keys': [(keys / 'client.pub').read_text().strip()],
                    'root_pass': secrets.token_urlsafe(48),
                    'metadata': {
                        'user_data': base64.b64encode(
                            ('#cloud-config\n' + json.dumps(config)).encode()
                        ).decode()
                    },
                },
            )

            state['instance_id'] = vm['id']
            state['creation_uncertain'] = False
            state['address'] = str(
                next(ip for ip in vm['ipv4'] if ipaddress.ip_address(ip).is_global)
            )

            save(state_path, state)
            (keys / 'known_hosts').write_text(state['address'] + ' ' + public + '\n')
            ssh = ssh_command(keys, state['address'])
            deadline = time.monotonic() + 600

            with (output / 'bootstrap.log').open('wb') as log:
                while True:
                    # runcmd restarts sshd after writing the ownership marker.
                    probe = subprocess.run(
                        ssh
                        + [
                            'test -f /var/lib/cloud/instance/boot-finished && cat /root/vision-build-owner'
                        ],
                        stdout=subprocess.PIPE,
                        stderr=log,
                        timeout=60,
                    )

                    if probe.returncode == 0 and probe.stdout.decode().strip() == run_id:
                        break

                    if time.monotonic() >= deadline:
                        raise RuntimeError('Trusted SSH bootstrap timed out; see bootstrap.log')

                    time.sleep(5)

            with archive.open('rb') as payload:
                subprocess.run(
                    ssh + ['cat > /root/source.tar.gz'], stdin=payload, check=True, timeout=600
                )

            metadata = json.dumps(
                {
                    key: state[key]
                    for key in (
                        'source_commit',
                        'source_archive_sha256',
                        'patch_sha256',
                        'normal_only',
                    )
                }

            ).encode()
            subprocess.run(
                ssh + ['cat > /root/source-metadata.json'], input=metadata, check=True, timeout=60
            )

            subprocess.run(
                ssh + ['cat > /root/cloud-remote.py'], input=runner, check=True, timeout=60
            )

            with (output / 'packages.log').open('wb') as log:
                install_packages(ssh, log)

            state['status'] = 'compiling'
            save(state_path, state)
            result = None
            runner_error = None

            try:
                with (output / 'runner.log').open('wb') as log:
                    result = subprocess.run(
                        ssh + ['python /root/cloud-remote.py'],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=args.build_timeout,
                    )

            except (subprocess.TimeoutExpired, OSError) as exc:
                runner_error = exc

            # The guest writes the manifest before each stage so partial logs survive a timeout.
            read_result = 'runuser -u builder -- cat /builds/results/'
            manifest_result = subprocess.run(
                ssh + [read_result + 'manifest.json'], capture_output=True, check=True, timeout=60
            )

            manifest = json.loads(manifest_result.stdout)
            manifest['provenance'] = {
                key: state.get(key)
                for key in (
                    'run_id', 'instance_id',
                    'source_archive_sha256', 'patch_sha256',
                    'revision', 'image', 'source_lock',
                    'controller_python', 'controller_ssh', 'remote_runner_sha256',
                )
            }

            fetch_errors = []

            for name in manifest['artifacts']:
                if not re.fullmatch(r'[A-Za-z0-9_.-]+\.(?:log|ko|json|der)', name) or name in (
                    'state.json',
                    'manifest.json',
                ):
                    raise RuntimeError('Invalid remote artifact name')

                with (output / name).open('xb') as target:
                    fetched = subprocess.run(
                        ssh + [read_result + shlex.quote(name)], stdout=target, timeout=180
                    )

                if fetched.returncode:
                    fetch_errors.append(name)

                expected = manifest.get('sha256', {}).get(name)

                if hashlib.sha256((output / name).read_bytes()).hexdigest() != expected:
                    fetch_errors.append(name + ': checksum mismatch')

            if fetch_errors:
                manifest['fetch_errors'] = fetch_errors

            if runner_error:
                manifest['controller_error'] = str(runner_error)

            save(output / 'manifest.json', manifest)

            if not runner_error and not fetch_errors:
                assess_modules(output, manifest)

            save(output / 'manifest.json', manifest)
            state['status'] = manifest['status']

            if runner_error or fetch_errors or result.returncode or manifest['status'] != 'passed':
                if state['status'] in ('passed', 'running'):
                    state['status'] = 'failed'

                failed = RuntimeError(
                    'Remote matrix ' + manifest['status'] + '; see manifest.json and runner.log'
                )

    except BaseException as exc:
        state['status'] = 'failed'
        failed = exc

    finally:
        state['finished_at'] = int(time.time())

        if failed:
            state['error'] = str(failed)

        # A failed state write must not prevent VM cleanup.
        try:
            destroy(api, state, state_path)

        except Exception as exc:
            state['cleanup'] = 'failed'
            state['cleanup_error'] = str(exc)
            print('CLEANUP FAILED: retry destroy --state ' + str(state_path), file=sys.stderr)
            save(state_path, state)
            failed = failed or exc

    if failed:
        raise RuntimeError(str(failed))

    print('Cloud artifacts: ' + str(output), flush=True)


def sweep(args):
    api = API()
    failures = []
    args.output.mkdir(parents=True, exist_ok=True)

    # Deleting while walking provider pages changes offsets and can skip resources.
    for vm in list(api.instances()):
        tags = vm.get('tags', [])
        match = re.fullmatch(r'visionbuild-([0-9a-f]{32})', vm['label'])
        expiries = [t[8:] for t in tags if re.fullmatch(r'expires-[0-9]{10}', t)]

        if MANAGED_TAG not in tags or not match or len(expiries) != 1:
            continue

        if int(expiries[0]) >= time.time() or 'run-' + match[1] not in tags:
            continue

        state = {
            'instance_id': vm['id'],
            'label': vm['label'],
            'run_id': match[1],
            'expires_at': int(expiries[0]),
        }

        path = args.output / (match[1] + '.json')
        save(path, state)

        try:
            destroy(api, state, path)

        except Exception as exc:
            failures.append(str(exc))

    if failures:
        raise RuntimeError('; '.join(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    builder = commands.add_parser('build')
    builder.add_argument('--source', type=Path, required=True)
    builder.add_argument('--patch', type=Path, default=ROOT / 'driver.patch')
    builder.add_argument('--output', type=Path, required=True)
    builder.add_argument('--region', default='us-mia')
    builder.add_argument('--type', default='g6-standard-2')
    builder.add_argument('--ttl-hours', type=int, choices=range(1, 25), default=3)
    builder.add_argument('--build-timeout', type=int, default=3600)
    builder.add_argument(
        '--normal-only',
        action='store_true',
        help='Request only the normal target supplied by the vendor',
    )

    cleaner = commands.add_parser('destroy')
    cleaner.add_argument('--state', type=Path, required=True)
    sweeper = commands.add_parser('sweep')
    sweeper.add_argument('--output', type=Path, default=Path('artifacts/cloud-cleanup'))
    assessor = commands.add_parser('assess', help='Offline module readiness; no provider access')
    assessor.add_argument('--run', type=Path, required=True)
    args = parser.parse_args()

    def terminate(signum, frame):
        raise RuntimeError('Interrupted by signal ' + str(signum))

    signal.signal(signal.SIGTERM, terminate)

    try:
        if args.command == 'build':
            build(args)

        elif args.command == 'destroy':
            state = json.loads(args.state.read_text())
            destroy(API(), state, args.state)

        elif args.command == 'assess':
            manifest = json.loads((args.run / 'manifest.json').read_text())
            assess_modules(args.run, manifest)
            save(args.run / 'manifest.json', manifest)
            print(json.dumps(manifest['readiness'], indent=2))

            if not manifest['readiness'] or any(
                item['deployability'] != 'attested_ready' for item in manifest['readiness'].values()
            ):
                return 1

        else:
            sweep(args)

    except (Exception, KeyboardInterrupt) as exc:
        print('Cloud build error: ' + str(exc), file=sys.stderr)
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
