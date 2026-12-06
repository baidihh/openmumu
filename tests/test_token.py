import base64
import json
import unittest

from openmumu import engine


class TokenTest(unittest.TestCase):
    CFG = {
        "token_key": "5b8d7fa73ce3be0427f3a1d9f289058a",
        "token_salt": "qe82",
    }

    def test_known_vector(self):
        base = 4382286099979000
        token = engine.token_for_base(self.CFG, base)
        payload = json.loads(base64.b64decode(token))
        self.assertEqual(payload["base"], base)
        self.assertEqual(
            payload["sign"],
            "87e16a6a644eb9122a0803c31f13fefe05f6138ed07cd1ce9af89e4bc1481f50",
        )

    def test_token_is_base64_json(self):
        token = engine.token_for_base(self.CFG, 123456789)
        decoded = json.loads(base64.b64decode(token))
        self.assertEqual(set(decoded), {"base", "sign"})
        self.assertEqual(len(decoded["sign"]), 64)


if __name__ == "__main__":
    unittest.main()
