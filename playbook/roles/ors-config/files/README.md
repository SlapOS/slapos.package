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
- The commands keep IPv4 DHCP and IPv6 link-local addressing on every network
  port. These are the rescue paths to the device.
- A network port is the bond of the en* ports (`bond0`, installed by the
  ors-offline playbook), or a physical port that is not in a bond. With the
  bond, the cable can be in any en* port.
- The log is `/var/log/ors-config.log`.
- The playbook installs
  `/etc/systemd/network/dhcp.network.d/ors-config-keep-configuration.conf`
  (`KeepConfiguration=yes`). Without it, networkd removes the re6st and slapos
  addresses of an interface when it reconfigures the interface. The network
  commands refuse to run when this file is missing. The `.network` file of the
  bond has the same option.
- The network commands run `networkctl reload` and no
  `networkctl reconfigure`, so networkd reconfigures only the interfaces whose
  configuration changed.

## Commands open to the partitions

### `status`

Shows the state of the device. Stdin is not read.

The result gives the committed IPv6 mode, the committed and pending
configurations, the re6stnet state, the carrier and the addresses of the
network ports, the default routes, the DNS servers in use and the slapos node
configuration (master URL, computer reference, certificate subject and expiry).
The field `error` is present when the IPv6 interface of slapos is not a
network port.

### `apply`

Applies a configuration of the network and of the slapos node. The IPv6
interface of slapos (`[slapformat] ipv6_interface`, else `interface_name`, in
`/etc/opt/slapos/slapos.cfg`) must be a network port. The command fails while
it is `lo`.

```json
{
  "network": {
    "ipv6-mode": "re6st | static",
    "static-ipv6": {"address": "2001:db8:0:100::2/56", "gateway": "fe80::1", "mtu": 1500},
    "dns": {"mode": "default | dhcp | manual", "server-list": ["2001:db8::53", "192.0.2.53"]}
  },
  "slapos": {
    "master-url": "https://slap.example.com/",
    "certificate": "-----BEGIN CERTIFICATE-----...",
    "key": "-----BEGIN PRIVATE KEY-----...",
    "ca-certificate": "-----BEGIN CERTIFICATE-----..."
  },
  "confirm-timeout-minutes": 10,
  "revision": 0,
  "confirm": ""
}
```

- `network` (a missing section keeps the committed network configuration):
  - `ipv6-mode`:
    - `re6st` (default) keeps re6stnet running.
    - `static` stops re6stnet and puts the address and the gateway on the IPv6
      interface of slapos. slapos format takes the partition addresses from
      this prefix. The result has a warning when the prefix is too long for
      `partition_amount` and `ipv6_prefixshift`.
  - `dns.mode`:
    - `default` keeps the DNS servers of `/etc/systemd/resolved.conf`.
    - `dhcp` uses the DNS servers that DHCP gives.
    - `manual` uses `server-list`, in this order of priority.
- `slapos`:
  - An empty or missing `master-url`, `certificate` or `key` keeps the
    committed value.
  - The certificate and the key must match. The common name of the certificate
    must end with the computer reference (`COMP-NNNN`). The command writes this
    reference to `computer_id`.
  - When `/opt/bouture/bouture_configure` exists, the command runs it after a
    change, so that the offline configuration follows `slapos.cfg`.
  - `ca-certificate` has the root CA certificates (PEM, at most 10) of a
    private deployment. Each certificate must be a CA certificate. The command
    puts them in `/usr/local/share/ca-certificates/ors-config/` and runs
    `update-ca-certificates`, so the certificate store of the system has
    them. The field gives the full list: an empty value removes the root CA
    certificates of ors-config, and a missing field keeps them.

The command computes one hash of the network and slapos configuration. The
hash uses the values that the command applies, so an empty certificate gives
the same hash as the committed certificate. The hash contains a digest of the
certificate and of the key, not the secrets. `confirm`,
`confirm-timeout-minutes` and the order of the keys do not change the hash.
`revision` changes the hash. The result has a `status`:

| `status` | Meaning |
|---|---|
| `pending` | The configuration is active until `deadline` (Unix time). The systemd timer `ors-config-rollback` then restores the committed configuration, network and slapos node. |
| `committed` | The configuration is committed. It stays after a reboot. |
| `rejected` | The timer rolled back this configuration. The command does not apply it again. Change the configuration or increase `revision`. |

To commit a pending configuration, send the same request again with
`"confirm": "<hash>"` before the deadline.

A request that gives the same network files, the same IPv6 mode and the same
slapos configuration as the committed configuration is committed at once,
without a confirmation. For example, the first request `{"network": {}}` is
committed at once because it is the configuration of the playbook.

A pending network configuration is in `/run` only. A pending slapos
configuration is in `/etc/opt/slapos`. A reboot restores the committed
configuration (`ors-config-restore.service`). The committed configuration is in
`/var/lib/ors-config/committed`.

When the IPv6 mode changes, or in static mode, the commit runs
`slapos node format --now` so that the partitions take addresses from the new
prefix.

If a new master URL or certificate does not work, the ORS cannot get the
confirmation from the master. The timer then restores the committed slapos
configuration.

## Root CA certificates

The SlapOS software releases have their own CA certificates: OpenSSL and the
certifi package of python requests do not read the certificate store of the
system. The playbook adds these variables to `/etc/cron.d/slapos-node`:

```
SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
GIT_SSL_CAINFO=/etc/ssl/certs/ca-certificates.crt
NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt
```

The slapos node gives its environment to buildout, to the promises and to
supervisord, so the partitions use the certificate store of the system. A
supervisord that is already running gets the variables after a reboot.

The slapos node checks the certificate of the master with python requests
(slapos.core merge request 947). `master_ca_file` is not implemented in
slapos.core, so `REQUESTS_CA_BUNDLE` is the way to give a private root CA to
the slapos node. The root CA is also for the other HTTPS connections:
software release downloads, promises, frontends.

A root CA change is part of the trial: if the slapos node cannot connect to
the master after the change, the ORS cannot get the confirmation and the
previous root CA certificates come back.

## Internal commands (root only)

These commands are in `lib/`. sudo does not give them to the partitions.

| Command | Use |
|---|---|
| `lib/confirm <hash>` | Commit the pending configuration from a root shell. |
| `lib/rollback <hash>` | Restore the committed configuration. The `ors-config-rollback` timer runs it. |
| `lib/restore` | Copy the committed network configuration to `/run`, and restore the committed slapos configuration if a change was pending. `ors-config-restore.service` runs it at boot. |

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
