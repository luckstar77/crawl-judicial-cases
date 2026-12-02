#!/usr/bin/env bash
# 部署司法院 API 轉送函式（AWS 台北 ap-east-2）。可重複執行：建立或更新函式、執行角色、暫存 bucket，
# 以及主機用來呼叫函式的角色。用途與主機端的設定見 README「主機不在台灣時」。
#   scripts/deploy-judicial-proxy.sh
set -euo pipefail
export AWS_PAGER=""

R=ap-east-2
FN=judicial-proxy
LAMBDA_ROLE=judicial-proxy-lambda-role
INVOKER_ROLE=judicial-proxy-invoker
LOG_RETENTION_DAYS=30
TIMEOUT_SECONDS=300
MEMORY_MB=256
ROLE_RETRIES=20

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET=judicial-proxy-$ACCOUNT-$R
LOG_GROUP=/aws/lambda/$FN
SRC=$(cd "$(dirname "$0")/../proxy-lambda" && pwd)
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT

trust_policy() {
  echo "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"$1\"},\"Action\":\"sts:AssumeRole\"}]}"
}

ensure_role() {
  local role=$1 service=$2
  if ! aws iam get-role --role-name "$role" >/dev/null 2>&1; then
    aws iam create-role --role-name "$role" --assume-role-policy-document "$(trust_policy "$service")" --query Role.Arn --output text
  fi
  aws iam update-assume-role-policy --role-name "$role" --policy-document "$(trust_policy "$service")"
}

# 1. 暫存 bucket：不公開、只接受 https，物件與未完成的分段上傳隔天刪除
if ! aws s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
  aws s3api create-bucket --region $R --bucket "$BUCKET" --create-bucket-configuration "LocationConstraint=$R" --query Location --output text
fi
aws s3api put-public-access-block --region $R --bucket "$BUCKET" \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-policy --region $R --bucket "$BUCKET" --policy "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Sid\":\"DenyInsecureTransport\",\"Effect\":\"Deny\",\"Principal\":\"*\",\"Action\":\"s3:*\",\"Resource\":[\"arn:aws:s3:::$BUCKET\",\"arn:aws:s3:::$BUCKET/*\"],\"Condition\":{\"Bool\":{\"aws:SecureTransport\":\"false\"}}}]}"
aws s3api put-bucket-lifecycle-configuration --region $R --bucket "$BUCKET" \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-downloads","Status":"Enabled","Filter":{"Prefix":""},"Expiration":{"Days":1},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":1}}]}' >/dev/null
echo "bucket: $BUCKET"

