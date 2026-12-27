import json

import httpx
import pytest
import respx
import yaml
from click.testing import CliRunner

import omnis.cli as omnis_cli

BASE = "https://library.example"
ACCOUNT_API = f"{BASE}/primaws/rest/priv/myaccount"


def _account(username="user"):
    return {
        "username": username,
        "password": "secret-pw",
        "base_url": BASE,
        "institution": "INST",
        "view": "INST:VIEW",
        "tenant_name": "Example Library",
    }


def _loan(loan_id="1", due="20300110", renew="Y"):
    return {
        "loanid": loan_id,
        "mmsid": f"mms{loan_id}",
        "title": f"Book {loan_id} [tom 1]",
        "duedate": due,
        "duehour": "2359",
        "loandate": "20291201",
        "loanstatus": "Active",
        "ilsinstitutionname": "Library",
        "mainlocationname": "Branch",
        "itembarcode": "123",
        "renew": renew,
    }


def _loans_response(*loans):
    return httpx.Response(200, json={"data": {"loans": {"loan": list(loans)}}})


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(omnis_cli, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(omnis_cli, "CONFIG_FILE", path)
    path.write_text(yaml.safe_dump({"accounts": [_account()]}))
    return path


@pytest.fixture
def api():
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{BASE}/discovery/search").respond(200)
        # {"displayName": "Test"}
        mock.post(f"{BASE}/primaws/suprimaLogin").respond(200, json={"jwtData": "h.eyJkaXNwbGF5TmFtZSI6ICJUZXN0In0.s"})
        mock.get(f"{ACCOUNT_API}/counters").respond(200, json={"data": {}})
        yield mock


@pytest.fixture
def run(config_file):
    def _run(*args, **kwargs):
        return CliRunner().invoke(omnis_cli.cli, list(args), **kwargs)

    return _run


def test_success_exits_with_0(run, api):
    api.get(f"{ACCOUNT_API}/loans").mock(return_value=_loans_response(_loan()))
    result = run()
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("args", [[], ["--fines"], ["--requests"], ["--search", "x"], ["--cancel-hold", "1"]])
def test_rejected_password_exits_with_1(run, api, args):
    api.post(f"{BASE}/primaws/suprimaLogin").respond(401)
    result = run(*args)
    assert result.exit_code == 1
    assert "Invalid credentials (401)" in result.output
    assert "secret-pw" not in result.output


@pytest.mark.parametrize("args", [["--enable", "9"], ["--set-timeout", "1", "abc"], ["--search", "a", "--author", "b"]])
def test_usage_error_exits_with_2(run, args):
    assert run(*args).exit_code == 2


def test_failed_account_is_reported_outside_csv(run, api):
    api.post(f"{BASE}/primaws/suprimaLogin").respond(401)
    result = run("--format", "csv")
    assert result.exit_code == 1
    assert len(result.stdout.splitlines()) == 1  # just the header
    assert "Invalid credentials" in result.stderr


def test_failed_book_details_do_not_lose_the_account(run, api):
    api.get(f"{ACCOUNT_API}/loans").mock(return_value=_loans_response(_loan()))
    api.get(f"{BASE}/primaws/rest/pub/pnxs/L/almamms1").respond(500)
    result = run("--format", "json")
    data = json.loads(result.stdout)
    assert data[0]["error"] is None
    assert data[0]["loans"][0]["loan"]["title"] == "Book 1 [tom 1]"
    assert "Could not fetch details for 'Book 1 [tom 1]'" in " ".join(result.stderr.split())


def test_renew_success_is_judged_by_due_date(run, api):
    renew = api.post(f"{ACCOUNT_API}/renew_loans").respond(200, json={"success": True})
    before = [_loan("1"), _loan("2"), _loan("3", renew="N")]
    after = [_loan("1", due="20300210"), _loan("2"), _loan("3", renew="N")]
    api.get(f"{ACCOUNT_API}/loans").mock(side_effect=[_loans_response(*before)] + [_loans_response(*after)] * 2)
    result = run("--renew", env={"COLUMNS": "200"})
    assert renew.call_count == 2
    assert "Renewed 'Book 1 [tom 1]' for user, new due date: 2030.02.10" in result.output
    assert "Not renewed 'Book 2 [tom 1]'" in result.output
    assert result.exit_code == 1


def test_renew_with_failed_recheck_is_not_called_a_failed_renewal(run, api):
    api.post(f"{ACCOUNT_API}/renew_loans").respond(200, json={"success": True})
    api.get(f"{ACCOUNT_API}/loans").mock(
        side_effect=[_loans_response(_loan()), httpx.Response(500), _loans_response(_loan())]
    )
    result = run("--renew", env={"COLUMNS": "300"})
    assert "Renewal requested for user, but the new due dates could not be checked" in result.output
    assert result.exit_code == 1


def test_no_enabled_accounts_message_is_not_mixed_with_data(run, config_file):
    config_file.write_text(yaml.safe_dump({"accounts": [{**_account(), "enabled": False}]}))
    result = run("--format", "json")
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "No enabled accounts" in result.stderr


def test_renew_keeps_json_output_clean(run, api):
    api.post(f"{ACCOUNT_API}/renew_loans").respond(200, json={"success": True})
    api.get(f"{BASE}/primaws/rest/pub/pnxs/L/almamms1").respond(200, json={})
    api.get(f"{ACCOUNT_API}/loans").mock(
        side_effect=[_loans_response(_loan())] + [_loans_response(_loan(due="20300210"))] * 2
    )
    result = run("--renew", "--format", "json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["loans"][0]["loan"]["due_date"] == "20300210"
    assert "Renewed 'Book 1" in result.stderr


def test_config_file_is_private(config_file):
    config_file.chmod(0o644)
    omnis_cli.save_config([_account()])
    assert config_file.stat().st_mode & 0o777 == 0o600
    config_file.unlink()
    omnis_cli.save_config([_account()])
    assert config_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("broken", ["accounts:\n- password: *secret-pw\n", "accounts:\n- password: 'secret-pw\n"])
def test_broken_config_is_neither_quoted_nor_overwritten(run, config_file, broken):
    config_file.write_text(broken)
    result = run("--demo")
    assert result.exit_code == 1
    assert "Invalid YAML" in result.output
    assert "secret-pw" not in result.output
    assert config_file.read_text() == broken
