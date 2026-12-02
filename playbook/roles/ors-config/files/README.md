# ORS root API

This directory holds the commands that SlapOS partitions can run as root on an
ORS. The ors playbook of slapos.package installs it (role `ors-config`).

The partitions run the commands with `sudo -n <command>`. The file
`/etc/sudoers.d/slapuser-ors-config` gives each `slapuserN` access to the
commands of this directory and to nothing else in it.

## Rules for every command

- The command runs with the system Python (`/usr/bin/python3 -I`). It uses no
  code and no environment variable of the partition.
- A request is JSON on stdin, of at most 64 KiB. The command refuses unknown
  fields and checks the type and the range of each value.
- The result is JSON on stdout. On error, the result is `{"error": "..."}` and
  the exit code is 1.
- The commands keep IPv4 DHCP and IPv6 link-local addressing on every physical
  port. These are the rescue paths to the device.
- The log is `/var/log/ors-config.log`.
- The playbook installs
  `/etc/systemd/network/dhcp.network.d/ors-config-keep-configuration.conf`
  (`KeepConfiguration=yes`). Without it, networkd removes the re6st and slapos
  addresses of an interface when it reconfigures the interface. The network
  commands refuse to run when this file is missing.
- The network commands run `networkctl reload` and no
  `networkctl reconfigure`, so networkd reconfigures only the interfaces whose
  configuration changed.

## Commands open to the partitions

### `status`

Shows the state of the device. Stdin is not read.

The result gives the slapos IPv6 interface, the committed IPv6 mode, the
pending network change, the re6stnet state, the addresses of the physical
ports, the default routes, the DNS servers in use and the slapos node
configuration (master URL, computer reference, certificate subject and expiry).
The field `error` is present when the slapos IPv6 interface is not a physical
interface.

### `network-apply`

Applies a network configuration. The slapos IPv6 interface
(`[slapformat] ipv6_interface`, else `interface_name`, in
`/etc/opt/slapos/slapos.cfg`) must be a physical interface. The command fails
while it is `lo`.

```json
{
  "ipv6-mode": "re6st | static",
  "static-ipv6": {"address": "2001:db8:0:100::2/56", "gateway": "fe80::1", "mtu": 1500},
  "dns": {"mode": "default | dhcp | manual", "server-list": ["2001:db8::53", "192.0.2.53"]},
  "confirm-timeout-minutes": 10,
  "revision": 0,
  "confirm": ""
}
```

- `ipv6-mode`:
  - `re6st` keeps re6stnet running.
  - `static` stops re6stnet and puts the address and the gateway on the slapos
    IPv6 interface. slapos format takes the partition addresses from this
    prefix. The result has a warning when the prefix is too long for
    `partition_amount` and `ipv6_prefixshift`.
- `dns.mode`:
  - `default` keeps the DNS servers of `/etc/systemd/resolved.conf`.
  - `dhcp` uses the DNS servers that DHCP gives.
  - `manual` uses `server-list`, in this order of priority.

The command computes a hash of the configuration. `confirm`,
`confirm-timeout-minutes` and the order of the keys do not change the hash.
`revision` changes the hash. The result has a `status`:

| `status` | Meaning |
|---|---|
| `pending` | The configuration is active until `deadline` (Unix time). The systemd timer `ors-config-rollback` then restores the committed configuration. |
| `committed` | The configuration is committed. It stays after a reboot. |
| `rejected` | The timer rolled back this configuration. The command does not apply it again. Change the configuration or increase `revision`. |

To commit a pending configuration, send the same request again with
`"confirm": "<hash>"` before the deadline.

A request that gives the same files and the same IPv6 mode as the committed
configuration is committed at once, without a confirmation. For example, the
first request `{"ipv6-mode": "re6st"}` is committed at once because it is the
configuration of the playbook.

A pending configuration is in `/run` only. A reboot restores the committed
configuration (`ors-config-network.service`). The committed configuration is in
`/var/lib/ors-config/committed`.

When the IPv6 mode changes, or in static mode, the commit runs
`slapos node format --now` so that the partitions take addresses from the new
prefix.

### `slapos-apply`

Changes the slapos node configuration.

```json
{"master-url": "https://slap.example.com/", "certificate": "-----BEGIN CERTIFICATE-----...", "key": "-----BEGIN PRIVATE KEY-----..."}
```

- An empty or missing field keeps the current value.
- The certificate and the key must match. The common name of the certificate
  must end with the computer reference (`COMP-NNNN`). The command writes this
  reference to `computer_id`.
- The previous files go to `/etc/opt/slapos/ors-config-backup/<time>/`.
- When `/opt/bouture/bouture_configure` exists, the command runs it, so that
  the offline configuration follows the new one.

## Internal commands (root only)

These commands are in `lib/`. sudo does not give them to the partitions.

| Command | Use |
|---|---|
| `lib/network-confirm <hash>` | Commit the pending network configuration from a root shell. |
| `lib/network-rollback <hash>` | Restore the committed network configuration. The `ors-config-rollback` timer runs it. |
| `lib/network-restore` | Copy the committed network configuration to `/run`. `ors-config-network.service` runs it at boot. |

## Other root commands of the ORS

The ors playbook also gives the partitions these commands through sudo
(`/etc/sudoers.d/slapuser-{simpleran,amarisoft,sdr}-*`):

| Command | Use |
|---|---|
| `/opt/simpleran/init-enb` | Set the `performance` CPU governor |
| `/opt/simpleran/init-mme` | No operation, kept for compatibility |
| `/opt/simpleran/init-sdr <amarisoft dir> [force]` | Build and load the SDR kernel driver |
| `/opt/simpleran/rm-tmp-lte <name>` | Remove `/tmp/.lte<name>*` |
| `/opt/simpleran/setcap <binary> <capabilities>` | Set capabilities on an allowed Amarisoft binary |
| `/opt/simpleran/get-sdr-info` | Read the SDR board information |

`/opt/amarisoft/<command>` and `/opt/sdr/<command>` are the same commands, for
older versions of the simpleran software release.
