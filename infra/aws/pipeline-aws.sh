#!/usr/bin/env bash
# Creates, deploys and tears down the pipeline on real AWS with the AWS CLI.
#
#   infra/aws/pipeline-aws.sh budget <email>   email alert as soon as anything costs money (do this first)
#   infra/aws/pipeline-aws.sh up               create everything and start the app (safe to rerun)
#   infra/aws/pipeline-aws.sh status           instance state, app URL and queue depths
#   infra/aws/pipeline-aws.sh deploy [ref]     check out a git ref on the instance and rebuild
#   infra/aws/pipeline-aws.sh ssh              shell on the instance
#   infra/aws/pipeline-aws.sh public on|off    allow the web UI from anywhere, or only from your IP
#   infra/aws/pipeline-aws.sh start [hours]    start the instance; it turns itself off after 2 hours (or the
#                                              hours given). Run again while it is on to reset the timer
#   infra/aws/pipeline-aws.sh stop             stop the instance now
#   infra/aws/pipeline-aws.sh cpu standard|unlimited   CPU credit mode (unlimited can bill; see README)
#   infra/aws/pipeline-aws.sh down             delete everything `up` created (keeps the budget)
#
# Resources are found by name, so every command can be rerun. Settings (env vars):
#   AWS_REGION (us-east-1), NAME (image-pipeline), INSTANCE_TYPE (a free-tier micro type),
#   DEPLOY_REF (main), REPO_URL (this repo on GitHub), KEY_FILE (~/.ssh/$NAME.pem)
set -euo pipefail

NAME=${NAME:-image-pipeline}
REGION=${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}
INSTANCE_TYPE=${INSTANCE_TYPE:-}  # empty: use a type the free tier covers
DEPLOY_REF=${DEPLOY_REF:-main}
REPO_URL=${REPO_URL:-https://github.com/colby-okazaki/cloud-image-processing-pipeline.git}
KEY_FILE=${KEY_FILE:-$HOME/.ssh/$NAME.pem}
APP_DIR=/opt/pipeline
COMPOSE="docker compose -f docker-compose.prod.yml --env-file .env.prod"
export AWS_REGION=$REGION AWS_PAGER=""

QUEUE=$NAME-jobs
DLQ=$NAME-jobs-dlq
ROLE=$NAME-ec2
SG_NAME=$NAME-web
BUDGET=monthly-cost-limit
AUTO_STOP_HOURS=2  # the instance turns itself off this long after every boot

log() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v aws >/dev/null || die "the AWS CLI is not installed (brew install awscli)"
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) \
  || die "the AWS CLI has no working credentials (run: aws login, or aws configure)"
# Bucket names are global across all AWS accounts, so they include the account ID.
UPLOAD_BUCKET=$NAME-uploads-$ACCOUNT_ID
RESULTS_BUCKET=$NAME-results-$ACCOUNT_ID

json() { python3 -c "import json, sys; print(json.dumps($1))" "${@:2}"; }

# The free tier covers different micro types depending on the account (t3.micro on accounts
# opened since July 2025; t2.micro, or t3.micro where t2 doesn't exist, on older ones), so ask
# EC2 which x86 types are free-tier eligible here instead of guessing.
pick_instance_type() {
  local free t
  free=" $(aws ec2 describe-instance-types \
    --filters Name=free-tier-eligible,Values=true Name=processor-info.supported-architecture,Values=x86_64 \
    --query 'InstanceTypes[].InstanceType' --output text 2>/dev/null | tr '\t\n' '  ') "
  if [ -n "$INSTANCE_TYPE" ]; then
    [[ $free == *" $INSTANCE_TYPE "* ]] || echo "  warning: $INSTANCE_TYPE is not free-tier eligible here; it will be billed"
    return
  fi
  for t in t3.micro t2.micro; do
    if [[ $free == *" $t "* ]]; then INSTANCE_TYPE=$t; return; fi
  done
  die "no free-tier micro instance type found in $REGION; set INSTANCE_TYPE to pick one (it will be billed)"
}

