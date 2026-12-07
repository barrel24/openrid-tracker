import unittest

from session_security import BoundedRequestBody, Sessions, validate_credentials


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.now=100
        self.password='not-a-real-password'
        self.sessions=Sessions(self.password,lambda:self.now)

    def test_tokens_are_independent_revocable_and_expire(self):
        first,status=self.sessions.issue(self.password,'test-client')
        second,_=self.sessions.issue(self.password,'test-client')
        self.assertEqual(status,200)
        self.assertNotEqual(first,second)
        self.assertTrue(self.sessions.valid(first))
        self.sessions.revoke(first)
        self.assertFalse(self.sessions.valid(first))
        self.assertTrue(self.sessions.valid(second))
        self.now+=Sessions.lifetime
        self.assertFalse(self.sessions.valid(second))

    def test_throttle_and_recovery(self):
        for _ in range(5):
            self.assertEqual(self.sessions.issue('invalid','test-client')[1],401)
        self.assertEqual(self.sessions.issue(self.password,'test-client')[1],429)
        self.assertEqual(self.sessions.issue(self.password,'another-client')[1],200)
        self.now+=60
        self.assertEqual(self.sessions.issue(self.password,'test-client')[1],200)

    def test_example_values_rejected(self):
        for secret,password in [('',self.password),('GENERATE_UNIQUE_RANDOM_SECRET_VALUE',self.password),
                                ('z'*32,'GENERATE_UNIQUE_RANDOM_PASSWORD')]:
            with self.assertRaises(RuntimeError):
                validate_credentials(secret,password)


class RequestSizeTests(unittest.TestCase):
    def test_chunked_body_limit_and_replay(self):
        def exercise(second):
            events=iter([{'type':'http.request','body':b'abc','more_body':True},
                         {'type':'http.request','body':second}])
            received=[]
            sent=[]

            async def receive():
                return next(events)

            async def send(event):
                sent.append(event)

            async def app(scope,receive,send):
                received.append((await receive())['body'])

            call = BoundedRequestBody(app,maximum=5)({'type':'http','method':'PUT'},receive,send)
            # All test callbacks complete synchronously. No socket event loop is needed.
            with self.assertRaises(StopIteration):
                call.send(None)
            return received,sent

        self.assertEqual(exercise(b'de'),([b'abcde'],[]))
        received,sent=exercise(b'def')
        self.assertEqual(received,[])
        self.assertEqual(sent[0]['status'],413)
