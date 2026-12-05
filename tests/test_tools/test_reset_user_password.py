"""Pins the password-length refusal in tools.reset_user_password.prompt_new_password."""

from unittest.mock import patch

import pytest


def test_refuses_a_password_over_the_bcrypt_limit(capsys):
    from tools.reset_user_password import prompt_new_password

    with patch("tools.reset_user_password.getpass.getpass", return_value="a" * 73):
        with pytest.raises(SystemExit) as exc:
            prompt_new_password()

    assert exc.value.code == 2
    assert "at most 72 bytes (bcrypt limit)" in capsys.readouterr().out


def test_accepts_a_password_at_the_limit():
    from tools.reset_user_password import prompt_new_password

    with patch("tools.reset_user_password.getpass.getpass", side_effect=["a" * 72, "a" * 72]):
        assert prompt_new_password() == "a" * 72
