import base64
import contextlib
import email.message
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error
import core

SCRIPT = Path(__file__).parents[1] / 'scripts/smoke_public.py'
SPEC = importlib.util.spec_from_file_location('smoke_public', SCRIPT)
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)

URL = 'https://api.github.com/repos/atrinik/classic/releases/latest'
NOW = 1800000000


ERRORS = []


def http_error(code, headers=None):
    message = email.message.Message()
    for name, value in (headers or {}).items():
        message[name] = value
    error = urllib.error.HTTPError(URL, code, 'fixture', message, None)
    ERRORS.append(error)
    return error


def exhausted(reset):
    return http_error(403, {'X-RateLimit-Limit': '60', 'X-RateLimit-Remaining': '0',
                            'X-RateLimit-Reset': str(reset)})


def tearDownModule():
    for error in ERRORS:
        error.close()


class Fetch:
    """Replay outcomes for an anonymous fetch and record each request."""
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, url, *args, **kwargs):
        self.calls.append((url, args, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class RateLimitRetry(unittest.TestCase):
    def setUp(self):
        self.stderr = io.StringIO()
        redirect = contextlib.redirect_stderr(self.stderr)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def wrap(self, fetch, budget=300, **kwargs):
        # The budget logic is tested with a small budget; the default has its own tests.
        self.sleeps = []
        return smoke.retry_rate_limits(fetch, budget=budget, sleep=self.sleeps.append,
                                       clock=lambda: NOW, **kwargs)

    def wrap_default(self, fetch):
        self.sleeps = []
        return smoke.retry_rate_limits(fetch, sleep=self.sleeps.append, clock=lambda: NOW)

    def test_default_budget_outlasts_a_full_hourly_reset(self):
        # Shared runner addresses often start a run with the hourly limit spent.
        fetch = Fetch(exhausted(NOW + 3600), b'first', http_error(429, {'Retry-After': '60'}),
                      b'second')
        wrapped = self.wrap_default(fetch)
        self.assertEqual((wrapped(URL), wrapped(URL)), (b'first', b'second'))
        self.assertEqual(self.sleeps, [3601, 60])

    def test_default_budget_still_bounds_the_total_wait(self):
        fetch = Fetch(exhausted(NOW + 3600), b'first', exhausted(NOW + 3600), b'second')
        wrapped = self.wrap_default(fetch)
        self.assertEqual(wrapped(URL), b'first')
        with self.assertRaisesRegex(smoke.RateLimited,
                                    r'asks for 3601s, more than the 299s left of the 3900s retry budget$'):
            wrapped(URL)
        self.assertEqual(self.sleeps, [3601])

    def test_rate_limited_403_waits_for_reset_then_succeeds(self):
        error = exhausted(NOW + 30)
        fetch = Fetch(error, b'{}')
        self.assertEqual(self.wrap(fetch)(URL, {'Accept': 'json'}, limit=5), b'{}')
        self.assertEqual(self.sleeps, [31])
        self.assertEqual(fetch.calls, [(URL, ({'Accept': 'json'},), {'limit': 5})] * 2)
        self.assertEqual(self.stderr.getvalue(), 'rate limited: ' + URL + ' returned HTTP 403; retrying in 31s\n')
        self.assertTrue(error.fp.closed)

    def test_429_honours_retry_after(self):
        fetch = Fetch(http_error(429, {'Retry-After': '7'}), b'{}')
        self.assertEqual(self.wrap(fetch)(URL), b'{}')
        self.assertEqual(self.sleeps, [7])

    def test_403_without_rate_limit_headers_fails_immediately(self):
        for headers in ({}, {'X-RateLimit-Remaining': '59', 'X-RateLimit-Reset': str(NOW + 30)}):
            with self.subTest(headers=headers):
                error = http_error(403, headers)
                fetch = Fetch(error, b'{}')
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.wrap(fetch)(URL)
                self.assertIs(caught.exception, error)
                self.assertEqual((len(fetch.calls), self.sleeps), (1, []))

    def test_other_http_errors_are_never_retried(self):
        hints = {'Retry-After': '1', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 1)}
        for code, headers in ((400, hints), (401, hints), (404, hints), (422, hints), (429, {}),
                              (500, hints), (503, {'Retry-After': '1'})):
            with self.subTest(code=code, headers=headers):
                error = http_error(code, headers)
                fetch = Fetch(error, b'{}')
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.wrap(fetch)(URL)
                self.assertIs(caught.exception, error)
                self.assertEqual((len(fetch.calls), self.sleeps), (1, []))

    def test_rejections_and_network_errors_are_never_retried(self):
        for error in (core.Rejected('HTTP redirect rejected'), urllib.error.URLError('offline')):
            with self.subTest(error=error):
                fetch = Fetch(error, b'{}')
                with self.assertRaises(type(error)) as caught:
                    self.wrap(fetch)(URL)
                self.assertIs(caught.exception, error)
                self.assertEqual((len(fetch.calls), self.sleeps), (1, []))

    def test_wait_beyond_cap_fails_clearly_without_sleeping(self):
        fetch = Fetch(exhausted(NOW + 3600), b'{}')
        with self.assertRaisesRegex(smoke.RateLimited,
                                    r'^rate limited: .*/releases/latest returned HTTP 403 and asks for '
                                    r'3601s, more than the 300s left of the 300s retry budget$') as caught:
            self.wrap(fetch)(URL)
        self.assertIsInstance(caught.exception.__cause__, urllib.error.HTTPError)
        self.assertEqual((len(fetch.calls), self.sleeps), (1, []))

    def test_cap_is_shared_by_every_request(self):
        fetch = Fetch(http_error(429, {'Retry-After': '200'}), b'first',
                      http_error(429, {'Retry-After': '101'}), b'second')
        wrapped = self.wrap(fetch)
        self.assertEqual(wrapped(URL), b'first')
        with self.assertRaisesRegex(smoke.RateLimited, r'asks for 101s, more than the 100s left'):
            wrapped(URL)
        self.assertEqual(self.sleeps, [200])

    def test_wait_exactly_filling_the_cap_is_allowed(self):
        fetch = Fetch(http_error(429, {'Retry-After': '300'}), b'{}')
        self.assertEqual(self.wrap(fetch)(URL), b'{}')
        self.assertEqual(self.sleeps, [300])

    def test_retry_count_restarts_for_each_read(self):
        limited = [http_error(429, {'Retry-After': '1'}) for _ in range(6)]
        fetch = Fetch(*limited[:3], b'first', *limited[3:], b'second')
        wrapped = self.wrap(fetch)
        self.assertEqual((wrapped(URL), wrapped(URL)), (b'first', b'second'))
        self.assertEqual(self.sleeps, [1] * 6)

    def test_retries_per_request_are_bounded(self):
        fetch = Fetch(*[http_error(429, {'Retry-After': '1'}) for _ in range(4)], b'late')
        with self.assertRaisesRegex(smoke.RateLimited, r'still returned HTTP 429 after 3 retries$'):
            self.wrap(fetch)(URL)
        self.assertEqual((len(fetch.calls), self.sleeps), (4, [1, 1, 1]))

    def test_wait_hints(self):
        for headers, wait in (
            ({'Retry-After': '5', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 100)}, 5),
            ({'Retry-After': ' 12 '}, 12),
            ({'Retry-After': '0'}, 1),
            ({'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT'}, 60),
            ({'X-RateLimit-Remaining': '0'}, 60),
            ({'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': 'soon'}, 60),
            ({'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW - 10)}, 1),
        ):
            for code in (403, 429):
                with self.subTest(code=code, headers=headers):
                    self.assertEqual(smoke.rate_limit_wait(http_error(code, headers), NOW), wait)


class WorkflowTimeouts(unittest.TestCase):
    """The workflows' waits and smoke steps live in other files but must stay in step with the smoke."""
    WORKFLOWS = Path(__file__).parents[1] / '.github/workflows'

    def read(self, name):
        return (self.WORKFLOWS / name).read_text(encoding='utf-8')

    def job_timeout(self, name, job):
        match = re.search(r'^  ' + job + r':\n(?:(?:    .*)?\n)*?    timeout-minutes: ([0-9]+)\n',
                          self.read(name), re.M)
        self.assertIsNotNone(match, f'{name} job {job} has no timeout-minutes')
        return int(match.group(1)) * 60

    def smoke_steps(self, workflow):
        """Each smoke_public.py command in a workflow, with its offset and step text."""
        steps = []
        for match in re.finditer(r'python3 scripts/smoke_public\.py', workflow):
            end = re.compile(r'\n(?: {0,4}\S| {6}- )').search(workflow, match.start())
            steps.append((match.start(), workflow[match.start():end.start() if end else len(workflow)]))
        return steps

    def test_smoke_verification_reads_only_the_saved_evidence(self):
        saved = 'python3 scripts/smoke_public.py --save-evidence ' + EVIDENCE_FILE
        for name in ('check.yml', 'release.yml'):
            with self.subTest(workflow=name):
                workflow = self.read(name)
                (_, save_step), *verifies = self.smoke_steps(workflow)
                self.assertEqual(save_step.rstrip('\n'), saved)
                self.assertEqual((workflow.count('--save-evidence'), len(verifies)), (1, 1))
                for _, step in verifies:
                    self.assertRegex(step, r'(?m) --evidence ' + re.escape(EVIDENCE_FILE) + '$')

    def test_release_reads_only_for_a_release_and_without_credentials(self):
        # Without the condition every push to main would make the anonymous reads
        # and could wait out a reset even when there is nothing to release.
        release = self.read('release.yml')
        for offset, _ in self.smoke_steps(release):
            step = release[release.rfind('\n      - ', 0, offset):offset]
            with self.subTest(step=step):
                self.assertIn("\n        if: steps.plan.outputs.version != ''\n", step)
                self.assertIn("\n          GH_TOKEN: ''\n          GITHUB_TOKEN: ''\n", step)

    def test_release_reads_before_it_publishes(self):
        # A rate-limit wait after the push could strand the pushed image if main
        # advanced meanwhile, so the reads come first, then the state check that
        # refuses a stale main, then the push, and only then the verification.
        release = self.read('release.yml')
        (save, _), (verify, _) = self.smoke_steps(release)
        reuse = release.index('run: python3 .github/release/state.py image\n')
        push = release.index('uses: docker/build-push-action@')
        self.assertLess(save, reuse)
        self.assertLess(reuse, push)
        self.assertLess(push, verify)

    def test_timeouts_cover_the_rate_limit_budget(self):
        smoke_job = self.job_timeout('check.yml', 'container')
        gate_job = self.job_timeout('check.yml', 'validation')  # runs after the smoke
        release_job = self.job_timeout('release.yml', 'release')
        release = self.read('release.yml')
        polls = re.findall(r'for attempt in \{1\.\.([0-9]+)\}; do', release)
        limit = re.findall(r'test "\$\{attempt\}" -lt ([0-9]+) \|\| exit 1; sleep ([0-9]+) ;;', release)
        self.assertEqual((len(polls), len(limit)), (1, 1))
        self.assertEqual(polls[0], limit[0][0])
        validation_wait = int(polls[0]) * int(limit[0][1])
        budget = smoke.RATE_LIMIT_BUDGET
        # Margins: smoke build and verification; job queueing; release build and publication.
        self.assertGreaterEqual(smoke_job, budget + 10 * 60)
        self.assertGreaterEqual(validation_wait, smoke_job + gate_job + 5 * 60)
        self.assertGreaterEqual(release_job, validation_wait + budget + 15 * 60)


class SmokeWiring(unittest.TestCase):
    def test_smoke_reads_fail_as_rate_limited_not_bare_403(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for argv in (['smoke_public.py', LOCAL_IMAGE, '--local-image'],
                     ['smoke_public.py', '--save-evidence', directory.name + '/evidence.json']):
            with self.subTest(argv=argv):
                fetch = Fetch(exhausted(4102444800))
                with patch.object(core, 'public_bytes', fetch), patch.object(sys, 'argv', argv), \
                        patch.object(sys, 'path', list(sys.path)), \
                        patch.object(time, 'sleep', side_effect=AssertionError('the smoke slept')), \
                        self.assertRaises(SystemExit) as caught:
                    runpy.run_path(str(SCRIPT), run_name='__main__')
                self.assertRegex(str(caught.exception.code), r'^rate limited: https://api\.github\.com/repos/'
                                 r'atrinik/classic/releases/latest returned HTTP 403 and asks for ')
                self.assertEqual([call[0] for call in fetch.calls], [URL])
                self.assertNotIn('Authorization', fetch.calls[0][1][0])


EVIDENCE_FILE = '"${RUNNER_TEMP}/public-smoke-evidence.json"'
LOCAL_IMAGE = 'sha256:' + 'a' * 64
TAG = 'v5.108.0'
SOURCE = 'b' * 40
CHILD = json.dumps({'schemaVersion': 2, 'config': {'digest': 'sha256:' + 'c' * 64}}).encode()
CHILD_DIGEST = 'sha256:' + hashlib.sha256(CHILD).hexdigest()
INDEX = json.dumps({'schemaVersion': 2, 'manifests': [
    {'digest': CHILD_DIGEST, 'platform': {'os': 'linux', 'architecture': 'amd64'}}]}).encode()
INDEX_DIGEST = 'sha256:' + hashlib.sha256(INDEX).hexdigest()


def index_for(child):
    return json.dumps({'schemaVersion': 2, 'manifests': [{
        'digest': 'sha256:' + hashlib.sha256(child).hexdigest(),
        'platform': {'os': 'linux', 'architecture': 'amd64'}}]}).encode()
BUNDLE = {'mediaType': 'application/vnd.dev.sigstore.bundle.v0.3+json', 'fixture': True}
REGISTRY = 'https://ghcr.io/v2/atrinik/classic-server/manifests/'
PUBLIC = {
    URL: json.dumps({'draft': False, 'prerelease': False, 'tag_name': TAG, 'id': 7,
                     'html_url': 'https://github.com/atrinik/classic/releases/tag/' + TAG,
                     'published_at': '2026-12-01T00:00:00Z'}).encode(),
    'https://api.github.com/repos/atrinik/classic/git/ref/tags/' + TAG:
        json.dumps({'object': {'type': 'commit', 'sha': SOURCE}}).encode(),
    'https://ghcr.io/token?service=ghcr.io&scope=repository:atrinik/classic-server:pull': b'{"token": "anonymous"}',
    REGISTRY + TAG[1:]: INDEX,
    REGISTRY + CHILD_DIGEST: CHILD,
    'https://api.github.com/repos/atrinik/classic/attestations/' + INDEX_DIGEST + '?per_page=30':
        json.dumps({'attestations': [{'bundle': BUNDLE}]}).encode(),
}
PUBLIC_ATTESTATIONS = 'https://api.github.com/repos/atrinik/classic/attestations/' + INDEX_DIGEST + '?per_page=30'


class PublicNetwork:
    """Serve the fixture responses, optionally after rate-limit responses."""
    def __init__(self, *limited, **replaced):
        self.limited = list(limited)
        self.responses = {**PUBLIC, **replaced.get('responses', {})}
        self.urls = []

    def __call__(self, url, headers=None, limit=None):
        self.urls.append(url)
        assert 'Authorization' not in (headers or {}) or url.startswith(REGISTRY), url
        if self.limited:
            raise self.limited.pop(0)
        return self.responses[url]


def no_network(url, *args, **kwargs):
    raise AssertionError('unexpected network read: ' + url)


class Verifier:
    """Stand in for `docker run ... gh attestation verify`; accept only the real evidence."""
    def __init__(self):
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        option = lambda name: args[args.index(name) + 1]
        evidence = Path(re.fullmatch(r'type=bind,src=(.+),dst=/evidence,readonly', option('--mount')).group(1))
        accepted = ((evidence / 'index.json').read_bytes() == INDEX
                    and (evidence / 'bundles.jsonl').read_text() == json.dumps(BUNDLE, separators=(',', ':')) + '\n'
                    and option('--source-digest') == SOURCE
                    and option('--signer-workflow') == 'atrinik/classic/.github/workflows/package-release.yml')
        if accepted:
            kwargs['stdout'].write(b'[{"verificationResult": {}}]')
        return subprocess.CompletedProcess(args, 0 if accepted else 1)


class SavedEvidence(unittest.TestCase):
    """The release job reads before it publishes and verifies the saved reads after."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / 'evidence.json'

    def run_smoke(self, *argv, network=no_network, verifier=None):
        stdout, stderr, sleeps = io.StringIO(), io.StringIO(), []
        verifier = verifier or (lambda args, **kwargs: self.fail('unexpected command: ' + str(args)))
        with patch.object(core, 'public_bytes', network), patch.object(subprocess, 'run', verifier), \
                patch.object(sys, 'argv', ['smoke_public.py', *argv]), \
                patch.object(sys, 'path', list(sys.path)), patch.object(time, 'sleep', sleeps.append), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            runpy.run_path(str(SCRIPT), run_name='__main__')
        return stdout.getvalue(), stderr.getvalue(), sleeps

    def save(self, network=None):
        return self.run_smoke('--save-evidence', str(self.file), network=network or PublicNetwork())

    def expected_output(self):
        return ''.join(name + ': rejected\n' for name in ('changed artifact', 'wrong source', 'wrong workflow')) + \
            json.dumps({'release': TAG, 'index': INDEX_DIGEST, 'child': CHILD_DIGEST,
                        'config': 'sha256:' + 'c' * 64, 'source': SOURCE,
                        'anonymous_offline_verification': 'passed'}) + '\n'

    def test_saved_reads_verify_without_any_network_read(self):
        network = PublicNetwork()
        stdout, _, sleeps = self.save(network)
        self.assertEqual(json.loads(stdout), {'release': TAG, 'source': SOURCE, 'evidence': 'saved'})
        self.assertEqual((set(network.urls), sleeps), (set(PUBLIC), []))
        verifier = Verifier()
        stdout, _, _ = self.run_smoke(LOCAL_IMAGE, '--local-image', '--evidence', str(self.file), verifier=verifier)
        self.assertEqual(stdout, self.expected_output())
        self.assertEqual(len(verifier.calls), 4)
        for args in verifier.calls:
            self.assertEqual(args[:2], ['docker', 'run'])
            self.assertIn(['--network', 'none'], [args[i:i + 2] for i in range(len(args))])
            self.assertEqual(args[args.index('/usr/local/bin/gh') + 1], LOCAL_IMAGE)

    def test_reading_and_verifying_in_one_run_still_works(self):
        verifier = Verifier()
        stdout, _, _ = self.run_smoke(LOCAL_IMAGE, '--local-image', network=PublicNetwork(), verifier=verifier)
        self.assertEqual((stdout, len(verifier.calls)), (self.expected_output(), 4))

    def test_published_image_is_used_as_given(self):
        image = 'ghcr.io/atrinik/service-updater@sha256:' + 'd' * 64
        self.save()
        verifier = Verifier()
        stdout, _, _ = self.run_smoke(image, '--evidence', str(self.file), verifier=verifier)
        self.assertEqual(stdout, self.expected_output())
        self.assertEqual({args[args.index('/usr/local/bin/gh') + 1] for args in verifier.calls}, {image})

    def test_saving_waits_out_rate_limits_like_the_smoke(self):
        stdout, stderr, sleeps = self.save(PublicNetwork(http_error(429, {'Retry-After': '42'})))
        self.assertEqual((json.loads(stdout)['evidence'], sleeps), ('saved', [42]))
        self.assertIn('retrying in 42s', stderr)

    def test_tampered_evidence_is_rejected_before_the_verifier_runs(self):
        self.save()
        saved = json.loads(self.file.read_text())
        encode = lambda data: base64.b64encode(data).decode()
        bad_child = json.dumps({'schemaVersion': 2, 'config': {'digest': 'sha256:short'}}).encode()
        for change, message in (
            ({'child': encode(CHILD + b' ')}, 'evidence child digest mismatch'),
            ({'source': 'B' * 40}, 'invalid evidence source'),
            ({'release': 'latest'}, 'invalid evidence release'),
            ({'release': 'v5.108'}, 'invalid stable version'),
            ({'index': None}, 'invalid evidence index'),
            ({'index': 'not base64!'}, 'invalid evidence index'),
            ({'child': 7}, 'invalid evidence child'),
            ({'index': encode(index_for(bad_child)), 'child': encode(bad_child)}, 'invalid child config digest'),
            ({'index': encode(index_for(b'not json')), 'child': encode(b'not json')}, 'invalid child config digest'),
            ({'index': encode(index_for(b'[]')), 'child': encode(b'[]')}, 'invalid child config digest'),
            ({'attestations': {'attestations': []}}, 'public attestation unavailable'),
            ({'attestations': {'attestations': [{'bundle': 'x'}]}}, 'public attestation unavailable'),
            ({'attestations': []}, 'public attestation unavailable'),
            ({'extra': 1}, 'invalid smoke evidence'),
        ):
            with self.subTest(change=change):
                self.file.write_text(json.dumps({**saved, **change}))
                with self.assertRaisesRegex(core.Rejected, '^' + message + '$'):
                    self.run_smoke(LOCAL_IMAGE, '--local-image', '--evidence', str(self.file))
        self.file.write_text(json.dumps({k: v for k, v in saved.items() if k != 'attestations'}))
        with self.assertRaisesRegex(core.Rejected, '^invalid smoke evidence$'):
            self.run_smoke(LOCAL_IMAGE, '--local-image', '--evidence', str(self.file))

    def test_saving_rejects_a_defective_fixture_before_anything_is_published(self):
        for body in (b'{"attestations": []}', b'{"attestations": [{"bundle": null}]}', b'{}'):
            with self.subTest(body=body), \
                    self.assertRaisesRegex(core.Rejected, '^public attestation unavailable$'):
                self.save(PublicNetwork(responses={PUBLIC_ATTESTATIONS: body}))
            self.assertEqual(self.file.read_text(), '')

    def test_bad_evidence_path_fails_before_any_read(self):
        network = PublicNetwork()
        with self.assertRaises(FileNotFoundError):
            self.run_smoke('--save-evidence', str(self.file.parent / 'missing' / 'evidence.json'), network=network)
        self.assertEqual(network.urls, [])

    def test_a_read_during_verification_is_never_counted_as_a_rejection(self):
        class StrayRead(Verifier):
            # A verifier path that reads the network for a negative case only.
            def __call__(self, args, **kwargs):
                if args[args.index('--source-digest') + 1] != SOURCE:
                    core.public_bytes('https://api.github.com/stray')
                return super().__call__(args, **kwargs)
        self.save()
        # runpy loads its own copy of the script, so match the class by name.
        with self.assertRaisesRegex(RuntimeError, '^the verification step makes no network reads: '
                                    'https://api.github.com/stray$') as caught:
            self.run_smoke(LOCAL_IMAGE, '--local-image', '--evidence', str(self.file), verifier=StrayRead())
        self.assertEqual(type(caught.exception).__name__, 'UnexpectedRead')
        self.assertNotIsInstance(caught.exception, core.Rejected)

    def test_saving_takes_no_image_and_verifying_needs_one(self):
        for argv in (('--save-evidence', str(self.file), LOCAL_IMAGE),
                     ('--save-evidence', str(self.file), '--local-image'),
                     ('--evidence', str(self.file)),
                     ('--save-evidence', str(self.file), '--evidence', str(self.file), LOCAL_IMAGE)):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as caught:
                self.run_smoke(*argv)
            self.assertEqual(caught.exception.code, 2)
        self.assertFalse(self.file.exists())


if __name__ == '__main__':
    unittest.main()
