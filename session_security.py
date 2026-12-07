"""Bounded, revocable administrator sessions."""
from collections import OrderedDict
import hashlib
import hmac
import secrets
import threading
import time


def validate_credentials(secret, password):
    if (len(secret) < 32 or len(password) < 16 or
            secret.startswith('GENERATE_') or password.startswith('GENERATE_')):
        raise RuntimeError('Configure a unique session secret and administrator password')


class Sessions:
    lifetime = 12 * 60 * 60

    def __init__(self, password, clock=time.monotonic):
        self.password = password.encode('utf-8')
        self.clock = clock
        self.tokens = OrderedDict()
        self.failures = OrderedDict()
        self.lock = threading.Lock()

    def issue(self, candidate, address):
        now = self.clock()
        with self.lock:
            count, until = self.failures.get(address, (0, 0))
            if now >= until:
                count, until = 0, now + 60
            if count >= 5:
                return None, 429
            if not hmac.compare_digest(candidate.encode('utf-8'), self.password):
                self.failures[address] = count + 1, until
                self.failures.move_to_end(address)
                while len(self.failures) > 2048:
                    self.failures.popitem(last=False)
                return None, 401
            self.failures.pop(address, None)
            token = secrets.token_urlsafe(32)
            self.tokens[self.key(token)] = now + self.lifetime
            while len(self.tokens) > 256:
                self.tokens.popitem(last=False)
            return token, 200

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode('utf-8')).digest()

    def valid(self, token):
        if not token or len(token) != 43:
            return False
        key = self.key(token)
        with self.lock:
            expires = self.tokens.get(key, 0)
            if expires <= self.clock():
                self.tokens.pop(key, None)
                return False
            return True

    def revoke(self, token):
        if token and len(token) == 43:
            with self.lock:
                self.tokens.pop(self.key(token), None)


class BoundedRequestBody:
    """Enforce the limit independently of Content-Length and transfer encoding."""
    def __init__(self, app, maximum=65536):
        self.app = app
        self.maximum = maximum

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] not in ('POST','PUT','PATCH'):
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            event = await receive()
            if event['type'] == 'http.disconnect':
                return
            chunk = event.get('body', b'')
            if len(body) + len(chunk) > self.maximum:
                await send({'type':'http.response.start','status':413,
                            'headers':[(b'content-type',b'application/json')]})
                await send({'type':'http.response.body','body':b'{"detail":"Request body too large"}'})
                return
            body.extend(chunk)
            if not event.get('more_body',False):
                break

        pending = True

        async def receive_once():
            nonlocal pending
            if pending:
                pending = False
                payload = bytes(body)
                body.clear()
                return {'type':'http.request','body':payload,'more_body':False}
            return await receive()

        await self.app(scope, receive_once, send)
