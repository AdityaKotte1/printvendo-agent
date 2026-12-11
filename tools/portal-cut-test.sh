#!/bin/bash
# Cut this kiosk off the hostel's FortiGate on purpose and see whether the
# portal keeper logs it back in -- with nobody at the kiosk.
#
#   sudo bash tools/portal-cut-test.sh      starts the test and returns at once
#   cat /root/portal-cut-test.log           read it after reconnecting
#
# Logging out also cuts SSH (Tailscale needs the internet), so the test runs
# detached under systemd and writes everything to the log. Expect SSH to drop
# for 20-60 seconds; reconnect after about 4 minutes to be safe.
#
# Safety: it logs out only when it finds this kiosk's own FortiGate session
# token, and only when the internet is working. If the keeper has not logged
# back in after 3 minutes, it restarts the keeper once, and then tries one
# login of its own, written separately from the keeper's, so a failed test does
# not leave the kiosk offline until somebody visits.

set -u
LOG=/root/portal-cut-test.log
PY=/opt/printvendo/venv/bin/python

if [ "${1:-}" != "--detached" ]; then
  if [ "$(id -u)" != 0 ]; then echo "Run it with sudo."; exit 1; fi
  systemd-run --quiet --collect --unit="portal-cut-test-$(date +%s)" \
    /bin/bash "$(readlink -f "$0")" --detached
  echo "Test started. SSH will drop in a few seconds if the logout works."
  echo "Reconnect in about 4 minutes and run:  cat $LOG"
  exit 0
fi

exec >"$LOG" 2>&1
say() { echo "$(date '+%H:%M:%S') $*"; }
online() {
  [ "$(curl -s -o /dev/null -m 6 -w '%{http_code}' \
      http://connectivitycheck.gstatic.com/generate_204)" = 204 ]
}
STARTED=$(date '+%Y-%m-%d %H:%M:%S')

say "portal cut test"
if ! online; then say "The internet is not working right now; not logging out. Nothing done."; exit 0; fi

# This session's token: the keeper's own keepalive if it logged in itself,
# otherwise the newest FortiGate keepalive page Firefox has visited.
TOKENS=$($PY - <<'EOF'
import glob, json, os, shutil, sqlite3, tempfile
found = []
try:
    url = json.load(open("/var/lib/printvendo-portal/state.json")).get("keepalive_url", "")
    if "/keepalive?" in url:
        found.append((float("inf"), url))
except (OSError, ValueError):
    pass
for path in glob.glob("/home/*/snap/firefox/common/.mozilla/firefox/*/places.sqlite") + \
        glob.glob("/home/*/.mozilla/firefox/*/places.sqlite"):
    copy = os.path.join(tempfile.mkdtemp(), "places.sqlite")
    shutil.copy(path, copy)
    if os.path.exists(path + "-wal"):
        shutil.copy(path + "-wal", copy + "-wal")
    rows = sqlite3.connect(copy).execute(
        "select last_visit_date, url from moz_places where url like '%:1003/keepalive?%' "
        "order by last_visit_date desc limit 1")
    found += [(when or 0, url) for when, url in rows]
for _, url in sorted(found, reverse=True)[:2]:
    print(url.replace("/keepalive?", "/logout?"))
EOF
)
if [ -z "$TOKENS" ]; then
  say "Found no FortiGate session token on this machine, so I cannot log it out. Nothing done."
  exit 0
fi

for url in $TOKENS; do
  say "logging out: ${url%%\?*}?<token>"
  curl -sk -o /dev/null -m 8 "$url"
done
sleep 5
if online; then
  say "The internet still works after the logout, so the token was stale. Nothing was tested."
  exit 0
fi
CUT=$(date +%s)
say "CUT: the kiosk is logged out. Watching for the keeper to log back in (3 min)..."

back=""
for _ in $(seq 1 18); do
  sleep 10
  if online; then back=$(( $(date +%s) - CUT )); break; fi
done

if [ -n "$back" ]; then
  say "PASS: the internet came back ${back} s after the cut."
else
  say "FAIL: still cut off after 3 minutes. Restarting the keeper once..."
  systemctl restart printvendo-portal
  for _ in $(seq 1 9); do sleep 10; if online; then back=restart; break; fi; done
  if [ -n "$back" ]; then
    say "Back online after the restart."
  else
    say "Still cut off. Trying one login of this script's own..."
    $PY - <<'EOF'
import re, ssl, urllib.parse, urllib.request
from agent.portal.safety import may_receive_login
from agent.portal.settings import ENV_PATH, load_settings
s = load_settings(ENV_PATH)
# The hostel's portal has a self-signed certificate; the password still goes
# only to a private address (checked below), as in the keeper itself.
insecure = ssl._create_unverified_context()
web = urllib.request.build_opener(urllib.request.HTTPSHandler(context=insecure))
first = web.open("http://connectivitycheck.gstatic.com/generate_204", timeout=10)
page, where = first.read().decode("latin-1"), first.geturl()
if "/fgtauth" in where:
    target, login = where, page  # a real redirect, already followed
else:
    match = re.search(r"https?://[^\"']+/fgtauth\?[0-9A-Za-z]+", page)
    if not match:
        print("no FortiGate redirect on the blocked page; first 300 characters:", page[:300])
        raise SystemExit
    target = match.group(0)
    login = web.open(target, timeout=10).read().decode("latin-1")
base = target.split("/fgtauth")[0]
if not may_receive_login(base + "/"):
    print("refusing: the login page is not on a private address:", base)
    raise SystemExit
fields = dict(re.findall(r'name="(magic|4Tredir)"\s+value="([^"]*)"', login))
fields.update(username=s.username, password=s.password)
answer = web.open(base + "/", urllib.parse.urlencode(fields).encode(), timeout=15)
print("fallback login sent; the portal answered", answer.status)
EOF
    sleep 10
    if online; then say "Back online through the fallback login."; else say "STILL OFFLINE. Somebody needs to log in at the kiosk."; fi
  fi
fi

echo
say "What the keeper said since the test started:"
journalctl -u printvendo-portal --since "$STARTED" --no-pager | grep -v "HTTP Request"
echo
say "The keeper's record of the last login page:"
head -60 /var/lib/printvendo-portal/last-portal.txt
