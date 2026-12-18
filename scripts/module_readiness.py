#!/usr/bin/env python3
"""Check a kernel module against its build logs, kernel configuration and hardware records."""

import argparse
import hashlib
import json
import re
from pathlib import Path

HARDWARE_CHECKS = ('module_load', 'capture', 'stream_restart', 'signal_change', 'dma_quiesce')
ARTIFACTS = ('build_log', 'kernel_config', 'module', 'source_archive')

MITIGATIONS = {
    'ibt': ('CONFIG_X86_KERNEL_IBT',),
    'rethunk': ('CONFIG_MITIGATION_RETHUNK', 'CONFIG_RETHUNK'),
    'retpoline': ('CONFIG_MITIGATION_RETPOLINE', 'CONFIG_RETPOLINE'),
}

ACTIONS = {
    'ibt': 'Rebuild affected source or obtain vendor objects built with the target IBT/ENDBR requirements; rebuild and rerun objtool.',
    'rethunk': 'Rebuild affected source or obtain vendor objects built with the target return-thunk requirements; rebuild and rerun objtool.',
    'retpoline': 'Rebuild affected source or obtain vendor objects built with the target indirect-branch mitigations; rebuild and rerun objtool.',
    'stack': 'Resolve the named stack/unwind diagnostics in source or obtain corrected vendor objects.',
    'unreachable': 'Review the named control-flow diagnostics with vendor source; obtain corrected objects.',
    'objtool_unknown': 'Review the unclassified objtool diagnostic before admitting this module.',
}


def digest(path):
    result = hashlib.sha256()

    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)

    return result.hexdigest()


def read_json(path):
    result = json.loads(Path(path).read_text())

    if not isinstance(result, dict):
        raise ValueError('JSON object required')

    return result


def classify_warnings(text, mitigations):
    groups = {}

    for number, line in enumerate(text.splitlines(), 1):
        if not re.search(r'\bobjtool:', line, re.I):
            continue

        lower = line.lower()

        if 'endbr' in lower or 'ibt' in lower:
            category = 'ibt'

        elif 'rethunk' in lower or 'naked' in lower and 'return' in lower:
            category = 'rethunk'

        elif 'retpoline' in lower or 'indirect' in lower and ('jump' in lower or 'call' in lower):
            category = 'retpoline'

        elif 'stack' in lower or 'unwind' in lower:
            category = 'stack'

        elif 'unreachable' in lower:
            category = 'unreachable'

        else:
            category = 'objtool_unknown'

        group = groups.setdefault(
            category,
            {
                'category': category,
                'count': 0,
                'blocking': True,
                'target_requires_mitigation': mitigations.get(category),
                'action': ACTIONS[category],
                'examples': [],
            },
        )

        group['count'] += 1

        if len(group['examples']) < 5:
            group['examples'].append({'line': number, 'text': line[:1000]})

    return list(groups.values())


