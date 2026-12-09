# Aurora PostgreSQL chaos suite (AUR01–AUR12)

Non-prod, `aws-us-gov`, run by the existing pipeline (`chaos_testing.common.cli`) with its existing FIS and SSM roles. No IAM is defined here.

```
chaos_testing/aurora/<experiment>/manifest.yml              13 experiments (copy into your repo)
templates/fis/NAVEEN-fis-aurora-<scenario>.json             9 FIS templates (copy into your repo)
templates/ssm/NAVEEN-ssm-automation-aurora-<scenario>.yml   8 SSM Automation documents (copy into your repo)
scripts/validate.py                                         offline check that mirrors chaos_test.py render (don't copy)
```

```bash
poetry run python -m chaos_testing.common.cli aurora/aur01-writer-failover execute
```

## Experiments

| Test | Experiment (`Choas_test`) | FIS template | SSM document | Manifest values beyond the common 7 |
|---|---|---|---|---|
| AUR01 | `aurora/aur01-writer-failover` | `writer-failover` | `writer-failover` | `preferred_writer_id`, `app_host_tag_key/value`, `rds_proxy_name: "none"` |
| AUR06 | `aurora/aur06-failover-dns-reconnect` | `writer-failover` | `writer-failover` | same as AUR01 |
| AUR09 | `aurora/aur09-rds-proxy-failover` | `writer-failover` | `writer-failover` | same, with `rds_proxy_name` set |
| AUR12 | `aurora/aur12-long-dns-ttl-failover` | `writer-failover` | `writer-failover` | same as AUR01 (app must have the long DNS TTL) |
| AUR02 | `aurora/aur02-reader-reboot` | `instance-reboot` | `instance-reboot` | `preferred_writer_id`, `target_instance_id` (a reader) |
| AUR03 | `aurora/aur03-writer-reboot` | `instance-reboot` | `instance-reboot` | `preferred_writer_id`, `target_instance_id` (the writer) |
| AUR04a | `aurora/aur04a-az-isolation-observe` | `az-isolation` | `az-isolation` | `preferred_writer_id`, `target_az`, `db_subnet_tag_key/value` |
| AUR04 | `aurora/aur04-az-isolation-failover` | `az-isolation-failover` | `az-isolation` | same as AUR04a |
| AUR05 | `aurora/aur05-app-db-blackhole` | `app-db-blackhole` | `app-db-blackhole` | `app_host_tag_key/value` |
| AUR07 | `aurora/aur07-replica-lag-load` | `replica-lag-load` | `replica-lag-load` | `loadgen_tag_key/value`, `load_secret_id` |
| AUR08 | `aurora/aur08-secret-rotation` | `secret-rotation` | `secret-rotation` | `app_secret_id` |
| AUR10 | `aurora/aur10-global-switchover` | `global-switchover` | `global-switchover` | `global_cluster_id`, `global_secondary_cluster_arn` |
| AUR11 | `aurora/aur11-connection-exhaustion` | `connection-exhaustion` | `connection-exhaustion` | `loadgen_tag_key/value`, `load_secret_id` |

The common 7 in every manifest are `environment`, `Region`, `AccountNumber`, `FISRole`, `automation_role_arn`, `test_id` and `cluster_identifier`.

Shared: AUR01/06/09/12 use one template and one SSM doc. AUR02/03 share one of each. AUR04a and AUR04 share the SSM doc but have separate templates, because only AUR04 adds the native failover action. AUR10 runs only if a Global Database exists.

## What the manifest values are

| Value | What to pass |
|---|---|
| `cluster_identifier` | Aurora cluster identifier, e.g. `my-app-aurora` (not the ARN) |
| `preferred_writer_id` | Instance that is the writer today. PreCheck requires it, and Failback puts it back |
| `app_host_tag_key` / `app_host_tag_value` | An EC2 tag on the **application servers**, e.g. `Role` / `app`. SSM Run Command targets them (they need the SSM agent) to watch DNS (AUR01/06/09/12) or add the iptables blackhole (AUR05) |
| `rds_proxy_name` | Name of the RDS Proxy the app uses (AUR09). `"none"` for the other failover tests |
| `target_instance_id` | Instance to reboot: a reader for AUR02, the writer for AUR03 |
| `target_az` | AZ the writer is currently in, e.g. `us-gov-east-1a` |
| `db_subnet_tag_key` / `db_subnet_tag_value` | A tag that marks the DB subnets, so FIS isolates only those in `target_az` |
| `loadgen_tag_key` / `loadgen_tag_value` | EC2 tag on the load-generator host (SSM agent, `psql` and `pgbench` installed) |
| `load_secret_id` | Secrets Manager secret with the password (`password` key) of a **non-superuser** load user |
| `app_secret_id` | The app's DB secret. Rotation must already be configured on it |
| `global_cluster_id` / `global_secondary_cluster_arn` | Global Database identifier and the ARN of the secondary cluster |

