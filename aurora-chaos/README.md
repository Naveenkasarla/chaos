# Aurora PostgreSQL chaos suite (AUR01–AUR12), pipeline layout

Non-prod, `aws-us-gov`. No IAM here: the manifests point at your pipeline's existing FIS role and SSM Automation role through `${config.fis_iam_role_arn}` and `${config.ssm_automation_role_arn}`.

Copy `chaos_testing/aurora/` and `templates/` into the root of your repo. `chaos_test.py` reads templates from `<repo>/templates` (`TEMPLATES_DIR = parents[2] / "templates"`), not from inside `chaos_testing/`.

```
chaos_testing/aurora/aurNN-<scenario>/manifest.yml                   one manifest per test (13)
templates/fis/NAVEEN-fis-aurora-<scenario>.json             FIS experiment templates (9)
templates/ssm/NAVEEN-ssm-automation-aurora-<scenario>.yml   SSM Automation documents (8)
scripts/validate.py          offline check only (mirrors chaos_test.py render), don't copy
```

How this fits `chaos_test.py`:
- `provision` registers `templates/ssm/<ssm_document>.yml` as an Automation doc (it sees `schemaVersion: '0.3'`). It creates the FIS template with the manifest values substituted, and replaces any existing template with the same `tags.Name`.
- `tags.Name` is `"<test_id> …"`, so AUR01, AUR06, AUR09 and AUR12 share one template file without replacing each other's FIS template.
- Templates use `${ssm_document_name}` for the SSM document ARN. `load_manifest` injects it from `experiment.ssm_document`, so don't put it under `parameters:`.
- The rendered template contains no `$` (the render step rejects it).
- **`execute` waits at most 900 s.** Default durations are sized so each experiment finishes inside that:
  - DNS observer 360 s
  - AZ isolation PT3M
  - pgbench 420 s at scale 50
  - connection exhaustion 360 s
  - observe windows PT5M (AUR08) and PT2M (AUR10)
  - PreCheck capped at PT8M including the snapshot
  - The 10-minute steady-state gate costs no time, because it reads alarm history instead of waiting.
  - **AUR10** (two global switchovers) can still exceed 900 s. If it does, raise the timeout in `src/fis.py` for that run.

## Running through the pipeline CLI

The experiment name is the folder under `chaos_testing/`, so `Choas_test` is one of the `aurora/aurNN-<scenario>` folders in the table below, e.g. `aurora/aur01-writer-failover`:

```bash
poetry run python -m chaos_testing.common.cli aurora/aur01-writer-failover render
```

```bash
poetry run python -m chaos_testing.common.cli aurora/aur01-writer-failover provision
```

```bash
poetry run python -m chaos_testing.common.cli aurora/aur01-writer-failover execute
```

```bash
poetry run python -m chaos_testing.common.cli aurora/aur01-writer-failover validate
```

In the stage, `Choas_test: aurora/aur01-writer-failover` (and so on) with `poetry run python -m chaos_testing.common.cli "${Choas_test}" execute`.

Locally (no `CI` env var), the CLI fills in `ENVIRONMENT_NAME`, `REGION` and so on. Every `CHAOS_*` value used here also has its default inline in the manifest (`${env.CHAOS_X:-default}`). In CI, set the `CHAOS_*` variables listed in each manifest, or change the defaults.

## Which tests share a template / SSM document

| Test | Manifest | FIS template | SSM document | Shared? |
|---|---|---|---|---|
| AUR01 writer failover | `aurora/aur01-writer-failover` | `NAVEEN-fis-aurora-writer-failover` | `NAVEEN-ssm-automation-aurora-writer-failover` | **Combined**: same template + SSM as AUR06, AUR09, AUR12 |
| AUR06 DNS / reconnect during failover | `aurora/aur06-failover-dns-reconnect` | `NAVEEN-fis-aurora-writer-failover` | `…-writer-failover` | **Combined** (one AUR01 run also gives AUR06 evidence) |
| AUR09 failover through RDS Proxy | `aurora/aur09-rds-proxy-failover` | `NAVEEN-fis-aurora-writer-failover` | `…-writer-failover` | **Combined**: manifest sets `rds_proxy_name` and observes the proxy endpoint |
| AUR12 failover with long DNS TTL | `aurora/aur12-long-dns-ttl-failover` | `NAVEEN-fis-aurora-writer-failover` | `…-writer-failover` | **Combined**: precondition is the app's long TTL |
| AUR02 reader reboot | `aurora/aur02-reader-reboot` | `NAVEEN-fis-aurora-instance-reboot` | `…-instance-reboot` | **Combined** with AUR03 |
| AUR03 writer reboot | `aurora/aur03-writer-reboot` | `NAVEEN-fis-aurora-instance-reboot` | `…-instance-reboot` | **Combined** with AUR02 |
| AUR04a AZ isolation, observe only | `aurora/aur04a-az-isolation-observe` | `NAVEEN-fis-aurora-az-isolation` | `…-az-isolation` | **SSM shared** with AUR04, own template |
| AUR04 AZ isolation + failover | `aurora/aur04-az-isolation-failover` | `NAVEEN-fis-aurora-az-isolation-failover` | `…-az-isolation` | **SSM shared** with AUR04a, own template (adds the native failover action) |
| AUR05 app→DB blackhole | `aurora/aur05-app-db-blackhole` | `NAVEEN-fis-aurora-app-db-blackhole` | `…-app-db-blackhole` | Own |
| AUR07 replica lag under load | `aurora/aur07-replica-lag-load` | `NAVEEN-fis-aurora-replica-lag-load` | `…-replica-lag-load` | Own |
| AUR08 secret rotation | `aurora/aur08-secret-rotation` | `NAVEEN-fis-aurora-secret-rotation` | `…-secret-rotation` | Own |
| AUR10 global switchover (only with Global Database) | `aurora/aur10-global-switchover` | `NAVEEN-fis-aurora-global-switchover` | `…-global-switchover` | Own |
| AUR11 connection exhaustion | `aurora/aur11-connection-exhaustion` | `NAVEEN-fis-aurora-connection-exhaustion` | `…-connection-exhaustion` | Own |

