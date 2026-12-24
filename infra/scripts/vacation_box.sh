#!/usr/bin/env bash
# Tienda de vacaciones: apaga (y vuelve a prender) por SSM los servicios de la
# caja que no hacen falta mientras nadie vende (2026-12-24).
#
#   infra/scripts/vacation_box.sh apagar    # quedan panel, aviso y LLM
#   infra/scripts/vacation_box.sh prender   # al volver, antes de abrir
#   infra/scripts/vacation_box.sh estado    # qué está corriendo
#
# Un Backend deploy los prende todos otra vez (`docker compose up -d`): si hay
# uno durante las vacaciones, repite `apagar`. La caja: BOT_INSTANCE_ID, o la de
# app del tenant por su tag Name. Pide credenciales de AWS con
# ec2:DescribeInstances y ssm:SendCommand.
set -euo pipefail

REGION="${AWS_REGION:-us-east-1}"
# Todo menos api + caddy (panel y webhook), worker-chats-sales (el aviso) y
# litellm (el worker de ventas lo necesita el día que se vuelve a vender).
SERVICES="worker-catalog-sync worker-chats-remarketing worker-reengagement-cycle worker-order-sentinel-cycle worker-chats-sales_eval worker-chats-post_sale_return worker-eta-eta worker-orders-reconcile worker-marketing-campaigns worker-reviews-requests"

[ $# -eq 1 ] || { sed -n '2,12p' "$0" >&2; exit 2; }
case "$1" in
  apagar) action="stop $SERVICES" ;;
  prender) action="start $SERVICES" ;;
  estado) action="ps --all --format '{{.Service}} {{.State}}'" ;;
  *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac

INSTANCE="${BOT_INSTANCE_ID:-}"
if [ -z "$INSTANCE" ]; then
  INSTANCE="$(aws ec2 describe-instances --region "$REGION" \
    --filters "Name=tag:Name,Values=agencyhubara-hubara-app" "Name=instance-state-name,Values=running" \
    --query 'Reservations[0].Instances[0].InstanceId' --output text)"
fi
if [[ ! "$INSTANCE" =~ ^i-[0-9a-f]+$ ]]; then
  echo "no encontré la caja de app prendida; pasa BOT_INSTANCE_ID=i-…" >&2
  exit 3
fi

params="$(python3 -c 'import json, sys; print(json.dumps({"commands": [sys.argv[1]]}))' "cd /opt/hubara && docker compose $action")"
id="$(aws ssm send-command --region "$REGION" --instance-ids "$INSTANCE" \
  --document-name AWS-RunShellScript --comment "vacation_box $1" \
  --parameters "$params" --query Command.CommandId --output text)"

status="Pending"
for _ in $(seq 1 60); do
  status="$(aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" \
    --query Status --output text 2>/dev/null || echo Pending)"
  case "$status" in Success | Failed | Cancelled | TimedOut) break ;; esac
  sleep 2
done

aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" \
  --query StandardOutputContent --output text
aws ssm get-command-invocation --region "$REGION" --command-id "$id" --instance-id "$INSTANCE" \
  --query StandardErrorContent --output text >&2

[ "$status" = "Success" ]
