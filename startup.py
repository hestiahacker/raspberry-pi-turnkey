import subprocess
import signal
import string
import random
import re
import json
import time
import threading
import os
from shutil import which
import requests

from flask import Flask, request, send_from_directory, jsonify, render_template, redirect
app = Flask(__name__, static_url_path='')

currentdir = os.path.dirname(os.path.abspath(__file__))
os.chdir(currentdir)

# Written by setup-turnkey.sh; keeps every interface reference in sync.
WLAN = 'wlan0'
NO_AP_SCAN = False
try:
    with open('/etc/default/turnkey') as f:
        for line in f:
            key, _, value = line.strip().partition('=')
            value = value.strip().strip('"\'')
            if key == 'WLAN':
                WLAN = value
            elif key == 'NO_AP_SCAN':
                NO_AP_SCAN = value in ('1', 'true', 'yes')
except OSError:
    pass

ssid_list = []
def getssid():
    global ssid_list
    if len(ssid_list) > 0:
        return ssid_list

    if NO_AP_SCAN:
        # enable_ap.sh saves this list before hostapd starts; never scan here.
        try:
            ssid_list = [line.strip() for line in open('ap_ssids.txt') if line.strip()]
        except OSError:
            ssid_list = []
    else:
        try:
            get_ssid_list = subprocess.check_output(('iw', 'dev', WLAN, 'scan', 'ap-force'),
                                                    stderr=subprocess.DEVNULL)
        except (subprocess.CalledProcessError, OSError):
            try:
                get_ssid_list = subprocess.check_output(('iw', 'dev', WLAN, 'scan'),
                                                        stderr=subprocess.DEVNULL)
            except (subprocess.CalledProcessError, OSError):
                get_ssid_list = b''
        for s in get_ssid_list.splitlines():
            s = s.strip().decode('utf-8', 'replace')
            if s.startswith('SSID:'):
                ssid_list.append(s.split(':', 1)[1].strip())

    if not ssid_list:
        # No scan/cache result: at least offer the saved network.
        try:
            old = open('wpa.conf', 'r').read()
            hit = re.search(r'ssid\s*=\s*"?([^"\n]+)"?', old)
            if hit:
                ssid_list.append(hit.group(1).strip())
        except OSError:
            pass
    ssid_list = sorted(list(set(ssid_list)))
    return ssid_list

def id_generator(size=6, chars=string.ascii_lowercase + string.digits):
    return ''.join(random.choice(chars) for _ in range(size))

def prepare_client_mode():
    """Release the AP radio so wpa_supplicant can scan/associate.

    On the Unisoc UWE5622 used by the Orange Pi Zero 2W, stopping hostapd
    leaves wlan0 in AP mode and down; scans then fail with ret=-5.  This is
    the same reset enable_ap.sh performs before it scans for SSIDs.
    """
    for cmd in (
        ['ip', 'link', 'set', WLAN, 'down'],
        ['iw', 'dev', WLAN, 'set', 'type', 'managed'],
        ['ip', 'link', 'set', WLAN, 'up'],
    ):
        subprocess.call(cmd, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
    time.sleep(1)

wpa_conf = """country=GB
ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
update_config=1
network={
    ssid="%s"
    %s
}"""

wpa_conf_default = """country=GB
ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev
update_config=1
"""

AP_PROFILE_ADDRESS = '192.168.4.1'


def client_ip(interface=WLAN):
    """Return a usable client address, ignoring the AP's static profile."""
    try:
        out = subprocess.check_output(
            ['ip', '-4', '-o', 'addr', 'show', interface],
            stderr=subprocess.DEVNULL).decode('utf-8', 'replace')
    except (subprocess.CalledProcessError, OSError):
        return None
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] == 'inet':
            address = fields[3].split('/')[0]
            if address == AP_PROFILE_ADDRESS or address.startswith('169.254.'):
                continue
            return address
    return None


def portal_page(message=None, attempted=None):
    piid = open('pi.id', 'r').read().strip()
    ssids = getssid()
    try:
        info = json.load(open('portal_error.json'))
        os.remove('portal_error.json')
    except (OSError, ValueError):
        info = {}
    attempted = attempted or info.get('ssid')
    return render_template('index.html', ssids=ssids,
                           message=message or info.get('message'),
                           selected_ssid=attempted if attempted in ssids else None,
                           manual_ssid='' if attempted in ssids else attempted)

