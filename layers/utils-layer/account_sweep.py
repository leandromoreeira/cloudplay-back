"""
Is the account actually empty, now that the nuke says it is?

The nuke's word is not enough, and this is not a theory. On 03/11/2026 a
player's bucket policy denied every principal, which denies CloudPlayGameRole
too. aws-nuke v3.68.3 lists S3 buckets by calling GetBucketTagging on each
one and, on any error that is not NoSuchTagSet, drops the bucket from the
list without logging it (resources/s3-bucket.go). The bucket never reached
the filters, so it was not even counted as filtered: the run reported
"0 nukeable", exited 0, and two of the three pool accounts went back into
rotation holding a bucket nobody could delete.

Two rules come out of that, and both matter more than the list of probes:

1. **This lives outside aws-nuke.** Checking with the tool that has the
   blind spot cannot find the blind spot. Running the nuke a second time in
   dry-run would have passed here.
2. **An error means dirty, never clean.** Treating AccessDenied as "nothing
   there" is the exact mistake being corrected. Anything a probe cannot
   answer counts against the account.

The probes are not an inventory of AWS. They cover what our own game
templates can create and the nuke cannot see — derived by crossing the
resource types in cloudraiser-games against aws-nuke's resource list, which
documents what it supports and nowhere documents what it does not. That
crossing is in the backend CLAUDE.md, with the four services still
uncovered here.
"""

import time
from collections import namedtuple

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# Botocore's defaults are a minute of read timeout, retried — longer than the
# Lambda this runs in is allowed to live. A probe that hangs would then kill
# the handler instead of reporting, and an exception out of cleanup_result
# leaves the account CLEANING with no cleanup_failed_at, which is the one
# state the janitor never comes back for. Short and few, so a dead endpoint
# costs seconds and lands in the report.
PROBE_CONFIG = Config(
    connect_timeout=3,
    read_timeout=5,
    retries={'max_attempts': 2, 'mode': 'standard'},
)

# Wall clock for the whole sweep — the settings reset and the probes
# together, not one budget each. The per-call config bounds one call; this
# bounds the sum, so there is always time left to write the answer down.
# Deliberately well under the function's own timeout.
BUDGET_SECONDS = 45

# What the one account-wide setting is called in every line this reports.
EBS_DEFAULT = 'EBS encryption by default'


class _OutOfTime(Exception):
    """The sweep's clock ran out before this call was made."""

# service:     the boto3 client to build inside the game account
# operation:   a list call that needs no parent resource
# items:       where the answers live in the response
# name:        the field worth printing in the alert
# label:       what a human should read in the quarantine mail
Probe = namedtuple('Probe', 'service operation items name label')

PROBES = (
    # A game account's steady state is zero buckets, so one is enough to
    # fail. ListBuckets is also the one S3 call a locked-out bucket still
    # answers — every other call on it returns AccessDenied, which is why
    # the check counts buckets instead of inspecting them.
    Probe('s3', 'list_buckets', 'Buckets', 'Name', 'S3 bucket'),

    # aws-nuke has no VPC Lattice resources at all; game150 builds six
    # types of them. Listeners and the two association types cannot outlive
    # the service network or service they hang off, so these three cover
    # all six.
    Probe('vpc-lattice', 'list_service_networks', 'items', 'name',
          'VPC Lattice service network'),
    Probe('vpc-lattice', 'list_services', 'items', 'name',
          'VPC Lattice service'),
    Probe('vpc-lattice', 'list_target_groups', 'items', 'name',
          'VPC Lattice target group'),
)


def leftovers(client_for, probes=PROBES, deadline=None, now=time.monotonic):
    """
    Everything still standing in the account, as lines a person can read.

    An empty list means the account is clean. `client_for` takes a service
    name and returns a boto3 client already inside the target account.

    Deliberately not paginated: the question is whether anything is left,
    and the first page answers it. Counting them exactly would cost calls
    and change no decision.

    Past `deadline` the remaining probes are reported as unchecked rather
    than attempted — which counts against the account, like every other
    answer this cannot get. Given none, it takes the whole budget for
    itself; `sweep` passes the one it shares with the settings reset.
    """
    found = []
    if deadline is None:
        deadline = now() + BUDGET_SECONDS

    for probe in probes:
        if now() >= deadline:
            found.append(f'{probe.label}: could not be checked (out of time)')
            continue

        try:
            client = client_for(probe.service)
            answer = getattr(client, probe.operation)()
            found.extend(
                f'{probe.label} {_name_of(item, probe.name)}'
                for item in answer.get(probe.items, [])
            )
        except Exception as error:  # noqa: BLE001
            # Broad on purpose. ClientError covers AccessDenied and
            # BotoCoreError covers UnknownServiceError — the SDK of a
            # runtime older than the service — but the decision here is
            # "did anything stop us being sure", and a narrower catch would
            # let the rest escape the handler. An exception out of
            # cleanup_result leaves the account CLEANING with no
            # cleanup_failed_at, and the janitor only retries accounts that
            # have one: silently out of the pool forever, which is a worse
            # version of the bug this file exists to catch.
            found.append(
                f'{probe.label}: could not be checked ({error.__class__.__name__})'
            )

    return found


