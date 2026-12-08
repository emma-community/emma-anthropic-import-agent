#!/usr/bin/env bash
# Deploys the emma agent for Anthropic Console on an EC2 VM in your AWS account with AWS CLI v2 (AWS CloudShell or any bash).
# Steps: S3 bucket, agent and emma access keys, secrets in AWS Secrets Manager, IAM role, VM, connect-form values.
# Set SKIP_BUCKET_SETUP=true to use an existing bucket (any S3-compatible storage) with keys you created by hand.
# Settings are environment variables; the README section "AWS template" lists them.
set -euo pipefail

AGENT_VERSION="1.0.1"
IMAGE_REPOSITORY="ghcr.io/emma-community/emma-anthropic-import-agent"
SIGNER_IDENTITY="https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v${AGENT_VERSION}"
SIGNER_ISSUER="https://token.actions.githubusercontent.com"
COSIGN_VERSION="v2.5.3"
COSIGN_SHA256_AMD64="783b5d6c74105401c63946c68d9b2a4e1aab3c8abce043e06b8510b02b623ec9"
COSIGN_SHA256_ARM64="bffabe4cf183122b7de3111257a863c99e7dc6cf1093bfd7bf961de1795589b8"

: "${AWS_REGION:?set AWS_REGION, the region of the VM and the secrets}"
: "${AGENT_IMAGE_DIGEST:?set AGENT_IMAGE_DIGEST to the digest of the release, sha256:<64 hex>}"
: "${BUCKET_NAME:?set BUCKET_NAME}"
: "${AGENT_BACKFILL_START_DATE:?set AGENT_BACKFILL_START_DATE, YYYY-MM-DD}"
NAME_PREFIX="${NAME_PREFIX:-emma-anthropic-agent}"
BUCKET_ENDPOINT_URL="${BUCKET_ENDPOINT_URL:-https://s3.${AWS_REGION}.amazonaws.com}"
SKIP_BUCKET_SETUP="${SKIP_BUCKET_SETUP:-false}"
INSTANCE_TYPE="${INSTANCE_TYPE:-t3.micro}"
ENABLE_SSM="${ENABLE_SSM:-false}"
SUBNET_ID="${SUBNET_ID:-}"
VPC_ID="${VPC_ID:-}"

# Structured settings are checked before anything is created; free text (prefix, endpoint URL) is only escaped.
check() {
  local name="$1" value="$2" pattern="$3" description="$4"
  if [[ ! $value =~ $pattern ]]; then
    echo "${name} must be ${description}, not '${value}'" >&2
    exit 1
  fi
}
check AGENT_VERSION "$AGENT_VERSION" '^[0-9]+\.[0-9]+\.[0-9]+$' "a version X.Y.Z"
check AGENT_IMAGE_DIGEST "$AGENT_IMAGE_DIGEST" '^sha256:[0-9a-f]{64}$' "sha256:<64 hex characters>"
check AWS_REGION "$AWS_REGION" '^[a-z]{2}(-[a-z]+)+-[0-9]+$' "an AWS region such as eu-central-1"
check AGENT_BACKFILL_START_DATE "$AGENT_BACKFILL_START_DATE" '^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$' "a date YYYY-MM-DD"
check SKIP_BUCKET_SETUP "$SKIP_BUCKET_SETUP" '^(true|false)$' "true or false"
if [[ $SKIP_BUCKET_SETUP == "true" ]]; then
  # An existing bucket in any S3-compatible storage, which may name buckets differently from AWS.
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
check INSTANCE_TYPE "$INSTANCE_TYPE" '^[a-z][a-z0-9-]*\.[a-z0-9]+$' "an EC2 instance type such as t3.micro"
check NAME_PREFIX "$NAME_PREFIX" '^[A-Za-z0-9+=.@_-]{1,54}$' "1-54 characters of A-Z, a-z, 0-9 and + = . @ _ -"
check BUCKET_ENDPOINT_URL "$BUCKET_ENDPOINT_URL" '^https://.' "an https:// URL"
# Free text that goes into the agent's env file, which Docker reads as one line per variable.
for name in AGENT_BUCKET_PREFIX BUCKET_ENDPOINT_URL; do
  value="${!name:-}"
  if [[ $value == *$'\n'* || $value == *$'\r'* ]]; then
    echo "${name} must be one line: it may not contain a line break (Docker --env-file holds one line per variable)" >&2
    exit 1
  fi
done
check ENABLE_SSM "$ENABLE_SSM" '^(true|false)$' "true or false"
if [[ -n $VPC_ID ]]; then
  check VPC_ID "$VPC_ID" '^vpc-[0-9a-f]+$' "a VPC id such as vpc-0123456789abcdef0"
  if [[ -z $SUBNET_ID ]]; then
    echo "VPC_ID needs SUBNET_ID: set SUBNET_ID to a subnet of ${VPC_ID} for the VM" >&2
    exit 1
  fi
fi
if [[ -n $SUBNET_ID ]]; then
  check SUBNET_ID "$SUBNET_ID" '^subnet-[0-9a-f]+$' "a subnet id such as subnet-0123456789abcdef0"
