"""walter/sandbox-key: the key push to AWS Secrets Manager and the kill switch. No network: the one
HTTP function is replaced, and provision-keys is a stub. Also the marker's effect on provision-keys
and the deploy wiring.

Run: python3 -m pytest walter/tests/test_sandbox_key.py -q -p no:cacheprovider
"""
import datetime
import hashlib
import importlib.util
import json
import sys

import pytest

from test_deploy import REPO, deploy, write_env
sys.path.insert(0, str(REPO / "walter" / "gateway" / "tests"))
import test_provision_keys as tpk   # noqa: E402  (its render() and load() for the provision-keys template)

TMPL = REPO / "walter" / "sandbox-key" / "spark-sandbox-key.py.tmpl"
KEY = "sk-" + "s" * 30            # fake values: must never appear in output or state
KEY2 = "sk-" + "t" * 30
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"   # AWS's documentation example, not a credential
STS_JSON = json.dumps({"AssumeRoleResponse": {"AssumeRoleResult": {"Credentials": {
    "AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "tempsecret", "SessionToken": "temptoken"}}}}).encode()
STS_XML = (b'<AssumeRoleResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><AssumeRoleResult><Credentials>'
           b"<AccessKeyId>ASIAEXAMPLE</AccessKeyId><SecretAccessKey>tempsecret</SecretAccessKey>"
           b"<SessionToken>temptoken</SessionToken></Credentials></AssumeRoleResult></AssumeRoleResponse>")


class Aws:
    """A fake AWS: answers by service, records what it was sent."""

    def __init__(self, flag="true", sts=STS_JSON):
        self.flag, self.sts, self.down, self.sent, self.put_status = flag, sts, False, [], 200

    def __call__(self, url, headers, body):
        if self.down:
            raise OSError("network is unreachable")
        service = url.split("//")[1].split(".")[0]
        self.sent.append((service, headers, body))
        if service == "sts":
            return 200, self.sts
        if service == "ssm":
            if self.flag is None:
                return 400, b'{"__type": "ParameterNotFound", "message": "SECRET-DETAIL"}'
            return 200, json.dumps({"Parameter": {"Value": self.flag}}).encode()
        return self.put_status, b'{"__type": "AccessDeniedException", "Message": "SECRET-DETAIL"}' \
            if self.put_status != 200 else b"{}"

    def puts(self):
        return [json.loads(b) for s, _, b in self.sent if s == "secretsmanager"]


@pytest.fixture
def sk(tmp_path, monkeypatch):
    out = tmp_path / "spark-sandbox-key.py"
    out.write_text(TMPL.read_text().replace("${SANDBOX_KEY_SECRET}", "spark/lab-sandbox-key")
                   .replace("${SANDBOX_KEY_FLAG}", "/spark/lab-sandbox/enabled")
                   .replace("${SANDBOX_KEY_REGION}", "us-east-1"))
    monkeypatch.setattr(sys, "argv", ["spark-sandbox-key.py", "--root", str(tmp_path)])
    spec = importlib.util.spec_from_file_location("sandbox_key_under_test", out)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (tmp_path / "etc/spark-sandbox-key").mkdir(parents=True)
    (tmp_path / "etc/spark-sandbox-key/aws.env").write_text(
        "AWS_ACCESS_KEY_ID=AKIAEXAMPLE\nAWS_SECRET_ACCESS_KEY=%s\n"
        "SANDBOX_KEY_ROLE_ARN=arn:aws:iam::123456789012:role/spark-sandbox-key-writer\n" % AWS_SECRET)
    (tmp_path / "srv/gateway/keys").mkdir(parents=True)
    (tmp_path / "srv/gateway/keys/lab-sandbox.key").write_text(KEY + "\n")
    mod.aws = Aws()
    mod.http_post = mod.aws
    mod.syncs = []
    mod.sync_ok = True
    mod.run_provision = lambda: (mod.syncs.append(marker(tmp_path).exists()), mod.sync_ok)[1]
    mod.tmp = tmp_path
    return mod


def marker(tmp_path):
    return tmp_path / "srv/gateway/keys/lab-sandbox.disabled"


def state(sk):
    return json.loads((sk.tmp / "var/lib/spark-sandbox-key/state.json").read_text())


def test_signature_matches_the_aws_sdk(sk):
    """Pinned against botocore's SigV4Auth for the same request (checked when this was written)."""
    now = datetime.datetime(2026, 12, 4, 12, 0, 0, tzinfo=datetime.timezone.utc)
    h = sk.sign("ssm", "ssm.us-east-1.amazonaws.com",
                {"content-type": "application/x-amz-json-1.1", "x-amz-target": "AmazonSSM.GetParameter"},
                b'{"Name": "/f"}', {"id": "AKIDEXAMPLE", "secret": AWS_SECRET, "token": "TOKEN/abc+def=="}, now)
    assert h["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261204/us-east-1/ssm/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-date;x-amz-security-token;x-amz-target, "
        "Signature=ffe23db854c3af83a0db5769421e9ea768315644946993367ae1fa10babf0e18")
    assert h["x-amz-security-token"] == "TOKEN/abc+def=="


def test_enabled_pushes_the_key_once_and_never_stores_or_prints_it(sk, capsys):
    assert sk.tick(1000) == 0
    assert not marker(sk.tmp).exists() and sk.syncs == [False]          # one sync, without the marker
    (put,) = sk.aws.puts()
    assert put["SecretId"] == "spark/lab-sandbox-key" and put["SecretString"] == KEY
    assert len(put["ClientRequestToken"]) == 64
    st = state(sk)
    assert st["flag"] is True and st["applied"] is True and st["pushed"] == hashlib.sha256(KEY.encode()).hexdigest()
    assert sk.tick(1060) == 0                                           # nothing changed: no sync, no push
    assert sk.syncs == [False] and len(sk.aws.puts()) == 1
    text = capsys.readouterr().err + json.dumps(st)
    assert KEY not in text and AWS_SECRET not in text and "tempsecret" not in text
    # the role's temporary credentials sign the two calls after sts; Walter's own key signs only sts
    assert [("x-amz-security-token" in h) for _, h, _ in sk.aws.sent[:3]] == [False, True, True]
    assert all("AKIAEXAMPLE" in h["authorization"] for s, h, _ in sk.aws.sent if s == "sts")
    assert all("ASIAEXAMPLE" in h["authorization"] for s, h, _ in sk.aws.sent if s != "sts")


def test_a_rotated_key_is_pushed_on_the_next_run(sk):
    sk.tick(1000)
    (sk.tmp / "srv/gateway/keys/lab-sandbox.key").write_text(KEY2 + "\n")
    sk.tick(1060)
    assert [p["SecretString"] for p in sk.aws.puts()] == [KEY, KEY2]


@pytest.mark.parametrize("value", ["false", "FALSE", "0", "", "True", "true-ish", " no "])
def test_anything_but_true_disables(sk, value):
    sk.aws.flag = value
    assert sk.tick(1000) == 0
    assert marker(sk.tmp).exists() and sk.syncs == [True]               # the sync ran with the marker in place
    assert sk.aws.puts() == [] and state(sk)["applied"] is False


def test_switch_off_then_on(sk, capsys):
    sk.tick(1000)
    sk.aws.flag = "false"
    sk.tick(1060)
    assert marker(sk.tmp).exists() and "kill switch" in marker(sk.tmp).read_text()
    assert "DISABLED" in capsys.readouterr().err
    sk.tick(1120)                                                       # still off: nothing new
    sk.aws.flag = "true"
    sk.tick(1180)
    assert not marker(sk.tmp).exists() and sk.syncs == [False, True, False]
    assert len(sk.aws.puts()) == 1                                      # the key did not change


def test_first_run_without_aws_fails_closed(sk, capsys):
    sk.aws.down = True
    assert sk.tick(1000) == 1
    assert marker(sk.tmp).exists() and sk.syncs == [True]
    assert "DISABLED until a read succeeds" in capsys.readouterr().err


@pytest.mark.parametrize("breakage", ["down", "no-parameter", "no-credentials", "garbage-sts"])
def test_an_outage_keeps_the_last_value_for_max_stale_then_fails_closed(sk, breakage):
    sk.tick(1000)
    if breakage == "down":
        sk.aws.down = True
    elif breakage == "no-parameter":
        sk.aws.flag = None
    elif breakage == "no-credentials":
        (sk.tmp / "etc/spark-sandbox-key/aws.env").unlink()
    else:
        sk.aws.sts = b"<html>not sts</html>"
    assert sk.tick(1000 + sk.MAX_STALE) == 1
    assert not marker(sk.tmp).exists() and sk.syncs == [False]          # still enabled, nothing re-synced
    assert sk.tick(1000 + sk.MAX_STALE + 1) == 1
    assert marker(sk.tmp).exists() and sk.syncs == [False, True]


def test_a_disabled_switch_is_never_extended_by_an_outage(sk):
    sk.aws.flag = "false"
    sk.tick(1000)
    sk.aws.down = True
    sk.tick(1010)
    assert marker(sk.tmp).exists()


def test_a_failed_sync_is_retried_and_the_marker_is_already_in_place(sk):
    sk.aws.flag = "false"
    sk.sync_ok = False
    assert sk.tick(1000) == 1
    assert marker(sk.tmp).exists() and state(sk)["applied"] is None    # deploys honour the marker meanwhile
    sk.sync_ok = True
    assert sk.tick(1060) == 0
    assert sk.syncs == [True, True] and state(sk)["applied"] is False


def test_a_marker_removed_by_hand_is_put_back(sk):
    sk.aws.flag = "false"
    sk.tick(1000)
    marker(sk.tmp).unlink()
    sk.tick(1060)
    assert marker(sk.tmp).exists() and sk.syncs == [True, True]


def test_a_refused_write_is_retried_and_its_message_is_not_logged(sk, capsys):
    sk.aws.put_status = 400
    assert sk.tick(1000) == 1
    err = capsys.readouterr().err
    assert "AccessDeniedException" in err and "SECRET-DETAIL" not in err and KEY not in err
    assert "pushed" not in state(sk)
    sk.aws.put_status = 200
    assert sk.tick(1060) == 0 and len(sk.aws.puts()) == 2


def test_sts_xml_answer_is_read_too(sk):
    sk.aws.sts = STS_XML
    assert sk.tick(1000) == 0 and len(sk.aws.puts()) == 1


def test_no_key_file_yet_is_not_an_error(sk):
    (sk.tmp / "srv/gateway/keys/lab-sandbox.key").unlink()
    assert sk.tick(1000) == 0 and sk.aws.puts() == []


def test_the_writer_never_asks_to_read_the_secret(sk):
    sk.tick(1000)
    targets = {h.get("x-amz-target") for _, h, _ in sk.aws.sent}
    assert targets == {None, "AmazonSSM.GetParameter", "secretsmanager.PutSecretValue"}
    tf = (REPO / "walter/sandbox-key/terraform/main.tf").read_text()
    writer = tf[tf.index('data "aws_iam_policy_document" "writer"'):tf.index('resource "aws_iam_role_policy" "writer"')]
    assert "GetSecretValue" not in writer and "PutSecretValue" in writer and "ssm:GetParameter" in writer
    assert "aws:MultiFactorAuthPresent" in tf and "aws_secretsmanager_secret_version" not in tf.split("# No aws_")[0]
    assert 'resource "aws_secretsmanager_secret_version"' not in tf and 'resource "aws_iam_access_key"' not in tf


# ---- the marker in provision-keys ----------------------------------------------------------------

def _pk(tmp_path, killed, **env):
    if killed:
        (tmp_path / "srv/gateway/keys").mkdir(parents=True, exist_ok=True)
        (tmp_path / "srv/gateway/keys/lab-sandbox.disabled").write_text("kill switch\n")
    return tpk.load(tpk.render(tmp_path, **env), tmp_path, dry=True)


def test_marker_turns_the_sandbox_key_off_whatever_site_env_says(tmp_path, capsys):
    pk = _pk(tmp_path, True, LAB_SANDBOX="1")
    assert pk.LAB_SANDBOX is True and pk.SANDBOX_ON is False
    assert pk.desired("lab-sandbox", "harness") == (["local/lab-*", "lab"], False)
    assert pk.desired_tools("lab-sandbox", "harness") is False and not pk.creatable("lab-sandbox")
    live = {"models": ["local/lab-*", "lab"], "metadata": {"lab": True, "lab_tools": True}}
    assert pk.plan_update("lab-sandbox", "harness", live) == {"metadata": {"lab": False, "lab_tools": False}}
    pk.main()
    err = capsys.readouterr().err
    assert "DISABLED by the kill switch" in err and "would create harness key lab-sandbox" not in err


def test_without_the_marker_nothing_changes(tmp_path):
    pk = _pk(tmp_path, False, LAB_SANDBOX="1")
    assert pk.SANDBOX_ON is True and pk.desired_tools("lab-sandbox", "harness") is True


def test_sync_only_updates_flags_and_creates_nothing(tmp_path, capsys):
    pk = _pk(tmp_path, True, LAB_SANDBOX="1")
    calls = []
    live = tpk.key_obj("lab-sandbox", ["local/lab-*", "lab"], KEY, {"lab": True, "lab_tools": True})
    tpk.fake_litellm(pk, [live], calls)
    pk.SYNC_ONLY, pk.DRY = True, False
    (tmp_path / "srv/gateway/.env").write_text('LITELLM_MASTER_KEY="sk-master-example"\n')
    pk.webui_env = lambda: (_ for _ in ()).throw(AssertionError("webui_env must not run"))
    pk.main()
    updates = [c[2] for c in calls if c[1] == "/key/update"]
    assert [u["metadata"] for u in updates] == [{"lab": False, "lab_tools": False}]
    assert not [c for c in calls if c[1] == "/key/generate"]
    assert KEY not in capsys.readouterr().err


# ---- deploy wiring ------------------------------------------------------------------------------

def test_deploy_installs_the_component_only_when_the_secret_is_named(tmp_path):
    root = tmp_path / "off"
    out = deploy(root, write_env(tmp_path))
    assert "sandbox-key: off (SANDBOX_KEY_SECRET is empty" in out and "== sandbox key: off" in out
    assert not list(root.rglob("*sandbox-key*"))
    root = tmp_path / "on"
    out = deploy(root, write_env(tmp_path, "on.env", SANDBOX_KEY_SECRET="spark/lab-sandbox-key"))
    assert "== sandbox key: skipped (--destdir)" in out
    script = (root / "usr/local/sbin/spark-sandbox-key.py").read_text()
    assert "spark/lab-sandbox-key" in script and 'FLAG = "/spark/lab-sandbox/enabled"' in script
    assert 'REGION = "us-east-1"' in script and "@@" not in script and "${" not in script
    for unit in ("spark-sandbox-key.service", "spark-sandbox-key.timer"):
        assert (root / "etc/systemd/system" / unit).exists()
    assert (root / "var/lib/spark-sandbox-key/README.md").exists()
    assert not list(root.rglob("*.tf")) and not list(root.rglob("terraform*"))   # Terraform is not installed


def test_unit_can_write_only_its_state_and_the_marker_dir():
    unit = (REPO / "walter/sandbox-key/spark-sandbox-key.service").read_text()
    assert "ProtectSystem=strict" in unit and "ReadWritePaths=/srv/gateway/keys\n" in unit
    assert "StateDirectory=spark-sandbox-key" in unit and "ConditionPathExists=/etc/spark-sandbox-key/aws.env" in unit
