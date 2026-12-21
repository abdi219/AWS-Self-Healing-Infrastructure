"""
app.py - Autonomous Infrastructure Health & Self-Healing Dashboard Backend
--------------------------------------------------------------------------
Flask + boto3 backend that reads aws_resources.json and serves:
  - GET  /                    : Production observability dashboard UI
  - GET  /api/status          : Live EC2, /health probe, CloudWatch metrics &
                                alarms, dependency map, and incident logs
  - POST /api/simulate-failure: Confirmation-gated live failure simulation
                                (Critical EC2 Stop + Alarm OR Warning Alarm)
"""

import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import requests
from botocore.exceptions import ClientError
from flask import Flask, jsonify, render_template, request

# ---------------------------------------------------------------------------
# App & AWS Resource Initialization
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent
RESOURCES_FILE = BASE_DIR / "aws_resources.json"

app = Flask(__name__)

# In-memory store for locally triggered simulation events & active state
LOCAL_EVENTS: list[dict] = []
SIMULATION_LOCK = threading.Lock()
ACTIVE_SIMULATION: dict = {
    "in_progress": False,
    "mode": None,
    "stage": None,
    "started_at": None,
}


def load_resources() -> dict:
    """Load AWS resource identifiers produced by deploy.py."""
    if not RESOURCES_FILE.exists():
        raise FileNotFoundError(
            "aws_resources.json not found. Run deploy.py first to provision infrastructure."
        )
    return json.loads(RESOURCES_FILE.read_text(encoding="utf-8"))


def get_aws_clients(region: str) -> dict:
    """Create boto3 clients using the local AWS CLI credentials."""
    session = boto3.Session(region_name=region)
    return {
        "ec2": session.client("ec2"),
        "cw": session.client("cloudwatch"),
        "logs": session.client("logs"),
    }


def record_local_event(
    event_type: str,
    source: str,
    action: str,
    duration_ms: float | None = None,
) -> None:
    """Append a structured event to the local chronological incident log."""
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event_type": event_type,
        "source": source,
        "action": action,
        "duration": f"{int(round(duration_ms))} ms" if duration_ms is not None else "—",
    }
    with SIMULATION_LOCK:
        LOCAL_EVENTS.insert(0, entry)
        del LOCAL_EVENTS[40:]


# ---------------------------------------------------------------------------
# Live AWS Telemetry Collectors
# ---------------------------------------------------------------------------
def fetch_ec2_and_health(ec2_client, instance_id: str) -> tuple[dict, dict]:
    """Query EC2 lifecycle state, status checks, and live HTTP /health endpoint."""
    desc = ec2_client.describe_instances(InstanceIds=[instance_id])
    inst = desc["Reservations"][0]["Instances"][0]

    state = inst["State"]["Name"]
    public_ip = inst.get("PublicIpAddress") or ""
    public_dns = inst.get("PublicDnsName") or ""
    health_url = f"http://{public_ip}/health" if public_ip else ""
    launch_time = (
        inst["LaunchTime"].astimezone(timezone.utc).isoformat()
        if inst.get("LaunchTime")
        else None
    )

    # AWS system & instance status checks
    sys_status = "not-applicable"
    inst_status = "not-applicable"
    try:
        st_resp = ec2_client.describe_instance_status(
            InstanceIds=[instance_id], IncludeAllInstances=True
        )
        statuses = st_resp.get("InstanceStatuses", [])
        if statuses:
            sys_status = statuses[0].get("SystemStatus", {}).get("Status", "unknown")
            inst_status = statuses[0].get("InstanceStatus", {}).get("Status", "unknown")
    except ClientError:
        pass

    ec2_data = {
        "instance_id": instance_id,
        "instance_type": inst.get("InstanceType", "t3.micro"),
        "state": state,
        "public_ip": public_ip or "Unassigned",
        "public_dns": public_dns,
        "health_url": health_url,
        "availability_zone": inst.get("Placement", {}).get("AvailabilityZone", ""),
        "launch_time": launch_time,
        "system_status": sys_status,
        "instance_status": inst_status,
    }

    # Live HTTP /health probe
    health_data = {
        "reachable": False,
        "status_code": None,
        "latency_ms": None,
        "url": health_url,
        "error": None,
    }

    if state == "running" and health_url:
        t0 = time.perf_counter()
        try:
            resp = requests.get(health_url, timeout=2.5)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            health_data["status_code"] = resp.status_code
            health_data["latency_ms"] = latency_ms
            health_data["reachable"] = resp.status_code == 200
            if resp.status_code != 200:
                health_data["error"] = f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            health_data["error"] = exc.__class__.__name__
    elif state in ("pending", "stopping"):
        health_data["error"] = f"Instance {state}"
    else:
        health_data["error"] = f"Instance {state}"

    return ec2_data, health_data