fi

# The prefix without leading or trailing slashes; object paths get "<prefix>/" in front only when it is not empty.
prefix="${AGENT_BUCKET_PREFIX:-}"
while [[ $prefix == /* ]]; do prefix="${prefix#/}"; done
while [[ $prefix == */ ]]; do prefix="${prefix%/}"; done
object_prefix="${prefix:+${prefix}/}"

export AWS_DEFAULT_REGION="$AWS_REGION"
export AWS_PAGER=""

# A JSON string literal for any text.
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

# Text for an IAM Resource or StringLike value that matches itself literally: *, ? and $ become policy-variable escapes.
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

# The Amazon Linux 2023 image that matches the instance type's architecture, checked before anything is created.
if [[ -z ${AMI_SSM_PARAMETER:-} ]]; then
  architectures="$(aws ec2 describe-instance-types --instance-types "$INSTANCE_TYPE" \
    --query 'InstanceTypes[0].ProcessorInfo.SupportedArchitectures' --output text)"
  case " ${architectures} " in
  *[[:space:]]arm64[[:space:]]*) ami_architecture=arm64 ;;
  *[[:space:]]x86_64[[:space:]]*) ami_architecture=x86_64 ;;
  *)
    echo "instance type ${INSTANCE_TYPE} supports neither x86_64 nor arm64 (${architectures})" >&2
    exit 1
    ;;
  esac
  AMI_SSM_PARAMETER="/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-${ami_architecture}"
fi

# The security group must be in the VPC of the VM's subnet.
if [[ -n $SUBNET_ID ]]; then
  subnet_vpc_id="$(aws ec2 describe-subnets --subnet-ids "$SUBNET_ID" --query 'Subnets[0].VpcId' --output text)"
  if [[ -n $VPC_ID && $VPC_ID != "$subnet_vpc_id" ]]; then
    echo "SUBNET_ID ${SUBNET_ID} is in ${subnet_vpc_id}, not in VPC_ID ${VPC_ID}" >&2
    exit 1
  fi
  VPC_ID="$subnet_vpc_id"
fi

# Without SUBNET_ID the VM goes into the default VPC, which a region may not have; the CLI then prints "None".
if [[ -z $VPC_ID ]]; then
  VPC_ID="$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)"
  if [[ ! $VPC_ID =~ ^vpc-[0-9a-f]+$ ]]; then
    echo "${AWS_REGION} has no default VPC: set SUBNET_ID to a subnet with outbound internet access, or create the default VPC with 'aws ec2 create-default-vpc --region ${AWS_REGION}'" >&2
    exit 1
  fi
fi

umask 077
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# The keys are read without echo and handed to the AWS CLI through files, never through a command line.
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
  if [[ $AWS_REGION == "us-east-1" ]]; then
    aws s3api create-bucket --bucket "$BUCKET_NAME"
  else
    aws s3api create-bucket --bucket "$BUCKET_NAME" --create-bucket-configuration "LocationConstraint=${AWS_REGION}"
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

  aws iam create-user --user-name "$agent_user"
  aws iam put-user-policy --user-name "$agent_user" --policy-name bucket-access --policy-document "$agent_policy"
  aws iam create-user --user-name "$emma_user"
  aws iam put-user-policy --user-name "$emma_user" --policy-name bucket-read --policy-document "$emma_policy"

  keys="$(aws iam create-access-key --user-name "$agent_user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
  IFS=$'\t ' read -r agent_key_id agent_key_secret <<<"$keys"
  keys="$(aws iam create-access-key --user-name "$emma_user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
  IFS=$'\t ' read -r emma_key_id emma_key_secret <<<"$keys"
  unset keys
fi

echo "3. Secrets in AWS Secrets Manager" >&2
printf 'AGENT_BUCKET_ACCESS_KEY_ID=%s\nAGENT_BUCKET_SECRET_ACCESS_KEY=%s\n' "$agent_key_id" "$agent_key_secret" >"$work/bucket-key"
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

echo "4. IAM role of the VM: it may read these two secrets and nothing else" >&2
role_name="${NAME_PREFIX}-vm"
trust_policy='{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
role_policy="{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"secretsmanager:GetSecretValue\",\"Resource\":[\"${admin_secret_arn}\",\"${bucket_secret_arn}\"]}]}"
aws iam create-role --role-name "$role_name" --assume-role-policy-document "$trust_policy" >/dev/null
aws iam put-role-policy --role-name "$role_name" --policy-name read-agent-secrets --policy-document "$role_policy"
if [[ $ENABLE_SSM == "true" ]]; then
  # Lets AWS Systems Manager Session Manager reach the VM, which has no inbound rule.
  echo "   ENABLE_SSM=true: the role also gets the AWS managed policy AmazonSSMManagedInstanceCore" >&2
  aws iam attach-role-policy --role-name "$role_name" --policy-arn arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore
fi
aws iam create-instance-profile --instance-profile-name "$role_name" >/dev/null
aws iam add-role-to-instance-profile --instance-profile-name "$role_name" --role-name "$role_name"
aws iam wait instance-profile-exists --instance-profile-name "$role_name"

