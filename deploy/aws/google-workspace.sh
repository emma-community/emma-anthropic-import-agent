#!/usr/bin/env bash
# Creates, in your AWS account with AWS CLI v2 (AWS CloudShell or any bash), the S3 bucket and the two keys of an emma
# Google Workspace data source: emma's read key and the emma browser extension's write key.
# Set SKIP_BUCKET_CREATION=true to create the keys for an existing bucket. The README section
# "AWS template for Google Workspace" lists the settings.
set -euo pipefail

: "${AWS_REGION:?set AWS_REGION, the region of the bucket}"
: "${BUCKET_NAME:?set BUCKET_NAME}"
: "${BUCKET_PREFIX:?set BUCKET_PREFIX, the path prefix of the data source, for example emma/google-workspace}"
NAME_PREFIX="${NAME_PREFIX:-emma-google-workspace}"
SKIP_BUCKET_CREATION="${SKIP_BUCKET_CREATION:-false}"
BILLING_ACCOUNT_ID="${BILLING_ACCOUNT_ID:-}"

check() {
  local name="$1" value="$2" pattern="$3" description="$4"
  if [[ ! $value =~ $pattern ]]; then
    echo "${name} must be ${description}, not '${value}'" >&2
    exit 1
  fi
}
check AWS_REGION "$AWS_REGION" '^[a-z]{2}(-[a-z]+)+-[0-9]+$' "an AWS region such as eu-central-1"
# The ARNs and the endpoint below are those of the commercial partition only.
if [[ $AWS_REGION =~ ^(cn|us-gov|[a-z]{2}-iso[a-z]*)- ]]; then
  echo "AWS_REGION ${AWS_REGION} is in the China, GovCloud or ISO partition, which this template does not support" >&2
  exit 1
fi
check SKIP_BUCKET_CREATION "$SKIP_BUCKET_CREATION" '^(true|false)$' "true or false"
if [[ $SKIP_BUCKET_CREATION == "true" ]]; then
  # An existing bucket may predate the current S3 naming rules.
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
# IAM user names are at most 64 characters; the longest suffix is "-extension-write".
check NAME_PREFIX "$NAME_PREFIX" '^[A-Za-z0-9+=.@_-]{1,48}$' "1-48 characters of A-Z, a-z, 0-9 and + = . @ _ -"
if [[ -n $BILLING_ACCOUNT_ID ]]; then
  check BILLING_ACCOUNT_ID "$BILLING_ACCOUNT_ID" '^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{4}$' "in the format XXXX-XXXX-XXXX-XXXX"
fi
if [[ $BUCKET_PREFIX == *$'\n'* || $BUCKET_PREFIX == *$'\r'* ]]; then
  echo "BUCKET_PREFIX must be one line: it may not contain a line break" >&2
  exit 1
fi
# IAM policies accept no character above U+00FF; printable ASCII keeps the check simple.
if [[ -n $(printf '%s' "$BUCKET_PREFIX" | LC_ALL=C tr -d '\040-\176') ]]; then
  echo "BUCKET_PREFIX must contain only printable ASCII characters, not '${BUCKET_PREFIX}'" >&2
  exit 1
fi

# emma and the extension join the prefix to a path by one "/" whatever slashes it starts or ends with.
prefix="$BUCKET_PREFIX"
while [[ $prefix == /* ]]; do prefix="${prefix#/}"; done
while [[ $prefix == */ ]]; do prefix="${prefix%/}"; done
if [[ -z $prefix ]]; then
  echo "BUCKET_PREFIX must not be empty: emma needs a path prefix for each Google Workspace data source" >&2
  exit 1
fi
# emma and the extension keep spaces in the prefix, so one at either end is almost surely a typo.
if [[ $prefix == [[:space:]]* || $prefix == *[[:space:]] ]]; then
  echo "BUCKET_PREFIX must not start or end with a space, not '${BUCKET_PREFIX}'" >&2
  exit 1
fi
endpoint_url="https://s3.${AWS_REGION}.amazonaws.com"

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

