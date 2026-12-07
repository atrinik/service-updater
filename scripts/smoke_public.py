#!/usr/bin/env python3
"""Anonymous real OCI attestation verification; never starts a game container.

The public reads stay anonymous by design, so they share the runner address's
unauthenticated GitHub API rate limit. GitHub-hosted runners share addresses, so
a run often starts with that hourly limit already spent by someone else. Only
rate-limit responses are retried, within a bounded total wait that outlasts one
full reset. Other HTTP errors and every rejection fail at once.

The reads and the verification can run as separate steps: --save-evidence
makes every public read and saves the responses, and --evidence verifies saved
responses without any network read. The release workflow saves the evidence
before it pushes the version image, so any rate-limit wait happens before
anything is published and the smoke of the pushed image cannot stall on one.
"""
import argparse
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
import time
import urllib.error
from unittest.mock import patch

# Total seconds this smoke may wait for rate limits: one full hourly anonymous
# window (a reset asks for at most 3601s) plus room for short waits after it.
# The container job in check.yml and the release job in release.yml set their
# timeouts from this budget; tests/test_smoke_public.py checks they still fit.
RATE_LIMIT_BUDGET = 3900
RATE_LIMIT_RETRIES = 3  # per request
DEFAULT_RATE_LIMIT_WAIT = 60  # GitHub's advice when a limit names no usable time


class RateLimited(RuntimeError):
    pass


class UnexpectedRead(RuntimeError):
    """A network read during verification. Never counted as an expected rejection."""


def header_seconds(headers, name):
    value = (headers.get(name) or '').strip()
    return int(value) if re.fullmatch(r'[0-9]{1,12}', value) else None


def rate_limit_wait(error, now):
    """Seconds a 403/429 rate-limit response asks to wait, or None if not one."""
    headers = error.headers
    if error.code not in (403, 429) or headers is None:
        return None
    if headers.get('Retry-After') is not None:
        wait = header_seconds(headers, 'Retry-After')
    elif (headers.get('X-RateLimit-Remaining') or '').strip() == '0':
        reset = header_seconds(headers, 'X-RateLimit-Reset')
        wait = None if reset is None else reset - int(now) + 1
    else:
        return None
    return DEFAULT_RATE_LIMIT_WAIT if wait is None else max(1, wait)


def retry_rate_limits(fetch, budget=RATE_LIMIT_BUDGET, retries=RATE_LIMIT_RETRIES,
                      sleep=time.sleep, clock=time.time):
    """Wrap an anonymous fetch so only rate-limit responses wait and retry."""
    remaining = budget

    def fetch_with_retry(url, *args, **kwargs):
        nonlocal remaining
        for attempt in range(retries + 1):
            try:
                return fetch(url, *args, **kwargs)
            except urllib.error.HTTPError as error:
                wait = rate_limit_wait(error, clock())
                if wait is None:
                    raise
                error.close()
                if attempt == retries:
                    raise RateLimited(f'rate limited: {url} still returned HTTP {error.code} '
                                      f'after {retries} retries') from error
                if wait > remaining:
                    raise RateLimited(f'rate limited: {url} returned HTTP {error.code} and asks '
                                      f'for {wait}s, more than the {remaining}s left of the '
                                      f'{budget}s retry budget') from error
                print(f'rate limited: {url} returned HTTP {error.code}; retrying in {wait}s',
                      file=sys.stderr, flush=True)
                remaining -= wait
                sleep(wait)
    return fetch_with_retry


EVIDENCE_FIELDS = {'release', 'source', 'index', 'child', 'attestations'}


def load_adapter():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location('updater', root / 'adapters/classic.py')
    d = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(d)
    return d


def fetch_evidence(d):
    """Make every public read the verification needs, anonymously, and return the responses."""
    # Every GitHub API and GHCR read below goes through core.public_bytes.
    d.core.public_bytes = retry_rate_limits(d.core.public_bytes)
    release = d.api('/releases/latest')
    tag = d.validate_release(release)
    commit = d.api('/git/ref/tags/' + tag)['object']
    for _ in range(4):
        if commit['type'] == 'commit':
            break
        d.need(commit['type'] == 'tag', 'unexpected tag type')
        commit = d.api('/git/tags/' + commit['sha'])['object']
    d.need(commit['type'] == 'commit', 'tag nesting too deep')
    digest, raw = d.manifest(tag[1:])
    _, child_raw = d.manifest(d.amd64_child(raw))
    bundles = d.api('/attestations/' + digest + '?per_page=30')
    return {'release': tag, 'source': commit['sha'],
            'index': base64.b64encode(raw).decode('ascii'),
            'child': base64.b64encode(child_raw).decode('ascii'),
            'attestations': bundles}


def decoded(d, value, what):
    d.need(isinstance(value, str), 'invalid evidence ' + what)
    try:
        return base64.b64decode(value, validate=True)
    except ValueError:
        raise d.Rejected('invalid evidence ' + what) from None


