import unittest

from homebutler.settings import Settings, SettingsError


class SettingsTests(unittest.TestCase):
    def test_defaults_run_locally(self):
        settings = Settings.from_env({})
        self.assertTrue(settings.database_url.startswith("sqlite"))
        self.assertEqual((settings.database_schema, settings.default_household, settings.config_check_seconds), ("hb", "A", 60))

    def test_invalid_values_name_the_variable_never_the_value(self):
        for env, word in [({"CONFIG_CHECK_SECONDS": "x"}, "CONFIG_CHECK_SECONDS"), ({"CONFIG_CHECK_SECONDS": "5"}, "CONFIG_CHECK_SECONDS"),
                          ({"DASHBOARD_ASSERTION_KEY": "short-secret"}, "DASHBOARD_ASSERTION_KEY"),
                          ({"SPREADSHEET_ID": "abc"}, "GOOGLE_CREDENTIALS"), ({"DATABASE_SCHEMA": "public"}, "DATABASE_SCHEMA"),
                          ({"DATABASE_SCHEMA": "a;b"}, "DATABASE_SCHEMA"), ({"ASSISTANT_EFFORT": "max"}, "ASSISTANT_EFFORT")]:
            with self.assertRaises(SettingsError) as raised:
                Settings.from_env(env)
            self.assertIn(word, str(raised.exception))
            self.assertNotIn("short-secret", str(raised.exception))

    def test_the_tool_butler_is_chosen_by_member_name(self):
        self.assertEqual(Settings.from_env({}).assistant_tools_for, frozenset())
        self.assertEqual(Settings.from_env({"ASSISTANT_TOOLS_FOR": " 爸, 媽 ,"}).assistant_tools_for, frozenset({"爸", "媽"}))

    def test_google_calendar_needs_all_four_settings(self):
        full = {"GOOGLE_OAUTH_CLIENT_ID": "id", "GOOGLE_OAUTH_CLIENT_SECRET": "secret", "PUBLIC_URL": "https://hb.example/",
                "ACCOUNT_KEY": "k" * 44}
        self.assertFalse(Settings.from_env({}).google_calendar)
        settings = Settings.from_env(full)
        self.assertTrue(settings.google_calendar)
        self.assertEqual(settings.public_url, "https://hb.example")
        for broken in ({**full, "ACCOUNT_KEY": ""}, {**full, "PUBLIC_URL": "http://hb.example"}, {**full, "ACCOUNT_KEY": "short"}):
            with self.assertRaises(SettingsError):
                Settings.from_env(broken)
        self.assertNotIn("secret", repr(settings)); self.assertNotIn("k" * 44, repr(settings))

    def test_secrets_stay_out_of_the_text_form(self):
        settings = Settings.from_env({"DASHBOARD_ASSERTION_KEY": "k" * 40, "SPREADSHEET_ID": "s", "GOOGLE_CREDENTIALS": "{secret}"})
        self.assertNotIn("k" * 40, repr(settings)); self.assertNotIn("{secret}", repr(settings))


if __name__ == "__main__":
    unittest.main()