@app.route('/', methods=['GET', 'POST'])
def main():
    if request.method == 'POST':
        return signin()
    return portal_page()

@app.route('/generate_204')
def redirect204():
    return redirect("http://192.168.4.1", code=302)

@app.route('/hotspot-detect.html')
def applecaptive():
    return redirect("http://192.168.4.1", code=302)

# Not working for Windows, needs work!
@app.route('/ncsi.txt')
def windowscaptive():
    return redirect("http://192.168.4.1", code=302)

def check_cred(ssid, password):
    '''Validates ssid and password and returns True if valid and False if not valid'''
    valid_psk=False
    wpadir = currentdir + '/wpa/'
    testconf = wpadir + 'test.conf'
    wpalog = wpadir + 'wpa.log'
    wpapid = wpadir + 'wpa.pid'

    if not os.path.exists(wpadir):
        os.mkdir(wpadir)

    for _file in [testconf, wpalog, wpapid]:
        if os.path.exists(_file):
            os.remove(_file)

    # Generate temp wpa.conf
    result = subprocess.check_output(['wpa_passphrase', ssid, password])
    with open(testconf, 'w') as f:
        f.write(result.decode('utf-8'))

    def stop_ap(stop):
        # dhcpcd only exists on older versions of Debian; on newer ones, the
        # WiFi interface is managed by systemd-networkd instead.  Never let a
        # missing unit break the sign-in form.
        units = ['hostapd', 'dnsmasq'] + (['dhcpcd'] if stop else [])
        for unit in units:
            subprocess.call(['systemctl', 'stop' if stop else 'start', unit],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not stop:
            # hostapd can lose its first start while the test supplicant
            # releases the radio; wait for it, then bring DHCP back.
            for _ in range(10):
                if subprocess.call(['systemctl', 'is-active', '--quiet', 'hostapd']) == 0:
                    break
                time.sleep(1)
            subprocess.call(['systemctl', 'restart', 'dnsmasq'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Sentences to check for
    fail = "pre-shared key may be incorrect"
    success = "WPA: Key negotiation completed"
    reason = None
    deadline = time.time() + 20

    stop_ap(True)
    prepare_client_mode()

    try:
        if which("nmcli") is not None:
            # If we have nmcli, we prefer that over doing things manually
            result = subprocess.check_output(['nmcli',
                                              'device',
                                              'wifi',
                                              'connect',
                                              ssid,
                                              'password',
                                              password])
            if b"successfully activated" in result:
                valid_psk=True
            else:
                reason = "Wrong password for %s. Try again." % ssid
        else:
            result = subprocess.check_output(['wpa_supplicant',
                                              "-Dnl80211",
                                              "-i" + WLAN,
                                              "-c/" + testconf,
                                              "-f", wpalog,
                                              "-B",
                                              "-P", wpapid])

            checkwpa = True
            while checkwpa and time.time() < deadline:
                with open(wpalog, 'r') as f:
                    content = f.read()
                    if success in content:
                        valid_psk = True
                        checkwpa = False
                    elif fail in content:
                        checkwpa = False
                    else:
                        time.sleep(0.5)

            # Kill wpa_supplicant to stop it from setting up dhcp, dns
            with open(wpapid, 'r') as p:
                pid = p.read()
                pid = int(pid.strip())
                os.kill(pid, signal.SIGTERM)

            if checkwpa:
                reason = "Couldn't reach %s. Check the name and try again." % ssid
            elif not valid_psk:
                reason = "Wrong password for %s. Try again." % ssid
    except Exception as e:
        print("credential check failed: %s" % e)
        valid_psk = False
        reason = "Couldn't reach %s. Check the name and try again." % ssid
    finally:
        if valid_psk:
            stop_ap(False) # Restart services until disable_ap.sh takes over
        else:
            # A failed test must leave the captive portal reachable so the user
            # can see the error and try again.  stop_ap(False) alone just starts
            # hostapd and fails on radios that stay in AP mode; enable_ap.sh
            # resets the interface and restarts hostapd/dnsmasq in order.
            subprocess.call(['./enable_ap.sh', '--no-reboot'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return valid_psk, reason

@app.route('/static/<path:path>')
def send_static(path):
    return send_from_directory('static', path)

@app.route('/signin', methods=['POST'])
def signin():
    email = request.form['email']
    # The template offers a scanned list plus a free-text box for hidden or
    # not-yet-scanned networks.
    ssid = request.form.get('ssid_manual', '').strip() or request.form.get('ssid', '')
    password = request.form['password']

    pwd = 'psk="' + password + '"'
    if password == "":
        pwd = "key_mgmt=NONE" # If open AP

    print(email, ssid, password)

    if password and not 8 <= len(password) <= 63:
        return portal_page(
            "WPA passwords must be 8-63 characters. "
            "Leave the password blank for an open network.", ssid)

    def apply():
        # A blank password means an open network; there is nothing to test.
        if password:
            valid, reason = check_cred(ssid, password)
            if not valid:
                with open('portal_error.json', 'w') as f:
                    json.dump({'message': reason, 'ssid': ssid}, f)
                return
        with open('wpa.conf', 'w') as f:
            f.write(wpa_conf % (ssid, pwd))
        with open('status.json', 'w') as f:
            f.write(json.dumps({'status':'disconnected'}))
        subprocess.Popen(["./disable_ap.sh"])

    threading.Timer(5, apply).start()
    return render_template(
        'index.html',
        message=("Attempting to join %s.\n"
                 "If it can't connect (e.g. wrong password), connect to HESTIAPI "
                 "to see why.") % (ssid or "your network"))

def wificonnected():
    # iwconfig reports an ESSID even while hostapd is running in AP mode,
    # which would make the portal think it was online and hide the form.
    # `iw dev ... link` reports a station association, but a leftover
    # wpa_supplicant can stay associated while networkd still holds the AP's
    # 192.168.4.1 profile. Require a real client address as well.
    try:
        out = subprocess.check_output(['iw', 'dev', WLAN, 'link'],
                                      stderr=subprocess.DEVNULL).decode('utf-8', 'replace')
    except (subprocess.CalledProcessError, OSError):
        return False
    match = re.search(r'^\s*SSID:\s*(.+?)\s*$', out, re.MULTILINE)
    if match and client_ip():
        print("got connected to " + match.group(1))
        return True
    if match:
        print("associated to " + match.group(1) + " but no usable client IP yet")
    return False

if __name__ == "__main__":
    # things to run the first time it boots
    if not os.path.isfile('pi.id'):
        with open('pi.id', 'w') as f:
            f.write(id_generator())
        subprocess.Popen("./expand_filesystem.sh")
        time.sleep(300)
    piid = open('pi.id', 'r').read().strip()
    print(piid)
    time.sleep(5)
    # get status
    s = {'status':'disconnected'}
    if not os.path.isfile('status.json'):
        with open('status.json', 'w') as f:
            f.write(json.dumps(s))
    else:
        s = json.load(open('status.json'))

    prev_status = s.get('status', 'disconnected')
    connected = wificonnected()

    def ensure_wpa_default():
        # If we have a saved network, keep it
        try:
            if 'network=' in open('wpa.conf').read():
                return
        except OSError:
            pass
        # if not, go back to the default wpa.conf
        with open('wpa.conf', 'w') as f:
            f.write(wpa_conf_default)

    # We're already in hostapd mode, serve up the captive portal
    if prev_status == 'hostapd':
        ensure_wpa_default()
        app.run(host='0.0.0.0', port=80, threaded=True)
        raise SystemExit

    # We ere connected, but now we're not
    if prev_status == 'connected' and not connected:
        # Give it some time to see if it's just being slow
        for _ in range(24):
            time.sleep(5)
            connected = wificonnected()
            if connected:
                break

    if connected:
        # If we're connected, update the status & run the startup script
        s['status'] = 'connected'
        with open('status.json', 'w') as f:
            f.write(json.dumps(s))
        subprocess.Popen('./startup.sh')
        while True:
            time.sleep(60000)
    else:
        # If we're still not connected, switch into hostapd mode
        s['status'] = 'hostapd'
        with open('status.json', 'w') as f:
            f.write(json.dumps(s))
        ensure_wpa_default()
        subprocess.Popen(['./enable_ap.sh', '--no-reboot'])
        app.run(host='0.0.0.0', port=80, threaded=True)
