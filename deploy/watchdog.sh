#!/bin/bash
# Telegram alert when an edgelab bot is down or crash-looping. Run every 10 minutes by cron:
#   (crontab -l 2>/dev/null; echo "*/10 * * * * /home/ubuntu/edgelab/deploy/watchdog.sh") | crontab -
# Watches every bot listed below that is enabled on this machine. One alert when trouble starts,
# a reminder every 6 hours while it lasts, one message on recovery.
SERVICES="edgelab edgelab-eurbtc"
ENV=/home/ubuntu/edgelab/.env
TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV" | cut -d= -f2- | tr -d '"'"'")
CHAT=$(grep -E '^TELEGRAM_CHAT_ID=' "$ENV" | cut -d= -f2- | tr -d '"'"'")
[ -n "$TOKEN" ] && [ -n "$CHAT" ] || exit 0

send() {
  curl -s -m 20 -X POST "https://api.telegram.org/bot${TOKEN}/sendMessage" \
       --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=$1" >/dev/null
}

mem=$(free -m | awk '/^Mem:/ {print $7}')
now=$(date +%s)
for svc in $SERVICES; do
  [ "$(systemctl is-enabled "$svc" 2>/dev/null)" = "enabled" ] || continue
  state=/home/ubuntu/edgelab/.watchdog_state_$svc
  starts=$(journalctl -u "$svc" --since "-15 min" --no-pager -q 2>/dev/null | grep -c "Started ")
  active=$(systemctl is-active "$svc")
  problem=""
  [ "$active" != "active" ] && problem="${svc} is ${active}"
  [ "$starts" -ge 3 ] && problem="${svc} restarted ${starts} times in 15 minutes (crash loop)"
  last=$(cat "$state" 2>/dev/null || echo 0)
  if [ -n "$problem" ]; then
    if [ "$last" = 0 ] || [ $((now - last)) -ge 21600 ]; then
      send "🚨 edgelab watchdog: ${problem}. Free memory ${mem} MB. Check: journalctl -u ${svc} -n 50 --no-pager"
      echo "$now" > "$state"
    fi
  elif [ "$last" != 0 ]; then
    send "✅ edgelab watchdog: ${svc} is running normally again."
    echo 0 > "$state"
  fi
done
