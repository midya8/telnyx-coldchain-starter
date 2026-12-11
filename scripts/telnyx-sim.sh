#!/usr/bin/env bash
# Telnyx Wireless API helper for the SIM side of things. Reads TELNYX_API_KEY from the
# environment (e.g. `bws run -- scripts/telnyx-sim.sh status <id>`). Needs curl and jq.
#
#   list                              SIMs on the account: id, ICCID, status, group
#   status    <sim_card_id>           status, data session, usage vs limit, IMEI (device health != SIM health)
#   sessions  <sim_card_id>           recent connectivity sessions: RAT, cell, start/stop
#   group-create <name> <limit MB>    SIM card group with a data limit (a runaway device can't burn credit)
#   group-assign <sim_card_id> <group_id>
#   enable    <sim_card_id>
#   standby   <sim_card_id>           suspend data (use it to demo the "SIM blocked" diagnosis)
#   esim-buy                          buy one eSIM (needs an account level above Trial)
#   esim-code <sim_card_id>           the eSIM's activation code (LPA:1$...), single use, for its QR code
set -euo pipefail

case "${1:-help}" in help|-h|--help) sed -n '2,13p' "$0"; exit 0 ;; esac
: "${TELNYX_API_KEY:?TELNYX_API_KEY is not set}"
API="${TELNYX_API_BASE:-https://api.telnyx.com/v2}"
req() { curl -fsS -H "Authorization: Bearer $TELNYX_API_KEY" -H "Content-Type: application/json" "$@"; }

cmd="${1:-help}"; shift || true
case "$cmd" in
  list)
    req "$API/sim_cards?page%5Bsize%5D=50" |
      jq -r '.data[] | [.id, .iccid, .status.value, (.sim_card_group_id // "-"), (.type // "-")] | @tsv' ;;
  status)
    req "$API/sim_cards/${1:?sim_card_id}" | jq '.data | {status: .status.value, reason: .status.reason,
      live_data_session, consumed: .current_billing_period_consumed_data, data_limit, current_imei,
      network: ((.current_mcc // "?") + "-" + (.current_mnc // "?")), sim_card_group_id, type,
      esim: .esim_installation_status}' ;;
  sessions)
    req "$API/sim_cards/${1:?sim_card_id}/wireless_connectivity_logs?page%5Bsize%5D=10" |
      jq -r '.data[] | [.start_time, .stop_time, .last_seen, .radio_access_technology,
        ((.mobile_country_code // "?") + "-" + (.mobile_network_code // "?")), .cell_id, .apn, .log_type, .state] | @tsv' ;;
  group-create)
    req -X POST "$API/sim_card_groups" -d "$(jq -n --arg n "${1:?name}" --arg mb "${2:?limit MB}" \
      '{name: $n, data_limit: {amount: $mb, unit: "MB"}}')" | jq '.data | {id, name, data_limit}' ;;
  group-assign)
    req -X PATCH "$API/sim_cards/${1:?sim_card_id}" -d "$(jq -n --arg g "${2:?group_id}" '{sim_card_group_id: $g}')" |
      jq '.data | {id, sim_card_group_id, status: .status.value}' ;;
  enable)  req -X POST "$API/sim_cards/${1:?sim_card_id}/actions/enable" | jq '.data | {action_type, status}' ;;
  standby) req -X POST "$API/sim_cards/${1:?sim_card_id}/actions/set_standby" | jq '.data | {action_type, status}' ;;
  esim-buy)
    req -X POST "$API/actions/purchase/esims" -d '{"amount": 1}' |
      jq '.data[] | {id, iccid, type, status: .status.value, sim_card_group_id}' ;;
  esim-code)
    code="$(req "$API/sim_cards/${1:?sim_card_id}/activation_code" | jq -r '.data.activation_code')"
    echo "$code"
    echo "QR code: uvx segno --scale 10 -o esim.png '$code'   (scan it with the phone's camera, then delete esim.png)" >&2 ;;
  *) sed -n '2,13p' "$0" ;;
esac
