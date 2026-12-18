#!/usr/bin/env python3
"""Report VisionRGB-E2S endpoints and their PCI bridges as JSON."""

import argparse
import json
import os
import re
from pathlib import Path

PCI_DEVICES = Path('/sys/bus/pci/devices')
BDF = re.compile(r'[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]')

# The E2 and E2S share a PCI ID but have different subsystem IDs.
E2S = ('dada:0150', 'dada:1150')


def read_id(node, prefix=''):
    fields = []

    for name in ('vendor', 'device'):
        value = (node / (prefix + name)).read_text(encoding='ascii').strip()

        if not re.fullmatch(r'0x[0-9a-fA-F]{4}', value):
            raise ValueError('invalid PCI ID')

        fields.append(value[2:].lower())

    return ':'.join(fields)


def command_bits(node):
    # Read only COMMAND. Buffering could touch adjacent registers.
    with (node / 'config').open('rb', buffering=0) as stream:
        raw = os.pread(stream.fileno(), 2, 4)

    if len(raw) != 2 or raw == b'\xff\xff':
        raise ValueError('unavailable PCI command')

    value = int.from_bytes(raw, 'little')
    return {
        'value': f'0x{value:04x}',
        'memory_enabled': bool(value & 2),
        'bus_master_enabled': bool(value & 4),
    }


def describe(node, pci_id, read_command, issues):
    info = {'pci_id': pci_id, 'driver': None, 'binding': 'unknown', 'runtime_status': None}

    try:
        info['driver'] = Path(os.readlink(node / 'driver')).name
        info['binding'] = 'bound'

    except FileNotFoundError:
        try:
            if node.is_dir():
                info['binding'] = 'unbound'

        except OSError:
            pass

    except OSError:
        pass

    if info['binding'] == 'unknown':
        issues.append(f'{node.name}: driver binding unavailable')

    try:
        status = (node / 'power/runtime_status').read_text(encoding='ascii').strip()

        if status not in ('active', 'suspended', 'suspending', 'resuming', 'unsupported', 'error'):
            raise ValueError('unknown runtime status')

        info['runtime_status'] = status

    except (OSError, ValueError):
        issues.append(f'{node.name}: runtime status unavailable')

    if read_command:
        info['command'] = None

        if info['runtime_status'] != 'active':
            issues.append(f'{node.name}: skipped COMMAND without active runtime status')

        else:
            try:
                info['command'] = command_bits(node)

            except (OSError, ValueError):
                issues.append(f'{node.name}: COMMAND unavailable')

    return info


def collect(devices=PCI_DEVICES, read_command=False):
    issues, endpoints, bridges = [], {}, {}
    result = {
        'schema': 1,
        'command_requested': read_command,
        'endpoints': endpoints,
        'bridges': bridges,
        'incomplete_reads': issues,
        'interpretation': (
            'One snapshot cannot establish DMA or image delivery. '
            'A clear bus-master bit can be normal when unbound.'
        ),
    }

    try:
        entries = sorted(devices.iterdir())

    except OSError:
        issues.append('Linux PCI sysfs unavailable')
        return result

    for entry in entries:
        if not BDF.fullmatch(entry.name):
            continue

        try:
            pci_id = read_id(entry)

            if pci_id != E2S[0] or read_id(entry, 'subsystem_') != E2S[1]:
                continue

            node = entry.resolve(strict=True)

        except (OSError, ValueError, RuntimeError):
            issues.append(f'{entry.name}: PCI identification incomplete')
            continue

        info = describe(node, pci_id, read_command, issues)
        endpoints[entry.name] = info
        info['subsystem_id'] = E2S[1]
        info['upstream_nearest_first'] = []

        for parent in node.parents:
            if not BDF.fullmatch(parent.name):
                break

            info['upstream_nearest_first'].append(parent.name)

            if parent.name in bridges:
                continue

            try:
                bridge_id = read_id(parent)

            except (OSError, ValueError):
                bridge_id = None
                issues.append(f'{parent.name}: upstream PCI ID unavailable')

            bridges[parent.name] = describe(parent, bridge_id, read_command, issues)

    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--command',
        action='store_true',
        help=(
            'Also read PCI COMMAND for endpoints and upstream bridges reporting active. '
            'Config reads can affect runtime power management if the state changes.'
        ),
    )

    report = collect(read_command=parser.parse_args().command)
    print(json.dumps(report, indent=2))

    if report['incomplete_reads']:
        return 2

    return 0 if report['endpoints'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