read_user="${NAME_PREFIX}-emma-read"
write_user="${NAME_PREFIX}-extension-write"
bucket_arn="arn:aws:s3:::${BUCKET_NAME}"
policy_prefix="$(iam_literal "${prefix}/")"
bucket="$(json_string "$bucket_arn")"
invoice_keys="$(json_string "${policy_prefix}invoices/*")"
status_keys="$(json_string "${policy_prefix}status/*")"
invoice_objects="$(json_string "${bucket_arn}/${policy_prefix}invoices/*")"
status_object="$(json_string "${bucket_arn}/${policy_prefix}status/extension.json")"

read_policy="{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Effect\":\"Allow\",\"Action\":\"s3:ListBucket\",\"Resource\":${bucket},\"Condition\":{\"StringLike\":{\"s3:prefix\":[${invoice_keys},${status_keys}]}}},
{\"Effect\":\"Allow\",\"Action\":\"s3:GetObject\",\"Resource\":[${invoice_objects},${status_object}]}]}"
write_policy="{\"Version\":\"2012-10-17\",\"Statement\":[
{\"Effect\":\"Allow\",\"Action\":\"s3:ListBucket\",\"Resource\":${bucket},\"Condition\":{\"StringLike\":{\"s3:prefix\":[${invoice_keys}]}}},
{\"Effect\":\"Allow\",\"Action\":\"s3:PutObject\",\"Resource\":[${invoice_objects},${status_object}]}]}"

# IAM limits an inline user policy to 2048 characters, whitespace not counted.
for policy in "$read_policy" "$write_policy"; do
  compact="${policy//[[:space:]]/}"
  if ((${#compact} > 2048)); then
    echo "BUCKET_PREFIX or BUCKET_NAME is too long: an IAM policy would have ${#compact} of at most 2048 characters" >&2
    exit 1
  fi
done

# Checked before anything is created: the bucket and the two IAM user names.
account="$(aws sts get-caller-identity --query Account --output text)"
account="${account%$'\r'}"
errors="$(mktemp)"
trap 'rm -f "$errors"' EXIT
# --expected-bucket-owner: a bucket of another account answers 403 even when it lets this account list it.
if region="$(aws s3api head-bucket --bucket "$BUCKET_NAME" --expected-bucket-owner "$account" \
  --query BucketRegion --output text 2>"$errors")"; then
  if [[ $SKIP_BUCKET_CREATION != "true" ]]; then
    echo "bucket ${BUCKET_NAME} already exists: to create the keys for it, set SKIP_BUCKET_CREATION=true" >&2
    exit 1
  fi
  region="${region%$'\r'}"
  # AWS CLI v2 before BucketRegion was added prints None; GetBucketLocation answers None for us-east-1, EU for eu-west-1.
  if [[ $region == "None" || -z $region ]]; then
    region="$(aws s3api get-bucket-location --bucket "$BUCKET_NAME" --expected-bucket-owner "$account" \
      --query LocationConstraint --output text)"
    region="${region%$'\r'}"
    case "$region" in
    None | "") region="us-east-1" ;;
    EU) region="eu-west-1" ;;
    esac
  fi
  if [[ $region != "$AWS_REGION" ]]; then
    echo "bucket ${BUCKET_NAME} is in ${region}, not in AWS_REGION ${AWS_REGION}: set AWS_REGION=${region}" >&2
    exit 1
  fi
elif [[ $(<"$errors") == *"(404)"* && $SKIP_BUCKET_CREATION != "true" ]]; then
  :
elif [[ $(<"$errors") == *"(404)"* ]]; then
  echo "bucket ${BUCKET_NAME} does not exist: unset SKIP_BUCKET_CREATION to create it" >&2
  exit 1
else
  echo "bucket ${BUCKET_NAME} belongs to another AWS account or cannot be checked: $(<"$errors")" >&2
  exit 1
fi
for user in "$read_user" "$write_user"; do
  if found="$(aws iam get-user --user-name "$user" 2>&1)"; then
    echo "IAM user ${user} already exists, for example for another data source: set a NAME_PREFIX of its own" >&2
    exit 1
  elif [[ $found != *NoSuchEntity* ]]; then
    echo "IAM user ${user} cannot be checked: ${found}" >&2
    exit 1
  fi
done

if [[ $SKIP_BUCKET_CREATION != "true" ]]; then
  echo "1. Bucket ${BUCKET_NAME}" >&2
  if [[ $AWS_REGION == "us-east-1" ]]; then
    aws s3api create-bucket --bucket "$BUCKET_NAME" >/dev/null
  else
    aws s3api create-bucket --bucket "$BUCKET_NAME" --create-bucket-configuration "LocationConstraint=${AWS_REGION}" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$BUCKET_NAME" --expected-bucket-owner "$account" \
    --public-access-block-configuration "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
fi

echo "2. emma's read key and the browser extension's write key" >&2
aws iam create-user --user-name "$read_user" >/dev/null
aws iam put-user-policy --user-name "$read_user" --policy-name google-workspace-read --policy-document "$read_policy"
aws iam create-user --user-name "$write_user" >/dev/null
aws iam put-user-policy --user-name "$write_user" --policy-name google-workspace-write --policy-document "$write_policy"

keys="$(aws iam create-access-key --user-name "$read_user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
IFS=$'\t ' read -r read_key_id read_key_secret <<<"$keys"
keys="$(aws iam create-access-key --user-name "$write_user" --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text)"
IFS=$'\t ' read -r write_key_id write_key_secret <<<"$keys"
unset keys

billing="${BILLING_ACCOUNT_ID:-the Payment account ID from the Google Admin console, XXXX-XXXX-XXXX-XXXX}"
print_location() {
  echo "Endpoint URL: ${endpoint_url}"
  echo "Region: ${AWS_REGION}"
  echo "Virtual-hosted-style addressing: off"
  echo "Bucket name: ${BUCKET_NAME}"
  echo "Path prefix: ${prefix}"
}

echo "3. Values for the connect form in emma (read key) and the extension connection (write key); the secrets are shown once" >&2
echo "emma connect form, Google Workspace:"
echo "Billing account ID: ${billing}"
print_location
echo "Access Key ID: ${read_key_id}"
echo "Secret Access Key: ${read_key_secret}"
echo
echo "Browser extension connection, Google Workspace:"
echo "Billing account ID: ${billing}"
print_location
echo "Access Key ID: ${write_key_id}"
echo "Secret Access Key: ${write_key_secret}"
