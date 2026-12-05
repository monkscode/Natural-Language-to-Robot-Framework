"""Pins the password-length refusal in tools.reset_user_password.prompt_new_password."""

from unittest.mock import patch

import pytest


@pytest.mark.parametrize("password", ["a" * 73, "é" * 37])
def test_refuses_a_password_over_the_bcrypt_limit(capsys, password):
    from tools.reset_user_password import prompt_new_password

    with patch("tools.reset_user_password.getpass.getpass", return_value=password):
        with pytest.raises(SystemExit) as exc:
            prompt_new_password()

    assert exc.value.code == 2
    assert "at most 72 bytes (bcrypt limit)" in capsys.readouterr().out


@pytest.mark.parametrize("password", ["a" * 72, "é" * 36])
def test_accepts_a_password_at_the_limit(password):
    from tools.reset_user_password import prompt_new_password

    with patch("tools.reset_user_password.getpass.getpass", side_effect=[password, password]):
        assert prompt_new_password() == password
