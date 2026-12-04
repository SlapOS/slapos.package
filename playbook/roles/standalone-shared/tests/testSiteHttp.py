import requests
import unittest
import os
from urllib.parse import urlparse


def parseRedirect(result):
  """Return (scheme, hostname, path) of the Location of result.

  The tests access the site with the ports of the KVM NAT (10080 and 10443)
  and the frontend keeps the port in the Location, so the port is not
  compared.
  """
  location = result.headers.get('Location')
  if location is None:
    return None
  location = urlparse(location)
  return (location.scheme, location.hostname, location.path)


class TestSiteHttp(unittest.TestCase):
  """Check that configuration generated in the machine works"""
  def setUp(self):
    self.http_url = os.environ['TEST_ACCESS_URL_HTTP']
    self.hostname = urlparse(self.http_url).hostname
    self.longMessage = True

  def test_http_erp5_login_form(self):
    """Check that accessing site over HTTP redirects to HTTPS"""
    result = requests.get(
        self.http_url + '/erp5/login_form', verify=False,
        allow_redirects=False)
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
