#!/usr/bin/env bash
# Deploys the emma agent for Anthropic Console as a scheduled ECS Fargate task in your AWS account, with AWS CLI v2
# (AWS CloudShell or any bash). No VM: EventBridge Scheduler starts one task a day, the task runs `run` once and stops.
# Steps: signature check, S3 bucket, agent and emma access keys, secrets, log group, IAM roles, ECS cluster and task
# definition, daily schedule, first run, connect-form values.
# Set SKIP_BUCKET_SETUP=true to use an existing bucket (any S3-compatible storage) with keys you created by hand.
# deploy/aws-fargate/uninstall.sh removes what this script creates.
set -euo pipefail

AGENT_VERSION="1.1.0"
IMAGE_REPOSITORY="ghcr.io/emma-community/emma-anthropic-import-agent"
SIGNER_IDENTITY="https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v${AGENT_VERSION}"
SIGNER_ISSUER="https://token.actions.githubusercontent.com"
COSIGN_VERSION="v2.5.3"
COSIGN_SHA256_AMD64="783b5d6c74105401c63946c68d9b2a4e1aab3c8abce043e06b8510b02b623ec9"
COSIGN_SHA256_ARM64="bffabe4cf183122b7de3111257a863c99e7dc6cf1093bfd7bf961de1795589b8"

: "${AWS_REGION:?set AWS_REGION, the region of the task, the secrets and the schedule}"
: "${AGENT_IMAGE_DIGEST:?set AGENT_IMAGE_DIGEST to the digest of the release, sha256:<64 hex>}"
: "${BUCKET_NAME:?set BUCKET_NAME}"
: "${AGENT_BACKFILL_START_DATE:?set AGENT_BACKFILL_START_DATE, YYYY-MM-DD}"
NAME_PREFIX="${NAME_PREFIX:-emma-anthropic-agent}"
BUCKET_ENDPOINT_URL="${BUCKET_ENDPOINT_URL:-https://s3.${AWS_REGION}.amazonaws.com}"
SKIP_BUCKET_SETUP="${SKIP_BUCKET_SETUP:-false}"
SUBNET_ID="${SUBNET_ID:-}"
VPC_ID="${VPC_ID:-}"
ASSIGN_PUBLIC_IP="${ASSIGN_PUBLIC_IP:-true}"
TASK_ARCHITECTURE="${TASK_ARCHITECTURE:-ARM64}"
TASK_CPU="${TASK_CPU:-1024}"
TASK_MEMORY="${TASK_MEMORY:-2048}"
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-30}"
SKIP_FIRST_RUN="${SKIP_FIRST_RUN:-false}"

check() {
  local name="$1" value="$2" pattern="$3" description="$4"
  if [[ ! $value =~ $pattern ]]; then
    echo "${name} must be ${description}, not '${value}'" >&2
    exit 1
  fi
}
check AGENT_IMAGE_DIGEST "$AGENT_IMAGE_DIGEST" '^sha256:[0-9a-f]{64}$' "sha256:<64 hex characters>"
check AWS_REGION "$AWS_REGION" '^[a-z]{2}(-[a-z]+)+-[0-9]+$' "an AWS region such as eu-central-1"
check AGENT_BACKFILL_START_DATE "$AGENT_BACKFILL_START_DATE" '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$' "a date YYYY-MM-DD"
check SKIP_BUCKET_SETUP "$SKIP_BUCKET_SETUP" '^(true|false)$' "true or false"
if [[ $SKIP_BUCKET_SETUP == "true" ]]; then
  check BUCKET_NAME "$BUCKET_NAME" '^[^[:space:]]+$' "a bucket name without spaces or line breaks"
