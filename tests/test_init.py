import json

import pytest

from askback.cli import init

GOOD = """# Meta app
WHATSAPP_PHONE_NUMBER_ID=555
WHATSAPP_BUSINESS_ACCOUNT_ID=777
export WHATSAPP_ACCESS_TOKEN="tok=en#1"
META_APP_SECRET=secret # from App settings
WHATSAPP_OWNER_NUMBER=+92 300 1234567
"""


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("ASKBACK_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("init must not prompt"))

    def go(text):
        (tmp_path / ".env").write_text(text, "utf-8")
        init()
        return json.loads((tmp_path / "home" / "config.json").read_text("utf-8"))
    return go


def test_init_reads_env_file(run):
    cfg = run(GOOD)
    assert (cfg["phone_number_id"], cfg["access_token"], cfg["app_secret"], cfg["owner"]) == (
        "555", "tok=en#1", "secret", "923001234567")
    assert cfg["verify_token"]


def test_rerun_keeps_verify_token_and_other_settings(run, tmp_path):
    cfg = run(GOOD)
    cfg["template_name"] = "custom"
    (tmp_path / "home" / "config.json").write_text(json.dumps(cfg), "utf-8")
    again = run(GOOD.replace("555", "556"))
    assert again == {**cfg, "phone_number_id": "556"}


@pytest.mark.parametrize("text, message", [
    (GOOD.replace("META_APP_SECRET=secret", "META_APP_SECRET="), "META_APP_SECRET"),
    (GOOD.replace("+92 300", "0300"), "country code"),
])
def test_init_rejects_bad_env(run, tmp_path, text, message):
    with pytest.raises(SystemExit, match=message):
        run(text)
    assert not (tmp_path / "home" / "config.json").exists()


def test_init_without_env_file(run):
    with pytest.raises(SystemExit, match="not found"):
        init()
