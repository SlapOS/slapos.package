# ORS root API: configuration of the network and of the slapos node.
#
# The commands in /opt/ors-config call this module as root through sudo. The
# callers are SlapOS partitions, so every input is untrusted:
#  - the request is JSON on stdin, of limited size, validated field by field,
#  - unknown fields are refused,
#  - no value from the request reaches a shell.
#
# Changes follow a "try then confirm" model, for the network and the slapos
# node configuration together:
#  - the committed configuration is kept in /var/lib/ors-config/committed; the
#    network part is copied to /run at boot by ors-config-restore.service,
#  - a new network configuration is written to /run only (volatile), and a
#    new slapos configuration is written to /etc/opt/slapos,
#  - a systemd timer restores the committed configuration if the user does not
#    confirm the new one in time; a reboot restores it too,
#  - IPv4 DHCP and IPv6 link-local addressing stay enabled on every network
#    port (the bond of the physical ports, or a physical port without a bond),
#    whatever the request.
#
# Every path is relative to a root directory, so that the tests can run in a
# temporary directory.

import argparse
import configparser
import contextlib
import datetime
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

MAX_INPUT_SIZE = 64 * 1024
LIB_DIR = '/opt/ors-config/lib'
ROLLBACK_UNIT = 'ors-config-rollback'
FORMAT_UNIT = 'ors-config-format'
SLAPOS_BIN = '/opt/slapos/bin/slapos'
BOUTURE_CONFIGURE = '/opt/bouture/bouture_configure'
OPENSSL = '/usr/bin/openssl'
NETWORK_FILE_PREFIX = '05-ors-config-'
DNS_DROPIN = 'ors-config.conf'
DHCP_DROPIN_DIR = 'dhcp.network.d'
# Installed by the ors-offline playbook for the bond of the network ports
BOND_NETWORK_FILE = '10-ors-%s.network'
# Installed by the playbook: without it, networkd removes the re6st and slapos
# addresses of the interface when it reconfigures dhcp.network.
KEEP_CONFIGURATION_DROPIN = 'etc/systemd/network/dhcp.network.d/' \
  'ors-config-keep-configuration.conf'
IPV6_MODE_LIST = ('re6st', 'static')
DNS_MODE_LIST = ('default', 'dhcp', 'manual')
MAX_DNS_SERVER = 3
MAX_REJECTED = 20
TIMEOUT_MIN, TIMEOUT_MAX, TIMEOUT_DEFAULT = 2, 60, 10
MTU_MIN, MTU_MAX = 1280, 9000
IFNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{1,15}$')
COMPUTER_ID_RE = re.compile(r'(COMP-[0-9]+)$')
# Root CA certificates for the slapos node and the system. The playbook makes
# the SlapOS software releases use the certificate store of the system.
CA_DIR = 'usr/local/share/ca-certificates/ors-config'
CA_FILE_RE = re.compile(r'^[0-9]+\.crt$')
UPDATE_CA_CERTIFICATES = '/usr/sbin/update-ca-certificates'
MAX_CA_CERTIFICATE = 10
PEM_CERTIFICATE_RE = re.compile(r'-----BEGIN CERTIFICATE-----\s*'
  r'[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----')


class ApiError(Exception):
  pass


def runCommand(argv, input=None):
  """Run a command without a shell and return its stdout."""
  result = subprocess.run(
    argv, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    universal_newlines=True)
  if result.returncode:
    raise ApiError('%s failed (%s): %s' % (
      ' '.join(argv), result.returncode, result.stderr.strip()))
  return result.stdout


def writeAtomic(path, content, mode=0o644):
  d = os.path.dirname(path)
  os.makedirs(d, exist_ok=True)
  tmp = os.path.join(d, '.%s.tmp' % os.path.basename(path))
  fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
  try:
    with os.fdopen(fd, 'w') as f:
      f.write(content)
      f.flush()
      os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
  except BaseException:
    with contextlib.suppress(OSError):
      os.unlink(tmp)
    raise


def readFile(path, default=None):
  try:
    with open(path) as f:
      return f.read()
  except IOError as e:
    if e.errno == errno.ENOENT:
      return default
    raise


def checkKeys(name, value, allowed, required=()):
  if not isinstance(value, dict):
    raise ApiError('%s must be an object' % name)
  unknown = set(value) - set(allowed)
  if unknown:
    raise ApiError('%s: unknown field(s) %s' % (name, ', '.join(sorted(unknown))))
  for key in required:
    if key not in value:
      raise ApiError('%s: missing field %s' % (name, key))


def checkInt(name, value, low, high):
  if not isinstance(value, int) or isinstance(value, bool) \
      or not low <= value <= high:
    raise ApiError('%s must be an integer from %s to %s' % (name, low, high))
  return value


def checkString(name, value, max_length=256):
  if not isinstance(value, str) or len(value) > max_length:
    raise ApiError('%s must be a string of at most %s characters' % (
      name, max_length))
  return value


