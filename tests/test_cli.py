import json

import httpx
import pytest
import respx
import yaml
from click.testing import CliRunner

import omnis.cli as omnis_cli
from omnis.client import HoldRequestOptions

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


@pytest.mark.parametrize("content", ["accounts:\n", "accounts: []\n", ""])
def test_config_without_accounts_is_empty(run, config_file, content):
    config_file.write_text(content)
    result = run("--fines")
    assert result.exit_code == 1
    assert "No accounts configured" in result.stderr


@pytest.mark.parametrize("content", ["accounts: secret-pw\n", "accounts:\n- secret-pw\n", "secret-pw\n"])
def test_malformed_config_is_reported_and_kept(run, config_file, content):
    config_file.write_text(content)
    result = run("--demo")
    assert result.exit_code == 1
    assert "Could not load" in result.stderr
    assert "secret-pw" not in result.output
    assert config_file.read_text() == content


@pytest.mark.parametrize("args", [["--search", "x"], ["--cancel-hold", "1"], ["--place-hold", "1"]])
def test_failure_reason_goes_to_stderr(run, api, args):
    api.post(f"{BASE}/primaws/suprimaLogin").respond(401)
    result = run(*args)
    assert result.exit_code == 1
    assert "Invalid credentials (401)" in result.stderr
    assert "Invalid credentials" not in result.stdout


@pytest.mark.parametrize(
    "answer",
    [
        {"side_effect": httpx.ReadTimeout("")},
        {"return_value": httpx.Response(500)},
        {"return_value": httpx.Response(200)},
        {"return_value": httpx.Response(200, json={"status": "ok", "reply-code": "0001"})},
    ],
)
def test_renew_error_is_not_a_failure_if_due_date_moved(run, api, answer):
    api.post(f"{ACCOUNT_API}/renew_loans").mock(**answer)
    api.get(f"{ACCOUNT_API}/loans").mock(
        side_effect=[_loans_response(_loan())] + [_loans_response(_loan(due="20300210"))] * 2
    )
    result = run("--renew", env={"COLUMNS": "300"})
    assert "Renewed 'Book 1 [tom 1]' for user, new due date: 2030.02.10" in result.output
    assert "Could not renew" not in result.output
    assert result.exit_code == 0


def test_renew_error_is_reported_if_due_date_did_not_move(run, api):
    api.post(f"{ACCOUNT_API}/renew_loans").mock(side_effect=httpx.ReadTimeout(""))
    api.get(f"{ACCOUNT_API}/loans").mock(return_value=_loans_response(_loan()))
    result = run("--renew", env={"COLUMNS": "300"})
    assert "Could not renew 'Book 1 [tom 1]' for user: ReadTimeout" in result.output
    assert result.exit_code == 1


HOLD_PATH = "/primaws/rest/priv/ILSServices/item"


@pytest.fixture
def hold_api(api, monkeypatch):
    """A record with one requestable copy; tests define the answers from placing the hold on."""
    item = omnis_cli.HoldableItem(mmsid="1", item_id="item1", request_path=HOLD_PATH, main_location="Branch")
    options = HoldRequestOptions(
        item=item,
        request_type="HOLD",
        material_type="BOOK",
        pickup_locations=[omnis_cli.PickupLocation(id="1", type="LIBRARY", name="Branch")],
    )

    async def get_holdable_items(self, mmsid, branch_filter=None):
        return [item]

    async def get_hold_options(self, item):
        return options

    monkeypatch.setattr(omnis_cli.OmnisClient, "get_holdable_items", get_holdable_items)
    monkeypatch.setattr(omnis_cli.OmnisClient, "get_hold_options", get_hold_options)
    monkeypatch.setattr(omnis_cli, "HOLD_CONFIRM_DELAYS", (0, 0))
    api.post(url__startswith=f"{BASE}{HOLD_PATH}").respond(200, json={"status": "ok"})
    api.get(f"{BASE}/primaws/rest/priv/ILSServices/itemQueue/item1").respond(200, json={})
    return api


def _holds_response(*request_ids):
    holds = [{"requestid": i, "title": "Book", "holdstatus": "W realizacji"} for i in request_ids]
    return httpx.Response(200, json={"data": {"holds": {"hold": holds}}})


def _place(run):
    return run("--place-hold", "1", "-y", env={"COLUMNS": "300"})


def test_accepted_hold_that_cannot_be_confirmed_is_not_a_failure(run, hold_api):
    hold_api.get(f"{ACCOUNT_API}/requests").mock(side_effect=[_holds_response()] + [httpx.Response(503)] * 2)
    result = _place(run)
    assert "Primo accepted the request, but it could not be confirmed" in result.output
    assert "Do not place it again" in result.output
    assert "Could not place hold" not in result.output
    assert result.exit_code == 0


def test_hold_confirmation_survives_a_temporary_error(run, hold_api):
    hold_api.get(f"{ACCOUNT_API}/requests").mock(
        side_effect=[_holds_response("old"), httpx.Response(503), _holds_response("old", "new")]
    )
    result = _place(run)
    assert "Hold placed — request ID new" in result.output
    assert result.exit_code == 0


def test_unreadable_queue_does_not_make_the_hold_a_failure(run, hold_api):
    hold_api.get(f"{ACCOUNT_API}/requests").mock(side_effect=[_holds_response(), _holds_response("new")])
    hold_api.get(f"{BASE}/primaws/rest/priv/ILSServices/itemQueue/item1").respond(200, text="<html>")
    result = _place(run)
    assert "Hold placed — request ID new" in result.output
    assert "Could not place hold" not in result.output
    assert result.exit_code == 0


@pytest.mark.parametrize(
    "answer, reason",
    [
        ({"side_effect": httpx.ReadTimeout("")}, "ReadTimeout"),
        ({"return_value": httpx.Response(504)}, "504"),
        ({"return_value": httpx.Response(200, text="<html>")}, "Expecting value"),
    ],
)
def test_hold_without_an_answer_has_unknown_outcome(run, hold_api, answer, reason):
    hold_api.post(url__startswith=f"{BASE}{HOLD_PATH}").mock(**answer)
    hold_api.get(f"{ACCOUNT_API}/requests").mock(return_value=_holds_response())
    result = _place(run)
    assert "It is not known whether the hold was placed: check --requests" in result.stderr
    assert reason in result.stderr
    assert "Could not place hold" not in result.output
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "answer, reason",
    [
        (
            {"return_value": httpx.Response(200, json={"status": "failed", "reply-text": "Limit reached"})},
            "Limit reached",
        ),
        ({"return_value": httpx.Response(400)}, "400"),
        ({"side_effect": httpx.ConnectTimeout("")}, "ConnectTimeout"),
    ],
)
def test_refused_or_unsent_hold_is_a_failure(run, hold_api, answer, reason):
    hold_api.post(url__startswith=f"{BASE}{HOLD_PATH}").mock(**answer)
    hold_api.get(f"{ACCOUNT_API}/requests").mock(return_value=_holds_response())
    result = _place(run)
    assert "Could not place hold for Example Library (user): " in result.stderr
    assert reason in result.stderr
    assert result.exit_code == 1
