import html, logging, os, re, requests, socket, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import sleep

INTERVAL_SECONDS = int(os.getenv("INTERVAL_SECONDS", "300"))
RETRY_INTERVAL_SECONDS = int(os.getenv("RETRY_INTERVAL_SECONDS", "1"))
HEAL_WEBHOOK_PORT = int(os.getenv("HEAL_WEBHOOK_PORT", "8081"))

ROUTER_IP = os.environ["ROUTER_IP"]
ROUTER_URL = os.getenv("ROUTER_URL", f"http://{ROUTER_IP}")
ROUTER_USERNAME = os.getenv("ROUTER_USERNAME", "admin")
ROUTER_PASSWORD = os.getenv("ROUTER_PASSWORD", "admin")

TELNET_USERNAME = os.getenv("TELNET_USERNAME")
TELNET_PASSWORD = os.getenv("TELNET_PASSWORD")
TELNET_PORT = int(os.getenv("TELNET_PORT", "23"))

# The phone client's fixed RTP port, matched for a targeted SNAT rule
# (see ensure_snat_and_routes). Empty/unset skips adding it.
RTP_SNAT_PORT = os.getenv("RTP_SNAT_PORT", "4012")

# The phone client's LAN address, for matching DNAT rules that undo the
# SNAT above for inbound RTP and SIP (see ensure_snat_and_routes). Empty/
# unset skips adding them.
RTP_DNAT_IP = os.getenv("RTP_DNAT_IP", "")

# The phone client's SIP port. Incoming calls were found to depend on a
# conntrack entry left over from the client's last REGISTER happening to
# still be alive -- fragile by timing, not guaranteed -- so this gets the
# same explicit DNAT treatment as RTP_SNAT_PORT above, rather than relying
# on REGISTER traffic to keep a return path open by luck.
SIP_DNAT_PORT = os.getenv("SIP_DNAT_PORT", "5061")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# requests has no default timeout, so a slow/unresponsive web server (seen
# during session contention with another client) hangs the whole loop
# forever on one call -- never reaching the telnet-based healing below,
# and never erroring out or restarting either, just sitting stuck.
HTTP_TIMEOUT = int(os.getenv("HTTP_TIMEOUT", "10"))

logging.basicConfig(level=LOG_LEVEL)


class SessionLoggedOut(Exception):
    pass


def login():
    s = requests.Session()

    response = s.get(ROUTER_URL, timeout=HTTP_TIMEOUT)
    login_token = re.search('Frm_Logintoken.*"([0-9][0-9]*?)"', response.text).group(1)

    data = {
        "frashnum": "",
        "action": "login",
        "Frm_Logintoken": login_token,
        "Username": ROUTER_USERNAME,
        "Password": ROUTER_PASSWORD,
    }

    s.post(
        ROUTER_URL,
        allow_redirects=False,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
        timeout=HTTP_TIMEOUT,
    )
    s.get(f"{ROUTER_URL}/start.ghtml", timeout=HTTP_TIMEOUT)

    return s


def check_wan(s):
    params = {
        "pid": "1002",
        "nextpage": "IPv46_status_wan2_if_t.gch",
    }
    response = s.get(f"{ROUTER_URL}/getpage.gch", params=params, timeout=HTTP_TIMEOUT)

    if "logout_redirect" in response.text:
        raise SessionLoggedOut

    return "omci_ipv4_pppoe_1" in html.unescape(response.text)


def delete_wan(s):
    params = {
        "pid": "1002",
        "nextpage": "IPv46_net_wan2_conf_t.gch",
    }
    response = s.post(f"{ROUTER_URL}/getpage.gch", params=params, timeout=HTTP_TIMEOUT)
    session_token = re.search('session_token.*"([0-9][0-9]*?)"', response.text).group(1)

    data = {
        "IF_ACTION": "delete",
        "IF_ERRORSTR": "SUCC",
        "IF_ERRORPARAM": "SUCC",
        "IF_ERRORTYPE=": "1",
        "IF_Uplink": "2",
        "IF_WANCTYPE": "pppoe",
        "Enable": "1",
        "WANCName": "omci_ipv4_pppoe_1",
        "ConnType": "IP_Routed",
        "StrServList": "INTERNET_VoIP_TR069",
        "ServList": "7",
        "IF_IDENTITY": "IGD.WD1.WCD1.WCPPP5",
        "IF_TYPE": "NULL",
        "IF_INSTNUM": "3",
        "_SESSION_TOKEN": session_token,
    }
    response = s.post(
        f"{ROUTER_URL}/getpage.gch",
        params=params,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
        timeout=HTTP_TIMEOUT,
    )
    logging.info("Deleted omci_ipv4_pppoe_1 WAN interface")
    return response