def reset_account_settings(client_for, deadline=None, now=time.monotonic):
    """
    Put back the account-wide settings a game may change and aws-nuke never
    touches, and report what could not be put back.

    These are not resources: there is nothing to list and nothing for the
    nuke to delete, so a game that switches one on and does not switch it off
    leaves it on for every session after it. The case that made this exist:
    game106 turns on EBS encryption by default with a key of its own, and on
    26/11/2026 the nuke deleted the game's custom resource Lambda before
    CloudFormation got to call its Delete. The setting stayed on, pointing to
    a key pending deletion, and every EC2 instance in that account failed with
    Client.InvalidKMSKey.InvalidState, in other games, for other players, for
    eight days.

    The pool's baseline is the AWS default (off, aws/ebs), and once the nuke
    is done no key a game created is left to point at, so this resets
    unconditionally instead of checking whether the key still exists.

    It runs under the sweep's deadline, not one of its own: up to six calls
    at the probes' timeouts is most of a minute, and spending that before
    `leftovers` even starts its own clock is how the whole handler outlives
    the 120s it gets. Past the deadline a call is refused rather than
    started.

    Same rule as the probes: an answer it cannot get, a call there was no
    time left to make, or a setting still wrong after the reset, comes back
    as a line, so the account is retried and not released.
    """
    if deadline is None:
        deadline = now() + BUDGET_SECONDS

    def call(client, operation, **kwargs):
        """One AWS call, refused rather than started past the deadline."""
        if now() >= deadline:
            raise _OutOfTime()
        return getattr(client, operation)(**kwargs)

    try:
        ec2, kms = client_for('ec2'), client_for('kms')

        if call(ec2, 'get_ebs_encryption_by_default').get('EbsEncryptionByDefault'):
            call(ec2, 'disable_ebs_encryption_by_default')
        if not _is_aws_managed(call, kms,
                               call(ec2, 'get_ebs_default_kms_key_id').get('KmsKeyId')):
            call(ec2, 'reset_ebs_default_kms_key_id')

        # Read back instead of trusting the calls: this is the one setting
        # that has already failed silently once.
        enabled = call(ec2, 'get_ebs_encryption_by_default').get('EbsEncryptionByDefault')
        key = call(ec2, 'get_ebs_default_kms_key_id').get('KmsKeyId')
        if enabled or not _is_aws_managed(call, kms, key):
            return [f'{EBS_DEFAULT}: still on={enabled}, key={key}']
    except _OutOfTime:
        return [f'{EBS_DEFAULT}: could not be reset (out of time)']
    except Exception as error:  # noqa: BLE001 — same reasoning as in leftovers
        return [f'{EBS_DEFAULT}: could not be reset ({error.__class__.__name__})']

    return []


def _is_aws_managed(call, kms, key_id):
    """
    Whether the default EBS key is the AWS managed aws/ebs key.

    Not decidable from the text: an account that never used it reports the
    alias, but after a reset it reports the bare key ARN of aws/ebs, which
    looks exactly like a key a game created. A key that no longer exists is
    the game106 case and is not the AWS one.
    """
    if not key_id:
        return False
    if key_id.endswith('alias/aws/ebs'):
        return True
    try:
        answer = call(kms, 'describe_key', KeyId=key_id)
        return answer['KeyMetadata']['KeyManager'] == 'AWS'
    except ClientError as error:
        if error.response['Error']['Code'] == 'NotFoundException':
            return False
        raise


def _name_of(item, field):
    """What to call a leftover in the alert, whatever shape it arrived in."""
    if isinstance(item, dict):
        return item.get(field) or '?'
    return item


def sweep(client_for, budget_seconds=BUDGET_SECONDS, now=time.monotonic):
    """
    The whole check under one clock: put the account-wide settings back,
    then ask the account what is still standing.

    One deadline for both halves, and that is the point of this function
    existing. The reset runs first and `leftovers` would only start counting
    once it returned, so two budgets in a row can outlive the 120s the Lambda
    gets — and a timeout is a SIGKILL, which no `except` here can turn into a
    report. The account would be left CLEANING with no cleanup_failed_at, the
    one state the janitor never comes back for.

    Settings come first because they are not resources: the nuke never sees
    them, and putting them back is part of what "clean" means.
    """
    deadline = now() + budget_seconds

    return (reset_account_settings(client_for, deadline, now)
            + leftovers(client_for, PROBES, deadline, now))


def client_factory(account_manager, account_id):
    """
    Build clients inside a game account, assuming the role once per service.

    The probes share two services between them, so without the cache this
    would be four AssumeRole calls to ask four questions.
    """
    cache = {}

    def client_for(service):
        if service not in cache:
            cache[service] = account_manager.create_cross_account_client(
                account_id, service, config=PROBE_CONFIG
            )
        return cache[service]

    return client_for