instance_id() {
  aws ec2 describe-instances \
    --filters "Name=tag:Name,Values=$NAME" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query 'Reservations[].Instances[].InstanceId' --output text
}
instance_field() { aws ec2 describe-instances --instance-ids "$1" --query "Reservations[0].Instances[0].$2" --output text; }
public_ip() { local id; id=$(instance_id); [ -n "$id" ] && instance_field "$id" PublicIpAddress; }
queue_url() { aws sqs get-queue-url --queue-name "$1" --query QueueUrl --output text 2>/dev/null || true; }
queue_arn() { aws sqs get-queue-attributes --queue-url "$1" --attribute-names QueueArn --query Attributes.QueueArn --output text; }
sg_id() {
  aws ec2 describe-security-groups --filters "Name=group-name,Values=$SG_NAME" \
    --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null | grep -v '^None$' || true
}
my_ip() { curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]'; }

ssh_() {
  local ip; ip=$(public_ip)
  [ -n "$ip" ] && [ "$ip" != None ] || die "no running instance (run: $0 up, or $0 start)"
  [ -f "$KEY_FILE" ] || die "SSH key $KEY_FILE not found"
  ssh -i "$KEY_FILE" -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$HOME/.ssh/known_hosts_$NAME" \
    "ubuntu@$ip" "$@"
}

# Ingress rule helpers that treat "already exists" / "not found" as success.
allow() {
  local out
  out=$(aws ec2 authorize-security-group-ingress --group-id "$1" \
    --ip-permissions "IpProtocol=tcp,FromPort=$2,ToPort=$2,IpRanges=[{CidrIp=$3,Description=$4}]" 2>&1) \
    || grep -q InvalidPermission.Duplicate <<<"$out" || die "$out"
}
# Removes the ingress rule for a port and CIDR, looked up by its rule ID.
revoke() {
  local ids
  ids=$(aws ec2 describe-security-group-rules --filters "Name=group-id,Values=$1" \
    --query "SecurityGroupRules[?!IsEgress && FromPort==\`$2\` && CidrIpv4=='$3'].SecurityGroupRuleId" --output text)
  [ -z "$ids" ] || aws ec2 revoke-security-group-ingress --group-id "$1" --security-group-rule-ids $ids >/dev/null
}

cmd_budget() {
  local email=${1:-}
  [[ $email =~ ^[^@[:space:]\"]+@[^@[:space:]\"]+\.[^@[:space:]\"]+$ ]] || die "usage: $0 budget <email>"
  if aws budgets describe-budget --account-id "$ACCOUNT_ID" --budget-name "$BUDGET" >/dev/null 2>&1; then
    log "budget $BUDGET already exists"; return
  fi
  # A "zero spend" budget: $1 a month, with an email once actual spend passes 1% of it
  # ($0.01). Credits count against spend, so it stays quiet while free-tier credits pay.
  log "creating a zero-spend budget for the whole account"
  aws budgets create-budget --account-id "$ACCOUNT_ID" \
    --budget "$(json '{"BudgetName": sys.argv[1], "BudgetLimit": {"Amount": "1", "Unit": "USD"},
                       "TimeUnit": "MONTHLY", "BudgetType": "COST"}' "$BUDGET")" \
    --notifications-with-subscribers "$(json '[
      {"Notification": {"NotificationType": t, "ComparisonOperator": "GREATER_THAN",
                        "Threshold": p, "ThresholdType": "PERCENTAGE"},
       "Subscribers": [{"SubscriptionType": "EMAIL", "Address": sys.argv[1]}]}
      for t, p in [("ACTUAL", 1), ("FORECASTED", 100)]]' "$email")"
  log "done: emails go to $email once anything costs more than \$0.01, or is forecast to pass \$1"
}

ensure_bucket() {
  local b=$1
  if aws s3api head-bucket --bucket "$b" >/dev/null 2>&1; then
    echo "  bucket $b exists"
  elif [ "$REGION" = us-east-1 ]; then
    aws s3api create-bucket --bucket "$b" >/dev/null
  else
    aws s3api create-bucket --bucket "$b" --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$b" --public-access-block-configuration \
    BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  # Demo data only: delete objects after 7 days so storage never builds up.
  aws s3api put-bucket-lifecycle-configuration --bucket "$b" --lifecycle-configuration \
    '{"Rules":[{"ID":"expire-after-7-days","Status":"Enabled","Filter":{"Prefix":""},"Expiration":{"Days":7},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]}' >/dev/null
}

# The browser PUTs uploads straight to S3 from the page's origin, so S3 must allow that origin.
set_cors() {
  local origin=$1
  local cors
  cors=$(json '{"CORSRules": [{"AllowedOrigins": [sys.argv[1]], "AllowedMethods": ["GET", "PUT"],
                "AllowedHeaders": ["*"], "ExposeHeaders": ["ETag"], "MaxAgeSeconds": 3000}]}' "$origin")
  for b in "$UPLOAD_BUCKET" "$RESULTS_BUCKET"; do
    aws s3api put-bucket-cors --bucket "$b" --cors-configuration "$cors"
  done
  echo "  S3 CORS allows $origin"
}