def disable_sip_line(s):
    """Clear the native device's own SIP registration credentials so it
    never dials in to the carrier itself, while leaving the underlying
    voice VLAN WAN connection (omci_ipv4_static_2 / nbif1) untouched -- an
    external client handles registration instead. Re-applying empty
    credentials when they're already empty is a no-op, so this runs every
    cycle rather than checking current state first."""
    params = {
        "pid": "1002",
        "nextpage": "app_sipline_t.gch",
    }
    response = s.get(f"{ROUTER_URL}/getpage.gch", params=params, timeout=HTTP_TIMEOUT)

    if "logout_redirect" in response.text:
        raise SessionLoggedOut

    session_token = re.search('session_token.*"([0-9][0-9]*?)"', response.text).group(1)
    data = {
        "IF_ACTION": "apply",
        "IF_INDEX": "0",
        "AuthUserName": "",
        "AuthPassword": "",
        "DigestUserName": "",
        "_SESSION_TOKEN": session_token,
    }
    response = s.post(
        f"{ROUTER_URL}/getpage.gch",
        params=params,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
        timeout=HTTP_TIMEOUT,
    )
    logging.debug("Cleared native SIP line credentials")
    return response


# --- Telnet-based SNAT/route health check -----------------------------
# The SIP voice path needs a SNAT rule (so packets leaving on the voice
# VLAN carry the device's own voice-interface address) and static routes
# to the carrier's SIP proxies via that same interface. Neither survives
# a router reboot/crash, so this gets re-checked and re-applied on every
# loop iteration rather than relying on it staying in place.

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
PROMPT = b"/ # "
LOGIN_PROMPT = b"Login:"
PASSWORD_PROMPT = b"Password:"


def _strip_iac(sock, data):
    out = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        if b == IAC and i + 1 < len(data):
            cmd = data[i + 1]
            if cmd in (DO, WILL) and i + 2 < len(data):
                opt = data[i + 2]
                sock.sendall(bytes([IAC, WONT if cmd == DO else DONT, opt]))
                i += 3
                continue
            elif cmd == SB:
                end = data.find(bytes([IAC, SE]), i)
                i = (end + 2) if end != -1 else len(data)
                continue
            else:
                i += 2
                continue
        out.append(b)
        i += 1
    return bytes(out)


def _read_until(sock, marker, timeout):
    buf = b""
    deadline = time.time() + timeout
    while marker not in buf and time.time() < deadline:
        sock.settimeout(max(0.2, deadline - time.time()))
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += _strip_iac(sock, chunk)
    return buf


def telnet_run(command, timeout=10):
    s = socket.create_connection((ROUTER_IP, TELNET_PORT), timeout=timeout)
    try:
        _read_until(s, LOGIN_PROMPT, timeout)
        s.sendall(TELNET_USERNAME.encode() + b"\n")
        _read_until(s, PASSWORD_PROMPT, timeout)
        s.sendall(TELNET_PASSWORD.encode() + b"\n")
        _read_until(s, PROMPT, timeout)
        s.sendall(command.encode() + b"\n")
        out = _read_until(s, PROMPT, timeout)
        try:
            s.sendall(b"exit\n")
        except OSError:
            pass
    finally:
        s.close()
    text = out.decode(errors="replace")
    text = text.split("\n", 1)[-1] if "\n" in text else text
    if text.endswith(PROMPT.decode()):
        text = text[: -len(PROMPT.decode())]
    return text


def _ip_to_int(ip):
    a, b, c, d = (int(x) for x in ip.split("."))
    return (a << 24) | (b << 16) | (c << 8) | d


def _int_to_ip(n):
    return f"{(n >> 24) & 255}.{(n >> 16) & 255}.{(n >> 8) & 255}.{n & 255}"


def get_voice_mac():
    """Identify the voice connection in the WANC table by its service tag
    (StrServList containing "VoIP"), independent of any interface name or
    IP, and return its MAC address."""
    wanc = telnet_run("sendcmd 1 DB p WANC")
    for row in re.findall(r"<Row.*?</Row>", wanc, re.S):
        servlist = re.search(r'name="StrServList" val="([^"]*)"', row)
        mac = re.search(r'name="WorkIFMac" val="([^"]*)"', row)
        if servlist and mac and "VoIP" in servlist.group(1):
            return mac.group(1)
    return None