else
  check BUCKET_NAME "$BUCKET_NAME" '^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$' "an S3 bucket name (3-63 characters: a-z, 0-9, '.', '-')"
  if [[ $BUCKET_NAME == *..* || $BUCKET_NAME =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "BUCKET_NAME must not contain '..' or look like an IP address, not '${BUCKET_NAME}'" >&2
    exit 1
  fi
  case "$BUCKET_NAME" in
  xn--* | sthree-* | amzn-s3-demo-* | *-s3alias | *--ol-s3 | *.mrap | *--x-s3)
    echo "BUCKET_NAME uses a prefix or suffix that S3 reserves, '${BUCKET_NAME}'" >&2
    exit 1
    ;;
  esac
fi
# ECS cluster, log group, schedule and IAM role names all accept this set.
check NAME_PREFIX "$NAME_PREFIX" '^[A-Za-z0-9_-]{1,40}$' "1-40 characters of A-Z, a-z, 0-9, _ and -"
check BUCKET_ENDPOINT_URL "$BUCKET_ENDPOINT_URL" '^https://[^[:space:]]+$' "an https:// URL without spaces or line breaks"
check ASSIGN_PUBLIC_IP "$ASSIGN_PUBLIC_IP" '^(true|false)$' "true or false"
check TASK_ARCHITECTURE "$TASK_ARCHITECTURE" '^(ARM64|X86_64)$' "ARM64 or X86_64"
check TASK_CPU "$TASK_CPU" '^(256|512|1024|2048|4096)$' "a Fargate CPU value: 256, 512, 1024, 2048 or 4096"
check TASK_MEMORY "$TASK_MEMORY" '^[0-9]{3,6}$' "a memory size in MiB that Fargate accepts for TASK_CPU"
check LOG_RETENTION_DAYS "$LOG_RETENTION_DAYS" '^(1|3|5|7|14|30|60|90|120|150|180|365|400|545|731|1096|1827|2192|2557|2922|3288|3653)$' "a CloudWatch Logs retention in days, such as 30"
check SKIP_FIRST_RUN "$SKIP_FIRST_RUN" '^(true|false)$' "true or false"
if [[ ${AGENT_BUCKET_PREFIX:-} == *$'\n'* || ${AGENT_BUCKET_PREFIX:-} == *$'\r'* ]]; then
  echo "AGENT_BUCKET_PREFIX must be one line" >&2
  exit 1
fi
if [[ -n $VPC_ID ]]; then
  check VPC_ID "$VPC_ID" '^vpc-[0-9a-f]+$' "a VPC id such as vpc-0123456789abcdef0"
  [[ -n $SUBNET_ID ]] || { echo "VPC_ID needs SUBNET_ID: set SUBNET_ID to a subnet of ${VPC_ID} for the task" >&2; exit 1; }
fi
[[ -z $SUBNET_ID ]] || check SUBNET_ID "$SUBNET_ID" '^subnet-[0-9a-f]+$' "a subnet id such as subnet-0123456789abcdef0"

prefix="${AGENT_BUCKET_PREFIX:-}"
while [[ $prefix == /* ]]; do prefix="${prefix#/}"; done
while [[ $prefix == */ ]]; do prefix="${prefix%/}"; done
object_prefix="${prefix:+${prefix}/}"

# The daily run time, HH:MM UTC: AGENT_RUN_TIME, or a minute between 00:00 and 05:59 derived from the bucket settings.
if [[ -n ${AGENT_RUN_TIME:-} ]]; then
  check AGENT_RUN_TIME "$AGENT_RUN_TIME" '^([01][0-9]|2[0-3]):[0-5][0-9]$' "a time HH:MM (UTC)"
else
  sum="$(printf '%s\n%s\n%s' "$BUCKET_ENDPOINT_URL" "$BUCKET_NAME" "$prefix" | cksum | cut -d' ' -f1)"
  printf -v AGENT_RUN_TIME '%02d:%02d' $(((sum % 360) / 60)) $((sum % 60))
fi
run_hour=$((10#${AGENT_RUN_TIME%%:*}))
run_minute=$((10#${AGENT_RUN_TIME##*:}))

export AWS_DEFAULT_REGION="$AWS_REGION"
export AWS_PAGER=""

json_string() {
  local value="$1" out="" char code i
  for ((i = 0; i < ${#value}; i++)); do
    char="${value:i:1}"
    case "$char" in
    '"') out+='\"' ;;
    \\) out+="\\\\" ;;
    *)
      printf -v code '%d' "'${char}"
      if ((code >= 0 && code < 32)); then
        printf -v char '\\u%04x' "$code"
      fi
      out+="$char"
      ;;
    esac
  done
  printf '"%s"' "$out"
}

iam_literal() {
  local value="$1" out="" char i
  for ((i = 0; i < ${#value}; i++)); do
    char="${value:i:1}"
    # shellcheck disable=SC2016 # the IAM escapes are literal text
    case "$char" in
    '*') out+='${*}' ;;
    '?') out+='${?}' ;;
    '$') out+='${$}' ;;
    *) out+="$char" ;;
    esac
  done
  printf '%s' "$out"
}

# Retries a command while its error output matches a pattern: new IAM roles take some seconds to become usable.
retry_while() {
  local pattern="$1" attempt=1
  shift
  until "$@" 2>"$work/retry.err"; do
    if ((attempt >= 12)) || ! grep -qiE "$pattern" "$work/retry.err"; then
      cat "$work/retry.err" >&2
      return 1
    fi
    echo "   IAM changes are not visible yet; retrying in 5 s" >&2
    attempt=$((attempt + 1))
    sleep 5
  done
}

umask 077
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

account_id="$(aws sts get-caller-identity --query Account --output text)"

# Subnets: SUBNET_ID, or the default subnets of the default VPC. Checked before anything is created.
if [[ -n $SUBNET_ID ]]; then
  subnet_vpc_id="$(aws ec2 describe-subnets --subnet-ids "$SUBNET_ID" --query 'Subnets[0].VpcId' --output text)"
  if [[ -n $VPC_ID && $VPC_ID != "$subnet_vpc_id" ]]; then
    echo "SUBNET_ID ${SUBNET_ID} is in ${subnet_vpc_id}, not in VPC_ID ${VPC_ID}" >&2
    exit 1
  fi
  VPC_ID="$subnet_vpc_id"
  subnets=("$SUBNET_ID")
else
  VPC_ID="$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)"
  if [[ ! $VPC_ID =~ ^vpc-[0-9a-f]+$ ]]; then
    echo "${AWS_REGION} has no default VPC: set SUBNET_ID to a subnet with outbound internet access, or create the default VPC with 'aws ec2 create-default-vpc --region ${AWS_REGION}'" >&2
    exit 1
  fi
  read -r -a subnets <<<"$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=${VPC_ID}" Name=default-for-az,Values=true \
    --query 'Subnets[].SubnetId' --output text)"
  ((${#subnets[@]} > 0)) || { echo "the default VPC ${VPC_ID} has no default subnets: set SUBNET_ID" >&2; exit 1; }
fi

# The signature of the pinned digest is checked here, once: a digest always pulls the same image, so the task
# does not check it again at every start.
echo "0. Signature of ${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST}" >&2
cosign_bin="$(command -v cosign || true)"
if [[ -z $cosign_bin ]]; then
  [[ $(uname -s) == "Linux" ]] || { echo "install cosign ${COSIGN_VERSION} first: https://docs.sigstore.dev/cosign/system_config/installation/" >&2; exit 1; }
  case "$(uname -m)" in
  aarch64 | arm64) cosign_arch=arm64 cosign_sha256="$COSIGN_SHA256_ARM64" ;;
  *) cosign_arch=amd64 cosign_sha256="$COSIGN_SHA256_AMD64" ;;
  esac
  cosign_bin="$work/cosign"
  curl -fsSL -o "$cosign_bin" "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-${cosign_arch}"
  echo "${cosign_sha256}  ${cosign_bin}" | sha256sum -c - >&2
  chmod 700 "$cosign_bin"
fi
if ! "$cosign_bin" verify --certificate-identity "$SIGNER_IDENTITY" --certificate-oidc-issuer "$SIGNER_ISSUER" \
  "${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST}" >/dev/null; then
  echo "signature check failed for ${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST}; nothing was created" >&2
  exit 1
fi

read -r -s -p "Anthropic Admin API key: " admin_key
echo >&2
printf '%s' "$admin_key" >"$work/admin-key"
unset admin_key

agent_key_id=""
agent_key_secret=""
emma_key_id=""
emma_key_secret=""

if [[ $SKIP_BUCKET_SETUP == "true" ]]; then
  read -r -p "Agent access key id (existing bucket): " agent_key_id
  read -r -s -p "Agent secret access key: " agent_key_secret
  echo >&2
else
  echo "1. Bucket ${BUCKET_NAME}" >&2
  if aws s3api head-bucket --bucket "$BUCKET_NAME" >/dev/null 2>&1; then
    echo "   already exists, reused" >&2
  elif [[ $AWS_REGION == "us-east-1" ]]; then
    aws s3api create-bucket --bucket "$BUCKET_NAME" >/dev/null
  else
    aws s3api create-bucket --bucket "$BUCKET_NAME" --create-bucket-configuration "LocationConstraint=${AWS_REGION}" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$BUCKET_NAME" \
    --public-access-block-configuration "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"

  echo "2. Agent access key and emma read-only access key" >&2
  agent_user="${NAME_PREFIX}-agent"
  emma_user="${NAME_PREFIX}-emma-read"
  bucket_arn="arn:aws:s3:::${BUCKET_NAME}"
  policy_prefix="$(iam_literal "$object_prefix")"
  bucket="$(json_string "$bucket_arn")"
  console_keys="$(json_string "${policy_prefix}console/*")"
  status_keys="$(json_string "${policy_prefix}status/*")"
  console_objects="$(json_string "${bucket_arn}/${policy_prefix}console/*")"
  raw_objects="$(json_string "${bucket_arn}/${policy_prefix}console/raw/*")"
  status_object="$(json_string "${bucket_arn}/${policy_prefix}status/agent.json")"

  agent_policy="{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Effect\":\"Allow\",\"Action\":\"s3:ListBucket\",\"Resource\":${bucket},\"Condition\":{\"StringLike\":{\"s3:prefix\":[${console_keys}]}}},
{\"Effect\":\"Allow\",\"Action\":[\"s3:GetObject\",\"s3:PutObject\"],\"Resource\":${console_objects}},
{\"Effect\":\"Allow\",\"Action\":\"s3:PutObject\",\"Resource\":${status_object}}]}"
  emma_policy="{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Effect\":\"Allow\",\"Action\":\"s3:ListBucket\",\"Resource\":${bucket},\"Condition\":{\"StringLike\":{\"s3:prefix\":[${console_keys},${status_keys}]}}},
{\"Effect\":\"Allow\",\"Action\":\"s3:GetObject\",\"Resource\":[${raw_objects},${status_object}]}]}"

  # On a re-run the users are reused and their access keys replaced: a secret key cannot be read back.
  ensure_user() {
    local user="$1" old
    if aws iam get-user --user-name "$user" >/dev/null 2>&1; then
      echo "   user ${user} already exists; replacing its access keys" >&2
      for old in $(aws iam list-access-keys --user-name "$user" --query 'AccessKeyMetadata[].AccessKeyId' --output text); do
        aws iam delete-access-key --user-name "$user" --access-key-id "$old"
      done
    else
      aws iam create-user --user-name "$user" >/dev/null
    fi
  }
  ensure_user "$agent_user"
  aws iam put-user-policy --user-name "$agent_user" --policy-name bucket-access --policy-document "$agent_policy"
  ensure_user "$emma_user"
  aws iam put-user-policy --user-name "$emma_user" --policy-name bucket-read --policy-document "$emma_policy"

  keys="$(aws iam create-access-key --user-name "$agent_user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
  IFS=$'\t ' read -r agent_key_id agent_key_secret <<<"$keys"
  keys="$(aws iam create-access-key --user-name "$emma_user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
  IFS=$'\t ' read -r emma_key_id emma_key_secret <<<"$keys"
  unset keys
fi

echo "3. Secrets in AWS Secrets Manager" >&2
# The bucket key is a JSON secret here (not the VM's env-file format), so ECS can inject each field as a variable.
printf '{"AGENT_BUCKET_ACCESS_KEY_ID":%s,"AGENT_BUCKET_SECRET_ACCESS_KEY":%s}' \
  "$(json_string "$agent_key_id")" "$(json_string "$agent_key_secret")" >"$work/bucket-key"
unset agent_key_secret

put_secret() {
  local name="$1" file="$2"
  if ! aws secretsmanager create-secret --name "$name" --secret-string "file://${file}" >/dev/null 2>&1; then
    aws secretsmanager put-secret-value --secret-id "$name" --secret-string "file://${file}" >/dev/null
  fi
  aws secretsmanager describe-secret --secret-id "$name" --query ARN --output text
}
admin_secret_name="${NAME_PREFIX}/admin-api-key"
bucket_secret_name="${NAME_PREFIX}/agent-bucket-key"
admin_secret_arn="$(put_secret "$admin_secret_name" "$work/admin-key")"
bucket_secret_arn="$(put_secret "$bucket_secret_name" "$work/bucket-key")"
rm -f "$work/admin-key" "$work/bucket-key"

echo "4. Log group" >&2
log_group="/ecs/${NAME_PREFIX}"
if [[ -z "$(aws logs describe-log-groups --log-group-name-prefix "$log_group" \
  --query "logGroups[?logGroupName=='${log_group}'].logGroupName" --output text)" ]]; then
  aws logs create-log-group --log-group-name "$log_group"
fi
aws logs put-retention-policy --log-group-name "$log_group" --retention-in-days "$LOG_RETENTION_DAYS"
log_group_arn="arn:aws:logs:${AWS_REGION}:${account_id}:log-group:${log_group}"

echo "5. IAM roles: task execution, task, schedule" >&2
exec_role="${NAME_PREFIX}-task-exec"
task_role="${NAME_PREFIX}-task"
scheduler_role="${NAME_PREFIX}-scheduler"
cluster_arn="arn:aws:ecs:${AWS_REGION}:${account_id}:cluster/${NAME_PREFIX}"
# Creates the role, or on a re-run resets the trust policy of the existing one.
ensure_role() {
  if aws iam get-role --role-name "$1" >/dev/null 2>&1; then
    aws iam update-assume-role-policy --role-name "$1" --policy-document "$2"
  else
    aws iam create-role --role-name "$1" --assume-role-policy-document "$2" >/dev/null
  fi
}
trust() { printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"%s"},"Action":"sts:AssumeRole","Condition":{"StringEquals":{"aws:SourceAccount":"%s"}}}]}' "$1" "$account_id"; }

# Execution role: ECS uses it to inject the bucket key and write logs. The image is public, so no registry rights.
ensure_role "$exec_role" "$(trust ecs-tasks.amazonaws.com)"
aws iam put-role-policy --role-name "$exec_role" --policy-name inject-bucket-key-and-log --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Effect\":\"Allow\",\"Action\":\"secretsmanager:GetSecretValue\",\"Resource\":\"${bucket_secret_arn}\"},
{\"Effect\":\"Allow\",\"Action\":[\"logs:CreateLogStream\",\"logs:PutLogEvents\"],\"Resource\":\"${log_group_arn}:*\"}]}"
# Task role: the agent itself reads the Admin API key at every run, and nothing else. No S3 rights.
ensure_role "$task_role" "$(trust ecs-tasks.amazonaws.com)"
aws iam put-role-policy --role-name "$task_role" --policy-name read-admin-key --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"secretsmanager:GetSecretValue\",\"Resource\":\"${admin_secret_arn}\"}]}"
exec_role_arn="arn:aws:iam::${account_id}:role/${exec_role}"
task_role_arn="arn:aws:iam::${account_id}:role/${task_role}"
# Schedule role: may start this task family in this cluster and pass its two roles, nothing else.
ensure_role "$scheduler_role" "$(trust scheduler.amazonaws.com)"
aws iam put-role-policy --role-name "$scheduler_role" --policy-name run-agent-task --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Effect\":\"Allow\",\"Action\":\"ecs:RunTask\",\"Resource\":\"arn:aws:ecs:${AWS_REGION}:${account_id}:task-definition/${NAME_PREFIX}:*\",\"Condition\":{\"ArnEquals\":{\"ecs:cluster\":\"${cluster_arn}\"}}},
{\"Effect\":\"Allow\",\"Action\":\"iam:PassRole\",\"Resource\":[\"${exec_role_arn}\",\"${task_role_arn}\"],\"Condition\":{\"StringEquals\":{\"iam:PassedToService\":\"ecs-tasks.amazonaws.com\"}}}]}"
scheduler_role_arn="arn:aws:iam::${account_id}:role/${scheduler_role}"

echo "6. ECS cluster, security group, task definition" >&2
aws ecs create-cluster --cluster-name "$NAME_PREFIX" >/dev/null
sg_id="$(aws ec2 describe-security-groups --filters "Name=vpc-id,Values=${VPC_ID}" "Name=group-name,Values=${NAME_PREFIX}-task" \
  --query 'SecurityGroups[0].GroupId' --output text)"
if [[ -z $sg_id || $sg_id == "None" ]]; then
  sg_id="$(aws ec2 create-security-group --group-name "${NAME_PREFIX}-task" --description "emma agent task, no inbound rule" \
    --vpc-id "$VPC_ID" --query GroupId --output text)"
fi

env_entry() { printf '{"name":"%s","value":%s}' "$1" "$(json_string "$2")"; }
cat >"$work/task-definition.json" <<EOF
{"family":"${NAME_PREFIX}","networkMode":"awsvpc","requiresCompatibilities":["FARGATE"],
"cpu":"${TASK_CPU}","memory":"${TASK_MEMORY}",
"runtimePlatform":{"cpuArchitecture":"${TASK_ARCHITECTURE}","operatingSystemFamily":"LINUX"},
"executionRoleArn":"${exec_role_arn}","taskRoleArn":"${task_role_arn}",
"volumes":[{"name":"tmp"}],
"containerDefinitions":[{"name":"agent","essential":true,
"image":"${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST}","command":["run"],
"readonlyRootFilesystem":true,"linuxParameters":{"capabilities":{"drop":["ALL"]}},
"mountPoints":[{"sourceVolume":"tmp","containerPath":"/tmp"}],
"environment":[
$(env_entry AGENT_KEY_SOURCE aws-secrets-manager),
$(env_entry AGENT_KEY_AWS_SECRET_ID "$admin_secret_arn"),
$(env_entry AGENT_KEY_AWS_REGION "$AWS_REGION"),
$(env_entry AGENT_BUCKET_ENDPOINT_URL "$BUCKET_ENDPOINT_URL"),
$(env_entry AGENT_BUCKET_REGION "$AWS_REGION"),
$(env_entry AGENT_BUCKET_NAME "$BUCKET_NAME"),
$(env_entry AGENT_BUCKET_PREFIX "$prefix"),
$(env_entry AGENT_BACKFILL_START_DATE "$AGENT_BACKFILL_START_DATE")],
"secrets":[
{"name":"AGENT_BUCKET_ACCESS_KEY_ID","valueFrom":"${bucket_secret_arn}:AGENT_BUCKET_ACCESS_KEY_ID::"},
{"name":"AGENT_BUCKET_SECRET_ACCESS_KEY","valueFrom":"${bucket_secret_arn}:AGENT_BUCKET_SECRET_ACCESS_KEY::"}],
"logConfiguration":{"logDriver":"awslogs","options":{"awslogs-group":$(json_string "$log_group"),"awslogs-region":"${AWS_REGION}","awslogs-stream-prefix":"agent"}}}]}
EOF
task_def_arn="$(aws ecs register-task-definition --cli-input-json "file://${work}/task-definition.json" \
  --query taskDefinition.taskDefinitionArn --output text)"
echo "   ${task_def_arn}" >&2

public_ip="DISABLED"
[[ $ASSIGN_PUBLIC_IP == "true" ]] && public_ip="ENABLED"
subnets_json="$(printf '"%s",' "${subnets[@]}")"
network="{\"awsvpcConfiguration\":{\"Subnets\":[${subnets_json%,}],\"SecurityGroups\":[\"${sg_id}\"],\"AssignPublicIp\":\"${public_ip}\"}}"

echo "7. Daily schedule at ${AGENT_RUN_TIME} UTC" >&2
cat >"$work/target.json" <<EOF
{"Arn":"${cluster_arn}","RoleArn":"${scheduler_role_arn}",
"EcsParameters":{"TaskDefinitionArn":"${task_def_arn}","LaunchType":"FARGATE","PlatformVersion":"LATEST","TaskCount":1,
"NetworkConfiguration":${network}},
"RetryPolicy":{"MaximumRetryAttempts":3,"MaximumEventAgeInSeconds":3600}}
EOF
schedule_verb="create-schedule"
aws scheduler get-schedule --name "$NAME_PREFIX" >/dev/null 2>&1 && schedule_verb="update-schedule"
retry_while 'assume|role' aws scheduler "$schedule_verb" --name "$NAME_PREFIX" \
  --schedule-expression "cron(${run_minute} ${run_hour} * * ? *)" --schedule-expression-timezone UTC \
  --flexible-time-window Mode=OFF --target "file://${work}/target.json" >/dev/null

if [[ $SKIP_FIRST_RUN == "false" ]]; then
  echo "8. First run (backfill from ${AGENT_BACKFILL_START_DATE}); this can take several minutes" >&2
  network_cli="${network//\"Subnets\"/\"subnets\"}"
  network_cli="${network_cli//\"SecurityGroups\"/\"securityGroups\"}"
  network_cli="${network_cli//\"AssignPublicIp\"/\"assignPublicIp\"}"
  # ECS can refuse a role created seconds ago; only that error is retried.
  retry_while 'unable to assume|not authorized to perform: sts:AssumeRole|role' \
    aws ecs run-task --cluster "$NAME_PREFIX" --task-definition "$task_def_arn" --launch-type FARGATE \
    --network-configuration "$network_cli" --query 'tasks[0].taskArn' --output text >"$work/task-arn"
  task_arn="$(cat "$work/task-arn")"
  for ((i = 0; i < 120; i++)); do
    status="$(aws ecs describe-tasks --cluster "$NAME_PREFIX" --tasks "$task_arn" --query 'tasks[0].lastStatus' --output text)"
    [[ $status == "STOPPED" ]] && break
    sleep 15
  done
  read -r exit_code stopped_reason < <(aws ecs describe-tasks --cluster "$NAME_PREFIX" --tasks "$task_arn" \
    --query 'tasks[0].[containers[0].exitCode,stoppedReason]' --output text)
  if [[ $status != "STOPPED" ]]; then
    echo "   the first run is still going after 30 minutes; it continues on its own. Logs: aws logs tail ${log_group} --follow" >&2
  elif [[ $exit_code == "0" ]]; then
    echo "   first run finished without an error" >&2
  else
    echo "   first run failed (exit code ${exit_code}: ${stopped_reason}). Logs: aws logs tail ${log_group} --since 1h" >&2
    echo "   everything else is in place; the schedule runs the agent again at ${AGENT_RUN_TIME} UTC" >&2
  fi
fi

echo "9. Values for the connect form in emma" >&2
read_only_note="Use the read-only key you created for emma, or create one with list and read on console/ and status/ only"
echo "Endpoint URL: ${BUCKET_ENDPOINT_URL}"
echo "Region: ${AWS_REGION}"
echo "Virtual-hosted-style addressing: off"
echo "Bucket name: ${BUCKET_NAME}"
echo "Path prefix: ${prefix}"
echo "Access Key ID: ${emma_key_id:-$read_only_note}"
echo "Secret Access Key: ${emma_key_secret:-$read_only_note}"
echo "The agent runs daily at ${AGENT_RUN_TIME} UTC as ECS task ${NAME_PREFIX}; logs: aws logs tail ${log_group} --region ${AWS_REGION}" >&2
