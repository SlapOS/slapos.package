# Unit tests of the ORS root API library.
# Run with: python3 -m unittest discover -s playbook/roles/ors-config/tests

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
  '..', 'files', 'lib'))
import ors_config  # noqa: E402

SLAPOS_CFG = """\
[slapos]
computer_id = COMP-1
master_url = https://slap.example.com/
key_file = /etc/opt/slapos/ssl/key
cert_file = /etc/opt/slapos/ssl/certificate
# a comment
software_root = /opt/slapgrid

[slapformat]
interface_name = %s
partition_amount = 20
ipv6_prefixshift = 7
"""

STATIC_REQUEST = {
  'ipv6-mode': 'static',
  'static-ipv6': {'address': '2001:db8:0:100::2/56', 'gateway': 'fe80::1'},
  'dns': {'mode': 'manual', 'server-list': ['2001:db8::53', '192.0.2.53']},
}


class FakeRunner(object):

  def __init__(self):
    self.call_list = []

  def __call__(self, argv, input=None):
    self.call_list.append(argv)
    if argv[0] == ors_config.OPENSSL:
      return ors_config.runCommand(argv, input=input)
    if argv[:2] == ['ip', '-j']:
      return '[]'
    return ''

  def commandList(self, *prefix):
    return [c for c in self.call_list if c[:len(prefix)] == list(prefix)]