def detect_voice_network():
    """The voice VLAN interface is seen numbered nbif1 or nbif2, and its IP
    can change too, so find it by matching the MAC address of the WANC
    table's VoIP-tagged connection against ifconfig, then read whatever
    name/IP/mask it currently has -- nothing here is a fixed assumption.
    Returns (iface, source_ip, gateway) where the gateway is the subnet's
    first host address, derived from the interface's own mask."""
    voice_mac = get_voice_mac()
    if voice_mac is None:
        return None, None, None

    ifconfig = telnet_run("ifconfig")
    current_iface = None
    current_mac_matches = False
    for line in ifconfig.splitlines():
        if line and not line[0].isspace():
            current_iface = line.split()[0]
            hw = re.search(r"HWaddr\s+(\S+)", line)
            current_mac_matches = bool(hw) and hw.group(1).lower() == voice_mac.lower()
            continue
        m = re.search(r"inet addr:(\S+)\s+Bcast:\S+\s+Mask:(\S+)", line)
        if m and current_iface and current_mac_matches:
            source_ip, netmask = m.groups()
            mask = _ip_to_int(netmask)
            network = _ip_to_int(source_ip) & mask
            gateway = _int_to_ip(network | 1)
            return current_iface, source_ip, gateway
    return None, None, None


def get_sip_proxy_ips():
    """Read the SIP outbound proxy addresses from the device's own VoIP
    config (as pushed by the ISP's provisioning), instead of hardcoding
    them, since the carrier can reassign these."""
    server_table = telnet_run("sendcmd 1 DB p VoIPSIPServer")
    return re.findall(r'name="ProxyServer\d+" val="([^"]+)"', server_table)


def ensure_snat_and_routes():
    if not TELNET_USERNAME or not TELNET_PASSWORD:
        logging.debug("TELNET_USERNAME/TELNET_PASSWORD not set, skipping SNAT/route check")
        return

    iface, source_ip, gateway = detect_voice_network()
    if iface is None:
        logging.info("Could not identify the voice VLAN interface (no WANC VoIP row or no matching MAC in ifconfig), skipping SNAT/route check")
        return

    proxy_ips = get_sip_proxy_ips()
    if not proxy_ips:
        logging.info("Could not read SIP proxy IPs from VoIPSIPServer, skipping route check")
        return

    snat_rules = telnet_run("iptables -t nat -S snat")

    # A targeted, single-port SNAT rule for the phone client's RTP port,
    # inserted ahead of the blanket rule. The blanket rule's default
    # "preserve the source port or fall back to something" behavior
    # corrupted the external port on calls to a new destination (observed
    # falling back to a fixed 1024, or an off-by-one when a port range was
    # used instead) -- a direct 1:1 single-port mapping has tested clean
    # repeatedly where the blanket rule and a ranged rule both didn't.
    if RTP_SNAT_PORT:
        targeted = f"-o {iface} -p udp -m udp --sport {RTP_SNAT_PORT} -j SNAT --to-source {source_ip}:{RTP_SNAT_PORT}"
        if targeted not in snat_rules:
            telnet_run(
                f"iptables -t nat -I snat 1 -p udp --sport {RTP_SNAT_PORT} -o {iface} "
                f"-j SNAT --to-source {source_ip}:{RTP_SNAT_PORT}"
            )
            logging.info("Re-applied missing targeted SNAT rule for RTP port %s", RTP_SNAT_PORT)
            snat_rules = telnet_run("iptables -t nat -S snat")

    # The SNAT rule above only rewrites the source on the way out. source_ip
    # (e.g. 10.66.17.54) is nbif1's own address on this firmware, not just a
    # virtual NAT alias -- so without a matching DNAT, inbound traffic
    # addressed to it is delivered locally (nothing's listening on these
    # ports there) instead of being forwarded to the phone client, and the
    # kernel answers it with ICMP port-unreachable. Confirmed by packet
    # capture for both: RTP (carrier sent ~180 real RTP packets over a
    # minute-long call and none reached the client, while the client's own
    # 752 outbound packets sent cleanly) and SIP (an incoming call's INVITE
    # got ICMP-bounced on port 5061 every retransmission -- it had been
    # working only by luck, riding a conntrack entry left over from the
    # client's last REGISTER happening to still be alive).
    if RTP_DNAT_IP:
        dnat_rules = telnet_run("iptables -t nat -S PREROUTING")
        for port in (RTP_SNAT_PORT, SIP_DNAT_PORT):
            if not port:
                continue
            dnat_target = (
                f"-i {iface} -p udp -m udp --dport {port} "
                f"-j DNAT --to-destination {RTP_DNAT_IP}:{port}"
            )
            if dnat_target not in dnat_rules:
                telnet_run(f"iptables -t nat -I PREROUTING 1 {dnat_target}")
                logging.info("Re-applied missing DNAT rule for port %s to %s", port, RTP_DNAT_IP)
                dnat_rules = telnet_run("iptables -t nat -S PREROUTING")

    if f"-o {iface} -j SNAT --to-source {source_ip}" not in snat_rules:
        telnet_run(f"iptables -t nat -A snat -o {iface} -j SNAT --to-source {source_ip}")
        logging.info("Re-applied missing SNAT rule for %s", iface)

    # Route the proxies' whole /24s, not just their exact addresses: the
    # carrier's RTP media gateway uses a different, dynamically-assigned IP
    # per call within the same subnet (confirmed: .170, .172 and .173 seen
    # across calls to the same proxy), so a /32 per proxy IP isn't enough
    # for audio to route back once a call connects.
    routes = telnet_run("ip route")
    subnets = {f"{'.'.join(proxy_ip.split('.')[:3])}.0/24" for proxy_ip in proxy_ips}
    for subnet in subnets:
        if f"{subnet} via {gateway} dev {iface}" not in routes:
            telnet_run(f"ip route add {subnet} via {gateway} dev {iface}")
            logging.info("Re-applied missing route to %s via %s", subnet, iface)