def check_evidence(d, evidence):
    """Check the saved responses without the verifier; return the index bytes and digests."""
    d.need(type(evidence) is dict and set(evidence) == EVIDENCE_FIELDS, 'invalid smoke evidence')
    tag, source = evidence['release'], evidence['source']
    d.need(isinstance(tag, str) and tag.startswith('v'), 'invalid evidence release')
    d.version(tag)
    d.need(isinstance(source, str) and re.fullmatch('[0-9a-f]{40}', source), 'invalid evidence source')
    raw, child_raw = decoded(d, evidence['index'], 'index'), decoded(d, evidence['child'], 'child')
    child_digest = d.amd64_child(raw)
    d.need(child_digest == 'sha256:' + hashlib.sha256(child_raw).hexdigest(), 'evidence child digest mismatch')
    try:
        child = json.loads(child_raw)
    except ValueError:
        child = None
    config = child.get('config') if type(child) is dict else None
    config_digest = config.get('digest') if type(config) is dict else None
    d.need(isinstance(config_digest, str) and re.fullmatch('sha256:' + d.HEX, config_digest), 'invalid child config digest')
    bundles = evidence['attestations']
    entries = bundles.get('attestations') if type(bundles) is dict else None
    d.need(isinstance(entries, list) and 0 < len(entries) <= 30
           and all(isinstance(entry, dict) and isinstance(entry.get('bundle'), dict) for entry in entries),
           'public attestation unavailable')
    return raw, child_digest, config_digest


def verify_evidence(d, evidence):
    """Verify fetched evidence with the verifier image; makes no network read."""
    def no_network(url, *args, **kwargs):
        raise UnexpectedRead('the verification step makes no network reads: ' + url)
    d.core.public_bytes = no_network
    raw, child_digest, config_digest = check_evidence(d, evidence)
    tag, source = evidence['release'], evidence['source']
    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    with patch.object(d, 'api', return_value=evidence['attestations']):
        d.verify_index(raw, source)
        for name, artifact, revision, workflow in (
            ('changed artifact', raw + b' ', source, d.SIGNER_WORKFLOW),
            ('wrong source', raw, '0' * 40, d.SIGNER_WORKFLOW),
            ('wrong workflow', raw, source, d.REPO + '/.github/workflows/not-the-publisher.yml'),
        ):
            try:
                d.verify_index(artifact, revision, workflow)
            except d.Rejected:
                print(name + ': rejected')
            else:
                raise SystemExit(name + ': unexpectedly accepted')
    print(json.dumps({'release': tag, 'index': digest, 'child': child_digest, 'config': config_digest, 'source': source, 'anonymous_offline_verification': 'passed'}))


def use_verifier_image(d, image, local_image):
    if local_image:
        if not re.fullmatch('sha256:' + d.HEX, image):
            raise SystemExit('local smoke image must be an immutable local image ID')
        # The production argument builder still validates a published immutable pin;
        # substitute only that exact image argument in this explicit CI harness.
        d.VERIFIER_IMAGE = 'ghcr.io/atrinik/service-updater@sha256:' + '0' * 64
        original = d.verifier_args
        def local_args(*a, **kw):
            return [image if item == d.VERIFIER_IMAGE else item for item in original(*a, **kw)]
        d.verifier_args = local_args
    else:
        d.VERIFIER_IMAGE = image


def main():
    d = load_adapter()
    parser = argparse.ArgumentParser()
    parser.add_argument('image', nargs='?')
    parser.add_argument('--local-image', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--save-evidence', metavar='FILE', type=Path,
                      help='only make the anonymous public reads and save them to FILE')
    mode.add_argument('--evidence', metavar='FILE', type=Path,
                      help='verify the reads saved in FILE, without any network read')
    args = parser.parse_args()
    if args.save_evidence is not None:
        if args.image is not None or args.local_image:
            parser.error('--save-evidence makes the public reads only and takes no image')
        # Open the file first so a bad path fails before a long rate-limit wait,
        # and check what the reads returned so a defective fixture fails here,
        # before the release job publishes anything.
        with args.save_evidence.open('w', encoding='utf-8') as output:
            evidence = fetch_evidence(d)
            check_evidence(d, evidence)
            json.dump(evidence, output)
        print(json.dumps({'release': evidence['release'], 'source': evidence['source'], 'evidence': 'saved'}))
        return
    if args.image is None:
        parser.error('an image is required unless --save-evidence is given')
    use_verifier_image(d, args.image, args.local_image)
    if args.evidence is not None:
        evidence = json.loads(args.evidence.read_text(encoding='utf-8'))
    else:
        evidence = fetch_evidence(d)
    verify_evidence(d, evidence)


if __name__ == '__main__':
    try:
        main()
    except RateLimited as error:
        raise SystemExit(str(error)) from None
