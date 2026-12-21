"""
deploy.py - AWS Free Tier Self-Healing Infrastructure Provisioner
-----------------------------------------------------------------
Provisions all AWS resources for Idea 18 (Autonomous Infrastructure Health
& Self-Healing System) strictly within AWS Free Tier ($0) in us-east-1:
  1. EC2 Security Group + t2.micro Amazon Linux 2023 instance with HTTP health endpoint
  2. Amazon SNS Topic (SelfHealingAlerts) + Email Subscription
  3. Least-Privilege IAM Role for Lambda
  4. AWS Lambda Function (ec2-self-healer)
  5. Two Standard CloudWatch Alarms (Predictive Warning + Critical Failure w/ Metric Math)
  6. Saves all resource IDs/ARNs to aws_resources.json
"""

import io
import json
import os
import time
import zipfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Configuration & Constants
# ---------------------------------------------------------------------------
PROJECT_TAG_KEY = "Project"
PROJECT_TAG_VALUE = "SelfHealingCCP"
INSTANCE_TYPE = "t3.micro"  # Free Tier eligible in us-east-1
SECURITY_GROUP_NAME = "SelfHealingCCP-SG"
SNS_TOPIC_NAME = "SelfHealingAlerts"
IAM_ROLE_NAME = "SelfHealingLambdaRole"
IAM_POLICY_NAME = "SelfHealingLambdaLeastPrivilege"
LAMBDA_FUNCTION_NAME = "ec2-self-healer"
WARNING_ALARM_NAME = "SelfHealing-Warning-HighCPU"
CRITICAL_ALARM_NAME = "SelfHealing-Critical-Failure"
RESOURCES_FILE = Path(__file__).parent / "aws_resources.json"
LAMBDA_SOURCE_FILE = Path(__file__).parent / "lambda_function.py"

# User Data installs a lightweight Python HTTP health endpoint as a systemd
# service on port 80 so it automatically restarts after EC2 reboots.
EC2_USER_DATA = """#!/bin/bash
set -e

cat << 'EOF' > /opt/health_server.py
import http.server
import json
import socket
from datetime import datetime, timezone

class HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/health"):
            payload = {
                "status": "healthy",
                "project": "SelfHealingCCP",
                "hostname": socket.gethostname(),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass

if __name__ == "__main__":
    server = http.server.HTTPServer(("0.0.0.0", 80), HealthHandler)
    server.serve_forever()
EOF

cat << 'EOF' > /etc/systemd/system/health-server.service
[Unit]
Description=SelfHealingCCP HTTP Health Endpoint
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/health_server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable health-server.service
systemctl start health-server.service
"""


def get_latest_al2023_ami(ec2_client) -> str:
    """Fetch the latest Amazon Linux 2023 x86_64 AMI ID via EC2 DescribeImages (Free)."""
    resp = ec2_client.describe_images(
        Owners=["amazon"],
        Filters=[
            {"Name": "name", "Values": ["al2023-ami-2023.*-x86_64"]},
            {"Name": "architecture", "Values": ["x86_64"]},
            {"Name": "state", "Values": ["available"]},
            {"Name": "virtualization-type", "Values": ["hvm"]},
        ],
    )
    images = sorted(resp["Images"], key=lambda img: img["CreationDate"], reverse=True)
    if not images:
        raise RuntimeError("No Amazon Linux 2023 AMI found in this region.")
    ami_id = images[0]["ImageId"]
    print(f"[1/6] Resolved latest Amazon Linux 2023 AMI: {ami_id} ({images[0]['Name']})")
    return ami_id