# Additional UDP ports/ranges to open for inbound traffic, beyond the
# device's own default allowlist (5060, 4000-4012). Two separate problems
# pushed this: the device's native voip stack keeps sockets permanently
# bound locally on 10.66.17.54 to most of its own default ports regardless
# of registration state; and separately, a second destination reusing the
# same local source port (e.g. RTP to a new call's media gateway) triggers
# real SNAT port-remap corruption on this firmware even on a port with no
# such local binding -- so a single fixed RTP port isn't enough, a rotation
# pool is needed. Confirmed free of any local binding via /proc/net/udp
# before being added, not guessed: 5061 (SIP, moved off the native range)
# and 4012-5035 (1024 ports for RTP to rotate across).
EXTRA_INBOUND_UDP_PORTS = [
    p.strip() for p in
    os.getenv("EXTRA_INBOUND_UDP_PORTS", "5061,4012-5035").split(",")
    if p.strip()
]


def ensure_extra_fwports():
    if not TELNET_USERNAME or not TELNET_PASSWORD:
        logging.debug("TELNET_USERNAME/TELNET_PASSWORD not set, skipping fwports check")
        return

    rules = telnet_run("iptables -L fwports -n")
    for entry in EXTRA_INBOUND_UDP_PORTS:
        if "-" in entry:
            start, end = entry.split("-", 1)
            present = f"udp dpts:{start}:{end}" in rules
            rule = f"iptables -A fwports -p udp -m udp --dport {start}:{end} -j ACCEPT"
        else:
            present = f"udp dpt:{entry}" in rules
            rule = f"iptables -A fwports -p udp -m udp --dport {entry} -j ACCEPT"
        if not present:
            telnet_run(rule)
            logging.info("Re-applied missing fwports rule for UDP %s", entry)


# The telnet-based checks above all read runtime-only kernel state (iptables
# rules, routes) that nothing but the CPE rebooting/crashing can wipe -- and
# that always also drops the HTTP session, so there's no case where the
# rules go stale without login()/check_wan() noticing too. So instead of
# running the telnet checks on every cycle (each one opens several fresh
# telnet sessions -- real overhead on a weak embedded device, for checks
# that almost always find nothing to fix), they only run when something
# signals they might be needed: this process just started, the HTTP side
# just recovered from being unreachable, the native PPPoE WAN reappeared
# (the carrier re-provisioning it), or landline pushes a notice here that
# SIP or call audio actually broke.
heal_requested = threading.Event()
heal_requested.set()  # always heal once on startup


class HealHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/heal":
            heal_requested.set()
            self.send_response(204)
        else:
            self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        pass  # the healing logs below are enough; skip the per-request access log


def start_heal_server():
    ThreadingHTTPServer(("0.0.0.0", HEAL_WEBHOOK_PORT), HealHandler).serve_forever()


if __name__ == "__main__":
    threading.Thread(target=start_heal_server, daemon=True).start()
    s = None
    while True:
        interval = INTERVAL_SECONDS
        try:
            if s is None:
                s = login()
            if check_wan(s):
                delete_wan(s)
                heal_requested.set()
            else:
                logging.debug("omci_ipv4_pppoe_1 WAN interface not found. Nothing to delete")
            if heal_requested.is_set():
                disable_sip_line(s)
        except SessionLoggedOut:
            # The web session has its own timeout and expires on its own
            # between polls regardless of whether anything's actually
            # wrong, so logging back in here is routine, not a signal
            # that healing is needed.
            logging.info("Session logged out. Logging in again next iteration")
            s.close()
            s = None
            interval = RETRY_INTERVAL_SECONDS
        except requests.exceptions.RequestException:
            # Unlike SessionLoggedOut above, this means the CPE itself was
            # unreachable (not just a logged-out session) -- a real sign
            # it may have rebooted/crashed, so heal once it's back.
            logging.info("CPE is unreachable. Trying again")
            heal_requested.set()
            s = None
            interval = RETRY_INTERVAL_SECONDS

        if heal_requested.is_set():
            try:
                ensure_snat_and_routes()
                ensure_extra_fwports()
                heal_requested.clear()
            except (socket.error, socket.timeout) as e:
                logging.info("Telnet health check failed: %s", e)

        sleep(interval)
