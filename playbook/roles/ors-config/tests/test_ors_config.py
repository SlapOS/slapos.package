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

STATIC_NETWORK = {
  'ipv6-mode': 'static',
  'static-ipv6': {'address': '2001:db8:0:100::2/56', 'gateway': 'fe80::1'},
  'dns': {'mode': 'manual', 'server-list': ['2001:db8::53', '192.0.2.53']},
}
STATIC_REQUEST = {'network': STATIC_NETWORK}


def makeCertificate(common_name, ca=False):
  d = tempfile.mkdtemp()
  try:
    subprocess.check_call(['openssl', 'req', '-x509', '-newkey', 'rsa:2048',
      '-addext', 'basicConstraints=critical,CA:%s' % ('TRUE' if ca else 'FALSE'),
      '-nodes', '-subj', '/O=Test/CN=' + common_name, '-days', '1',
      '-keyout', os.path.join(d, 'key'), '-out', os.path.join(d, 'cert')],
      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(os.path.join(d, 'cert')) as c, open(os.path.join(d, 'key')) as k:
      return c.read(), k.read()
  finally:
    shutil.rmtree(d)


CERTIFICATE, KEY = makeCertificate('CERTLOGIN-1-COMP-1')
ROOT_CA, _ = makeCertificate('Private Root CA', ca=True)
OTHER_ROOT_CA, _ = makeCertificate('Other Root CA', ca=True)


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
    self.writeFile('etc/opt/slapos/ssl/certificate', CERTIFICATE)
    self.writeFile('etc/opt/slapos/ssl/key', KEY)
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

  def test_apply_refused_on_lo(self):
    with self.assertRaisesRegex(ors_config.ApiError, 'loopback interface'):
      self.api.apply(STATIC_REQUEST)
    self.assertEqual(self.runner.call_list, [])

  def test_status_reports_lo(self):
    status = self.api.status()
    self.assertIn('loopback interface', status['error'])
    self.assertNotIn('lo', status['error'].replace('loopback', ''))


class TestKeepConfiguration(OrsConfigTestCase):

  def test_refused_without_keep_configuration(self):
    os.unlink(os.path.join(self.root, ors_config.KEEP_CONFIGURATION_DROPIN))
    with self.assertRaisesRegex(ors_config.ApiError, 'run the ors playbook'):
      self.api.apply(STATIC_REQUEST)
    self.assertEqual(self.runner.call_list, [])


class TestValidation(OrsConfigTestCase):

  def assertRefused(self, request, message):
    with self.assertRaisesRegex(ors_config.ApiError, message):
      self.api.apply(request)
    self.assertEqual(self.runner.commandList('systemd-run'), [])
    self.assertIsNone(self.api.readState()['pending'])

  def static(self, **kw):
    network = json.loads(json.dumps(STATIC_NETWORK))
    network['static-ipv6'].update(kw)
    return {'network': network}

  def test_unknown_field(self):
    self.assertRefused(dict(STATIC_REQUEST, foo=1), 'unknown field')
    self.assertRefused({'network': dict(STATIC_NETWORK, foo=1)},
      'unknown field')

  def test_network_fields_are_not_at_top_level(self):
    self.assertRefused({'ipv6-mode': 'static'}, 'unknown field')
    self.assertRefused({'network': {'confirm': ''}}, 'unknown field')

  def test_bad_mode(self):
    self.assertRefused({'network': {'ipv6-mode': 'dhcp'}}, 'ipv6-mode')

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
    def dns(**kw):
      return {'network': dict(STATIC_NETWORK, dns=dict(mode='manual', **kw))}
    self.assertRefused(dns(), 'server-list')
    self.assertRefused(dns(**{'server-list': ['192.0.2.1'] * 4}),
      'server-list')
    self.assertRefused(dns(**{'server-list': ['example.com']}), 'server-list')

  def test_timeout_range(self):
    self.assertRefused(dict(STATIC_REQUEST, **{'confirm-timeout-minutes': 1}),
      'confirm-timeout-minutes')

  def test_bad_master_url(self):
    for url in ('ftp://x', 'https://x/\n[evil]', 'nothing'):
      self.assertRefused({'slapos': {'master-url': url}}, 'master-url')

  def test_certificate_key_mismatch(self):
    cert, _ = makeCertificate('CERTLOGIN-2-COMP-2')
    self.assertRefused({'slapos': {'certificate': cert}}, 'do not match')

  def test_certificate_without_computer(self):
    cert, key = makeCertificate('somebody')
    self.assertRefused({'slapos': {'certificate': cert, 'key': key}},
      'COMP-NNNN')

  def test_garbage_certificate(self):
    self.assertRefused({'slapos': {'certificate': 'garbage', 'key': 'garbage'}},
      'valid PEM')


class TestHash(OrsConfigTestCase):

  def hash(self, request):
    normalised, _ = self.api.normaliseRequest(request)
    return self.api.configurationHash(normalised)

  def test_confirm_and_timeout_are_not_in_the_hash(self):
    self.assertEqual(self.hash(STATIC_REQUEST), self.hash(dict(STATIC_REQUEST,
      confirm='x', **{'confirm-timeout-minutes': 20})))

  def test_revision_is_in_the_hash(self):
    self.assertNotEqual(self.hash(STATIC_REQUEST),
      self.hash(dict(STATIC_REQUEST, revision=1)))

  def test_slapos_is_in_the_hash(self):
    self.assertNotEqual(self.hash(STATIC_REQUEST), self.hash(dict(
      STATIC_REQUEST, slapos={'master-url': 'https://other.example.com/'})))

  def test_empty_slapos_fields_keep_the_committed_values(self):
    # bouture.json has no certificate and no key: the copy of the instance in
    # the local slapproxy must give the same hash.
    full = {'master-url': 'https://slap.example.com/',
            'certificate': CERTIFICATE, 'key': KEY}
    self.assertEqual(self.hash(dict(STATIC_REQUEST, slapos=full)),
      self.hash(dict(STATIC_REQUEST, slapos={
        'master-url': 'https://slap.example.com/'})))
    self.assertEqual(self.hash(dict(STATIC_REQUEST, slapos=full)),
      self.hash(STATIC_REQUEST))

  def test_no_secret_in_the_state(self):
    cert, key = makeCertificate('CERTLOGIN-2-COMP-4657')
    self.api.apply(dict(STATIC_REQUEST, slapos={'certificate': cert,
      'key': key}))
    with open(os.path.join(self.root, 'var/lib/ors-config/pending',
                           'request.json')) as f:
      request = f.read()
    self.assertNotIn('PRIVATE', request)
    self.assertIn('COMP-4657', request)
    with open(self.api.log_file) as f:
      self.assertNotIn('PRIVATE', f.read())


class TestNetwork(OrsConfigTestCase):

  network_file = 'run/systemd/network/05-ors-config-enp2s0.network'
  dns_file = 'run/systemd/resolved.conf.d/ors-config.conf'

  def apply(self, network=STATIC_NETWORK, **kw):
    return self.api.apply(dict({'network': network}, **kw))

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
    self.assertNotIn('ClientIdentifier', network)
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
    # The slapos node configuration did not change
    self.assertEqual(self.runner.commandList(ors_config.BOUTURE_CONFIGURE), [])
    # Same request again: no new change
    self.runner.call_list = []
    self.assertEqual(self.apply()['status'], 'pending')
    self.assertEqual(self.runner.call_list, [])

  def test_no_change_is_committed(self):
    # re6st with the default DNS is the configuration of the playbook
    for request in ({}, {'network': {}},
                    {'network': {'ipv6-mode': 're6st'}, 'revision': 3}):
      result = self.api.apply(request)
      self.assertEqual(result['status'], 'committed')
      self.assertEqual(self.api.readState()['committed']['hash'],
        result['hash'])
    self.assertEqual(self.runner.call_list, [])

  def test_mtu(self):
    network = json.loads(json.dumps(STATIC_NETWORK))
    network['static-ipv6']['mtu'] = 1400
    self.apply(network)
    self.assertIn('[Link]\nMTUBytes=1400\n', self.readFile(self.network_file))

  def test_confirm(self):
    configuration_hash = self.apply()['hash']
    self.runner.call_list = []
    result = self.apply(confirm=configuration_hash)
    self.assertEqual(result['status'], 'committed')
    self.assertEqual(self.runner.commandList('systemctl', 'disable'),
      [['systemctl', 'disable', 're6stnet.service']])
    self.assertEqual(len(self.runner.commandList('systemd-run')), 1)
    self.assertIn('format', self.runner.commandList('systemd-run')[0])
    state = self.api.readState()
    self.assertEqual(state['committed']['hash'], configuration_hash)
    self.assertIsNone(state['pending'])
    # A reboot keeps the committed configuration
    os.unlink(os.path.join(self.root, self.network_file))
    self.api.restore()
    self.assertTrue(self.exists(self.network_file))
    self.assertEqual(self.api.status()['ipv6-mode'], 'static')

  def test_missing_network_keeps_the_committed_one(self):
    configuration_hash = self.apply()['hash']
    self.apply(confirm=configuration_hash)
    result = self.api.apply({})
    self.assertEqual(result['status'], 'committed')
    self.assertEqual(result['hash'], configuration_hash)

  def test_wrong_confirm(self):
    self.apply()
    self.assertEqual(self.apply(confirm='000000000000')['status'], 'pending')

  def test_rollback(self):
    configuration_hash = self.apply()['hash']
    self.runner.call_list = []
    self.assertEqual(self.api.rollback(configuration_hash)['status'],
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
    self.api.rollback(second)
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
    self.api.restore()
    self.assertFalse(self.exists(self.network_file))
    self.assertIsNone(self.api.readState()['pending'])

  def test_rollback_of_other_hash(self):
    self.apply()
    self.assertEqual(self.api.rollback('000000000000')['status'],
      'not-pending')
    self.assertTrue(self.exists(self.network_file))

  def test_prefix_warning(self):
    network = json.loads(json.dumps(STATIC_NETWORK))
    network['static-ipv6']['address'] = '2001:db8::2/64'
    warning_list = self.apply(network)['warning-list']
    self.assertEqual(len(warning_list), 1)
    self.assertIn('/56 or shorter', warning_list[0])


class TestBond(OrsConfigTestCase):

  interface_name = 'bond0'
  network_file = 'run/systemd/network/05-ors-config-bond0.network'
  dns_dropin = 'run/systemd/network/10-ors-bond0.network.d/ors-config.conf'

  def setUp(self):
    super(TestBond, self).setUp()
    os.makedirs(os.path.join(self.root, 'sys/class/net/bond0/bonding'))
    for name in ('enp2s0', 'enp0s31f6'):
      os.symlink('../bond0',
        os.path.join(self.root, 'sys/class/net', name, 'master'))

  def test_port_list(self):
    self.assertEqual(self.api.networkPortList(), ['bond0'])
    self.assertNotIn('error', self.api.status())

  def test_bond_member_refused(self):
    self.writeFile('etc/opt/slapos/slapos.cfg', SLAPOS_CFG % 'enp2s0')
    with self.assertRaisesRegex(ors_config.ApiError, 'not a network port'):
      self.api.apply(STATIC_REQUEST)

  def test_static(self):
    self.api.apply({'network': STATIC_NETWORK})
    network = self.readFile(self.network_file)
    self.assertIn('Name=bond0\n', network)
    self.assertIn('ClientIdentifier=mac\n', network)

  def test_dhcp_dns(self):
    dhcp = {'ipv6-mode': 're6st', 'dns': {'mode': 'dhcp'}}
    first = self.api.apply({'network': dhcp})['hash']
    self.assertIn('UseDNS=yes', self.readFile(self.dns_dropin))
    self.assertFalse(self.exists(
      'run/systemd/network/dhcp.network.d/ors-config.conf'))
    self.api.apply({'network': dhcp, 'confirm': first})
    second = self.api.apply({'network': STATIC_NETWORK})['hash']
    self.assertFalse(self.exists(self.dns_dropin))
    self.api.rollback(second)
    self.assertTrue(self.exists(self.dns_dropin))


class TestSlapos(OrsConfigTestCase):

  def setUp(self):
    super(TestSlapos, self).setUp()
    self.writeFile(ors_config.BOUTURE_CONFIGURE.lstrip('/'), '')

  def apply(self, slapos, **kw):
    return self.api.apply(dict({'slapos': slapos}, **kw))

  def test_unchanged(self):
    self.assertEqual(self.apply({})['status'], 'committed')
    self.assertEqual(self.apply({'master-url': 'https://slap.example.com/',
      'certificate': CERTIFICATE, 'key': KEY})['status'], 'committed')
    # Same certificate and key: openssl does not check them again
    self.assertEqual(self.runner.call_list, [])

  def test_master_url_pending_then_confirm(self):
    slapos = {'master-url': 'https://[2001:db8::1]:4000'}
    result = self.apply(slapos)
    self.assertEqual(result['status'], 'pending')
    cfg = self.readFile('etc/opt/slapos/slapos.cfg')
    self.assertIn('master_url = https://[2001:db8::1]:4000\n', cfg)
    self.assertIn('# a comment\n', cfg)
    self.assertIn('interface_name = enp2s0\n', cfg)
    self.assertEqual(self.runner.commandList(ors_config.BOUTURE_CONFIGURE),
      [[ors_config.BOUTURE_CONFIGURE]])
    # Only the slapos node configuration changed: no network reload
    self.assertEqual(self.runner.commandList('networkctl'), [])
    self.assertEqual(self.apply(slapos, confirm=result['hash'])['status'],
      'committed')
    self.assertEqual(self.api.status()['slapos']['master-url'],
      'https://[2001:db8::1]:4000')

  def test_rollback_restores_slapos(self):
    cfg = self.readFile('etc/opt/slapos/slapos.cfg')
    cert, key = makeCertificate('CERTLOGIN-2-COMP-4657')
    result = self.apply({'master-url': 'https://[2001:db8::1]:4000',
      'certificate': cert, 'key': key})
    self.assertEqual(result['status'], 'pending')
    self.assertIn('computer_id = COMP-4657\n',
      self.readFile('etc/opt/slapos/slapos.cfg'))
    self.assertEqual(self.readFile('etc/opt/slapos/ssl/key'), key.strip() + '\n')
    mode = os.stat(os.path.join(self.root, 'etc/opt/slapos/ssl/key')).st_mode
    self.assertEqual(mode & 0o777, 0o600)
    self.runner.call_list = []
    self.api.rollback(result['hash'])
    self.assertEqual(self.readFile('etc/opt/slapos/slapos.cfg'), cfg)
    self.assertEqual(self.readFile('etc/opt/slapos/ssl/key').strip(),
      KEY.strip())
    self.assertEqual(self.readFile('etc/opt/slapos/ssl/certificate').strip(),
      CERTIFICATE.strip())
    self.assertEqual(self.runner.commandList(ors_config.BOUTURE_CONFIGURE),
      [[ors_config.BOUTURE_CONFIGURE]])

  def test_reboot_restores_slapos(self):
    cfg = self.readFile('etc/opt/slapos/slapos.cfg')
    self.apply({'master-url': 'https://[2001:db8::1]:4000'})
    self.api.restore()
    self.assertEqual(self.readFile('etc/opt/slapos/slapos.cfg'), cfg)

  def test_network_and_slapos_share_one_trial(self):
    result = self.api.apply({'network': STATIC_NETWORK,
      'slapos': {'master-url': 'https://[2001:db8::1]:4000'}})
    self.assertEqual(result['status'], 'pending')
    self.assertEqual(len(self.runner.commandList('systemd-run',
      '--unit=ors-config-rollback')), 1)
    self.api.rollback(result['hash'])
    self.assertIn('master_url = https://slap.example.com/\n',
      self.readFile('etc/opt/slapos/slapos.cfg'))
    self.assertFalse(self.exists(
      'run/systemd/network/05-ors-config-enp2s0.network'))


class TestCaCertificate(OrsConfigTestCase):

  ca_dir = 'usr/local/share/ca-certificates/ors-config'

  def apply(self, ca, **kw):
    return self.api.apply(dict({'slapos': {'ca-certificate': ca}}, **kw))

  def caFileList(self):
    try:
      return sorted(os.listdir(os.path.join(self.root, self.ca_dir)))
    except OSError:
      return []

  def updateCount(self):
    return len(self.runner.commandList(ors_config.UPDATE_CA_CERTIFICATES))

  def test_pending_confirm_and_remove(self):
    cfg = self.readFile('etc/opt/slapos/slapos.cfg')
    result = self.apply(ROOT_CA + OTHER_ROOT_CA)
    self.assertEqual(result['status'], 'pending')
    self.assertEqual(self.caFileList(), ['0.crt', '1.crt'])
    self.assertEqual(self.readFile(self.ca_dir + '/0.crt'),
      ROOT_CA.strip() + '\n')
    self.assertEqual(self.updateCount(), 1)
    # Only the root CA changed: slapos.cfg and bouture stay the same
    self.assertEqual(self.readFile('etc/opt/slapos/slapos.cfg'), cfg)
    self.assertEqual(self.runner.commandList(ors_config.BOUTURE_CONFIGURE), [])
    self.assertEqual(self.runner.commandList('networkctl'), [])
    self.assertEqual(self.apply(ROOT_CA + OTHER_ROOT_CA,
      confirm=result['hash'])['status'], 'committed')
    self.assertEqual(self.api.status()['slapos'][
      'ca-certificate-subject-list'],
      ['CN=Private Root CA,O=Test', 'CN=Other Root CA,O=Test'])
    # Same root CA again: nothing to do
    self.runner.call_list = []
    self.assertEqual(self.apply(ROOT_CA + OTHER_ROOT_CA)['status'],
      'committed')
    self.assertEqual(self.updateCount(), 0)
    # Empty: remove the root CA certificates
    result = self.apply('')
    self.assertEqual(result['status'], 'pending')
    self.assertEqual(self.caFileList(), [])
    self.assertEqual(self.updateCount(), 1)

  def test_missing_field_keeps_the_committed_list(self):
    result = self.apply(ROOT_CA)
    self.apply(ROOT_CA, confirm=result['hash'])
    self.assertEqual(self.api.apply({'slapos': {}})['hash'], result['hash'])
    self.assertEqual(self.api.apply({'network': {}})['hash'], result['hash'])
    self.assertEqual(self.caFileList(), ['0.crt'])

  def test_rollback(self):
    result = self.apply(ROOT_CA)
    self.assertEqual(self.caFileList(), ['0.crt'])
    self.api.rollback(result['hash'])
    self.assertEqual(self.caFileList(), [])
    self.assertEqual(self.updateCount(), 2)

  def test_reboot_restores(self):
    self.apply(ROOT_CA)
    self.api.restore()
    self.assertEqual(self.caFileList(), [])

  def test_in_the_hash(self):
    a = self.apply(ROOT_CA)['hash']
    b = self.apply(OTHER_ROOT_CA)['hash']
    self.assertNotEqual(a, b)

  def test_duplicate(self):
    self.apply(ROOT_CA + '\n' + ROOT_CA)
    self.assertEqual(self.caFileList(), ['0.crt'])

  def assertRefused(self, ca, message):
    with self.assertRaisesRegex(ors_config.ApiError, message):
      self.apply(ca)
    self.assertEqual(self.caFileList(), [])
    self.assertEqual(self.updateCount(), 0)

  def test_not_a_ca(self):
    self.assertRefused(CERTIFICATE, 'not a CA certificate')

  def test_not_pem(self):
    self.assertRefused('garbage', 'only PEM certificates')
    self.assertRefused(ROOT_CA + KEY, 'only PEM certificates')
    self.assertRefused('-----BEGIN CERTIFICATE-----\nAAAA\n'
      '-----END CERTIFICATE-----', 'invalid PEM certificate')

  def test_too_many(self):
    self.assertRefused(ROOT_CA * 11, 'at most 10')


class TestStatus(OrsConfigTestCase):

  def test_status(self):
    status = self.api.status()
    self.assertNotIn('error', status)
    self.assertEqual(status['ipv6-mode'], 're6st')
    self.assertEqual(status['slapos']['computer-id'], 'COMP-1')
    self.assertIn('CN=CERTLOGIN-1-COMP-1',
      status['slapos']['certificate-subject'])


if __name__ == '__main__':
  unittest.main()