def create_security_group(ec2_client) -> str:
    """Create (or reuse) a Security Group allowing HTTP port 80 for health checks."""
    vpcs = ec2_client.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])
    if not vpcs["Vpcs"]:
        raise RuntimeError("No default VPC found in this region.")
    vpc_id = vpcs["Vpcs"][0]["VpcId"]

    existing = ec2_client.describe_security_groups(
        Filters=[
            {"Name": "group-name", "Values": [SECURITY_GROUP_NAME]},
            {"Name": "vpc-id", "Values": [vpc_id]},
        ]
    )["SecurityGroups"]

    if existing:
        sg_id = existing[0]["GroupId"]
        print(f"[2/6] Reusing existing Security Group: {sg_id} ({SECURITY_GROUP_NAME})")
    else:
        resp = ec2_client.create_security_group(
            GroupName=SECURITY_GROUP_NAME,
            Description="Allow HTTP health checks for SelfHealingCCP",
            VpcId=vpc_id,
            TagSpecifications=[
                {
                    "ResourceType": "security-group",
                    "Tags": [
                        {"Key": "Name", "Value": SECURITY_GROUP_NAME},
                        {"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE},
                    ],
                }
            ],
        )
        sg_id = resp["GroupId"]
        print(f"[2/6] Created Security Group: {sg_id} ({SECURITY_GROUP_NAME})")

    try:
        ec2_client.authorize_security_group_ingress(
            GroupId=sg_id,
            IpPermissions=[
                {
                    "IpProtocol": "tcp",
                    "FromPort": 80,
                    "ToPort": 80,
                    "IpRanges": [
                        {
                            "CidrIp": "0.0.0.0/0",
                            "Description": "HTTP health endpoint",
                        }
                    ],
                }
            ],
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
            raise

    return sg_id


def launch_ec2_instance(ec2_client, ami_id: str, sg_id: str) -> dict:
    """Launch one Free Tier t2.micro EC2 instance with the HTTP health endpoint."""
    resp = ec2_client.run_instances(
        ImageId=ami_id,
        InstanceType=INSTANCE_TYPE,
        MinCount=1,
        MaxCount=1,
        SecurityGroupIds=[sg_id],
        UserData=EC2_USER_DATA,
        Monitoring={"Enabled": False},  # Basic 5-min monitoring (Free Tier)
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "Name", "Value": "SelfHealingCCP-Server"},
                    {"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE},
                ],
            }
        ],
    )
    instance_id = resp["Instances"][0]["InstanceId"]
    print(f"[2/6] Launched EC2 instance {instance_id} ({INSTANCE_TYPE}). Waiting for running state...")

    waiter = ec2_client.get_waiter("instance_running")
    waiter.wait(InstanceIds=[instance_id])

    desc = ec2_client.describe_instances(InstanceIds=[instance_id])
    inst = desc["Reservations"][0]["Instances"][0]
    public_ip = inst.get("PublicIpAddress", "")
    public_dns = inst.get("PublicDnsName", "")
    health_url = f"http://{public_ip}/health" if public_ip else ""

    print(f"      -> Instance running! Public IP: {public_ip} | Health URL: {health_url}")
    return {
        "instance_id": instance_id,
        "instance_type": INSTANCE_TYPE,
        "ami_id": ami_id,
        "public_ip": public_ip,
        "public_dns": public_dns,
        "health_url": health_url,
        "security_group_id": sg_id,
        "security_group_name": SECURITY_GROUP_NAME,
    }


