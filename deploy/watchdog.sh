#!/bin/bash
# Telegram alert when the edgelab bot is down or crash-looping. Run every 10 minutes by cron:
#   (crontab -l 2>/dev/null; echo "*/10 * * * * /home/ubuntu/edgelab/deploy/watchdog.sh") | crontab -
# Sends one alert when trouble starts, a reminder every 6 hours while it lasts, and one message on recovery.
ENV=/home/ubuntu/edgelab/.env
STATE=/home/ubuntu/edgelab/.watchdog_state
TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV" | cut -d= -f2- | tr -d '"'"'")
CHAT=$(grep -E '^TELEGRAM_CHAT_ID=' "$ENV" | cut -d= -f2- | tr -d '"'"'")
[ -n "$TOKEN" ] && [ -n "$CHAT" ] || exit 0

send() {
  curl -s -m 20 -X POST "https://api.telegram.org/bot${TOKEN}/sendMessage" \
       --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=$1" >/dev/null
}

starts=$(journalctl -u edgelab --since "-15 min" --no-pager -q 2>/dev/null | grep -c "Started edgelab.service")
active=$(systemctl is-active edgelab)
mem=$(free -m | awk '/^Mem:/ {print $7}')
problem=""
[ "$active" != "active" ] && problem="the edgelab service is ${active}"
[ "$starts" -ge 3 ] && problem="the bot restarted ${starts} times in 15 minutes (crash loop)"

now=$(date +%s)
last=$(cat "$STATE" 2>/dev/null || echo 0)
if [ -n "$problem" ]; then
  if [ "$last" = 0 ] || [ $((now - last)) -ge 21600 ]; then
    send "🚨 edgelab watchdog: ${problem}. Free memory ${mem} MB. Check: journalctl -u edgelab -n 50 --no-pager"
    echo "$now" > "$STATE"
  fi
elif [ "$last" != 0 ]; then
  send "✅ edgelab watchdog: the bot is running normally again."
  echo 0 > "$STATE"
fi