# Shell commands, run as root on the instance, that turn it off $1 minutes after every boot. This
# is a systemd service so it also covers a start from the AWS console. Shutting down from
# inside stops an EC2 instance and keeps its disk.
auto_stop_setup() {
  cat <<EOF
cat > /etc/systemd/system/pipeline-auto-stop.service <<'UNIT'
[Unit]
Description=Turn the instance off $1 minutes after boot
Wants=dbus.service systemd-logind.service
After=dbus.service systemd-logind.service
[Service]
Type=oneshot
ExecStart=/usr/sbin/shutdown -h +$1
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q pipeline-auto-stop.service
systemctl start --no-block pipeline-auto-stop.service
EOF
}

# Installs the timer on a stopped instance. cloud-init runs a "boothook" early in every boot, so
# this needs no SSH connection and the timer is set even if this computer cannot reach the instance.
set_boot_timer() {
  aws ec2 modify-instance-attribute --instance-id "$1" --attribute userData \
    --value "$({ printf '#cloud-boothook\n#!/bin/bash\n'; auto_stop_setup "$2"; } | base64 | tr -d '\n')"
}

user_data() {
  local queue_url=$1 dlq_url=$2
  cat <<EOF
#!/bin/bash
set -euxo pipefail
exec >/var/log/pipeline-setup.log 2>&1
export HOME=/root

$(auto_stop_setup $((AUTO_STOP_HOURS * 60)))

# 1 GB of RAM is tight for building images, so add swap.
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2 git
systemctl enable --now docker
usermod -aG docker ubuntu

git clone $REPO_URL $APP_DIR
cd $APP_DIR
git checkout -q --detach origin/$DEPLOY_REF 2>/dev/null || git checkout -q --detach $DEPLOY_REF
umask 077
cat > .env.prod <<ENV
POSTGRES_PASSWORD=\$(openssl rand -hex 24)
AWS_REGION=$REGION
UPLOAD_BUCKET=$UPLOAD_BUCKET
RESULTS_BUCKET=$RESULTS_BUCKET
JOBS_QUEUE_URL=$queue_url
DEAD_LETTER_QUEUE_URL=$dlq_url
ENV
chown -R ubuntu:ubuntu $APP_DIR
$COMPOSE up -d --build
touch /var/lib/pipeline-ready
EOF
}

