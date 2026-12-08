#!/usr/bin/env python3
"""Enable the add-ons copied into /storage/.kodi/addons when this image was built.

Kodi registers add-ons it finds on disk as disabled; only the read-only system
manifest is exempt. This asks Kodi itself, over its local JSON-RPC port, to
enable each one (dependencies first), confirms it, and then never runs again.
A failure leaves the marker absent, so the next boot retries, and the unit fails
visibly in the journal.
"""
import json
from pathlib import Path
import socket
import sys
import time

STATE = Path('/storage/.config/openfactory')


def call(method, params=None):
    request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
    with socket.create_connection(('127.0.0.1', 9090), timeout=15) as conn:
        conn.sendall(json.dumps(request).encode())
        decoder, text = json.JSONDecoder(), ''
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                raise ConnectionError('Kodi closed the JSON-RPC connection')
            text += chunk.decode()
            while text.strip():
                try:
                    message, end = decoder.raw_decode(text.lstrip())
                except ValueError:
                    break  # incomplete object: read more
                text = text.lstrip()[end:]
                if message.get('id') == 1:  # skip notifications
                    if 'error' in message:
                        raise RuntimeError(f'{method}: {message["error"]}')
                    return message['result']


def main():
    addons = json.loads((STATE / 'kodi-addons.json').read_text())
    deadline = time.monotonic() + 600
    while True:
        try:
            if call('JSONRPC.Ping') == 'pong':
                break
        except OSError:
            pass
        if time.monotonic() > deadline:
            sys.exit('Kodi JSON-RPC did not answer on 127.0.0.1:9090')
        time.sleep(5)
    failed = []
    for addon in addons:
        call('Addons.SetAddonEnabled', {'addonid': addon, 'enabled': True})
        details = call('Addons.GetAddonDetails', {'addonid': addon, 'properties': ['enabled']})
        if details['addon'].get('enabled') is not True:
            failed.append(addon)
    if failed:
        sys.exit('Kodi did not enable: ' + ', '.join(failed))
    (STATE / 'kodi-addons.enabled').write_text('\n'.join(addons) + '\n')
    print('Enabled ' + ', '.join(addons))


if __name__ == '__main__':
    main()
