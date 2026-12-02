# ORS root API: configuration of the network and of the slapos node.
#
# The commands in /opt/ors-config call this module as root through sudo. The
# callers are SlapOS partitions, so every input is untrusted:
#  - the request is JSON on stdin, of limited size, validated field by field,
#  - unknown fields are refused,
#  - no value from the request reaches a shell.
#
# Network changes follow a "try then confirm" model:
#  - the committed configuration is kept in /var/lib/ors-config/committed and
#    copied to /run at boot by ors-config-network.service,
#  - a new configuration is written to /run only (volatile) and a systemd timer
#    restores the committed configuration if the user does not confirm it,
#  - IPv4 DHCP and IPv6 link-local addressing stay enabled on every physical
#    port, whatever the request.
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
        datetime.datetime.utcfromtimestamp(self.now()).isoformat(),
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

  def physicalInterfaceList(self):
    try:
      name_list = os.listdir(self.path('sys/class/net'))
    except OSError:
      return []
    return sorted(n for n in name_list if self.isPhysicalInterface(n))

  def checkPrecondition(self):
    """Return the IPv6 interface of slapos, or raise if it is not physical."""
    interface = self.ipv6Interface()
    if interface == 'lo':
      raise ApiError('re6st/slapos IPv6 is still on lo;'
        ' move it to the physical interface first')
    if not self.isPhysicalInterface(interface):
      raise ApiError('the slapos IPv6 interface %r is not a physical'
        ' interface' % interface)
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

  # Network request
  def normaliseNetworkRequest(self, request):
    checkKeys('network', request,
      ('ipv6-mode', 'static-ipv6', 'dns', 'confirm-timeout-minutes',
       'revision', 'confirm'),
      ('ipv6-mode',))
    mode = request['ipv6-mode']
    if mode not in IPV6_MODE_LIST:
      raise ApiError('ipv6-mode must be one of %s' % ', '.join(IPV6_MODE_LIST))
    result = {
      'ipv6-mode': mode,
      'revision': checkInt('revision', request.get('revision', 0), 0, 1 << 30),
    }
    if mode == 'static':
      static = request.get('static-ipv6')
      checkKeys('static-ipv6', static, ('address', 'gateway', 'mtu'),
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
    elif 'static-ipv6' in request:
      # The panel can send the section while re6st is selected: ignore it.
      pass
    dns = request.get('dns', {'mode': 'default'})
    checkKeys('dns', dns, ('mode', 'server-list'), ('mode',))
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

  @staticmethod
  def networkHash(normalised):
    return hashlib.sha256(json.dumps(normalised, sort_keys=True)
      .encode()).hexdigest()[:12]

  def renderNetwork(self, normalised, interface):
    """Return {relative path below /run/systemd: content}."""
    file_dict = {}
    use_dns = 'yes' if normalised['dns']['mode'] == 'dhcp' else 'no'
    if normalised['ipv6-mode'] == 'static':
      static = normalised['static-ipv6']
      link = '\n[Link]\nMTUBytes=%s\n' % static['mtu'] if 'mtu' in static else ''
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
        % dict(static, interface=interface, link=link, use_dns=use_dns))
    if normalised['dns']['mode'] == 'dhcp':
      file_dict['network/%s/%s' % (DHCP_DROPIN_DIR, DNS_DROPIN)] = (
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
    elif normalised['dns']['mode'] == 'manual':
      file_dict['resolved.conf.d/%s' % DNS_DROPIN] = (
        '# Generated by /opt/ors-config. Do not edit.\n'
        '[Resolve]\n'
        'DNS=\n'
        'DNS=%s\n' % ' '.join(normalised['dns']['server-list']))
    return file_dict

  def networkWarningList(self, normalised):
    warning_list = []
    if normalised['ipv6-mode'] == 'static':
      parser = self.readSlaposConfig()
      prefixshift = int(self.slapformatOption(parser, 'ipv6_prefixshift', 16))
      prefixlen = ipaddress.IPv6Interface(
        normalised['static-ipv6']['address']).network.prefixlen
      longest = requiredPrefixLength(prefixshift)
      if prefixlen > longest:
        warning_list.append(
          'static IPv6 prefix /%s is too small for the partitions:'
          ' with ipv6_prefixshift = %s, slapos format needs /%s or shorter'
          % (prefixlen, prefixshift, longest))
    return warning_list

  # Files in /run and in the stores
  def runFilePath(self, relative):
    return self.path('run/systemd', relative)

  def managedRunFileList(self):
    """Relative paths of the files that ors-config owns below /run/systemd."""
    result = []
    try:
      for name in os.listdir(self.network_run):
        if name.startswith(NETWORK_FILE_PREFIX) and name.endswith('.network'):
          result.append('network/' + name)
    except OSError:
      pass
    for relative in ('network/%s/%s' % (DHCP_DROPIN_DIR, DNS_DROPIN),
                     'resolved.conf.d/%s' % DNS_DROPIN):
      if os.path.exists(self.runFilePath(relative)):
        result.append(relative)
    return result

  def writeStore(self, name, file_dict, normalised):
    store = self.storeDir(name)
    if os.path.isdir(store):
      shutil.rmtree(store)
    os.makedirs(store, mode=0o700)
    writeAtomic(os.path.join(store, 'request.json'),
      json.dumps(normalised, sort_keys=True), 0o600)
    writeAtomic(os.path.join(store, 'files.json'),
      json.dumps(file_dict, sort_keys=True), 0o600)

  def readStore(self, name):
    store = self.storeDir(name)
    files = readFile(os.path.join(store, 'files.json'))
    request = readFile(os.path.join(store, 'request.json'))
    if files is None or request is None:
      return None, {}
    return json.loads(request), json.loads(files)

  def installRunFiles(self, file_dict):
    for relative in self.managedRunFileList():
      if relative not in file_dict:
        os.unlink(self.runFilePath(relative))
    for relative, content in file_dict.items():
      writeAtomic(self.runFilePath(relative), content)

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

  def committedMode(self, state):
    committed = state['committed']
    return committed['ipv6-mode'] if committed else 're6st'

  def stopRollbackTimer(self):
    for unit in (ROLLBACK_UNIT + '.timer', ROLLBACK_UNIT + '.service'):
      with contextlib.suppress(ApiError):
        self.run(['systemctl', 'stop', unit])
      with contextlib.suppress(ApiError):
        self.run(['systemctl', 'reset-failed', unit])

  def startRollbackTimer(self, network_hash, timeout_minutes):
    self.stopRollbackTimer()
    self.run(['systemd-run', '--unit=' + ROLLBACK_UNIT,
      '--on-active=%dmin' % timeout_minutes,
      '--timer-property=AccuracySec=1s',
      os.path.join(LIB_DIR, 'network-rollback'), network_hash])

  # Network commands
  def networkApply(self, request):
    interface = self.checkPrecondition()
    if not isinstance(request, dict):
      raise ApiError('network request must be an object')
    confirm = checkString('confirm', request.get('confirm', ''), 64)
    timeout = checkInt('confirm-timeout-minutes',
      request.get('confirm-timeout-minutes', TIMEOUT_DEFAULT),
      TIMEOUT_MIN, TIMEOUT_MAX)
    normalised = self.normaliseNetworkRequest(request)
    network_hash = self.networkHash(normalised)
    warning_list = self.networkWarningList(normalised)
    with self.lock():
      state = self.readState()
      committed = state['committed']
      pending = state['pending']
      if committed and committed['hash'] == network_hash:
        if pending:
          # The user went back to the committed configuration
          self._rollback(state, reject=False)
        status = 'committed'
      elif pending and pending['hash'] == network_hash:
        if confirm == network_hash:
          self._confirm(state, interface)
          status = 'committed'
        else:
          status = 'pending'
      elif network_hash in state['rejected-list']:
        status = 'rejected'
      elif self.isCommittedEquivalent(state, normalised, interface):
        # Same files and same mode as the committed configuration: nothing
        # can break, so commit without a confirmation.
        if pending:
          self._rollback(state, reject=False)
        self.writeStore('committed',
          self.renderNetwork(normalised, interface), normalised)
        state['committed'] = {
          'hash': network_hash,
          'ipv6-mode': normalised['ipv6-mode'],
          'interface': interface,
        }
        self.writeState(state)
        self.log('network-apply %s equivalent to the committed one'
          % network_hash)
        status = 'committed'
      else:
        file_dict = self.renderNetwork(normalised, interface)
        self.writeStore('pending', file_dict, normalised)
        state['pending'] = {
          'hash': network_hash,
          'ipv6-mode': normalised['ipv6-mode'],
          'interface': interface,
          'deadline': int(self.now()) + timeout * 60,
        }
        self.writeState(state)
        self.log('network-apply %s %s' % (network_hash, json.dumps(normalised,
          sort_keys=True)))
        self.startRollbackTimer(network_hash, timeout)
        self.installRunFiles(file_dict)
        self.reloadNetwork()
        self.setRe6st(normalised['ipv6-mode'], persistent=False)
        status = 'pending'
    return self.networkResult(network_hash, status, warning_list)

  def isCommittedEquivalent(self, state, normalised, interface):
    _, committed_file_dict = self.readStore('committed')
    return self.committedMode(state) == normalised['ipv6-mode'] and \
      committed_file_dict == self.renderNetwork(normalised, interface)

  def networkResult(self, network_hash, status, warning_list):
    state = self.readState()
    result = {
      'hash': network_hash,
      'status': status,
      'warning-list': warning_list,
    }
    if status == 'pending':
      result['deadline'] = state['pending']['deadline']
    elif status == 'rejected':
      result['warning-list'] = warning_list + [
        'configuration %s was rolled back because it was not confirmed in'
        ' time; change it or increase revision to try again' % network_hash]
    return result

  def _confirm(self, state, interface):
    pending = state['pending']
    previous_mode = self.committedMode(state)
    self.stopRollbackTimer()
    request, file_dict = self.readStore('pending')
    self.writeStore('committed', file_dict, request)
    state['committed'] = {
      'hash': pending['hash'],
      'ipv6-mode': pending['ipv6-mode'],
      'interface': pending['interface'],
    }
    state['pending'] = None
    self.writeState(state)
    self.log('network-confirm %s' % pending['hash'])
    self.setRe6st(pending['ipv6-mode'], persistent=True)
    if previous_mode != pending['ipv6-mode'] or pending['ipv6-mode'] == 'static':
      # The partitions take their IPv6 addresses from the new prefix
      self.run(['systemd-run', '--unit=%s-%d' % (FORMAT_UNIT, self.now()),
        '--no-block', SLAPOS_BIN, 'node', 'format', '--now'])

  def networkConfirm(self, network_hash):
    interface = self.checkPrecondition()
    with self.lock():
      state = self.readState()
      pending = state['pending']
      if not pending or pending['hash'] != network_hash:
        raise ApiError('%s is not the pending configuration' % network_hash)
      self._confirm(state, interface)
    return {'hash': network_hash, 'status': 'committed'}

  def networkRollback(self, network_hash):
    with self.lock():
      state = self.readState()
      pending = state['pending']
      if not pending or pending['hash'] != network_hash:
        return {'hash': network_hash, 'status': 'not-pending'}
      # This runs inside the rollback unit: do not stop it
      self._rollback(state, reject=True, stop_timer=False)
    return {'hash': network_hash, 'status': 'rejected'}

  def _rollback(self, state, reject, stop_timer=True):
    pending = state['pending']
    network_hash = pending['hash']
    if stop_timer:
      self.stopRollbackTimer()
    self.restoreCommitted(state)
    state['pending'] = None
    if reject:
      rejected_list = [h for h in state['rejected-list'] if h != network_hash]
      state['rejected-list'] = (rejected_list + [network_hash])[-MAX_REJECTED:]
    self.writeState(state)
    self.log('network-rollback %s reject=%s' % (network_hash, reject))
    self.reloadNetwork()
    self.setRe6st(self.committedMode(state), persistent=False)

  def restoreCommitted(self, state):
    _, file_dict = self.readStore('committed')
    self.installRunFiles(file_dict)

  def networkRestore(self):
    """Copy the committed configuration to /run. Run at boot."""
    with self.lock():
      state = self.readState()
      self.restoreCommitted(state)
      if state['pending']:
        # A reboot cancels the pending configuration
        state['pending'] = None
        self.writeState(state)
    return {'status': 'restored'}

  # slapos node configuration
  def slaposApply(self, request):
    checkKeys('slapos', request, ('master-url', 'certificate', 'key'))
    master_url = checkString('master-url', request.get('master-url', ''), 512)
    certificate = checkString('certificate', request.get('certificate', ''),
      16384).strip()
    key = checkString('key', request.get('key', ''), 16384).strip()
    if master_url:
      if any(c.isspace() for c in master_url):
        raise ApiError('master-url must not contain spaces')
      split = urlsplit(master_url)
      if split.scheme not in ('http', 'https') or not split.netloc:
        raise ApiError('master-url must be an http or https URL')
    with self.lock():
      parser = self.readSlaposConfig()
      cert_path = self.path(parser.get('slapos', 'cert_file').lstrip('/'))
      key_path = self.path(parser.get('slapos', 'key_file').lstrip('/'))
      current_url = parser.get('slapos', 'master_url')
      current_cert = (readFile(cert_path) or '').strip()
      current_key = (readFile(key_path) or '').strip()
      new_url = master_url or current_url
      new_cert = certificate or current_cert
      new_key = key or current_key
      if (new_url, new_cert, new_key) == (current_url, current_cert,
                                          current_key):
        return self.slaposResult('unchanged')
      computer_id = parser.get('slapos', 'computer_id')
      if new_cert != current_cert or new_key != current_key:
        computer_id = self.checkCertificate(new_cert, new_key)
      backup = self.path('etc/opt/slapos/ors-config-backup',
        datetime.datetime.utcfromtimestamp(self.now()).strftime(
          '%Y%m%dT%H%M%S'))
      os.makedirs(backup, mode=0o700, exist_ok=True)
      for path in (self.slapos_cfg, cert_path, key_path):
        if os.path.exists(path):
          shutil.copy2(path, backup)
      if new_cert != current_cert:
        writeAtomic(cert_path, new_cert + '\n', 0o644)
      if new_key != current_key:
        writeAtomic(key_path, new_key + '\n', 0o600)
      self.setSlaposOption({'master_url': new_url, 'computer_id': computer_id})
      self.log('slapos-apply master_url=%s computer_id=%s backup=%s' % (
        new_url, computer_id, backup))
      bouture_configure = self.path(BOUTURE_CONFIGURE.lstrip('/'))
      if os.path.exists(bouture_configure):
        self.run([BOUTURE_CONFIGURE])
    return self.slaposResult('changed')

  def checkCertificate(self, certificate, key):
    try:
      cert_public = self.run([OPENSSL, 'x509', '-noout', '-pubkey'],
        input=certificate)
      key_public = self.run([OPENSSL, 'pkey', '-pubout'], input=key)
    except ApiError:
      raise ApiError('certificate or key is not a valid PEM')
    if cert_public.strip() != key_public.strip():
      raise ApiError('certificate and key do not match')
    subject = self.run([OPENSSL, 'x509', '-noout', '-subject', '-nameopt',
      'RFC2253'], input=certificate)
    common_name = ''
    for part in subject.strip().split('=', 1)[-1].split(','):
      if part.startswith('CN='):
        common_name = part[3:]
    match = COMPUTER_ID_RE.search(common_name)
    if not match:
      raise ApiError('certificate common name %r does not end with a'
        ' COMP-NNNN computer reference' % common_name)
    return match.group(1)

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

  def slaposResult(self, status):
    parser = self.readSlaposConfig()
    result = {
      'status': status,
      'master-url': parser.get('slapos', 'master_url'),
      'computer-id': parser.get('slapos', 'computer_id'),
    }
    certificate = readFile(self.path(
      parser.get('slapos', 'cert_file').lstrip('/')))
    if certificate:
      with contextlib.suppress(ApiError):
        result['certificate-subject'] = self.run([OPENSSL, 'x509', '-noout',
          '-subject', '-nameopt', 'RFC2253'], input=certificate
          ).strip().split('=', 1)[-1]
        result['certificate-not-after'] = self.run([OPENSSL, 'x509',
          '-noout', '-enddate'], input=certificate).strip().split('=', 1)[-1]
    return result

  # Status
  def status(self):
    result = {}
    try:
      result['ipv6-interface'] = self.checkPrecondition()
    except ApiError as e:
      result['error'] = str(e)
      result['ipv6-interface'] = self.ipv6Interface()
    state = self.readState()
    result['ipv6-mode'] = self.committedMode(state)
    result['committed-hash'] = (state['committed'] or {}).get('hash', '')
    result['pending'] = state['pending']
    result['rejected-hash-list'] = state['rejected-list']
    committed_request, _ = self.readStore('committed')
    result['dns-mode'] = (committed_request or {}).get('dns', {}).get(
      'mode', 'default')
    for name in ('is-active', 'is-enabled'):
      try:
        value = self.run(['systemctl', name, 're6stnet.service']).strip()
      except ApiError as e:
        value = str(e).rsplit(':', 1)[-1].strip() or 'unknown'
      result['re6stnet-' + name] = value
    interface_list = self.physicalInterfaceList()
    address_dict = {}
    try:
      for link in json.loads(self.run(['ip', '-j', 'address', 'show'])):
        if link.get('ifname') in interface_list:
          address_dict[link['ifname']] = {
            'state': link.get('operstate'),
            'mtu': link.get('mtu'),
            'address-list': ['%s/%s' % (a['local'], a['prefixlen'])
              for a in link.get('addr_info', [])
              if a.get('scope') == 'global'],
          }
    except (ApiError, ValueError) as e:
      result.setdefault('warning-list', []).append(str(e))
    result['interface-dict'] = address_dict
    route_list = []
    for family in ('-4', '-6'):
      with contextlib.suppress(ApiError, ValueError):
        for route in json.loads(self.run(['ip', '-j', family, 'route', 'show',
                                          'default'])):
          source = route.get('from')
          route_list.append('%s%s via %s dev %s' % (route.get('dst'),
            ' from %s' % source if source else '',
            route.get('gateway', '-'), route.get('dev', '-')))
    result['default-route-list'] = route_list
    resolv = readFile(self.path('run/systemd/resolve/resolv.conf'), '')
    result['dns-server-list'] = [line.split()[1]
      for line in resolv.splitlines()
      if line.startswith('nameserver') and len(line.split()) > 1]
    result['slapos'] = self.slaposResult('current')
    del result['slapos']['status']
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
    elif command == 'network-apply':
      result = api.networkApply(readRequest())
    elif command == 'slapos-apply':
      result = api.slaposApply(readRequest())
    elif command in ('network-confirm', 'network-rollback'):
      parser = argparse.ArgumentParser(prog=command)
      parser.add_argument('hash')
      args = parser.parse_args(argv)
      if not re.match(r'^[0-9a-f]{12}$', args.hash):
        raise ApiError('invalid hash')
      if command == 'network-confirm':
        result = api.networkConfirm(args.hash)
      else:
        result = api.networkRollback(args.hash)
    elif command == 'network-restore':
      result = api.networkRestore()
    else:
      raise ApiError('unknown command %s' % command)
  except ApiError as e:
    json.dump({'error': str(e)}, sys.stdout)
    sys.stdout.write('\n')
    return 1
  json.dump(result, sys.stdout, indent=2, sort_keys=True)
  sys.stdout.write('\n')
  return 0
