"""
Turns the outcome of an account cleanup build into account and session state.

The build is only responsible for wiping the account. This owns the state
transition, because a build that times out or gets stopped never reaches its
own last step, and an account stuck in CLEANING is an account permanently out
of the pool.
"""

import os

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

# Import from Lambda Layer
from account_manager import get_account_manager
from account_sweep import client_factory, sweep

# How many times a wipe may fail before a person has to look at it.
MAX_ATTEMPTS = int(os.environ.get('MAX_CLEANUP_ATTEMPTS', '3'))


def _target_account(detail):
    """The account the build was asked to wipe, from its env var overrides."""
    env = detail.get('additional-information', {}).get('environment', {})

    for variable in env.get('environment-variables', []):
        if variable.get('name') == 'TARGET_ACCOUNT':
            return variable.get('value')

    return None


def _build_name(build_id):
    """
    EventBridge reports the build's ARN; the session stored its short id.

    arn:aws:codebuild:us-east-1:123:build/project:uuid -> project:uuid
    """
    if not build_id:
        return None

    return build_id.split(':build/', 1)[-1]


def _close_session(account_id, build_id, stack_status):
    """
    Write the outcome back onto the session this build was cleaning up after.

    Without this the session is left reading CLEANUP_IN_PROGRESS forever, and
    there is no way to tell from the sessions table whether the wipe finished
    or quietly failed. Matching on the build id rather than on the account
    keeps it from touching the account's earlier sessions.
    """
    table = boto3.resource('dynamodb').Table(os.environ['GAME_SESSIONS_TABLE'])
    wanted = _build_name(build_id)

    try:
        sessions = table.query(
            IndexName='account_index',
            KeyConditionExpression=Key('account_id').eq(account_id)
        ).get('Items', [])
    except ClientError as e:
        print(f"Could not look up the session for {account_id}: {e}")
        return

    for session in sessions:
        if session.get('cleanup_build_id') != wanted:
            continue

        try:
            table.update_item(
                Key={'session_id': session['session_id']},
                UpdateExpression='SET stack_status = :status',
                ExpressionAttributeValues={':status': stack_status}
            )
            print(f"Session {session['session_id']} marked {stack_status}")
        except ClientError as e:
            print(f"Could not update session {session['session_id']}: {e}")
        return

    print(f"No session in {account_id} is waiting on build {wanted}")


def _still_standing(account_manager, account_id):
    """
    What the nuke left behind, if anything.

    A build that exits 0 is the nuke's opinion of its own work, and it has
    been wrong: a bucket it could not read vanished from its inventory
    instead of failing the run. This asks the account directly, and an
    answer it cannot get counts as something being there.

    The sweep also puts the account-wide settings back on its way through —
    they are not resources, the nuke never sees them, and leaving one on is
    what cost eight days of EC2 failures in game106. It owns the clock for
    both halves; the budget has to cover the whole call, not each part.
    """
    return sweep(client_factory(account_manager, account_id))


def lambda_handler(event, context):
    detail = event.get('detail', {})
    status = detail.get('build-status')
    build_id = detail.get('build-id')

    account_id = _target_account(detail)
    if not account_id or account_id == 'unset':
        print(f"Build {build_id} finished as {status} with no TARGET_ACCOUNT, nothing to do")
        return

    account_manager = get_account_manager()

    if status == 'SUCCEEDED':
        found = _still_standing(account_manager, account_id)
        if not found:
            account_manager.mark_available(account_id)
            _close_session(account_id, build_id, 'CLEANUP_COMPLETE')
            print(f"Account {account_id} wiped, back in the pool")
            return

        # The dangerous case, and the reason this check exists: the build
        # is happy and the account is not empty. Treated exactly like a
        # failed build, so the retry and quarantine already in place do the
        # rest.
        print(f"Account {account_id} is not empty after a successful wipe: {found}")
        reason = (f"cleanup build SUCCEEDED but {account_id} still holds: "
                  + '; '.join(found))
    else:
        # Most failures here are not a broken account, they are an account AWS
        # has not finished letting go of: an ENI left by a Lambda in a VPC takes
        # tens of minutes to be released, and it holds the security group, the
        # subnet and the VPC behind it. Quarantining on the first failure turned
        # that wait into a human errand, and three of them emptied the pool.
        reason = f"cleanup build {status}: {build_id}"

    attempts = account_manager.record_cleanup_failure(account_id, reason)

    if attempts >= MAX_ATTEMPTS:
        account_manager.mark_quarantined(
            account_id, f"{reason} (after {attempts} attempts)"
        )
        _close_session(account_id, build_id, 'CLEANUP_FAILED')
        print(f"Account {account_id} quarantined after {attempts} failed cleanups")
        return

    # Left CLEANING, which already keeps it out of the pool. The janitor
    # starts the next attempt once enough time has passed.
    _close_session(account_id, build_id, 'CLEANUP_FAILED')
    print(f"Cleanup of {account_id} failed ({attempts}/{MAX_ATTEMPTS}), will retry")
