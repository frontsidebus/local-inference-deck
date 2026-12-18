#!/usr/bin/env bash
# Shows how much the exit has sent this month and what that costs (README.md, Cost).
#
#   ./usage.sh [YYYY-MM]          default: the current month (UTC, as AWS bills it)
#
# Run it in this directory, after terraform apply, with your own AWS login. It reads the instance's
# NetworkOut metric from CloudWatch (free, kept for 15 months at one-day resolution) and changes nothing.
# The cost is an estimate: GB sent x USAGE_RATE (default 0.09 USD per GB, the first tier of transfer out
# to the internet in most regions). The account's free allowance is not subtracted, because other
# resources in the account share it. The bill itself is in the AWS console, a day or so behind.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
die() { echo "usage: $*" >&2; exit 1; }

month=${1:-$(date -u +%Y-%m)}
[[ $month =~ ^20[0-9]{2}-(0[1-9]|1[0-2])$ ]] || die "the month must look like 2026-12 (got '$month')"
rate=${USAGE_RATE:-0.09}
[[ $rate =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "USAGE_RATE must be a number (USD per GB)"

id=$(terraform output -raw instance_id) || die "no Terraform output instance_id: run terraform apply first"
[[ $id =~ ^i-[0-9a-f]{8,17}$ ]] || die "unexpected instance id from Terraform"
settings=$(terraform output -raw allow_settings)
[[ $settings =~ (^|\ )region=([a-z]{2}(-[a-z]+)+-[0-9])(\ |$) ]] || die "no region in the Terraform output allow_settings"
region=${BASH_REMATCH[2]}

start=$month-01T00:00:00Z
end=$(date -u -d "$month-01 +1 month" +%Y-%m-%dT00:00:00Z)
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
[[ $start < $now ]] || die "$month has not started yet"
if [[ $end > $now ]]; then last=$now; else last=$end; fi   # CloudWatch has nothing for the future
days_in_month=$(date -u -d "$end -1 day" +%-d)
days_so_far=$(( ($(date -u -d "$last" +%s) - $(date -u -d "$start" +%s) + 86399) / 86400 ))

rows=$(aws cloudwatch get-metric-statistics --region "$region" --namespace AWS/EC2 --metric-name NetworkOut \
    --dimensions "Name=InstanceId,Value=$id" --start-time "$start" --end-time "$last" --period 86400 \
    --statistics Sum --query 'sort_by(Datapoints,&Timestamp)[].[Timestamp,Sum]' --output text) \
    || die "CloudWatch did not answer (aws login, or the region $region?)"
[[ -n $rows && $rows != None ]] || { echo "usage: no traffic recorded for $month"; exit 0; }
# The CLI prints each day's start in the local time zone: put it back in UTC, so a day is the day AWS bills.
rows=$(while read -r ts sum; do printf '%s %s\n' "$(date -u -d "$ts" +%Y-%m-%d)" "$sum"; done <<<"$rows")

echo "The exit's traffic out, $month ($id, $region; days are UTC)"
awk -v rate="$rate" -v dim="$days_in_month" -v dsf="$days_so_far" -v whole="$([[ $last == "$end" ]] && echo 1 || echo 0)" '
    { day = $1; gb = $2 / 1e9; total += gb
      bar = ""; for (i = 0; i < int(gb / 10 + 0.5) && i < 50; i++) bar = bar "#"
      printf "  %s  %8.1f GB  %s\n", day, gb, bar }
    END {
      printf "  %-10s  %8.1f GB   about $%.2f at $%s per GB\n", "total", total, total * rate, rate
      if (!whole && dsf > 0)
          printf "  at this pace the whole month would be %.0f GB, about $%.0f (big downloads skew it)\n",
                 total / dsf * dim, total / dsf * dim * rate
    }' <<<"$rows"
echo "  each # is 10 GB; not counted here: the address and disk (a few dollars a month) and the instance"
