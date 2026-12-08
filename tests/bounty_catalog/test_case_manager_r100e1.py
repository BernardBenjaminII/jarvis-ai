import json
import os
import sqlite3
from pathlib import Path

import pytest
from core.bounty_catalog import case_manager_r100e1 as cm


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.sqlite"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE runs (id TEXT,source TEXT,started REAL,finished REAL,status TEXT,error TEXT);
        CREATE TABLE observations (run TEXT,page INT,source TEXT,handle TEXT,observed REAL,record TEXT);
    """)
    con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", ("run1","hackerone-api",1,2,"complete",None))
    con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?)", ("manual","import-json",3,4,"complete",None))
    for i in range(100):
        handle = {0:"wordpress",1:"matomo",2:"unpaid",3:"closed"}.get(i,f"item{i}")
        reward = "no_bounty" if handle == "unpaid" else "paid"
        submission = "closed" if handle == "closed" else "open"
        record = {"name":handle.title(),"program_url":"https://hackerone.com/"+handle,
                  "reward_status":reward,"submission_state":submission,
                  "policy_text": "PUBLIC POLICY", "testing_authorized": False}
        con.execute("INSERT INTO observations VALUES (?,?,?,?,?,?)",
                    ("run1",1,"hackerone-api",handle,i,json.dumps(record)))
    con.execute("INSERT INTO observations VALUES (?,?,?,?,?,?)",
                ("manual",1,"import-json","only_manual",101,json.dumps({"reward_status":"paid"})))
    con.commit()
    con.close()
    return path


def test_latest_complete_hackerone(catalog):
    run, records = cm.current_programs(catalog)
    assert run == "run1"
    assert len(records) == 100
    assert records["wordpress"]["policy_sha256"]
    assert records["wordpress"]["catalog_testing_authorized"] is False
    assert "only_manual" not in records


def test_shortlist_never_authorizes(catalog):
    output = cm.shortlisted(["wordpress","unpaid","closed","unknown"],catalog)
    assert output["testing_authorized"] is False
    assert [r["status"] for r in output["programs"]] == [
        "candidate","requires_review","requires_review","not_in_latest_snapshot"]


def test_case_intake_and_decision_audited(catalog,tmp_path):
    target = tmp_path / "private" / "cases.sqlite3"
    intake = cm.create_case("wordpress",catalog=catalog,cases=target)
    assert intake["testing_authorized"] is False
    assert intake["scope_verified"] is False
    assert target.stat().st_mode & 0o777 == 0o600
    assert target.parent.stat().st_mode & 0o777 == 0o700
    assert len(cm.list_cases(cases=target)["cases"]) == 1
    picked = cm.decide(intake["case_id"],"selected","Fits local isolated WordPress research",cases=target)
    assert picked["testing_authorized"] is False
    shown = cm.show_case(intake["case_id"],cases=target)
    assert [event["action"] for event in shown["history"]] == ["created","business_selected"]
    assert shown["case"]["scope_verified"] == 0
    assert shown["case"]["testing_authorized"] == 0
    with pytest.raises(ValueError,match="already exists"):
        cm.create_case("wordpress",catalog=catalog,cases=target)


@pytest.mark.parametrize("handle",["unpaid","closed","missing"])
def test_reject_ineligible(catalog,tmp_path,handle):
    with pytest.raises(ValueError):
        cm.create_case(handle,catalog=catalog,cases=tmp_path/"cases"/"db.sqlite3")


def test_no_cases_db_on_read_only_list(tmp_path):
    path = tmp_path / "missing.sqlite3"
    assert cm.list_cases(cases=path)["cases"] == []
    assert not path.exists()


def test_refuse_insecure_permissions(catalog,tmp_path):
    parent = tmp_path / "insecure"
    parent.mkdir(mode=0o755)
    with pytest.raises(ValueError,match="insecure"):
        cm.create_case("wordpress",catalog=catalog,cases=parent/"cases.sqlite3")