cmd_up() {
  log "S3 buckets"
  ensure_bucket "$UPLOAD_BUCKET"
  ensure_bucket "$RESULTS_BUCKET"

  log "SQS queue and dead-letter queue"
  aws sqs create-queue --queue-name "$DLQ" --attributes MessageRetentionPeriod=1209600 >/dev/null
  local dlq_arn dlq_url queue_url
  dlq_url=$(queue_url "$DLQ")
  dlq_arn=$(queue_arn "$dlq_url")
  # VisibilityTimeout must match the worker's VISIBILITY_TIMEOUT. maxReceiveCount is only a
  # backstop: the worker limits real processing attempts (MAX_ATTEMPTS, 3) in Postgres.
  aws sqs create-queue --queue-name "$QUEUE" --attributes "$(json '{"VisibilityTimeout": "60",
    "RedrivePolicy": json.dumps({"deadLetterTargetArn": sys.argv[1], "maxReceiveCount": "10"})}' "$dlq_arn")" >/dev/null
  queue_url=$(queue_url "$QUEUE")
  echo "  $queue_url"

  log "IAM role for the instance (only these buckets and this queue)"
  aws iam get-role --role-name "$ROLE" >/dev/null 2>&1 || aws iam create-role --role-name "$ROLE" \
    --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"ec2.amazonaws.com"},"Action":"sts:AssumeRole"}]}' \
    --tags "Key=Project,Value=$NAME" >/dev/null
  aws iam put-role-policy --role-name "$ROLE" --policy-name pipeline-access --policy-document "$(json '{
    "Version": "2012-10-17",
    "Statement": [
      {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
       "Resource": [f"arn:aws:s3:::{b}/*" for b in sys.argv[1:3]]},
      # Without ListBucket, HeadObject on a missing upload returns 403 instead of 404.
      {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": [f"arn:aws:s3:::{b}" for b in sys.argv[1:3]]},
      {"Effect": "Allow", "Resource": sys.argv[3], "Action": ["sqs:SendMessage", "sqs:ReceiveMessage",
       "sqs:DeleteMessage", "sqs:ChangeMessageVisibility", "sqs:GetQueueAttributes"]},
      # Workers sweep the dead-letter queue: send healthy jobs back, mark the rest failed.
      {"Effect": "Allow", "Resource": sys.argv[4], "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage",
       "sqs:ChangeMessageVisibility"]}]}' \
    "$UPLOAD_BUCKET" "$RESULTS_BUCKET" "$(queue_arn "$queue_url")" "$dlq_arn")"
  if ! aws iam get-instance-profile --instance-profile-name "$ROLE" >/dev/null 2>&1; then
    aws iam create-instance-profile --instance-profile-name "$ROLE" >/dev/null
    aws iam add-role-to-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE"
  fi

  log "security group (SSH and HTTP from your IP only)"
  local sg vpc ip
  sg=$(sg_id)
  if [ -z "$sg" ]; then
    vpc=$(aws ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
    [ "$vpc" != None ] || die "this region has no default VPC"
    sg=$(aws ec2 create-security-group --group-name "$SG_NAME" --vpc-id "$vpc" \
      --description "$NAME: HTTP and SSH" --query GroupId --output text)
  fi
  ip=$(my_ip)
  allow "$sg" 22 "$ip/32" ssh
  allow "$sg" 80 "$ip/32" web
  echo "  $sg allows $ip"

  log "SSH key pair"
  if aws ec2 describe-key-pairs --key-names "$NAME" >/dev/null 2>&1; then
    [ -f "$KEY_FILE" ] || echo "  warning: key pair $NAME exists but $KEY_FILE is missing, so SSH will not work"
  else
    [ ! -e "$KEY_FILE" ] || die "$KEY_FILE already exists; move it or set KEY_FILE"
    mkdir -p "$(dirname "$KEY_FILE")"
    (umask 077; aws ec2 create-key-pair --key-name "$NAME" --key-type ed25519 \
      --query KeyMaterial --output text > "$KEY_FILE")
    echo "  saved $KEY_FILE"
  fi

  log "EC2 instance"
  local id
  id=$(instance_id)
  if [ -z "$id" ]; then
    local ami ud tries=0
    # Latest Ubuntu 24.04 (x86_64) image, unless AMI_ID is set.
    ami=${AMI_ID:-$(aws ssm get-parameter --query Parameter.Value --output text \
      --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id)}
    pick_instance_type
    ud=$(mktemp); user_data "$queue_url" "$dlq_url" > "$ud"
    # CPU credits in standard mode: once the burst budget is spent the instance slows down
    # instead of billing for extra CPU (T3 defaults to unlimited, which can charge on the free tier).
    # A new instance profile takes a few seconds to become usable.
    until id=$(aws ec2 run-instances --image-id "$ami" --instance-type "$INSTANCE_TYPE" \
        --key-name "$NAME" --security-group-ids "$sg" --iam-instance-profile "Name=$ROLE" \
        --metadata-options HttpTokens=required,HttpPutResponseHopLimit=2,HttpEndpoint=enabled \
        --credit-specification CpuCredits=standard \
        --instance-initiated-shutdown-behavior stop \
        --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=20,VolumeType=gp3,DeleteOnTermination=true}' \
        --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$NAME},{Key=Project,Value=$NAME}]" \
                             "ResourceType=volume,Tags=[{Key=Project,Value=$NAME}]" \
        --user-data "file://$ud" --query 'Instances[0].InstanceId' --output text); do
      tries=$((tries + 1)); [ $tries -lt 8 ] || die "could not launch the instance"
      echo "  waiting for the instance profile..."; sleep 5
    done
    rm -f "$ud"
    echo "  launched $id ($INSTANCE_TYPE)"
  else
    echo "  $id exists ($(instance_field "$id" State.Name))"
  fi
  # The hop limit of 2 above lets containers reach the metadata service for role credentials.
  aws ec2 wait instance-running --instance-ids "$id"
  ip=$(instance_field "$id" PublicIpAddress)

  log "S3 CORS for the app's address"
  set_cors "http://$ip"

  log "waiting for the app (the first boot builds the images, about 5-10 minutes)"
  local i
  for i in $(seq 1 90); do
    if curl -fsS -m 3 "http://$ip/api/health" >/dev/null 2>&1; then
      log "ready: http://$ip (it turns itself off $AUTO_STOP_HOURS hours after each start)"
      return
    fi
    sleep 10
  done
  die "the app did not come up; check /var/log/pipeline-setup.log with: $0 ssh"
}

