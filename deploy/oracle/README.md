# ReguRadar India on Oracle Cloud (Always Free)

One small Ubuntu server runs the app and Caddy, which gets and renews the HTTPS certificate. There's no monthly hosting cost within Oracle's Always Free limits. Claude answers are billed by Anthropic per use if you add a key.

## 1. Create the Oracle account

Sign up at https://signup.oraclecloud.com. Oracle asks for a card to verify you; it isn't charged unless you upgrade.

**Home region:** choose **India South (Hyderabad)** or **India West (Mumbai)**. The free server can only be created in the home region, and you can't change it later. Mumbai often runs out of free capacity, so Hyderabad is the safer pick.

## 2. Create the server

Menu → **Compute** → **Instances** → **Create instance**.

- **Name:** `reguradar`
- **Image:** Change image → **Canonical Ubuntu 24.04**
- **Shape:** Change shape → **Ampere** → `VM.Standard.A1.Flex`, **1 OCPU, 6 GB memory**. This stays inside the free allowance and leaves room for the other apps later.
- **Networking:** keep the new virtual cloud network and public subnet, with a public IPv4 address assigned.
- **SSH keys:** **Generate a key pair for me** → **Save private key**.
- **No laptop?** Under **Show advanced options** → **Management** → **Initialization script**, choose **Paste cloud-init script** and paste all of [`startup-script.sh`](startup-script.sh), with your own admin password typed in. The server then sets itself up: skip steps 4 and 5 and open `https://reguradar.<public IP with dashes>.sslip.io` about ten minutes after step 3. Change the password on the Account page after you first sign in.

Click **Create**. If Oracle says it's out of capacity, try another availability domain, or try again later.

## 3. Let web traffic in

On the instance page, click the **Subnet** → **Security** (or **Security Lists**) → **Default Security List** → **Add Ingress Rules**:

- Source CIDR `0.0.0.0/0`, IP protocol **TCP**, destination port range `80`
- Add another rule the same way for `443`

## 4. Connect

From Windows PowerShell, with the key you saved and the instance's **Public IP address**:

```powershell
icacls "$HOME\Downloads\ssh-key-YOUR-KEY.key" /inheritance:r /grant:r "$($env:USERNAME):R"
ssh -i "$HOME\Downloads\ssh-key-YOUR-KEY.key" ubuntu@PUBLIC_IP
```

## 5. Run the setup

On the server:

```bash
curl -fsSLO https://raw.githubusercontent.com/raveendrareddyvallapureddy-bit/Product-Portfolio/main/deploy/oracle/setup.sh
sudo bash setup.sh
```

It asks for the web address (press Enter to use the free `sslip.io` address it suggests), your admin email and password, and an optional Anthropic API key. About ten minutes later it prints the address where ReguRadar is live.

## Afterwards

- **Update to the latest code:** `sudo /opt/products/deploy/oracle/update.sh`
- **Backups:** every night at 02:30 India time to `/srv/products/reguradar/backups`, kept 14 days. Also download one from **Admin → Download a backup** now and then.
- **Logs:** `sudo docker compose -f /opt/products/deploy/oracle/docker-compose.yml logs --tail 50`
- **Your own domain later:** point an A record at the server's IP, change `REGURADAR_HOST` in `/opt/products/deploy/oracle/.env`, then run `update.sh`.

## Oracle's idle rule

Oracle may reclaim an Always Free server that looks idle for 7 days: low CPU, low network traffic and, on Ampere servers, memory use under 20%. A pilot with few visitors can look idle. Keep the downloaded backups, so the library, reviews and accounts can be restored on a new server.