def create_sns_topic_and_subscription(sns_client, email: str) -> dict:
    """Create SNS topic SelfHealingAlerts and subscribe the user's email."""
    topic_resp = sns_client.create_topic(
        Name=SNS_TOPIC_NAME,
        Tags=[{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
    )
    topic_arn = topic_resp["TopicArn"]

    sub_resp = sns_client.subscribe(
        TopicArn=topic_arn,
        Protocol="email",
        Endpoint=email,
        ReturnSubscriptionArn=True,
    )
    print(f"[3/6] Created SNS Topic: {topic_arn}")
    print(f"      -> Subscribed {email} (check inbox and click 'Confirm subscription')")
    return {
        "topic_name": SNS_TOPIC_NAME,
        "topic_arn": topic_arn,
        "email": email,
        "subscription_arn": sub_resp.get("SubscriptionArn", "pending confirmation"),
    }


def create_lambda_iam_role(
    iam_client, region: str, account_id: str, instance_id: str, topic_arn: str
) -> dict:
    """Create a least-privilege IAM Role for the ec2-self-healer Lambda function."""
    trust_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }

    try:
        role_resp = iam_client.create_role(
            RoleName=IAM_ROLE_NAME,
            AssumeRolePolicyDocument=json.dumps(trust_policy),
            Description="Least-privilege role for SelfHealingCCP Lambda self-healer",
            Tags=[{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
        )
        role_arn = role_resp["Role"]["Arn"]
        print(f"[4/6] Created IAM Role: {IAM_ROLE_NAME}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "EntityAlreadyExists":
            role_arn = iam_client.get_role(RoleName=IAM_ROLE_NAME)["Role"]["Arn"]
            print(f"[4/6] Reusing existing IAM Role: {IAM_ROLE_NAME}")
        else:
            raise

    least_privilege_policy = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "EC2DescribeReadOnly",
                "Effect": "Allow",
                "Action": [
                    "ec2:DescribeInstances",
                    "ec2:DescribeInstanceStatus",
                ],
                "Resource": "*",
            },
            {
                "Sid": "EC2HealTargetInstanceOnly",
                "Effect": "Allow",
                "Action": [
                    "ec2:StartInstances",
                    "ec2:RebootInstances",
                ],
                "Resource": f"arn:aws:ec2:{region}:{account_id}:instance/{instance_id}",
            },
            {
                "Sid": "SNSPublishAlertsTopicOnly",
                "Effect": "Allow",
                "Action": ["sns:Publish"],
                "Resource": topic_arn,
            },
            {
                "Sid": "CloudWatchLogsForLambda",
                "Effect": "Allow",
                "Action": [
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                "Resource": f"arn:aws:logs:{region}:{account_id}:log-group:/aws/lambda/{LAMBDA_FUNCTION_NAME}:*",
            },
        ],
    }

    iam_client.put_role_policy(
        RoleName=IAM_ROLE_NAME,
        PolicyName=IAM_POLICY_NAME,
        PolicyDocument=json.dumps(least_privilege_policy),
    )
    print(f"      -> Attached least-privilege inline policy: {IAM_POLICY_NAME}")
    print("      -> Waiting 10s for IAM role propagation...")
    time.sleep(10)

    return {
        "role_name": IAM_ROLE_NAME,
        "role_arn": role_arn,
        "policy_name": IAM_POLICY_NAME,
    }


def build_lambda_zip() -> bytes:
    """Package lambda_function.py into an in-memory ZIP archive."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(LAMBDA_SOURCE_FILE, arcname="lambda_function.py")
    buffer.seek(0)
    return buffer.read()


def deploy_lambda_function(
    lambda_client,
    logs_client,
    role_arn: str,
    instance_id: str,
    topic_arn: str,
) -> dict:
    """Create (or update) the ec2-self-healer Python Lambda function."""
    zip_bytes = build_lambda_zip()
    env_vars = {
        "Variables": {
            "INSTANCE_ID": instance_id,
            "SNS_TOPIC_ARN": topic_arn,
        }
    }

    try:
        resp = lambda_client.create_function(
            FunctionName=LAMBDA_FUNCTION_NAME,
            Runtime="python3.12",
            Role=role_arn,
            Handler="lambda_function.lambda_handler",
            Code={"ZipFile": zip_bytes},
            Description="Autonomous EC2 self-healing function for SelfHealingCCP",
            Timeout=30,
            MemorySize=128,
            Environment=env_vars,
            Tags={PROJECT_TAG_KEY: PROJECT_TAG_VALUE},
        )
        function_arn = resp["FunctionArn"]
        print(f"[5/6] Created Lambda Function: {LAMBDA_FUNCTION_NAME}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ResourceConflictException":
            lambda_client.update_function_code(
                FunctionName=LAMBDA_FUNCTION_NAME, ZipFile=zip_bytes
            )
            waiter = lambda_client.get_waiter("function_updated")
            waiter.wait(FunctionName=LAMBDA_FUNCTION_NAME)
            resp = lambda_client.update_function_configuration(
                FunctionName=LAMBDA_FUNCTION_NAME,
                Role=role_arn,
                Environment=env_vars,
                Timeout=30,
                MemorySize=128,
            )
            function_arn = resp["FunctionArn"]
            print(f"[5/6] Updated existing Lambda Function: {LAMBDA_FUNCTION_NAME}")
        else:
            raise

    # Wait until Lambda is active before attaching permissions / alarm actions
    waiter = lambda_client.get_waiter("function_active_v2")
    waiter.wait(FunctionName=LAMBDA_FUNCTION_NAME)

    # Create log group with 7-day retention to stay well within Free Tier
    log_group_name = f"/aws/lambda/{LAMBDA_FUNCTION_NAME}"
    try:
        logs_client.create_log_group(
            logGroupName=log_group_name,
            tags={PROJECT_TAG_KEY: PROJECT_TAG_VALUE},
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceAlreadyExistsException":
            raise
    logs_client.put_retention_policy(logGroupName=log_group_name, retentionInDays=7)

    return {
        "function_name": LAMBDA_FUNCTION_NAME,
        "function_arn": function_arn,
        "log_group_name": log_group_name,
    }


def create_cloudwatch_alarms(
    cw_client,
    lambda_client,
    region: str,
    account_id: str,
    instance_id: str,
    topic_arn: str,
    lambda_arn: str,
) -> dict:
    """Create two Free-Tier standard CloudWatch Alarms (Warning + Critical)."""
    critical_alarm_arn = (
        f"arn:aws:cloudwatch:{region}:{account_id}:alarm:{CRITICAL_ALARM_NAME}"
    )

    # Grant CloudWatch Alarms permission to directly invoke the Lambda function
    try:
        lambda_client.add_permission(
            FunctionName=LAMBDA_FUNCTION_NAME,
            StatementId="AllowCloudWatchCriticalAlarmInvoke",
            Action="lambda:InvokeFunction",
            Principal="lambda.alarms.cloudwatch.amazonaws.com",
            SourceArn=critical_alarm_arn,
            SourceAccount=account_id,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceConflictException":
            raise

    # Alarm 1: Predictive Warning (CPUUtilization >= 75% -> SNS email)
    cw_client.put_metric_alarm(
        AlarmName=WARNING_ALARM_NAME,
        AlarmDescription="Predictive Warning: EC2 CPUUtilization >= 75%",
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        Statistic="Average",
        Period=300,  # 5-min Basic Monitoring (Free Tier)
        EvaluationPeriods=1,
        Threshold=75.0,
        ComparisonOperator="GreaterThanOrEqualToThreshold",
        TreatMissingData="notBreaching",
        ActionsEnabled=True,
        AlarmActions=[topic_arn],
        Tags=[{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
    )
    print(f"[6/6] Created Predictive Warning Alarm: {WARNING_ALARM_NAME}")

    # Alarm 2: Critical Failure (CPUUtilization >= 90% OR StatusCheckFailed >= 1)
    # Uses Metric Math on a single standard alarm to avoid paid Composite Alarms ($0.50/mo).
    cw_client.put_metric_alarm(
        AlarmName=CRITICAL_ALARM_NAME,
        AlarmDescription=(
            "Critical Failure: EC2 CPUUtilization >= 90% OR StatusCheckFailed >= 1. "
            "Notifies SNS and invokes ec2-self-healer Lambda."
        ),
        EvaluationPeriods=1,
        Threshold=1.0,
        ComparisonOperator="GreaterThanOrEqualToThreshold",
        TreatMissingData="notBreaching",
        ActionsEnabled=True,
        AlarmActions=[topic_arn, lambda_arn],
        Metrics=[
            {
                "Id": "m1",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/EC2",
                        "MetricName": "CPUUtilization",
                        "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
                    },
                    "Period": 300,
                    "Stat": "Average",
                },
                "ReturnData": False,
            },
            {
                "Id": "m2",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/EC2",
                        "MetricName": "StatusCheckFailed",
                        "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
                    },
                    "Period": 300,
                    "Stat": "Maximum",
                },
                "ReturnData": False,
            },
            {
                "Id": "e1",
                "Expression": "IF(m1 >= 90, 1, 0) + IF(m2 >= 1, 1, 0)",
                "Label": "CriticalFailureCondition",
                "ReturnData": True,
            },
        ],
        Tags=[{"Key": PROJECT_TAG_KEY, "Value": PROJECT_TAG_VALUE}],
    )
    print(f"      -> Created Critical Failure Alarm: {CRITICAL_ALARM_NAME}")

    return {
        "warning_alarm_name": WARNING_ALARM_NAME,
        "critical_alarm_name": CRITICAL_ALARM_NAME,
        "critical_alarm_arn": critical_alarm_arn,
    }


def main():
    load_dotenv()
    region = os.getenv("AWS_REGION", "us-east-1")
    alert_email = os.getenv("ALERT_EMAIL", "").strip()
    if not alert_email:
        alert_email = input("Enter email address for SNS alerts: ").strip()
    if not alert_email:
        raise ValueError("ALERT_EMAIL is required.")

    session = boto3.Session(region_name=region)
    sts_client = session.client("sts")
    ec2_client = session.client("ec2")
    sns_client = session.client("sns")
    iam_client = session.client("iam")
    lambda_client = session.client("lambda")
    logs_client = session.client("logs")
    cw_client = session.client("cloudwatch")

    identity = sts_client.get_caller_identity()
    account_id = identity["Account"]

    print("=" * 64)
    print(" Deploying Self-Healing AWS Infrastructure (Free Tier)")
    print(f" Account: {account_id} | Region: {region}")
    print("=" * 64)

    ami_id = get_latest_al2023_ami(ec2_client)
    sg_id = create_security_group(ec2_client)
    ec2_info = launch_ec2_instance(ec2_client, ami_id, sg_id)
    sns_info = create_sns_topic_and_subscription(sns_client, alert_email)
    iam_info = create_lambda_iam_role(
        iam_client, region, account_id, ec2_info["instance_id"], sns_info["topic_arn"]
    )
    lambda_info = deploy_lambda_function(
        lambda_client,
        logs_client,
        iam_info["role_arn"],
        ec2_info["instance_id"],
        sns_info["topic_arn"],
    )
    alarm_info = create_cloudwatch_alarms(
        cw_client,
        lambda_client,
        region,
        account_id,
        ec2_info["instance_id"],
        sns_info["topic_arn"],
        lambda_info["function_arn"],
    )

    resources = {
        "region": region,
        "account_id": account_id,
        "project_tag": f"{PROJECT_TAG_KEY}={PROJECT_TAG_VALUE}",
        "ec2": ec2_info,
        "sns": sns_info,
        "iam": iam_info,
        "lambda": lambda_info,
        "cloudwatch_alarms": alarm_info,
    }

    RESOURCES_FILE.write_text(json.dumps(resources, indent=2), encoding="utf-8")
    print("\n" + "=" * 64)
    print(f" Deployment complete! Saved resource IDs to {RESOURCES_FILE.name}")
    print("=" * 64)
    print(f" EC2 Instance ID   : {ec2_info['instance_id']}")
    print(f" Health Endpoint   : {ec2_info['health_url']} (ready ~30-60s after boot)")
    print(f" SNS Topic ARN     : {sns_info['topic_arn']}")
    print(f" Lambda ARN        : {lambda_info['function_arn']}")
    print(f" IAM Role Name     : {iam_info['role_name']}")
    print(f" Warning Alarm     : {alarm_info['warning_alarm_name']}")
    print(f" Critical Alarm    : {alarm_info['critical_alarm_name']}")
    print("=" * 64)
    print(f" ACTION REQUIRED: Check {alert_email} and confirm the AWS SNS email!")


if __name__ == "__main__":
    main()
