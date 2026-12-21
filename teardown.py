"""
teardown.py - Clean AWS Resource Teardown Script
------------------------------------------------
Reads aws_resources.json and cleanly deletes every AWS resource created
by deploy.py in reverse dependency order so your AWS account returns to $0.
"""

import json
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

RESOURCES_FILE = Path(__file__).parent / "aws_resources.json"


def safe_delete(label: str, func) -> None:
    """Execute a deletion call and gracefully handle already-deleted resources."""
    try:
        func()
        print(f"[OK] Deleted {label}")
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in (
            "ResourceNotFoundException",
            "NoSuchEntity",
            "NotFound",
            "InvalidInstanceID.NotFound",
            "InvalidGroup.NotFound",
        ):
            print(f"[SKIP] {label} already deleted ({code})")
        else:
            print(f"[WARN] Could not delete {label}: {exc}")


def main():
    if not RESOURCES_FILE.exists():
        print(f"[ERROR] {RESOURCES_FILE.name} not found. Nothing to tear down.")
        return

    resources = json.loads(RESOURCES_FILE.read_text(encoding="utf-8"))
    region = resources.get("region", "us-east-1")

    session = boto3.Session(region_name=region)
    cw_client = session.client("cloudwatch")
    lambda_client = session.client("lambda")
    logs_client = session.client("logs")
    sns_client = session.client("sns")
    iam_client = session.client("iam")
    ec2_client = session.client("ec2")

    print("=" * 60)
    print(f" Tearing Down SelfHealingCCP Resources in {region}")
    print("=" * 60)

    # 1. Delete CloudWatch Alarms
    alarms = resources.get("cloudwatch_alarms", {})
    alarm_names = [
        name
        for name in (
            alarms.get("warning_alarm_name"),
            alarms.get("critical_alarm_name"),
        )
        if name
    ]
    if alarm_names:
        safe_delete(
            f"CloudWatch Alarms ({', '.join(alarm_names)})",
            lambda: cw_client.delete_alarms(AlarmNames=alarm_names),
        )

    # 2. Delete Lambda Function & CloudWatch Log Group
    lambda_info = resources.get("lambda", {})
    fn_name = lambda_info.get("function_name")
    if fn_name:
        safe_delete(
            f"Lambda Function ({fn_name})",
            lambda: lambda_client.delete_function(FunctionName=fn_name),
        )
    log_group = lambda_info.get("log_group_name")
    if log_group:
        safe_delete(
            f"CloudWatch Log Group ({log_group})",
            lambda: logs_client.delete_log_group(logGroupName=log_group),
        )

    # 3. Delete SNS Topic (also removes associated subscriptions)
    topic_arn = resources.get("sns", {}).get("topic_arn")
    if topic_arn:
        safe_delete(
            f"SNS Topic ({topic_arn})",
            lambda: sns_client.delete_topic(TopicArn=topic_arn),
        )

    # 4. Delete IAM Inline Policy & Role
    iam_info = resources.get("iam", {})
    role_name = iam_info.get("role_name")
    policy_name = iam_info.get("policy_name")
    if role_name and policy_name:
        safe_delete(
            f"IAM Inline Policy ({policy_name})",
            lambda: iam_client.delete_role_policy(
                RoleName=role_name, PolicyName=policy_name
            ),
        )
    if role_name:
        safe_delete(
            f"IAM Role ({role_name})",
            lambda: iam_client.delete_role(RoleName=role_name),
        )

    # 5. Terminate EC2 Instance & Wait Before Deleting Security Group
    ec2_info = resources.get("ec2", {})
    instance_id = ec2_info.get("instance_id")
    if instance_id:
        safe_delete(
            f"EC2 Instance ({instance_id})",
            lambda: ec2_client.terminate_instances(InstanceIds=[instance_id]),
        )
        print(f"      -> Waiting for EC2 instance {instance_id} to terminate...")
        try:
            waiter = ec2_client.get_waiter("instance_terminated")
            waiter.wait(InstanceIds=[instance_id])
            print(f"[OK] EC2 Instance {instance_id} terminated.")
        except ClientError as exc:
            print(f"[WARN] Waiter interrupted: {exc}")

    # 6. Delete Security Group
    sg_id = ec2_info.get("security_group_id")
    if sg_id:
        safe_delete(
            f"Security Group ({sg_id})",
            lambda: ec2_client.delete_security_group(GroupId=sg_id),
        )

    RESOURCES_FILE.unlink(missing_ok=True)
    print("=" * 60)
    print(" Teardown complete! Removed aws_resources.json.")
    print("=" * 60)


if __name__ == "__main__":
    main()