class OrsConfigTestCase(unittest.TestCase):

  interface_name = 'enp2s0'

  def setUp(self):
    self.root = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.root)
    for name in ('enp2s0', 'enp0s31f6'):
      os.makedirs(os.path.join(self.root, 'sys/class/net', name, 'device'))
    os.makedirs(os.path.join(self.root, 'sys/class/net/lo'))
    self.writeFile('etc/opt/slapos/slapos.cfg',
      SLAPOS_CFG % self.interface_name)
    self.writeFile(ors_config.KEEP_CONFIGURATION_DROPIN,
      '[Network]\nKeepConfiguration=yes\n')
    self.time = 1000000
    self.runner = FakeRunner()
    self.api = ors_config.OrsConfig(self.root, self.runner,
      lambda: self.time)

  def writeFile(self, relative, content):
    path = os.path.join(self.root, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
      f.write(content)

  def readFile(self, relative):
    with open(os.path.join(self.root, relative)) as f:
      return f.read()

  def exists(self, relative):
    return os.path.exists(os.path.join(self.root, relative))


class TestPrecondition(OrsConfigTestCase):

  interface_name = 'lo'

  def test_network_apply_refused_on_lo(self):
    with self.assertRaisesRegex(ors_config.ApiError, 'still on lo'):
      self.api.networkApply(STATIC_REQUEST)
    self.assertEqual(self.runner.call_list, [])

  def test_status_reports_lo(self):
    status = self.api.status()
    self.assertIn('still on lo', status['error'])
    self.assertEqual(status['ipv6-interface'], 'lo')


class TestKeepConfiguration(OrsConfigTestCase):

  def test_refused_without_keep_configuration(self):
    os.unlink(os.path.join(self.root, ors_config.KEEP_CONFIGURATION_DROPIN))
    with self.assertRaisesRegex(ors_config.ApiError, 'run the ors playbook'):
      self.api.networkApply(STATIC_REQUEST)
    self.assertEqual(self.runner.call_list, [])


class TestValidation(OrsConfigTestCase):

  def assertRefused(self, request, message):
    with self.assertRaisesRegex(ors_config.ApiError, message):
      self.api.networkApply(request)
    self.assertEqual(self.runner.call_list, [])

  def static(self, **kw):
    request = json.loads(json.dumps(STATIC_REQUEST))
    request['static-ipv6'].update(kw)
    return request

  def test_unknown_field(self):
    self.assertRefused(dict(STATIC_REQUEST, foo=1), 'unknown field')

  def test_bad_mode(self):
    self.assertRefused({'ipv6-mode': 'dhcp'}, 'ipv6-mode')

  def test_address_without_prefix(self):
    self.assertRefused(self.static(address='2001:db8::2'), 'prefix length')

  def test_link_local_address(self):
    self.assertRefused(self.static(address='fe80::2/64'), 'global unicast')

  def test_prefix_longer_than_64(self):
    self.assertRefused(self.static(address='2001:db8::2/96'), '/64 or shorter')

  def test_gateway_off_link(self):
    self.assertRefused(self.static(gateway='2001:db9::1'), 'link-local or inside')

  def test_mtu_range(self):
    self.assertRefused(self.static(mtu=500), 'mtu')
    self.assertRefused(self.static(mtu='1500'), 'mtu')

  def test_dns(self):
    self.assertRefused(dict(STATIC_REQUEST, dns={'mode': 'manual'}),
      'server-list')
    self.assertRefused(dict(STATIC_REQUEST, dns={'mode': 'manual',
      'server-list': ['192.0.2.1'] * 4}), 'server-list')
    self.assertRefused(dict(STATIC_REQUEST, dns={'mode': 'manual',
      'server-list': ['example.com']}), 'server-list')

  def test_timeout_range(self):
    self.assertRefused(dict(STATIC_REQUEST, **{'confirm-timeout-minutes': 1}),
      'confirm-timeout-minutes')

  def test_hash_ignores_confirm_and_timeout(self):
    a = self.api.normaliseNetworkRequest(STATIC_REQUEST)
    b = self.api.normaliseNetworkRequest(dict(STATIC_REQUEST, confirm='x',
      **{'confirm-timeout-minutes': 20}))
    self.assertEqual(self.api.networkHash(a), self.api.networkHash(b))
    c = self.api.normaliseNetworkRequest(dict(STATIC_REQUEST, revision=1))
    self.assertNotEqual(self.api.networkHash(a), self.api.networkHash(c))


class TestNetwork(OrsConfigTestCase):

  network_file = 'run/systemd/network/05-ors-config-enp2s0.network'
  dns_file = 'run/systemd/resolved.conf.d/ors-config.conf'

  def apply(self, request=STATIC_REQUEST, **kw):
    return self.api.networkApply(dict(request, **kw))

  def test_static_pending(self):
    result = self.apply()
    self.assertEqual(result['status'], 'pending')
    self.assertEqual(result['deadline'], self.time + 600)
    self.assertEqual(result['warning-list'], [])
    network = self.readFile(self.network_file)
    self.assertIn('Name=enp2s0\n', network)
    self.assertIn('DHCP=ipv4\n', network)
    self.assertIn('LinkLocalAddressing=ipv6\n', network)
    self.assertIn('Address=2001:db8:0:100::2/56\n', network)
    self.assertIn('Gateway=fe80::1\n', network)
    self.assertIn('DNS=\nDNS=2001:db8::53 192.0.2.53\n',
      self.readFile(self.dns_file))
    # Nothing is persistent before the confirmation
    self.assertEqual(self.runner.commandList('systemctl', 'disable'), [])
    self.assertEqual(self.runner.commandList('systemctl', 'stop',
      're6stnet.service'), [['systemctl', 'stop', 're6stnet.service']])
    self.assertEqual(len(self.runner.commandList('systemd-run',
      '--unit=ors-config-rollback')), 1)
    self.assertEqual(self.runner.commandList('networkctl'),
      [['networkctl', 'reload']])
    # Same request again: no new change
    self.runner.call_list = []
    self.assertEqual(self.apply()['status'], 'pending')
    self.assertEqual(self.runner.call_list, [])

  def test_no_change_is_committed(self):
    # re6st with the default DNS is the configuration of the playbook
    result = self.apply({'ipv6-mode': 're6st', 'dns': {'mode': 'default'}})
    self.assertEqual(result['status'], 'committed')
    self.assertEqual(self.runner.call_list, [])
    self.assertEqual(self.api.readState()['committed']['hash'],
      result['hash'])
    # Same effective configuration with another revision
    self.assertEqual(self.apply({'ipv6-mode': 're6st', 'revision': 3})
      ['status'], 'committed')
    self.assertEqual(self.runner.call_list, [])

  def test_mtu(self):
    request = json.loads(json.dumps(STATIC_REQUEST))
    request['static-ipv6']['mtu'] = 1400
    self.apply(request)
    self.assertIn('[Link]\nMTUBytes=1400\n', self.readFile(self.network_file))

  def test_confirm(self):
    network_hash = self.apply()['hash']
    self.runner.call_list = []
    result = self.apply(confirm=network_hash)
    self.assertEqual(result['status'], 'committed')
    self.assertEqual(self.runner.commandList('systemctl', 'disable'),
      [['systemctl', 'disable', 're6stnet.service']])
    self.assertEqual(len(self.runner.commandList('systemd-run')), 1)
    self.assertIn('format', self.runner.commandList('systemd-run')[0])
    state = self.api.readState()
    self.assertEqual(state['committed']['hash'], network_hash)
    self.assertIsNone(state['pending'])
    # A reboot keeps the committed configuration
    os.unlink(os.path.join(self.root, self.network_file))
    self.api.networkRestore()
    self.assertTrue(self.exists(self.network_file))
    self.assertEqual(self.api.status()['ipv6-mode'], 'static')

  def test_wrong_confirm(self):
    self.apply()
    self.assertEqual(self.apply(confirm='000000000000')['status'], 'pending')

  def test_rollback(self):
    network_hash = self.apply()['hash']
    self.runner.call_list = []
    self.assertEqual(self.api.networkRollback(network_hash)['status'],
      'rejected')
    self.assertFalse(self.exists(self.network_file))
    self.assertFalse(self.exists(self.dns_file))
    self.assertEqual(self.runner.commandList('systemctl', 'start'),
      [['systemctl', 'start', 're6stnet.service']])
    # The rollback runs inside the rollback unit and must not stop it
    self.assertEqual(self.runner.commandList('systemctl', 'stop'), [])
    # The rejected configuration is not applied again
    self.runner.call_list = []
    result = self.apply()
    self.assertEqual(result['status'], 'rejected')
    self.assertEqual(self.runner.call_list, [])
    self.assertEqual(self.apply(revision=1)['status'], 'pending')

  def test_rollback_restores_committed(self):
    dhcp = {'ipv6-mode': 're6st', 'dns': {'mode': 'dhcp'}}
    first = self.apply(dhcp)['hash']
    self.apply(dhcp, confirm=first)
    second = self.apply()['hash']
    self.assertTrue(self.exists(self.network_file))
    self.api.networkRollback(second)
    self.assertFalse(self.exists(self.network_file))
    self.assertIn('UseDNS=yes', self.readFile(
      'run/systemd/network/dhcp.network.d/ors-config.conf'))
    self.assertEqual(self.readFile(self.dns_file),
      '# Generated by /opt/ors-config. Do not edit.\n[Resolve]\nDNS=\n')

  def test_back_to_committed_cancels_pending(self):
    re6st = {'ipv6-mode': 're6st'}
    first = self.apply(re6st)['hash']
    self.apply(re6st, confirm=first)
    second = self.apply()['hash']
    self.assertEqual(self.apply(re6st)['status'], 'committed')
    state = self.api.readState()
    self.assertIsNone(state['pending'])
    self.assertNotIn(second, state['rejected-list'])
    self.assertFalse(self.exists(self.network_file))

  def test_reboot_drops_pending(self):
    self.apply()
    self.api.networkRestore()
    self.assertFalse(self.exists(self.network_file))
    self.assertIsNone(self.api.readState()['pending'])

  def test_rollback_of_other_hash(self):
    self.apply()
    self.assertEqual(self.api.networkRollback('000000000000')['status'],
      'not-pending')
    self.assertTrue(self.exists(self.network_file))

  def test_prefix_warning(self):
    request = json.loads(json.dumps(STATIC_REQUEST))
    request['static-ipv6']['address'] = '2001:db8::2/64'
    warning_list = self.apply(request)['warning-list']
    self.assertEqual(len(warning_list), 1)
    self.assertIn('/56 or shorter', warning_list[0])


class TestSlapos(OrsConfigTestCase):

  def makeCertificate(self, common_name):
    d = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, d)
    subprocess.check_call(['openssl', 'req', '-x509', '-newkey', 'rsa:2048',
      '-nodes', '-subj', '/O=Test/CN=' + common_name, '-days', '1',
      '-keyout', os.path.join(d, 'key'), '-out', os.path.join(d, 'cert')],
      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(os.path.join(d, 'cert')) as c, open(os.path.join(d, 'key')) as k:
      return c.read(), k.read()

  def setUp(self):
    super(TestSlapos, self).setUp()
    cert, key = self.makeCertificate('CERTLOGIN-1-COMP-1')
    self.writeFile('etc/opt/slapos/ssl/certificate', cert)
    self.writeFile('etc/opt/slapos/ssl/key', key)

  def test_unchanged(self):
    self.assertEqual(self.api.slaposApply({})['status'], 'unchanged')

  def test_master_url(self):
    result = self.api.slaposApply({'master-url': 'https://[2001:db8::1]:4000'})
    self.assertEqual(result['status'], 'changed')
    self.assertEqual(result['master-url'], 'https://[2001:db8::1]:4000')
    cfg = self.readFile('etc/opt/slapos/slapos.cfg')
    self.assertIn('master_url = https://[2001:db8::1]:4000\n', cfg)
    self.assertIn('# a comment\n', cfg)
    self.assertIn('interface_name = enp2s0\n', cfg)

  def test_bad_master_url(self):
    for url in ('ftp://x', 'https://x/\n[evil]', 'nothing'):
      with self.assertRaises(ors_config.ApiError):
        self.api.slaposApply({'master-url': url})

  def test_certificate(self):
    cert, key = self.makeCertificate('CERTLOGIN-2-COMP-4657')
    result = self.api.slaposApply({'certificate': cert, 'key': key})
    self.assertEqual(result['computer-id'], 'COMP-4657')
    self.assertIn('CN=CERTLOGIN-2-COMP-4657', result['certificate-subject'])
    mode = os.stat(os.path.join(self.root, 'etc/opt/slapos/ssl/key')).st_mode
    self.assertEqual(mode & 0o777, 0o600)
    backup = os.path.join(self.root, 'etc/opt/slapos/ors-config-backup')
    self.assertEqual(len(os.listdir(backup)), 1)

  def test_certificate_key_mismatch(self):
    cert, _ = self.makeCertificate('CERTLOGIN-2-COMP-2')
    with self.assertRaisesRegex(ors_config.ApiError, 'do not match'):
      self.api.slaposApply({'certificate': cert})

  def test_certificate_without_computer(self):
    cert, key = self.makeCertificate('somebody')
    with self.assertRaisesRegex(ors_config.ApiError, 'COMP-NNNN'):
      self.api.slaposApply({'certificate': cert, 'key': key})

  def test_garbage_certificate(self):
    with self.assertRaisesRegex(ors_config.ApiError, 'valid PEM'):
      self.api.slaposApply({'certificate': 'garbage', 'key': 'garbage'})


if __name__ == '__main__':
  unittest.main()
