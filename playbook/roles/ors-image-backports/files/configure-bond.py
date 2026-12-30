#!/usr/bin/env python3
# Put the en* network ports of the ORS in the active-backup bond bond0.
#
# re6st, slapos and the NAT use the bond, so the cable can be in any port.
# networkd creates the bond from the files that this script writes in
# /etc/systemd/network. The script then moves the running ORS to the bond.
# If the bond does not get the network back, the script removes the files,
# moves the ORS back to the ports and writes FAILED_FILE. The script does
# not try again while FAILED_FILE exists. The backport runs only one time:
# to try again, remove FAILED_FILE and run this script by hand. The next
# run of ors.yml then puts re6st and the NAT on the bond.
#
# The last line of the output is one of:
#   changed    the ORS moved to the bond
#   unchanged  the bond was already there
#   skipped    no bond: no port, or FAILED_FILE exists
#   failed     the ORS is back on the ports
# The exit code is 0 in all these cases, so that a failure does not make
# the upgrader run again and again.

import os, subprocess, sys, time

BOND = 'bond0'
NETWORK_DIR = '/etc/systemd/network'
NETDEV_FILE = os.path.join(NETWORK_DIR, '10-ors-%s.netdev' % BOND)
NETWORK_FILE = os.path.join(NETWORK_DIR, '10-ors-%s.network' % BOND)
PORT_FILE = os.path.join(NETWORK_DIR, '10-ors-bond-port.network')
FAILED_FILE = '/etc/opt/ors-bond-failed'
TIMEOUT = 90

NETDEV = """\
# Installed by the ors-image-backports role of slapos.package. Do not edit.
[NetDev]
Name={bond}
Kind=bond
MACAddress={mac}

[Bond]
Mode=active-backup
MIIMonitorSec=100ms
# Each port keeps its own MAC address, and the bond takes the MAC address of
# the active port. The Amarisoft license host ID comes from the MAC addresses
# of the ports: if the ports take the MAC address of the bond, the host ID
# changes and the license does not match.
FailOverMACPolicy=active
# After a change of the active port, send the IGMP and MLD reports again, so
# that the switch sends the babel multicast to the new port
ResendIGMP=3
"""

NETWORK = """\
# Installed by the ors-image-backports role of slapos.package. Do not edit.
[Match]
Name={bond}

[Network]
DHCP=ipv4
DNSSEC=no
IPv6AcceptRA=no
LinkLocalAddressing=ipv6
# Keep the addresses of re6st and slapos format when networkd reconfigures
# the bond
KeepConfiguration=yes

[DHCPv4]
UseDNS=false
# The client identifier is the MAC address of the bond, which is the MAC
# address of the active port. With the cable in the same port, the IPv4 lease
# stays the same.
ClientIdentifier=mac
"""

# This file comes before dhcp.network, so networkd puts the en* ports in the
# bond instead of configuring them with DHCP
PORT = """\
# Installed by the ors-image-backports role of slapos.package. Do not edit.
[Match]
Name=en*

[Network]
Bond={bond}
"""


def log(message):
    print(message, flush=True)