def fetch_cpu_metrics(cw_client, instance_id: str, minutes: int = 60) -> dict:
    """Fetch recent CloudWatch CPUUtilization datapoints (5-minute basic period)."""
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(minutes=minutes)

    resp = cw_client.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start_time,
        EndTime=end_time,
        Period=300,
        Statistics=["Average", "Maximum"],
    )

    points = sorted(resp.get("Datapoints", []), key=lambda p: p["Timestamp"])
    series = [
        {
            "timestamp": pt["Timestamp"].astimezone(timezone.utc).isoformat(),
            "label": pt["Timestamp"].astimezone(timezone.utc).strftime("%H:%M"),
            "average": round(float(pt.get("Average", 0.0)), 2),
            "maximum": round(float(pt.get("Maximum", 0.0)), 2),
        }
        for pt in points
    ]

    latest_cpu = series[-1]["average"] if series else None
    peak_cpu = max((p["maximum"] for p in series), default=None)

    return {
        "window_minutes": minutes,
        "period_seconds": 300,
        "latest": latest_cpu,
        "peak": peak_cpu,
        "datapoints": series,
    }


def fetch_alarms(cw_client, warning_name: str, critical_name: str) -> list[dict]:
    """Fetch current CloudWatch alarm states for warning and critical alarms."""
    resp = cw_client.describe_alarms(AlarmNames=[warning_name, critical_name])
    by_name = {a["AlarmName"]: a for a in resp.get("MetricAlarms", [])}

    result = []
    for name, role, threshold_label in (
        (warning_name, "warning", "CPU >= 75%"),
        (critical_name, "critical", "CPU >= 90% or StatusCheck >= 1"),
    ):
        alarm = by_name.get(name)
        if alarm:
            updated = alarm.get("StateUpdatedTimestamp")
            result.append(
                {
                    "name": name,
                    "role": role,
                    "threshold": threshold_label,
                    "state": alarm.get("StateValue", "INSUFFICIENT_DATA"),
                    "reason": alarm.get("StateReason", ""),
                    "updated_at": updated.astimezone(timezone.utc).isoformat()
                    if updated
                    else None,
                }
            )
        else:
            result.append(
                {
                    "name": name,
                    "role": role,
                    "threshold": threshold_label,
                    "state": "NOT_FOUND",
                    "reason": "Alarm not found in CloudWatch",
                    "updated_at": None,
                }
            )
    return result


def fetch_lambda_logs(logs_client, log_group_name: str) -> list[dict]:
    """Read recent self-healing execution events from Lambda CloudWatch Logs."""
    events: list[dict] = []
    try:
        start_ms = int((datetime.now(timezone.utc) - timedelta(hours=24)).timestamp() * 1000)
        resp = logs_client.filter_log_events(
            logGroupName=log_group_name,
            startTime=start_ms,
            limit=60,
        )
        raw_events = resp.get("events", [])
    except ClientError:
        return events

    # Group log lines by Lambda execution stream/request to pair actions with durations
    duration_pattern = re.compile(r"Duration:\s*([0-9.]+)\s*ms")
    last_duration = "—"

    for ev in reversed(raw_events):
        msg = ev.get("message", "").strip()
        ts_iso = datetime.fromtimestamp(
            ev["timestamp"] / 1000.0, tz=timezone.utc
        ).isoformat()

        dur_match = duration_pattern.search(msg)
        if dur_match:
            last_duration = f"{int(round(float(dur_match.group(1))))} ms"
            continue

        if "[INFO] Action taken:" in msg:
            action_text = msg.split("[INFO] Action taken:", 1)[1].strip()
            events.append(
                {
                    "timestamp": ts_iso,
                    "event_type": "RECOVERY",
                    "source": "Lambda",
                    "action": action_text,
                    "duration": last_duration,
                }
            )
        elif "[INFO] Self-healing triggered by:" in msg:
            trigger_text = msg.split("[INFO] Self-healing triggered by:", 1)[1].strip()
            events.append(
                {
                    "timestamp": ts_iso,
                    "event_type": "ALARM",
                    "source": "CloudWatch",
                    "action": f"Triggered ec2-self-healer ({trigger_text})",
                    "duration": "—",
                }
            )
        elif "[INFO] Recovery confirmation email sent" in msg:
            events.append(
                {
                    "timestamp": ts_iso,
                    "event_type": "NOTIFICATION",
                    "source": "SNS",
                    "action": "Recovery confirmation email published to SelfHealingAlerts",
                    "duration": "—",
                }
            )
        elif "[ERROR]" in msg:
            events.append(
                {
                    "timestamp": ts_iso,
                    "event_type": "ERROR",
                    "source": "Lambda",
                    "action": msg.replace("[ERROR]", "").strip(),
                    "duration": last_duration,
                }
            )

    return events[:25]