AUR04a and AUR04 can't share a template: FIS can't skip a native action, and only AUR04 runs `aws:rds:failover-db-cluster`.

## How every template runs

Same pattern as the existing writer-failover experiment: **PreCheck → fault → PostCheck (→ Failback)**, with every SSM step in one document chosen by `Mode`.

- **PreCheck:**
  - cluster available, exactly one writer, and that writer is `preferred_writer_id`
  - all members available
  - scenario checks (promotion-tier reader in another AZ, target instance role, writer in `target_az`, proxy healthy, rotation configured, global cluster)
  - **gate alarms OK continuously for `steady_state_minutes`**
  - **verifier with datapoints and 0 mismatches**; a mismatch aborts
  - then a cluster snapshot (`create_snapshot`, always on for AUR10 and AUR11)
- **Fault:**
  - FIS native: `aws:rds:failover-db-cluster`, `aws:rds:reboot-db-instances`, `aws:network:disrupt-connectivity`
  - SSM: blackhole, pgbench load, connection exhaustion, secret rotation, global switchover
- **PostCheck:**
  - waits for recovery (≤ 540 s)
  - checks RDS failover/reboot events and the outage against `max_write_outage_seconds`
  - checks the writer change is as expected, plus replica lag (AUR07) or the global writer (AUR10)
  - **verifier 0 mismatches** over `lookback_minutes`
- **Failback:** goes back to `preferred_writer_id` so the next run starts from the same topology. It does nothing if the writer didn't move. If PostCheck fails, Failback doesn't run, and the next PreCheck refuses to start until the writer is fixed.
- **Stop conditions:** 4 CloudWatch alarms per template (error rate, p99 latency, replica lag, verifier mismatch), never `"source": "none"`. Give them an evaluation window longer than the 60 s failover outage. They are separate from the steady-state gate alarms.

## Placeholders

Templates use `${name}`, where `name` is a key under `parameters:` in the manifest, plus `${ssm_document_name}`, which chaos_test.py injects from `experiment.ssm_document`. Manifest values use `${config.*}` and `${env.NAME:-default}`, so CI can override them. Replace the defaults (cluster/instance IDs, endpoints, tags, alarm names, secrets, CIDR, global cluster ARN) for your account.

Check locally (needs PyYAML):

```bash
python3 scripts/validate.py
```

## Before the first run

1. Register the 8 SSM documents under their file names (Automation, YAML).
2. Create the gate alarms (`aur-steady-*`) and stop alarms (`aur-abort-*`), and publish the verifier mismatch metric.
3. Permissions the **existing** roles need:
   - **FIS role:** `rds:FailoverDBCluster`, `rds:RebootDBInstance`, `rds:DescribeDBClusters`, `rds:DescribeDBInstances`, `ec2:*NetworkAcl*` + `ec2:DescribeSubnets` (disrupt-connectivity), `ssm:StartAutomationExecution`, `ssm:GetAutomationExecution`, `ssm:StopAutomationExecution`, `iam:PassRole` on the automation role, `cloudwatch:DescribeAlarms`, `tag:GetResources`.
   - **Automation role:** `rds:Describe*`, `rds:FailoverDBCluster`, `rds:CreateDBClusterSnapshot`, `rds:AddTagsToResource`, `rds:SwitchoverGlobalCluster` (AUR10), `cloudwatch:DescribeAlarms`, `cloudwatch:GetMetricStatistics`, `secretsmanager:DescribeSecret` + `RotateSecret` (AUR08), `ssm:SendCommand`, `ssm:ListCommands`, `ssm:ListCommandInvocations`, `ec2:DescribeInstances`.
   - **App / load-generator hosts:** SSM agent; `secretsmanager:GetSecretValue` on the load-user secret; `pgbench`/`psql` on the load generator; `iptables` on app hosts (AUR05).

Suggested order: AUR02 → AUR03 → AUR05 → AUR07 → AUR08 → AUR01/06 → AUR12 → AUR09 → AUR04a → AUR04 → AUR11 → AUR10.

## Design-check decisions

| Check | Decision |
|---|---|
| AUR03 | In-place writer restart (`force_failover: "false"`); writer expected unchanged |
| AUR04 | Network isolation alone may not move the writer, so AUR04a records what happens and AUR04 pairs isolation with a native failover |
| AUR05 | Drops only tcp to `db_port` on the DB subnets; 22/443 refused; trap plus a detached failsafe remove the rule |
| AUR06/AUR12 | Same template; AUR12 is a separate run with the app's long DNS TTL |
| AUR08 | PreCheck fails if rotation is not configured or an `AWSPENDING` version exists |
| AUR11 | Refuses if the load user is `rds_superuser` or no reserved connection slots exist |
| Partition | ARNs are `arn:aws-us-gov`; confirm FIS action availability in your GovCloud region |