def run(*args):
    result = subprocess.run(args, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        log('%s: exit code %s: %s' % (' '.join(args), result.returncode,
                                      result.stdout.strip()))
    return result.stdout


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def write(path, content):
    if read(path) == content.strip():
        return False
    with open(path + '.tmp', 'w') as f:
        f.write(content)
    os.chmod(path + '.tmp', 0o644)
    os.rename(path + '.tmp', path)
    return True


def port_list():
    return sorted(
        name for name in os.listdir('/sys/class/net')
        if name.startswith('en')
        and os.path.exists('/sys/class/net/%s/device' % name))


def default_route_interface():
    word_list = run('ip', '-4', 'route', 'show', 'default').split()
    if 'dev' in word_list:
        return word_list[word_list.index('dev') + 1]


def bond_mac_address(port_list):
    # The bond takes the MAC address of the port that gives the internet
    # access, so that the IPv6 link-local address of the ORS stays the same
    interface = default_route_interface()
    if interface not in port_list:
        carrier_list = [port for port in port_list
                        if read('/sys/class/net/%s/carrier' % port) == '1']
        interface = (carrier_list or port_list)[0]
    return read('/sys/class/net/%s/address' % interface)


def bond_is_ready(had_default_route):
    if not os.path.isdir('/sys/class/net/%s/bonding' % BOND):
        return False
    if read('/sys/class/net/%s/bonding/active_slave' % BOND) == '':
        return False
    if had_default_route:
        return default_route_interface() == BOND
    return True


def reconfigure(port_list):
    run('networkctl', 'reload')
    time.sleep(2)
    run('networkctl', 'reconfigure', *port_list)


def wait(condition):
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(1)
    return False


def main():
    if os.path.isdir('/sys/class/net/%s/bonding' % BOND):
        # The bond exists: keep its MAC address and only update the files
        mac = read('/sys/class/net/%s/address' % BOND)
        changed = write(NETDEV_FILE, NETDEV.format(bond=BOND, mac=mac))
        changed |= write(NETWORK_FILE, NETWORK.format(bond=BOND))
        changed |= write(PORT_FILE, PORT.format(bond=BOND))
        if changed:
            run('networkctl', 'reload')
            log('Updated the files of %s' % BOND)
        # The kernel does not change the MAC address policy of a bond that
        # has ports. networkd uses the policy of the file when it creates
        # the bond again, at the next boot.
        policy = read('/sys/class/net/%s/bonding/fail_over_mac' % BOND)
        if policy.split()[:1] != ['active']:
            log('The running %s has the MAC address policy "%s". It uses '
                '"active" after the next reboot.' % (BOND, policy))
        log('unchanged')
        return
    if os.path.exists(FAILED_FILE):
        log('%s exists: the move to the bond failed before. Remove the file '
            'to try again.' % FAILED_FILE)
        log('skipped')
        return
    ports = port_list()
    if not ports:
        log('No en* network port')
        log('skipped')
        return

    had_default_route = default_route_interface() is not None
    try:
        mac = bond_mac_address(ports)
        log('Move %s to %s with the MAC address %s'
            % (', '.join(ports), BOND, mac))
        write(NETDEV_FILE, NETDEV.format(bond=BOND, mac=mac))
        write(NETWORK_FILE, NETWORK.format(bond=BOND))
        write(PORT_FILE, PORT.format(bond=BOND))
        reconfigure(ports)
        if wait(lambda: bond_is_ready(had_default_route)):
            log(run('ip', '-br', 'address', 'show', 'dev', BOND).strip())
            log('changed')
            return
        reason = '%s did not get the network back in %ss' % (BOND, TIMEOUT)
        log(read('/proc/net/bonding/%s' % BOND))
    except Exception as e:
        reason = 'error: %r' % e
    log(reason + '. Go back to the ports.')
    go_back_to_ports(ports, had_default_route)
    os.makedirs(os.path.dirname(FAILED_FILE), exist_ok=True)
    with open(FAILED_FILE, 'w') as f:
        f.write('%s: the move of %s to %s failed: %s\n'
                % (time.strftime('%Y-%m-%d %H:%M:%S'), ', '.join(ports), BOND,
                   reason))
    log('failed')


def go_back_to_ports(ports, had_default_route):
    for path in NETDEV_FILE, NETWORK_FILE, PORT_FILE:
        if os.path.exists(path):
            os.remove(path)
    if os.path.exists('/sys/class/net/%s' % BOND):
        run('ip', 'link', 'delete', BOND)
    reconfigure(ports)
    if had_default_route and not wait(
            lambda: default_route_interface() is not None):
        log('No default route after the return to the ports')


if __name__ == '__main__':
    main()
