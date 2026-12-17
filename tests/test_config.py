import unittest

from app.config import load_settings


class ConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        settings = load_settings({})

        self.assertEqual(settings.service_name, "svc-notify")
        self.assertEqual(settings.http_host, "0.0.0.0")
        self.assertEqual(settings.http_port, 8080)

    def test_env_overrides(self) -> None:
        settings = load_settings(
            {
                "SERVICE_NAME": "svc-alerts",
                "HTTP_HOST": "127.0.0.1",
                "HTTP_PORT": "9090",
                "APP_VERSION": "abc123",
            }
        )

        self.assertEqual(settings.service_name, "svc-alerts")
        self.assertEqual(settings.http_host, "127.0.0.1")
        self.assertEqual(settings.http_port, 9090)
        self.assertEqual(settings.app_version, "abc123")

    def test_invalid_port_fails_fast(self) -> None:
        with self.assertRaisesRegex(ValueError, "HTTP_PORT"):
            load_settings({"HTTP_PORT": "nope"})

    def test_out_of_range_port_fails_fast(self) -> None:
        with self.assertRaisesRegex(ValueError, "HTTP_PORT"):
            load_settings({"HTTP_PORT": "65536"})

    def test_shared_settings_are_selected_together_with_defaults(self):
        env = {"DB_HOST": "synthetic.invalid", "DB_USER": "app", "DB_PASSWORD": "synthetic",
               "MYSQL_TLS_MODE": "required"}
        settings = load_settings(env)
        self.assertEqual(settings.mysql_family, "DB")
        self.assertEqual((settings.mysql_host, settings.mysql_user, settings.mysql_password),
                         ("synthetic.invalid", "app", "synthetic"))
        self.assertEqual((settings.mysql_database, settings.mysql_port, settings.mysql_tls_mode),
                         ("notify", 3306, "required"))
        self.assertEqual(settings.missing_storage_keys(), ["NOTIFY_ENCRYPTION_KEY"])
        self.assertEqual(load_settings({**env, "DB_PORT": "65535", "DB_NAME": "notify"}).mysql_port, 65535)
        self.assertNotIn("synthetic", repr(settings))

    def test_mysql_family_wins_as_a_whole_even_when_incomplete(self):
        shared = {"DB_HOST": "shared.invalid", "DB_USER": "shared", "DB_PASSWORD": "shared",
                  "DB_PORT": "invalid", "DB_NAME": "other"}
        for key, value in (("MYSQL_HOST", ""), ("MYSQL_USER", ""), ("MYSQL_PASSWORD", ""),
                           ("MYSQL_DATABASE", "custom_notify"), ("MYSQL_PORT", "3456")):
            with self.subTest(key=key):
                settings = load_settings({**shared, key: value})
                self.assertEqual(settings.mysql_family, "MYSQL")
                self.assertEqual((settings.mysql_host, settings.mysql_user, settings.mysql_password), ("", "", ""))
                self.assertEqual(settings.missing_storage_keys(),
                                 ["MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD", "NOTIFY_ENCRYPTION_KEY"])
        chosen = load_settings({**shared, "MYSQL_HOST": "preferred.invalid", "MYSQL_USER": "legacy",
                                "MYSQL_PASSWORD": "legacy-password", "MYSQL_DATABASE": "custom_notify",
                                "MYSQL_PORT": "3307"})
        self.assertEqual((chosen.mysql_host, chosen.mysql_user, chosen.mysql_password, chosen.mysql_database,
                          chosen.mysql_port), ("preferred.invalid", "legacy", "legacy-password", "custom_notify", 3307))

    def test_option_only_selection_and_shared_schema_guard(self):
        for env in ({"DB_PORT": "3307"}, {"DB_NAME": "notify"}):
            self.assertEqual(load_settings(env).missing_storage_keys(),
                             ["DB_HOST", "DB_USER", "DB_PASSWORD", "NOTIFY_ENCRYPTION_KEY"])
        for env in ({"DB_NAME": "other_database"}, {"DB_NAME": ""}, {"MYSQL_DATABASE": ""}):
            with self.assertRaises(ValueError) as caught:
                load_settings(env)
            self.assertNotIn("other_database", str(caught.exception))

    def test_database_ports_and_tls_fail_closed_without_echoing_values(self):
        for key in ("DB_PORT", "MYSQL_PORT"):
            for raw in ("", "0", "65536", "-1", "1_000", "tcp://secret.invalid"):
                with self.subTest(key=key, raw=raw), self.assertRaisesRegex(ValueError, key) as caught:
                    load_settings({key: raw})
                self.assertNotIn("secret.invalid", str(caught.exception))
                self.assertIsNone(caught.exception.__context__)
        for mode in ("disabled", "optional", "", "invalid-secret"):
            with self.assertRaisesRegex(ValueError, "MYSQL_TLS_MODE") as caught:
                load_settings({"DB_HOST": "example.invalid", "MYSQL_TLS_MODE": mode})
            self.assertNotIn("invalid-secret", str(caught.exception))
        self.assertEqual(load_settings({"APP_ENV": "test", "MYSQL_TLS_MODE": "disabled"}).mysql_tls_mode, "disabled")

    def test_service_link_does_not_select_another_database_family(self):
        env = {"DB_HOST": "local.invalid", "DB_NAME": "notify", "DB_PORT": "3308",
               "MYSQL_SERVICE_HOST": "192.0.2.12", "MYSQL_SERVICE_PORT": "3306",
               "MYSQL_PORT": "tcp://192.0.2.12:3306", "MYSQL_TLS_CA_FILE": "/fixtures/ca.pem"}
        settings = load_settings(env)
        self.assertEqual((settings.mysql_family, settings.mysql_port), ("DB", 3308))
        self.assertEqual(settings.mysql_tls_ca_file, "/fixtures/ca.pem")
        self.assertIn("MYSQL_PORT", env)
        self.assertEqual(load_settings({**env, "MYSQL_HOST": "legacy.invalid"}).mysql_port, 3306)
        with self.assertRaisesRegex(ValueError, "MYSQL_PORT"):
            load_settings({**env, "MYSQL_SERVICE_HOST": "192.0.2.15"})
        with self.assertRaisesRegex(ValueError, "MYSQL_TLS_CA_FILE"):
            load_settings({**env, "MYSQL_TLS_MODE": "disabled", "APP_ENV": "test"})


if __name__ == "__main__":
    unittest.main()