def requiredPrefixLength(prefixshift):
  """Longest IPv6 prefix that slapos format can split for the partitions.

  slapos format gives each partition a range of prefixlen + prefixshift bits
  (slapos.util.getIpv6RangeFactory) and splits the slaptun range in two, which
  takes one more bit. The ranges must stay at /64 or shorter.
  """
  return 64 - prefixshift - 1


class OrsConfig(object):

  def __init__(self, root='/', run=runCommand, now=time.time):
    self.root = root
    self.run = run
    self.now = now

  def path(self, *parts):
    return os.path.join(self.root, *parts)

  # Paths
  @property
  def slapos_cfg(self):
    return self.path('etc/opt/slapos/slapos.cfg')

  @property
  def state_dir(self):
    return self.path('var/lib/ors-config')

  @property
  def state_file(self):
    return os.path.join(self.state_dir, 'state.json')

  def storeDir(self, name):
    # name is 'committed' or 'pending'
    return os.path.join(self.state_dir, name)

  @property
  def network_run(self):
    return self.path('run/systemd/network')

  @property
  def resolved_run(self):
    return self.path('run/systemd/resolved.conf.d')

  @property
  def log_file(self):
    return self.path('var/log/ors-config.log')

  @contextlib.contextmanager
  def lock(self):
    lock_path = self.path('run/ors-config.lock')
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, 'w') as f:
      fcntl.flock(f, fcntl.LOCK_EX)
      try:
        yield
      finally:
        fcntl.flock(f, fcntl.LOCK_UN)

  def log(self, message):
    os.makedirs(os.path.dirname(self.log_file), exist_ok=True)
    caller = os.environ.get('SUDO_USER', 'root')
    with open(self.log_file, 'a') as f:
      f.write('%s %s %s\n' % (
        datetime.datetime.fromtimestamp(self.now(),
        datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f'),
        caller, message))

  # slapos.cfg
  def readSlaposConfig(self):
    parser = configparser.ConfigParser(interpolation=None)
    if parser.read(self.slapos_cfg) != [self.slapos_cfg]:
      raise ApiError('cannot read %s' % self.slapos_cfg)
    return parser

  def slapformatOption(self, parser, name, default=None):
    if parser.has_option('slapformat', name):
      return parser.get('slapformat', name)
    return default

  def ipv6Interface(self, parser=None):
    parser = parser or self.readSlaposConfig()
    return self.slapformatOption(parser, 'ipv6_interface') \
      or self.slapformatOption(parser, 'interface_name')

  def isPhysicalInterface(self, name):
    return bool(name) and IFNAME_RE.match(name) is not None \
      and os.path.exists(self.path('sys/class/net', name, 'device'))

  def isBond(self, name):
    return bool(name) and IFNAME_RE.match(name) is not None \
      and os.path.isdir(self.path('sys/class/net', name, 'bonding'))

  def isNetworkPort(self, name):
    """A bond, or a physical interface that is not in a bond."""
    if self.isBond(name):
      return True
    return self.isPhysicalInterface(name) \
      and not os.path.lexists(self.path('sys/class/net', name, 'master'))

  def networkPortList(self):
    try:
      name_list = os.listdir(self.path('sys/class/net'))
    except OSError:
      return []
    return sorted(n for n in name_list if self.isNetworkPort(n))

  def dhcpDropinDir(self, interface):
    """The drop-in directory of the .network file of the playbook."""
    if self.isBond(interface):
      return (BOND_NETWORK_FILE % interface) + '.d'
    return DHCP_DROPIN_DIR

  def checkPrecondition(self):
    """Return the IPv6 interface of slapos, or raise if it is not a port."""
    interface = self.ipv6Interface()
    if interface == 'lo':
      raise ApiError('re6st and slapos still take the IPv6 addresses from'
        ' the loopback interface: run the ors-offline playbook first')
    if not self.isNetworkPort(interface):
      raise ApiError('the IPv6 interface of slapos is not a network port of'
        ' the ORS: check slapos.cfg')
    if not os.path.exists(self.path(KEEP_CONFIGURATION_DROPIN)):
      raise ApiError('/%s is missing: run the ors playbook'
        % KEEP_CONFIGURATION_DROPIN)
    return interface

  # State
  def readState(self):
    content = readFile(self.state_file)
    state = json.loads(content) if content else {}
    state.setdefault('committed', None)
    state.setdefault('pending', None)
    state.setdefault('rejected-list', [])
    return state

  def writeState(self, state):
    os.makedirs(self.state_dir, mode=0o700, exist_ok=True)
    writeAtomic(self.state_file, json.dumps(state, indent=2, sort_keys=True))

  # Stores: /var/lib/ors-config/{committed,pending}
  #  - request.json: the normalised request, without secrets, source of the hash
  #  - files.json: the network files below /run/systemd
  #  - slapos.json: master URL, computer reference, certificate and key
  def storeFile(self, name, filename):
    return os.path.join(self.storeDir(name), filename)

  def readStore(self, name):
    """Return (request, file_dict, slapos) of a store, with None if absent."""
    request = readFile(self.storeFile(name, 'request.json'))
    files = readFile(self.storeFile(name, 'files.json'))
    slapos = readFile(self.storeFile(name, 'slapos.json'))
    return (json.loads(request) if request else None,
            json.loads(files) if files else None,
            json.loads(slapos) if slapos else None)

  def writeStoreFile(self, name, filename, value):
    os.makedirs(self.storeDir(name), mode=0o700, exist_ok=True)
    writeAtomic(self.storeFile(name, filename),
      json.dumps(value, sort_keys=True), 0o600)

  def writeStore(self, name, request, file_dict, slapos):
    store = self.storeDir(name)
    if os.path.isdir(store):
      shutil.rmtree(store)
    self.writeStoreFile(name, 'request.json', request)
    self.writeStoreFile(name, 'files.json', file_dict)
    self.writeStoreFile(name, 'slapos.json', slapos)

  # slapos node configuration
  def slaposFilePath(self, parser, option):
    return self.path(parser.get('slapos', option).lstrip('/'))

  def currentCaCertificateList(self):
    """Return the root CA certificates that ors-config installed."""
    try:
      name_list = os.listdir(self.path(CA_DIR))
    except OSError:
      return []
    return [readFile(self.path(CA_DIR, name)).strip()
            for name in sorted(name_list, key=lambda n: (len(n), n))
            if CA_FILE_RE.match(name)]

  def currentSlapos(self):
    """Return the slapos node configuration that is in the files now."""
    parser = self.readSlaposConfig()
    return {
      'master-url': parser.get('slapos', 'master_url'),
      'computer-id': parser.get('slapos', 'computer_id'),
      'certificate': (readFile(self.slaposFilePath(parser, 'cert_file'))
        or '').strip(),
      'key': (readFile(self.slaposFilePath(parser, 'key_file')) or '').strip(),
      'ca-certificate-list': self.currentCaCertificateList(),
    }

  def committedSlapos(self):
    """Return the committed slapos node configuration.

    Before the first change, the configuration in the files is the committed
    one: keep a copy of it, so that a rollback can restore it.
    """
    _, _, slapos = self.readStore('committed')
    if slapos is None:
      slapos = self.currentSlapos()
      self.writeStoreFile('committed', 'slapos.json', slapos)
    slapos.setdefault('ca-certificate-list', [])
    return slapos

  def normaliseSlapos(self, request, committed):
    """Return the slapos configuration to apply.

    An empty master URL, certificate or key keeps the committed value. The
    root CA certificates are public and the local slapproxy gets them too, so
    ca-certificate gives the full list: empty means no root CA of ors-config,
    and a missing field keeps the committed list.
    """
    checkKeys('slapos', request,
      ('master-url', 'certificate', 'key', 'ca-certificate'))
    master_url = checkString('slapos.master-url',
      request.get('master-url', ''), 512)
    certificate = checkString('slapos.certificate',
      request.get('certificate', ''), 16384).strip()
    key = checkString('slapos.key', request.get('key', ''), 16384).strip()
    if master_url:
      if any(c.isspace() for c in master_url):
        raise ApiError('slapos.master-url must not contain spaces')
      split = urlsplit(master_url)
      if split.scheme not in ('http', 'https') or not split.netloc:
        raise ApiError('slapos.master-url must be an http or https URL')
    slapos = {
      'master-url': master_url or committed['master-url'],
      'computer-id': committed['computer-id'],
      'certificate': certificate or committed['certificate'],
      'key': key or committed['key'],
      'ca-certificate-list': committed['ca-certificate-list'],
    }
    if 'ca-certificate' in request:
      slapos['ca-certificate-list'] = self.normaliseCaCertificate(checkString(
        'slapos.ca-certificate', request['ca-certificate'], 32768))
    if (slapos['certificate'], slapos['key']) != (committed['certificate'],
                                                  committed['key']):
      slapos['computer-id'] = self.checkCertificate(slapos['certificate'],
        slapos['key'])
    return slapos

  def normaliseCaCertificate(self, text):
    """Return the list of PEM root CA certificates in text."""
    pem_list = PEM_CERTIFICATE_RE.findall(text)
    if PEM_CERTIFICATE_RE.sub('', text).strip():
      raise ApiError('slapos.ca-certificate must contain only PEM'
        ' certificates')
    if len(pem_list) > MAX_CA_CERTIFICATE:
      raise ApiError('slapos.ca-certificate must contain at most %s'
        ' certificates' % MAX_CA_CERTIFICATE)
    result = []
    for pem in pem_list:
      try:
        normalised = self.run([OPENSSL, 'x509'], input=pem).strip()
        constraint = self.run([OPENSSL, 'x509', '-noout', '-ext',
          'basicConstraints'], input=pem)
      except ApiError:
        raise ApiError('slapos.ca-certificate: invalid PEM certificate')
      if 'CA:TRUE' not in constraint:
        raise ApiError('slapos.ca-certificate: a certificate is not a CA'
          ' certificate')
      if normalised not in result:
        result.append(normalised)
    return result

  @staticmethod
  def publicSlapos(slapos):
    """Return the slapos configuration without the secrets, for the hash."""
    return {
      'master-url': slapos['master-url'],
      'computer-id': slapos['computer-id'],
      'certificate-sha256': hashlib.sha256(
        slapos['certificate'].encode()).hexdigest(),
      'key-sha256': hashlib.sha256(slapos['key'].encode()).hexdigest(),
      'ca-certificate-sha256-list': [hashlib.sha256(c.encode()).hexdigest()
        for c in slapos['ca-certificate-list']],
    }

  def checkCertificate(self, certificate, key):
    try:
      cert_public = self.run([OPENSSL, 'x509', '-noout', '-pubkey'],
        input=certificate)
      key_public = self.run([OPENSSL, 'pkey', '-pubout'], input=key)
    except ApiError:
      raise ApiError('slapos certificate or key is not a valid PEM')
    if cert_public.strip() != key_public.strip():
      raise ApiError('slapos certificate and key do not match')
    subject = self.run([OPENSSL, 'x509', '-noout', '-subject', '-nameopt',
      'RFC2253'], input=certificate)
    common_name = ''
    for part in subject.strip().split('=', 1)[-1].split(','):
      if part.startswith('CN='):
        common_name = part[3:]
    match = COMPUTER_ID_RE.search(common_name)
    if not match:
      raise ApiError('slapos certificate common name %r does not end with a'
        ' COMP-NNNN computer reference' % common_name)
    return match.group(1)

  def installSlapos(self, slapos):
    """Write the slapos node configuration. Return True if a file changed."""
    current = self.currentSlapos()
    if current == slapos:
      return False
    if slapos['ca-certificate-list'] != current['ca-certificate-list']:
      self.installCaCertificateList(slapos['ca-certificate-list'])
    node_key_list = ('master-url', 'computer-id', 'certificate', 'key')
    if any(slapos[k] != current[k] for k in node_key_list):
      parser = self.readSlaposConfig()
      if slapos['certificate'] != current['certificate']:
        writeAtomic(self.slaposFilePath(parser, 'cert_file'),
          slapos['certificate'] + '\n', 0o644)
      if slapos['key'] != current['key']:
        writeAtomic(self.slaposFilePath(parser, 'key_file'),
          slapos['key'] + '\n', 0o600)
      self.setSlaposOption({
        'master_url': slapos['master-url'],
        'computer_id': slapos['computer-id'],
      })
      self.log('slapos master_url=%s computer_id=%s' % (
        slapos['master-url'], slapos['computer-id']))
      # The offline configuration of bouture follows slapos.cfg
      if os.path.exists(self.path(BOUTURE_CONFIGURE.lstrip('/'))):
        self.run([BOUTURE_CONFIGURE])
    return True

  def installCaCertificateList(self, ca_list):
    """Install the root CA certificates in the certificate store of the
    system, as /usr/local/share/ca-certificates/ors-config/<n>.crt."""
    ca_dir = self.path(CA_DIR)
    os.makedirs(ca_dir, mode=0o755, exist_ok=True)
    for name in os.listdir(ca_dir):
      if CA_FILE_RE.match(name):
        os.unlink(os.path.join(ca_dir, name))
    for i, pem in enumerate(ca_list):
      writeAtomic(os.path.join(ca_dir, '%s.crt' % i), pem + '\n', 0o644)
    # Without --fresh, update-ca-certificates also removes the links of the
    # certificates that are not there anymore.
    self.run([UPDATE_CA_CERTIFICATES])
    self.log('ca-certificate %s' % ' '.join(
      hashlib.sha256(c.encode()).hexdigest()[:12] for c in ca_list))

  def setSlaposOption(self, option_dict):
    """Set options of [slapos] in slapos.cfg, keeping the rest of the file."""
    with open(self.slapos_cfg) as f:
      line_list = f.read().splitlines()
    section = None
    seen = set()
    end_of_slapos = None
    for i, line in enumerate(line_list):
      match = re.match(r'^\[([^\]]+)\]', line)
      if match:
        if section == 'slapos':
          end_of_slapos = i
        section = match.group(1)
        continue
      if section == 'slapos':
        match = re.match(r'^([A-Za-z_]+)\s*=', line)
        if match and match.group(1) in option_dict:
          name = match.group(1)
          line_list[i] = '%s = %s' % (name, option_dict[name])
          seen.add(name)
    if section == 'slapos' and end_of_slapos is None:
      end_of_slapos = len(line_list)
    if end_of_slapos is None:
      raise ApiError('no [slapos] section in %s' % self.slapos_cfg)
    missing = ['%s = %s' % (k, v) for k, v in sorted(option_dict.items())
               if k not in seen]
    line_list[end_of_slapos:end_of_slapos] = missing
    writeAtomic(self.slapos_cfg, '\n'.join(line_list) + '\n', 0o644)

  # Network
  def normaliseNetwork(self, request):
    checkKeys('network', request, ('ipv6-mode', 'static-ipv6', 'dns'))
    mode = request.get('ipv6-mode', 're6st')
    if mode not in IPV6_MODE_LIST:
      raise ApiError('network.ipv6-mode must be one of %s'
        % ', '.join(IPV6_MODE_LIST))
    result = {'ipv6-mode': mode}
    if mode == 'static':
      static = request.get('static-ipv6')
      checkKeys('network.static-ipv6', static, ('address', 'gateway', 'mtu'),
        ('address', 'gateway'))
      try:
        interface = ipaddress.IPv6Interface(
          checkString('static-ipv6.address', static['address'], 64))
      except ValueError as e:
        raise ApiError('static-ipv6.address: %s' % e)
      if '/' not in static['address']:
        raise ApiError('static-ipv6.address must have a prefix length,'
          ' for example 2001:db8::2/56')
      address = interface.ip
      if address.is_link_local or address.is_multicast or address.is_loopback \
          or address.is_unspecified or address.ipv4_mapped:
        raise ApiError('static-ipv6.address must be a global unicast address')
      if interface.network.prefixlen > 64:
        raise ApiError('static-ipv6.address prefix must be /64 or shorter')
      try:
        gateway = ipaddress.IPv6Address(
          checkString('static-ipv6.gateway', static['gateway'], 64))
      except ValueError as e:
        raise ApiError('static-ipv6.gateway: %s' % e)
      if gateway == address:
        raise ApiError('static-ipv6.gateway must differ from the address')
      if not gateway.is_link_local and gateway not in interface.network:
        raise ApiError('static-ipv6.gateway must be link-local or inside %s'
          % interface.network)
      static_result = {
        'address': interface.with_prefixlen,
        'gateway': str(gateway),
      }
      if 'mtu' in static:
        static_result['mtu'] = checkInt('static-ipv6.mtu', static['mtu'],
          MTU_MIN, MTU_MAX)
      result['static-ipv6'] = static_result
    # In re6st mode, the panel can send static-ipv6 too: ignore it.
    dns = request.get('dns', {'mode': 'default'})
    checkKeys('network.dns', dns, ('mode', 'server-list'), ('mode',))
    if dns['mode'] not in DNS_MODE_LIST:
      raise ApiError('dns.mode must be one of %s' % ', '.join(DNS_MODE_LIST))
    dns_result = {'mode': dns['mode']}
    if dns['mode'] == 'manual':
      server_list = dns.get('server-list')
      if not isinstance(server_list, list) or \
          not 1 <= len(server_list) <= MAX_DNS_SERVER:
        raise ApiError('dns.server-list must have from 1 to %s entries'
          % MAX_DNS_SERVER)
      normalised = []
      for server in server_list:
        try:
          normalised.append(str(ipaddress.ip_address(
            checkString('dns.server-list entry', server, 64))))
        except ValueError as e:
          raise ApiError('dns.server-list: %s' % e)
      dns_result['server-list'] = normalised
    result['dns'] = dns_result
    return result

  def renderNetwork(self, network, interface):
    """Return {relative path below /run/systemd: content}."""
    file_dict = {}
    use_dns = 'yes' if network['dns']['mode'] == 'dhcp' else 'no'
    if network['ipv6-mode'] == 'static':
      static = network['static-ipv6']
      link = '\n[Link]\nMTUBytes=%s\n' % static['mtu'] if 'mtu' in static else ''
      # Same DHCP client identifier as the .network file of the bond, so
      # that the IPv4 lease stays the same
      client_identifier = 'ClientIdentifier=mac\n' \
        if self.isBond(interface) else ''
      file_dict['network/%s%s.network' % (NETWORK_FILE_PREFIX, interface)] = (
        '# Generated by /opt/ors-config. Do not edit.\n'
        '[Match]\n'
        'Name=%(interface)s\n'
        '%(link)s'
        '\n[Network]\n'
        'DHCP=ipv4\n'
        'DNSSEC=no\n'
        'IPv6AcceptRA=no\n'
        'LinkLocalAddressing=ipv6\n'
        'KeepConfiguration=yes\n'
        'Address=%(address)s\n'
        'Gateway=%(gateway)s\n'
        '\n[DHCPv4]\n'
        'UseDNS=%(use_dns)s\n'
        '%(client_identifier)s'
        % dict(static, interface=interface, link=link, use_dns=use_dns,
               client_identifier=client_identifier))
    if network['dns']['mode'] == 'dhcp':
      file_dict['network/%s/%s' % (self.dhcpDropinDir(interface),
                                   DNS_DROPIN)] = (
        '# Generated by /opt/ors-config. Do not edit.\n'
        '[Network]\n'
        'KeepConfiguration=yes\n'
        '\n[DHCPv4]\n'
        'UseDNS=yes\n')
      # Drop the global servers of resolved.conf so that DHCP servers are used
      file_dict['resolved.conf.d/%s' % DNS_DROPIN] = (
        '# Generated by /opt/ors-config. Do not edit.\n'
        '[Resolve]\n'
        'DNS=\n')
    elif network['dns']['mode'] == 'manual':
      file_dict['resolved.conf.d/%s' % DNS_DROPIN] = (
        '# Generated by /opt/ors-config. Do not edit.\n'
        '[Resolve]\n'
        'DNS=\n'
        'DNS=%s\n' % ' '.join(network['dns']['server-list']))
    return file_dict

  def networkWarningList(self, network):
    warning_list = []
    if network['ipv6-mode'] == 'static':
      parser = self.readSlaposConfig()
      prefixshift = int(self.slapformatOption(parser, 'ipv6_prefixshift', 16))
      prefixlen = ipaddress.IPv6Interface(
        network['static-ipv6']['address']).network.prefixlen
      longest = requiredPrefixLength(prefixshift)
      if prefixlen > longest:
        warning_list.append(
          'static IPv6 prefix /%s is too small for the partitions:'
          ' with ipv6_prefixshift = %s, slapos format needs /%s or shorter'
          % (prefixlen, prefixshift, longest))
    return warning_list

  # Files in /run
  def runFilePath(self, relative):
    return self.path('run/systemd', relative)

  def managedRunFileList(self):
    """Relative paths of the files that ors-config owns below /run/systemd."""
    result = []
    candidate_list = ['resolved.conf.d/%s' % DNS_DROPIN]
    try:
      for name in sorted(os.listdir(self.network_run)):
        if name.startswith(NETWORK_FILE_PREFIX) and name.endswith('.network'):
          result.append('network/' + name)
        elif name == DHCP_DROPIN_DIR or (name.endswith('.network.d')
            and name.startswith(BOND_NETWORK_FILE.split('%')[0])):
          candidate_list.append('network/%s/%s' % (name, DNS_DROPIN))
    except OSError:
      pass
    for relative in candidate_list:
      if os.path.exists(self.runFilePath(relative)):
        result.append(relative)
    return result

  def installRunFiles(self, file_dict):
    """Write the network files to /run. Return True if a file changed."""
    changed = False
    for relative in self.managedRunFileList():
      if relative not in file_dict:
        os.unlink(self.runFilePath(relative))
        changed = True
    for relative, content in file_dict.items():
      if readFile(self.runFilePath(relative)) != content:
        writeAtomic(self.runFilePath(relative), content)
        changed = True
    return changed

  def reloadNetwork(self):
    # networkctl reload reconfigures only the interfaces whose .network files
    # changed. No explicit "networkctl reconfigure": it would also reconfigure
    # an interface without a change.
    self.run(['networkctl', 'reload'])
    self.run(['systemctl', 'restart', 'systemd-resolved.service'])

  def setRe6st(self, mode, persistent):
    if mode == 're6st':
      if persistent:
        self.run(['systemctl', 'enable', 're6stnet.service'])
      self.run(['systemctl', 'start', 're6stnet.service'])
    else:
      if persistent:
        self.run(['systemctl', 'disable', 're6stnet.service'])
      self.run(['systemctl', 'stop', 're6stnet.service'])

  # Configuration: network and slapos node together
  def normaliseRequest(self, request):
    """Return (normalised request without secrets, network, slapos).

    A missing network section keeps the committed network configuration. An
    empty slapos field keeps the committed value.
    """
    checkKeys('request', request,
      ('network', 'slapos', 'confirm-timeout-minutes', 'revision', 'confirm'))
    committed_request, _, _ = self.readStore('committed')
    network = request.get('network')
    if network is None:
      network = (committed_request or {}).get('network', {})
    network = self.normaliseNetwork(network)
    slapos = self.normaliseSlapos(request.get('slapos') or {},
      self.committedSlapos())
    normalised = {
      'network': network,
      'slapos': self.publicSlapos(slapos),
      'revision': checkInt('revision', request.get('revision', 0), 0, 1 << 30),
    }
    return normalised, slapos

  @staticmethod
  def configurationHash(normalised):
    return hashlib.sha256(json.dumps(normalised, sort_keys=True)
      .encode()).hexdigest()[:12]

  def committedMode(self, state):
    committed = state['committed']
    return committed['ipv6-mode'] if committed else 're6st'

  def stopRollbackTimer(self):
    for unit in (ROLLBACK_UNIT + '.timer', ROLLBACK_UNIT + '.service'):
      with contextlib.suppress(ApiError):
        self.run(['systemctl', 'stop', unit])
      with contextlib.suppress(ApiError):
        self.run(['systemctl', 'reset-failed', unit])

  def startRollbackTimer(self, configuration_hash, timeout_minutes):
    self.stopRollbackTimer()
    self.run(['systemd-run', '--unit=' + ROLLBACK_UNIT,
      '--on-active=%dmin' % timeout_minutes,
      '--timer-property=AccuracySec=1s',
      os.path.join(LIB_DIR, 'rollback'), configuration_hash])

  def apply(self, request):
    interface = self.checkPrecondition()
    if not isinstance(request, dict):
      raise ApiError('request must be an object')
    confirm = checkString('confirm', request.get('confirm', ''), 64)
    timeout = checkInt('confirm-timeout-minutes',
      request.get('confirm-timeout-minutes', TIMEOUT_DEFAULT),
      TIMEOUT_MIN, TIMEOUT_MAX)
    with self.lock():
      normalised, slapos = self.normaliseRequest(request)
      network = normalised['network']
      configuration_hash = self.configurationHash(normalised)
      warning_list = self.networkWarningList(network)
      file_dict = self.renderNetwork(network, interface)
      state = self.readState()
      committed = state['committed']
      pending = state['pending']
      if committed and committed['hash'] == configuration_hash:
        if pending:
          # The user went back to the committed configuration
          self._rollback(state, reject=False)
        status = 'committed'
      elif pending and pending['hash'] == configuration_hash:
        if confirm == configuration_hash:
          self._confirm(state)
          status = 'committed'
        else:
          status = 'pending'
      elif configuration_hash in state['rejected-list']:
        status = 'rejected'
      elif self.isCommittedEquivalent(state, network['ipv6-mode'], file_dict,
                                      slapos):
        # Same files and same mode as the committed configuration: nothing
        # can break, so commit without a confirmation.
        if pending:
          self._rollback(state, reject=False)
        self.writeStore('committed', normalised, file_dict, slapos)
        state['committed'] = {
          'hash': configuration_hash,
          'ipv6-mode': network['ipv6-mode'],
        }
        self.writeState(state)
        self.log('apply %s equivalent to the committed one'
          % configuration_hash)
        status = 'committed'
      else:
        self.writeStore('pending', normalised, file_dict, slapos)
        state['pending'] = {
          'hash': configuration_hash,
          'ipv6-mode': network['ipv6-mode'],
          'deadline': int(self.now()) + timeout * 60,
        }
        self.writeState(state)
        self.log('apply %s %s' % (configuration_hash,
          json.dumps(normalised, sort_keys=True)))
        self.startRollbackTimer(configuration_hash, timeout)
        self.installConfiguration(file_dict, slapos, network['ipv6-mode'])
        status = 'pending'
    return self.applyResult(configuration_hash, status, warning_list)

  def installConfiguration(self, file_dict, slapos, mode):
    if self.installRunFiles(file_dict):
      self.reloadNetwork()
    self.setRe6st(mode, persistent=False)
    self.installSlapos(slapos)

  def isCommittedEquivalent(self, state, mode, file_dict, slapos):
    _, committed_file_dict, committed_slapos = self.readStore('committed')
    return self.committedMode(state) == mode and \
      (committed_file_dict or {}) == file_dict and committed_slapos == slapos

  def applyResult(self, configuration_hash, status, warning_list):
    state = self.readState()
    result = {
      'hash': configuration_hash,
      'status': status,
      'warning-list': warning_list,
    }
    if status == 'pending':
      result['deadline'] = state['pending']['deadline']
    elif status == 'rejected':
      result['warning-list'] = warning_list + [
        'configuration %s was rolled back because it was not confirmed in'
        ' time; change it or increase revision to try again'
        % configuration_hash]
    return result

  def _confirm(self, state):
    pending = state['pending']
    previous_mode = self.committedMode(state)
    self.stopRollbackTimer()
    request, file_dict, slapos = self.readStore('pending')
    self.writeStore('committed', request, file_dict, slapos)
    shutil.rmtree(self.storeDir('pending'))
    state['committed'] = {
      'hash': pending['hash'],
      'ipv6-mode': pending['ipv6-mode'],
    }
    state['pending'] = None
    self.writeState(state)
    self.log('confirm %s' % pending['hash'])
    self.setRe6st(pending['ipv6-mode'], persistent=True)
    if previous_mode != pending['ipv6-mode'] or pending['ipv6-mode'] == 'static':
      # The partitions take their IPv6 addresses from the new prefix
      self.run(['systemd-run', '--unit=%s-%d' % (FORMAT_UNIT, self.now()),
        '--no-block', SLAPOS_BIN, 'node', 'format', '--now'])

  def confirm(self, configuration_hash):
    self.checkPrecondition()
    with self.lock():
      state = self.readState()
      pending = state['pending']
      if not pending or pending['hash'] != configuration_hash:
        raise ApiError('%s is not the pending configuration'
          % configuration_hash)
      self._confirm(state)
    return {'hash': configuration_hash, 'status': 'committed'}

  def rollback(self, configuration_hash):
    with self.lock():
      state = self.readState()
      pending = state['pending']
      if not pending or pending['hash'] != configuration_hash:
        return {'hash': configuration_hash, 'status': 'not-pending'}
      # This runs inside the rollback unit: do not stop it
      self._rollback(state, reject=True, stop_timer=False)
    return {'hash': configuration_hash, 'status': 'rejected'}

  def _rollback(self, state, reject, stop_timer=True):
    configuration_hash = state['pending']['hash']
    if stop_timer:
      self.stopRollbackTimer()
    state['pending'] = None
    if reject:
      rejected_list = [h for h in state['rejected-list']
                       if h != configuration_hash]
      state['rejected-list'] = (rejected_list
        + [configuration_hash])[-MAX_REJECTED:]
    self.writeState(state)
    self.log('rollback %s reject=%s' % (configuration_hash, reject))
    _, file_dict, _ = self.readStore('committed')
    self.installConfiguration(file_dict or {}, self.committedSlapos(),
      self.committedMode(state))

  def restore(self):
    """Restore the committed configuration. Run at boot, before networkd."""
    with self.lock():
      state = self.readState()
      _, file_dict, _ = self.readStore('committed')
      self.installRunFiles(file_dict or {})
      if state['pending']:
        # A reboot cancels the pending configuration
        self.log('restore: drop pending %s' % state['pending']['hash'])
        state['pending'] = None
        self.writeState(state)
        self.installSlapos(self.committedSlapos())
    return {'status': 'restored'}

  # Status
  def slaposStatus(self):
    parser = self.readSlaposConfig()
    result = {
      'master-url': parser.get('slapos', 'master_url'),
      'computer-id': parser.get('slapos', 'computer_id'),
    }
    certificate = readFile(self.slaposFilePath(parser, 'cert_file'))
    if certificate:
      with contextlib.suppress(ApiError):
        result['certificate-subject'] = self.run([OPENSSL, 'x509', '-noout',
          '-subject', '-nameopt', 'RFC2253'], input=certificate
          ).strip().split('=', 1)[-1]
        result['certificate-not-after'] = self.run([OPENSSL, 'x509',
          '-noout', '-enddate'], input=certificate).strip().split('=', 1)[-1]
    ca_subject_list = []
    for pem in self.currentCaCertificateList():
      with contextlib.suppress(ApiError):
        ca_subject_list.append(self.run([OPENSSL, 'x509', '-noout',
          '-subject', '-nameopt', 'RFC2253'], input=pem
          ).strip().split('=', 1)[-1])
    result['ca-certificate-subject-list'] = ca_subject_list
    return result

  def status(self):
    result = {}
    try:
      self.checkPrecondition()
    except ApiError as e:
      result['error'] = str(e)
    state = self.readState()
    result['ipv6-mode'] = self.committedMode(state)
    result['committed-hash'] = (state['committed'] or {}).get('hash', '')
    result['pending'] = state['pending']
    result['rejected-hash-list'] = state['rejected-list']
    committed_request, _, _ = self.readStore('committed')
    result['dns-mode'] = (committed_request or {}).get('network', {}).get(
      'dns', {}).get('mode', 'default')
    for name in ('is-active', 'is-enabled'):
      try:
        value = self.run(['systemctl', name, 're6stnet.service']).strip()
      except ApiError as e:
        value = str(e).rsplit(':', 1)[-1].strip() or 'unknown'
      result['re6stnet-' + name] = value
    interface_list = self.networkPortList()
    port_dict = {}
    try:
      for link in json.loads(self.run(['ip', '-j', 'address', 'show'])):
        if link.get('ifname') in interface_list:
          port_dict[link['ifname']] = {
            'carrier': 'LOWER_UP' in link.get('flags', []),
            'mtu': link.get('mtu'),
            'address-list': ['%s/%s' % (a['local'], a['prefixlen'])
              for a in link.get('addr_info', [])
              if a.get('scope') == 'global'],
          }
    except (ApiError, ValueError) as e:
      result.setdefault('warning-list', []).append(str(e))
    result['port-dict'] = port_dict
    route_list = []
    for family in ('-4', '-6'):
      with contextlib.suppress(ApiError, ValueError):
        for route in json.loads(self.run(['ip', '-j', family, 'route', 'show',
                                          'default'])):
          route_list.append({
            'from': route.get('from', ''),
            'gateway': route.get('gateway', ''),
            'dev': route.get('dev', ''),
          })
    result['default-route-list'] = route_list
    resolv = readFile(self.path('run/systemd/resolve/resolv.conf'), '')
    result['dns-server-list'] = [line.split()[1]
      for line in resolv.splitlines()
      if line.startswith('nameserver') and len(line.split()) > 1]
    result['slapos'] = self.slaposStatus()
    return result


def readRequest():
  data = sys.stdin.read(MAX_INPUT_SIZE + 1)
  if len(data) > MAX_INPUT_SIZE:
    raise ApiError('request is larger than %s bytes' % MAX_INPUT_SIZE)
  try:
    return json.loads(data)
  except ValueError as e:
    raise ApiError('request is not valid JSON: %s' % e)


def main(command, argv=None):
  """Entry point of the commands in /opt/ors-config."""
  os.umask(0o022)
  api = OrsConfig()
  try:
    if command == 'status':
      result = api.status()
    elif command == 'apply':
      result = api.apply(readRequest())
    elif command in ('confirm', 'rollback'):
      parser = argparse.ArgumentParser(prog=command)
      parser.add_argument('hash')
      args = parser.parse_args(argv)
      if not re.match(r'^[0-9a-f]{12}$', args.hash):
        raise ApiError('invalid hash')
      if command == 'confirm':
        result = api.confirm(args.hash)
      else:
        result = api.rollback(args.hash)
    elif command == 'restore':
      result = api.restore()
    else:
      raise ApiError('unknown command %s' % command)
  except ApiError as e:
    json.dump({'error': str(e)}, sys.stdout)
    sys.stdout.write('\n')
    return 1
  json.dump(result, sys.stdout, indent=2, sort_keys=True)
  sys.stdout.write('\n')
  return 0
