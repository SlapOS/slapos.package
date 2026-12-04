import requests
import unittest
import os
from time import sleep
from urllib.parse import urlparse

from .testSiteHttp import parseRedirect


class TestSiteHttps(unittest.TestCase):
  """Check that configuration generated in the machine works"""
  def setUp(self):
    self.https_url = os.environ['TEST_ACCESS_URL_HTTPS']
    self.hostname = urlparse(self.https_url).hostname
    self.longMessage = True

  def test_https_erp5_login_form(self):
    """Check that accessing login_form over HTTPS works"""
    result = requests.get(self.https_url + '/erp5/login_form', verify=False)
    self.assertEqual(
      dict(
        ok=result.ok,
        is_redirect=result.is_redirect,
        is_permanent_redirect=result.is_permanent_redirect,
        status_code=result.status_code
      ),
      dict(
        ok=True,
        is_redirect=False,
        is_permanent_redirect=False,
        status_code=200
      ),
      result.content
    )
    self.assertIn('ERP5 Free Open Source ERP and CRM', result.text)

  def test_https_erp5(self):
    """Check that accessing site over HTTPS redirects to login_form"""
    result = requests.get(
        self.https_url + '/erp5/', verify=False, allow_redirects=False)
    self.assertEqual(
      dict(
        ok=result.ok,
        is_redirect=result.is_redirect,
        is_permanent_redirect=result.is_permanent_redirect,
        status_code=result.status_code,
        redirect=parseRedirect(result)
      ),
      dict(
        ok=True,
        is_redirect=True,
        is_permanent_redirect=False,
        status_code=302,
        redirect=('https', self.hostname, '/erp5/login_form')
      ),
      result.content
    )

  def test_https_erp5_auto_configuration_is_successfull(self):
    """
    Check that auto configuration was successfull.
    As it takes certain time for site initialization and installation try
    few times before giving up.
    """
    is_ready = False
    for i in range(60):
      result = requests.get(
          self.https_url + '/erp5/ERP5Site_isReady',
          verify=False,
          allow_redirects=False)
      is_ready = bool(result.content)
      if is_ready:
        # site is prepared
        break
      # give some time
      sleep(120)

    self.assertTrue(is_ready)
