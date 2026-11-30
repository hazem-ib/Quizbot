import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from api.index import (
    TELEGRAM_INIT_DATA_MAX_AGE_SECONDS,
    _is_valid_telegram_webhook_secret,
    _telegram_webhook_secret,
    _validate_telegram_init_data,
    verify_actor,
)


class TelegramInitDataTests(unittest.TestCase):
    token = "test-bot-token"
    now = 1_700_000_000

    def make_init_data(self, auth_date=None):
        fields = {
            "auth_date": str(self.now if auth_date is None else auth_date),
            "user": json.dumps({"id": 12345}, separators=(",", ":")),
        }
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret_key = hmac.new(b"WebAppData", self.token.encode(), hashlib.sha256).digest()
        fields["hash"] = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        return urlencode(fields)

    def test_accepts_valid_fresh_data(self):
        parsed = _validate_telegram_init_data(self.make_init_data(), self.token, now=self.now)

        self.assertEqual(parsed["auth_date"], str(self.now))
        self.assertEqual(json.loads(parsed["user"])["id"], 12345)

    def test_rejects_stale_data(self):
        old_auth_date = self.now - TELEGRAM_INIT_DATA_MAX_AGE_SECONDS - 1

        with self.assertRaisesRegex(ValueError, "انتهت صلاحية"):
            _validate_telegram_init_data(
                self.make_init_data(old_auth_date),
                self.token,
                now=self.now,
            )

    def test_rejects_data_from_the_future(self):
        with self.assertRaisesRegex(ValueError, "انتهت صلاحية"):
            _validate_telegram_init_data(
                self.make_init_data(self.now + 31),
                self.token,
                now=self.now,
            )

    def test_rejects_tampered_data(self):
        init_data = self.make_init_data().replace("12345", "54321")

        with self.assertRaisesRegex(ValueError, "فشل التحقق"):
            _validate_telegram_init_data(init_data, self.token, now=self.now)

    def test_rejects_duplicate_fields(self):
        init_data = self.make_init_data() + "&auth_date=1700000000"

        with self.assertRaisesRegex(ValueError, "غير صالحة"):
            _validate_telegram_init_data(init_data, self.token, now=self.now)

    def test_webhook_secret_is_valid_only_for_the_configured_bot(self):
        secret = _telegram_webhook_secret(self.token)

        self.assertTrue(_is_valid_telegram_webhook_secret(secret, self.token))
        self.assertFalse(_is_valid_telegram_webhook_secret("", self.token))
        self.assertFalse(_is_valid_telegram_webhook_secret(secret, "another-token"))
        self.assertFalse(_is_valid_telegram_webhook_secret(secret, ""))

    def test_unconfigured_owner_cannot_be_claimed_by_first_visitor(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        pooled_connection = MagicMock()
        pooled_connection.__enter__.return_value = connection

        with (
            patch("api.index.BOT_TOKEN", self.token),
            patch("api.index.OWNER_ID", ""),
            patch("api.index.init_db"),
            patch(
                "api.index._validate_telegram_init_data",
                return_value={"user": json.dumps({"id": 12345})},
            ),
            patch("api.index.PooledConn", return_value=pooled_connection),
        ):
            with self.assertRaises(HTTPException) as raised:
                verify_actor("signed-init-data")

        self.assertEqual(raised.exception.status_code, 503)
        cursor.execute.assert_called_once_with("SELECT value FROM config WHERE key = 'owner_id'")


if __name__ == "__main__":
    unittest.main()