def check(manifest_path, files, kernel_release, source_commit=None, hardware_evidence=None):
    issues = []

    def block(category, message, action):
        issues.append({'category': category, 'message': message, 'action': action})

    def load(path, label):
        try:
            return read_json(path)

        except (OSError, ValueError, UnicodeError) as error:
            block(
                'provenance',
                f'{label}: {error}',
                'Supply the selected build manifest or evidence JSON.',
            )

            return {}

    manifest = load(manifest_path, 'manifest')
    hashes = {}
    recorded = manifest.get('sha256', {})

    if not isinstance(recorded, dict):
        recorded = {}

    for key in ARTIFACTS:
        try:
            path = Path(files[key])

            if not path.is_file() or not path.stat().st_size:
                raise ValueError('nonempty regular artifact required')

            hashes[key] = digest(path)

            if recorded.get(key) != hashes[key]:
                block(
                    'provenance',
                    f'{key} SHA256 missing or mismatched',
                    'Use artifacts and hashes from the same selected build; do not relabel stale results.',
                )

        except (KeyError, OSError, ValueError) as error:
            block(
                'provenance',
                f'{key}: {error}',
                'Preserve and supply this artifact from the selected build.',
            )

    if manifest.get('schema') != 1 or manifest.get('kernel_release') != kernel_release:
        block(
            'provenance',
            'Manifest schema or target kernel identity mismatch',
            'Select the matching schema-1 build record.',
        )

    if source_commit is not None and manifest.get('source_commit') != source_commit:
        block(
            'provenance',
            'Source commit metadata mismatch',
            'Select matching source metadata; archive SHA256 binds actual content.',
        )

    commit = manifest.get('source_commit')

    if commit is not None and (
        not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit)
    ):
        block(
            'provenance',
            'Invalid source commit metadata',
            'Record the actual source base revision or omit unknown metadata.',
        )

    build = manifest.get('build', {})

    if not isinstance(build, dict):
        build = {}

    if (
        build.get('status') != 'passed'
        or build.get('complete') is not True
        or not isinstance(build.get('stage'), str)
        or not build['stage'].strip()
    ):
        block(
            'build',
            'Selected build has no complete successful result',
            'Complete the selected module build and preserve its full log.',
        )

    signing = manifest.get('signing', {})

    if not isinstance(signing, dict):
        signing = {}

    signing_status = signing.get('status', 'unknown')

    if signing_status not in ('verified', 'unsigned', 'unknown'):
        block(
            'signing',
            'Invalid signing result',
            'Record verified, unsigned, or unknown separately from build success.',
        )

    config, log = {}, ''

    try:
        for line in Path(files['kernel_config']).read_text().splitlines():
            match = re.fullmatch(r'(CONFIG_\w+)=(y|m|n)', line)
            disabled = re.fullmatch(r'# (CONFIG_\w+) is not set', line)

            if match or disabled:
                name, value = (
                    (match.group(1), match.group(2)) if match else (disabled.group(1), 'n')
                )

                if name in config and config[name] != value:
                    raise ValueError(f'conflicting config entry {name}')

                config[name] = value

        log = Path(files['build_log']).read_text(errors='replace')

    except (OSError, KeyError, ValueError) as error:
        block(
            'configuration', str(error), 'Supply the complete target kernel config and build log.'
        )

    mitigations = {}

    for category, names in MITIGATIONS.items():
        values = [config[name] for name in names if name in config]
        mitigations[category] = any(value == 'y' for value in values) if values else None

        if not values:
            block(
                'configuration',
                f'{category} setting absent from target config',
                'Preserve the actual target .config, including disabled settings.',
            )

    if config.get('CONFIG_MODULE_SIG_FORCE') == 'y' and signing_status != 'verified':
        block(
            'signing',
            'Target requires a signature but no verified signature is recorded',
            'Verify the selected module signature and target trust before deployment.',
        )

    if re.search(r'\b(?:fatal )?error:|^make(?:\[\d+\])?:.*\*\*\*', log, re.I | re.M):
        block(
            'build',
            'Build log contains an error despite recorded result',
            'Resolve build errors and collect a fresh complete log.',
        )

    try:
        module = Path(files['module']).read_bytes()
        versions = set(re.findall(rb'\bvermagic=([^\0\n]+)', module))
        version = next(iter(versions)).split() if len(versions) == 1 else []

        if (
            not module.startswith(b'\x7fELF')
            or not version
            or version[0].decode() != kernel_release
        ):
            raise ValueError('ELF module/vermagic does not identify the selected kernel')

    except (OSError, KeyError, ValueError, UnicodeError) as error:
        block(
            'provenance',
            str(error),
            'Supply the uncompressed .ko for this exact kernel; signing alone does not establish identity.',
        )

    warnings = classify_warnings(log, mitigations)

    if warnings:
        block(
            'hardening',
            f'{sum(w["count"] for w in warnings)} unresolved objtool diagnostics',
            'Resolve the categorized diagnostics. Do not disable kernel hardening or rewrite vendor machine code to silence them.',
        )

    hardware = {'status': 'unverified', 'independently_verified': False, 'checks': {}}

    if hardware_evidence is None:
        block(
            'hardware',
            'No hardware evidence supplied',
            'Run and preserve the named hardware checks for this exact artifact and device.',
        )

    else:
        evidence = load(hardware_evidence, 'hardware evidence')
        before = len(issues)

        if (
            evidence.get('schema') != 1
            or evidence.get('kernel_release') != kernel_release
            or evidence.get('sha256') != hashes
            or any(
                not isinstance(evidence.get(k), str) or not evidence[k].strip()
                for k in ('run_id', 'device', 'tested_at')
            )
        ):
            block(
                'hardware',
                'Hardware evidence identity or run metadata mismatch',
                'Attest the tested artifact hashes, kernel, device and run identity.',
            )

        checks = evidence.get('checks', {})

        if not isinstance(checks, dict):
            checks = {}

        base = Path(hardware_evidence).resolve().parent

        for name in HARDWARE_CHECKS:
            entry = checks.get(name, {})

            if not isinstance(entry, dict):
                entry = {}

            hardware['checks'][name] = entry.get('status', 'missing')

            try:
                relative = entry.get('log')

                if entry.get('status') != 'passed' or not isinstance(relative, str) or not relative:
                    raise ValueError('passed status and evidence log required')

                path = (base / relative).resolve()

                if (
                    Path(relative).is_absolute()
                    or not path.is_relative_to(base)
                    or not path.is_file()
                    or not path.stat().st_size
                ):
                    raise ValueError('nonempty evidence log must stay inside sidecar directory')

                if digest(path) != entry.get('sha256'):
                    raise ValueError('evidence log SHA256 mismatch')

            except (OSError, ValueError) as error:
                block(
                    'hardware',
                    f'{name}: {error}',
                    'Preserve the actual operator test log and its SHA256; a passed label alone is insufficient.',
                )

        if len(issues) == before:
            hardware['status'] = 'operator_attested'
            hardware['device'] = evidence['device']
            hardware['run_id'] = evidence['run_id']

    return {
        'schema': 1,
        'ready': not issues,
        'deployability': 'blocked' if issues else 'attested_ready',
        'identity': {'kernel_release': kernel_release, 'source_commit': commit, 'sha256': hashes},
        'build': {'recorded_status': build.get('status', 'unknown'), 'stage': build.get('stage')},
        'signing': {'recorded_status': signing_status, 'independently_verified': False},
        'mitigations': mitigations,
        'warnings': warnings,
        'hardware': hardware,
        'issues': issues,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)

    for name in ARTIFACTS:
        parser.add_argument('--' + name.replace('_', '-'), required=True, type=Path)

    parser.add_argument('--kernel-release', required=True)
    parser.add_argument('--source-commit')
    parser.add_argument('--hardware-evidence', type=Path)
    args = parser.parse_args()
    result = check(
        args.manifest,
        {name: getattr(args, name) for name in ARTIFACTS},
        args.kernel_release,
        args.source_commit,
        args.hardware_evidence,
    )

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result['ready'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
