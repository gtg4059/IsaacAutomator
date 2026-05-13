# region copyright
# Copyright 2023-2026 NVIDIA Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# endregion

"""
Utils for AWS
"""

import json
import shlex
from pathlib import Path

import click

from src.python.config import c as config
from src.python.utils import (
    colorize_error,
    colorize_info,
    shell_command,
)

# AWS credentials are stored in state/.aws/ which is symlinked to /root/.aws/
# in the Docker container. This makes them compatible with the AWS CLI
# and terraform's default credential chain, similar to how Azure and GCP
# credentials are handled via state/.azure/ and state/.gcp/.

AWS_STATE_DIR = f"{config['state_dir']}/.aws"


def _aws_cli_get(key, verbose=False):
    """
    Read a value from the AWS CLI configuration.
    Returns the value or empty string if not set.
    """
    res = shell_command(
        f"aws configure get {key}",
        verbose=verbose,
        exit_on_error=False,
        capture_output=True,
    )
    if res.returncode == 0:
        return res.stdout.decode().strip()
    return ""


def aws_cli_set(key, value, verbose=False):
    """
    Set a value in the AWS CLI configuration.
    """
    shell_command(
        f"aws configure set {key} '{value}'",
        verbose=verbose,
        exit_on_error=True,
        capture_output=True,
    )


def aws_load_credentials(verbose=False):
    """
    Load AWS credentials from the AWS CLI configuration.
    Returns dict with aws_access_key_id, aws_secret_access_key, aws_session_token, region.
    """
    if verbose:
        click.echo(colorize_info(f"* Loading AWS credentials from {AWS_STATE_DIR}/"))

    creds = {
        "aws_access_key_id": _aws_cli_get("aws_access_key_id", verbose=verbose),
        "aws_secret_access_key": _aws_cli_get("aws_secret_access_key", verbose=verbose),
        "aws_session_token": _aws_cli_get("aws_session_token", verbose=verbose),
        "region": _aws_cli_get("region", verbose=verbose),
    }

    if verbose:
        has_key = bool(creds.get("aws_access_key_id"))
        has_secret = bool(creds.get("aws_secret_access_key"))
        has_token = bool(creds.get("aws_session_token"))
        click.echo(
            colorize_info(
                f"* AWS credentials loaded: key={'yes' if has_key else 'no'},"
                f" secret={'yes' if has_secret else 'no'},"
                f" token={'yes' if has_token else 'no'},"
                f" region={creds.get('region') or '(not set)'}"
            )
        )

    return creds


def _parse_capacity_block_purchase_response(payload: dict):
    """
    Extract the reservation metadata needed to launch instances into
    a purchased Capacity Block.
    """

    reservation = payload.get("CapacityReservation") or {}
    blocks = payload.get("CapacityBlocks") or []
    block = blocks[0] if len(blocks) > 0 else {}
    capacity_reservation_ids = block.get("CapacityReservationIds") or []

    capacity_reservation_id = reservation.get("CapacityReservationId") or (
        capacity_reservation_ids[0] if len(capacity_reservation_ids) > 0 else ""
    )
    availability_zone = reservation.get("AvailabilityZone") or block.get(
        "AvailabilityZone", ""
    )

    if not capacity_reservation_id or not availability_zone:
        raise click.ClickException(
            "AWS returned an incomplete Capacity Block response."
            " Missing CapacityReservationId or AvailabilityZone."
        )

    return {
        "capacity_block_id": reservation.get("CapacityBlockId")
        or block.get("CapacityBlockId", ""),
        "capacity_reservation_id": capacity_reservation_id,
        "availability_zone": availability_zone,
        "state": reservation.get("State") or block.get("State", ""),
        "start_date": reservation.get("StartDate") or block.get("StartDate", ""),
        "end_date": reservation.get("EndDate") or block.get("EndDate", ""),
    }


def aws_purchase_capacity_block(
    capacity_block_offering_id: str,
    instance_platform: str = "Linux/UNIX",
    deployment_name: str = "",
    region: str = "",
    verbose: bool = False,
):
    """
    Purchase a Capacity Block and return the metadata needed for launching
    into it.
    """

    if not capacity_block_offering_id:
        raise click.ClickException(
            "--capacity-block-offering-id is required when "
            "--instance-market-mode=capacity-block."
        )

    command = (
        "aws ec2 purchase-capacity-block "
        + f"--capacity-block-offering-id {shlex.quote(capacity_block_offering_id)} "
        + f"--instance-platform {shlex.quote(instance_platform)} "
        + "--output json --no-cli-pager"
    )

    if region:
        command += f" --region {shlex.quote(region)}"

    if deployment_name:
        tag_specifications = [
            {
                "ResourceType": "capacity-block",
                "Tags": [{"Key": "Deployment", "Value": deployment_name}],
            }
        ]
        command += " --tag-specifications " + shlex.quote(
            json.dumps(tag_specifications)
        )

    res = shell_command(
        command,
        verbose=verbose,
        exit_on_error=False,
        capture_output=True,
    )

    if res.returncode != 0:
        stderr = res.stderr.decode().strip() if res.stderr else "(no output)"
        raise click.ClickException(f"Failed to purchase Capacity Block: {stderr}")

    try:
        payload = json.loads(res.stdout.decode())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise click.ClickException(
            f"Failed to parse Capacity Block purchase response: {e}"
        ) from e

    return _parse_capacity_block_purchase_response(payload)


def _aws_clear_credentials(verbose=False):
    """
    Remove explicit credentials from ~/.aws/credentials so the default
    credential chain falls through to SSO.
    """
    creds_file = Path(AWS_STATE_DIR) / "credentials"
    if creds_file.exists():
        if verbose:
            click.echo(colorize_info("* Clearing stale credentials file..."))
        creds_file.unlink()