def derive_system_status_and_dependencies(
    ec2_data: dict,
    health_data: dict,
    cpu_data: dict,
    alarms: list[dict],
) -> tuple[str, str, dict]:
    """Compute overall system status and component dependency states."""
    ec2_state = ec2_data["state"]
    warning_alarm = next((a for a in alarms if a["role"] == "warning"), {})
    critical_alarm = next((a for a in alarms if a["role"] == "critical"), {})
    latest_cpu = cpu_data.get("latest")

    warning_active = warning_alarm.get("state") == "ALARM"
    critical_active = critical_alarm.get("state") == "ALARM"
    high_cpu = latest_cpu is not None and latest_cpu >= 75.0
    crit_cpu = latest_cpu is not None and latest_cpu >= 90.0

    with SIMULATION_LOCK:
        sim_active = ACTIVE_SIMULATION["in_progress"]
        sim_stage = ACTIVE_SIMULATION["stage"]

    # Derive overall status
    if ec2_state in ("stopped", "stopping", "terminated", "shutting-down"):
        overall = "Failed"
        summary = (
            sim_stage
            if sim_active and sim_stage
            else f"EC2 compute node is {ec2_state}; autonomous recovery required."
        )
    elif ec2_state == "pending" or (ec2_state == "running" and not health_data["reachable"]):
        overall = "Recovering"
        summary = (
            "EC2 instance is booting; waiting for HTTP /health endpoint to report 200 OK."
        )
    elif critical_active or crit_cpu:
        overall = "Recovering" if health_data["reachable"] else "Failed"
        summary = "Critical alarm active; self-healing workflow engaged."
    elif warning_active or high_cpu:
        overall = "Warning"
        summary = "Predictive CPU warning active; monitoring closely for threshold breach."
    else:
        overall = "Healthy"
        summary = "All infrastructure telemetry and health probes operating nominally."

    # Build Failure Dependency Map
    if ec2_state in ("stopped", "stopping", "terminated", "shutting-down"):
        root_status = "Impacted"
        http_status = "Impacted"
        api_status = "Impacted"
        storage_status = "Impacted"
    elif ec2_state == "pending":
        root_status = "Recovering"
        http_status = "Recovering"
        api_status = "Recovering"
        storage_status = "Recovering"
    elif ec2_state == "running" and not health_data["reachable"]:
        root_status = "Recovering"
        http_status = "Recovering"
        api_status = "Degraded"
        storage_status = "Healthy"
    elif warning_active or critical_active or high_cpu:
        root_status = "Degraded"
        http_status = "Healthy" if health_data["reachable"] else "Degraded"
        api_status = "Degraded"
        storage_status = "Healthy"
    else:
        root_status = "Healthy"
        http_status = "Healthy"
        api_status = "Healthy"
        storage_status = "Healthy"

    dependency_map = {
        "root": {
            "id": "ec2",
            "label": "EC2 Compute Node",
            "detail": f"{ec2_data['instance_id']} ({ec2_data['instance_type']})",
            "status": root_status,
        },
        "children": [
            {
                "id": "http_health",
                "label": "HTTP Health Service",
                "detail": f"Port 80 · {health_data['latency_ms']} ms"
                if health_data["reachable"]
                else (health_data["error"] or "Unreachable"),
                "status": http_status,
            },
            {
                "id": "app_api",
                "label": "Application API",
                "detail": "Nominal throughput"
                if api_status == "Healthy"
                else f"State: {api_status}",
                "status": api_status,
            },
            {
                "id": "local_storage",
                "label": "Local Storage / Logs",
                "detail": "EBS gp3 8 GB · systemd",
                "status": storage_status,
            },
        ],
    }

    return overall, summary, dependency_map


