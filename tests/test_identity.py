import unittest
from unittest.mock import MagicMock
from fastapi import HTTPException
from identity import client_key, trusted_networks


class IdentityTests(unittest.TestCase):
    def request(self, peer, values):
        request=MagicMock()
        request.client.host=peer
        request.headers.getlist.return_value=values
        return request

    def test_untrusted_forwarding_header_is_ignored(self):
        request=self.request('198.51.100.8',['8.8.8.8'])
        self.assertEqual(client_key(request,trusted_networks('127.0.0.1')), '198.51.100.8')
        request.headers.getlist.assert_not_called()

    def test_only_the_configured_proxy_peer_may_forward(self):
        networks=trusted_networks('172.28.0.3/32')
        self.assertEqual(client_key(self.request('172.28.0.10',['203.0.113.5']),networks),'172.28.0.10')
        self.assertEqual(client_key(self.request('172.28.0.3',['203.0.113.5']),networks),'203.0.113.5')

    def test_trusted_proxy_requires_one_valid_address(self):
        networks=trusted_networks('127.0.0.1, 10.0.0.0/8')
        self.assertEqual(client_key(self.request('127.0.0.1',['2001:db8::1']),networks),'2001:db8::1')
        for values in [[],['8.8.8.8','9.9.9.9'],['8.8.8.8, 9.9.9.9'],['not-an-ip'],['0.0.0.0']]:
            with self.subTest(values=values):
                with self.assertRaises(HTTPException):
                    client_key(self.request('127.0.0.1',values),networks)

    def test_explicit_edge_header_requires_one_valid_address(self):
        networks=trusted_networks('')
        self.assertEqual(client_key(self.request('172.18.0.1',['203.0.113.5']),networks,'x-real-ip'),'203.0.113.5')
        self.assertEqual(client_key(self.request('172.18.0.1',['2001:db8::1']),networks,'x-real-ip'),'2001:db8::1')
        for values in [[],['8.8.8.8','9.9.9.9'],['8.8.8.8, 9.9.9.9'],['not-an-ip'],['0.0.0.0'],['224.0.0.1'],['fe80::1%en0']]:
            with self.subTest(values=values):
                with self.assertRaises(HTTPException):
                    client_key(self.request('172.18.0.1',values),networks,'x-real-ip')

    def test_invalid_proxy_configuration_fails_startup(self):
        with self.assertRaises(ValueError):trusted_networks('not-an-address')


if __name__=='__main__':unittest.main()