# 2. Lambda 執行角色：只能寫自己的日誌、讀寫暫存 bucket 的 downloads/（限本帳號的 bucket，名稱被別人搶註也寫不進去）
ensure_role $LAMBDA_ROLE lambda.amazonaws.com
aws iam put-role-policy --role-name $LAMBDA_ROLE --policy-name judicial-proxy --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[
  {\"Effect\":\"Allow\",\"Action\":[\"logs:CreateLogStream\",\"logs:PutLogEvents\"],\"Resource\":\"arn:aws:logs:$R:$ACCOUNT:log-group:$LOG_GROUP:*\"},
  {\"Effect\":\"Allow\",\"Action\":[\"s3:PutObject\",\"s3:GetObject\",\"s3:AbortMultipartUpload\"],\"Resource\":\"arn:aws:s3:::$BUCKET/downloads/*\",
   \"Condition\":{\"StringEquals\":{\"s3:ResourceAccount\":\"$ACCOUNT\"}}}]}"
LAMBDA_ROLE_ARN=arn:aws:iam::$ACCOUNT:role/$LAMBDA_ROLE

# 3. 日誌保留 30 天（函式的角色沒有建立 log group 的權限，所以先建好）
aws logs create-log-group --region $R --log-group-name $LOG_GROUP 2>/dev/null || true
aws logs put-retention-policy --region $R --log-group-name $LOG_GROUP --retention-in-days $LOG_RETENTION_DAYS

# 4. 打包（不含測試）並建立或更新函式
(cd "$SRC" && zip -q "$BUILD/$FN.zip" lambda_function.py)
ENVIRONMENT="Variables={PROXY_BUCKET=$BUCKET}"
if aws lambda get-function --region $R --function-name $FN >/dev/null 2>&1; then
  aws lambda update-function-code --region $R --function-name $FN --zip-file "fileb://$BUILD/$FN.zip" --query LastUpdateStatus --output text
  aws lambda wait function-updated-v2 --region $R --function-name $FN
  aws lambda update-function-configuration --region $R --function-name $FN --role "$LAMBDA_ROLE_ARN" \
    --timeout $TIMEOUT_SECONDS --memory-size $MEMORY_MB --environment "$ENVIRONMENT" --query LastUpdateStatus --output text
else
  # 新建的 IAM 角色要幾秒才能被 Lambda 使用
  for attempt in $(seq 1 $ROLE_RETRIES); do
    if out=$(aws lambda create-function --region $R --function-name $FN --runtime python3.12 --handler lambda_function.lambda_handler \
      --role "$LAMBDA_ROLE_ARN" --timeout $TIMEOUT_SECONDS --memory-size $MEMORY_MB --architectures x86_64 --environment "$ENVIRONMENT" \
      --zip-file "fileb://$BUILD/$FN.zip" --description "司法院 API 轉送（主機不在台灣時由台北發出請求）" --query State --output text 2>&1); then
      echo "$out"
      break
    fi
    case "$out" in *"cannot be assumed"*) ;; *) echo "$out" >&2; exit 1 ;; esac
    [ "$attempt" -lt $ROLE_RETRIES ] || { echo "$out" >&2; exit 1; }
    sleep 3
  done
fi
aws lambda wait function-active-v2 --region $R --function-name $FN
aws lambda wait function-updated-v2 --region $R --function-name $FN
FN_ARN=$(aws lambda get-function --region $R --function-name $FN --query Configuration.FunctionArn --output text)
echo "function: $FN_ARN"

# 同步工作只用同步呼叫。非同步呼叫不重試、超過 60 秒就丟掉，撤銷主機的權限後才不會還有排隊中的請求繼續執行。
# 這個帳號在台北的同時執行上限是 10（等於最低保留值），所以沒辦法再替這個函式另外設上限。
aws lambda put-function-event-invoke-config --region $R --function-name $FN --maximum-retry-attempts 0 --maximum-event-age-in-seconds 60 \
  --query '[MaximumRetryAttempts,MaximumEventAgeInSeconds]' --output text

# 5. 主機用的角色與執行個體設定檔：只能呼叫這個函式。掛到 EC2 的方式見 README
ensure_role $INVOKER_ROLE ec2.amazonaws.com
aws iam put-role-policy --role-name $INVOKER_ROLE --policy-name invoke-judicial-proxy \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"lambda:InvokeFunction\",\"Resource\":\"$FN_ARN\"}]}"
if ! aws iam get-instance-profile --instance-profile-name $INVOKER_ROLE >/dev/null 2>&1; then
  aws iam create-instance-profile --instance-profile-name $INVOKER_ROLE --query InstanceProfile.Arn --output text
fi
if [ "$(aws iam get-instance-profile --instance-profile-name $INVOKER_ROLE --query 'length(InstanceProfile.Roles)' --output text)" = 0 ]; then
  aws iam add-role-to-instance-profile --instance-profile-name $INVOKER_ROLE --role-name $INVOKER_ROLE
fi
echo "instance profile: $INVOKER_ROLE"

# 不應該有對外網址或資源政策：只有明確回 ResourceNotFoundException 才算通過，其他錯誤一律讓腳本失敗
expect_not_found() {
  local what=$1; shift
  local err
  if err=$("$@" 2>&1 >/dev/null); then echo "$what: PRESENT (unexpected)"; exit 1; fi
  case "$err" in *ResourceNotFoundException*) echo "$what: none" ;; *) echo "$what: cannot verify: $err"; exit 1 ;; esac
}
# 角色只能有這支腳本設定的那一個政策；執行個體設定檔只能放主機用的角色
expect_only_policy() {
  local role=$1 policy=$2 inline attached
  inline=$(aws iam list-role-policies --role-name "$role" --query 'PolicyNames' --output text)
  attached=$(aws iam list-attached-role-policies --role-name "$role" --query 'length(AttachedPolicies)' --output text)
  if [ "$inline" != "$policy" ] || [ "$attached" != 0 ]; then
    echo "$role: 有預期以外的政策（inline: $inline，attached: $attached）"; exit 1
  fi
  echo "$role: only $policy"
}
echo "== check"
expect_only_policy $LAMBDA_ROLE judicial-proxy
expect_only_policy $INVOKER_ROLE invoke-judicial-proxy
profile_roles=$(aws iam get-instance-profile --instance-profile-name $INVOKER_ROLE --query 'InstanceProfile.Roles[].RoleName' --output text)
if [ "$profile_roles" != "$INVOKER_ROLE" ]; then echo "instance profile $INVOKER_ROLE: 放的是別的角色（$profile_roles）"; exit 1; fi
echo "instance profile roles: $profile_roles"
expect_not_found "resource policy" aws lambda get-policy --region $R --function-name $FN
# ap-east-2 目前不提供 Function URL：API 回這段特定訊息時代表這個區域根本建不了網址
if urls=$(aws lambda list-function-url-configs --region $R --function-name $FN --query 'length(FunctionUrlConfigs)' --output text 2>&1); then
  if [ "$urls" != 0 ]; then echo "function url: PRESENT (unexpected)"; exit 1; fi
  echo "function url: none"
else
  case "$urls" in *"Unable to determine service/operation name to be authorized"*) echo "function url: not offered in $R" ;; *) echo "function url: cannot verify: $urls"; exit 1 ;; esac
fi
blocked=$(aws s3api get-public-access-block --region $R --bucket "$BUCKET" \
  --query 'PublicAccessBlockConfiguration.[BlockPublicAcls,IgnorePublicAcls,BlockPublicPolicy,RestrictPublicBuckets]' --output text)
if [ "$blocked" != "True	True	True	True" ]; then echo "bucket public access: NOT fully blocked ($blocked)"; exit 1; fi
echo "bucket public access: blocked"

# 實際轉送一次：允許的網址要成功，不在清單上的網址要被拒絕
invoke() {
  aws lambda invoke --region $R --function-name $FN --cli-binary-format raw-in-base64-out --payload "$1" "$BUILD/out.json" >/dev/null
  python3 -c 'import json, sys; r = json.load(open(sys.argv[1])); print(json.dumps({k: (len(v) if k == "body" else v) for k, v in r.items()}))' "$BUILD/out.json"
}
allowed=$(invoke '{"action":"request","method":"GET","url":"https://opendata.judicial.gov.tw/data/api/rest/categories/051/resources"}')
echo "allowed request: $allowed"
case "$allowed" in *'"ok": true, "status": 200'*) ;; *) echo "轉送失敗"; exit 1 ;; esac
refused=$(invoke '{"action":"request","method":"GET","url":"https://example.com/"}')
echo "refused request: $refused"
case "$refused" in *'"kind": "rejected"'*) ;; *) echo "不在允許清單上的網址沒有被拒絕"; exit 1 ;; esac
