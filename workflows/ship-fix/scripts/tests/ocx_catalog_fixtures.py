"""Synthetic gateway responses for model catalog tests."""

import json


class OcxResponseFixture:
    def response(self, ids=None, payload=None):
        if payload is None:
            payload = {"data": [{"id": model_id} for model_id in ids]}

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode()

        return Response()
