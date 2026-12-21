"""
AWS Lambda Function: ec2-self-healer
------------------------------------
Triggered by Amazon CloudWatch Critical Failure Alarm (or manual test invoke).
Inspects the target EC2 instance state, performs autonomous recovery
(start if stopped, reboot if running/unhealthy), and sends a formatted
recovery confirmation email via Amazon SNS.
"""

import json
import os
from datetime import datetime, timezone
import boto3
from botocore.exceptions import ClientError

ec2_client = boto3.client("ec2")
sns_client = boto3.client("sns")


def get_instance_health(instance_id: str) -> dict:
    """Fetch EC2 lifecycle state and AWS status check results."""
    desc = ec2_client.describe_instances(InstanceIds=[instance_id])
    instance = desc["Reservations"][0]["Instances"][0]
    state = instance["State"]["Name"]

    status_resp = ec2_client.describe_instance_status(
        InstanceIds=[instance_id],
        IncludeAllInstances=True,
    )
    statuses = status_resp.get("InstanceStatuses", [])
    if statuses:
        sys_status = statuses[0].get("SystemStatus", {}).get("Status", "unknown")
        inst_status = statuses[0].get("InstanceStatus", {}).get("Status", "unknown")
    else:
        sys_status = "not-applicable"
        inst_status = "not-applicable"

    return {
        "instance_id": instance_id,
        "state": state,
        "system_status": sys_status,
        "instance_status": inst_status,
        "public_ip": instance.get("PublicIpAddress", "N/A"),
    }


def heal_instance(instance_id: str, current_state: str) -> str:
    """Execute autonomous recovery action based on current EC2 state."""
    if current_state == "stopped":
        ec2_client.start_instances(InstanceIds=[instance_id])
        return "STARTED stopped EC2 instance"
    if current_state == "running":
        ec2_client.reboot_instances(InstanceIds=[instance_id])
        return "REBOOTED running/unhealthy EC2 instance"
    return f"NO ACTION TAKEN (instance is in transitional state: '{current_state}')"


def send_recovery_email(
    sns_topic_arn: str,
    alarm_name: str,
    alarm_reason: str,
    health: dict,
    action_taken: str,
) -> None:
    """Publish a formatted self-healing report to the SNS topic."""
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = f"[Self-Healing AWS] Recovery Action Executed on {health['instance_id']}"
    message = (
        "Autonomous Infrastructure Self-Healing Report\n"
        "=============================================\n"
        f"Timestamp       : {timestamp}\n"
        f"Trigger Alarm   : {alarm_name}\n"
        f"Alarm Reason    : {alarm_reason}\n\n"
        "Instance Diagnostics:\n"
        f"  Instance ID     : {health['instance_id']}\n"
        f"  Previous State  : {health['state']}\n"
        f"  System Status   : {health['system_status']}\n"
        f"  Instance Status : {health['instance_status']}\n"
        f"  Public IP       : {health['public_ip']}\n\n"
        f"Remediation Action:\n"
        f"  >> {action_taken}\n\n"
        "Next Steps:\n"
        "  CloudWatch will continue monitoring CPUUtilization and StatusCheckFailed.\n"
        "  The systemd health endpoint will automatically resume on port 80.\n"
    )
    sns_client.publish(
        TopicArn=sns_topic_arn,
        Subject=subject[:100],
        Message=message,
    )


def lambda_handler(event, context):
    """Main Lambda entry point."""
    instance_id = os.environ["INSTANCE_ID"]
    sns_topic_arn = os.environ["SNS_TOPIC_ARN"]

    # Extract CloudWatch Alarm metadata if invoked by an alarm
    alarm_data = event.get("alarmData", {}) if isinstance(event, dict) else {}
    alarm_name = alarm_data.get("alarmName", "Manual / Direct Invocation")
    alarm_reason = alarm_data.get("state", {}).get(
        "reason", "Triggered manually or outside standard CloudWatch payload."
    )

    print(f"[INFO] Self-healing triggered by: {alarm_name}")
    print(f"[INFO] Target EC2 Instance: {instance_id}")

    try:
        health = get_instance_health(instance_id)
        print(f"[INFO] Instance health before remediation: {json.dumps(health)}")

        action_taken = heal_instance(instance_id, health["state"])
        print(f"[INFO] Action taken: {action_taken}")

        send_recovery_email(
            sns_topic_arn=sns_topic_arn,
            alarm_name=alarm_name,
            alarm_reason=alarm_reason,
            health=health,
            action_taken=action_taken,
        )
        print("[INFO] Recovery confirmation email sent via SNS.")

        return {
            "statusCode": 200,
            "body": json.dumps(
                {
                    "status": "remediation_executed",
                    "instance_id": instance_id,
                    "previous_state": health["state"],
                    "action_taken": action_taken,
                    "alarm_name": alarm_name,
                }
            ),
        }

    except ClientError as exc:
        error_msg = f"AWS API error during self-healing: {exc}"
        print(f"[ERROR] {error_msg}")
        raise
