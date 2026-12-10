#!/usr/bin/env bash
# Stage archive schedules only AFTER the archive writer-lease image has deployed.
# Run as project administrator. Do not use to activate production scheduling.
set -euo pipefail
PROJECT_ID="chwijae-summary"
REGION="asia-northeast3"
JOB_NAME="chwijae-daily-archive"
SA="chwijae-scheduler-invoker@${PROJECT_ID}.iam.gserviceaccount.com"
URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB_NAME}:run"
G=(--project="${PROJECT_ID}" --location="${REGION}")
# Require explicit confirmation of validated deployment; no implicit activation.
if [[ "${1:-}" != "--writer-lease-verified" ]]; then
  echo "First verify the deployed archive image contains the tested writer lease." >&2
  exit 1
fi
gcloud iam service-accounts describe "${SA}" --project="${PROJECT_ID}" >/dev/null
gcloud run jobs describe "${JOB_NAME}" --project="${PROJECT_ID}" --region="${REGION}" --format='value(metadata.name)'
gcloud scheduler jobs list "${G[@]}" --format='table(name,schedule,timeZone,state)'
# Refuse to alter an existing active archive schedule.
for name in chwijae-archive-logs chwijae-archive-full; do
  state="$(gcloud scheduler jobs describe "${name}" "${G[@]}" --format='value(state)' 2>/dev/null || true)"
  if [[ -n "${state}" && "${state}" != "PAUSED" ]]; then
    echo "Refusing to modify existing non-paused schedule: ${name} (${state})" >&2
    exit 1
  fi
done
# OAuth invocation with container argument overrides requires this role on
# this archive job only, not on the project or on the collector/classifier.
gcloud run jobs add-iam-policy-binding "${JOB_NAME}" \
  --project="${PROJECT_ID}" --region="${REGION}" \
  --member="serviceAccount:${SA}" --role="roles/run.jobsExecutorWithOverrides" --quiet
stage() {
  local name="$1" cron="$2" mode="$3" days="$4"
  local body
  body="$(printf '{"overrides":{"containerOverrides":[{"args":["--mode","%s","--days","%s","--scheduled"]}]}}' "${mode}" "${days}")"
  local common=("${G[@]}" --time-zone="Asia/Seoul" --uri="${URI}"
    --http-method=POST --oauth-service-account-email="${SA}"
    --oauth-token-scope="https://www.googleapis.com/auth/cloud-platform"
    --headers="Content-Type=application/json" --message-body="${body}"
    --attempt-deadline=120s --max-retry-attempts=0 --quiet)
  if ! gcloud scheduler jobs describe "${name}" "${G[@]}" >/dev/null 2>&1; then
    # Create with a far-future placeholder and immediately pause before
    # installing the real cron; avoid triggering during preparation.
    if [[ "$(TZ=Asia/Seoul date +%m-%d)" == "02-29" ]]; then
      echo "Do not stage on leap day." >&2; exit 1
    fi
    gcloud scheduler jobs create http "${name}" "${common[@]}" --schedule="0 0 29 2 *"
    gcloud scheduler jobs pause "${name}" "${G[@]}" --quiet
  fi
  gcloud scheduler jobs update http "${name}" "${common[@]}" --schedule="${cron}"
  state="$(gcloud scheduler jobs describe "${name}" "${G[@]}" --format='value(state)')"
  if [[ "${state}" != "PAUSED" ]]; then
    gcloud scheduler jobs pause "${name}" "${G[@]}" --quiet
  fi
  gcloud scheduler jobs describe "${name}" "${G[@]}" --format='table(name,schedule,timeZone,state)'
}
stage chwijae-archive-logs "16,46 * * * *" logs 2
stage chwijae-archive-full "13 2 * * *" full 7
echo "Staged PAUSED only. GitHub cron remains active; do not resume until cutover."
