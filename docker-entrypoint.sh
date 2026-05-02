#!/bin/sh
set -eu

if [ -z "${MAIL_TRIAGE_APP_CONFIG:-}" ]; then
  echo "MAIL_TRIAGE_APP_CONFIG is not set." >&2
  exit 1
fi

if [ ! -f "${MAIL_TRIAGE_APP_CONFIG}" ]; then
  echo "Runtime config was not found at ${MAIL_TRIAGE_APP_CONFIG}. Run Sync-MailTriageDockerConfig.ps1 first." >&2
  exit 1
fi

exec "$@"