#!/usr/bin/env bash
# Prepare exactly ONE archive scheduler. Existing GitHub cron remains active.
# Run as project administrator only after the lease-protected image is deployed.
set -euo pipefail
PROJECT_ID="chwijae-summary"
REGION="asia-northeast3"
JOB_NAME="chwijae-daily-archive"
NAME="chwijae-archive-half-hourly"
SA="chwijae-scheduler-invoker@${PROJECT_ID}.iam.gserviceaccount.com"
URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB_NAME}:run"
G=(--project="${PROJECT_ID}" --location="${REGION}")
if [[ "${1:-}" != "--writer-lease-verified" || "${2:-}" != "--billing-account-has-free-slot" ]]; then
  echo "Verify the deployed archive image and free slot across the billing account before staging." >&2
  exit 1
fi
gcloud iam service-accounts describe "${SA}" --project="${PROJECT_ID}" >/dev/null
gcloud run jobs describe "${JOB_NAME}" --project="${PROJECT_ID}" --region="${REGION}" --format='value(metadata.name)'
# Count paused jobs too. Abort if a different job occupies the third slot.
jobs="$(gcloud scheduler jobs list "${G[@]}" --format='value(name)')"
count=0
exists=false
while IFS= read -r job; do
  [[ -z "${job}" ]] && continue
  count=$((count+1))
  case "${job##*/}" in
    chwijae-collector-half-hourly|chwijae-classifier-hourly) ;;
    "${NAME}") exists=true ;;
    *) echo "Unexpected existing scheduler: ${job}; no changes made." >&2; exit 1 ;;
  esac
done <<< "${jobs}"
if { [[ "${exists}" == false ]] && (( count != 2 )); } ||
   { [[ "${exists}" == true ]] && (( count != 3 )); }; then
  echo "Unexpected scheduler count: ${count}; no changes made." >&2; exit 1
fi
if [[ "${exists}" == true ]]; then
  state="$(gcloud scheduler jobs describe "${NAME}" "${G[@]}" --format='value(state)')"
  if [[ "${state}" != "PAUSED" ]]; then
    echo "Existing schedule is not paused; no changes made." >&2; exit 1
  fi
fi
# Argument overrides preserve the existing default full-mode/manual job.
# Grant this role on the archive job only, never project-wide.
gcloud run jobs add-iam-policy-binding "${JOB_NAME}" \
  --project="${PROJECT_ID}" --region="${REGION}" \
  --member="serviceAccount:${SA}" --role="roles/run.jobsExecutorWithOverrides" --quiet
body='{"overrides":{"containerOverrides":[{"args":["--mode","logs","--days","2","--scheduled"]}]}}'
common=("${G[@]}" --time-zone="Asia/Seoul" --uri="${URI}"
  --http-method=POST --oauth-service-account-email="${SA}"
  --oauth-token-scope="https://www.googleapis.com/auth/cloud-platform"
  --message-body="${body}"
  --attempt-deadline=120s --max-retry-attempts=0 --quiet)
if [[ "${exists}" == false ]]; then
  if [[ "$(TZ=Asia/Seoul date +%m-%d)" == "02-29" ]]; then
    echo "Do not stage on leap day." >&2; exit 1
  fi
  gcloud scheduler jobs create http "${NAME}" "${common[@]}" --headers="Content-Type=application/json" --schedule="0 0 29 2 *"
  gcloud scheduler jobs pause "${NAME}" "${G[@]}" --quiet
fi
gcloud scheduler jobs update http "${NAME}" "${common[@]}" --update-headers="Content-Type=application/json" --schedule="16,46 * * * *"
state="$(gcloud scheduler jobs describe "${NAME}" "${G[@]}" --format='value(state)')"
if [[ "${state}" != "PAUSED" ]]; then
  gcloud scheduler jobs pause "${NAME}" "${G[@]}" --quiet
fi
gcloud scheduler jobs list "${G[@]}" --format='table(name,schedule,timeZone,state)'
echo "One archive scheduler staged PAUSED. Keep GitHub cron active until cutover."