echo "5. VM" >&2
sg_id="$(aws ec2 create-security-group --group-name "${NAME_PREFIX}-vm" --description "emma agent VM, no inbound rule" \
  --vpc-id "$VPC_ID" --query GroupId --output text)"
ami_id="$(aws ssm get-parameter --name "$AMI_SSM_PARAMETER" --query Parameter.Value --output text)"

# The agent settings go into the user data base64-encoded, so no value is read as shell source on the VM.
agent_env_base64="$(
  printf '%s=%s\n' \
    AGENT_KEY_SOURCE aws-secrets-manager \
    AGENT_KEY_AWS_SECRET_ID "$admin_secret_name" \
    AGENT_KEY_AWS_REGION "$AWS_REGION" \
    AGENT_BUCKET_ENDPOINT_URL "$BUCKET_ENDPOINT_URL" \
    AGENT_BUCKET_REGION "$AWS_REGION" \
    AGENT_BUCKET_NAME "$BUCKET_NAME" \
    AGENT_BUCKET_PREFIX "$prefix" \
    AGENT_BACKFILL_START_DATE "$AGENT_BACKFILL_START_DATE" | base64 | tr -d '\n'
)"

# Runs on first boot as root. The agent starts only when the emma signature of the pinned digest verifies.
user_data="$(
  cat <<EOF
#!/bin/bash
set -euo pipefail
fail() { echo "emma-agent: \$1" >&2; echo "emma-agent: \$1" 2>/dev/null >/dev/console || true; exit 1; }
dnf install -y docker
systemctl enable --now docker
case "\$(uname -m)" in
aarch64) cosign_arch=arm64; cosign_sha256=${COSIGN_SHA256_ARM64} ;;
*) cosign_arch=amd64; cosign_sha256=${COSIGN_SHA256_AMD64} ;;
esac
curl -fsSL -o /usr/local/bin/cosign "https://github.com/sigstore/cosign/releases/download/${COSIGN_VERSION}/cosign-linux-\${cosign_arch}"
echo "\${cosign_sha256}  /usr/local/bin/cosign" | sha256sum -c -
chmod 755 /usr/local/bin/cosign
umask 077
mkdir -p /etc/emma-agent
aws secretsmanager get-secret-value --region ${AWS_REGION} --secret-id ${bucket_secret_name} --query SecretString --output text >/etc/emma-agent/bucket.env
printf '%s' '${agent_env_base64}' | base64 -d >/etc/emma-agent/agent.env
chmod 600 /etc/emma-agent/agent.env /etc/emma-agent/bucket.env
if ! cosign verify --certificate-identity ${SIGNER_IDENTITY} --certificate-oidc-issuer ${SIGNER_ISSUER} ${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST}; then
  fail "signature check failed for ${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST}; the agent is not started"
fi
docker run -d --name emma-anthropic-import-agent --restart unless-stopped --read-only --tmpfs /tmp:rw,noexec,nosuid,size=512m --cap-drop ALL --security-opt no-new-privileges --env-file /etc/emma-agent/agent.env --env-file /etc/emma-agent/bucket.env ${IMAGE_REPOSITORY}:${AGENT_VERSION}@${AGENT_IMAGE_DIGEST} serve
EOF
)"

# EC2 can reject a new instance profile for some seconds after IAM reports it; only that error is retried.
attempt=1
until instance_id="$(aws ec2 run-instances --image-id "$ami_id" --instance-type "$INSTANCE_TYPE" --security-group-ids "$sg_id" \
  ${SUBNET_ID:+--subnet-id "$SUBNET_ID"} \
  --iam-instance-profile "Name=${role_name}" \
  --metadata-options "HttpTokens=required,HttpPutResponseHopLimit=2,HttpEndpoint=enabled" \
  --user-data "$user_data" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${NAME_PREFIX}}]" \
  --query 'Instances[0].InstanceId' --output text 2>"$work/run-instances.err")"; do
  if ((attempt >= 12)) || ! grep -q 'iamInstanceProfile' "$work/run-instances.err"; then
    cat "$work/run-instances.err" >&2
    exit 1
  fi
  echo "   the instance profile is not visible to EC2 yet; retrying in 5 s" >&2
  attempt=$((attempt + 1))
  sleep 5
done
echo "$instance_id"

echo "6. Values for the connect form in emma" >&2
read_only_note="Use the read-only key you created for emma, or create one with the rights in FR-4.4 and rotate it if unsure"
echo "Endpoint URL: ${BUCKET_ENDPOINT_URL}"
echo "Region: ${AWS_REGION}"
echo "Virtual-hosted-style addressing: off"
echo "Bucket name: ${BUCKET_NAME}"
echo "Path prefix: ${prefix}"
echo "Access Key ID: ${emma_key_id:-$read_only_note}"
echo "Secret Access Key: ${emma_key_secret:-$read_only_note}"
echo "The VM verifies the emma signature of ${IMAGE_REPOSITORY}@${AGENT_IMAGE_DIGEST} before it starts the agent; see the VM console log if the agent does not start." >&2
