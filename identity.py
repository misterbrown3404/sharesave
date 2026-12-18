"""Choose a quota identity without trusting client-supplied forwarding headers."""
import ipaddress
from fastapi import HTTPException


def trusted_networks(raw):
    networks=[]
    for item in raw.split(','):
        item=item.strip()
        if item:
            networks.append(ipaddress.ip_network(item, strict=False))
    return tuple(networks)


def client_key(request, networks, trusted_header=''):
    if trusted_header:
        values=request.headers.getlist(trusted_header)
        if len(values)!=1 or ',' in values[0] or '%' in values[0]:
            raise HTTPException(400,'Trusted proxy must provide one client IP address.')
        try:client_ip=ipaddress.ip_address(values[0].strip())
        except ValueError:raise HTTPException(400,'Trusted proxy supplied an invalid client IP address.')
        if client_ip.is_unspecified or client_ip.is_multicast:
            raise HTTPException(400,'Trusted proxy supplied an invalid client IP address.')
        return str(client_ip)
    peer=request.client.host if request.client else 'unknown'
    try:peer_ip=ipaddress.ip_address(peer)
    except ValueError:return peer
    if not any(peer_ip in network for network in networks):
        return str(peer_ip)
    forwarded=request.headers.getlist('x-forwarded-for')
    if len(forwarded)!=1 or ',' in forwarded[0] or '%' in forwarded[0]:
        raise HTTPException(400,'Trusted proxy must provide one client IP address.')
    try:client_ip=ipaddress.ip_address(forwarded[0].strip())
    except ValueError:raise HTTPException(400,'Trusted proxy supplied an invalid client IP address.')
    if client_ip.is_unspecified or client_ip.is_multicast:
        raise HTTPException(400,'Trusted proxy supplied an invalid client IP address.')
    return str(client_ip)