def _aws_sts_check(region="us-east-1", verbose=False):
    """
    Check if current AWS credentials are valid by calling sts get-caller-identity
    using the default credential chain.
    Returns True if credentials are valid, False otherwise.
    """
    res = shell_command(
        f"AWS_DEFAULT_REGION='{region}' aws sts get-caller-identity",
        verbose=verbose,
        exit_on_error=False,
        capture_output=True,
    )

    if verbose:
        if res.returncode == 0:
            click.echo(colorize_info(f"* STS response: {res.stdout.decode().strip()}"))
        else:
            stderr = res.stderr.decode().strip() if res.stderr else "(no output)"
            click.echo(colorize_info(f"* STS validation failed: {stderr}"))

    return res.returncode == 0


def _aws_export_credentials(verbose=False):
    """
    Export resolved AWS credentials (e.g. from SSO login) into the AWS CLI
    config so that tools like Terraform can use them via the default
    credential chain.
    """
    res = shell_command(
        "aws configure export-credentials --format process",
        verbose=verbose,
        exit_on_error=False,
        capture_output=True,
    )

    if res.returncode != 0:
        if verbose:
            stderr = res.stderr.decode().strip() if res.stderr else "(no output)"
            click.echo(colorize_info(f"* Failed to export credentials: {stderr}"))
        return False

    try:
        exported = json.loads(res.stdout.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        if verbose:
            click.echo(colorize_info("* Failed to parse exported credentials."))
        return False

    access_key = exported.get("AccessKeyId", "")
    secret_key = exported.get("SecretAccessKey", "")
    session_token = exported.get("SessionToken", "")

    if not access_key or not secret_key:
        if verbose:
            click.echo(colorize_info("* Exported credentials are incomplete."))
        return False

    click.echo(
        colorize_info("* Exporting SSO credentials to AWS config for Terraform...")
    )
    aws_cli_set("aws_access_key_id", access_key, verbose=verbose)
    aws_cli_set("aws_secret_access_key", secret_key, verbose=verbose)
    if session_token:
        aws_cli_set("aws_session_token", session_token, verbose=verbose)

    return True


def _aws_sso_login(verbose=False):
    """
    Run `aws login --remote` to authenticate via SSO.
    """
    Path(AWS_STATE_DIR).mkdir(parents=True, exist_ok=True)
    click.echo(colorize_info("* Running `aws login --remote`..."))
    shell_command(
        "aws login --remote",
        verbose=verbose,
        exit_on_error=False,
    )


def aws_validate_credentials(deployment_name=None, region=None, verbose=False):
    """
    Validate AWS credentials using SSO login flow.

    Clears any stale exported credentials, checks the default credential chain,
    and if invalid, runs `aws login --remote` to authenticate. After successful
    login, exports resolved credentials so Terraform and Packer can use them.

    Since ~/.aws is symlinked to state/.aws/, credentials persist across
    container restarts.

    If region is provided, it will be used for validation and saved to config.
    """
    click.echo(colorize_info("* Validating AWS credentials..."))

    stored_region = _aws_cli_get("region", verbose=verbose)
    effective_region = region or stored_region or "us-east-1"

    if verbose:
        click.echo(colorize_info(f"* Using region: {effective_region}"))

    # clear stale exported credentials so the default chain uses SSO
    _aws_clear_credentials(verbose=verbose)

    # check if we have a valid SSO session
    if _aws_sts_check(region=effective_region, verbose=verbose):
        click.echo(colorize_info("* AWS credentials are valid!"))
        _aws_export_credentials(verbose=verbose)
        _aws_set_region(region, stored_region, effective_region, verbose)
        return

    # no valid session — run SSO login
    click.echo(colorize_info("* AWS credentials are invalid, expired, or not configured."))

    while True:
        _aws_sso_login(verbose=verbose)

        click.echo(colorize_info("* Validating credentials..."))
        if _aws_sts_check(region=effective_region, verbose=verbose):
            click.echo(colorize_info("* AWS credentials are valid!"))
            _aws_export_credentials(verbose=verbose)
            _aws_set_region(region, stored_region, effective_region, verbose)
            break
        else:
            click.echo(
                colorize_error("* AWS credentials are still invalid. Please try again.")
            )


def _aws_set_region(region, stored_region, effective_region, verbose=False):
    """Save region to AWS config if needed."""
    if region and region != stored_region:
        if verbose:
            click.echo(colorize_info(f"* Updating stored region to: {region}"))
        aws_cli_set("region", region, verbose=verbose)
    elif not stored_region and effective_region:
        if verbose:
            click.echo(colorize_info(f"* Setting region to: {effective_region}"))
        aws_cli_set("region", effective_region, verbose=verbose)


def aws_stop_instance(instance_id, verbose=False):
    shell_command(
        f"aws ec2 stop-instances --instance-ids '{instance_id}'",
        verbose=verbose,
        exit_on_error=True,
        capture_output=True,
    )


def aws_start_instance(instance_id, verbose=False):
    shell_command(
        f"aws ec2 start-instances --instance-ids '{instance_id}'",
        verbose=verbose,
        exit_on_error=True,
        capture_output=True,
    )


def aws_get_instance_status(instance_id, verbose=False):
    """
    Query instance status
    Returns: "stopping" | "stopped" | "pending" | "running"
    """
    status = (
        shell_command(
            f"aws ec2 describe-instances --instance-ids '{instance_id}'"
            + " | jq -r .Reservations[0].Instances[0].State.Name",
            verbose=verbose,
            exit_on_error=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    return status
