#!/bin/bash
# ReguRadar India: paste all of this into Oracle's "Initialization script" box when you create the
# server (Show advanced options > Management > Paste cloud-init script). No SSH needed.
#
# 1. Between the quotes on the RR_ADMIN_PASSWORD line, type your own admin password:
#    12+ characters, upper and lower case letters and a number, no ' character.
#    Change it in the app (Account page) after you first sign in.
# 2. Optional: put your Anthropic API key between the quotes on the last export line to switch on Ask.
#
# Setup takes about 10 minutes after the server starts. The app is then at
#   https://reguradar.<public IP with dashes>.sslip.io   e.g. https://reguradar.140-238-1-2.sslip.io
export RR_ADMIN_EMAIL='raveendrareddyvallapureddy@gmail.com'
export RR_ADMIN_PASSWORD='TYPE-YOUR-PASSWORD-HERE'
export RR_ANTHROPIC_API_KEY=''
curl -fsSL --retry 10 --retry-all-errors -o /root/reguradar-setup.sh \
  https://raw.githubusercontent.com/raveendrareddyvallapureddy-bit/Product-Portfolio/main/deploy/oracle/setup.sh
bash /root/reguradar-setup.sh >/var/log/reguradar-setup.log 2>&1