cmd_status() {
  local id ip
  id=$(instance_id)
  if [ -n "$id" ]; then
    ip=$(instance_field "$id" PublicIpAddress)
    echo "instance  $id $(instance_field "$id" State.Name) $(instance_field "$id" InstanceType)"
    [ "$ip" = None ] || echo "app       http://$ip"
  else
    echo "instance  none"
  fi
  local q url waiting inflight
  for q in "$QUEUE" "$DLQ"; do
    url=$(queue_url "$q")
    [ -n "$url" ] || { echo "queue     $q: none"; continue; }
    read -r waiting inflight < <(aws sqs get-queue-attributes --queue-url "$url" \
      --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
      --query '[Attributes.ApproximateNumberOfMessages, Attributes.ApproximateNumberOfMessagesNotVisible]' \
      --output text)
    echo "queue     $q: $waiting waiting, $inflight in flight"
  done
  local b
  for b in "$UPLOAD_BUCKET" "$RESULTS_BUCKET"; do
    if aws s3api head-bucket --bucket "$b" >/dev/null 2>&1; then echo "bucket    $b"; else echo "bucket    $b: none"; fi
  done
}

cmd_deploy() {
  local ref=${1:-$DEPLOY_REF}
  log "deploying $ref"
  ssh_ "set -e; cd $APP_DIR; git fetch -q origin
        git checkout -q --detach origin/$ref 2>/dev/null || git checkout -q --detach $ref
        git log -1 --format='  at %h %s'
        $COMPOSE up -d --build --remove-orphans"
  log "deployed: http://$(public_ip)"
}

cmd_public() {
  local sg; sg=$(sg_id); [ -n "$sg" ] || die "no security group (run: $0 up)"
  case ${1:-} in
    on)  allow "$sg" 80 0.0.0.0/0 web-public; log "the web UI is open to anyone at http://$(public_ip)" ;;
    off) revoke "$sg" 80 0.0.0.0/0; log "the web UI is limited to your IP again" ;;
    *)   die "usage: $0 public on|off" ;;
  esac
}

cmd_stop() {
  local id; id=$(instance_id); [ -n "$id" ] || die "no instance"
  aws ec2 stop-instances --instance-ids "$id" >/dev/null
  aws ec2 wait instance-stopped --instance-ids "$id"
  log "stopped. The disk is kept (about \$1.60/month for 20 GB outside the free tier)."
}

# Standard mode caps the instance at its baseline (10% per vCPU on t3.micro) once its CPU
# credits run out, and a new instance starts with none. Unlimited lets it burst past that,
# billed per vCPU-hour above baseline (taken from credits on the AWS Free plan).
cmd_cpu() {
  local mode=${1:-} id
  [[ $mode == standard || $mode == unlimited ]] || die "usage: $0 cpu standard|unlimited"
  id=$(instance_id); [ -n "$id" ] || die "no instance"
  aws ec2 modify-instance-credit-specification \
    --instance-credit-specifications "InstanceId=$id,CpuCredits=$mode" >/dev/null
  log "CPU credits: $mode"
}

