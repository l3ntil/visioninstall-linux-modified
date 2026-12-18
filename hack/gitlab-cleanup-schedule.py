#!/usr/bin/env python3
"""Check or configure the hourly GitLab cleanup schedule."""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

DESCRIPTION = '[visioninstall:cloud-cleanup:v1] Hourly expired cloud cleanup'
CRON = '17 * * * *'


class ScheduleError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class API:
    def __init__(self, url, token):
        parsed = urlsplit(url)

        if (
            parsed.scheme != 'https'
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip('/') != '/api/v4'
        ):
            raise ScheduleError(
                'API URL must be HTTPS, end in /api/v4, and contain no credentials or query'
            )

        if not token or '\n' in token or '\r' in token:
            raise ScheduleError('A valid token environment variable is required')

        self.url, self.token = url.rstrip('/'), token
        self.opener = build_opener(NoRedirect())

    def page(self, method, path, data=None):
        body = None if data is None else json.dumps(data).encode()
        req = Request(
            self.url + path,
            data=body,
            method=method,
            headers={'PRIVATE-TOKEN': self.token, 'Content-Type': 'application/json'},
        )

        try:
            with self.opener.open(req, timeout=30) as response:
                return json.load(response), response.headers

        except HTTPError as exc:
            # Error bodies and exception strings may contain reflected credentials.
            exc.close()
            raise ScheduleError(
                f'GitLab API returned HTTP {exc.code}; no automatic write retry'
            ) from None

        except (URLError, TimeoutError, OSError):
            raise ScheduleError(
                'GitLab API connection failed; inspect with check before retrying setup'
            ) from None

        except (ValueError, UnicodeError):
            raise ScheduleError('GitLab API returned invalid JSON') from None

    def request(self, method, path, data=None):
        return self.page(method, path, data)[0]

    def list_all(self, path):
        entries, number = [], 1

        while True:
            batch, headers = self.page(
                'GET', path + '?' + urlencode({'per_page': 100, 'page': number})
            )

            if not isinstance(batch, list):
                raise ScheduleError('GitLab schedule listing is not an array')

            entries.extend(batch)
            next_page = headers.get('X-Next-Page')

            if not next_page:
                # GitLab sometimes omits pagination headers on full pages.
                if len(batch) < 100:
                    return entries

                number += 1

            elif str(next_page).isdigit() and int(next_page) > number:
                number = int(next_page)

            else:
                raise ScheduleError('GitLab returned invalid pagination')

            if number > 10000:
                raise ScheduleError('Schedule listing exceeded pagination limit')


def identity(value):
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ScheduleError('GitLab response has an invalid identity')

    return value


def protected_branch(api, project, branch):
    result = api.request('GET', project + '/repository/branches/' + quote(branch, safe=''))

    if result.get('name') != branch or result.get('protected') is not True:
        raise ScheduleError('Requested branch must exist and be protected')

    commit = result.get('commit', {}).get('id', '')

    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit):
        raise ScheduleError('Branch response is missing its immutable commit identity')

    return commit


def reviewed_files():
    root = Path(__file__).resolve().parents[1]
    return {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in ('.gitlab-ci.yml', 'hack/cloud.py')
    }


def verify_workflow(api, project, commit, expected):
    for name, digest in expected.items():
        result = api.request(
            'GET',
            project
            + '/repository/files/'
            + quote(name, safe='')
            + '?'
            + urlencode({'ref': commit}),
        )

        try:
            content = base64.b64decode(result['content'], validate=True)

        except (KeyError, ValueError, TypeError):
            raise ScheduleError('Remote workflow content could not be verified') from None

        if hashlib.sha256(content).hexdigest() != digest:
            raise ScheduleError(
                'Remote protected ref differs from reviewed '
                + name
                + '; publish reviewed code before setup'
            )


def find_owned(api, base, user_id):
    candidates = []
    seen = set()

    for row in api.list_all(base):
        schedule_id = identity(row.get('id'))

        if schedule_id in seen:
            raise ScheduleError('Duplicate schedule identity in API listing')

        seen.add(schedule_id)
        entry = api.request('GET', base + '/' + str(schedule_id))

        if entry.get('id') != schedule_id:
            raise ScheduleError('Schedule identity changed during inspection')

        variables = entry.get('variables')

        if not isinstance(variables, list):
            raise ScheduleError(
                'Schedule variables are not visible; use an owner or Maintainer token'
            )

        if not all(isinstance(v, dict) and isinstance(v.get('key'), str) for v in variables):
            raise ScheduleError('Invalid schedule variable response')

        cleanup = any(v['key'] == 'CLOUD_SWEEP' and v.get('value') == '1' for v in variables)

        if entry.get('description') == DESCRIPTION or cleanup:
            candidates.append(entry)

    if len(candidates) > 1:
        raise ScheduleError(
            'Multiple cleanup schedules found; resolve duplicates explicitly in GitLab'
        )

    if not candidates:
        return None

    entry = candidates[0]

    if entry.get('description') != DESCRIPTION:
        raise ScheduleError(
            'Existing CLOUD_SWEEP schedule is not managed by this tool; no adoption or duplicate creation'
        )

    if entry.get('owner', {}).get('id') != user_id:
        raise ScheduleError(
            'Managed schedule belongs to another API user; ownership is not changed'
        )

    if entry.get('inputs'):
        raise ScheduleError('Managed schedule contains additional inputs; no changes made')

    variables = entry['variables']

    if len(variables) > 1 or any(v['key'] != 'CLOUD_SWEEP' for v in variables):
        raise ScheduleError('Managed schedule contains additional variables; no changes made')

    return entry