# ---------------------------------------------------------------------------
# Failure Simulation Background Runner
# ---------------------------------------------------------------------------
def _trigger_alarm_transition(cw_client, alarm_name: str, reason: str) -> None:
    """Force a clean OK -> ALARM state transition so CloudWatch fires AlarmActions."""
    current = cw_client.describe_alarms(AlarmNames=[alarm_name]).get("MetricAlarms", [])
    if current and current[0].get("StateValue") == "ALARM":
        cw_client.set_alarm_state(
            AlarmName=alarm_name,
            StateValue="OK",
            StateReason="Reset prior to live dashboard simulation.",
        )
        time.sleep(1.5)

    cw_client.set_alarm_state(
        AlarmName=alarm_name,
        StateValue="ALARM",
        StateReason=reason,
    )


def _run_critical_failure_demo(region: str, instance_id: str, critical_alarm: str) -> None:
    """Stop EC2, wait until fully stopped, then trigger Critical Alarm -> Lambda auto-start."""
    t0 = time.perf_counter()
    try:
        clients = get_aws_clients(region)
        ec2 = clients["ec2"]
        cw = clients["cw"]

        desc = ec2.describe_instances(InstanceIds=[instance_id])
        state = desc["Reservations"][0]["Instances"][0]["State"]["Name"]

        if state == "running":
            with SIMULATION_LOCK:
                ACTIVE_SIMULATION["stage"] = "Stopping EC2 instance to simulate outage..."
            ec2.stop_instances(InstanceIds=[instance_id])
            record_local_event(
                "SIMULATION",
                "Dashboard",
                f"Issued ec2:StopInstances on {instance_id} (waiting for stopped state)",
            )
            waiter = ec2.get_waiter("instance_stopped")
            waiter.wait(InstanceIds=[instance_id])
        elif state == "stopping":
            with SIMULATION_LOCK:
                ACTIVE_SIMULATION["stage"] = "Waiting for EC2 instance to reach stopped state..."
            waiter = ec2.get_waiter("instance_stopped")
            waiter.wait(InstanceIds=[instance_id])

        with SIMULATION_LOCK:
            ACTIVE_SIMULATION["stage"] = (
                "EC2 stopped. Firing Critical CloudWatch Alarm -> SNS + Lambda..."
            )
        _trigger_alarm_transition(
            cw,
            critical_alarm,
            "Live Dashboard Demo: Simulated Critical Failure (EC2 stopped).",
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        record_local_event(
            "CRITICAL",
            "CloudWatch",
            f"Set {critical_alarm} to ALARM -> SNS alert & ec2-self-healer Lambda invoked",
            duration_ms=elapsed_ms,
        )
    except Exception as exc:
        record_local_event(
            "ERROR",
            "Dashboard",
            f"Critical simulation error: {exc}",
        )
    finally:
        with SIMULATION_LOCK:
            ACTIVE_SIMULATION["in_progress"] = False
            ACTIVE_SIMULATION["mode"] = None
            ACTIVE_SIMULATION["stage"] = None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    """Render the observability dashboard."""
    return render_template("index.html")


@app.route("/api/status", methods=["GET"])
def api_status():
    """Return full real-time telemetry payload from AWS."""
    try:
        res = load_resources()
        region = res.get("region", "us-east-1")
        instance_id = res["ec2"]["instance_id"]
        warning_alarm = res["cloudwatch_alarms"]["warning_alarm_name"]
        critical_alarm = res["cloudwatch_alarms"]["critical_alarm_name"]
        log_group = res["lambda"]["log_group_name"]

        clients = get_aws_clients(region)
        ec2_data, health_data = fetch_ec2_and_health(clients["ec2"], instance_id)
        cpu_data = fetch_cpu_metrics(clients["cw"], instance_id, minutes=60)
        alarms = fetch_alarms(clients["cw"], warning_alarm, critical_alarm)
        lambda_logs = fetch_lambda_logs(clients["logs"], log_group)

        overall_status, status_summary, dependency_map = (
            derive_system_status_and_dependencies(ec2_data, health_data, cpu_data, alarms)
        )

        with SIMULATION_LOCK:
            sim_snapshot = dict(ACTIVE_SIMULATION)
            combined_logs = list(LOCAL_EVENTS) + lambda_logs

        combined_logs.sort(key=lambda item: item["timestamp"], reverse=True)

        active_alarm_count = sum(1 for a in alarms if a["state"] == "ALARM")

        return jsonify(
            {
                "ok": True,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "region": region,
                "project_tag": res.get("project_tag", "Project=SelfHealingCCP"),
                "overall_status": overall_status,
                "status_summary": status_summary,
                "active_alarms_count": active_alarm_count,
                "total_alarms_count": len(alarms),
                "ec2": ec2_data,
                "health_check": health_data,
                "cpu": cpu_data,
                "alarms": alarms,
                "dependency_map": dependency_map,
                "incident_logs": combined_logs[:30],
                "simulation": sim_snapshot,
                "resources": {
                    "sns_topic": res["sns"]["topic_name"],
                    "sns_email": res["sns"]["email"],
                    "lambda_name": res["lambda"]["function_name"],
                    "iam_role": res["iam"]["role_name"],
                },
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/simulate-failure", methods=["POST"])
def api_simulate_failure():
    """Trigger a controlled, confirmation-gated failure simulation."""
    payload = request.get_json(silent=True) or {}
    if payload.get("confirm") is not True:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Confirmation flag (confirm: true) is required to run a simulation.",
                }
            ),
            400,
        )

    mode = payload.get("mode", "")
    if mode not in ("critical", "warning"):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "Invalid mode. Expected 'critical' or 'warning'.",
                }
            ),
            400,
        )

    try:
        res = load_resources()
        region = res.get("region", "us-east-1")
        instance_id = res["ec2"]["instance_id"]
        warning_alarm = res["cloudwatch_alarms"]["warning_alarm_name"]
        critical_alarm = res["cloudwatch_alarms"]["critical_alarm_name"]

        if mode == "warning":
            t0 = time.perf_counter()
            clients = get_aws_clients(region)
            _trigger_alarm_transition(
                clients["cw"],
                warning_alarm,
                "Live Dashboard Demo: Simulated Predictive Warning (CPU >= 75%).",
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            record_local_event(
                "WARNING",
                "Dashboard",
                f"Triggered {warning_alarm} -> Predictive Warning email dispatched via SNS",
                duration_ms=elapsed_ms,
            )
            return jsonify(
                {
                    "ok": True,
                    "mode": "warning",
                    "message": (
                        f"Predictive Warning Alarm ({warning_alarm}) set to ALARM. "
                        "SNS warning email dispatched without rebooting EC2."
                    ),
                }
            )

        # mode == "critical"
        with SIMULATION_LOCK:
            if ACTIVE_SIMULATION["in_progress"]:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": "A critical failure simulation is already in progress.",
                        }
                    ),
                    409,
                )
            ACTIVE_SIMULATION["in_progress"] = True
            ACTIVE_SIMULATION["mode"] = "critical"
            ACTIVE_SIMULATION["stage"] = "Initiating EC2 stop for critical outage demo..."
            ACTIVE_SIMULATION["started_at"] = datetime.now(timezone.utc).isoformat()

        worker = threading.Thread(
            target=_run_critical_failure_demo,
            args=(region, instance_id, critical_alarm),
            daemon=True,
        )
        worker.start()

        return jsonify(
            {
                "ok": True,
                "mode": "critical",
                "message": (
                    f"Stopping EC2 ({instance_id}). Once stopped (~20s), "
                    f"{critical_alarm} will fire CloudWatch -> SNS -> Lambda auto-start."
                ),
            }
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
