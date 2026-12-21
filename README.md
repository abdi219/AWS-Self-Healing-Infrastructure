# Autonomous Infrastructure Health & Self-Healing System (AWS Free Tier)

A cloud-native, closed-loop observability and self-healing system built on **AWS Free Tier (\$0)** using **Python (`boto3`)**, **Amazon EC2**, **Amazon CloudWatch**, **AWS Lambda**, **Amazon SNS**, **AWS IAM**, and a real-time **Flask** Health Analytics Dashboard.

When the monitored EC2 server experiences high CPU saturation or a critical health failure, AWS automatically detects the anomaly, notifies the administrator, executes autonomous remediation via Lambda, and confirms recovery — with zero manual intervention.

---

## Architecture & Closed-Loop Workflow

```text
+-------------------------------------------------------------------------+
|                    CLOSED-LOOP SELF-HEALING PIPELINE                    |
+-------------------------------------------------------------------------+

  [1] Amazon EC2 (t3.micro, Amazon Linux 2023)
      └─ Runs systemd HTTP /health endpoint on port 80
            │
            ▼  (5-min Basic Monitoring: CPUUtilization & StatusCheckFailed)
  [2] Amazon CloudWatch Alarms
      ├─ Predictive Warning Alarm (CPU >= 75%) ──────────────────────┐
      └─ Critical Failure Alarm (CPU >= 90% OR StatusCheckFailed >=1)│
            │                                                        │
            ├──────────────────────────────┐                         │
            ▼                              ▼                         ▼
  [3] AWS Lambda (ec2-self-healer)   [4] Amazon SNS (SelfHealingAlerts)
      └─ Python + boto3                  └─ Instant email notifications
         • Inspects EC2 state               (Warning / Failure / Recovery)
         • Starts (if stopped) or
           Reboots (if unhealthy)
         • Publishes recovery email ──────► Amazon SNS
            │
            ▼
      EC2 recovers & systemd restores /health ──► CloudWatch returns to OK

  [5] Local Health Analytics Dashboard (app.py — Flask + boto3)
      └─ Polls live EC2 state, /health latency, CloudWatch metrics & alarms,
         dependency map, Lambda logs, and confirmation-gated failure demos
```

---

## Key Features

- **Autonomous Self-Healing (`ec2-self-healer`):** Python `boto3` Lambda function invoked directly by CloudWatch Critical Alarms to inspect EC2 state and automatically start stopped instances or reboot unhealthy ones.
- **Predictive Monitoring (75% CPU):** Dedicated warning alarm notifies the administrator before CPU saturation causes a complete outage.
- **Failure Dependency Analysis:** Live visual topology mapping the root EC2 compute node to its hosted components (`HTTP Health Service`, `Application API`, and `Local Storage / Logs`) with real-time Healthy / Degraded / Recovering / Impacted states.
- **Automated SNS Email Alerts:** Structured email notifications for predictive warnings, critical failures, and post-remediation recovery confirmations.
- **Real-Time Health Analytics Dashboard (`app.py`):** Production-style observability console featuring 5-second live polling, CPU utilization telemetry with 75%/90% threshold lines, animated SVG dependency map, and chronological CloudWatch Lambda recovery history.
- **Confirmation-Gated Live Failure Simulation:** Built-in demo controls to trigger either a **Predictive Warning Test** (SNS-only) or a **Fast Live Critical Outage Demo** (stops EC2 and fires the real CloudWatch → SNS → Lambda → EC2 auto-start recovery loop).

---

## AWS Free Tier (\$0) Design Highlights

Every resource in `deploy.py` is engineered to stay strictly within AWS Free Tier allowances:

| Resource | Free Tier Design Choice |
|---|---|
| **Amazon EC2** | Single `t3.micro` (Amazon Linux 2023) + default 8 GB `gp3` EBS volume (within 750 hrs/month & 30 GB Free Tier). |
| **Amazon CloudWatch** | 2 standard alarms using **5-minute Basic Monitoring** and **Metric Math** (`IF(m1 >= 90, 1, 0) + IF(m2 >= 1, 1, 0) >= 1`) to avoid paid Composite Alarms (\$0.50/month). |
| **AWS Lambda & Logs** | 128 MB Python 3.12 function with **7-day log retention** (well within 1M free requests & 5 GB free log storage). |
| **AWS IAM** | Least-privilege IAM role scoped strictly to the created EC2 instance ARN, SNS topic ARN, and Lambda log group. |
| **Clean Teardown** | One-command `teardown.py` reads `aws_resources.json` and deletes all resources in reverse dependency order so zero resources linger after demos. |

---

## Quick Start

### Prerequisites
- Python 3.10+
- An AWS account with AWS CLI configured (`us-east-1` recommended):
  ```bash
  aws configure
  ```

### 1. Install Dependencies
```bash
pip install -r requirements.txt
```

### 2. Configure Environment Variables
Copy `.env.example` to `.env` and set your alert email address:
```bash
cp .env.example .env
```
Edit `.env`:
```env
AWS_REGION=us-east-1
ALERT_EMAIL=your-email@example.com
```

### 3. Deploy AWS Infrastructure
```bash
python deploy.py
```
- Provisions the Security Group, EC2 `t3.micro` instance with systemd `/health` endpoint, SNS topic & email subscription, least-privilege IAM role, `ec2-self-healer` Lambda function, and both CloudWatch alarms.
- Saves generated resource IDs/ARNs locally to `aws_resources.json` (git-ignored).
- **Important:** Open your email inbox and click **Confirm subscription** on the AWS SNS confirmation email.

### 4. Launch the Health Analytics Dashboard
```bash
python app.py
```
Open **http://127.0.0.1:5000** in your browser to monitor live telemetry and run confirmation-gated failure simulations.

### 5. Clean Up All AWS Resources
When finished presenting or testing, wipe every deployed AWS resource cleanly:
```bash
python teardown.py
```

---

## Project Structure

```text
self-healing-aws/
├── app.py                  # Flask + boto3 dashboard API & failure simulation backend
├── deploy.py               # Modular boto3 AWS Free Tier infrastructure provisioner
├── teardown.py             # Reverse-dependency AWS cleanup script
├── lambda_function.py      # AWS Lambda self-healer (EC2 inspect, start/reboot, SNS report)
├── requirements.txt        # Python dependencies (boto3, python-dotenv, flask, requests)
├── .env.example            # Template for AWS_REGION and ALERT_EMAIL
├── .gitignore              # Excludes secrets, .env, aws_resources.json, and local artifacts
├── templates/
│   └── index.html          # Observability dashboard UI
└── static/
    ├── style.css           # Dashboard styling
    └── app.js              # Live 5s polling, ECharts telemetry, SVG dependency map & modals
```

---

## Author

- **Name:** Abdullah Faisal
- **Roll Number:** `Fa-2024/BSCS/062`
- **Program:** BSCS, Lahore Garrison University
