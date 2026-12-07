#!/usr/bin/env python3

import os, subprocess

def run(cmd, *args, **kw):
    return subprocess.run(cmd.split(' '), *args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kw)

re6st_conf = "/etc/re6stnet/re6stnet.conf"

# A network port is a bond, or a physical interface that is not in a bond.
# The ports of a bond carry no address: re6st and the NAT use the bond.
def network_port_list():
    physical_list = []
    port_list = []
    for interface in os.listdir('/sys/class/net'):
        path = f'/sys/class/net/{interface}'
        # Skip the files of /sys/class/net, like bonding_masters
        if not os.path.islink(path):
            continue
        if os.path.isdir(f'{path}/bonding'):
            port_list.append(interface)
        elif not os.path.realpath(path).startswith('/sys/devices/virtual'):
            physical_list.append(interface)
            if not os.path.lexists(f'{path}/master'):
                port_list.append(interface)
    return sorted(port_list), sorted(physical_list)

interface_list, physical_list = network_port_list()
# Interfaces that this script adds to or removes from re6stnet.conf
managed_set = set(interface_list) | set(physical_list)

new_re6st_conf = []
conf_interface_set = set()
changed = False
with open(re6st_conf, 'r') as f:
    for l in f:
        word_list = l.split()
        if len(word_list) == 2 and word_list[0] == 'interface' \
                and word_list[1] in managed_set:
            if word_list[1] in interface_list \
                    and word_list[1] not in conf_interface_set:
                conf_interface_set.add(word_list[1])
                new_re6st_conf.append(l)
            else:
                changed = True
        else:
            new_re6st_conf.append(l)

for interface in interface_list:
    if interface not in conf_interface_set:
        new_re6st_conf.append(f'interface {interface}\n')
        changed = True

if changed:
    with open(re6st_conf, 'w+') as f:
        f.write(''.join(new_re6st_conf))
    run('systemctl restart re6stnet')
