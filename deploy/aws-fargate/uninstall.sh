#!/usr/bin/env bash
# Removes what deploy/aws-fargate/install.sh created, with AWS CLI v2. Asks before it deletes anything.
# The bucket and its files are kept unless DELETE_BUCKET=true. Secrets are deleted without a recovery window.
# Steps that find nothing are skipped, so the script can be run again after a partial failure.
set -uo pipefail

: "${AWS_REGION:?set AWS_REGION, the region install.sh used}"
NAME_PREFIX="${NAME_PREFIX:-emma-anthropic-agent}"
DELETE_BUCKET="${DELETE_BUCKET:-false}"
BUCKET_NAME="${BUCKET_NAME:-}"
if [[ $DELETE_BUCKET == "true" && -z $BUCKET_NAME ]]; then
  echo "DELETE_BUCKET=true needs BUCKET_NAME" >&2
  exit 1
fi
export AWS_DEFAULT_REGION="$AWS_REGION"
export AWS_PAGER=""

echo "This deletes the schedule, ECS cluster and task definitions, log group, security group, IAM roles,"
echo "secrets and IAM users '${NAME_PREFIX}*' in ${AWS_REGION}."
[[ $DELETE_BUCKET == "true" ]] && echo "It also deletes bucket ${BUCKET_NAME} and every file in it."
read -r -p "Type ${NAME_PREFIX} to continue: " answer
[[ $answer == "$NAME_PREFIX" ]] || { echo "Nothing deleted." >&2; exit 1; }

step() { echo "- $1"; }

step "schedule"
aws scheduler delete-schedule --name "$NAME_PREFIX" 2>/dev/null

step "running tasks, cluster, task definitions"
for t in $(aws ecs list-tasks --cluster "$NAME_PREFIX" --query 'taskArns' --output text 2>/dev/null); do
  aws ecs stop-task --cluster "$NAME_PREFIX" --task "$t" >/dev/null
  aws ecs wait tasks-stopped --cluster "$NAME_PREFIX" --tasks "$t" 2>/dev/null
done
aws ecs delete-cluster --cluster "$NAME_PREFIX" >/dev/null 2>&1
defs="$(aws ecs list-task-definitions --family-prefix "$NAME_PREFIX" --status ACTIVE --query 'taskDefinitionArns' --output text)"
for d in $defs; do aws ecs deregister-task-definition --task-definition "$d" >/dev/null; done
defs="$(aws ecs list-task-definitions --family-prefix "$NAME_PREFIX" --status INACTIVE --query 'taskDefinitionArns' --output text)"
read -r -a inactive <<<"$defs"
((${#inactive[@]} > 0)) && aws ecs delete-task-definitions --task-definitions "${inactive[@]}" >/dev/null

step "log group"
aws logs delete-log-group --log-group-name "/ecs/${NAME_PREFIX}" 2>/dev/null

step "security group"
sg_id="$(aws ec2 describe-security-groups --filters "Name=group-name,Values=${NAME_PREFIX}-task" --query 'SecurityGroups[0].GroupId' --output text)"
# The task's network interface can take a minute to go away after the task stops.
if [[ $sg_id == sg-* ]]; then
  for ((i = 0; i < 12; i++)); do
    aws ec2 delete-security-group --group-id "$sg_id" 2>/dev/null && break
    sleep 10
  done
fi

step "IAM roles"
for r in "${NAME_PREFIX}-scheduler" "${NAME_PREFIX}-task" "${NAME_PREFIX}-task-exec"; do
  for p in $(aws iam list-role-policies --role-name "$r" --query 'PolicyNames' --output text 2>/dev/null); do
    aws iam delete-role-policy --role-name "$r" --policy-name "$p"
  done
  for a in $(aws iam list-attached-role-policies --role-name "$r" --query 'AttachedPolicies[].PolicyArn' --output text 2>/dev/null); do
    aws iam detach-role-policy --role-name "$r" --policy-arn "$a"
  done
  aws iam delete-role --role-name "$r" 2>/dev/null
done

step "secrets"
for s in "${NAME_PREFIX}/admin-api-key" "${NAME_PREFIX}/agent-bucket-key"; do
  aws secretsmanager delete-secret --secret-id "$s" --force-delete-without-recovery >/dev/null 2>&1
done

step "IAM users"
for u in "${NAME_PREFIX}-agent" "${NAME_PREFIX}-emma-read"; do
  for k in $(aws iam list-access-keys --user-name "$u" --query 'AccessKeyMetadata[].AccessKeyId' --output text 2>/dev/null); do
    aws iam delete-access-key --user-name "$u" --access-key-id "$k"
  done
  for p in $(aws iam list-user-policies --user-name "$u" --query 'PolicyNames' --output text 2>/dev/null); do
    aws iam delete-user-policy --user-name "$u" --policy-name "$p"
  done
  aws iam delete-user --user-name "$u" 2>/dev/null
done

if [[ $DELETE_BUCKET == "true" ]]; then
  step "bucket ${BUCKET_NAME}"
  aws s3 rb "s3://${BUCKET_NAME}" --force >/dev/null
fi

echo "Done. The Admin API key itself still works: revoke it in the Claude Console if it was made only for this agent."