def differences(entry, branch):
    desired = {'ref': 'refs/heads/' + branch, 'cron': CRON, 'cron_timezone': 'UTC', 'active': True}
    result = [key for key, value in desired.items() if entry.get(key) != value]
    variables = entry['variables']

    if (
        len(variables) != 1
        or variables[0].get('value') != '1'
        or variables[0].get('variable_type') != 'env_var'
    ):
        result.append('CLOUD_SWEEP')

    return result


def reconcile(api, project_name, branch, apply=False, expected_files=None):
    if (
        not project_name
        or not branch
        or branch.startswith('refs/')
        or any(c in branch for c in '\r\n')
    ):
        raise ScheduleError('Use an explicit project and short branch name, not a tag or full ref')

    if expected_files is None:
        expected_files = reviewed_files()

    project = '/projects/' + quote(project_name, safe='')
    base = project + '/pipeline_schedules'
    user_id = identity(api.request('GET', '/user').get('id'))
    commit = protected_branch(api, project, branch)
    verify_workflow(api, project, commit, expected_files)
    entry = find_owned(api, base, user_id)
    drift = differences(entry, branch) if entry else ['schedule']
    summary = {
        'status': 'missing' if entry is None else ('drift' if drift else 'ready'),
        'schedule_id': entry['id'] if entry else None,
        'owner_id': user_id,
        'project': project_name,
        'ref': 'refs/heads/' + branch,
        'cron': CRON,
        'cron_timezone': 'UTC',
        'differences': drift,
        'verified_commit': commit,
        'workflow_sha256': expected_files,
    }

    if not apply or not drift:
        return summary

    if entry is None:
        created = api.request(
            'POST',
            base,
            {
                'description': DESCRIPTION,
                'ref': 'refs/heads/' + branch,
                'cron': CRON,
                'cron_timezone': 'UTC',
                'active': False,
            },
        )

        schedule_id = identity(created.get('id'))
        entry = find_owned(api, base, user_id)

        if entry is None or entry['id'] != schedule_id:
            raise ScheduleError('Created schedule could not be identified; inspect before retrying')

    path = base + '/' + str(entry['id'])

    if entry.get('active'):
        api.request('PUT', path, {'active': False})

    if 'CLOUD_SWEEP' in differences(entry, branch):
        if entry['variables']:
            api.request(
                'PUT', path + '/variables/CLOUD_SWEEP', {'value': '1', 'variable_type': 'env_var'}
            )

        else:
            api.request(
                'POST',
                path + '/variables',
                {'key': 'CLOUD_SWEEP', 'value': '1', 'variable_type': 'env_var'},
            )

    api.request(
        'PUT',
        path,
        {'ref': 'refs/heads/' + branch, 'cron': CRON, 'cron_timezone': 'UTC', 'active': False},
    )

    # Recheck ownership and duplicates before activating the schedule.
    activation_commit = protected_branch(api, project, branch)
    verify_workflow(api, project, activation_commit, expected_files)
    verified = find_owned(api, base, user_id)

    if (
        verified is None
        or verified['id'] != entry['id']
        or differences(verified, branch) != ['active']
    ):
        raise ScheduleError('Inactive schedule verification failed; activation refused')

    api.request('PUT', path, {'active': True})
    return reconcile(api, project_name, branch, apply=False, expected_files=expected_files)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'setup'))
    parser.add_argument('--project', required=True, help='Project ID or namespace/project path')
    parser.add_argument('--ref', required=True, help='Existing protected branch name')
    parser.add_argument('--api-url', default='https://gitlab.com/api/v4')
    parser.add_argument(
        '--token-env',
        default='GITLAB_TOKEN',
        help='Token environment variable name; never a token value',
    )

    args = parser.parse_args(argv)

    try:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', args.token_env):
            raise ScheduleError('Invalid token environment variable name')

        api = API(args.api_url, os.environ.get(args.token_env))
        result = reconcile(api, args.project, args.ref, apply=args.action == 'setup')
        print(json.dumps(result, indent=2))
        return 0 if result['status'] == 'ready' else 2

    except OSError:
        print(
            "Schedule configuration failed: reviewed local workflow files unavailable",
            file=sys.stderr,
        )

        return 1

    except ScheduleError as exc:
        print('Schedule configuration failed: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