Each value is `${env.CHAOS_…:-default}`, so CI can set the env var or you can edit the default.

**Not in the manifest, because SSM looks them up from the cluster:** writer and reader endpoints, the proxy endpoint, the port, and the DB subnet CIDRs.

## Fixed in the templates / SSM docs (edit there if needed)

- **Stop conditions:** the CloudWatch alarms `aur-abort-error-rate`, `aur-abort-p99-latency`, `aur-abort-replica-lag` and `aur-abort-verifier-mismatch`. Give them an evaluation window longer than 60 s.
- **Steady-state gate:**
  - alarms `aur-steady-error-rate`, `aur-steady-p99-latency` and `aur-steady-replica-lag` must have been OK for 10 min
  - the verifier metric `AuroraChaos/Verifier` / `VerifierMismatches` must show 0 mismatches
  - then a cluster snapshot
- **Pass limits:**
  - failover outage 60 s
  - reboot 120 s
  - replica lag 1000 ms
- **Durations**, sized so `execute`'s 900 s wait covers each experiment:
  - DNS watch 360 s
  - AZ isolation 3 min
  - blackhole 3 min
  - pgbench 7 min at scale 50
  - exhaustion 6 min, filling `max_connections - active - 5`
  - observe windows: 5 min for AUR08, 2 min for AUR10
  - **AUR10 may still exceed 900 s.**

## Flow of every template

**PreCheck → fault → PostCheck → Failback** (Failback only for tests that can move the writer). Each SSM document has one `Mode` per step.

- **PreCheck:**
  - cluster available, one writer = `preferred_writer_id`, all members available
  - scenario checks: reader in another AZ, writer in `target_az`, proxy healthy, rotation configured, global cluster
  - steady-state gate, then snapshot
- **Fault:**
  - FIS native: `aws:rds:failover-db-cluster`, `aws:rds:reboot-db-instances` (forceFailover false), `aws:network:disrupt-connectivity`
  - SSM: DNS watch, blackhole, pgbench, connection exhaustion, secret rotation, global switchover
- **PostCheck:**
  - recovery
  - RDS failover/reboot events and outage
  - writer outcome
  - replica lag (AUR07) or global writer (AUR10)
  - verifier 0 mismatches
- **Failback:** goes back to `preferred_writer_id`. It does nothing if the writer didn't move.

## Before the first run

1. Create the gate and stop alarms above, and publish the verifier metric.
2. Tag the app servers, the load-generator host and the DB subnets, and create the load user and its secret.
3. Make sure the existing roles allow:
   - **FIS role:** `rds:FailoverDBCluster`, `rds:RebootDBInstance`, `rds:Describe*`, the NACL actions for disrupt-connectivity plus `ec2:DescribeSubnets`, `ssm:StartAutomationExecution`, `ssm:GetAutomationExecution`, `ssm:StopAutomationExecution`, `iam:PassRole` on the automation role, `cloudwatch:DescribeAlarms`, `tag:GetResources`.
   - **Automation role:** `rds:Describe*`, `rds:FailoverDBCluster`, `rds:CreateDBClusterSnapshot`, `rds:AddTagsToResource`, `rds:SwitchoverGlobalCluster`, `ec2:DescribeSubnets`, `ec2:DescribeInstances`, `cloudwatch:DescribeAlarms`, `cloudwatch:GetMetricStatistics`, `secretsmanager:DescribeSecret`, `secretsmanager:RotateSecret`, `ssm:SendCommand`, `ssm:ListCommands`, `ssm:ListCommandInvocations`.

Check locally (needs PyYAML): `python3 scripts/validate.py`