cmd_start() {
  local hours=${1:-$AUTO_STOP_HOURS} id ip state sg i
  [[ $hours =~ ^([1-9]|1[0-9]|2[0-4])$ ]] || die "usage: $0 start [hours, 1 to 24]"
  id=$(instance_id); [ -n "$id" ] || die "no instance (run: $0 up)"
  sg=$(sg_id)
  allow "$sg" 22 "$(my_ip)/32" ssh
  allow "$sg" 80 "$(my_ip)/32" web
  state=$(instance_field "$id" State.Name)
  if [ "$state" = running ]; then
    ssh_ "sudo shutdown -h +$((hours * 60))" >/dev/null 2>&1 \
      || die "already running, but the timer could not be reset (no SSH connection), so the earlier one still applies"
    log "already running: http://$(public_ip). It will turn itself off in $hours hour(s)"
    return
  fi
  [ "$state" = stopped ] || aws ec2 wait instance-stopped --instance-ids "$id"
  set_boot_timer "$id" $((hours * 60))
  aws ec2 start-instances --instance-ids "$id" >/dev/null
  aws ec2 wait instance-running --instance-ids "$id"
  # A stopped instance gets a new public IP when it starts.
  ip=$(instance_field "$id" PublicIpAddress)
  set_cors "http://$ip"
  log "started: http://$ip. It will turn itself off in $hours hour(s)"
  for i in $(seq 1 24); do
    if curl -fsS -m 5 "http://$ip/api/health" >/dev/null 2>&1; then log "ready"; return; fi
    sleep 5
  done
  echo "  warning: it is running, but this computer cannot reach it. Some work, school and VPN networks"
  echo "  keep changing your address, and only one address is allowed. Try another network, then run start again."
}

cmd_down() {
  if [ "${FORCE:-}" != 1 ]; then
    printf 'This permanently deletes the %s instance, buckets (and every image in them), queues,\nIAM role, security group and key pair. Type %s to continue: ' "$NAME" "$NAME"
    local answer; read -r answer; [ "$answer" = "$NAME" ] || die "cancelled"
  fi
  local id sg url b
  id=$(instance_id)
  if [ -n "$id" ]; then
    log "terminating $id"
    aws ec2 terminate-instances --instance-ids "$id" >/dev/null
    aws ec2 wait instance-terminated --instance-ids "$id"
  fi
  sg=$(sg_id)
  [ -z "$sg" ] || { log "deleting security group $sg"; aws ec2 delete-security-group --group-id "$sg"; }
  if aws ec2 describe-key-pairs --key-names "$NAME" >/dev/null 2>&1; then
    log "deleting key pair $NAME"
    aws ec2 delete-key-pair --key-name "$NAME" >/dev/null
    rm -f "$KEY_FILE"
  fi
  if aws iam get-instance-profile --instance-profile-name "$ROLE" >/dev/null 2>&1; then
    log "deleting instance profile and role $ROLE"
    aws iam remove-role-from-instance-profile --instance-profile-name "$ROLE" --role-name "$ROLE" 2>/dev/null || true
    aws iam delete-instance-profile --instance-profile-name "$ROLE"
  fi
  if aws iam get-role --role-name "$ROLE" >/dev/null 2>&1; then
    aws iam delete-role-policy --role-name "$ROLE" --policy-name pipeline-access 2>/dev/null || true
    aws iam delete-role --role-name "$ROLE"
  fi
  for b in "$UPLOAD_BUCKET" "$RESULTS_BUCKET"; do
    if aws s3api head-bucket --bucket "$b" >/dev/null 2>&1; then
      log "emptying and deleting bucket $b"
      aws s3 rm "s3://$b" --recursive --quiet
      aws s3api delete-bucket --bucket "$b"
    fi
  done
  for q in "$QUEUE" "$DLQ"; do
    url=$(queue_url "$q")
    [ -z "$url" ] || { log "deleting queue $q"; aws sqs delete-queue --queue-url "$url"; }
  done
  log "done. Left in place: the $BUDGET budget (free). Check for leftovers with: $0 status"
}

cmd=${1:-}; shift || true
case $cmd in
  budget|up|status|deploy|public|stop|start|cpu|down) "cmd_$cmd" "$@" ;;
  ssh) ssh_ "$@" ;;
  *) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
